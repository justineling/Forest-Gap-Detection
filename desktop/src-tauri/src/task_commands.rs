//! 任务中心（Home Page）CRUD、多任务队列命令与一键诊断包导出。

use crate::*;

// ============================================================================
//  任务中心（Home Page）+ 多任务后台检测队列（Tauri 命令）
// ============================================================================

/// 把磁盘上已有的区块结果（output/*-gaps.geojson）与当前 settings.json 影像自动收编进 tasks.json。
/// 记为 running / queued 的任务要不要"自愈"成 done / idle（纯函数，便于单测）。
///
/// - 在队列里：队列负责它的状态，不动；
/// - queued 却不在队列里：上次异常退出的残留 → 自愈；
/// - running 却不在队列里：可能是**单任务检测**正在跑（它本来就不进队列）——
///   本进程里确有检测 / 生成高度图子进程在跑就保留，没有才自愈（2026-12-02 修「检测中」不显示）。
pub(crate) fn should_heal_stale_status(status: &str, in_queue: bool, single_run_busy: bool) -> bool {
    if in_queue {
        return false;
    }
    match status {
        "queued" => true,
        "running" => !single_run_busy,
        _ => false,
    }
}

pub(crate) fn sync_tasks_with_disk(app: &tauri::AppHandle, state: &Services) -> tasks::TaskStore {
    let _guard = state.tasks_lock.lock();
    let data = data_base(app);
    let path = tasks::tasks_file(&data);
    let mut store = tasks::load_tasks_from(&path);
    let mut changed = false;

    // 1) 收编磁盘上已有结果文件的区块（跳过用户已主动移除的任务）
    for blk in block_infos(app) {
        let img = blk.image.clone().unwrap_or_default();
        if store.is_dismissed(&blk.job, &img) {
            continue;
        }
        let exists = store.tasks.iter().any(|t| {
            t.job == blk.job || (!img.is_empty() && tasks::same_path_str(&t.image, &img))
        });
        if !exists {
            let display_name = Path::new(&img)
                .file_stem()
                .map(|s| s.to_string_lossy().to_string())
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| blk.job.clone());
            let id = tasks::alloc_task_id(&store.tasks, &blk.job);
            store.tasks.push(tasks::TaskRecord {
                id,
                name: display_name,
                job: blk.job.clone(),
                image: img,
                gaps: Some(blk.gaps.clone()),
                chm: blk.chm.clone(),
                notes: None,
                status: "done".into(),
                last_error: None,
                gap_count: None,
                total_area_sqm: None,
                reviewed_count: 0,
                review_total: 0,
                exported_at: 0,
                created_at: if blk.modified > 0 { blk.modified } else { tasks::now_unix() },
                updated_at: if blk.modified > 0 { blk.modified } else { tasks::now_unix() },
                detect_params: None,
                roi_geojson: None,
                zones_geojson: None,
                field_planted_count: 0,
                field_total_count: 0,
                field_checkin_path: None,
            });
            changed = true;
        }
    }

    // 2) 收编当前 settings.json 里已选但尚未跑过检测的影像（同样尊重用户移除记录）
    if let Some(cur_img) = resolve_image(app) {
        let cur_str = cur_img.display().to_string();
        let exists = store.tasks.iter().any(|t| tasks::same_path_str(&t.image, &cur_str));
        if !exists {
            if let Ok(job) = job_id_for_output(&data, &cur_img) {
                if !store.is_dismissed(&job, &cur_str) {
                    let gaps_p = job_gaps_path(&data, &job);
                    let has_gaps = gaps_p.is_file();
                    let chm_p = usable_chm(&data, &job, &cur_img);
                    let name = cur_img
                        .file_stem()
                        .map(|s| s.to_string_lossy().to_string())
                        .unwrap_or_else(|| job.clone());
                    let now = tasks::now_unix();
                    let id = tasks::alloc_task_id(&store.tasks, &job);
                    store.tasks.push(tasks::TaskRecord {
                        id,
                        name,
                        job,
                        image: cur_str,
                        gaps: if has_gaps { Some(gaps_p.display().to_string()) } else { None },
                        chm: chm_p.map(|p| p.display().to_string()),
                        notes: None,
                        status: if has_gaps { "done".into() } else { "idle".into() },
                        last_error: None,
                        gap_count: None,
                        total_area_sqm: None,
                        reviewed_count: 0,
                        review_total: 0,
                        exported_at: 0,
                        created_at: now,
                        updated_at: now,
                        detect_params: None,
                        roi_geojson: None,
                        zones_geojson: None,
                        field_planted_count: 0,
                        field_total_count: 0,
                        field_checkin_path: None,
                    });
                    changed = true;
                }
            }
        }
    }

    // 3) 自愈：若某任务曾记为 running/queued 但重启后队列为空，恢复为 done/idle
    //
    // ⚠️ 2026-12-02 用户反馈：在任务里点「开始检测」（单任务，不走队列）后回到任务中心，卡片不显示「检测中」。
    //    原因：单任务检测把状态写成 running，但它**不在队列里**，于是每次刷新列表都被这里当成
    //    "上次异常退出的残留"改回 done / idle。现在先看本进程里是否真有检测 / 生成高度图的子进程在跑——
    //    在跑就保留 running（同一时刻只允许一个检测，所以记为 running 的就是它）；没在跑才自愈。
    let single_run_busy = state.detect.lock().map(|g| g.is_some()).unwrap_or(false)
        || state.derive.lock().map(|g| g.is_some()).unwrap_or(false);
    let q_guard = state.queue.lock().ok();
    for rec in &mut store.tasks {
        let in_q = q_guard
            .as_ref()
            .map(|q| q.contains(&rec.id))
            .unwrap_or(false);
        if should_heal_stale_status(&rec.status, in_q, single_run_busy) {
            let has_gaps = rec
                .gaps
                .as_ref()
                .map(|g| Path::new(g).is_file())
                .unwrap_or_else(|| job_gaps_path(&data, &rec.job).is_file());
            rec.status = if has_gaps { "done".into() } else { "idle".into() };
            changed = true;
        }
        // 自动发现新生成的 chm / gaps
        if rec.gaps.is_none() {
            let gp = job_gaps_path(&data, &rec.job);
            if gp.is_file() {
                rec.gaps = Some(gp.display().to_string());
                if rec.status == "idle" {
                    rec.status = "done".into();
                }
                changed = true;
            }
        }
        if rec.chm.is_none() && !rec.image.is_empty() {
            if let Some(cp) = usable_chm(&data, &rec.job, Path::new(&rec.image)) {
                rec.chm = Some(cp.display().to_string());
                changed = true;
            }
        }
    }
    drop(q_guard);

    if changed {
        let _ = tasks::save_tasks_to(&path, &store);
    }
    store
}

pub(crate) fn build_task_view(
    data: &Path,
    rec: &tasks::TaskRecord,
    cur_img: Option<&Path>,
    q: &tasks::QueueState,
) -> tasks::TaskView {
    let img_path = Path::new(&rec.image);
    let image_exists = !rec.image.is_empty() && img_path.is_file();
    let gaps_path = rec
        .gaps
        .as_ref()
        .map(PathBuf::from)
        .unwrap_or_else(|| job_gaps_path(data, &rec.job));
    let gaps_exists = gaps_path.is_file();
    let chm_path = rec
        .chm
        .as_ref()
        .map(PathBuf::from)
        .unwrap_or_else(|| job_chm_path(data, &rec.job));
    let chm_exists = chm_path.is_file();
    let has_dsm = image_exists && find_companion(img_path.parent(), data, "dsm.tif").is_some();
    let current = cur_img
        .map(|ci| image_exists && same_file_path(ci, img_path))
        .unwrap_or(false);
    let qpos = q.position_of(&rec.id);
    let (progress_pct, progress_stage) = if qpos == Some(0) {
        (Some(q.active_pct), Some(q.active_stage.clone()))
    } else if qpos.is_some() {
        (Some(0.0), Some("排队等待".to_string()))
    } else {
        (None, None)
    };
    let live_status = match qpos {
        Some(0) => "running".to_string(),
        Some(_) => "queued".to_string(),
        None => rec.status.clone(),
    };
    tasks::TaskView {
        id: rec.id.clone(),
        name: rec.name.clone(),
        job: rec.job.clone(),
        image: rec.image.clone(),
        gaps: if gaps_exists {
            Some(gaps_path.display().to_string())
        } else {
            rec.gaps.clone()
        },
        chm: if chm_exists {
            Some(chm_path.display().to_string())
        } else {
            rec.chm.clone()
        },
        notes: rec.notes.clone(),
        status: live_status,
        last_error: rec.last_error.clone(),
        gap_count: rec.gap_count,
        total_area_sqm: rec.total_area_sqm,
        reviewed_count: rec.reviewed_count,
        review_total: rec.review_total,
        exported_at: rec.exported_at,
        created_at: rec.created_at,
        updated_at: rec.updated_at,
        image_exists,
        gaps_exists,
        chm_exists,
        has_dsm,
        current,
        queue_position: qpos,
        progress_pct,
        progress_stage,
        detect_params: rec.detect_params.clone(),
        roi_geojson: rec.roi_geojson.clone(),
        zones_geojson: rec.zones_geojson.clone(),
        field_planted_count: rec.field_planted_count,
        field_total_count: rec.field_total_count,
        field_checkin_path: rec
            .field_checkin_path
            .as_ref()
            .filter(|p| Path::new(p).is_file())
            .cloned()
            .or_else(|| {
                let p = job_checkin_path(data, &rec.job);
                if p.is_file() {
                    return Some(p.display().to_string());
                }
                let legacy = output_dir(data).join(format!("{}-checkin.json", rec.job));
                if legacy.is_file() {
                    Some(legacy.display().to_string())
                } else {
                    None
                }
            }),
    }
}

#[tauri::command]
pub(crate) fn list_tasks(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
) -> Vec<tasks::TaskView> {
    let store = sync_tasks_with_disk(&app, &state);
    let data = data_base(&app);
    let cur_img = resolve_image(&app);
    let q = state.queue.lock().unwrap_or_else(|e| e.into_inner());
    let mut views: Vec<tasks::TaskView> = store
        .tasks
        .iter()
        .map(|r| build_task_view(&data, r, cur_img.as_deref(), &q))
        .collect();
    // 排序：运行中/排队中优先，其余按最近更新倒序
    views.sort_by(|a, b| {
        let rank = |t: &tasks::TaskView| -> u8 {
            match t.queue_position {
                Some(0) => 0,
                Some(_) => 1,
                None => 2,
            }
        };
        rank(a)
            .cmp(&rank(b))
            .then(a.queue_position.cmp(&b.queue_position))
            .then(b.updated_at.cmp(&a.updated_at))
            .then(a.name.cmp(&b.name))
    });
    views
}

#[tauri::command]
pub(crate) fn create_task(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    image: String,
    name: Option<String>,
    gaps: Option<String>,
    notes: Option<String>,
) -> Result<tasks::TaskView, String> {
    let img_pb = PathBuf::from(image.trim());
    if !img_pb.is_file() {
        return Err(format!("影像文件不存在：{}", img_pb.display()));
    }
    let data = data_base(&app);
    let job = job_id_for_output(&data, &img_pb)?;

    let _guard = state.tasks_lock.lock();
    let path = tasks::tasks_file(&data);
    let mut store = tasks::load_tasks_from(&path);
    store.undismiss(&job, &img_pb.display().to_string());

    // 若已存在指向同一影像的任务，直接更新并返回（避免重复建卡）
    if let Some(existing) = store
        .tasks
        .iter_mut()
        .find(|t| tasks::same_path_str(&t.image, &image))
    {
        if let Some(n) = name.filter(|s| !s.trim().is_empty()) {
            existing.name = n.trim().to_string();
        }
        if let Some(g) = gaps.filter(|s| !s.trim().is_empty()) {
            existing.gaps = Some(g);
            existing.status = "done".into();
        }
        if notes.is_some() {
            existing.notes = notes;
        }
        existing.updated_at = tasks::now_unix();
        let rec_clone = existing.clone();
        tasks::save_tasks_to(&path, &store)?;
        let cur_img = resolve_image(&app);
        let q = state.queue.lock().unwrap_or_else(|e| e.into_inner());
        return Ok(build_task_view(&data, &rec_clone, cur_img.as_deref(), &q));
    }

    let id = tasks::alloc_task_id(&store.tasks, &job);
    let display_name = name
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| img_pb.file_stem().map(|s| s.to_string_lossy().to_string()))
        .unwrap_or_else(|| job.clone());
    let gaps_resolved = gaps
        .filter(|s| !s.trim().is_empty() && Path::new(s.trim()).is_file())
        .or_else(|| {
            let gp = job_gaps_path(&data, &job);
            if gp.is_file() {
                Some(gp.display().to_string())
            } else {
                None
            }
        });
    let chm_resolved = usable_chm(&data, &job, &img_pb).map(|p| p.display().to_string());
    let has_gaps = gaps_resolved.is_some();
    let now = tasks::now_unix();
    let rec = tasks::TaskRecord {
        id,
        name: display_name,
        job,
        image: img_pb.display().to_string(),
        gaps: gaps_resolved,
        chm: chm_resolved,
        notes: notes.filter(|s| !s.trim().is_empty()),
        status: if has_gaps { "done".into() } else { "idle".into() },
        last_error: None,
        gap_count: None,
        total_area_sqm: None,
        reviewed_count: 0,
        review_total: 0,
        exported_at: 0,
        created_at: now,
        updated_at: now,
        detect_params: None,
        roi_geojson: None,
        zones_geojson: None,
        field_planted_count: 0,
        field_total_count: 0,
        field_checkin_path: None,
    };
    store.tasks.push(rec.clone());
    tasks::save_tasks_to(&path, &store)?;
    let cur_img = resolve_image(&app);
    let q = state.queue.lock().unwrap_or_else(|e| e.into_inner());
    Ok(build_task_view(&data, &rec, cur_img.as_deref(), &q))
}

#[allow(clippy::too_many_arguments)]
#[tauri::command]
pub(crate) fn update_task(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_id: String,
    name: Option<String>,
    notes: Option<String>,
    reviewed_count: Option<u64>,
    review_total: Option<u64>,
    exported_at: Option<u64>,
    gap_count: Option<u64>,
    total_area_sqm: Option<f64>,
    detect_params: Option<serde_json::Value>,
    clear_detect_params: Option<bool>,
    roi_geojson: Option<serde_json::Value>,
    clear_roi: Option<bool>,
    zones_geojson: Option<serde_json::Value>,
    clear_zones: Option<bool>,
) -> Result<tasks::TaskView, String> {
    let _guard = state.tasks_lock.lock();
    let data = data_base(&app);
    let path = tasks::tasks_file(&data);
    let mut store = tasks::load_tasks_from(&path);
    let rec = store
        .tasks
        .iter_mut()
        .find(|t| t.id == task_id || t.job == task_id)
        .ok_or_else(|| format!("找不到任务：{task_id}"))?;
    if let Some(n) = name {
        let trimmed = n.trim();
        if !trimmed.is_empty() {
            rec.name = trimmed.to_string();
        }
    }
    if let Some(nt) = notes {
        rec.notes = if nt.trim().is_empty() { None } else { Some(nt) };
    }
    if let Some(rc) = reviewed_count {
        rec.reviewed_count = rc;
    }
    if let Some(rt) = review_total {
        rec.review_total = rt;
    }
    if let Some(ea) = exported_at {
        rec.exported_at = ea;
    }
    if let Some(gc) = gap_count {
        rec.gap_count = Some(gc);
    }
    if let Some(ta) = total_area_sqm {
        rec.total_area_sqm = Some(ta);
    }
    if clear_detect_params == Some(true) {
        rec.detect_params = None;
    } else if let Some(dp) = detect_params {
        rec.detect_params = if dp.is_null() { None } else { Some(dp) };
    }
    if clear_roi == Some(true) {
        rec.roi_geojson = None;
    } else if let Some(roi) = roi_geojson {
        rec.roi_geojson = if roi.is_null() { None } else { Some(roi) };
    }
    // 人工分区：空集合等同于清掉，tasks.json 里不留一个空壳
    if clear_zones == Some(true) {
        rec.zones_geojson = None;
    } else if let Some(z) = zones_geojson {
        rec.zones_geojson = if tasks::zones_non_empty(&z) { Some(z) } else { None };
    }
    rec.updated_at = tasks::now_unix();
    let cloned = rec.clone();
    tasks::save_tasks_to(&path, &store)?;
    let cur_img = resolve_image(&app);
    let q = state.queue.lock().unwrap_or_else(|e| e.into_inner());
    Ok(build_task_view(&data, &cloned, cur_img.as_deref(), &q))
}

/// 用户从向导/工作区显式重新选择某张影像时，清除它在任务中心的移除标记。
pub(crate) fn undismiss_task(
    app: &tauri::AppHandle,
    state: &Services,
    job: &str,
    image: &str,
) {
    let _guard = state.tasks_lock.lock();
    let data = data_base(app);
    let path = tasks::tasks_file(&data);
    if !path.is_file() {
        return;
    }
    let mut store = tasks::load_tasks_from(&path);
    if store.is_dismissed(job, image) {
        store.undismiss(job, image);
        let _ = tasks::save_tasks_to(&path, &store);
    }
}

/// 安全删除指定区块的输出目录 `output/<job>/`（严禁触碰 `_baseline` 等系统保留目录或越界路径）。
pub(crate) fn remove_job_output_dir_safe(data: &Path, job: &str) -> Result<bool, String> {
    let trimmed = job.trim();
    if trimmed.is_empty()
        || trimmed.contains('/')
        || trimmed.contains('\\')
        || trimmed.contains("..")
        || trimmed == "."
    {
        return Err(format!("非法区块目录名，拒绝删除：{job}"));
    }
    if is_reserved_output_subdir(trimmed) {
        return Err(format!("系统保留目录不允许删除：{trimmed}"));
    }
    let out_root = output_dir(data);
    let dir = job_dir(data, trimmed);
    if dir.parent() != Some(out_root.as_path()) {
        return Err(format!("区块目录不在 output/ 下，拒绝删除：{}", dir.display()));
    }
    if !dir.exists() {
        return Ok(false);
    }
    if !dir.is_dir() {
        return Err(format!("目标不是目录，拒绝删除：{}", dir.display()));
    }
    std::fs::remove_dir_all(&dir)
        .map_err(|e| format!("删除输出目录失败（{}）：{e}", dir.display()))?;
    Ok(true)
}

#[tauri::command]
pub(crate) fn delete_task(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_id: String,
    delete_outputs: Option<bool>,
) -> Result<bool, String> {
    {
        let q = state.queue.lock().unwrap_or_else(|e| e.into_inner());
        if q.contains(&task_id) {
            return Err("该任务正在队列中运行或等待，请先取消后再移除".into());
        }
    }
    let _guard = state.tasks_lock.lock();
    let data = data_base(&app);
    let path = tasks::tasks_file(&data);
    let mut store = tasks::load_tasks_from(&path);
    let removed: Vec<(String, String)> = store
        .tasks
        .iter()
        .filter(|t| t.id == task_id)
        .map(|t| (t.job.clone(), t.image.clone()))
        .collect();
    let before = store.tasks.len();
    store.tasks.retain(|t| t.id != task_id);
    if store.tasks.len() < before {
        for (job, image) in &removed {
            store.dismiss(job, image);
        }
        tasks::save_tasks_to(&path, &store)?;

        if delete_outputs.unwrap_or(false) {
            for (job, _) in &removed {
                let shared = store
                    .tasks
                    .iter()
                    .any(|t| !job.trim().is_empty() && t.job.eq_ignore_ascii_case(job));
                if shared || job.trim().is_empty() {
                    continue;
                }
                let dir = job_dir(&data, job);
                let canon_dir = std::fs::canonicalize(&dir).ok();
                if remove_job_output_dir_safe(&data, job)? {
                    log_line(&format!("已随任务移除清理输出目录：output/{job}/"));
                }
                // 若当前激活配置正指向刚删除目录内的 gaps/chm，一并清空避免悬空路径
                let mut cfg = load_config();
                let mut cfg_changed = false;
                let in_deleted_dir = |raw: &Option<String>| -> bool {
                    let Some(s) = raw.as_deref() else { return false };
                    let p = Path::new(s);
                    if p.starts_with(&dir) {
                        return true;
                    }
                    if let (Some(cd), Ok(cp)) = (&canon_dir, std::fs::canonicalize(p)) {
                        return cp.starts_with(cd);
                    }
                    !p.exists() && s.to_lowercase().contains(&dir.to_string_lossy().to_lowercase())
                };
                if in_deleted_dir(&cfg.gaps) {
                    cfg.gaps = None;
                    cfg_changed = true;
                }
                if in_deleted_dir(&cfg.chm) {
                    cfg.chm = None;
                    cfg_changed = true;
                }
                if cfg_changed {
                    let _ = save_config(&cfg);
                }
            }
        }
        return Ok(true);
    }
    Ok(false)
}

/// 打开指定任务进入工作区（无论该任务是否已跑过检测均可打开）。
#[tauri::command]
pub(crate) fn open_task(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_id: String,
) -> Result<AppStatus, String> {
    let data = data_base(&app);
    let store = sync_tasks_with_disk(&app, &state);
    let rec = store
        .tasks
        .iter()
        .find(|t| t.id == task_id || t.job == task_id)
        .ok_or_else(|| format!("找不到任务：{task_id}"))?
        .clone();

    let img = PathBuf::from(&rec.image);
    if !img.is_file() {
        return Err(format!(
            "任务「{}」的影像文件不存在：{}\n请确认磁盘/路径是否已被移动。",
            rec.name, rec.image
        ));
    }

    let mut cfg = load_config();
    let same_img = cfg
        .image
        .as_ref()
        .map(|old| same_file_path(Path::new(old), &img))
        .unwrap_or(false);
    cfg.image = Some(img.display().to_string());
    if !same_img {
        cfg.tile_source = None;
    }
    let gaps_path = rec
        .gaps
        .as_ref()
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| {
            let gp = job_gaps_path(&data, &rec.job);
            if gp.is_file() { Some(gp) } else { None }
        });
    cfg.gaps = gaps_path.map(|p| p.display().to_string());
    cfg.chm = usable_chm(&data, &rec.job, &img).map(|p| p.display().to_string());
    save_config(&cfg)?;
    log_line(&format!("打开任务 → {}（job={}）", rec.name, rec.job));
    commit_data_config(&app, &state)
}

/// 批量把多个任务加入后台串行检测队列。
#[tauri::command]
pub(crate) fn enqueue_detect_tasks(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_ids: Vec<String>,
    params_overrides: Option<serde_json::Value>,
) -> Result<tasks::QueueStatus, String> {
    if task_ids.is_empty() {
        return Err("请至少选择一个要运行的任务".into());
    }
    let store = sync_tasks_with_disk(&app, &state);

    let mut to_add: Vec<tasks::QueuedJob> = Vec::new();
    for tid in &task_ids {
        let Some(rec) = store.tasks.iter().find(|t| &t.id == tid) else {
            return Err(format!("找不到任务：{tid}"));
        };
        if !Path::new(&rec.image).is_file() {
            return Err(format!("任务「{}」的影像不存在：{}", rec.name, rec.image));
        }
        let merged = tasks::merge_task_detect_params(
            &rec.image,
            rec.detect_params.as_ref(),
            rec.roi_geojson.as_ref(),
            rec.zones_geojson.as_ref(),
            params_overrides.as_ref(),
        );
        to_add.push(tasks::QueuedJob {
            task_id: rec.id.clone(),
            job: rec.job.clone(),
            task_name: rec.name.clone(),
            params: merged,
        });
    }

    let mut start_now: Option<tasks::QueuedJob> = None;
    let snap = {
        let mut q = state.queue.lock().map_err(|e| e.to_string())?;
        // 如果当前已有非队列单任务在跑，禁止抢槽
        let raw_busy = state.detect.lock().map(|g| g.is_some()).unwrap_or(false);
        if raw_busy && q.active.is_none() {
            return Err("当前已有单任务检测正在运行，请等它完成后再启动批量队列".into());
        }
        let mut added_count = 0usize;
        for item in to_add {
            if q.contains(&item.task_id) {
                continue;
            }
            if q.active.is_none() && start_now.is_none() {
                q.active = Some(item.clone());
                q.active_pct = 0.0;
                q.active_stage = "启动中…".into();
                start_now = Some(item);
            } else {
                q.pending.push_back(item);
            }
            added_count += 1;
        }
        q.total_batch = q.total_batch.saturating_add(added_count);
        q.snapshot()
    };

    // 更新等待中任务状态
    for item in &snap.pending {
        update_task_runtime_status(
            &app,
            &state,
            Some(&item.task_id),
            &item.job,
            "queued",
            None,
            None,
            None,
            None,
        );
    }

    let _ = app.emit("task-queue-update", snap.clone());

    if let Some(first) = start_now {
        if let Err(e) = start_queued_job_with_auto_chm(&app, &state, first.clone()) {
            update_task_runtime_status(
                &app,
                &state,
                Some(&first.task_id),
                &first.job,
                "error",
                Some(e.clone()),
                None,
                None,
                None,
            );
            advance_queue_after_spawn_error(&app, &state);
            return Err(e);
        }
    }

    let final_snap = state.queue.lock().map(|q| q.snapshot()).unwrap_or(snap);
    Ok(final_snap)
}

/// 取消队列中的单个任务或清空整个队列（task_id 为 None 时全部取消）。
#[tauri::command]
pub(crate) fn cancel_queue_task(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_id: Option<String>,
) -> Result<tasks::QueueStatus, String> {
    let mut kill_active = false;
    let mut canceled_pending: Vec<(String, String)> = Vec::new();
    let snap = {
        let mut q = state.queue.lock().map_err(|e| e.to_string())?;
        match task_id {
            None => {
                for p in q.pending.drain(..) {
                    canceled_pending.push((p.task_id, p.job));
                }
                if let Some(ref a) = q.active {
                    q.canceling_id = Some(a.task_id.clone());
                    kill_active = true;
                } else {
                    q.total_batch = 0;
                    q.completed_batch = 0;
                }
            }
            Some(ref tid) => {
                if q.active.as_ref().map(|a| &a.task_id == tid).unwrap_or(false) {
                    q.canceling_id = Some(tid.clone());
                    kill_active = true;
                } else {
                    let before = q.pending.len();
                    let mut kept = std::collections::VecDeque::with_capacity(before);
                    while let Some(p) = q.pending.pop_front() {
                        if &p.task_id == tid {
                            canceled_pending.push((p.task_id, p.job));
                        } else {
                            kept.push_back(p);
                        }
                    }
                    q.pending = kept;
                    if canceled_pending.len() > 0 && q.total_batch > 0 {
                        q.total_batch = q.total_batch.saturating_sub(canceled_pending.len());
                    }
                }
            }
        }
        q.snapshot()
    };

    for (tid, job) in canceled_pending {
        update_task_runtime_status(&app, &state, Some(&tid), &job, "canceled", None, None, None, None);
    }
    if kill_active {
        if let Ok(mut guard) = state.detect.lock() {
            if let Some(mut child) = guard.take() {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
        if let Ok(mut guard) = state.derive.lock() {
            if let Some(mut child) = guard.take() {
                let _ = child.kill();
                let _ = child.wait();
            }
        }
    }
    let _ = app.emit("task-queue-update", snap.clone());
    Ok(snap)
}

#[tauri::command]
pub(crate) fn get_queue_status(state: tauri::State<'_, Services>) -> tasks::QueueStatus {
    state
        .queue
        .lock()
        .map(|q| q.snapshot())
        .unwrap_or(tasks::QueueStatus {
            running: false,
            active: None,
            pending: vec![],
            total_batch: 0,
            completed_batch: 0,
        })
}

/// 一键导出排障诊断包（.zip）：打包环境摘要、配置快照、app.log 尾部与瓦片服务日志。
#[tauri::command]
pub(crate) fn export_diagnostic_bundle(app: tauri::AppHandle) -> Result<serde_json::Value, String> {
    let backend = resolve_backend(&app).ok_or("找不到后端（打包运行时与 .venv 都不存在）")?;
    let base = data_base(&app);
    let data_root = bundled_data_root(&app);

    // 把内存环形缓冲 TILE_LOG 落到临时文件供 diag_bundle.py 打包
    let tmp_tile_log = std::env::temp_dir().join(format!(
        "fgd-tile-log-{}-{}.txt",
        std::process::id(),
        tasks::now_unix()
    ));
    let tile_lines = TILE_LOG
        .lock()
        .map(|b| b.join("\n"))
        .unwrap_or_default();
    let _ = std::fs::write(&tmp_tile_log, tile_lines);

    // 定位 app.log（与 log_line 一致：%LOCALAPPDATA%\fgd\logs\app.log）
    let app_log = std::env::var("LOCALAPPDATA")
        .ok()
        .map(|l| PathBuf::from(l).join("fgd").join("logs").join("app.log"))
        .filter(|p| p.is_file())
        .or_else(|| {
            let p = base.join("logs").join("app.log");
            if p.is_file() { Some(p) } else { None }
        });

    let mut args: Vec<String> = Vec::new();
    if let Backend::Dev { root, .. } = &backend {
        let script = root.join("scripts").join("diag_bundle.py");
        if !script.exists() {
            let _ = std::fs::remove_file(&tmp_tile_log);
            return Err(format!("找不到 {}", script.display()));
        }
        args.push(script.to_string_lossy().to_string());
    } else {
        args.push("--diag-bundle".into());
    }
    args.push("--data-root".into());
    args.push(base.to_string_lossy().to_string());
    args.push("--port".into());
    args.push(active_port().to_string());
    args.push("--tile-log-file".into());
    args.push(tmp_tile_log.to_string_lossy().to_string());
    args.push("--backend".into());
    args.push(backend.describe());
    if let Some(lp) = app_log {
        args.push("--app-log".into());
        args.push(lp.to_string_lossy().to_string());
    }

    let out = build_command(&backend, &args, &data_root)
        .output()
        .map_err(|e| format!("运行诊断包打包脚本失败：{e}"))?;
    let _ = std::fs::remove_file(&tmp_tile_log);

    if !out.status.success() {
        let err = String::from_utf8_lossy(&out.stderr);
        return Err(format!("导出诊断包失败：{}", clip_chars(err.trim(), 240)));
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let last_line = text
        .lines()
        .rev()
        .find(|l| l.trim().starts_with('{'))
        .unwrap_or("");
    let parsed = serde_json::from_str::<serde_json::Value>(last_line)
        .map_err(|e| format!("解析诊断包结果失败：{e}"))?;
    log_line(&format!(
        "已导出排障诊断包：{}",
        parsed.get("zip").and_then(|v| v.as_str()).unwrap_or("")
    ));
    Ok(parsed)
}

/// 保存外业手机回传的补种打卡验收 JSON 到对应任务，并更新任务卡片的外业进度字段。
#[tauri::command]
pub(crate) fn save_task_checkin(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_id: String,
    checkin_json: String,
    planted_count: u64,
    total_count: u64,
) -> Result<tasks::TaskView, String> {
    let _guard = state.tasks_lock.lock();
    let data = data_base(&app);
    let path = tasks::tasks_file(&data);
    let mut store = tasks::load_tasks_from(&path);
    let rec = store
        .tasks
        .iter_mut()
        .find(|t| t.id == task_id || t.job == task_id)
        .ok_or_else(|| format!("找不到任务：{task_id}"))?;

    let dst = job_checkin_path(&data, &rec.job);
    let out_dir = dst
        .parent()
        .map(Path::to_path_buf)
        .unwrap_or_else(|| output_dir(&data));
    std::fs::create_dir_all(&out_dir).map_err(|e| format!("创建输出目录失败：{e}"))?;
    let tmp = out_dir.join(format!("{}-checkin.json.tmp", rec.job));
    std::fs::write(&tmp, checkin_json.as_bytes()).map_err(|e| format!("写入验收临时文件失败：{e}"))?;
    std::fs::rename(&tmp, &dst).map_err(|e| format!("保存外业验收文件失败：{e}"))?;

    rec.field_planted_count = planted_count;
    rec.field_total_count = total_count;
    rec.field_checkin_path = Some(dst.display().to_string());
    rec.updated_at = tasks::now_unix();
    let updated = rec.clone();
    tasks::save_tasks_to(&path, &store)?;
    log_line(&format!(
        "已导入外业补种验收：{}（{}/{}）→ {}",
        updated.name,
        planted_count,
        total_count,
        dst.display()
    ));

    let cur_img = resolve_image(&app);
    let q = state.queue.lock().unwrap_or_else(|e| e.into_inner());
    Ok(build_task_view(&data, &updated, cur_img.as_deref(), &q))
}

/// 读取指定任务已保存的外业补种验收 JSON（若尚未导入则返回 None）。
#[tauri::command]
pub(crate) fn load_task_checkin(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    task_id: String,
) -> Result<Option<String>, String> {
    let _guard = state.tasks_lock.lock();
    let data = data_base(&app);
    let path = tasks::tasks_file(&data);
    let store = tasks::load_tasks_from(&path);
    let Some(rec) = store.tasks.iter().find(|t| t.id == task_id || t.job == task_id) else {
        return Ok(None);
    };
    let candidate = rec
        .field_checkin_path
        .as_ref()
        .map(PathBuf::from)
        .filter(|p| p.is_file())
        .or_else(|| {
            let p = job_checkin_path(&data, &rec.job);
            p.is_file().then_some(p)
        })
        .unwrap_or_else(|| output_dir(&data).join(format!("{}-checkin.json", rec.job)));
    if !candidate.is_file() {
        return Ok(None);
    }
    let text = std::fs::read_to_string(&candidate)
        .map_err(|e| format!("读取外业验收文件失败：{e}"))?;
    Ok(Some(text))
}

/// 多期航拍变化监测：调用 Python `change_detect.py` 对比一期与二期结果，产出变化 GeoJSON 与管理层报告。
#[allow(clippy::too_many_arguments)]
#[tauri::command]
pub(crate) async fn run_change_detect(
    app: tauri::AppHandle,
    baseline_gaps: String,
    followup_gaps: String,
    baseline_label: Option<String>,
    followup_label: Option<String>,
    checkin_path: Option<String>,
    planting_points_path: Option<String>,
    lang: Option<String>,
) -> Result<serde_json::Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let backend = resolve_backend(&app).ok_or("找不到后端（打包运行时与 .venv 都不存在）")?;
        let base = data_base(&app);
        let data_root = bundled_data_root(&app);

        if !Path::new(&baseline_gaps).is_file() {
            return Err(format!("一期基准结果文件不存在：{baseline_gaps}"));
        }
        if !Path::new(&followup_gaps).is_file() {
            return Err(format!("二期复飞结果文件不存在：{followup_gaps}"));
        }

        let outdir = output_dir(&base)
            .join("change-compare")
            .join(format!("compare-{}", tasks::now_unix()));

        let mut args: Vec<String> = Vec::new();
        if let Backend::Dev { root, .. } = &backend {
            let script = root.join("scripts").join("change_detect.py");
            if !script.exists() {
                return Err(format!("找不到 {}", script.display()));
            }
            args.push(script.to_string_lossy().to_string());
        } else {
            args.push("--change-detect".into());
        }
        args.push("--baseline".into());
        args.push(baseline_gaps);
        args.push("--followup".into());
        args.push(followup_gaps);
        args.push("--outdir".into());
        args.push(outdir.to_string_lossy().to_string());
        if let Some(lbl) = baseline_label.filter(|s| !s.trim().is_empty()) {
            args.push("--baseline-label".into());
            args.push(lbl);
        }
        if let Some(lbl) = followup_label.filter(|s| !s.trim().is_empty()) {
            args.push("--followup-label".into());
            args.push(lbl);
        }
        if let Some(cp) = checkin_path.filter(|s| !s.trim().is_empty() && Path::new(s).is_file()) {
            args.push("--checkin".into());
            args.push(cp);
        }
        if let Some(pp) =
            planting_points_path.filter(|s| !s.trim().is_empty() && Path::new(s).is_file())
        {
            args.push("--planting-points".into());
            args.push(pp);
        }
        let lang_val = match lang.as_deref() {
            Some("en") => "en",
            _ => "zh",
        };
        args.push("--lang".into());
        args.push(lang_val.into());

        let out = build_command(&backend, &args, &data_root)
            .output()
            .map_err(|e| format!("运行多期变化检测脚本失败：{e}"))?;
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr);
            return Err(format!("多期变化检测失败：{}", clip_chars(err.trim(), 280)));
        }
        let text = String::from_utf8_lossy(&out.stdout);
        let last_line = text
            .lines()
            .rev()
            .find(|l| l.trim().starts_with('{'))
            .unwrap_or("");
        let parsed = serde_json::from_str::<serde_json::Value>(last_line)
            .map_err(|e| format!("解析变化检测结果失败：{e}"))?;
        log_line(&format!(
            "已完成多期变化监测：报告 {}",
            parsed.get("report").and_then(|v| v.as_str()).unwrap_or("")
        ));
        Ok(parsed)
    })
    .await
    .map_err(|e| format!("多期变化检测任务异常：{e}"))?
}

