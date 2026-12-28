//! 检测前预检（preflight_detect）与高度图/掩膜预检（preflight_derived）。

use crate::*;

// ============================================================================
//  检测前预检（preflight_detect）
//  ---------------------------------------------------------------------------
//  为什么必须有这一步：`run_detect` 的参数里有 4 个**文件路径**，其中 chm / segment
//  缺了不会报错 —— sidecar 只回一条 W1004 就照常跑完，结果退化成"纯 RGB"。
//  用户在 350 秒后拿到一份看起来正常、语义完全不同的结果，这是最坏的一种失败。
//
//  所以把"文件在不在、输出目录写不写得进"提前到**点按钮之前**，
//  并把能自动补的（森林掩膜）自动补上。
// ============================================================================

#[derive(serde::Serialize)]
pub(crate) struct PreflightItem {
    pub(crate) key: String,
    pub(crate) label: String,
    pub(crate) path: String,
    /// ok | warn | error | info
    pub(crate) status: String,
    pub(crate) detail: String,
}

#[derive(serde::Serialize)]
pub(crate) struct PreflightResult {
    /// 无 error 即 true；warn 不阻塞，但前端要让用户确认
    pub(crate) ok: bool,
    pub(crate) items: Vec<PreflightItem>,
    /// 补全后的参数（绝对路径 + 自动发现的森林掩膜），前端原样交给 run_detect
    pub(crate) resolved: serde_json::Value,
}

/// CHM 高度阈值的三档林龄预设（与前端 `lib/chm.ts` 保持一致）。
///
/// 数值已按「大疆 DSM 平滑导致树高低估约 40%」折算成 CHM 读数。
pub(crate) const CHM_PRESETS: [(f64, f64, &str); 3] = [
    (5.2, 1.2, "成熟林"),
    (3.5, 0.8, "中龄林"),
    (2.2, 0.5, "幼龄林"),
];

/// 反查档位名（容差 0.05 容忍滑块步长的浮点误差）
pub(crate) fn chm_preset_label(core: f64, veto: f64) -> Option<&'static str> {
    CHM_PRESETS
        .iter()
        .find(|(c, v, _)| (c - core).abs() < 0.05 && (v - veto).abs() < 0.05)
        .map(|(_, _, name)| *name)
}

pub(crate) fn pf_item(
    key: &str,
    label: &str,
    path: &Path,
    status: &str,
    detail: impl Into<String>,
) -> PreflightItem {
    PreflightItem {
        key: key.to_string(),
        label: label.to_string(),
        path: if path.as_os_str().is_empty() {
            String::new()
        } else {
            path.to_string_lossy().to_string()
        },
        status: status.to_string(),
        detail: detail.into(),
    }
}

pub(crate) fn file_size_mb(p: &Path) -> f64 {
    std::fs::metadata(p)
        .map(|m| m.len() as f64 / 1_048_576.0)
        .unwrap_or(0.0)
}

/// 参数里的路径 → 绝对路径（相对的按数据基准拼）
pub(crate) fn absolutize(base: &Path, v: Option<&serde_json::Value>) -> Option<PathBuf> {
    let s = v?.as_str()?.trim().to_string();
    if s.is_empty() {
        return None;
    }
    let p = PathBuf::from(&s);
    Some(if p.is_absolute() { p } else { base.join(p) })
}

/// 在**一个目录**里找森林掩膜（文件名随实验变过，按前缀匹配取最新一个）。
///
/// 匹配顺序（多区块下顺序就是正确性）：
///   1. `<job>-forest-mask*.geojson` —— **当前区块自己的**掩膜
///   2. `forest-mask*.geojson` —— 升级前的老名字（单区块时代只有一份）
///
/// ⚠️ 这个文件不是可选的：不套掩膜时未开发林会被算成可补种，
///    实测会多出 221 个放样点（`wgr17-elev-gaps` vs `wgr17-final-gaps` 的差）。
///    但也不能乱套别人的：拿 block A 的掩膜去剔 block B 的未开发林，
///    会把 B 里合法的空地整片判掉，而且**界面上完全看不出来**。
pub(crate) fn scan_forest_mask(dir: &Path, job: Option<&str>) -> Option<PathBuf> {
    let prefix = job.map(|j| format!("{j}-forest-mask"));
    let mut best_own: Option<(std::time::SystemTime, PathBuf)> = None;
    let mut best_legacy: Option<(std::time::SystemTime, PathBuf)> = None;
    for entry in std::fs::read_dir(dir).ok()? {
        let Ok(e) = entry else { continue };
        let p = e.path();
        let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_lowercase()) else {
            continue;
        };
        if !name.ends_with(".geojson") {
            continue;
        }
        let is_own = match &prefix {
            Some(pre) => name.starts_with(pre.as_str()),
            None => false,
        };
        let is_legacy = name.starts_with("forest-mask");
        if !is_own && !is_legacy {
            continue;
        }
        let mtime = std::fs::metadata(&p)
            .and_then(|m| m.modified())
            .unwrap_or(std::time::UNIX_EPOCH);
        let slot = if is_own { &mut best_own } else { &mut best_legacy };
        if slot.as_ref().map(|(t, _)| mtime > *t).unwrap_or(true) {
            *slot = Some((mtime, p));
        }
    }
    best_own.or(best_legacy).map(|(_, p)| p)
}

/// 「同伴文件」的搜索目录，**按优先级**：
///
/// 1. 影像所在目录 —— 用户把一套数据（ortho.tif / chm.tif / segment.tif）放一起时命中
/// 2. 影像目录下的 `output/` —— 本项目自己的约定
/// 3. 数据基准（dev=仓库根，bundled=%LOCALAPPDATA%\fgd\data）
/// 4. 数据基准下的 `output/`
///
/// 为什么要这么做：`TopToolbar` 以前把 `output/chm.tif` 写死成相对路径，
/// 用户一旦在引导里选了别的目录的影像（`E:\BlockB\ortho.tif`），
/// 这两个文件就永远找不到 —— 而 sidecar **不会报错**，只会静默退化成纯 RGB。
pub(crate) fn companion_dirs(image_dir: Option<&Path>, base: &Path) -> Vec<PathBuf> {
    let mut dirs: Vec<PathBuf> = Vec::new();
    if let Some(d) = image_dir {
        dirs.push(d.to_path_buf());
        dirs.push(d.join("output"));
    }
    dirs.push(base.to_path_buf());
    dirs.push(base.join("output"));
    dirs
}

pub(crate) fn find_companion(image_dir: Option<&Path>, base: &Path, name: &str) -> Option<PathBuf> {
    companion_dirs(image_dir, base)
        .into_iter()
        .map(|d| d.join(name))
        .find(|p| p.exists())
}

pub(crate) fn find_forest_mask(image_dir: Option<&Path>, base: &Path, job: Option<&str>) -> Option<PathBuf> {
    if let Some(j) = job {
        let jdir = job_dir(base, j);
        if let Some(p) = scan_forest_mask(&jdir, Some(j)) {
            return Some(p);
        }
    }
    for d in companion_dirs(image_dir, base) {
        if let Some(p) = scan_forest_mask(&d, job) {
            return Some(p);
        }
    }
    None
}

/// 找 `chm.tif`（**升级前的固定名**）。
///
/// 顺序：影像同目录 → 影像目录下 `output/` → **数据根 `output/`**。
///
/// 前两个是**用户自己的数据布局**（大疆智图导出目录里就放着 dsm.tif、chm.tif），
/// 一直要认。第三个曾经**刻意不查** —— 它是升级前所有区块共用的一张，
/// 继续用它等于"用 A 的树高算 B 的高程"，数字自洽、没有报错。
///
/// 但"刻意不查"换来的是更糟的失败：迁移没跑到 / 改名失败时高度图**静默消失**，
/// 预检只 warn 不拦，用户照常检测，sidecar 收到空 `chm_path` → 纯 RGB，
/// 水体与低矮植被大量误判，全程没有一条报错。**静默降级比"可能用错一张"更糟。**
///
/// 风险已被三件事挡住：
///   ① `migrate_output_layout` 每次启动都会把 `output/chm.tif` 改成
///      `<job>-chm.tif`（与老结果在不在无关），所以这条兜底只在改名失败时才走到；
///   ② 走到这里说明 `<job>-chm.tif` 已经确认不存在 —— 那份才是本区块自己的，
///      优先级更高；
///   ③ 预检给它的说明文字会写明"升级前的通用高度图"，用户看得见、不是静默。
pub(crate) fn find_legacy_chm(image_dir: Option<&Path>, base: &Path) -> Option<PathBuf> {
    let mut cands: Vec<PathBuf> = Vec::new();
    if let Some(d) = image_dir {
        cands.push(d.join("chm.tif"));
        cands.push(d.join("output").join("chm.tif"));
    }
    cands.push(output_dir(base).join("chm.tif"));
    cands.into_iter().find(|p| p.is_file())
}

/// 查找 YOLO26 ONNX 权重（兼容开发态仓库根与打包后 py-runtime/desktop_entry 目录）。
pub(crate) fn find_yolo_onnx(base: &Path, explicit: Option<&serde_json::Value>) -> Option<PathBuf> {
    if let Some(p) = absolutize(base, explicit) {
        if p.is_file() {
            return Some(p);
        }
    }
    let rel = Path::new("models").join("yolo26-palm").join("best.onnx");
    let mut cands: Vec<PathBuf> = vec![base.join(&rel)];
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            cands.push(dir.join(&rel));
            cands.push(dir.join("py-runtime").join("desktop_entry").join(&rel));
            cands.push(dir.join("resources").join("py-runtime").join("desktop_entry").join(&rel));
        }
    }
    cands.into_iter().find(|p| p.is_file())
}

/// 预检的**纯逻辑**（不碰 AppHandle，便于单元测试）。
///
/// 所有路径都相对 `base`（dev=仓库根，bundled=数据根）解析。
pub(crate) fn preflight_core(base: &Path, params: &serde_json::Value) -> PreflightResult {
    let base = base;
    let params = params;
    let mut items: Vec<PreflightItem> = Vec::new();
    let mut patch: Vec<(&'static str, String)> = Vec::new();
    let mut has_error = false;

    let method = params
        .get("method")
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_lowercase())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "yolo26".to_string());
    let is_yolo = method == "yolo26";
    patch.push(("method", method.clone()));

    // ---- 1. 正射影像（必需）----
    // 影像所在目录是"同伴文件"的第一搜索位置，先留个引用
    let mut image_path: Option<PathBuf> = None;
    match absolutize(&base, params.get("input")) {
        None => {
            has_error = true;
            items.push(pf_item(
                "image", "正射影像", Path::new(""), "error",
                "还没有选择影像",
            ));
        }
        Some(p) if !p.exists() => {
            has_error = true;
            items.push(pf_item(
                "image", "正射影像", &p, "error",
                "文件不存在，请点「数据」重新选择",
            ));
        }
        Some(p) => {
            let ext = p
                .extension()
                .map(|e| e.to_string_lossy().to_lowercase())
                .unwrap_or_default();
            let mb = file_size_mb(&p);
            if ext != "tif" && ext != "tiff" {
                items.push(pf_item(
                    "image", "正射影像", &p, "warn",
                    format!("扩展名是 .{ext}，不是 GeoTIFF，可能读不出来"),
                ));
            } else if mb < 1.0 {
                items.push(pf_item(
                    "image", "正射影像", &p, "warn",
                    format!("只有 {mb:.1} MB，不像完整影像"),
                ));
            } else {
                items.push(pf_item("image", "正射影像", &p, "ok", format!("{mb:.0} MB")));
            }
            patch.push(("input", p.to_string_lossy().to_string()));
            image_path = Some(p);
        }
    }
    let image_dir = image_path.as_ref().and_then(|p| p.parent());
    // 当前区块名：高度图 / 林地掩膜 / 瓦片缓存都按它分家（与 run_detect 同一个算法，
    // 所以预检"看到的文件"与检测"要用的文件"不会错位）。
    //
    // 算不出来（同名影像已用尽 99 个候选名）→ 直接判 error：再往下走会用别人的
    // 产物或写错文件，那种失败在界面上完全看不出来。
    let job = match image_path.as_ref() {
        None => None,
        Some(p) => match job_id_for_output(base, p) {
            Ok(j) => Some(j),
            Err(e) => {
                has_error = true;
                items.push(pf_item("job", "输出文件名", Path::new(""), "error", e));
                None
            }
        },
    };

    // ---- 1b. YOLO26 视觉模型（默认引擎必需）----
    if is_yolo {
        match find_yolo_onnx(base, params.get("yolo_onnx")) {
            Some(p) => {
                let mb = file_size_mb(&p);
                items.push(pf_item(
                    "yolo_model",
                    "YOLO26 视觉模型",
                    &p,
                    "ok",
                    format!("{mb:.1} MB · 已就绪（单株油棕树冠识别）"),
                ));
                patch.push(("yolo_onnx", p.to_string_lossy().to_string()));
            }
            None => {
                has_error = true;
                items.push(pf_item(
                    "yolo_model",
                    "YOLO26 视觉模型",
                    &base.join("models").join("yolo26-palm").join("best.onnx"),
                    "error",
                    "找不到 models/yolo26-palm/best.onnx —— 请从 Google Drive 的 yolo26-palm/ 拷回后再检测",
                ));
            }
        }
    }

    // ---- 2. CHM / 高程辅助 ----
    let auto_build_derived = params
        .get("auto_build_derived")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let sibling_dsm = find_companion(image_dir, &base, "dsm.tif");
    let dsm_for_auto: Option<PathBuf> = if !is_yolo && auto_build_derived {
        sibling_dsm.clone()
    } else {
        None
    };
    {
        let explicit = absolutize(&base, params.get("chm_path")).filter(|p| p.exists());
        let by_job = job.as_deref().and_then(|j| {
            let own = job_chm_path(&base, j);
            if own.is_file() {
                Some(own)
            } else {
                find_companion(image_dir, &base, &format!("{j}-chm.tif"))
            }
        });
        let found = explicit
            .or(by_job)
            .or_else(|| find_legacy_chm(image_dir, &base));
        // ⚠️ 归属校验（2026-10-24）：同名影像只生成过高度图时，
        //    `<job>-chm.tif` 名字一样但内容属于**别人** —— 拿它算高程，
        //    结果看着正常、数字全错。这里当它不存在（下面给一句专门的说明）。
        let foreign_chm = match (found.as_ref(), image_path.as_ref()) {
            (Some(p), Some(img)) => chm_owner_at(p, img) == Some(false),
            _ => false,
        };
        let found = if foreign_chm { None } else { found };
        match found {
            Some(p) => {
                let mb = file_size_mb(&p);
                let shared = p == output_dir(&base).join("chm.tif");
                let detail = if is_yolo {
                    format!("{mb:.0} MB（可选高程辅助 · 用于精化像素级野生林掩膜）")
                } else if shared {
                    format!(
                        "{mb:.0} MB（升级前的通用高度图 —— 建议按区块重算）"
                    )
                } else {
                    format!("{mb:.0} MB（自动关联）")
                };
                items.push(pf_item(
                    "chm_path",
                    if is_yolo { "高程辅助（CHM / DSM）" } else { "冠层高度模型（CHM）" },
                    &p,
                    "ok",
                    detail,
                ));
                patch.push(("chm_path", p.to_string_lossy().to_string()));
            }
            None if is_yolo && foreign_chm => items.push(pf_item(
                "chm_path",
                "高程辅助（CHM / DSM）",
                Path::new(""),
                "warn",
                format!(
                    "找到的 {}-chm.tif 属于别的影像，已忽略（YOLO26 将优先改用同目录 dsm.tif 或纯 RGB）",
                    job.as_deref().unwrap_or("区块")
                ),
            )),
            None if is_yolo => {
                if let Some(dsm) = sibling_dsm.as_ref() {
                    let mb = file_size_mb(dsm);
                    items.push(pf_item(
                        "chm_path",
                        "高程辅助（CHM / DSM）",
                        dsm,
                        "ok",
                        format!("{mb:.0} MB（直读 dsm.tif 精化像素级野生林掩膜，免前置生成 CHM）"),
                    ));
                } else {
                    items.push(pf_item(
                        "chm_path",
                        "高程辅助（CHM / DSM）",
                        Path::new(""),
                        "info",
                        "未找到 CHM / dsm.tif —— 野生林掩膜将使用纯 RGB 判据（不影响 YOLO26 油棕树冠识别）",
                    ));
                }
            }
            None if foreign_chm => {
                if dsm_for_auto.is_some() {
                    items.push(pf_item(
                        "chm_path",
                        "冠层高度模型（CHM）",
                        Path::new(""),
                        "info",
                        format!(
                            "已有 {}-chm.tif 属于其它影像，已忽略 —— 将使用同目录 dsm.tif 自动重新生成",
                            job.as_deref().unwrap_or("区块")
                        ),
                    ));
                } else {
                    items.push(pf_item(
                        "chm_path", "冠层高度模型（CHM）", Path::new(""), "warn",
                        format!(
                            "找到的 {}-chm.tif 属于**别的影像**（同名不同图），已忽略 —— \
                             拿它算高程会让树高整体偏移且不报错。点「生成高度图」重算一次即可",
                            job.as_deref().unwrap_or("区块")
                        ),
                    ));
                }
            }
            None if auto_build_derived && dsm_for_auto.is_some() => items.push(pf_item(
                "chm_path",
                "冠层高度模型（CHM）",
                Path::new(""),
                "info",
                format!(
                    "未找到 {}，将在开始检测时基于同目录 dsm.tif 自动前置生成",
                    job.as_deref()
                        .map(|j| format!("{j}-chm.tif"))
                        .unwrap_or_else(|| "chm.tif".to_string())
                ),
            )),
            None => items.push(pf_item(
                "chm_path", "冠层高度模型（CHM）", Path::new(""), "warn",
                format!(
                    "在影像同目录与 {OUTPUT_DIR}/ 下都没找到 {} —— \
                     缺了会退化成纯 RGB 判据，水体与低矮植被会大量误判。\
                     点「生成高度图」即可补上",
                    job.as_deref()
                        .map(|j| format!("{j}-chm.tif"))
                        .unwrap_or_else(|| "chm.tif".to_string())
                ),
            )),
        }
    }

    // ---- 3. 语义分割 ----
    {
        let explicit = absolutize(&base, params.get("segment_path")).filter(|p| p.exists());
        let found = explicit.or_else(|| find_companion(image_dir, &base, "segment.tif"));
        match found {
            Some(p) => {
                let mb = file_size_mb(&p);
                items.push(pf_item(
                    "segment_path", "语义分割结果", &p, "ok",
                    format!("{mb:.0} MB（自动关联）"),
                ));
                patch.push(("segment_path", p.to_string_lossy().to_string()));
            }
            None if is_yolo => items.push(pf_item(
                "segment_path",
                "语义分割结果（可选）",
                Path::new(""),
                "info",
                "未提供 segment.tif —— 水体与道路由像素快扫与人工排除分区识别",
            )),
            None => items.push(pf_item(
                "segment_path", "语义分割结果", Path::new(""), "warn",
                "在影像同目录与 output/ 下都没找到 segment.tif —— \
                 缺了水塘识别率会从 98% 掉回 8%"
                    .to_string(),
            )),
        }
    }

    // ---- 4. 野生森林处理（YOLO26 默认启用像素级自动野生林掩膜，不再依赖旧 forest-mask 文件）----
    let include_forest = params
        .get("forest_mode")
        .and_then(|v| v.as_str())
        .map(|s| s.eq_ignore_ascii_case("include"))
        .unwrap_or(false);
    if include_forest {
        items.push(pf_item(
            "forest_mask",
            "野生森林处理",
            Path::new(""),
            "info",
            "已选「计入种植范围」：本次无视自动野生林掩膜与 forest-mask",
        ));
    } else if is_yolo {
        items.push(pf_item(
            "forest_mask",
            "野生森林处理",
            Path::new(""),
            "ok",
            "已启用像素级自动野生林掩膜（自动剔除未开发林，无需旧版 forest-mask 文件）",
        ));
    } else {
        let fm = absolutize(&base, params.get("forest_mask_path"))
            .filter(|p| p.exists())
            .or_else(|| find_forest_mask(image_dir, &base, job.as_deref()));
        let can_auto_mask = auto_build_derived
            && dsm_for_auto.is_some()
            && find_companion(image_dir, &base, "tree_info.json").is_some();
        match fm {
            Some(p) => {
                items.push(pf_item(
                    "forest_mask", "森林掩膜", &p, "ok",
                    "已自动启用（剔除未开发林）",
                ));
                patch.push(("forest_mask_path", p.to_string_lossy().to_string()));
            }
            None if can_auto_mask => items.push(pf_item(
                "forest_mask",
                "森林掩膜",
                Path::new(""),
                "info",
                "未找到已有掩膜，将在开始检测时基于 tree_info.json 自动前置生成",
            )),
            None => items.push(pf_item(
                "forest_mask", "森林掩膜", Path::new(""), "warn",
                "没找到 forest-mask*.geojson —— 未开发林会被算成可补种，放样点会偏多",
            )),
        }
    }

    // ---- 5. 输出目录（写不进去就白跑 350 秒）----
    let work = absolutize(&base, params.get("work_dir")).unwrap_or_else(|| {
        job.as_deref()
            .map(|j| job_dir(&base, j))
            .unwrap_or_else(|| output_dir(&base))
    });
    match std::fs::create_dir_all(&work) {
        Ok(_) => {
            // 真写一个探针文件：目录建得出来 ≠ 写不进去（权限 / 只读盘）
            let probe = work.join(".fgd-write-probe");
            match std::fs::write(&probe, b"ok") {
                Ok(_) => {
                    let _ = std::fs::remove_file(&probe);
                    items.push(pf_item("work_dir", "输出目录", &work, "ok", "可写"));
                    patch.push(("work_dir", work.to_string_lossy().to_string()));
                }
                Err(e) => {
                    has_error = true;
                    items.push(pf_item(
                        "work_dir", "输出目录", &work, "error",
                        format!("写不进去：{e}"),
                    ));
                }
            }
        }
        Err(e) => {
            has_error = true;
            items.push(pf_item(
                "work_dir", "输出目录", &work, "error",
                format!("建不出来：{e}"),
            ));
        }
    }

    // ---- 6. 圈选范围 ----
    if params.get("roi_geojson").is_some() {
        items.push(pf_item(
            "roi", "圈选范围", Path::new(""), "ok",
            "已圈选，只检测圈内",
        ));
    } else {
        match absolutize(&base, params.get("roi")) {
            Some(p) if p.exists() => items.push(pf_item(
                "roi", "圈选范围", &p, "ok", "只检测圈内",
            )),
            Some(p) => {
                has_error = true;
                items.push(pf_item(
                    "roi", "圈选范围", &p, "error", "圈选文件不存在",
                ));
            }
            None => items.push(pf_item(
                "roi", "圈选范围", Path::new(""), "info",
                "未圈选，将处理整幅影像（较慢）",
            )),
        }
    }

    // ---- 6b. 人工分区（排除区 + 树龄分区）—— 只在画了时列出，没画不占一行 ----
    let zone_feats = params
        .get("zones_geojson")
        .and_then(|z| z.get("features"))
        .and_then(|f| f.as_array());
    let mut n_excl_plain = 0usize;
    let mut n_excl_road = 0usize;
    let mut n_excl_water = 0usize;
    let mut n_age_mature = 0usize;
    let mut n_age_mid = 0usize;
    let mut n_age_young = 0usize;
    if let Some(arr) = zone_feats {
        for f in arr {
            let props = f.get("properties");
            let kind = props.and_then(|p| p.get("kind")).and_then(|v| v.as_str()).unwrap_or("");
            match kind {
                "exclude" => match props.and_then(|p| p.get("as")).and_then(|v| v.as_str()).unwrap_or("") {
                    "road" => n_excl_road += 1,
                    "water" => n_excl_water += 1,
                    _ => n_excl_plain += 1,
                },
                "age" => match props.and_then(|p| p.get("age")).and_then(|v| v.as_str()).unwrap_or("") {
                    "mature" => n_age_mature += 1,
                    "mid" => n_age_mid += 1,
                    "young" => n_age_young += 1,
                    _ => {}
                },
                _ => {}
            }
        }
    }
    let n_excl = n_excl_plain + n_excl_road + n_excl_water;
    if n_excl > 0 {
        let detail = if n_excl_road == 0 && n_excl_water == 0 {
            format!("{n_excl} 个排除区：红框内的空地改判为非种植区，不计入补种")
        } else {
            let mut parts = Vec::new();
            if n_excl_plain > 0 {
                parts.push(format!("不种 {n_excl_plain}"));
            }
            if n_excl_road > 0 {
                parts.push(format!("道路 {n_excl_road}"));
            }
            if n_excl_water > 0 {
                parts.push(format!("水体 {n_excl_water}"));
            }
            format!(
                "{n_excl} 个排除区（{}）：框内按最高优先级切开空地，不计入补种",
                parts.join(" · ")
            )
        };
        items.push(pf_item("zones", "排除区", Path::new(""), "ok", detail));
    }
    let n_age = n_age_mature + n_age_mid + n_age_young;
    if !is_yolo && n_age > 0 {
        let mut parts = Vec::new();
        if n_age_mature > 0 {
            parts.push(format!("大树/空地 {n_age_mature}"));
        }
        if n_age_mid > 0 {
            parts.push(format!("中等树 {n_age_mid}"));
        }
        if n_age_young > 0 {
            parts.push(format!("小苗 {n_age_young}"));
        }
        items.push(pf_item(
            "zones_age", "标树大小", Path::new(""), "ok",
            format!(
                "{n_age} 个树大小分区（{}）：框内按你标的树大小认树，框外自动判断",
                parts.join(" · ")
            ),
        ));
    }

    // ---- 6c. GPS 小苗点位（Slice B3/B4：仅导入时列出）----
    let n_seedlings = params
        .get("seedlings_geojson")
        .and_then(|s| s.get("features"))
        .and_then(|f| f.as_array())
        .map(|a| a.len())
        .unwrap_or(0);
    if n_seedlings > 0 {
        items.push(pf_item(
            "seedlings",
            "GPS 小苗点位",
            Path::new(""),
            "ok",
            format!("已导入 {n_seedlings} 株本区块小苗，将与 YOLO26 活树合并扣除安全区"),
        ));
    }

    // ---- 7. 参数合法性 ----
    let workers = params.get("workers").and_then(|v| v.as_i64()).unwrap_or(1);
    if !(0..=32).contains(&workers) {
        has_error = true;
        items.push(pf_item(
            "workers", "并行进程数", Path::new(""), "error",
            format!("{workers} 超出 0~32"),
        ));
    }
    let density = params
        .get("target_density_per_ha")
        .and_then(|v| v.as_f64())
        .unwrap_or(150.0);
    if !(20.0..=400.0).contains(&density) {
        has_error = true;
        items.push(pf_item(
            "density", "目标密度", Path::new(""), "error",
            format!("{density} 株/ha 超出 20~400"),
        ));
    }

    // ---- 8. 安全半径（YOLO26）或旧 CHM 高度阈值（legacy structural）----
    if is_yolo {
        let sr = params
            .get("tree_safety_radius_m")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        if sr < 0.0 || (sr > 0.0 && !(2.0..=8.0).contains(&sr)) {
            has_error = true;
            items.push(pf_item(
                "safety_radius",
                "树位安全半径",
                Path::new(""),
                "error",
                format!("安全半径 {sr:.1} m 超出 2.0~8.0 m（设 0 表示自动 0.52×株距）"),
            ));
        } else if sr > 0.0 {
            items.push(pf_item(
                "safety_radius",
                "树位安全半径",
                Path::new(""),
                "info",
                format!("手动固定 {sr:.1} m（大树与小苗保护圆半径）"),
            ));
        } else {
            items.push(pf_item(
                "safety_radius",
                "树位安全半径",
                Path::new(""),
                "ok",
                "自动（0.52 × 实测株距，约 4.4~4.8 m）",
            ));
        }
    } else {
        // 互锁：`0.2 ≤ veto ≤ core − 0.5`（仅旧结构法）
        let chm_core = params
            .get("elevation_core_chm")
            .and_then(|v| v.as_f64())
            .unwrap_or(5.2);
        let chm_veto = params
            .get("elevation_veto_chm")
            .and_then(|v| v.as_f64())
            .unwrap_or(1.2);
        if !(0.5..=15.0).contains(&chm_core) {
            has_error = true;
            items.push(pf_item(
                "chm", "CHM 高度阈值", Path::new(""), "error",
                format!("救援线 {chm_core:.1} m 超出 0.5~15 m"),
            ));
        } else if chm_veto < 0.2 {
            has_error = true;
            items.push(pf_item(
                "chm", "CHM 高度阈值", Path::new(""), "error",
                format!("否决线 {chm_veto:.1} m 不能低于 0.2 m"),
            ));
        } else if chm_veto > chm_core - 0.5 {
            has_error = true;
            items.push(pf_item(
                "chm", "CHM 高度阈值", Path::new(""), "error",
                format!(
                    "否决线（{chm_veto:.1} m）必须比救援线（{chm_core:.1} m）低至少 0.5 m"
                ),
            ));
        } else {
            let label = match chm_preset_label(chm_core, chm_veto) {
                Some(n) => format!("{n}档"),
                None => "自定义".to_string(),
            };
            let is_default = (chm_core - 5.2).abs() < 0.05 && (chm_veto - 1.2).abs() < 0.05;
            items.push(pf_item(
                "chm", "CHM 高度阈值", Path::new(""),
                if is_default { "ok" } else { "info" },
                format!(
                    "救援 {chm_core:.1} m / 否决 {chm_veto:.1} m（{label}）{}",
                    if is_default {
                        ""
                    } else {
                        " —— 非 Stage 14 基线，结果不可与历史交付数字直接对比"
                    }
                ),
            ));
        }
    }

    // ---- 组装 resolved ----
    let mut resolved = params.clone();
    if let Some(o) = resolved.as_object_mut() {
        for (k, v) in patch {
            o.insert(k.to_string(), serde_json::Value::String(v));
        }
    }

    PreflightResult {
        ok: !has_error,
        items,
        resolved,
    }
}

#[tauri::command]
pub(crate) fn preflight_detect(
    app: tauri::AppHandle,
    params: serde_json::Value,
) -> Result<PreflightResult, String> {
    Ok(preflight_core(&data_base(&app), &params))
}

// ============================================================================
//  「生成高度图 / 林地边界」（等价于命令行跑 build_chm.py + build_forest_mask.py）
// ----------------------------------------------------------------------------
//  为什么要在界面里做：换园区时这两个文件必须重算，而命令行对现场用户不可用
//  （他们不知道 .venv、不知道 --dsm 该指哪）。不做的话，换个园区就只能出一份
//  「纯 RGB 的降级结果」，而且**界面不会报错**——这是最坏的一种失败。
// ============================================================================

/// 找出「生成派生数据」需要的输入。
///
/// 与 `preflight_core` 分成两个函数，是因为它们的**输入集不同**：
/// 检测要 chm/segment/掩膜，生成要 dsm/tree_info。混在一起会让两边的检查项互相污染。
pub(crate) fn derive_core(base: &Path, params: &serde_json::Value) -> PreflightResult {
    let mut items: Vec<PreflightItem> = Vec::new();
    let mut has_error = false;
    let mut resolved = serde_json::Map::new();

    let s = |k: &str| -> String {
        params
            .get(k)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim()
            .to_string()
    };

    // ---- 1. 正射影像（必需：决定 CHM 的对齐网格）----
    let input = s("input");
    let img_path = {
        let pb = PathBuf::from(&input);
        if pb.is_absolute() {
            pb
        } else {
            base.join(&input)
        }
    };
    let img_dir = img_path.parent().map(|d| d.to_path_buf());
    if input.is_empty() {
        has_error = true;
        items.push(pf_item(
            "input", "正射影像", Path::new(""), "error",
            "没有选择正射影像 —— 高度图需要按它的网格对齐",
        ));
    } else if img_path.exists() {
        items.push(pf_item(
            "input", "正射影像", &img_path, "ok",
            format!("{} MB", file_mb(&img_path)),
        ));
        resolved.insert("input".to_string(), img_path.to_string_lossy().into());
    } else {
        has_error = true;
        items.push(pf_item(
            "input", "正射影像", &img_path, "error",
            "文件不存在 —— 先选好影像",
        ));
    }

    // ---- 2. DSM（必需，唯一真正必需的输入）----
    //   CHM = DSM − 地面高程。没有 DSM 就无从谈起。
    let dsm = match find_companion(img_dir.as_deref(), base, "dsm.tif") {
        Some(p) => {
            items.push(pf_item(
                "dsm", "地表高程 DSM", &p, "ok",
                format!("{} MB · 用于算树高", file_mb(&p)),
            ));
            resolved.insert("dsm".to_string(), p.to_string_lossy().into());
            Some(p)
        }
        None => {
            has_error = true;
            items.push(pf_item(
                "dsm", "地表高程 DSM", Path::new(""), "error",
                "在影像同目录与 output/ 下都没找到 dsm.tif —— 这是唯一必需的输入，\
                 大疆智图导出目录里叫 dsm.tif",
            ));
            None
        }
    };
    let _ = dsm;

    // ---- 3. 语义分割（可选：只影响水面在 CHM 里是否置空）----
    match find_companion(img_dir.as_deref(), base, "segment.tif") {
        Some(p) => {
            items.push(pf_item(
                "segment", "语义分割", &p, "ok",
                "用于把水面在高度图里置空（缺了水面会被当成矮树）",
            ));
            resolved.insert("segment".to_string(), p.to_string_lossy().into());
        }
        None => items.push(pf_item(
            "segment", "语义分割", Path::new(""), "warn",
            "没找到 segment.tif —— 水面不会被置空，水塘可能算出偏高的树高",
        )),
    }

    // ---- 4. 树心表（可选：缺了只出 CHM，跳过林地边界）----
    match find_companion(img_dir.as_deref(), base, "tree_info.json") {
        Some(p) => {
            items.push(pf_item(
                "tree_info", "树心表", &p, "ok",
                format!("{} KB · 用于算林地边界", file_kb(&p)),
            ));
            resolved.insert("tree_info".to_string(), p.to_string_lossy().into());
        }
        None => items.push(pf_item(
            "tree_info", "树心表", Path::new(""), "info",
            "没找到 tree_info.json —— 这次只生成高度图，林地边界会被跳过",
        )),
    }

    // ---- 5. 输出目录（必需：写不进去就白跑几十秒）----
    //
    // 产物按区块（job）命名：`<job>-chm.tif` / `<job>-forest-mask.geojson`。
    // 为什么不能继续用固定的 `chm.tif`：多区块下它会被下一个区块覆盖，
    // 而"覆盖"这件事没有任何提示 —— 用户切回上一个区块时，检测会拿新的
    // 高度图算旧影像的高程，数字看着自洽，坑却挖错了地方。
    // 高度图算的是**这张影像**的树高，所以产物必须按它的区块名分开存。
    let job = if input.is_empty() {
        None
    } else {
        match job_id_for_output(base, &img_path) {
            Ok(j) => Some(j),
            Err(e) => {
                // 名字分配不出来就别生成：写到 `chm.tif`（通用名）会覆盖别人的高度图，
                // 而"覆盖"这件事没有任何提示 —— 用户切回上一个区块时，
                // 检测会拿新的高度图算旧影像的高程，数字看着自洽、坑却挖错了地方。
                // key 用 `out_name`（不用 `out_dir`）：下面还有一条 `out_dir` 的检查项，
                // 两条同 key 会让前端列表出现重复 key。
                has_error = true;
                items.push(pf_item("out_name", "输出文件名", Path::new(""), "error", e));
                None
            }
        }
    };
    let chm_out = match &job {
        Some(j) => job_chm_path(base, j),
        None => output_dir(base).join("chm.tif"),
    };
    let mask_out = match &job {
        Some(j) => job_mask_path(base, j),
        None => output_dir(base).join("forest-mask.geojson"),
    };
    let out_dir = job
        .as_deref()
        .map(|j| job_dir(base, j))
        .unwrap_or_else(|| output_dir(base));
    match std::fs::create_dir_all(&out_dir) {
        Ok(()) => {
            // 建得出来 ≠ 写得进去（只读盘上就是这种情况），真写一个探针再删
            let probe = out_dir.join(".fgd-derive-probe");
            match std::fs::write(&probe, b"x") {
                Ok(()) => {
                    let _ = std::fs::remove_file(&probe);
                    items.push(pf_item(
                        "out_dir", "输出目录", &out_dir, "ok", "可写",
                    ));
                    resolved.insert(
                        "out_chm".to_string(),
                        chm_out.to_string_lossy().into(),
                    );
                    resolved.insert(
                        "out_mask".to_string(),
                        mask_out.to_string_lossy().into(),
                    );
                }
                Err(e) => {
                    has_error = true;
                    items.push(pf_item(
                        "out_dir", "输出目录", &out_dir, "error",
                        format!("目录建得出来但写不进去：{e}"),
                    ));
                }
            }
        }
        Err(e) => {
            has_error = true;
            items.push(pf_item(
                "out_dir", "输出目录", &out_dir, "error",
                format!("无法创建：{e}"),
            ));
        }
    }

    // ---- 6. 会被覆盖提示（不是错误，但要让人知道）----
    //
    // 现在同名文件属于**同一个区块**（`<job>-chm.tif`），覆盖它就是"重算这张影像的
    // 高度图"，属于正常操作；但仍要提醒"用旧高度图算出来的结果需要重跑"。
    let chm_exists = chm_out.exists();
    let mask_exists = mask_out.exists();
    if chm_exists || mask_exists {
        let name_of = |p: &Path| {
            p.file_name()
                .map(|n| n.to_string_lossy().to_string())
                .unwrap_or_default()
        };
        let mut what = Vec::new();
        if chm_exists {
            what.push(name_of(&chm_out));
        }
        if mask_exists {
            what.push(name_of(&mask_out));
        }
        items.push(pf_item(
            "overwrite", "已有同名文件", &out_dir, "warn",
            format!(
                "{} 已存在，生成后会覆盖。如果当前检测结果是用旧的高度图算的，\
                 建议生成完重跑一次检测",
                what.join(" 与 ")
            ),
        ));
    }

    PreflightResult {
        ok: !has_error,
        items,
        resolved: serde_json::Value::Object(resolved),
    }
}

pub(crate) fn file_mb(p: &Path) -> String {
    std::fs::metadata(p)
        .map(|m| format!("{:.1}", m.len() as f64 / 1_048_576.0))
        .unwrap_or_else(|_| "?".into())
}

pub(crate) fn file_kb(p: &Path) -> String {
    std::fs::metadata(p)
        .map(|m| format!("{:.0}", m.len() as f64 / 1024.0))
        .unwrap_or_else(|_| "?".into())
}

#[tauri::command]
pub(crate) fn preflight_derived(app: tauri::AppHandle, params: serde_json::Value) -> Result<PreflightResult, String> {
    Ok(derive_core(&data_base(&app), &params))
}

