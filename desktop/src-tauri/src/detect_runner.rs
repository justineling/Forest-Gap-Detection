//! 检测与派生产物子进程调度、后台串行队列执行及取消控制。

use crate::*;

/// sidecar `progress` 事件 → 队列进度条百分比（10~100）。
///
/// ⚠️ 契约字段是 `ratio`（0~1，见 `scripts/sidecar.py` 的 `emit("progress", …)`），
///    旧代码读的是不存在的 `pct`，于是后台队列检测期间横幅永远显示 0%。
///    检测占进度条 10~100%，与前置生成 CHM 的 0~10% 衔接（见 `start_queued_job_with_auto_chm`）。
pub(crate) fn detect_progress_pct(val: &serde_json::Value) -> f64 {
    let ratio = val
        .get("ratio")
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0)
        .clamp(0.0, 1.0);
    10.0 + ratio * 90.0
}

/// sidecar `result` 事件 → 空地块数。
///
/// ⚠️ 结果摘要里的键是 `total_gap_count`（`process_image.build_full_geojson`），
///    旧代码只读 `total_gaps`，检测结束时 tasks.json 的块数从未被更新。
///    `total_gaps` / 顶层 `gaps` 仅作旧版兼容。
pub(crate) fn result_gap_count(val: &serde_json::Value) -> Option<u64> {
    let summary = val.get("summary");
    summary
        .and_then(|s| s.get("total_gap_count"))
        .or_else(|| summary.and_then(|s| s.get("total_gaps")))
        .or_else(|| val.get("gaps"))
        .and_then(|v| v.as_u64())
}

/// 启动「生成高度图 / 林地边界」。
///
/// 事件名与检测分开（`derived-event` / `derived-log`）：前端两个进度条语义不同，
/// 混在一个通道里会出现"检测进度条在跳，但你在做别的事"。
#[tauri::command]
pub(crate) fn run_build_derived(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    params: serde_json::Value,
) -> Result<String, String> {
    {
        let guard = state.derive.lock().map_err(|e| e.to_string())?;
        if guard.is_some() {
            return Err("已有生成任务在运行，请等它完成".into());
        }
    }
    // 检测在跑时不允许生成：两者都会写 output/，同时跑会互相覆盖中间产物
    {
        let g = state.detect.lock().map_err(|e| e.to_string())?;
        if g.is_some() {
            return Err("检测正在运行，请等它完成再生（两者都会写 output/）".into());
        }
    }

    let backend = resolve_backend(&app).ok_or("找不到后端（打包运行时与 .venv 都不存在）")?;

    // 相对路径按**实际数据根**补全：打包后端 = bundled_data_root，源码后端 = 仓库根。
    // 以前写死 bundled_data_root，开发模式改走源码后端（2026-12-02）后会把
    // `output/...` 补到 target/debug/data 下，与任务列表（data_base）不在一处。
    let base = data_base(&app);
    let abs = |k: &str| -> String {
        let raw = params.get(k).and_then(|v| v.as_str()).unwrap_or("").to_string();
        if raw.is_empty() {
            return raw;
        }
        let pb = Path::new(&raw);
        if pb.is_absolute() {
            raw
        } else {
            base.join(pb).to_string_lossy().to_string()
        }
    };

    let mut args: Vec<String> = Vec::new();
    if let Backend::Dev { root, .. } = &backend {
        let script = root.join("scripts").join("build_derived.py");
        if !script.exists() {
            return Err(format!("找不到 {}", script.display()));
        }
        args.push(script.to_string_lossy().to_string());
    } else {
        args.push("--build-derived".into());
    }
    args.push("--ortho".into());
    args.push(abs("input"));
    args.push("--dsm".into());
    args.push(abs("dsm"));
    let seg = abs("segment");
    if !seg.is_empty() {
        args.push("--segment".into());
        args.push(seg);
    }
    let ti = abs("tree_info");
    if !ti.is_empty() {
        args.push("--tree-info".into());
        args.push(ti);
    }
    args.push("--out-chm".into());
    args.push(abs("out_chm"));
    args.push("--out-mask".into());
    args.push(abs("out_mask"));

    let data_root = bundled_data_root(&app);
    let mut cmd = build_command(&backend, &args, &data_root);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动生成进程失败：{e}（{}）", backend.describe()))?;

    let stdout = child.stdout.take().ok_or("拿不到 stdout")?;
    let stderr = child.stderr.take().ok_or("拿不到 stderr")?;
    *state.derive.lock().map_err(|e| e.to_string())? = Some(child);

    let app_out = app.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            let t = line.trim();
            if t.is_empty() {
                continue;
            }
            let payload = serde_json::from_str::<serde_json::Value>(t)
                .unwrap_or_else(|_| serde_json::json!({ "event": "raw", "line": t }));
            let _ = app_out.emit("derived-event", payload);
        }
        if let Some(st) = app_out.try_state::<Services>() {
            if let Ok(mut g) = st.derive.lock() {
                if let Some(mut c) = g.take() {
                    let _ = c.wait();
                }
            }
        }
    });

    let app_err = app.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            let _ = app_err.emit("derived-log", line);
        }
    });

    log_line("已启动「生成高度图 / 林地边界」");
    Ok("started".into())
}

/// 公共执行内核：根据 payload 启动一次 sidecar 检测，并把事件转发给前端。
///
/// `queue_task`: 若来自任务中心/批量队列，传入 `(task_id, job)`，结束时自动更新
/// `tasks.json` 并推进队列里的下一个任务；单任务 `run_detect` 也会附带 `_job`
/// 字段，确保「后台跑 B、前台复核 A」时前端不会把 B 的事件误套到 A 的工作区上。
pub(crate) fn spawn_detect_process(
    app: &tauri::AppHandle,
    state: &Services,
    params: serde_json::Value,
    queue_task: Option<(String, String)>,
) -> Result<(String, PathBuf), String> {
    {
        let guard = state.detect.lock().map_err(|e| e.to_string())?;
        if guard.is_some() {
            return Err("已有检测任务在运行，请先取消或等它完成".into());
        }
    }

    let backend = resolve_backend(app)
        .ok_or("找不到后端（打包运行时与 .venv 都不存在）")?;
    let mut payload = params;
    if let Some(roi_geom) = payload.get("roi_geojson").cloned() {
        let tmp = std::env::temp_dir().join(format!(
            "fgd-roi-{}-{}.geojson",
            std::process::id(),
            tasks::now_unix()
        ));
        let fc = serde_json::json!({
            "type": "FeatureCollection",
            "features": [{ "type": "Feature", "properties": {}, "geometry": roi_geom }]
        });
        let text = serde_json::to_string(&fc).map_err(|e| format!("ROI 序列化失败：{e}"))?;
        std::fs::write(&tmp, text).map_err(|e| format!("写 ROI 临时文件失败：{e}"))?;
        if let Some(obj) = payload.as_object_mut() {
            obj.remove("roi_geojson");
            obj.insert(
                "roi".to_string(),
                serde_json::Value::String(tmp.to_string_lossy().to_string()),
            );
        }
    }
    // 人工分区（排除区等）：sidecar 的 `zones` 参数同样是文件路径。空集合等于没画，不传。
    if let Some(zones) = payload.get("zones_geojson").cloned() {
        if let Some(obj) = payload.as_object_mut() {
            obj.remove("zones_geojson");
        }
        if tasks::zones_non_empty(&zones) {
            let tmp = std::env::temp_dir().join(format!(
                "fgd-zones-{}-{}.geojson",
                std::process::id(),
                tasks::now_unix()
            ));
            let text =
                serde_json::to_string(&zones).map_err(|e| format!("分区序列化失败：{e}"))?;
            std::fs::write(&tmp, text).map_err(|e| format!("写分区临时文件失败：{e}"))?;
            if let Some(obj) = payload.as_object_mut() {
                obj.insert(
                    "zones".to_string(),
                    serde_json::Value::String(tmp.to_string_lossy().to_string()),
                );
            }
        }
    }
    // GPS 小苗点位（Slice B3）：将前端按区块过滤后的 GeoJSON 点集写入临时文件并传给 sidecar
    if let Some(seedlings) = payload.get("seedlings_geojson").cloned() {
        if let Some(obj) = payload.as_object_mut() {
            obj.remove("seedlings_geojson");
        }
        let non_empty = seedlings
            .get("features")
            .and_then(|v| v.as_array())
            .map(|a| !a.is_empty())
            .unwrap_or(false);
        if non_empty {
            let tmp = std::env::temp_dir().join(format!(
                "fgd-seedlings-{}-{}.geojson",
                std::process::id(),
                tasks::now_unix()
            ));
            let text =
                serde_json::to_string(&seedlings).map_err(|e| format!("小苗点位序列化失败：{e}"))?;
            std::fs::write(&tmp, text).map_err(|e| format!("写小苗点位临时文件失败：{e}"))?;
            if let Some(obj) = payload.as_object_mut() {
                obj.insert(
                    "seedling_kml_path".to_string(),
                    serde_json::Value::String(tmp.to_string_lossy().to_string()),
                );
            }
        }
    }
    let base = data_base(app);
    let input_str = payload
        .get("input")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let image_path = {
        let pb = PathBuf::from(&input_str);
        if pb.is_absolute() {
            pb
        } else {
            base.join(&pb)
        }
    };
    let job = if let Some((_, ref forced_job)) = queue_task {
        forced_job.clone()
    } else {
        job_id_for_output(&base, &image_path)?
    };
    let want_chm_stem = format!("{job}-chm");
    let chm_candidate = load_config()
        .chm
        .map(PathBuf::from)
        .filter(|p| {
            p.is_file()
                && p.file_stem()
                    .map(|s| s.to_string_lossy().eq_ignore_ascii_case(&want_chm_stem))
                    .unwrap_or(false)
        })
        .unwrap_or_else(|| job_chm_path(&base, &job));
    let mask_candidate = find_forest_mask(image_path.parent(), &base, Some(&job));
    let segment_candidate = find_companion(image_path.parent(), &base, "segment.tif");
    let param_file_exists = |key: &str| -> bool {
        payload
            .get(key)
            .and_then(|v| v.as_str())
            .map(|s| {
                let p = PathBuf::from(s);
                let abs = if p.is_absolute() { p } else { base.join(p) };
                abs.is_file()
            })
            .unwrap_or(false)
    };
    let include_forest = payload
        .get("forest_mode")
        .and_then(|v| v.as_str())
        .map(|s| s.eq_ignore_ascii_case("include"))
        .unwrap_or(false);
    let chm_ok = param_file_exists("chm_path");
    let mask_ok = include_forest || param_file_exists("forest_mask_path");
    let segment_ok = param_file_exists("segment_path");
    let gaps_out_path = job_gaps_path(&base, &job);
    if let Some(obj) = payload.as_object_mut() {
        obj.remove("auto_build_derived");
        if obj
            .get("method")
            .and_then(|v| v.as_str())
            .map(|s| s.trim().is_empty())
            .unwrap_or(true)
        {
            obj.insert(
                "method".to_string(),
                serde_json::Value::String("yolo26".to_string()),
            );
        }
        obj.insert("job".to_string(), serde_json::Value::String(job.clone()));
        obj.insert(
            "out_json".to_string(),
            serde_json::Value::String(format!("{OUTPUT_DIR}/{job}/{job}-gaps.geojson")),
        );
        obj.insert(
            "work_dir".to_string(),
            serde_json::Value::String(format!("{OUTPUT_DIR}/{CACHE_DIR}")),
        );
        obj.insert(
            "cache_dir".to_string(),
            serde_json::Value::String(format!("{OUTPUT_DIR}/{job}/{CACHE_DIR}")),
        );
        if !chm_ok && chm_candidate.is_file() {
            obj.insert(
                "chm_path".to_string(),
                serde_json::Value::String(chm_candidate.to_string_lossy().to_string()),
            );
        }
        if include_forest {
            obj.insert("forest_mask_path".to_string(), serde_json::Value::String(String::new()));
        } else if !mask_ok {
            if let Some(m) = mask_candidate {
                obj.insert(
                    "forest_mask_path".to_string(),
                    serde_json::Value::String(m.to_string_lossy().to_string()),
                );
            }
        }
        if !segment_ok {
            if let Some(s) = segment_candidate {
                obj.insert(
                    "segment_path".to_string(),
                    serde_json::Value::String(s.to_string_lossy().to_string()),
                );
            }
        }
    }
    log_line(&format!(
        "开始检测：区块 {job}（结果 → {} · 缓存 → {}）",
        gaps_out_path.display(),
        job_cache_dir(&base, &job).display(),
    ));

    if backend.is_bundled() {
        let bbase = bundled_data_root(app);
        for key in [
            "input",
            "chm_path",
            "segment_path",
            "out_json",
            "work_dir",
            "cache_dir",
            "forest_mask_path",
            "yolo_onnx",
        ] {
            if let Some(v) = payload.get_mut(key) {
                if let Some(txt) = v.as_str() {
                    if !txt.is_empty() && Path::new(txt).is_relative() {
                        *v = serde_json::Value::String(
                            bbase.join(txt).to_string_lossy().to_string(),
                        );
                    }
                }
            }
        }
    }

    let json = serde_json::to_string(&payload).map_err(|e| format!("参数序列化失败：{e}"))?;

    let mut args: Vec<String> = Vec::new();
    if let Backend::Dev { root, .. } = &backend {
        let script = root.join("scripts").join("sidecar.py");
        if !script.exists() {
            return Err(format!("找不到 {}", script.display()));
        }
        args.push(script.to_string_lossy().to_string());
    }
    args.push("--params-json".into());
    args.push(json);

    let data_root = bundled_data_root(app);
    let mut cmd = build_command(&backend, &args, &data_root);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动 sidecar 失败：{e}（{}）", backend.describe()))?;

    let stdout = child.stdout.take().ok_or("拿不到 sidecar stdout")?;
    let stderr = child.stderr.take().ok_or("拿不到 sidecar stderr")?;

    if let Ok(mut f) = state.detect_canceled.lock() {
        *f = false;
    }
    *state.detect.lock().map_err(|e| e.to_string())? = Some(child);

    // 同步任务注册表状态为 running
    let task_id_opt = queue_task.as_ref().map(|(tid, _)| tid.clone());
    update_task_runtime_status(app, state, task_id_opt.as_deref(), &job, "running", None, None, None, None);

    // ---- 线程 A：stdout → NDJSON 事件 → 前端 + 队列推进 ----
    let app_out = app.clone();
    let job_for_thread = job.clone();
    let tid_for_thread = task_id_opt.clone();
    let gaps_for_thread = gaps_out_path.clone();
    let is_queued_run = queue_task.is_some();
    std::thread::spawn(move || {
        let mut saw_result = false;
        let mut saw_error: Option<String> = None;
        let mut res_gaps: Option<u64> = None;
        let mut res_area: Option<f64> = None;

        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            let t = line.trim();
            if t.is_empty() {
                continue;
            }
            let mut val = match serde_json::from_str::<serde_json::Value>(t) {
                Ok(v) => v,
                Err(_) => serde_json::json!({ "event": "raw", "line": t }),
            };
            if let Some(obj) = val.as_object_mut() {
                obj.insert("_job".into(), serde_json::Value::String(job_for_thread.clone()));
                if let Some(ref tid) = tid_for_thread {
                    obj.insert("_task_id".into(), serde_json::Value::String(tid.clone()));
                }
            }
            // 更新队列实时进度与终态采集
            let ev_name = val.get("event").and_then(|v| v.as_str()).unwrap_or("");
            if ev_name == "progress" {
                let pct = detect_progress_pct(&val);
                let stage = val
                    .get("stage")
                    .and_then(|v| v.as_str())
                    .unwrap_or("检测中")
                    .to_string();
                if is_queued_run {
                    if let Some(st) = app_out.try_state::<Services>() {
                        if let Ok(mut q) = st.queue.lock() {
                            q.active_pct = pct;
                            q.active_stage = stage;
                            let snap = q.snapshot();
                            drop(q);
                            let _ = app_out.emit("task-queue-update", snap);
                        }
                    }
                }
            } else if ev_name == "result" {
                saw_result = true;
                res_gaps = result_gap_count(&val);
                res_area = val
                    .get("summary")
                    .and_then(|s| s.get("total_area_sqm"))
                    .and_then(|v| v.as_f64())
                    .or_else(|| val.get("area_sqm").and_then(|v| v.as_f64()));
            } else if ev_name == "error" {
                saw_error = val
                    .get("message")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_string())
                    .or_else(|| Some("检测失败".to_string()));
            }

            let _ = app_out.emit("sidecar-event", val);
        }

        // 回收子进程并判定终态
        let mut exit_ok = false;
        if let Some(st) = app_out.try_state::<Services>() {
            if let Ok(mut g) = st.detect.lock() {
                if let Some(mut c) = g.take() {
                    exit_ok = c.wait().map(|s| s.success()).unwrap_or(false);
                }
            }
            let queue_canceled = if let Ok(mut q) = st.queue.lock() {
                let matched = tid_for_thread
                    .as_ref()
                    .map(|tid| q.canceling_id.as_deref() == Some(tid.as_str()))
                    .unwrap_or(false);
                if matched {
                    q.canceling_id = None;
                }
                matched
            } else {
                false
            };
            let manual_canceled = if let Ok(mut flag) = st.detect_canceled.lock() {
                let was = *flag;
                *flag = false;
                was
            } else {
                false
            };
            let was_canceled = queue_canceled || manual_canceled;

            let (final_status, final_err, gaps_str) = if was_canceled {
                ("canceled", None, None)
            } else if saw_result || (exit_ok && gaps_for_thread.is_file()) {
                (
                    "done",
                    None,
                    Some(gaps_for_thread.display().to_string()),
                )
            } else {
                (
                    "error",
                    saw_error.or_else(|| Some("检测未正常完成（可能被取消或异常退出）".into())),
                    None,
                )
            };

            update_task_runtime_status(
                &app_out,
                &st,
                tid_for_thread.as_deref(),
                &job_for_thread,
                final_status,
                final_err,
                gaps_str,
                res_gaps,
                res_area,
            );

            // 若属于队列任务：推进下一个待执行任务
            if is_queued_run {
                let next_job = if let Ok(mut q) = st.queue.lock() {
                    q.active = None;
                    q.active_pct = 0.0;
                    q.active_stage.clear();
                    q.completed_batch = q.completed_batch.saturating_add(1);
                    let nxt = q.pending.pop_front();
                    if let Some(ref j) = nxt {
                        q.active = Some(j.clone());
                        q.active_stage = "启动中…".into();
                    } else {
                        q.total_batch = 0;
                        q.completed_batch = 0;
                    }
                    let snap = q.snapshot();
                    drop(q);
                    let _ = app_out.emit("task-queue-update", snap);
                    nxt
                } else {
                    None
                };

                if let Some(nj) = next_job {
                    if let Err(e) = start_queued_job_with_auto_chm(&app_out, &st, nj.clone()) {
                        log_line(&format!("队列任务 {} 启动失败：{e}", nj.task_id));
                        update_task_runtime_status(
                            &app_out,
                            &st,
                            Some(&nj.task_id),
                            &nj.job,
                            "error",
                            Some(e),
                            None,
                            None,
                            None,
                        );
                        advance_queue_after_spawn_error(&app_out, &st);
                    }
                }
            } else {
                // 单任务结束也发一次刷新信号，让任务中心卡片同步状态
                if let Ok(q) = st.queue.lock() {
                    let _ = app_out.emit("task-queue-update", q.snapshot());
                }
            }
        }
    });

    // ---- 线程 B：stderr → 人类日志 → 前端状态栏 ----
    let app_err = app.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            let _ = app_err.emit("sidecar-log", line);
        }
    });

    Ok((job, gaps_out_path))
}

/// 统一检测入口（单任务工作区与批量队列共用）：
/// 若启用了 `auto_build_derived`（默认开启）且缺少本区块高度图/林地掩膜但影像旁有 `dsm.tif`，
/// 自动先跑 `build_derived.py` 前置生成 CHM 与掩膜，再无缝进入 `sidecar.py` 检测。
pub(crate) fn start_job_with_auto_chm(
    app: &tauri::AppHandle,
    state: &Services,
    params: serde_json::Value,
    queue_task: Option<(String, String)>,
) -> Result<(), String> {
    {
        let d_busy = state.detect.lock().map(|g| g.is_some()).unwrap_or(false);
        let c_busy = state.derive.lock().map(|g| g.is_some()).unwrap_or(false);
        if d_busy || c_busy {
            return Err("已有检测或高度图生成任务在运行，请先取消或等它完成".into());
        }
    }

    let base = data_base(app);
    let input_str = params
        .get("input")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let img_pb = {
        let p = PathBuf::from(&input_str);
        if p.is_absolute() { p } else { base.join(p) }
    };
    let job = if let Some((_, ref forced_job)) = queue_task {
        forced_job.clone()
    } else {
        job_id_for_output(&base, &img_pb)?
    };
    let task_id_opt = queue_task.as_ref().map(|(tid, _)| tid.clone());
    let is_queued_run = queue_task.is_some();

    let method = params
        .get("method")
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .unwrap_or("yolo26");
    let is_yolo = method.eq_ignore_ascii_case("yolo26");
    let auto_build = params
        .get("auto_build_derived")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let has_chm = usable_chm(&base, &job, &img_pb).is_some();
    let has_mask = find_forest_mask(img_pb.parent(), &base, Some(&job)).is_some();
    let has_tree_info = find_companion(img_pb.parent(), &base, "tree_info.json").is_some();
    // YOLO26 引擎直读同目录 dsm.tif 精化像素级野生林掩膜，不再耗时前置生成 chm.tif 与旧版 forest-mask
    let need_derived = !is_yolo && auto_build && (!has_chm || (!has_mask && has_tree_info));

    let dsm_path = if need_derived {
        find_companion(img_pb.parent(), &base, "dsm.tif")
    } else {
        None
    };

    let Some(dsm) = dsm_path else {
        spawn_detect_process(app, state, params, queue_task)?;
        return Ok(());
    };

    // 缺少 CHM / 林地边界且同目录有 dsm.tif → 自动前置生成后再检测
    let backend =
        resolve_backend(app).ok_or("找不到后端（打包运行时与 .venv 都不存在）")?;
    let out_chm = job_chm_path(&base, &job);
    let out_mask = job_mask_path(&base, &job);
    let seg_opt = find_companion(img_pb.parent(), &base, "segment.tif");
    let ti_opt = find_companion(img_pb.parent(), &base, "tree_info.json");

    let mut args: Vec<String> = Vec::new();
    if let Backend::Dev { root, .. } = &backend {
        let script = root.join("scripts").join("build_derived.py");
        if !script.exists() {
            return Err(format!("找不到 {}", script.display()));
        }
        args.push(script.to_string_lossy().to_string());
    } else {
        args.push("--build-derived".into());
    }
    args.push("--ortho".into());
    args.push(img_pb.to_string_lossy().to_string());
    args.push("--dsm".into());
    args.push(dsm.to_string_lossy().to_string());
    if let Some(s) = seg_opt {
        args.push("--segment".into());
        args.push(s.to_string_lossy().to_string());
    }
    if let Some(ti) = ti_opt {
        args.push("--tree-info".into());
        args.push(ti.to_string_lossy().to_string());
    }
    args.push("--out-chm".into());
    args.push(out_chm.to_string_lossy().to_string());
    args.push("--out-mask".into());
    args.push(out_mask.to_string_lossy().to_string());

    let data_root = bundled_data_root(app);
    let mut cmd = build_command(&backend, &args, &data_root);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());

    log_line(&format!(
        "任务 {} 缺少高度图/林地边界，自动前置生成（{}）→ {}",
        job,
        dsm.display(),
        out_chm.display()
    ));

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动前置高度图生成失败：{e}"))?;
    let stdout = child.stdout.take().ok_or("拿不到前置生成 stdout")?;
    let stderr = child.stderr.take().ok_or("拿不到前置生成 stderr")?;

    if let Ok(mut f) = state.detect_canceled.lock() {
        *f = false;
    }
    *state.derive.lock().map_err(|e| e.to_string())? = Some(child);
    update_task_runtime_status(
        app,
        state,
        task_id_opt.as_deref(),
        &job,
        "running",
        None,
        None,
        None,
        None,
    );
    if is_queued_run {
        if let Ok(mut q) = state.queue.lock() {
            q.active_pct = 1.0;
            q.active_stage = "前置生成高度图 / 林地边界…".into();
            let snap = q.snapshot();
            drop(q);
            let _ = app.emit("task-queue-update", snap);
        }
    } else {
        let _ = app.emit(
            "sidecar-event",
            serde_json::json!({ "event": "started", "_job": job }),
        );
        let _ = app.emit(
            "sidecar-event",
            serde_json::json!({
                "event": "progress",
                "stage": "前置生成高度图 / 林地边界…",
                "done": 0,
                "total": 100,
                "ratio": 0.02,
                "message": "自动前置生成高度图（CHM）与林地边界…",
                "_job": job
            }),
        );
    }

    let app_err = app.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            let _ = app_err.emit("derived-log", line);
        }
    });

    let app_out = app.clone();
    std::thread::spawn(move || {
        let mut derive_err: Option<String> = None;
        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            let t = line.trim();
            if t.is_empty() {
                continue;
            }
            if let Ok(val) = serde_json::from_str::<serde_json::Value>(t) {
                let ev = val.get("event").and_then(|v| v.as_str()).unwrap_or("");
                if ev == "derived_progress" || ev == "progress" {
                    let ratio = val.get("ratio").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let msg = val
                        .get("message")
                        .and_then(|v| v.as_str())
                        .unwrap_or("前置生成高度图 / 林地边界…");
                    if is_queued_run {
                        if let Some(st) = app_out.try_state::<Services>() {
                            if let Ok(mut q) = st.queue.lock() {
                                // 前置阶段占进度条 0~10%，直观区别于后续检测 10~100%
                                q.active_pct = (ratio * 10.0).clamp(1.0, 10.0);
                                q.active_stage = format!("前置 CHM · {msg}");
                                let snap = q.snapshot();
                                drop(q);
                                let _ = app_out.emit("task-queue-update", snap);
                            }
                        }
                    } else {
                        let _ = app_out.emit(
                            "sidecar-event",
                            serde_json::json!({
                                "event": "progress",
                                "stage": format!("前置 CHM · {msg}"),
                                "done": (ratio * 10.0).round() as i64,
                                "total": 100,
                                "ratio": (ratio * 0.1).clamp(0.02, 0.1),
                                "message": msg,
                                "_job": job
                            }),
                        );
                    }
                } else if ev == "derived_error" || ev == "error" {
                    derive_err = val
                        .get("message")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string());
                }
                let _ = app_out.emit("derived-event", val);
            }
        }

        let Some(st) = app_out.try_state::<Services>() else {
            return;
        };
        let mut exit_ok = false;
        if let Ok(mut g) = st.derive.lock() {
            if let Some(mut c) = g.take() {
                exit_ok = c.wait().map(|s| s.success()).unwrap_or(false);
            }
        }

        let queue_canceled = if let Ok(mut q) = st.queue.lock() {
            let matched = task_id_opt
                .as_ref()
                .map(|tid| q.canceling_id.as_deref() == Some(tid.as_str()))
                .unwrap_or(false);
            if matched {
                q.canceling_id = None;
            }
            matched
        } else {
            false
        };
        let manual_canceled = if let Ok(mut flag) = st.detect_canceled.lock() {
            let was = *flag;
            *flag = false;
            was
        } else {
            false
        };
        let was_canceled = queue_canceled || manual_canceled;

        if was_canceled {
            update_task_runtime_status(
                &app_out,
                &st,
                task_id_opt.as_deref(),
                &job,
                "canceled",
                None,
                None,
                None,
                None,
            );
            if is_queued_run {
                advance_queue_after_spawn_error(&app_out, &st);
            }
            return;
        }

        if !exit_ok || !out_chm.is_file() {
            let msg = derive_err
                .map(|m| format!("前置高度图生成失败：{m}"))
                .unwrap_or_else(|| "前置高度图（CHM）生成失败，请检查同目录 dsm.tif".into());
            log_line(&format!("任务 {} {msg}", job));
            update_task_runtime_status(
                &app_out,
                &st,
                task_id_opt.as_deref(),
                &job,
                "error",
                Some(msg.clone()),
                None,
                None,
                None,
            );
            if is_queued_run {
                advance_queue_after_spawn_error(&app_out, &st);
            } else {
                let _ = app_out.emit(
                    "sidecar-event",
                    serde_json::json!({
                        "event": "error",
                        "code": "E4001",
                        "message": msg,
                        "_job": job
                    }),
                );
            }
            return;
        }

        // 前置生成成功：写回 tasks.json 并把新 CHM / 掩膜路径注入本次检测参数
        let mut next_params = params;
        if let Some(obj) = next_params.as_object_mut() {
            obj.insert(
                "chm_path".into(),
                serde_json::Value::String(out_chm.to_string_lossy().to_string()),
            );
            if out_mask.is_file() {
                obj.insert(
                    "forest_mask_path".into(),
                    serde_json::Value::String(out_mask.to_string_lossy().to_string()),
                );
            }
        }
        {
            let _lk = st.tasks_lock.lock();
            let path = tasks::tasks_file(&data_base(&app_out));
            let mut store = tasks::load_tasks_from(&path);
            let found = store.tasks.iter_mut().find(|t| {
                task_id_opt.as_deref().map(|id| t.id == id).unwrap_or(false) || t.job == job
            });
            if let Some(rec) = found {
                rec.chm = Some(out_chm.display().to_string());
                rec.updated_at = tasks::now_unix();
                let _ = tasks::save_tasks_to(&path, &store);
            }
        }
        if is_queued_run {
            if let Ok(mut q) = st.queue.lock() {
                q.active_stage = "高度图就绪，启动空地检测…".into();
                let snap = q.snapshot();
                drop(q);
                let _ = app_out.emit("task-queue-update", snap);
            }
        } else {
            let _ = app_out.emit(
                "sidecar-event",
                serde_json::json!({
                    "event": "log",
                    "message": "高度图与林地边界已生成，正在进入空地检测…",
                    "_job": job
                }),
            );
        }

        let next_queue = task_id_opt.clone().map(|tid| (tid, job.clone()));
        if let Err(e) = spawn_detect_process(&app_out, &st, next_params, next_queue) {
            log_line(&format!("任务 {} 检测启动失败：{e}", job));
            update_task_runtime_status(
                &app_out,
                &st,
                task_id_opt.as_deref(),
                &job,
                "error",
                Some(e.clone()),
                None,
                None,
                None,
            );
            if is_queued_run {
                advance_queue_after_spawn_error(&app_out, &st);
            } else {
                let _ = app_out.emit(
                    "sidecar-event",
                    serde_json::json!({
                        "event": "error",
                        "code": "E1001",
                        "message": e,
                        "_job": job
                    }),
                );
            }
        }
    });

    Ok(())
}

/// 启动队列任务（调用统一的自动前置高度图 + 检测内核）。
pub(crate) fn start_queued_job_with_auto_chm(
    app: &tauri::AppHandle,
    state: &Services,
    nj: tasks::QueuedJob,
) -> Result<(), String> {
    start_job_with_auto_chm(app, state, nj.params.clone(), Some((nj.task_id, nj.job)))
}

pub(crate) fn advance_queue_after_spawn_error(app: &tauri::AppHandle, state: &Services) {
    loop {
        let next_job = if let Ok(mut q) = state.queue.lock() {
            q.active = None;
            q.active_pct = 0.0;
            q.active_stage.clear();
            q.completed_batch = q.completed_batch.saturating_add(1);
            let nxt = q.pending.pop_front();
            if let Some(ref j) = nxt {
                q.active = Some(j.clone());
                q.active_stage = "启动中…".into();
            } else {
                q.total_batch = 0;
                q.completed_batch = 0;
            }
            let snap = q.snapshot();
            drop(q);
            let _ = app.emit("task-queue-update", snap);
            nxt
        } else {
            None
        };
        let Some(nj) = next_job else { break };
        match start_queued_job_with_auto_chm(app, state, nj.clone()) {
            Ok(_) => break,
            Err(e) => {
                log_line(&format!("队列任务 {} 启动失败：{e}", nj.task_id));
                update_task_runtime_status(
                    app,
                    state,
                    Some(&nj.task_id),
                    &nj.job,
                    "error",
                    Some(e),
                    None,
                    None,
                    None,
                );
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn update_task_runtime_status(
    app: &tauri::AppHandle,
    state: &Services,
    task_id: Option<&str>,
    job: &str,
    status: &str,
    last_error: Option<String>,
    gaps_path: Option<String>,
    gap_count: Option<u64>,
    total_area_sqm: Option<f64>,
) {
    let _guard = state.tasks_lock.lock();
    let base = data_base(app);
    let path = tasks::tasks_file(&base);
    let mut store = tasks::load_tasks_from(&path);
    let found = store.tasks.iter_mut().find(|t| {
        task_id.map(|id| t.id == id).unwrap_or(false) || t.job == job
    });
    if let Some(rec) = found {
        rec.status = status.to_string();
        rec.last_error = last_error;
        if let Some(g) = gaps_path {
            rec.gaps = Some(g);
        }
        if let Some(gc) = gap_count {
            rec.gap_count = Some(gc);
            if rec.review_total == 0 {
                rec.review_total = gc;
            }
        }
        if let Some(a) = total_area_sqm {
            rec.total_area_sqm = Some(a);
        }
        rec.updated_at = tasks::now_unix();
        let _ = tasks::save_tasks_to(&path, &store);
    }
}

#[tauri::command]
pub(crate) fn run_detect(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    params: serde_json::Value,
) -> Result<String, String> {
    start_job_with_auto_chm(&app, &state, params, None)?;
    Ok("started".into())
}

/// 中途取消（同时覆盖前置高度图生成 `derive` 与分块检测 `detect`）
#[tauri::command]
pub(crate) fn cancel_detect(state: tauri::State<'_, Services>) -> Result<String, String> {
    let mut canceled = false;
    {
        let mut guard = state.detect.lock().map_err(|e| e.to_string())?;
        if let Some(mut child) = guard.take() {
            if let Ok(mut f) = state.detect_canceled.lock() {
                *f = true;
            }
            child.kill().map_err(|e| format!("取消失败：{e}"))?;
            let _ = child.wait();
            canceled = true;
        }
    }
    {
        let mut guard = state.derive.lock().map_err(|e| e.to_string())?;
        if let Some(mut child) = guard.take() {
            if let Ok(mut f) = state.detect_canceled.lock() {
                *f = true;
            }
            child.kill().map_err(|e| format!("取消前置生成失败：{e}"))?;
            let _ = child.wait();
            canceled = true;
        }
    }
    if canceled {
        Ok("已取消".into())
    } else {
        Ok("当前没有运行中的检测".into())
    }
}

/// 前端进来时问一句"是不是有任务在跑"（比如 HMR 重载后要恢复 UI 状态）
#[tauri::command]
pub(crate) fn detect_status(state: tauri::State<'_, Services>) -> bool {
    let d = state.detect.lock().map(|g| g.is_some()).unwrap_or(false);
    let c = state.derive.lock().map(|g| g.is_some()).unwrap_or(false);
    d || c
}

