//! Forest Gap Detection 桌面端外壳（Tauri v2）。
//!
//! 职责边界（对应《桌面端开发交接简报》§12 的四项裁定）：
//!
//! | 层 | 归属 | 说明 |
//! |---|---|---|
//! | UI | React（`../src`） | 只做展示与交互，地理计算仅用于即时反馈 |
//! | 地理内核 | **Python**（`scripts/process_image.py`） | 保证 Stage 14 数字逐位可复现 |
//! | 瓦片服务 | **Python**（`scripts/tile_server.py`） | HTTP，首选 8765（被占自动往后挪），本文件负责拉起与监督 |
//! | 算法调用 | stdio NDJSON（`scripts/sidecar.py`） | 契约已冻结（95/95），**不要改成 HTTP** |
//!
//! 本文件只做三件事：
//! 1. 起窗口加载前端（dev 走 5173，release 走打包后的 dist）
//! 2. 拉起并监督瓦片服务（端口已在用则不重复启动）
//! 3. 退出时清理子进程（避免留下孤儿 python 进程占住 8765）
//!
//! ⚠️ 刻意**不引入** `tauri-plugin-shell`：托管子进程用标准库 `std::process`
//! 就够了，少一个插件少一层 capability 权限配置（也少一个打包时的坑）。

mod blocks;
mod config;
mod detect_runner;
mod job_layout;
mod overviews;
mod preflight;
mod single_instance;
mod task_commands;
mod tasks;
mod tile_server;
#[cfg(test)]
mod tests;

pub(crate) use blocks::*;
pub(crate) use config::*;
pub(crate) use detect_runner::*;
pub(crate) use job_layout::*;
pub(crate) use preflight::*;
pub(crate) use single_instance::*;
pub(crate) use tile_server::*;

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;
use std::sync::atomic::{AtomicBool, AtomicU16, Ordering};

use serde::Serialize;
use tauri::{Emitter, Manager, RunEvent};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};


/// "还没有选择正射影像"的哨兵错误。前端据此显示引导卡片而不是报错。
pub(crate) const NEED_IMAGE: &str = "NEED_IMAGE";

/// 启动阶段"用户该知道的事"（迁移结果 / 配置损坏 / 缓存孤儿 / 归属异常）。
///
/// 为什么要有这个全局而不是只写 `app.log`：
/// release 是 `windows_subsystem = "windows"`，**没有控制台**，`app.log` 又要用户
/// 自己去找。而这里攒的都是"数据可能不对"的提示 —— 只写日志等于没提示。
/// 前端 `get_status` 取走一份，在界面上挂一条可关闭的横幅。
///
/// 用 `Mutex<Vec<String>>` 而不是事件：这些事都发生在 `setup()` 里，
/// 前端那时还没起来（`emit` 会丢），攒着等前端来问最稳。
pub(crate) static STARTUP_NOTICES: Mutex<Vec<String>> = Mutex::new(Vec::new());

/// 记一条"用户该知道的事"：**同时**写日志 + 攒进启动提示。
///
/// 与 `log_line` 的分工：`log_line` 是排障用（技术细节、堆栈），
/// `note` 是给用户看的（一句人话 + 该做什么），所以两个都调。
pub(crate) fn note(msg: &str) {
    log_line(msg);
    let mut g = STARTUP_NOTICES.lock().unwrap_or_else(|e| e.into_inner());
    // 同一句只留一次：迁移在每次启动都会跑，重复的提示会把横幅堆满
    if !g.iter().any(|m| m == msg) {
        g.push(msg.to_string());
    }
}

/// 取一份启动提示（**不清空**）。
///
/// 为什么不清空（一开始是"取走即清空"，实测会丢消息）：
/// `get_status` 有三处调用方（启动 / 向导完成 / 切区块），其中向导那条路
/// 会**忽略** `set_data_paths` 的返回值 —— 于是"你指定的结果文件可能不属于
/// 当前影像"这条提示被取走又丢掉，用户永远看不到。
///
/// 现在改成"一直给"，由前端按内容去重（`seenNotices`）：
/// 关掉横幅之后再调 `get_status` 也不会重新弹出来，而漏看的那一次还能补上。
/// 列表本身是有界的 —— `note()` 对同一句只存一次。
pub(crate) fn current_notices() -> Vec<String> {
    let g = STARTUP_NOTICES.lock().unwrap_or_else(|e| e.into_inner());
    g.clone()
}

#[derive(Default)]
pub(crate) struct Services {
    pub(crate) tile: Mutex<Option<Child>>,
    /// 正在运行的检测子进程（`scripts/sidecar.py`）。用于防重入与中途取消。
    pub(crate) detect: Mutex<Option<Child>>,
    /// 单任务检测是否被用户主动取消（避免退出的子进程被标成 error）。
    pub(crate) detect_canceled: Mutex<bool>,
    /// 正在运行的「生成高度图 / 林地边界」子进程（`scripts/build_derived.py`）。
    ///
    /// 为什么不复用 `detect`：两者都会往 `output/` 写文件（CHM/掩膜 vs 检测结果），
    /// 但**语义不同** —— 检测可以取消（半成品无害），生成中途杀掉会留下**半个 CHM**
    /// （比没有更糟：检测会读到它而不报错）。分开放，将来给 derive 加"不可取消"更清楚。
    pub(crate) derive: Mutex<Option<Child>>,
    /// 正在建金字塔的子进程（`tile_server.py --overviews-only`）。
    ///
    /// 为什么必须纳管：`OVERVIEW_BUILDING` 那个 AtomicBool **只活在本进程内存里**。
    /// 真实场景：用户点了「开始」，觉得慢，直接关窗；又双击重开，看到横幅还在，
    /// 再点一次「开始」。新进程的 AtomicBool 是全新的 false（放行），
    /// 而上一轮留下的孤儿进程还在往**同一个** `.part` 里写 4.7 GB ——
    /// Windows 下两边必撞 `PermissionError: [WinError 32] 另一个程序正在使用此文件`。
    ///
    /// 所以：① 启动前先杀掉上一轮的；② 退出钩子统一 kill；③ AtomicBool 仍保留，
    /// 它防的是"同一进程内连点"，两者互补而不是重复。
    pub(crate) overviews: Mutex<Option<Child>>,
    /// 多任务后台检测队列（串行执行，不阻塞前台复核已完成任务）
    pub(crate) queue: Mutex<tasks::QueueState>,
    /// 读写 tasks.json 的互斥锁，避免并发刷新覆盖
    pub(crate) tasks_lock: Mutex<()>,
}

#[derive(Serialize)]
pub(crate) struct ServiceStatus {
    pub(crate) backend_url: String,
    pub(crate) tile_server_running: bool,
    pub(crate) backend: Option<String>,
    pub(crate) project_root: Option<String>,
}

/// 前端启动时问"我现在该显示什么"：要不要引导用户选影像？
#[derive(serde::Serialize)]
pub(crate) struct AppStatus {
    /// 后端执行方式（打包运行时 / 开发态解释器），排障用
    pub(crate) backend: Option<String>,
    /// 瓦片服务是否在监听
    pub(crate) tile_running: bool,
    /// 当前配置的影像与结果路径
    pub(crate) image: Option<String>,
    pub(crate) gaps: Option<String>,
    /// 当前区块名（由影像文件名算出，同时是结果文件前缀与缓存目录名）。
    ///
    /// 前端拿它拼检测参数（`job`），这样"界面上的区块名"与"磁盘上的文件名"
    /// 永远是同一个 —— 以前前端写死 `wgr17-desktop`，换影像后结果文件名不变，
    /// 于是 block B 的结果覆盖了 block A 的。
    pub(crate) job: Option<String>,
    /// 数据根目录（提示用户"文件该放哪"时显示）
    pub(crate) data_root: String,
    /// true = 还没有可用影像，前端应显示「选择影像」引导
    pub(crate) needs_setup: bool,
    /// 启动阶段"用户该知道的事"（迁移结果 / 配置损坏 / 缓存合并 / 归属异常）。
    ///
    /// 为什么放在状态里而不是发事件：这些事发生在 `setup()`，那时前端还没起来，
    /// `emit` 会丢。攒在 `STARTUP_NOTICES` 里等前端来问，取走即清空（一次性）。
    pub(crate) notices: Vec<String>,
}

/// 找数据的基准目录：开发态是仓库根（`drone data/`、`output/` 都在这），
/// 打包态是可写的数据根（`%LOCALAPPDATA%\fgd\data`）。
///
/// ⚠️ 不能一律用 `bundled_data_root` —— 开发态那样会去 `%LOCALAPPDATA%` 找，
/// 明明仓库里就有影像却弹"请选择影像"，非常反直觉。
pub(crate) fn data_base(app: &tauri::AppHandle) -> PathBuf {
    match resolve_backend(app) {
        Some(Backend::Dev { root, .. }) => root,
        _ => bundled_data_root(app),
    }
}

/// 从配置 + 默认探测里找影像。
/// 顺序：用户上次选的 → 数据根下的 `drone data/WGR17-002.tif` → 数据根下的 `WGR17-002.tif`
pub(crate) fn resolve_image(app: &tauri::AppHandle) -> Option<PathBuf> {
    let cfg = load_config();
    if let Some(p) = cfg.image {
        let pb = PathBuf::from(p);
        if pb.exists() {
            return Some(pb);
        }
    }
    let data = data_base(app);
    for cand in [
        data.join("drone data").join("WGR17-002.tif"),
        data.join("drone data").join("WGR17.tif"),
        data.join("WGR17-002.tif"),
        data.join("WGR17.tif"),
    ] {
        if cand.exists() {
            return Some(cand);
        }
    }
    None
}

/// 瓦片服务该用哪张影像：建金字塔时若产生了副本（cfg.tile_source），优先用它。
/// 副本不存在（被清理了）就回落到原图 —— 绝不因为一个缓存文件缺失而打不开。
///
/// ⚠️ **只给瓦片服务用**。检测链路必须继续走 `resolve_image`：
///    副本的像素与原图完全相同，但它的路径不在检测参数指纹里，
///    换过去会让"同一张影像"算出两套缓存。
pub(crate) fn resolve_tile_source(app: &tauri::AppHandle) -> Option<PathBuf> {
    let cfg = load_config();
    if let Some(p) = cfg.tile_source {
        let pb = PathBuf::from(p);
        if pb.exists() {
            return Some(pb);
        }
    }
    resolve_image(app)
}


/// 写一行日志到 `%LOCALAPPDATA%\fgd\logs\app.log` 并同步打到 stderr。
///
/// 为什么需要它：release 版是 `windows_subsystem = "windows"`，没有控制台，
/// `println!` / `eprintln!` 全部丢失 —— 用户报"打不开/没影像"时完全无从下手。
/// 这个文件是唯一能看到"后端到底找到没、瓦片服务起来没"的地方。
pub(crate) fn log_line(msg: &str) {
    eprintln!("[fgd] {msg}");
    let Ok(local) = std::env::var("LOCALAPPDATA") else {
        return;
    };
    let dir = PathBuf::from(local).join("fgd").join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return;
    }
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("app.log"))
    {
        use std::io::Write;
        let _ = writeln!(f, "[{stamp}] {msg}");
    }
}

/// 按后端形态构造命令，统一注入环境变量与 `CREATE_NO_WINDOW`。
pub(crate) fn build_command(backend: &Backend, args: &[String], bundled_cwd: &Path) -> Command {
    let mut cmd = match backend {
        Backend::Bundled(exe) => {
            let mut c = Command::new(exe);
            // ⚠️ 打包态的工作目录必须是**可写**的数据根，不能是 exe 所在目录
            //    （装到 Program Files 时那目录只读，写 output/ 与瓦片缓存会失败）。
            c.current_dir(bundled_cwd);
            c.env("FGD_DATA_ROOT", bundled_cwd);
            c
        }
        Backend::Dev { python, root } => {
            let mut c = Command::new(python);
            c.current_dir(root);
            c
        }
    };
    for a in args {
        cmd.arg(a);
    }
    // Windows 非控制台管道默认 cp936：中文日志/路径会乱码或抛错；
    // PYTHONUNBUFFERED 让 progress 事件实时吐出（否则攒满 8 KB 才发）。
    cmd.env("PYTHONUNBUFFERED", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONUTF8", "1")
        // 执行单 13.2：令牌只走环境变量，不进命令行参数（进程列表看得到）
        .env("FGD_TOKEN", &session_tokens().0)
        .env("FGD_ADMIN_TOKEN", &session_tokens().1);

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}


/// 前端启动时问一次：现在有没有可用影像？要不要显示引导？
#[tauri::command]
fn get_status(app: tauri::AppHandle) -> AppStatus {
    let cfg = load_config();
    let image = resolve_image(&app);
    // 名字分配不出来时 job 留空 —— 这只是"界面显示当前区块名"的字段，
    // 不该因为一个显示值让整个 get_status 失败。
    let job = image
        .as_ref()
        .and_then(|p| job_id_for_output(&data_base(&app), p).ok());
    AppStatus {
        backend: resolve_backend(&app).map(|b| b.describe()),
        tile_running: port_open(active_port()),
        image: image.as_ref().map(|p| p.display().to_string()),
        gaps: cfg
            .gaps
            .clone()
            .or_else(|| resolve_gaps(&app).map(|p| p.display().to_string())),
        job,
        data_root: data_base(&app).display().to_string(),
        needs_setup: image.is_none(),
        notices: current_notices(),
    }
}

/// 换影像且没有同时指定新结果时，必须清掉旧结果路径。
///
/// 为什么：旧结果属于上一张影像（网格原点/坐标系都可能不同）。继续挂着会让前端
/// 认为"检测已完成"直接跳到「复核结果」，同时弹"结果没读到"（2026-10-21 实测）。
///
/// 抽成纯函数而不是留在 `set_data_paths` 里内联判断：那个命令要碰文件系统、
/// 配置文件、子进程和 AppHandle，写集成测试的成本远高于收益，
/// 而这里出错的代价是"界面状态错乱"这种不报错、只让人困惑的故障 ——
/// 恰恰是最需要被测试钉住的一类。纯函数四个分支覆盖完，测试是确定性的。
pub(crate) fn should_clear_gaps(
    _old_image: &Option<String>,
    _new_image: &Option<String>,
    gaps_given: bool,
) -> bool {
    // ⚠️ 不再要求"影像变了"。
    //
    // 用户点「换一张影像」再选**同一张** tif 时，意图是"重新开始"，不是"继续上次"。
    // 旧逻辑 `new_image != old_image && !gaps_given` 在这种情形下返回 false →
    // cfg.gaps 保留 → 前端一加载就跳回第 4 步（2026-10-23 实测）。
    // `gaps_given` 仍然要尊重：用户明确指定了结果文件时不能清。
    !gaps_given
}

/// 用户选了影像（或结果文件）→ 存配置 + 重启瓦片服务。
///
/// `restart_tile_server` 内部会先 kill 旧进程再起新的，所以这里直接复用，
/// 但要把旧进程杀掉后等端口释放（它已经做了）。
#[tauri::command]
fn set_data_paths(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    image: Option<String>,
    gaps: Option<String>,
) -> Result<AppStatus, String> {
    let mut cfg = load_config();
    let old_image = cfg.image.clone();
    let image_given = image.is_some();
    let gaps_given = gaps.is_some();
    if let Some(p) = image {
        let pb = PathBuf::from(&p);
        if !pb.exists() {
            return Err(format!("影像文件不存在：{p}"));
        }
        cfg.image = Some(p);
    }
    // ⚠️ 换影像且没指定新结果时，**必须清掉旧结果**：
    //    旧结果是上一张影像跑出来的，网格原点/坐标系都可能完全不同，
    //    继续挂着会让前端认为"检测已完成"直接跳到「复核结果」，
    //    同时弹出"结果没读到"（2026-10-21 公司电脑实测）。
    //    判定条件抽在 should_clear_gaps 里（有单测）。
    //
    //    清掉之后**不等于结果为空**：下面会按新影像的 job 再找一次它自己的结果
    //    —— "切回 block A 还能看到 A 的结果"就是靠这一步实现的。
    //
    // 换影像时 `tile_source`（金字塔副本）也必须一起清：副本属于上一张影像，
    // 留着会让瓦片服务继续显示**旧影像**，而界面上完全看不出来 ——
    // 这比"换影像跳复核"更难发现。下次建金字塔时自然会重新写。
    if cfg.image != old_image {
        cfg.tile_source = None;
    }
    if should_clear_gaps(&old_image, &cfg.image, gaps_given) {
        cfg.gaps = None;
    }
    if let Some(g) = gaps {
        let pb = PathBuf::from(&g);
        if pb.exists() {
            cfg.gaps = Some(g);
        } else if let Some(fixed) = rebase_to_data_root(&g) {
            // 前端可能还拿着搬迁前的旧绝对路径（settings 缓存 / 向导里的显示值）。
            // 同名文件在数据根下 → 用新路径，不打断用户。
            log_line(&format!("结果路径已过期，改用数据根下的同名文件：{g} → {fixed}"));
            cfg.gaps = Some(fixed);
        } else {
            return Err(format!("结果文件不存在：{g}"));
        }
    }

    // ---- 用户指定的结果文件：归属不对就**说出来**（审计 G 条）----
    //
    // 以前这里什么都不校验：`status.gaps` 与向导的"✓ 结果文件"会指向一个
    // 属于**别的区块**的文件，而 Python 侧会按 foreign 拒掉它 → 地图上什么都没有，
    // 用户看到的是"我明明选了文件却不生效"。这里不拦（用户明确选了就尊重），
    // 但必须在界面挂一句，否则他会一直以为是软件坏了。
    if gaps_given {
        if let (Some(g), Some(img)) = (cfg.gaps.as_ref(), cfg.image.as_ref()) {
            if !gaps_belongs_to(Path::new(g), Path::new(img)) {
                note(&format!(
                    "你指定的结果文件可能不属于当前影像：{}。\
                     已按你的选择继续使用，但地图上可能不显示它的空地\
                     （换影像后请用「⋯ 更多 → 重新载入结果」）。",
                    file_label(Path::new(g))
                ));
            }
        }
    }

    // ---- 按区块（job）把"属于这张影像的东西"一起切过去 ----
    //
    // 这是多区块的核心：每张影像有自己的结果 / 高度图 / 瓦片缓存。
    // 用户从 block B 切回 block A 时，这里会把 A 的结果与高度图重新挂上，
    // 界面上立刻能看到 A 的东西 —— 而不是"切回去什么都没有"。
    let data = data_base(&app);
    // 名字分配不出来（同名影像已用尽候选名）→ **当场把错误抛给前端**，
    // 不要"猜一个名字"往下走：猜错就是挂上别人的结果 / 高度图，
    // 而那种错在界面上完全看不出来。此时也**不写 settings**（见下），
    // 下次启动仍用上一张影像，用户改个文件名重选即可。
    let job = match cfg.image.as_ref() {
        Some(i) => Some(job_id_for_output(&data, Path::new(i))?),
        None => None,
    };
    if !gaps_given {
        // 没指定结果 → 用这个区块自己的结果（有就用，没有就空着）
        cfg.gaps = job
            .as_ref()
            .map(|j| job_gaps_path(&data, j))
            .filter(|p| p.exists())
            .map(|p| p.display().to_string());
    }
    // 高度图同理：**绝不沿用上一张影像的 CHM**。以前它是写死的 `output/chm.tif`，
    // 换区块后 B 会拿 A 的树高算高程 —— 数字自洽、没有报错，但坑挖错地方。
    // 现在除了按区块名，还要过一遍**归属元数据**：同名影像只生成过高度图时，
    // 文件名一样但内容属于别人（`usable_chm` 会拒掉）。
    cfg.chm = match (job.as_ref(), cfg.image.as_ref()) {
        (Some(j), Some(i)) => usable_chm(&data, j, Path::new(i)),
        _ => None,
    }
    .map(|p| p.display().to_string());
    if let Some(j) = job.as_ref() {
        if cfg.chm.is_none() && job_chm_path(&data, j).is_file() {
            note(&format!(
                "区块 {j} 的高度图属于别的影像（同名不同图），已忽略。\
                 请在「⋯ 更多 → 生成高度图」里重算一次再检测，否则检测会退化成纯 RGB。"
            ));
        }
    }
    if let Some(j) = &job {
        log_line(&format!(
            "已切换到区块 {j}（结果：{} · 高度图：{}）",
            if cfg.gaps.is_some() { "有" } else { "无" },
            if cfg.chm.is_some() { "有" } else { "无" },
        ));
    }
    save_config(&cfg)?;
    if image_given {
        if let (Some(j), Some(i)) = (job.as_ref(), cfg.image.as_ref()) {
            task_commands::undismiss_task(&app, &state, j, i);
        }
    }
    log_line(&format!(
        "用户选择数据：影像={:?} 结果={:?}",
        cfg.image, cfg.gaps
    ));
    commit_data_config(&app, &state)
}


/// 配置已写好之后的那一半：优先热切换常驻瓦片服务（毫秒级秒切），失败再回退重启。
pub(crate) fn commit_data_config(
    app: &tauri::AppHandle,
    state: &tauri::State<'_, Services>,
) -> Result<AppStatus, String> {
    // 优先走常驻瓦片服务热切换（避免每次切任务杀掉并重拉 Python 进程等待 3~5 秒）
    let port = active_port();
    if port_open(port) {
        let is_ours = http_get_meta(port)
            .map(|b| is_our_meta(&b))
            .unwrap_or(false);
        if is_ours {
            let cfg = load_config();
            let served_src = cfg
                .tile_source
                .as_deref()
                .map(PathBuf::from)
                .filter(|p| p.is_file())
                .or_else(|| resolve_image(app));
            if let Some(src) = served_src {
                let gaps_opt = resolve_gaps(app);
                let locked = gaps_opt.is_some();
                match http_post_switch_source(port, &src, gaps_opt.as_deref(), locked) {
                    Ok(_) => {
                        log_line(&format!(
                            "热切换瓦片服务成功（零重启）→ {}",
                            src.display()
                        ));
                        return Ok(get_status(app.clone()));
                    }
                    Err(e) => {
                        log_line(&format!("热切换失败，回退到重启瓦片服务：{e}"));
                    }
                }
            }
        }
    }

    // 回退路径：重启瓦片服务（旧的可能在跑着"没有影像"的实例，或者尚未启动）
    if let Some(mut child) = state.tile.lock().map_err(|e| e.to_string())?.take() {
        let _ = child.kill();
        let _ = child.wait();
    }
    for _ in 0..40 {
        if !port_open(active_port()) {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    // 主动换数据不算"异常退出"，别把上一轮的退出码留成这一轮的证据
    *TILE_EXIT.lock().unwrap_or_else(|e| e.into_inner()) = None;
    match start_tile_server(app, state) {
        Ok(msg) => log_line(&msg),
        Err(e) if e == NEED_IMAGE => {}
        Err(e) => {
            log_line(&format!("重启瓦片服务失败：{e}"));
            // ⚠️ 必须**当场抛回前端**，不能只写日志。
            //    以前这里吞掉了错误，前端只好空等 120 秒再弹一句
            //    "请确认①文件占用②标准GeoTIFF③磁盘空间"—— 三条全都不对。
            //    现在端口被别的程序占住这类硬失败会立刻显示真因。
            return Err(e);
        }
    }

    Ok(get_status(app.clone()))
}


// ============================================================================
//  文件读取 / 打开目录（P2：KML 导入与导出后的一步操作）
// ============================================================================

/// 读取文本文件（KML / GeoJSON）。
///
/// 为什么要 Rust 读而不是前端 `fetch('file://...')`：
/// Tauri 的 webview 有 CSP，`file://` 默认被拦；走 IPC 一次读完最简单。
///
/// ⚠️ 大小上限 16 MB：KML 通常几十 KB，真给了个几百 MB 的文件说明用户
///    选错了（比如选了 tif），直接报错比让 webview 卡死好。
#[tauri::command]
fn read_text_file(path: String) -> Result<String, String> {
    const MAX_BYTES: u64 = 16 * 1024 * 1024;
    let p = PathBuf::from(&path);
    if !p.exists() {
        return Err(format!("文件不存在：{path}"));
    }
    let meta = std::fs::metadata(&p).map_err(|e| format!("读不到文件信息：{e}"))?;
    if meta.len() > MAX_BYTES {
        return Err(format!(
            "文件太大（{:.1} MB），范围文件通常只有几十 KB —— 是不是选错了？",
            meta.len() as f64 / 1_048_576.0
        ));
    }
    let bytes = std::fs::read(&p).map_err(|e| format!("读取失败：{e}"))?;
    // KML 有时是 GBK（老版本奥维），非法 UTF-8 时退化成有损解码而不是直接失败
    Ok(String::from_utf8(bytes)
        .unwrap_or_else(|e| String::from_utf8_lossy(e.as_bytes()).to_string()))
}

/// 将验证集标注等文本导出结果原子写入用户通过原生保存对话框选定的路径。
///
/// 为什么不直接用前端 `<a download>`：Tauri WebView2 会静默忽略 detached `blob:` 下载链接，
/// 点击「导出标注结果」既不弹窗也不落盘；改由 `dialog::save` + 本命令写入。
#[tauri::command]
fn write_text_file(path: String, content: String) -> Result<String, String> {
    const MAX_BYTES: usize = 16 * 1024 * 1024;
    if content.len() > MAX_BYTES {
        return Err(format!(
            "文本内容过大（{:.1} MB），超出导出限制",
            content.len() as f64 / 1_048_576.0
        ));
    }
    let p = PathBuf::from(&path);
    if let Some(parent) = p.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent).map_err(|e| format!("创建目标目录失败：{e}"))?;
        }
    }
    let tmp = p.with_extension("json.tmp");
    std::fs::write(&tmp, content.as_bytes()).map_err(|e| format!("写入临时文件失败：{e}"))?;
    if p.exists() {
        let _ = std::fs::remove_file(&p);
    }
    if let Err(e) = std::fs::rename(&tmp, &p) {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("写入目标文件失败：{e}"));
    }
    Ok(p.to_string_lossy().to_string())
}

/// 决定「打开输出目录」应当打开的目录：若本次导出过且目录仍在，开本次导出目录；
/// 否则一律落回当前数据根下的 `output/`（避免 `App.tsx` 传 `'.'` 打开 `desktop/src-tauri`）。
pub(crate) fn resolve_output_dir_to_open(preferred: Option<&Path>, data_root: &Path) -> PathBuf {
    if let Some(p) = preferred {
        if !p.as_os_str().is_empty() && p.is_dir() {
            return p.to_path_buf();
        }
    }
    job_layout::output_dir(data_root)
}

#[tauri::command]
fn open_output_dir(app: tauri::AppHandle, preferred: Option<String>) -> Result<String, String> {
    let pref = preferred
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(Path::new);
    let target = resolve_output_dir_to_open(pref, &data_base(&app));
    std::fs::create_dir_all(&target).map_err(|e| format!("创建输出目录失败：{e}"))?;
    open_path(target.to_string_lossy().to_string())
}

/// 在系统资源管理器里打开目录（或选中文件）。
///
/// 导出完成后用户最想做的事就是"去文件夹里拷走" —— 少点几次鼠标。
#[tauri::command]
fn open_path(path: String) -> Result<String, String> {
    let p = PathBuf::from(&path);
    if !p.exists() {
        return Err(format!("路径不存在：{path}"));
    }
    // 传文件时用 /select, 让资源管理器直接选中它
    let target = if p.is_dir() {
        p.clone()
    } else {
        p.parent().map(|d| d.to_path_buf()).unwrap_or_else(|| p.clone())
    };
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        // ⚠️ explorer.exe **不认 `\\?\` 前缀**（LongPath 形式）：
        //    传 `\\?\D://...//data` 给它，它会退化成打开**父目录**
        //    （2026-10-23 实测：「打开输出目录」跳到了 D://Forest Gap Detection，
        //     而不是 D://Forest Gap Detection\data）。
        //    必须剥掉前缀；UNC 路径要还原成 `\\server\share`。
        let shown = strip_long_prefix_str(&target.to_string_lossy());
        let mut cmd = Command::new("explorer");
        cmd.arg(&shown);
        cmd.creation_flags(CREATE_NO_WINDOW);
        cmd.spawn().map_err(|e| format!("打开资源管理器失败：{e}"))?;
    }
    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg(target.as_os_str())
            .spawn()
            .map_err(|e| format!("打开访达失败：{e}"))?;
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        Command::new("xdg-open")
            .arg(target.as_os_str())
            .spawn()
            .map_err(|e| format!("打开文件管理器失败：{e}"))?;
    }
    log_line(&format!("已打开：{}", target.display()));
    Ok(target.to_string_lossy().to_string())
}

#[tauri::command]
fn backend_url() -> String {
    format!("http://127.0.0.1:{}", active_port())
}

/// 前端请求瓦片服务要带的会话令牌（执行单 13.2）。只给会话令牌，管理令牌留在外壳。
#[tauri::command]
fn backend_token() -> String {
    session_tokens().0.clone()
}

/// 导出前登记用户选的目录（执行单 13.2 第 5 层）。前端在调 `/export` 之前先调它。
#[tauri::command]
fn allow_export_dir(path: String) -> Result<(), String> {
    let p = PathBuf::from(path.trim());
    if !p.is_absolute() || !p.is_dir() {
        return Err(format!("不是已存在的绝对目录：{}", p.display()));
    }
    http_post_allow_root(active_port(), &p)
}

#[tauri::command]
fn service_status(app: tauri::AppHandle) -> ServiceStatus {
    ServiceStatus {
        backend_url: format!("http://127.0.0.1:{}", active_port()),
        // 端口有人听 ≠ 我们的服务在跑（别的程序也可能占着 8765）。
        // 这里必须验身份，否则这个"状态"会在最需要它的时候撒谎。
        tile_server_running: is_our_service(),
        backend: resolve_backend(&app).map(|b| b.describe()),
        project_root: project_root(&app).map(|p| p.display().to_string()),
    }
}


#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    // 单实例：必须在建窗口、起服务之前判 —— 否则第二个实例已经把 8765 抢了
    if already_running() {
        show_already_running();
        return;
    }
    tauri::Builder::default()
        // 原生文件选择框：让用户在界面里选影像/结果，而不是去某个隐藏目录放文件
        .plugin(tauri_plugin_dialog::init())
        .manage(Services::default())
        .invoke_handler(tauri::generate_handler![
            backend_url,
            backend_token,
            allow_export_dir,
            service_status,
            tile_server::tile_diagnose,
            overviews::restart_tile_server,
            detect_runner::run_detect,
            preflight::preflight_detect,
            preflight::preflight_derived,
            detect_runner::run_build_derived,
            read_text_file,
            write_text_file,
            open_path,
            open_output_dir,
            detect_runner::cancel_detect,
            detect_runner::detect_status,
            get_status,
            set_data_paths,
            blocks::list_blocks,
            blocks::switch_block,
            task_commands::list_tasks,
            task_commands::create_task,
            task_commands::update_task,
            task_commands::delete_task,
            task_commands::open_task,
            task_commands::enqueue_detect_tasks,
            task_commands::cancel_queue_task,
            task_commands::get_queue_status,
            task_commands::export_diagnostic_bundle,
            task_commands::save_task_checkin,
            task_commands::load_task_checkin,
            task_commands::run_change_detect,
            overviews::build_overviews,
            overviews::overview_plan
        ])
        .setup(|app| {
            let handle = app.handle().clone();
            // 一次性迁移产物目录布局：`output/jobs` → `output/caches`，
            // 并把升级前的单区块产物改成按区块（job）命名。
            //
            // best-effort：**任何失败只记日志，绝不阻塞启动**。迁移只做 rename、
            // 从不删除任何文件；用户的数据比"目录整洁"重要得多。
            let mig_base = data_base(&handle);
            // 提示影像：`output/chm.tif` 自身不含影像信息，只能靠 settings 里记的
            // 那一张来定区块名 —— "只生成过高度图、从没跑过检测"的用户没有老结果可读，
            // 没有这个提示那张高度图就永远留在旧名字上（检测会静默退化成纯 RGB）。
            let hint = load_config().image.map(PathBuf::from);
            for note_text in migrate_output_layout_with_hint(&mig_base, hint.as_deref()) {
                // 用 `note` 而不是 `log_line`：这些提示里有"配置损坏 / 缓存合并 /
                // 老结果没迁过去"这类**用户必须知道**的事，只写 app.log 等于没说
                //（release 没有控制台，日志文件用户不会去找）。
                note(&note_text);
            }
            let state = app.state::<Services>();
            match start_tile_server(&handle, &state) {
                Ok(msg) => log_line(&msg),
                Err(e) if e == NEED_IMAGE => {
                    log_line("首次启动：等待用户在界面里选择正射影像");
                }
                Err(e) => log_line(&format!(
                    "瓦片服务未启动：{e}（前端会显示排查提示，多边形仍可查看/编辑）"
                )),
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            // 关窗前的拦截：检测 / 生成正在跑时先劝一句。
            //
            // 为什么在 Rust 侧做而不是前端弹框：CloseRequested 是外壳事件，
            // 此时前端可能已经开始卸载，自定义弹框会闪一下就没了。
            // 用系统原生 dialog 最稳（也不受前端崩溃影响）。
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                let app = window.app_handle().clone();
                let (detecting, deriving) = app
                    .try_state::<Services>()
                    .map(|s| {
                        let d = s.detect.lock().map(|g| g.is_some()).unwrap_or(false);
                        let dv = s.derive.lock().map(|g| g.is_some()).unwrap_or(false);
                        (d, dv)
                    })
                    .unwrap_or((false, false));

                // 空闲时正常关闭，不打扰
                if !detecting && !deriving {
                    return;
                }

                api.prevent_close();

                let (title, body) = if detecting {
                    (
                        "检测正在运行",
                        "检测通常需要 3~6 分钟。\n\n\
                         现在关闭会中断检测：已完成的部分不会损坏（结果是原子写入的），\
                         但要重新跑一遍才能拿到完整结果。\n\n\
                         建议等它跑完再关闭。",
                    )
                } else {
                    (
                        "正在生成高度图与林地边界",
                        "关闭窗口后它会在后台继续跑完（只是看不到进度），\
                         完成后产物可直接使用。\n\n\
                         如果你想立刻停止，选「中断并退出」。",
                    )
                };

                let app2 = app.clone();
                app.dialog()
                    .message(body)
                    .title(title)
                    .kind(MessageDialogKind::Warning)
                    .buttons(MessageDialogButtons::OkCancelCustom(
                        "继续等待（不关闭）".to_string(),
                        "中断并退出".to_string(),
                    ))
                    .show(move |proceed| {
                        // proceed = 点了「继续等待」→ 什么都不做，窗口保持打开
                        if proceed {
                            return;
                        }
                        // 执意退出：杀掉检测进程。
                        // `derive` 刻意不杀 —— 它正在写的是一份有用的产物，
                        // 让它跑完比留半个 CHM 更好（与 RunEvent::Exit 的取舍一致）。
                        if let Some(state) = app2.try_state::<Services>() {
                            if let Ok(mut q) = state.queue.lock() {
                                q.pending.clear();
                                q.active = None;
                            }
                            if let Ok(mut g) = state.detect.lock() {
                                if let Some(mut c) = g.take() {
                                    let _ = c.kill();
                                    let _ = c.wait();
                                }
                            }
                        }
                        app2.exit(0);
                    });
            }
        })
        .build(tauri::generate_context!())
        .expect("构建 Tauri 应用失败")
        .run(|app, event| {
            // 退出时别留孤儿 python 进程（否则下次启动端口被占）
            if matches!(event, RunEvent::Exit) {
                if let Some(state) = app.try_state::<Services>() {
                    if let Ok(mut guard) = state.tile.lock() {
                        if let Some(mut child) = guard.take() {
                            let _ = child.kill();
                        }
                    }
                    // 检测进程也要清 —— 否则关窗后后台还在跑 350 秒的批处理
                    if let Ok(mut guard) = state.detect.lock() {
                        if let Some(mut child) = guard.take() {
                            let _ = child.kill();
                            let _ = child.wait();
                        }
                    }
                    // 建金字塔进程必须杀：`.part` 机制保证半成品下次会被清掉，
                    // 杀掉是安全的；不杀则关窗后它还在写几个 GB，而且下次启动
                    // 再点「开始」会两个进程抢同一个 `.part`（WinError 32）。
                    if let Ok(mut guard) = state.overviews.lock() {
                        if let Some(mut child) = guard.take() {
                            let _ = child.kill();
                            let _ = child.wait();
                        }
                    }
                    // `derive`（生成 CHM/掩膜）刻意**不杀**：它正在写的是一份有用的
                    // 产物，让它跑完比留半个 CHM 更好（检测读到半截 CHM 不报错，
                    // 那才是灾难）。代价是关窗后它会自己跑完再退出 ——
                    // 这是权衡后的选择，不是遗漏。
                }
            }
        });
}

