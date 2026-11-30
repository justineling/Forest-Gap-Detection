//! 多区块扫描清单与区块切换命令。

use crate::*;

// ============================================================================
//  区块清单（多区块下的"我跑过哪几块、现在在哪块"）
//  ---------------------------------------------------------------------------
//  为什么必须有这个清单（2026-10-24 审计 C 条）：
//  以前 16 个命令里**没有 list**，用户想切回跑过的另一块，只能重新走一遍
//  "换影像 → 在文件对话框里找到那张 3.5 GB 的 tif"。几十块之后，
//  谁跑过、谁交付过、现在在哪一块，全靠记忆 —— 而"当前是哪个区块"这件事
//  从来没被持久化成清单，每次都是从影像路径现推。推不出来时就静默给一个
//  "数字自洽的错答案"。
// ============================================================================

/// 一个区块在磁盘上的样子（`list_blocks` 的返回项）。
#[derive(Serialize)]
pub(crate) struct BlockInfo {
    /// 区块名（= 结果文件名前缀 = 缓存目录名）
    pub(crate) job: String,
    /// 结果文件里记的影像路径（可能已经失效 —— 用户挪过目录）
    pub(crate) image: Option<String>,
    /// 那个影像现在还在不在
    pub(crate) image_exists: bool,
    /// 结果文件绝对路径
    pub(crate) gaps: String,
    /// 高度图绝对路径（不存在则 null）
    pub(crate) chm: Option<String>,
    /// 结果文件修改时间（unix 秒；读不到给 0）
    pub(crate) modified: u64,
    /// 结果文件大小（MB，保留 1 位）
    pub(crate) size_mb: f64,
    /// 是不是界面当前正在用的那一块
    pub(crate) current: bool,
}

/// 单个结果文件 → 一条清单项（`None` = 这不是一个"区块结果"）。
///
/// 抽成纯函数（只吃路径）是为了能单测：`list_blocks` 本身要 AppHandle，
/// 而这里最容易写错的恰恰是"哪些文件算区块"这个判定。
pub(crate) fn block_info_for(data: &Path, gaps: &Path, current_gaps: Option<&str>) -> Option<BlockInfo> {
    if !gaps.is_file() {
        return None;
    }
    let name = gaps.file_name()?.to_string_lossy().to_string();
    let lower = name.to_lowercase();
    let stem = lower.strip_suffix("-gaps.geojson")?;
    let job = sanitize_job(stem);
    // 老命名（还没被迁移采纳）不算"一个区块"：它的前缀不是区块名，
    // 列出来会让用户点一个必然失败的项。
    if let Some(src) = gaps_source_image(gaps) {
        if !src.trim().is_empty() && job != job_id_for(Path::new(src.trim())) {
            return None;
        }
    }
    let meta = std::fs::metadata(gaps).ok();
    let modified = meta
        .as_ref()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let size_mb = meta
        .as_ref()
        .map(|m| (m.len() as f64 / 1_048_576.0 * 10.0).round() / 10.0)
        .unwrap_or(0.0);
    let recorded_path = gaps_source_path(gaps);
    let image_exists = recorded_path
        .as_ref()
        .map(|s| Path::new(s).is_file())
        .unwrap_or(false);
    let chm = job_chm_path(data, &job);
    let current = current_gaps
        .map(|g| same_file_path(Path::new(g), gaps))
        .unwrap_or(false);
    Some(BlockInfo {
        job,
        image: recorded_path,
        image_exists,
        gaps: gaps.display().to_string(),
        chm: if chm.is_file() {
            Some(chm.display().to_string())
        } else {
            None
        },
        modified,
        size_mb,
        current,
    })
}

/// 扫 `output/<job>/<job>-gaps.geojson`（兼容平铺 `output/*-gaps.geojson`）列出所有区块（按修改时间倒序）。
///
/// 判据只看文件本身，**不看 settings.json**：配置里只有一个"当前"，
/// 而清单要回答的是"磁盘上有几块"。两者不一致正是需要显示出来的信息。
pub(crate) fn block_infos(app: &tauri::AppHandle) -> Vec<BlockInfo> {
    let data = data_base(app);
    let out = output_dir(&data);
    let cfg = load_config();
    let mut list: Vec<BlockInfo> = Vec::new();
    let mut seen_jobs: std::collections::HashSet<String> = std::collections::HashSet::new();
    let Ok(entries) = std::fs::read_dir(&out) else {
        return list;
    };
    let mut sub_files: Vec<PathBuf> = Vec::new();
    let mut flat_files: Vec<PathBuf> = Vec::new();
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() {
            let skip = p
                .file_name()
                .map(|n| is_reserved_output_subdir(&n.to_string_lossy()))
                .unwrap_or(false);
            if skip {
                continue;
            }
            if let Ok(subs) = std::fs::read_dir(&p) {
                for se in subs.flatten() {
                    let sp = se.path();
                    if sp.is_file() {
                        sub_files.push(sp);
                    }
                }
            }
        } else if p.is_file() {
            flat_files.push(p);
        }
    }
    // 优先认子目录 `output/<job>/<job>-gaps.geojson`，再兼容平铺旧路径
    for p in sub_files.into_iter().chain(flat_files) {
        if let Some(info) = block_info_for(&data, &p, cfg.gaps.as_deref()) {
            if seen_jobs.insert(info.job.clone()) {
                list.push(info);
            }
        }
    }
    // 新的在前：用户最可能切回的是刚跑完的那块
    list.sort_by(|a, b| b.modified.cmp(&a.modified).then(a.job.cmp(&b.job)));
    list
}

/// 区块清单（界面下拉用）。
#[tauri::command]
pub(crate) fn list_blocks(app: tauri::AppHandle) -> Vec<BlockInfo> {
    block_infos(&app)
}

/// 校验并规范化前端传来的区块名。
///
/// `sanitize_job` 会把 `/`、`..` 之类"吞掉"（换成 `-`），但"吞掉"意味着
/// **用户点到的和你实际用的不是同一个名字** —— 直接拒比悄悄改更清楚，
/// 而且顺手挡住目录穿越（`../` 拼进 `output/` 的路径里）。
pub(crate) fn normalize_block_job(raw: &str) -> Result<String, String> {
    let clean = sanitize_job(raw);
    if clean != raw.trim().to_lowercase() {
        return Err(format!("区块名不合法：{raw}"));
    }
    Ok(clean)
}

/// 切到某个区块：把它的影像 / 结果 / 高度图一起挂上，并重启瓦片服务。
///
/// 与"在向导里重选影像"的区别：这条路上**不需要用户再去文件对话框里找 tif** ——
/// 影像路径从结果文件里记的 `inputs_snapshot.image.path` 读出来。
///
/// 三种失败都必须**当场说清楚**（以前是静默给个空界面）：
///   ① 区块名非法（防目录穿越：`../` 之类直接拒）
///   ② 结果文件不在了（用户删了 / 换盘了）
///   ③ 影像不在了、同名文件也找不到（挪走了）→ 提示去「更换影像」重选，
///      而不是拿别人的影像顶上
#[tauri::command]
pub(crate) fn switch_block(
    app: tauri::AppHandle,
    state: tauri::State<'_, Services>,
    job: String,
) -> Result<AppStatus, String> {
    // ① 名字必须是"规范区块名"。`sanitize_job` 会吞掉 `/`，但"吞掉"意味着
    //    用户点到的和你实际用的不是同一个名字 —— 直接拒更清楚。
    let job = normalize_block_job(&job)?;
    let data = data_base(&app);
    let gaps = job_gaps_path(&data, &job);
    if !gaps.is_file() {
        return Err(format!("区块「{job}」的结果文件不存在：{}", gaps.display()));
    }

    // ② 影像：优先用结果里记的完整路径；失效了再按同名文件找
    let recorded = gaps_source_path(&gaps).unwrap_or_default();
    let mut image: Option<PathBuf> = None;
    if !recorded.trim().is_empty() {
        let p = PathBuf::from(recorded.trim());
        if p.is_file() {
            image = Some(p);
        }
    }
    if image.is_none() {
        // 影像被挪走 / 改名了。同名文件在"当前配置"或"数据根"下就用它 ——
        // 这是"挪目录后旧结果还能用"（A 条）在切换路径上的对应实现。
        let want_name = gaps_source_image(&gaps)
            .filter(|s| !s.trim().is_empty())
            .or_else(|| {
                Path::new(recorded.trim())
                    .file_name()
                    .map(|n| n.to_string_lossy().to_string())
            });
        if let Some(n) = want_name {
            if let Some(cur) = resolve_image(&app) {
                if same_image_name(&n, &cur) {
                    image = Some(cur);
                }
            }
            if image.is_none() {
                image = find_image_by_name(&data, &n);
            }
        }
    }
    let Some(image) = image else {
        return Err(format!(
            "区块「{job}」的影像找不到了：{}\n\
             它可能被移动或删除。请用「⋯ 更多 → 更换影像或结果文件」重新选择这张影像。",
            if recorded.trim().is_empty() {
                "（结果文件里没有记录影像路径）".to_string()
            } else {
                recorded
            }
        ));
    };

    let mut cfg = load_config();
    cfg.image = Some(image.display().to_string());
    // 金字塔副本属于上一张影像，必须清掉（否则瓦片服务继续显示旧影像）
    cfg.tile_source = None;
    cfg.gaps = Some(gaps.display().to_string());
    // 高度图同样要过归属：同名影像只生成过高度图时，名字一样但内容属于别人
    cfg.chm = usable_chm(&data, &job, &image).map(|p| p.display().to_string());
    if cfg.chm.is_none() && job_chm_path(&data, &job).is_file() {
        note(&format!(
            "区块 {job} 的高度图属于别的影像（同名不同图），切换后未挂上。\
             检测前请先「生成高度图」，否则会退化成纯 RGB 判据。"
        ));
    }
    log_line(&format!(
        "切换区块 → {job}（影像：{} · 结果：有 · 高度图：{}）",
        image.display(),
        if cfg.chm.is_some() { "有" } else { "无" },
    ));
    save_config(&cfg)?;
    commit_data_config(&app, &state)
}

/// 在数据根下按**文件名**找影像（`drone data/` 与本层各找一次）。
///
/// 只用于"结果里记的影像被挪走了"这一种情形：用户把 tif 从 `D:/A` 挪到
/// 数据根下的 `drone data/`，这是本项目最常见的整理方式。
pub(crate) fn find_image_by_name(data: &Path, name: &str) -> Option<PathBuf> {
    if name.trim().is_empty() {
        return None;
    }
    for sub in ["", "drone data"] {
        let p = if sub.is_empty() {
            data.join(name)
        } else {
            data.join(sub).join(name)
        };
        if p.is_file() {
            return Some(p);
        }
    }
    None
}

