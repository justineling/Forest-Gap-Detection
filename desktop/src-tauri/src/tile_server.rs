//! 瓦片服务生命周期、端口协商、诊断与零重启热切换。

use crate::*;

/// 瓦片 / 辅助服务的**首选**端口（与 `desktop/src/api/backend.ts` 的默认值一致）。
/// 注意：真正在用的端口是 `ACTIVE_PORT` —— 8765 被别的程序占住时会往后挪。
pub(crate) const BACKEND_PORT: u16 = 8765;

/// 8765 被占时最多往后试这么多个（8765..=8776）。
/// 公司电脑实测：8765 被内网工具占住时，旧版直接失败并弹一句"请检查影像文件"的猜测。
pub(crate) const BACKEND_PORT_TRIES: u16 = 12;

/// 会话令牌（执行单 13.2 · P0-2）：`(会话令牌, 外壳专用管理令牌)`，各 128 位，每次启动新生成。
///
/// - 会话令牌：前端经 `backend_token` 命令拿到，所有 HTTP 请求带 `X-FGD-Token`；
/// - 管理令牌：只有外壳自己用（`/switch-source`、`/allow-root`），**不交给前端**，
///   这样即使会话令牌泄露，也不能换影像、不能放开导出目录。
/// 两者都经**环境变量**交给 `tile_server.py`（命令行参数在进程列表里看得到），
/// 绝不写进 URL、日志或诊断包。
pub(crate) fn session_tokens() -> &'static (String, String) {
    static TOKENS: std::sync::OnceLock<(String, String)> = std::sync::OnceLock::new();
    TOKENS.get_or_init(|| {
        let mut buf = [0u8; 32];
        getrandom::fill(&mut buf).expect("系统安全随机数不可用，无法生成会话令牌");
        let hex = |b: &[u8]| b.iter().map(|x| format!("{x:02x}")).collect::<String>();
        (hex(&buf[..16]), hex(&buf[16..]))
    })
}

/// 本次实际使用的端口。前端通过 `backend_url` 命令取它，**不要**硬编码 8765。
pub(crate) static ACTIVE_PORT: AtomicU16 = AtomicU16::new(BACKEND_PORT);



pub(crate) fn port_open(port: u16) -> bool {
    let addr: SocketAddr = match format!("127.0.0.1:{port}").parse() {
        Ok(a) => a,
        Err(_) => return false,
    };
    TcpStream::connect_timeout(&addr, Duration::from_millis(300)).is_ok()
}

/// 本次实际在用的后端端口（服务未起时是首选端口，前端仍能拿到一个合法地址）。
pub(crate) fn active_port() -> u16 {
    ACTIVE_PORT.load(Ordering::Relaxed)
}

/// 两个路径是否指向同一个文件：能规范化就比规范化结果，不能就比原样字符串。
///
/// 为什么不直接 `canonicalize(a).ok() == canonicalize(b).ok()`：
/// 两个路径**都不存在**时是 `None == None` → 被判成"相同"，
/// 而这恰好是最危险的方向 —— 僵尸服务指向一个已被删除/移走的旧影像，
/// 会被当成"一致"而直接复用，地图显示的就是旧影像。
/// 所以只有两边都能规范化时才敢下"相同"的结论；否则退化成字符串比较，
/// 不相等就判"不同"（保守方向：最多少复用一次残留服务，重开一次而已）。
pub(crate) fn same_file_path(a: &Path, b: &Path) -> bool {
    match (std::fs::canonicalize(a), std::fs::canonicalize(b)) {
        (Ok(x), Ok(y)) => x == y,
        _ => a == b,
    }
}

/// 端口上的服务能否直接复用：必须是我们自己的，且服务的影像与当前配置一致。
///
/// 为什么还要比影像：`is_our_meta` 只认身份。若上次异常退出留下一个
/// **指向旧影像**的僵尸服务，身份校验会通过 → 直接复用 → 地图显示旧影像、
/// 检测却用新影像，而且界面上完全看不出来（比"换影像跳复核"更难发现）。
///
/// `wanted` 为 None（还没有选影像）时只校验身份 —— 此时没有"正确影像"可比。
pub(crate) fn should_reuse_service(meta_body: &str, wanted: Option<&Path>) -> bool {
    if !is_our_meta(meta_body) {
        return false;
    }
    // 执行单 13.2：上一个版本留下的服务不认会话令牌，复用它前端会全部连不上
    if !meta_supports_auth(meta_body) {
        return false;
    }
    let Some(want) = wanted else { return true };
    let Ok(v) = serde_json::from_str::<serde_json::Value>(meta_body) else {
        return false;
    };
    let Some(src) = v.get("source").and_then(|x| x.as_str()) else {
        // 老版本（无 app 字段时期）一定有 source；这里拿不到就不能确认，
        // 保守判"不复用"
        return false;
    };
    same_file_path(Path::new(src), want)
}

/// 选一个可用的后端端口，返回 `(端口, 是否复用已有服务)`。
///
/// 规则（2026-10-21 公司电脑实测：8765 被内网工具占住，旧版直接失败）：
///   1. 端口空闲 → 用它新起服务；
///   2. 端口上是**我们自己的**服务（上一版残留）→ 复用，不重开；
///   3. 端口被**别的程序**占用 → 试下一个（8766、8767…），最多 `BACKEND_PORT_TRIES` 个。
///
/// `wanted` 是"现在该服务哪张影像"。身份对但影像不对的残留服务**不复用**
/// （理由见 `should_reuse_service`）。
///
/// ⚠️ 绝不 kill 占用者：那可能是用户的浏览器调试代理、别的业务系统。
///    连"是我们自己的但影像不对"也不 kill —— 它可能是另一个窗口正在用的。
pub(crate) fn pick_backend_port(wanted: Option<&Path>) -> Result<(u16, bool), String> {
    let mut reasons: Vec<String> = Vec::new();
    for offset in 0..BACKEND_PORT_TRIES {
        let port = BACKEND_PORT.saturating_add(offset);
        if !port_open(port) {
            return Ok((port, false));
        }
        // 有监听：先问身份。冷启动要打开大影像、必要时还要算降采样，
        // `/meta` 慢一两秒正常 → 给 3 次机会，别一次就下结论。
        for _ in 0..3 {
            match http_get_meta(port) {
                Ok(body) if should_reuse_service(&body, wanted) => return Ok((port, true)),
                Ok(body) => {
                    // 是我们自己的但服务着别的影像：不是"被别的程序占用"，
                    // 记的 reason 必须能区分开，否则排障时会被误导成端口冲突
                    reasons.push(if is_our_meta(&body) {
                        format!("{port} 上的瓦片服务指向别的影像，不复用")
                    } else {
                        format!("{port} 被其它程序占用")
                    });
                    break; // 身份已明确，不用再等
                }
                Err(_) => std::thread::sleep(Duration::from_millis(400)),
            }
        }
    }
    Err(format!(
        "端口 {BACKEND_PORT}~{} 全部不可用（{}）。请关掉占用这些端口的程序后重试。",
        BACKEND_PORT + BACKEND_PORT_TRIES - 1,
        reasons.join("；")
    ))
}

// ============================================================================
//  瓦片服务：探活 / 身份校验 / 排障证据
//  ---------------------------------------------------------------------------
//  为什么有这一节（2026-10-20 公司电脑事故，代价是一次装完打不开的交付）：
//
//  1. **`port_open()` 只能证明"有人在听"，不能证明"那是我们的服务"。**
//     公司机上 8765 一旦被别的软件占住，`start_tile_server` 就直接
//     `return Ok("复用现有服务")` 跳过启动 —— 外壳以为成功了，前端等 120 秒
//     也等不到 `/meta`，最后弹出那句"请确认①文件占用②标准GeoTIFF③磁盘空间"。
//     三个提示**没有一个是对的**，因为服务压根没起来。
//     → 复用前必须问一句"你是谁"：GET /meta 看 `app` 字段。
//
//  2. **release 版没有控制台，`eprintln!` 是黑洞。**
//     `windows_subsystem = "windows"` 下 stdout/stderr 全部丢弃，瓦片服务的
//     traceback（真因）就这样消失了，`app.log` 里只剩"已用 … 启动瓦片服务"。
//     → stderr 逐行转存 `app.log`，并在内存里留 200 行环形缓冲给前端回放。
//
//  3. **子进程"起来了"和"活下来了"是两件事。**
//     spawn 成功不代表成功：杀软拦截、DLL 缺失都会让进程秒退，而退出码
//     （0xC0000135 之类）是最省事的判据。原来这个数字从未被读取。
// ============================================================================

/// 本应用瓦片服务的身份标记，与 `scripts/tile_server.py` 的 `meta["app"]` 一致。
pub(crate) const TILE_APP_ID: &str = "fgd-tile-server";

/// 子进程 stderr 的环形缓冲（最多 200 行）。请求日志不进这里 —— 见 `push_tile_log`。
pub(crate) static TILE_LOG: Mutex<Vec<String>> = Mutex::new(Vec::new());
/// 最近一次"服务自己退出"的退出码。主动 kill（重启/退出应用）不记。
pub(crate) static TILE_EXIT: Mutex<Option<i32>> = Mutex::new(None);
/// 最近一次启动/复用判定的失败原因，前端直接拿去展示。
pub(crate) static TILE_START_ERR: Mutex<String> = Mutex::new(String::new());


/// 按字符边界截断（不能按字节切，否则中文/emoji 会切出半个 UTF-8 序列）。
pub(crate) fn clip_chars(s: &str, max: usize) -> String {
    if s.chars().count() <= max {
        return s.to_string();
    }
    let mut out: String = s.chars().take(max).collect();
    out.push('…');
    out
}

/// 判断一行 stderr 是不是 HTTP 访问日志（`"GET /tiles/15/1/2.png" 200 -`）。
///
/// 为什么要区分：一个满屏瓦片的地图每秒能刷几十行访问日志，全写进 `app.log`
/// 会把真正的错误冲掉，也会让日志文件无限增长。访问日志只进环形缓冲。
pub(crate) fn is_http_access_log(line: &str) -> bool {
    let t = line.trim_start();
    t.starts_with("\"GET ") || t.starts_with("\"POST ") || t.starts_with("\"HEAD ")
}

/// 记一行瓦片服务输出：进环形缓冲；非访问日志同时写 `app.log`。
pub(crate) fn push_tile_log(line: &str) {
    if line.trim().is_empty() {
        return;
    }
    if let Ok(mut buf) = TILE_LOG.lock() {
        if buf.len() >= 200 {
            buf.remove(0);
        }
        buf.push(line.to_string());
    }
    if !is_http_access_log(line) {
        log_line(&format!("[tile_server] {line}"));
    }
}

/// 直接开 TCP 发 `GET /meta`，**不走系统代理、不经过 WebView**。
///
/// 为什么不用 HTTP 客户端库：项目刻意不引 reqwest（少一个依赖少一份打包体积），
/// 而这里只需要读一个小 JSON。同时它还是"服务活着但前端连不上"的判别器 ——
/// 代理有问题时 Rust 侧能通、WebView 侧不通，一眼分开。
pub(crate) fn http_get_meta(port: u16) -> Result<String, String> {
    let addr: SocketAddr = format!("127.0.0.1:{port}")
        .parse()
        .map_err(|e| format!("端口解析失败：{e}"))?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(800))
        .map_err(|e| format!("连不上 127.0.0.1:{port}（{e}）"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(2500)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(1500)));
    stream
        .write_all(
            format!(
                "GET /meta HTTP/1.1\r\nHost: 127.0.0.1\r\nX-FGD-Token: {}\r\nAccept: application/json\r\nConnection: close\r\n\r\n",
                session_tokens().0
            )
            .as_bytes(),
        )
        .map_err(|e| format!("写请求失败：{e}"))?;

    // 只读 64 KB：`/meta` 不到 1 KB，但对端可能是任何东西，不能无限读。
    let mut raw = Vec::new();
    stream
        .take(64 * 1024)
        .read_to_end(&mut raw)
        .map_err(|e| format!("读应答失败：{e}"))?;
    let text = String::from_utf8_lossy(&raw).to_string();
    let (head, body) = text
        .split_once("\r\n\r\n")
        .ok_or_else(|| format!("应答不是合法 HTTP：{}", clip_chars(&text, 80)))?;
    let status = head.lines().next().unwrap_or("").trim().to_string();
    if !status.contains(" 200") {
        return Err(format!("/meta 返回 {status}"));
    }
    Ok(body.to_string())
}

/// 服务是否支持会话令牌（执行单 13.2，`/meta` 的 `auth == "token-v1"`）。
///
/// 为什么要单独判：前端改成带 `X-FGD-Token` 之后，**旧的冻结运行时**
/// （`py-runtime/desktop_entry.exe` 没重建）CORS 不放行这个头，前端所有请求
/// 都是"Failed to fetch"，界面只会显示"连不上"。外壳能绕过 CORS 读到 `/meta`，
/// 由它认出"是自己人但版本太旧"，诊断面板才能说清该重建运行时。
pub(crate) fn meta_supports_auth(body: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|v| v.get("auth").and_then(|x| x.as_str()).map(|s| s == "token-v1"))
        .unwrap_or(false)
}

/// `/meta` 的应答是不是本应用的瓦片服务。
///
/// 兼容两种：带 `app` 标记的新版；以及**本次改动之前构建的旧版**（没有 `app`，
/// 但有 `ok`/`source`/`tile_url` 三件套）—— 否则用户升级外壳后，旧的服务进程
/// 会被误判成"外人"，反而多一个坑。
pub(crate) fn is_our_meta(body: &str) -> bool {
    let Ok(v) = serde_json::from_str::<serde_json::Value>(body) else {
        return false;
    };
    if v.get("app").and_then(|x| x.as_str()) == Some(TILE_APP_ID) {
        return true;
    }
    v.get("ok").and_then(|x| x.as_bool()) == Some(true)
        && v.get("source").is_some()
        && v.get("tile_url").is_some()
}

/// 前端排障面板拿到的全部证据。字段名与 `desktop/src/api/backend.ts` 的
/// `TileDiag` 一一对应（改一处必须改另一处）。
#[derive(Serialize)]
pub(crate) struct TileDiag {
    pub(crate) port: u16,
    /// 端口上有没有人在听（只能证明"有人在听"）
    pub(crate) port_open: bool,
    /// 应答 `/meta` 的是不是本应用的服务（身份校验结果）
    pub(crate) ours: bool,
    /// 是自己人且支持会话令牌（false 且 ours=true → 运行时版本过旧，需重建）
    pub(crate) auth_ok: bool,
    /// `/meta` 应答前 300 字（不是自己人时，这就是"别人长什么样"）
    pub(crate) meta_head: String,
    /// 探活失败原因（连不上 / 无应答 / 非 200）
    pub(crate) probe_error: String,
    /// 我们拉起的子进程是否还活着
    pub(crate) child_alive: bool,
    /// 子进程退出码（自己退出的才有值；主动重启/退出应用为 null）
    pub(crate) exit_code: Option<i32>,
    /// 上次启动被拒的原因（端口被占等）
    pub(crate) start_error: String,
    /// 子进程 stderr 最近 60 行（traceback 就在这里）
    pub(crate) log_tail: Vec<String>,
    /// 后端形态（打包运行时 / 开发态解释器）
    pub(crate) backend: Option<String>,
}

/// 采集一次排障快照。前端在"等服务就绪"失败后调用，用来把兜底文案换成真因。
#[tauri::command]
pub(crate) fn tile_diagnose(app: tauri::AppHandle, state: tauri::State<'_, Services>) -> TileDiag {
    let port = active_port();
    let open = port_open(port);
    let (ours, auth_ok, head, perr) = if open {
        match http_get_meta(port) {
            Ok(body) => (
                is_our_meta(&body),
                meta_supports_auth(&body),
                clip_chars(&body, 300),
                String::new(),
            ),
            Err(e) => (false, false, String::new(), e),
        }
    } else {
        (false, false, String::new(), "端口没有监听".to_string())
    };

    // 顺手 try_wait 一次：万一监视线程还没轮到，这里也能立刻拿到退出码
    let mut alive = false;
    let mut code: Option<i32> = None;
    if let Ok(mut guard) = state.tile.lock() {
        if let Some(child) = guard.as_mut() {
            match child.try_wait() {
                Ok(Some(st)) => code = st.code(),
                Ok(None) => alive = true,
                Err(_) => alive = true,
            }
        }
    }
    if code.is_none() && !alive {
        code = *TILE_EXIT.lock().unwrap_or_else(|e| e.into_inner());
    }

    TileDiag {
        port,
        port_open: open,
        ours,
        auth_ok,
        meta_head: head,
        probe_error: perr,
        child_alive: alive,
        exit_code: code,
        start_error: TILE_START_ERR
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone(),
        log_tail: TILE_LOG
            .lock()
            .map(|b| b.iter().rev().take(60).rev().cloned().collect())
            .unwrap_or_default(),
        backend: resolve_backend(&app).map(|b| b.describe()),
    }
}


/// 拉起瓦片服务。
///
/// **端口已被监听 ≠ 可以复用**：必须先问一句"你是谁"（`/meta` 的 `app` 字段）。
/// 公司电脑事故的根因就是这里曾经无条件 `return Ok("复用")` —— 别人的程序占着
/// 8765 时，外壳以为服务已就绪，前端却永远拿不到 `/meta`，最后报一个
/// 完全不相干的三条猜测。宁可**明确失败**，也不静默骗过用户。
pub(crate) fn start_tile_server(app: &tauri::AppHandle, svc: &Services) -> Result<String, String> {
    // 端口选择：8765 空闲就用；被**别的程序**占住就往后找；是我们自己的服务就复用。
    // 这一步替代了旧逻辑里"8765 有人听就报错"的行为 —— 后者在公司电脑上直接
    // 让整个功能不可用（8765 是很多内网工具/调试器的默认端口）。
    //
    // `wanted` 用**配置里的原图**而不是 tile_source：复用判定问的是
    // "这个服务服务的影像，是不是我现在要的那张"。副本只是原图的等价替身，
    // 拿副本去比会在"副本刚被清理"时误判成不一致，白重启一次。
    let wanted = resolve_image(app);
    let (port, reuse) = match pick_backend_port(wanted.as_deref()) {
        Ok(v) => v,
        Err(e) => {
            set_start_err(&e);
            log_line(&format!("瓦片服务未启动：{e}"));
            return Err(e);
        }
    };
    ACTIVE_PORT.store(port, Ordering::Relaxed);
    if reuse {
        set_start_err("");
        let msg = format!("端口 {port} 上已有本应用的瓦片服务，复用");
        log_line(&msg);
        return Ok(msg);
    }
    if port != BACKEND_PORT {
        log_line(&format!(
            "端口 {BACKEND_PORT} 被其它程序占用，改用 {port}（前端会自动跟随）"
        ));
    }

    let backend = resolve_backend(app).ok_or(
        "找不到后端：请先跑 scripts/build_desktop_runtime.ps1 打包，或配置好 .venv",
    )?;
    log_line(&format!("瓦片服务后端：{}", backend.describe()));

    // 两种形态的启动参数不同：
    //   Dev     → python scripts/tile_server.py
    //   Bundled → desktop_entry.exe --run-tile-server [--source ... --gaps ...]
    //             （打包版没有仓库根，必须显式给影像与结果的绝对路径）
    // 影像：配置优先 → 数据根默认探测。**没有影像就不启服务**，
    // 让前端显示「选择影像」引导（而不是给用户看一句开发者才懂的命令）。
    // 这里用 resolve_tile_source：建过金字塔的副本优先（像素相同、但带 overviews），
    // 没有副本时自动回落到原图 —— 与 `wanted` 的差别只在"有没有替身"。
    let image = resolve_tile_source(app);
    let gaps = resolve_gaps(app);
    // 结果文件找不到时界面只会显示"没有空地" —— 这一行是唯一的排障线索
    match &gaps {
        Some(g) => log_line(&format!("检测结果：{}", g.display())),
        None => log_line("还没有检测结果（数据根的 output/ 下没有 *gaps*.geojson）"),
    }

    let mut args: Vec<String> = Vec::new();
    if backend.is_bundled() {
        args.push("--run-tile-server".into());
        // 显式给端口：可能已经从 8765 往后挪了（8765 被别的程序占住时）
        args.push("--port".into());
        args.push(port.to_string());
        match &image {
            Some(p) => {
                args.push("--source".into());
                args.push(p.to_string_lossy().to_string());
            }
            None => {
                log_line("还没有选择正射影像，跳过瓦片服务（前端会显示选择引导）");
                return Err(NEED_IMAGE.to_string());
            }
        }
        if let Some(g) = &gaps {
            args.push("--gaps".into());
            args.push(g.to_string_lossy().to_string());
            // 锁定：路径由**这里**算准了（区块 / 配置 / 迁移都在这侧），
            // 让 Python 别再自己扫一遍目录。两套发现逻辑漂移时，
            // 症状是"界面显示的和报告用的不是同一份结果"，且不报错。
            args.push("--gaps-locked".into());
        }
    } else if let Backend::Dev { root, .. } = &backend {
        let script = root.join("scripts").join("tile_server.py");
        if !script.exists() {
            return Err(format!("找不到 {}", script.display()));
        }
        args.push(script.to_string_lossy().to_string());
        // 同上：端口可能已从 8765 往后挪
        args.push("--port".into());
        args.push(port.to_string());
        // 开发态也尊重用户选过的路径（否则"选了却不生效"很困惑）
        if let Some(p) = &image {
            args.push("--source".into());
            args.push(p.to_string_lossy().to_string());
        }
        if let Some(g) = &gaps {
            args.push("--gaps".into());
            args.push(g.to_string_lossy().to_string());
            args.push("--gaps-locked".into());
        }
    }

    let data_root = bundled_data_root(app);
    let mut cmd = build_command(&backend, &args, &data_root);
    cmd.stdout(Stdio::null()).stderr(Stdio::piped());

    // 新一轮启动：清掉上一轮的证据，否则前端看到的是上次的 traceback（会查错方向）
    if let Ok(mut buf) = TILE_LOG.lock() {
        buf.clear();
    }
    *TILE_EXIT.lock().unwrap_or_else(|e| e.into_inner()) = None;
    set_start_err("");

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            let msg = format!("启动瓦片服务失败：{e}（{}）", backend.describe());
            set_start_err(&msg);
            log_line(&msg);
            return Err(msg);
        }
    };
    let pid = child.id();

    // 把服务的日志接住。
    //
    // ⚠️ 这里**必须**写 app.log，不能只 eprintln：
    //    release 是 `windows_subsystem = "windows"`，stderr 无人接收 —— 公司电脑
    //    现场就是这样把 GDAL/PROJ 的 traceback 全丢了，只剩一句"已启动"。
    if let Some(err) = child.stderr.take() {
        std::thread::spawn(move || {
            // ⚠️ 不能用 `.lines().map_while(Result::ok)`：只要有一行不是严格
            //    UTF-8（Windows 代码页混入、或中文横幅），迭代器就**整体停止**，
            //    后面的 traceback 全部丢失 —— 2026-10-21 实测：日志里只剩一行
            //    `====`，退出码 1 却看不到任何原因。
            //    改成按字节读到换行、再用 from_utf8_lossy 兜底：坏字节变成 �，
            //    但后续行照常记录。
            let mut reader = BufReader::new(err);
            let mut buf: Vec<u8> = Vec::new();
            loop {
                buf.clear();
                match reader.read_until(b'\n', &mut buf) {
                    Ok(0) => break, // EOF
                    Ok(_) => {
                        let text = String::from_utf8_lossy(&buf);
                        let line = text.trim_end_matches(['\r', '\n']);
                        if !line.is_empty() {
                            push_tile_log(line);
                        }
                    }
                    Err(_) => break,
                }
            }
        });
    }

    *svc.tile.lock().unwrap() = Some(child);

    // 监视线程：等它自己退出时把**退出码**记下来。
    // 为什么需要：杀软拦截 / DLL 缺失会让进程"spawn 成功但秒退"，退出码
    // （0xC0000135 = DLL 找不到、0xC0000142 = DLL 初始化失败）是最省事的判据。
    // 原来这个数字从未被读取，于是"秒退"和"服务正常但前端连不上"在日志里
    // 长得一模一样，只能靠猜。
    let app2 = app.clone();
    std::thread::spawn(move || {
        // State 只是 app 的借用视图，必须先绑定再 lock，
        // 否则 `app2.state::<Services>().tile.lock()` 里的临时值会在语句结束被释放
        // （E0716: temporary value dropped while borrowed）。
        let services = app2.state::<Services>();
        loop {
            std::thread::sleep(Duration::from_millis(500));
            let mut guard = match services.tile.lock() {
                Ok(g) => g,
                Err(_) => return,
            };
            let Some(c) = guard.as_mut() else {
                // 被主动 kill（重启 / 退出应用）后 take() 掉了 —— 不是异常退出，不记录
                return;
            };
            if c.id() != pid {
                // 已经被新一轮启动替换掉，本线程的使命结束
                return;
            }
            match c.try_wait() {
                Ok(Some(status)) => {
                    let code = status.code();
                    *TILE_EXIT.lock().unwrap_or_else(|e| e.into_inner()) = code;
                    log_line(&format!(
                        "瓦片服务已退出：{}",
                        match code {
                            Some(0) => "退出码 0（正常结束）".to_string(),
                            // 非 0 时把十六进制一起打出来：0xC0000135 / 0xC0000142 这类
                            // NTSTATUS 是"杀软拦截 / DLL 缺失"的直接指纹
                            Some(c) => format!(
                                "退出码 {c}（0x{:08X}）—— 若非 0，见上方 [tile_server] 日志",
                                c as u32
                            ),
                            None => "被信号终止（无退出码）".to_string(),
                        }
                    ));
                    return;
                }
                Ok(None) => {}
                Err(_) => return,
            }
        }
    });

    // ⚠️ 这里**不要**再 log_line：两个调用方（setup / restart_tile_server）都会记一行，
    //    内部再记就重复了 —— 实测 app.log 里同一行出现两次，
    //    会让人误以为起了两个瓦片服务。
    // 显示**实际生效**的数据根：源码后端以仓库根为工作目录，`data_root`（bundled_data_root）
    // 只对打包后端生效 —— 以前一律打印它，开发模式日志里写着 target\debug\data，会查错方向。
    Ok(format!(
        "已用 {} 启动瓦片服务（端口 {port}，数据根 {}）",
        backend.describe(),
        match &backend {
            Backend::Dev { root, .. } => root.display().to_string(),
            Backend::Bundled(_) => data_root.display().to_string(),
        }
    ))
}

/// 记录"为什么没启动"，供前端排障面板展示。
pub(crate) fn set_start_err(msg: &str) {
    let mut g = TILE_START_ERR.lock().unwrap_or_else(|e| e.into_inner());
    g.clear();
    g.push_str(msg);
}

// ============================================================================
//  检测：调 sidecar.py（stdio NDJSON）
//  ---------------------------------------------------------------------------
//  为什么走 stdio 而不是 HTTP：契约已冻结（95/95），sidecar 是算法唯一入口。
//
//  ★ 护栏 1（最容易踩死的一个）：**必须用两个线程分别读 stdout 与 stderr**。
//    Windows 匿名管道缓冲区只有 64 KB 左右。如果只读 stdout、等进程结束再去读
//    stderr，跑批过程中 stderr 的日志（每个瓦片都有输出）很快把它填满 →
//    Python 的 log() 阻塞在 write 上 → 整个 sidecar 永久卡死。
//    症状是"进度条停在 30% 不动、CPU 归零"，且没有任何报错 —— 极难排查。
//
//  ★ 护栏 2：Windows 非控制台管道的默认编码是 cp936，中文路径/JSON 会乱码或抛
//    UnicodeEncodeError。必须显式注入 PYTHONIOENCODING=utf-8 + PYTHONUTF8=1；
//    PYTHONUNBUFFERED=1 是为了让 progress 事件实时吐出（否则攒满 8 KB 才发）。
//
//  ★ 护栏 3：CREATE_NO_WINDOW，否则每点一次"开始检测"就闪一个黑框。
// ============================================================================

/// 直接开 TCP 发 `POST /switch-source` 热切换瓦片服务当前影像（零进程重启）。
pub(crate) fn http_post_switch_source(
    port: u16,
    source: &Path,
    gaps: Option<&Path>,
    gaps_locked: bool,
) -> Result<String, String> {
    let addr: SocketAddr = format!("127.0.0.1:{port}")
        .parse()
        .map_err(|e| format!("端口解析失败：{e}"))?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(800))
        .map_err(|e| format!("连不上 127.0.0.1:{port}（{e}）"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(8000)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(2000)));
    let body_json = serde_json::json!({
        "source": source.to_string_lossy().to_string(),
        "gaps": gaps.map(|p| p.to_string_lossy().to_string()),
        "gaps_locked": gaps_locked,
    })
    .to_string();
    let req = format!(
        "POST /switch-source HTTP/1.1\r\nHost: 127.0.0.1\r\nX-FGD-Token: {}\r\nX-FGD-Admin: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        session_tokens().0,
        session_tokens().1,
        body_json.len(),
        body_json
    );
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("写热切换请求失败：{e}"))?;
    let mut raw = Vec::new();
    stream
        .take(64 * 1024)
        .read_to_end(&mut raw)
        .map_err(|e| format!("读热切换应答失败：{e}"))?;
    let text = String::from_utf8_lossy(&raw).to_string();
    let (head, body) = text
        .split_once("\r\n\r\n")
        .ok_or_else(|| format!("应答不是合法 HTTP：{}", clip_chars(&text, 80)))?;
    let status = head.lines().next().unwrap_or("").trim().to_string();
    if !status.contains(" 200") {
        return Err(format!("/switch-source 返回 {status}"));
    }
    Ok(body.to_string())
}


/// 把用户在系统对话框里选过的目录登记为瓦片服务的"允许根"（执行单 13.2 第 5 层）。
/// 只有外壳持有管理令牌，所以网页即便拿到会话令牌也不能放开任意目录。
pub(crate) fn http_post_allow_root(port: u16, dir: &Path) -> Result<(), String> {
    let addr: SocketAddr = format!("127.0.0.1:{port}")
        .parse()
        .map_err(|e| format!("端口解析失败：{e}"))?;
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(800))
        .map_err(|e| format!("连不上 127.0.0.1:{port}（{e}）"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(3000)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(2000)));
    let body_json = serde_json::json!({ "path": dir.to_string_lossy().to_string() }).to_string();
    let req = format!(
        "POST /allow-root HTTP/1.1\r\nHost: 127.0.0.1\r\nX-FGD-Token: {}\r\nX-FGD-Admin: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        session_tokens().0,
        session_tokens().1,
        body_json.len(),
        body_json
    );
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("写请求失败：{e}"))?;
    let mut raw = Vec::new();
    stream
        .take(64 * 1024)
        .read_to_end(&mut raw)
        .map_err(|e| format!("读应答失败：{e}"))?;
    let text = String::from_utf8_lossy(&raw).to_string();
    let status = text.lines().next().unwrap_or("").trim().to_string();
    if !status.contains(" 200") {
        return Err(format!("/allow-root 返回 {status}"));
    }
    Ok(())
}

/// 8765 上是否真的是本应用的瓦片服务在跑。
pub(crate) fn is_our_service() -> bool {
    let port = active_port();
    port_open(port)
        && http_get_meta(port)
            .map(|b| is_our_meta(&b))
            .unwrap_or(false)
}

