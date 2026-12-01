//! 应用配置（settings.json）、运行后端定位与便携数据目录管理。

use crate::*;

/// 仓库根：开发态是 `desktop/src-tauri` 往上两级；打包后取资源目录的上一级。
pub(crate) fn project_root(app: &tauri::AppHandle) -> Option<PathBuf> {
    if let Ok(res) = app.path().resource_dir() {
        // 打包后不把整个仓库塞进去（太大），只带 scripts/ 与 .venv 等价物，
        // 因此这里优先返回资源目录本身。
        let cand = res.join("app");
        if cand.exists() {
            return Some(cand);
        }
        if res.join("scripts").exists() {
            return Some(res);
        }
    }
    let dev = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..");
    dev.canonicalize().ok()
}

/// 找 Python 解释器。优先级：
/// 1. 环境变量 `FGD_PYTHON`（运维/排障时覆盖）
/// 2. 打包后的 `resources/python/`（裁定：`--onedir` 或 python-build-standalone，
///    **严禁 `--onefile`** —— 每次启动解压 350 MB 到 %TEMP%，冷启动 6~10 s 且易被杀软拦）
/// 3. 开发态仓库根的 `.venv`
/// 后端执行方式 —— 生产与开发走两条路，**互不破坏**。
///
/// | 形态 | 用什么 | 场景 |
/// |---|---|---|
/// | `Bundled` | `py-runtime/desktop_entry/desktop_entry.exe` | 安装包 / 免安装目录 |
/// | `Dev` | 仓库 `.venv/Scripts/python.exe` + `scripts/*.py` | 日常开发 |
///
/// 打包版是**单入口**（`scripts/desktop_entry.py`）：靠第一个参数分发到
/// `tile_server` 或 `sidecar`，两个服务共享同一份 `_internal` 动态库
/// —— 否则 rasterio/numpy/scipy/shapely/pyproj 会被复制两遍，包体翻倍。
pub(crate) enum Backend {
    Bundled(PathBuf),
    Dev { python: PathBuf, root: PathBuf },
}

impl Backend {
    pub(crate) fn describe(&self) -> String {
        match self {
            Backend::Bundled(p) => format!("打包运行时 {}", p.display()),
            Backend::Dev { python, .. } => format!("开发态解释器 {}", python.display()),
        }
    }

    pub(crate) fn is_bundled(&self) -> bool {
        matches!(self, Backend::Bundled(_))
    }
}

/// 开发构建是否优先用仓库源码（`.venv` + `scripts/*.py`）。
///
/// 2026-12-02 用户要求："不管是本地启动，还是构建安装包，都确保使用最新代码"。
/// 以前开发态也是"打包运行时优先"：`tauri dev` 会把 `desktop/runtime/desktop_entry`
/// 复制进 `target/debug/py-runtime/`，于是开发模式**悄悄跑上一次打包时的旧算法**
/// （实测：源码 12-02 已改，开发模式用的复制件还是 12-01 19:47 的），而且不报错。
///
/// 用编译期开关而不是启动脚本里设环境变量：直接 `npm run tauri dev` 也一样生效。
/// 发布构建（安装包）`debug_assertions` 为假 → 仍是打包运行时优先；
/// 安装包里的运行时是否最新，由 `build_desktop_runtime.ps1 -CheckStale` 的内容指纹把关。
pub(crate) const PREFER_DEV_SOURCE: bool = cfg!(debug_assertions);

/// 后端的两种来源（`FGD_BACKEND` 之外）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum BackendSource {
    /// 仓库 `.venv` 解释器直接跑 `scripts/*.py`：改了就生效
    DevSource,
    /// PyInstaller 打包的 `desktop_entry.exe`：打包那一刻的代码快照
    Bundled,
}

/// 两种来源的查找顺序。抽成纯函数，便于单测锁住"开发优先源码、发布优先打包"。
pub(crate) fn backend_search_order(prefer_dev_source: bool) -> [BackendSource; 2] {
    if prefer_dev_source {
        [BackendSource::DevSource, BackendSource::Bundled]
    } else {
        [BackendSource::Bundled, BackendSource::DevSource]
    }
}

/// 找后端执行器：
/// 1. `FGD_BACKEND` 环境变量（永远最高；开发态想专门测打包运行时就设它）
/// 2. 之后按 [`backend_search_order`]：
///    - 开发构建：仓库 `.venv` 源码 → 打包运行时（`.venv` 不存在时兜底）
///    - 发布构建：`resources/py-runtime/desktop_entry.exe`（安装包）→ 应用同级
///      `py-runtime/`（免安装 zip）→ 仓库 `.venv`
pub(crate) fn resolve_backend(app: &tauri::AppHandle) -> Option<Backend> {
    if let Ok(p) = std::env::var("FGD_BACKEND") {
        let pb = PathBuf::from(p);
        if pb.exists() {
            // 名字里带 python 就当解释器，否则当打包入口
            let is_python = pb
                .file_name()
                .and_then(|n| n.to_str())
                .map(|n| n.to_lowercase().contains("python"))
                .unwrap_or(false);
            if is_python {
                let root = project_root(app)?;
                return Some(Backend::Dev { python: pb, root });
            }
            return Some(Backend::Bundled(pb));
        }
    }

    for src in backend_search_order(PREFER_DEV_SOURCE) {
        let found = match src {
            BackendSource::DevSource => dev_source_backend(app),
            BackendSource::Bundled => bundled_backend(app),
        };
        if found.is_some() {
            return found;
        }
    }
    None
}

/// 打包运行时：资源目录 / 应用同级的 `py-runtime`。
fn bundled_backend(app: &tauri::AppHandle) -> Option<Backend> {
    let mut search_dirs: Vec<PathBuf> = Vec::new();
    if let Ok(res) = app.path().resource_dir() {
        search_dirs.push(res.clone());
        search_dirs.push(res.join("py-runtime"));
        // 免安装：主程序同级的 py-runtime
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                search_dirs.push(dir.to_path_buf());
                search_dirs.push(dir.join("py-runtime"));
            }
        }
    }
    // ⚠️ 两种布局都要认：
    //   · `py-runtime/desktop_entry/desktop_entry.exe` —— 当前 tauri.conf.json 的
    //     目录映射 `"../runtime/desktop_entry": "py-runtime/desktop_entry"` 的产物
    //   · `py-runtime/desktop_entry.exe` —— 若将来把映射改成 `"py-runtime"`
    //   少写一个变体就会出现"装好了却提示找不到后端"（实测踩过）。
    for dir in &search_dirs {
        for name in [
            "desktop_entry.exe",
            "desktop_entry/desktop_entry.exe",
            "desktop_entry",
        ] {
            let cand = dir.join(name);
            if cand.exists() {
                return Some(Backend::Bundled(cand));
            }
        }
    }
    None
}

/// 仓库源码：`<仓库>/.venv` 的解释器（后端按需拼 `scripts/*.py`）。
fn dev_source_backend(app: &tauri::AppHandle) -> Option<Backend> {
    let root = project_root(app)?;
    for cand in [".venv/Scripts/python.exe", ".venv/bin/python"] {
        let pb = root.join(cand);
        if pb.exists() {
            return Some(Backend::Dev {
                python: pb.canonicalize().ok()?,
                root,
            });
        }
    }
    None
}

/// 打包态的数据根目录：`resources/data` → 主程序同级 `data` → 主程序同级。
///
/// 打包版没有"仓库根"，而 `tile_server` 的默认探测（`drone data/`、`output/`）
/// 都是相对路径。所以这里给一个明确的工作目录，并把相对路径参数补成绝对路径。
/// 去掉 Windows 的 `\\?\` 长路径前缀（`\\?\UNC\` 还原成 `\\`）。
///
/// 为什么需要：Rust 的 `canonicalize` / Tauri 的 `resource_dir` 会返回 `\\?\` 形式，
/// 但**很多外部程序不认**——最典型的是 `explorer.exe`：给它
/// `\\?\D://a//b`，它会退化成打开 `D://a`（父目录）。
pub(crate) fn strip_long_prefix_str(s: &str) -> String {
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        return format!(r"\\{rest}");
    }
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        return rest.to_string();
    }
    s.to_string()
}

pub(crate) fn strip_long_prefix(p: PathBuf) -> PathBuf {
    let s = p.to_string_lossy();
    let out = strip_long_prefix_str(&s);
    PathBuf::from(out)
}

/// 实测目录可写（写探针再删）。Windows 上"目录存在"不代表能写 ——
/// 装到 Program Files 时安装目录是只读的，必须实测。
pub(crate) fn dir_is_writable(dir: &std::path::Path) -> bool {
    let probe = dir.join(".fgd-write-probe");
    let ok = std::fs::write(&probe, b"1").is_ok();
    let _ = std::fs::remove_file(&probe);
    ok
}

/// 递归复制目录，**总量超过 `cap` 就整体放弃**（避免首次启动卡在几 GB 的拷贝上）。
///
/// 返回复制成功的字节数；0 表示"太大没搬"。
pub(crate) fn copy_dir_capped(
    src: &std::path::Path,
    dst: &std::path::Path,
    cap: u64,
) -> std::io::Result<u64> {
    fn size_of(dir: &std::path::Path) -> u64 {
        let mut total = 0u64;
        if let Ok(rd) = std::fs::read_dir(dir) {
            for e in rd.flatten() {
                let p = e.path();
                match e.metadata() {
                    Ok(m) if m.is_dir() => total += size_of(&p),
                    Ok(m) => total += m.len(),
                    Err(_) => {}
                }
            }
        }
        total
    }
    fn copy_all(src: &std::path::Path, dst: &std::path::Path) -> std::io::Result<u64> {
        std::fs::create_dir_all(dst)?;
        let mut n = 0u64;
        for e in std::fs::read_dir(src)? {
            let e = e?;
            let from = e.path();
            let to = dst.join(e.file_name());
            if e.metadata()?.is_dir() {
                n += copy_all(&from, &to)?;
            } else {
                n += std::fs::copy(&from, &to)?;
            }
        }
        Ok(n)
    }
    let total = size_of(src);
    if total > cap {
        return Ok(0);
    }
    copy_all(src, dst)
}

/// 首次切到「程序旁边的 data/」时，把旧位置（%LOCALAPPDATA%\fgd\data）的数据搬过来。
///
/// 只搬小的两样：
///   · `settings.json`（记录影像路径，几 KB）
///   · `output/`（检测结果，通常几 MB；超过 200 MB 就放弃，避免首次启动卡住）
///
/// **影像本身不搬**：可能 5 GB，而且 settings.json 里存的是绝对路径，搬了反而失效。
pub(crate) fn migrate_from_localappdata(target: &std::path::Path) {
    let Ok(local) = std::env::var("LOCALAPPDATA") else {
        return;
    };
    let old = PathBuf::from(local).join("fgd").join("data");
    if !old.is_dir() || old == target {
        return;
    }
    // settings.json 的历史位置是 %LOCALAPPDATA%\fgd\settings.json（**不在 data/ 下**），
    // 所以这里要从上一级找，而不是 old.join("settings.json")。
    let dst_cfg = target.join("settings.json");
    if !dst_cfg.exists() {
        if let Some(src_cfg) = legacy_config_path() {
            if src_cfg.is_file() {
                let _ = std::fs::copy(&src_cfg, &dst_cfg);
            }
        }
    }
    let src_out = old.join("output");
    let dst_out = target.join("output");
    if src_out.is_dir() && !dst_out.exists() {
        let _ = copy_dir_capped(&src_out, &dst_out, 200 * 1024 * 1024);
    }
}

pub(crate) fn bundled_data_root(app: &tauri::AppHandle) -> PathBuf {
    // 1) 显式指定（运维 / 多套数据切换）
    if let Ok(p) = std::env::var("FGD_DATA_ROOT") {
        let pb = PathBuf::from(p);
        if pb.exists() {
            return pb;
        }
    }
    // 2) 安装目录里的 data/（可预置只读样例数据）
    if let Ok(res) = app.path().resource_dir() {
        let d = res.join("data");
        if d.exists() {
            return d;
        }
    }
    // 2.5) **便携模式：程序旁边的 data/** —— 数据跟着程序走，不占 C 盘。
    //
    // 用户要求（2026-10-23）："把数据存储在 D:\Forest Gap Detection 内，
    // 而不是把数据存储在 c 盘内"。装在 D 盘根目录时这里可写，优先用它。
    //
    // ⚠️ 必须实测可写再返回：装到 `C:\Program Files` 时安装目录只读，
    //    此时要老老实实回退到下面的 %LOCALAPPDATA%。
    // ⚠️ 只对**主程序**成立：`desktop_entry.exe` 在 py-runtime 子目录里，
    //    它不会走这里 —— 子进程的 cwd 由 `build_command` 显式传入。
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let d = dir.join("data");
            let usable = d.is_dir() || std::fs::create_dir_all(&d).is_ok();
            if usable && dir_is_writable(&d) {
                // 首次切换：把旧位置的小数据搬过来（幂等，已存在就跳过）
                migrate_from_localappdata(&d);
                // 剥掉 `\\?\` 前缀：这个值会显示在向导底部（"数据目录：…"），
                // 也会传给 `open_path`。带前缀既难看、explorer 又不认。
                return strip_long_prefix(d);
            }
        }
    }

    // 3) %LOCALAPPDATA%\fgd\data —— 兜底：程序目录不可写时用这里。
    //    安装到 Program Files 时安装目录是只读的，写不了 output/ 与瓦片缓存。
    if let Ok(local) = std::env::var("LOCALAPPDATA") {
        let d = PathBuf::from(local).join("fgd").join("data");
        if d.exists() {
            return d;
        }
        // 首次运行：建出来并返回（用户把 drone data/ 与 output/ 放进去即可）
        if std::fs::create_dir_all(&d).is_ok() {
            return d;
        }
    }
    // 4) 主程序同级（免安装 zip 场景）
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let d = dir.join("data");
            if d.exists() {
                return d.to_path_buf();
            }
            return dir.to_path_buf();
        }
    }
    PathBuf::from(".")
}

// ============================================================================
//  用户配置（记住"上次用的影像 / 结果文件"）
//  ---------------------------------------------------------------------------
//  为什么必须持久化：打包版没有"仓库根"，用户不可能每次都去某个隐藏目录放文件。
//  让他在界面里选一次影像，路径存到 `%LOCALAPPDATA%\fgd\settings.json`，
//  下次启动直接用 —— 这是"小白能用"的最低门槛。
// ============================================================================
#[derive(serde::Serialize, serde::Deserialize, Default, Clone)]
pub(crate) struct AppConfig {
    /// 正射影像路径（.tif）
    pub(crate) image: Option<String>,
    /// 检测结果路径（.geojson）；为空时瓦片服务会自己找默认位置
    pub(crate) gaps: Option<String>,
    /// 建金字塔时若产生了副本，瓦片服务改用它（检测仍用原图，像素完全相同）。
    /// 为空表示直接用 image。
    ///
    /// ⚠️ `#[serde(default)]` **不能省**：`load_config()` 是
    /// `serde_json::from_str(&text).unwrap_or_default()`，旧版 settings.json
    /// 没有这个字段 → 反序列化失败 → 静默返回 default → **用户的影像/结果路径
    /// 全被抹掉**，表现为"升级后软件又让我选一次影像"。加 default 后缺字段即 None。
    #[serde(default)]
    pub(crate) tile_source: Option<String>,
    /// 当前区块的高度图路径（`output/<job>-chm.tif`）。
    ///
    /// 为什么要在配置里记：检测要 chm，而它以前是写死的 `output/chm.tif` ——
    /// 多区块下那等于"所有区块共用一张高度图"，B 会拿 A 的树高算高程
    /// （结果看着正常、数字全错）。现在跟着 job 走，换影像时一起切。
    ///
    /// `#[serde(default)]` 同样**不能省**：旧版 settings.json 没有这个字段，
    /// 缺了它整份配置会反序列化失败 → 用户的影像/结果路径被静默抹掉。
    #[serde(default)]
    pub(crate) chm: Option<String>,
}

/// 配置文件**应该存在**的位置。
///
/// 便携模式（程序旁 `data/` 可写）→ `程序目录/data/settings.json`，
/// 跟数据放一起：用户能看见、能备份、换机器时拷一个目录就够。
/// 否则回退 `%LOCALAPPDATA%\fgd\settings.json`（老位置）。
///
/// ⚠️ 2026-10-23 之前配置**一直**在 `%LOCALAPPDATA%\fgd\settings.json`（不在 data/ 下），
/// 所以"数据目录搬到 D 盘"时只搬了 output/，settings 没跟过去 ——
/// 用户打开新目录只看到 output/。现在统一到数据根下。
pub(crate) fn config_target() -> Option<PathBuf> {
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let d = dir.join("data");
            if d.is_dir() && dir_is_writable(&d) {
                return Some(d.join("settings.json"));
            }
        }
    }
    let local = std::env::var("LOCALAPPDATA").ok()?;
    Some(PathBuf::from(local).join("fgd").join("settings.json"))
}

/// 路径失效但**同名文件在数据根下**时，返回修正后的绝对路径。
///
/// 为什么需要（2026-10-23 实测）：数据目录从 `%LOCALAPPDATA%\fgd\data`
/// 搬到程序旁的 `data/` 时，`migrate_from_localappdata` 只**复制文件**，
/// 不会改 `settings.json` 里那些绝对路径 —— 于是向导里"✓ 结果文件"看着是好的，
/// 一点「开始使用」就报「结果文件不存在：C:\Users\…\wgr17-desktop-gaps.geojson」，
/// 而那个文件其实就在 `D:\…\data\output\` 下。
///
/// 策略：拿文件名去数据根下的 `output/` 和根目录各找一次，找到就用新路径。
/// **只改路径、不搬文件**，所以对用户是安全的。
pub(crate) fn rebase_to_data_root(old: &str) -> Option<String> {
    let name = Path::new(old).file_name()?;
    let root = config_target()?.parent()?.to_path_buf();
    for sub in ["output", ""] {
        let cand = if sub.is_empty() {
            root.join(name)
        } else {
            root.join(sub).join(name)
        };
        if cand.is_file() {
            return Some(cand.display().to_string());
        }
    }
    None
}

/// 老位置（只用于一次性迁移与兜底读取）。
pub(crate) fn legacy_config_path() -> Option<PathBuf> {
    let local = std::env::var("LOCALAPPDATA").ok()?;
    Some(PathBuf::from(local).join("fgd").join("settings.json"))
}

pub(crate) fn load_config() -> AppConfig {
    // 1) 目标位置优先
    if let Some(p) = config_target() {
        if p.exists() {
            if let Some(mut cfg) = read_config_file(&p) {
                // 自愈：gaps 指向的位置失效、但同名文件在数据根下 → 改成新路径并写回。
                // （数据目录搬迁后 settings 里的绝对路径会过期，见 rebase_to_data_root 注释）
                if let Some(g) = cfg.gaps.clone() {
                    if !Path::new(&g).exists() {
                        if let Some(fixed) = rebase_to_data_root(&g) {
                            log_line(&format!("结果路径已过期，自动修正：{g} → {fixed}"));
                            cfg.gaps = Some(fixed);
                            let _ = save_config(&cfg);
                        }
                    }
                }
                return cfg;
            }
            // 文件在、但读不出来（已改名备份并提示过）→ 直接用默认值。
            // ⚠️ 这里**不能**再往下走"读老位置"：那会把更旧的配置又搬回来，
            //    用户会看到"影像路径变成上一次的了"，比空着更难理解。
            return AppConfig::default();
        }
    }
    // 2) 目标不存在 → 读老位置，并**顺手迁移过去**（一次就够，之后走上面那条）
    let Some(old) = legacy_config_path() else {
        return AppConfig::default();
    };
    if !old.exists() {
        return AppConfig::default();
    }
    match read_config_file(&old) {
        Some(cfg) => {
            // 迁移失败不影响本次使用（下次启动还会再试）
            let _ = save_config(&cfg);
            cfg
        }
        None => AppConfig::default(),
    }
}

/// 读一份配置文件。读不到 / JSON 坏了都返回 `None`（坏的那份会被改名备份）。
///
/// 抽成独立函数是为了能在临时目录里单测"坏配置不会静默重置" ——
/// 这是最容易写错、又最容易被忽略的一条（用户只会觉得"软件老让我重选影像"）。
pub(crate) fn read_config_file(p: &Path) -> Option<AppConfig> {
    let text = std::fs::read_to_string(p).ok()?;
    match serde_json::from_str::<AppConfig>(&text) {
        Ok(c) => Some(c),
        Err(e) => {
            // ⚠️ 解析失败**绝不能**静默 `unwrap_or_default()`。
            //    以前就是这样：写配置时断电留下半个 JSON → 每次启动都
            //    "回到出厂状态"（影像/结果路径全丢），用户只会觉得
            //    "这软件怎么老让我重选影像"。而**原文件还在那儿**，
            //    谁也想不到它是坏在半个大括号上。
            //    现在把它改名成 `.bad-<时间戳>`（不删，留证据），
            //    并在界面挂一条提示告诉用户发生了什么。
            let bad = bad_config_path(p);
            let moved = std::fs::rename(p, &bad).is_ok();
            note(&format!(
                "配置文件损坏（{e}），已{}；本次使用默认设置。{}",
                if moved {
                    format!("改名保留为 {}", file_label(&bad))
                } else {
                    "尝试备份但失败（下次启动会再试）".to_string()
                },
                if moved {
                    "如果需要恢复，请把它改回 settings.json 并修掉 JSON 错误。"
                } else {
                    "请检查该文件的写入权限。"
                }
            ));
            None
        }
    }
}

/// 坏配置的备份名：`settings.json.bad-<unix 秒>`。
///
/// 为什么带时间戳：用户可能连续坏几次，覆盖掉上一份就再也查不出规律了。
pub(crate) fn bad_config_path(p: &Path) -> PathBuf {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let name = p
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "settings.json".to_string());
    p.with_file_name(format!("{name}.bad-{secs}"))
}

/// 写配置：**先写临时文件、fsync、再原子改名**。
///
/// 为什么不能直接 `std::fs::write`：写到一半断电 / 被杀软拦 / 磁盘满，
/// 留下的就是**半个 JSON**。而 `load_config` 一旦解析失败就会退回默认值 ——
/// 用户的影像与结果路径被静默抹掉（"这软件怎么老让我重选影像"）。
///
/// 三个细节都不能省：
///   1. 临时文件必须与目标**同目录**：跨盘/跨卷的 rename 不是原子的（甚至直接失败）。
///   2. 必须 `sync_all()`：否则 rename 可能先于数据落盘，断电后得到"名字对、内容空"。
///   3. 失败要清掉临时文件：否则目录里会攒一堆 `settings.json.tmp-*`。
pub(crate) fn save_config(cfg: &AppConfig) -> Result<(), String> {
    let p = config_target().ok_or("拿不到可写的配置目录")?;
    if let Some(dir) = p.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("建目录失败：{e}"))?;
    }
    let text = serde_json::to_string_pretty(cfg).map_err(|e| format!("序列化失败：{e}"))?;
    write_config_atomic(&p, &text)
}

/// 原子写：临时文件 → fsync → rename 覆盖。
///
/// 三个细节都不能省：
///   1. 临时文件必须与目标**同目录**：跨盘/跨卷的 rename 不是原子的（甚至直接失败）。
///   2. 必须 `sync_all()`：否则 rename 可能先于数据落盘，断电后得到"名字对、内容空"。
///   3. 失败要清掉临时文件：否则目录里会攒一堆 `settings.json.tmp-*`。
///
/// 抽成独立函数是为了能直接单测"写完之后目录里没有残留临时文件"——
/// 这条只有在真文件系统上才测得出（`std::fs::write` 也"能写对"，区别在断电时）。
pub(crate) fn write_config_atomic(p: &Path, text: &str) -> Result<(), String> {
    let tmp = p.with_file_name(format!(
        "{}.tmp-{}",
        p.file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_else(|| "settings.json".to_string()),
        std::process::id()
    ));
    let write = (|| -> std::io::Result<()> {
        let mut f = std::fs::File::create(&tmp)?;
        f.write_all(text.as_bytes())?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("写配置失败：{e}"));
    }
    // Windows 上 `std::fs::rename` 走 MoveFileEx(MOVEFILE_REPLACE_EXISTING)，可以覆盖
    std::fs::rename(&tmp, p).map_err(|e| {
        let _ = std::fs::remove_file(&tmp);
        format!("保存配置失败（原文件未动）：{e}")
    })
}

