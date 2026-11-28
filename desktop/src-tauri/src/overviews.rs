//! 影像金字塔（overviews）体检、后台构建与瓦片服务重启命令。

use crate::*;

/// 是否正在建金字塔。
///
/// 为什么要这个互斥：建一次要 2~3 分钟，用户很容易连点两下按钮。两个进程会写
/// **同一个** `output/.tile-cache/<名>.tif.part`（原子写入用的是固定名），
/// 互相覆盖成坏文件。前端下一轮会禁用按钮，但后端不能把正确性寄托在 UI 上。
pub(crate) static OVERVIEW_BUILDING: AtomicBool = AtomicBool::new(false);

/// 离开作用域时复位 `OVERVIEW_BUILDING` —— 提前 `return`、`?` 传播、panic 都能覆盖到。
pub(crate) struct OverviewBuildGuard;

impl Drop for OverviewBuildGuard {
    fn drop(&mut self) {
        OVERVIEW_BUILDING.store(false, Ordering::SeqCst);
    }
}


/// 影像的「加速结构体检」结果（`--overviews-only --dry-run` 的 plan 事件）。
///
/// 字段名与 `scripts/tile_server.py::overview_plan()` 返回的键**逐字一致** ——
/// 这里派生 `Deserialize`，改一个名字就会立刻报"字段不完整"，
/// 比手工逐个 `get()` 更能防住两边悄悄分叉。
#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct OverviewPlan {
    /// none | ovr | copy | inplace | error
    pub(crate) action: String,
    /// 给用户看的一句话（"已有金字塔，无需处理" 等）
    pub(crate) why: String,
    pub(crate) has_overviews: bool,
    pub(crate) size_bytes: u64,
    pub(crate) need_bytes: u64,
    pub(crate) free_bytes: u64,
    pub(crate) enough_space: bool,
    /// 额外文件会落在哪个目录（copy 是 output/.tile-cache，其余是影像旁边）
    pub(crate) target_dir: String,
    /// 有没有 gdaladdo（有它就能只占 1/3 磁盘）。python 侧是 `str | null`
    pub(crate) gdaladdo: Option<String>,
    /// 会不会改动用户的原始文件（只有 inplace 是 true）
    pub(crate) touches_source: bool,
}

/// 一次 `--overviews-only` 子进程跑完的产物。
pub(crate) struct OverviewRun {
    /// stdout 上解析出来的所有 JSON 事件（plan / done）
    pub(crate) events: Vec<serde_json::Value>,
    pub(crate) stderr: String,
    pub(crate) success: bool,
    pub(crate) code: Option<i32>,
}

impl OverviewRun {
    /// 取最后一个指定名字的事件（中途可能有多条，只关心最后一条）
    fn last(&self, name: &str) -> Option<&serde_json::Value> {
        self.events
            .iter()
            .rev()
            .find(|v| v.get("event").and_then(|e| e.as_str()) == Some(name))
    }
}

/// 跑一次 `--overviews-only`（`dry_run` 时加 `--dry-run`），把事件与 stderr 收回来。
///
/// 为什么体检与建金字塔共用一个函数：两者只差一个 `--dry-run` 开关，
/// 参数拼法、两个读线程、事件解析完全一样。抄两份的下场是"改了一处忘了另一处"。
/// 轮询等待建金字塔进程结束。
///
/// 为什么不用 `child.wait()`：句柄已经交给 `Services`，退出钩子随时可能把它 kill
/// 掉；而 `wait()` 期间我们拿着独占句柄，钩子反而杀不到 —— 那就退化成孤儿了。
/// 轮询 `try_wait()` 的代价是 200ms 一次，对 2~3 分钟的操作可以忽略。
pub(crate) fn poll_overviews_child(
    app: &tauri::AppHandle,
) -> Result<std::process::ExitStatus, String> {
    loop {
        {
            let state = app.try_state::<Services>().ok_or("拿不到 Services")?;
            let mut guard = state.overviews.lock().map_err(|e| e.to_string())?;
            match guard.as_mut() {
                Some(c) => {
                    if let Some(st) = c.try_wait().map_err(|e| e.to_string())? {
                        guard.take(); // 收尸：别留僵尸句柄，也避免下次误 kill 一个已结束的 pid
                        return Ok(st);
                    }
                }
                // 槽位被退出钩子清空了 —— 应用正在退出
                None => return Err("建立加速结构被中断（应用正在退出）".into()),
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(200));
    }
}

pub(crate) fn run_overviews_child(
    app: &tauri::AppHandle,
    mode: &str,
    dry_run: bool,
) -> Result<OverviewRun, String> {
    let image = resolve_image(app).ok_or("还没有选择正射影像")?;
    let backend = resolve_backend(app).ok_or(
        "找不到后端：请先跑 scripts/build_desktop_runtime.ps1 打包，或配置好 .venv",
    )?;

    // 参数照抄 start_tile_server 的两种形态：dev 是 `python <脚本>`，
    // bundled 是 `desktop_entry.exe --run-tile-server`（同一个入口，多一个开关）。
    let mut args: Vec<String> = Vec::new();
    match &backend {
        Backend::Dev { root, .. } => {
            let script = root.join("scripts").join("tile_server.py");
            if !script.exists() {
                return Err(format!("找不到 {}", script.display()));
            }
            args.push(script.to_string_lossy().to_string());
        }
        Backend::Bundled(_) => args.push("--run-tile-server".into()),
    }
    args.push("--overviews-only".into());
    args.push("--source".into());
    args.push(image.to_string_lossy().to_string());
    args.push("--ovr-mode".into());
    args.push(mode.to_string());
    if dry_run {
        args.push("--dry-run".into());
    }

    let data_root = bundled_data_root(app);
    let mut cmd = build_command(&backend, &args, &data_root);
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    log_line(&format!(
        "{}（mode={mode}，影像 {}）",
        if dry_run {
            "检查加速结构"
        } else {
            "开始建立加速结构"
        },
        image.display()
    ));
    // ⚠️ 启动前先杀掉上一轮可能还在跑的建金字塔进程。
    //
    // 这是解决"两个进程同时写同一个 .part"的**关键**：Python 侧开头会删残留
    // `.part`，但那是"清理垃圾"，不是"消除竞争" —— 如果旧进程还活着，
    // 删了它正在写的文件只会让它继续往已删除的 inode 写，或者直接撞
    // `PermissionError: [WinError 32]`。让旧的先死，竞争才真的没了。
    //
    // 触发场景（不是理论）：用户点「开始」→ 嫌慢 → 关窗 → 重开 → 再点一次。
    // 新进程的 `OVERVIEW_BUILDING` 是全新的 false，挡不住上一轮的孤儿。
    //
    // dry_run 不参与：它几百毫秒就结束，且不应该打断正在进行的正式构建。
    if !dry_run {
        if let Some(state) = app.try_state::<Services>() {
            if let Ok(mut guard) = state.overviews.lock() {
                if let Some(mut old) = guard.take() {
                    log_line("上一轮建金字塔进程仍在运行，先终止它再重新开始");
                    let _ = old.kill();
                    let _ = old.wait();
                }
            }
        }
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动加速结构进程失败：{e}（{}）", backend.describe()))?;

    let stdout = child.stdout.take().ok_or("拿不到 stdout")?;
    let stderr = child.stderr.take().ok_or("拿不到 stderr")?;

    // 正式构建才纳管：退出钩子要能 kill 掉它，否则关窗后它还在后台写几个 GB。
    // 顺序必须是 spawn → take pipes → 放槽位，否则读线程拿不到管道。
    // 用 Option 承接：交出去之后本地就没有句柄了，下面据此决定怎么等。
    let mut child = Some(child);
    if !dry_run {
        if let Some(state) = app.try_state::<Services>() {
            if let Ok(mut guard) = state.overviews.lock() {
                *guard = child.take();
            }
        }
    }

    // ⚠️ stdout / stderr **必须各起一个读线程**。管道缓冲区在 Windows 上只有
    //    64 KB：只读其中一个、另一个写满时，子进程会阻塞在 write 上，
    //    而我们又阻塞在 wait 上 —— 两边互等，表现为"永远不结束"。
    //    这个坑本项目在 sidecar 上踩过一次。
    let out_thread = std::thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        let mut buf: Vec<u8> = Vec::new();
        let mut events: Vec<serde_json::Value> = Vec::new();
        loop {
            buf.clear();
            match reader.read_until(b'\n', &mut buf) {
                Ok(0) => break, // EOF
                Ok(_) => {
                    // 同 start_tile_server：不能用 lines().map_while(ok)，
                    // 一行非 UTF-8 会让整个迭代器停住，后面的 done 事件就丢了
                    let text = String::from_utf8_lossy(&buf);
                    let line = text.trim();
                    if line.is_empty() {
                        continue;
                    }
                    if let Ok(v) = serde_json::from_str::<serde_json::Value>(line) {
                        events.push(v);
                    }
                }
                Err(_) => break,
            }
        }
        events
    });

    let err_thread = std::thread::spawn(move || {
        let mut reader = BufReader::new(stderr);
        let mut buf: Vec<u8> = Vec::new();
        let mut acc = String::new();
        loop {
            buf.clear();
            match reader.read_until(b'\n', &mut buf) {
                Ok(0) => break,
                Ok(_) => {
                    let text = String::from_utf8_lossy(&buf);
                    let line = text.trim_end_matches(['\r', '\n']);
                    if line.is_empty() {
                        continue;
                    }
                    // 落 app.log：release 没有控制台，这是失败时唯一的现场
                    log_line(&format!("[overviews] {line}"));
                    if acc.len() < 8_000 {
                        acc.push_str(line);
                        acc.push('\n');
                    }
                }
                Err(_) => break,
            }
        }
        acc
    });

    // 正式构建时句柄已经交给 `Services`（退出钩子要能 kill），这里只能轮询；
    // dry_run 的句柄还在本地，直接 wait 更简单。
    let status = match child {
        Some(mut c) => c
            .wait()
            .map_err(|e| format!("等待加速结构进程失败：{e}"))?,
        None => poll_overviews_child(app)?,
    };
    Ok(OverviewRun {
        events: out_thread.join().unwrap_or_default(),
        stderr: err_thread.join().unwrap_or_default(),
        success: status.success(),
        code: status.code(),
    })
}

/// 体检：只问"这张影像要不要处理、要花多少磁盘"，**不写盘、不改配置、不重启服务**。
///
/// 同样要 async + spawn_blocking：虽然是干跑，但读大影像的元数据 + 查磁盘
/// 也可能花上几百毫秒到几秒，卡主线程会让窗口点不动。
#[tauri::command]
pub(crate) async fn overview_plan(app: tauri::AppHandle) -> Result<OverviewPlan, String> {
    let app2 = app.clone();
    tauri::async_runtime::spawn_blocking(move || overview_plan_blocking(&app2))
        .await
        .map_err(|e| format!("体检任务异常结束：{e}"))?
}

pub(crate) fn overview_plan_blocking(app: &tauri::AppHandle) -> Result<OverviewPlan, String> {
    let run = run_overviews_child(app, "auto", true)?;
    let Some(plan) = run.last("plan") else {
        // 拿不到 plan 说明进程根本没走到判断那一步（python 崩了 / 参数不对）。
        // 这时 stderr 是唯一线索，必须带出去，否则界面只能显示"失败了"。
        return Err(format!(
            "没能检查影像：{}",
            clip_chars(run.stderr.trim(), 500)
        ));
    };
    serde_json::from_value::<OverviewPlan>(plan.clone())
        .map_err(|e| format!("体检结果字段不完整（前后端版本不一致？）：{e}"))
}

/// 「建金字塔」的结果，直接给界面展示。
#[derive(serde::Serialize)]
pub(crate) struct OverviewBuildResult {
    pub(crate) ok: bool,
    /// 人类可读说明（已建好 / 复用副本 / 原本就有）
    pub(crate) note: String,
    /// 瓦片服务最终该用的影像（可能与原图不同 —— copy 模式是副本）
    pub(crate) served: String,
    /// 实际耗时（秒）。大影像 2~3 分钟，界面要能显示"已经等了多久"
    pub(crate) elapsed_s: f64,
}

/// 给影像建金字塔（可等 2~3 分钟，**必须 async + spawn_blocking**）。
///
/// 为什么不做成同步命令：Tauri 的同步命令跑在**主线程**上，阻塞 3 分钟 =
/// 窗口假死、转圈都转不动，用户只会认为程序崩了然后强杀 ——
/// 而强杀正好会打断写盘（`.part` 原子写入就是为这个场景准备的）。
///
/// 参数 `mode` 只认四个值：`auto` / `copy` / `gdal` / `inplace`。
/// 其它值一律拒绝 —— 这个字符串会被拼进命令行，不能信前端传什么就给什么。
#[tauri::command]
pub(crate) async fn build_overviews(
    app: tauri::AppHandle,
    mode: String,
) -> Result<OverviewBuildResult, String> {
    if !matches!(mode.as_str(), "auto" | "copy" | "gdal" | "inplace") {
        return Err(format!(
            "内部错误：不支持的加速结构方式「{mode}」"
        ));
    }
    // 防重入：连点两下会起两个进程写同一个 .part（理由见 OVERVIEW_BUILDING 注释）
    if OVERVIEW_BUILDING.swap(true, Ordering::SeqCst) {
        return Err("正在建立加速结构，请等它完成（大影像需要 2~3 分钟）".into());
    }
    let _guard = OverviewBuildGuard;
    // AppHandle 是 Send + 'static，可以搬进阻塞线程；State 不行（借用视图）
    let app2 = app.clone();
    tauri::async_runtime::spawn_blocking(move || build_overviews_blocking(&app2, &mode))
        .await
        .map_err(|e| format!("建立加速结构任务异常结束：{e}"))?
}

/// `build_overviews` 的阻塞主体：起子进程 → 收事件 → 记住副本 → 重启服务。
pub(crate) fn build_overviews_blocking(
    app: &tauri::AppHandle,
    mode: &str,
) -> Result<OverviewBuildResult, String> {
    let image = resolve_image(app).ok_or("还没有选择正射影像，无法建立加速结构")?;
    let run = run_overviews_child(app, mode, false)?;
    let done = run.last("done").cloned();
    let status = (run.success, run.code);
    let err_text = run.stderr.trim().to_string();

    // ⚠️ 先看 `done` 事件、再看退出码。python 侧"找不到 gdaladdo"这类错误是
    //    `done{ok:false,error:"找不到 gdaladdo…"}` + 退出码 3 **一起**给出的：
    //    若先按退出码报错，用户只会看到"没有输出"，真正的原因（缺 GDAL）被丢掉。
    let fail_tail = || {
        let t = clip_chars(&err_text, 500);
        if t.is_empty() {
            "没有输出".to_string()
        } else {
            t
        }
    };
    let done = match done {
        Some(v) if v.get("ok").and_then(|x| x.as_bool()) == Some(true) => v,
        Some(v) => {
            let why = v.get("error").and_then(|x| x.as_str()).unwrap_or("未知原因");
            return Err(format!("建立加速结构失败：{why}"));
        }
        None if !status.0 => {
            return Err(format!(
                "建立加速结构失败（退出码 {:?}）：{}",
                status.1,
                fail_tail()
            ));
        }
        None => {
            return Err(format!(
                "加速结构进程没有报告结果（可能被中断）：{}",
                fail_tail()
            ));
        }
    };

    let served = done
        .get("served")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let note = done
        .get("note")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let elapsed_s = done.get("elapsed_s").and_then(|v| v.as_f64()).unwrap_or(0.0);

    // 产生了副本（served 与原图不同）→ 记住它，否则下次启动又用回没金字塔的原图，
    // 用户会以为"建了一次白建"。
    if !served.is_empty() && !same_file_path(Path::new(&served), &image) {
        let mut cfg = load_config();
        cfg.tile_source = Some(served.clone());
        save_config(&cfg)?;
        log_line(&format!("瓦片服务改用带金字塔的副本：{served}"));
    }

    // 让服务用上新影像。**失败不吞**：金字塔建好了但地图还是慢，必须让用户知道。
    // 只在这条成功路径上重启 —— 失败路径绝不重启，避免把本来好的服务弄坏。
    let services = app.state::<Services>();
    restart_tile_server(app.clone(), services)
        .map_err(|e| format!("金字塔已建好，但瓦片服务重启失败：{e}"))?;

    Ok(OverviewBuildResult {
        ok: true,
        note,
        served,
        elapsed_s,
    })
}

/// 前端按钮「重新拉起服务」用（服务崩了不必重启整个 App）
#[tauri::command]
pub(crate) fn restart_tile_server(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
) -> Result<String, String> {
    if let Some(mut child) = state.tile.lock().unwrap().take() {
        let _ = child.kill();
        // 给端口一点释放时间
        for _ in 0..20 {
            if !port_open(active_port()) {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    // 主动重启不算"异常退出"：不重置的话，上一轮的退出码会被当成这一轮的证据
    *TILE_EXIT.lock().unwrap_or_else(|e| e.into_inner()) = None;
    start_tile_server(&app, &state)
}

