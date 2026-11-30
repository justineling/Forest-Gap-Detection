//! 输出目录按区块命名布局、归属校验与旧版产物自动迁移。

use crate::*;

// ============================================================================
//  区块标识（job）：一张影像一个名字
//  ---------------------------------------------------------------------------
//  为什么需要（用户需求："检测完 block A 再检测 block B，不能清空 A 的数据"）：
//  以前前端把 `job` 写死成 `wgr17-desktop`，于是**所有影像**的结果都写到
//  同一个 `output/wgr17-desktop-gaps.geojson` —— 检测完 B，A 的结果就被覆盖了，
//  切回 A 也看不到 A 的东西。
//
//  现在 job 由影像文件名算出（同一张影像永远算出同一个名字），
//  结果 / 瓦片缓存 / 高度图 / 林地掩膜 / 导出目录**全部按 job 分家**。
// ============================================================================

/// 产物根目录名（相对数据根）
pub(crate) const OUTPUT_DIR: &str = "output";
/// 瓦片缓存根目录名。旧版叫 `jobs`（语义不准：里面是瓦片与网格勘察，不是任务），
/// 启动时一次性改名，见 `migrate_output_layout`。
pub(crate) const CACHE_DIR: &str = "caches";
/// 默认导出目录名（位于 `output/<job>/export/`）
pub(crate) const EXPORT_DIR: &str = "export";
/// 旧版缓存根目录名（只用于迁移与兼容读取）
pub(crate) const LEGACY_CACHE_DIR: &str = "jobs";
/// 旧版导出根目录名（`output/desktop-export/<job>/`，启动时迁入 `output/<job>/export/`）
pub(crate) const LEGACY_EXPORT_DIR: &str = "desktop-export";
/// 旧版写死的 job 名（只用于"老结果采纳"，见 `migrate_output_layout`）
pub(crate) const LEGACY_JOB: &str = "wgr17-desktop";
/// job 名的长度上限（Windows 路径长度与可读性的折中）
pub(crate) const JOB_MAX_LEN: usize = 40;
/// job 冲突时最多试到 `-N`。**必须与 `scripts/tile_server.py` 的 JOB_MAX_TRIES 同值**：
/// Rust 负责分配名字，Python 负责按候选名找回结果；上限不一样就会出现
/// "Rust 写了 `job-100`、Python 只扫到 `job-99`"→ 界面永远读不到那份结果。
/// 用尽时 Rust **返回错误**（让用户改名），不再兜底造一个可能撞车的名字。
pub(crate) const JOB_MAX_TRIES: usize = 99;

/// 文件名 stem → 可安全用作目录名 / 文件名前缀的 job 名（**纯函数**）。
///
/// 规则（与 `scripts/process_image.py --job` 的用法一致，只允许 ASCII）：
///   1. 小写；
///   2. `[a-z0-9._-]` 之外的字符（空格、中文、括号…）一律换成 `-`；
///   3. 连续 `-` 折叠成一个；
///   4. 去掉首尾 `-`；
///   5. 空串兜底成 `block`（例如影像名是 `中文.tif` 时全被换成 `-`）；
///   6. 截到 [`JOB_MAX_LEN`] 个字符（截断后再去一次尾部 `-`，否则会留下 `xxx-`）。
pub(crate) fn sanitize_job(raw: &str) -> String {
    let lowered = raw.to_lowercase();
    let mut out = String::with_capacity(lowered.len());
    let mut last_dash = false;
    for ch in lowered.chars() {
        let keep = ch.is_ascii_alphanumeric() || ch == '.' || ch == '_' || ch == '-';
        if keep && !(ch == '-' && last_dash) {
            out.push(ch);
            last_dash = ch == '-';
        } else if !keep && !last_dash {
            out.push('-');
            last_dash = true;
        }
    }
    let trimmed = out.trim_matches('-');
    let clipped: String = trimmed.chars().take(JOB_MAX_LEN).collect();
    let clipped = clipped.trim_matches('-').to_string();
    if clipped.is_empty() {
        "block".to_string()
    } else {
        clipped
    }
}

/// 由影像路径算出**稳定**的 job 名（同一张影像永远同一个名字）。
///
/// 只取文件名 stem，不看目录：`D:/A/ortho.tif` 与 `E:/B/ortho.tif` 都是 `ortho`。
/// 这样"用户把数据换个盘放"不会让缓存与结果全部失效。
/// 真的撞名了怎么办：见 [`job_id_for_output`]（它会加 `-2`/`-3` 后缀）。
pub(crate) fn job_id_for(image: &Path) -> String {
    let stem = image
        .file_stem()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_default();
    sanitize_job(&stem)
}

/// 读结果文件的**前 256 KB**（结果有 15 MB，但我们要的字段都在最外层前半段）。
///
/// 为什么要限长：这个函数在"切换区块"时会被调用，为了一次名字比对去读 15 MB 不值。
/// `features`（真正的体积所在）排在我们要的字段之后，所以 256 KB 足够。
pub(crate) fn read_result_head(p: &Path) -> Option<String> {
    use std::io::Read;
    let mut f = std::fs::File::open(p).ok()?;
    let mut buf: Vec<u8> = Vec::new();
    // `Read::by_ref` 必须显式限定：`File` 同时实现了 `Read` 与 `Write`，
    // 两个 `by_ref` 都在作用域里 → 编译器无法二选一（E0034）。
    Read::by_ref(&mut f)
        .take(256 * 1024)
        .read_to_end(&mut buf)
        .ok()?;
    Some(String::from_utf8_lossy(&buf).to_string())
}

/// 从 JSON 文本里抠出 `"key"` 之后的第一个字符串值（不引入 JSON 依赖）。
///
/// 为什么手抠而不是 `serde_json::from_str`：文件被截断到 256 KB 后**不是合法 JSON**，
/// 解析必然失败。这里只需要"某个字段的第一个值"，扫一遍字符串就够。
pub(crate) fn json_string_after(text: &str, key: &str) -> Option<String> {
    let needle = format!("\"{key}\"");
    let idx = text.find(&needle)?;
    let rest = text[idx + needle.len()..].trim_start();
    let rest = rest.strip_prefix(':')?.trim_start();
    let rest = rest.strip_prefix('"')?;
    let end = rest.find('"')?;
    // JSON 里反斜杠是转义过的（Windows 路径会写成 `D:\\data\\a.tif`）
    Some(rest[..end].replace("\\\\", "\\"))
}

/// 读结果文件里的 `source_image`（影像**文件名**，`process_image.py` 写入的就是 `name`）。
pub(crate) fn gaps_source_image(p: &Path) -> Option<String> {
    json_string_after(&read_result_head(p)?, "source_image")
}

/// 读结果文件里记的影像**完整路径**（`inputs_snapshot.image.path`）。
///
/// 有它才能把"两个不同目录下的同名影像"分开 —— `source_image` 只有文件名，
/// 而用户完全可能有 `A/ortho.tif` 和 `B/ortho.tif` 两个区块。
pub(crate) fn gaps_source_path(p: &Path) -> Option<String> {
    let text = read_result_head(p)?;
    let idx = text.find("\"inputs_snapshot\"")?;
    let tail = &text[idx..];
    let i2 = tail.find("\"image\"")?;
    json_string_after(&tail[i2..], "path")
}

/// 两份"影像名"是否指同一张影像（只有文件名时的兜底判据）。
///
/// 大小写不敏感：Windows 上 `WGR17-002.TIF` 与 `wgr17-002.tif` 是同一个文件。
pub(crate) fn same_image_name(recorded: &str, image: &Path) -> bool {
    let want = image
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    !want.is_empty() && recorded.eq_ignore_ascii_case(&want)
}

/// 这份结果文件是不是这张影像跑出来的。
///
/// 判据强度（依次退化）：
///   1. `inputs_snapshot.image.path`（完整路径）**且那个路径还在** → 决定性
///   2. 记录的路径已经不存在（影像被挪走/改名/换盘）→ 退回文件名
///   3. `source_image`（文件名）—— 老结果没有快照时用
///   4. 都读不出来 → **判为"不是"**（保守方向）：宁可多起一个 `-2` 名字，
///      也不要把别人的结果当成自己的 —— 反过来会让用户覆盖掉另一个区块的成果。
///
/// ⚠️ 第 2 条（2026-10-24 修）为什么必须存在：
///    以前只有第 1 条，于是用户把影像从 `D:/A/x.tif` 挪到 `E:/B/x.tif` 后，
///    记录里的旧路径 canonicalize 失败 → 判"不同" → **旧结果 + 复核编辑全成孤儿**，
///    6 分钟的检测白跑，而且界面上只表现为"没有空地"。
///    影像挪走时，"同名"是唯一还能拿到的证据，用它比"什么都没有"强得多。
///
/// ⚠️ 为什么不干脆"job 名相同即判 own"（审计给的建议）：那会把本功能赖以存在的
///    同名双区块场景（`区块A/WGR17-002.tif` 与 `区块B/WGR17-002.tif`）直接判穿 ——
///    B 会认领 A 的结果，A 的影像上画 B 的空地。只在**记录路径已失效**时才退到
///    文件名，两种场景才能同时成立。
pub(crate) fn gaps_belongs_to(p: &Path, image: &Path) -> bool {
    if let Some(rec) = gaps_source_path(p) {
        let rec = rec.trim().to_string();
        if !rec.is_empty() {
            let recp = Path::new(&rec);
            if recp.exists() {
                // 记录里的影像还在原处 → 完整路径是决定性的
                return same_file_path(recp, image);
            }
            // 影像已被移动 → 退到文件名（先看结果里记的 source_image，
            // 它缺失时再看记录路径自己的文件名）
            return match gaps_source_image(p) {
                Some(name) if !name.trim().is_empty() => same_image_name(&name, image),
                _ => same_image_name(
                    &recp
                        .file_name()
                        .map(|n| n.to_string_lossy().to_string())
                        .unwrap_or_default(),
                    image,
                ),
            };
        }
    }
    match gaps_source_image(p) {
        Some(rec) => same_image_name(&rec, image),
        None => false,
    }
}

pub(crate) fn output_dir(base: &Path) -> PathBuf {
    base.join(OUTPUT_DIR)
}

/// 区块/任务专属输出目录：`output/<job>/`
pub(crate) fn job_dir(base: &Path, job: &str) -> PathBuf {
    output_dir(base).join(job)
}

/// 跳过 `output/` 下的系统/内部目录（`.tile-cache/`、`_baseline/`、`change-compare/` 等），
/// 避免测试基线、瓦片缓存或系统目录被当成真实任务区块。
pub(crate) fn is_reserved_output_subdir(name: &str) -> bool {
    let lower = name.to_lowercase();
    lower.starts_with('.')
        || lower.starts_with('_')
        || matches!(
            lower.as_str(),
            "change-compare" | "caches" | "jobs" | "desktop-export" | "arcgis"
        )
}

/// 结果文件路径：`output/<job>/<job>-gaps.geojson`
pub(crate) fn job_gaps_path(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(format!("{job}-gaps.geojson"))
}

/// 高度图路径：`output/<job>/<job>-chm.tif`
///
/// ⚠️ 必须是按 job 分开的：以前是固定的 `output/chm.tif`，
/// 检测 block B 时会拿 A 的高度图算高程 —— 结果"看着正常、树高全错"。
pub(crate) fn job_chm_path(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(format!("{job}-chm.tif"))
}

/// 林地掩膜路径：`output/<job>/<job>-forest-mask.geojson`
pub(crate) fn job_mask_path(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(format!("{job}-forest-mask.geojson"))
}

/// 高度图的**归属元数据**：`output/<job>/<job>-chm.json`。
///
/// 由 `scripts/build_chm.py` 的 `write_chm_meta` 在写出 tif 之后补上
/// （文件名规则必须与它的 `chm_meta_path` 逐字一致：`<tif>.with_suffix(".json")`）。
pub(crate) fn job_chm_meta_path(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(format!("{job}-chm.json"))
}

/// 外业打卡回传记录：`output/<job>/<job>-checkin.json`
pub(crate) fn job_checkin_path(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(format!("{job}-checkin.json"))
}

/// 默认导出目录：`output/<job>/export/`
#[allow(dead_code)]
pub(crate) fn job_export_dir(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(EXPORT_DIR)
}

/// 这个区块名上的高度图**是不是这张影像的**（见 [`chm_owner_at`]）。
pub(crate) fn chm_owner(base: &Path, job: &str, image: &Path) -> Option<bool> {
    chm_owner_at(&job_chm_path(base, job), image)
}

/// 某份高度图（任意位置）是不是这张影像的 —— 读它旁边的 `<同名>.json`。
///
/// 返回三态：
///   · `Some(true)`  —— 元数据说就是这张
///   · `Some(false)` —— 元数据说是别的影像（**占用 / 不能用**）
///   · `None`        —— 没有元数据 / 读不出来（老产物，判不出）
///
/// 为什么必须有它（§16.1 第 2 条的残留，2026-10-24 堵）：
/// 高度图以前只靠文件名判断归属，而"只有高度图、还没跑过检测"时磁盘上
/// **没有任何占用证据** → 两张同名影像 A/B 会算出同一个区块名 →
/// A 用上 B 的树高：高程整体偏移、结果看着正常、全程不报错。
///
/// 参数是"高度图路径"而不是 (base, job)，因为预检会在影像同目录里也找
/// `<job>-chm.tif`（用户自己的数据布局），那里的元数据同样要认。
///
/// 退化规则与结果文件一致：记录里的影像路径还在 → 比完整路径；
/// 已被挪走 → 退回文件名（否则"影像挪个目录"就会让高度图失效）。
pub(crate) fn chm_owner_at(chm: &Path, image: &Path) -> Option<bool> {
    meta_owner_matches(&chm.with_extension("json"), image)
}

/// 读某份高度图元数据里记的**影像路径**（`<同名>.json` 的 `image_path`）。
pub(crate) fn chm_meta_image(chm: &Path) -> Option<String> {
    meta_image_path(&chm.with_extension("json"))
}

/// 这个区块缓存目录（`output/<job>/caches/cache-owner.json`）是不是这张影像的。
pub(crate) fn cache_owner(base: &Path, job: &str, image: &Path) -> Option<bool> {
    meta_owner_matches(&job_cache_dir(base, job).join("cache-owner.json"), image)
}

fn meta_owner_matches(meta_path: &Path, image: &Path) -> Option<bool> {
    let rec = meta_image_path(meta_path)?;
    let recp = Path::new(&rec);
    if recp.exists() {
        return Some(same_file_path(recp, image));
    }
    // 记录里的影像已被挪走（或元数据里只有文件名）→ 退到文件名
    let name = recp
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| rec.to_string());
    if name.trim().is_empty() {
        return None;
    }
    Some(same_image_name(&name, image))
}

fn meta_image_path(meta_path: &Path) -> Option<String> {
    let text = std::fs::read_to_string(meta_path).ok()?;
    let v: serde_json::Value = serde_json::from_str(&text).ok()?;
    let p = v
        .get("image_path")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    if !p.is_empty() {
        return Some(p);
    }
    v.get("source_image")
        .and_then(|x| x.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
}

/// 瓦片缓存目录：`output/<job>/caches/`（含 `tiles/` 与 `grid-survey.json`）
///
/// ⚠️ 必须是 `caches/` 子目录而不是 `output/<job>/` 本身：
/// 否则先生成 `<job>-chm.tif` 时会建出 `output/<job>/`，导致 `job_slot_is_free`
/// 误判为"这个区块名已跑过检测"，把同名影像逼成 `-2`。
pub(crate) fn job_cache_dir(base: &Path, job: &str) -> PathBuf {
    job_dir(base, job).join(CACHE_DIR)
}

/// 这个区块名对这张影像来说是不是**空着的**。
///
/// 判据（任一成立就算"可能被别的区块占了"）：
///   ① `output/<job>-gaps.geojson` 存在，且里面记的影像**不是**这张
///      （属于这张 → 名字就是它的，直接算空着）；
///   ② `output/caches/<job>/` 存在 —— **这个区块名上真的跑过检测**；
///   ③ `output/<job>-chm.tif` 存在，且它的**归属元数据说属于别的影像**
///      （2026-10-24 新增；`<job>-chm.json` 由 `build_chm.py` 写出）。
///
/// 为什么 ② 必须算占用：瓦片缓存里**没有任何影像元数据**，判不出归属。
/// 实测过的路径是 —— A/B 两张同名影像 → 先跑 B 拿到 `wgr17-002`（于是有了
/// `caches/wgr17-002/`）→ 用户删掉 `output/wgr17-002-gaps.geojson` → 选 A →
/// 只看结果文件的旧逻辑判"空出" → A 也拿到 `wgr17-002` → **A 挂上了 B 的高度图**：
/// 树高整体偏移、数字自洽、全程没有报错，只有到现场才发现坑挖错地方。
/// 判不出来就按**保守方向**处理：往后试 `-2`。宁可多一个 `-2`（缓存重算一次），
/// 也不能让 B 的树高跑到 A 上（那是要重跑 6 分钟才发现错的错）。
///
/// ③ 补的正是"**只生成过高度图、没跑过检测**"这个缺口：那时既没有结果文件、
/// 也没有缓存目录，②③ 之外的判据全都看不到证据。以前只能靠"存在 chm 就算占用"
/// 硬扛 —— 而那会让"生成高度图 → 检测"无限换名（见下），所以当时刻意没做，
/// 留下了这个洞。现在高度图自带归属元数据，可以只判"**别人的**才算占用"：
/// 自己刚生成的那张（元数据指向自己）→ 空着，不会换名。
///
/// ⚠️ 没有元数据的老高度图（升级前生成 / 迁移过来的）→ 判**空着**。
///    这条不能反过来：`migration_completes_half_done_migration` 要求
///    "迁移后 `job_id_for_output` 仍算出同一个区块名"，否则刚迁好的
///    `<job>-chm.tif` 会立刻被算成别人的，用户白等 42 秒重算。
pub(crate) fn job_slot_is_free(base: &Path, job: &str, image: &Path) -> bool {
    let gaps = job_gaps_path(base, job);
    if gaps.exists() {
        // 结果文件是唯一带归属元数据的产物 → 它的判定是决定性的
        return gaps_belongs_to(&gaps, image);
    }
    // 结果文件不在，但这个区块名上跑过检测：
    //   - 缓存归属元数据 / CHM 元数据明确指向这张影像 → 允许同一张影像从中断缓存续跑；
    //   - 明确指向别的影像，或没有任何归属证明 → 视为占用，避免撞车/串台。
    if job_cache_dir(base, job).exists() {
        return match cache_owner(base, job, image) {
            Some(false) => false,
            Some(true) => chm_owner(base, job, image) != Some(false),
            None => chm_owner(base, job, image) == Some(true),
        };
    }
    // 只有高度图 → 看它自己的归属元数据（没有元数据 = 判不出 = 按空着处理）
    if job_chm_path(base, job).exists() {
        if let Some(mine) = chm_owner(base, job, image) {
            return mine;
        }
    }
    true
}

/// 这个区块的高度图**能不能给这张影像用**。
///
/// 三种情况：文件不在 → 不能用；元数据说是别人的 → 不能用（**这是关键**：
/// 拿别人的树高算高程，结果看着正常、数字全错）；没有元数据 → 用（老产物，
/// 与 `job_slot_is_free` 的退化规则保持一致，否则老用户一升级就"缺高度图"）。
///
/// 调用方在拿到 `None` 且文件确实存在时，应该给用户一句提示 ——
/// 否则界面只会显示"缺高度图"，用户会以为文件被删了。
pub(crate) fn usable_chm(base: &Path, job: &str, image: &Path) -> Option<PathBuf> {
    let p = job_chm_path(base, job);
    if !p.is_file() {
        return None;
    }
    match chm_owner(base, job, image) {
        Some(false) => None,
        _ => Some(p),
    }
}

/// 算出这张影像**该用**的 job 名，撞名时自动加 `-2`/`-3`…
///
/// 冲突判据见 [`job_slot_is_free`]（结果文件 + 高度图 + 瓦片缓存三件套）。
///
/// 为什么以"结果文件"为主判据：用户真正会丢的东西是**结果**
///（缓存重算一次就好，结果丢了要重跑 6 分钟）。结果文件名撞了才是真事故。
///
/// ⚠️ 用尽 `JOB_MAX_TRIES` 时**返回错误**，不再兜底返回 `{base}-100`：
///    那个名字 (a) 没做过归属校验，(b) Python 侧只扫到 `-99`
///    （`scripts/tile_server.py` 的 `JOB_MAX_TRIES`），于是第 100、101 张同名影像
///    会拿到同一个名字互相覆盖，而界面永远读不到那份结果 ——
///    "检测成功了但没有空地"，正是本项目最贵的一类 bug。
///    让用户在选影像时就看见一句"请改个名"，比静默写错文件好得多。
pub(crate) fn job_id_for_output(base: &Path, image: &Path) -> Result<String, String> {
    let base_job = job_id_for(image);
    for n in 1..=JOB_MAX_TRIES {
        let cand = if n == 1 {
            base_job.clone()
        } else {
            format!("{base_job}-{n}")
        };
        if job_slot_is_free(base, &cand, image) {
            return Ok(cand);
        }
    }
    Err(format!(
        "同名影像太多：「{base_job}」已经用到「{base_job}-{JOB_MAX_TRIES}」，\
         再往后分配会和别的区块的结果混在一起。\
         请把这张影像改个名（例如在原文件名后面加 -B）后再检测。"
    ))
}

/// 一次性迁移产物目录布局（**best-effort**：任何一步失败只记日志，绝不阻塞启动）。
///
/// 三件事，**只 rename、绝不删除任何文件**：
///   1. `output/jobs` → `output/caches`（语义更准：里面是瓦片缓存与网格勘察，
///      不是"任务"）。两个都在时**按区块合并**：`caches/` 里没有的子目录搬过去，
///      同名的两边都留着 —— 以前是"什么都不动"，于是 `jobs/` 里的瓦片永远成孤儿，
///      切到那些区块时全量重算（只损时间，但用户完全不知道为什么突然变慢）。
///   2. 老结果采纳：**不再只认一个历史名**。凡是 `output/*-gaps.geojson` 的
///      文件名前缀与它自己记的 `source_image` 算出的区块名不一致，都按内容改名。
///      job 由结果里的 `source_image` 算出（不依赖当前配置），所以升级后
///      第一次启动就能"东西还在"，哪怕用户这次还没选影像。
///   3. 与老结果配套的产物一起改名：`caches/<老名>`、`output/chm.tif`、
///      `output/forest-mask*.geojson`。
///
/// 每一步都单独判断、单独记日志、单独失败：某一步失败不影响其它步
///（rename 本身是原子的，所以单步不会留半个文件）。
///
/// ⚠️ 第 3 步**不依赖第 2 步成功**（这条曾经写错，代价很高）：
///    早先是"没有老结果就直接 return"，于是只生成过高度图、或老结果已改名但
///    chm 改名失败的用户，高度图会**永远**留在 `chm.tif` 上；而预检刻意不回落
///    数据根的 `chm.tif`，最终导致检测静默退化成纯 RGB（详见函数体内注释）。
///
/// 返回逐条说明（调用方写进 app.log + 界面横幅）。抽成 `base` 参数的函数是为了能在
/// 临时目录里单测 —— 这个函数动的是用户数据，必须有测试钉住"它不删东西"。
// 只在测试里用（启动路径带 hint 调用 `migrate_output_layout_with_hint`）
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn migrate_output_layout(base: &Path) -> Vec<String> {
    migrate_output_layout_with_hint(base, None)
}

/// 同上，但可以带一个"当前影像"的提示（来自 `settings.json`）。
///
/// 为什么需要提示：`output/chm.tif` 是升级前所有区块共用的一张高度图，
/// **它自身不含任何影像信息**，光看文件系统判不出它属于哪个区块。
/// 正常升级路径（老结果 + 高度图都在）不需要提示 —— 老结果里记着 `source_image`；
/// 但"只生成过高度图、从没跑过检测"的用户没有老结果文件，
/// 那时只能靠 settings 里记的影像来定名字。
pub(crate) fn migrate_output_layout_with_hint(base: &Path, image_hint: Option<&Path>) -> Vec<String> {
    let mut notes: Vec<String> = Vec::new();
    let out = output_dir(base);
    let new_cache = out.join(CACHE_DIR);

    // ---- 1. jobs → caches（两个都在时按区块合并，不留孤儿缓存）----
    migrate_cache_root(&out, &mut notes);

    // ---- 1b. 先把已规范命名的扁平结果文件迁入 `output/<job>/` ----
    // 这样第 2 步 `adopt_legacy_results` 检查 `job_gaps_path` 时不会误撞已存在的结果。
    migrate_flat_matching_gaps(base, &mut notes);

    // ---- 2. 老结果采纳（按内容判定，不再维护"历史名单"）----
    let adopted = adopt_legacy_results(base, &mut notes);

    // 配套产物的归属（按可靠度）：① 恰好采纳了**一个**老结果 → 就是它
    // ② 没有老结果 → settings 里记的影像 ③ 磁盘上唯一那份区块结果
    // ④ 采纳了多份 → **不猜**：chm.tif / forest-mask* 是单区块时代的产物，
    //    多区块下分不清属于谁，猜错就是"拿别人的树高算这张影像的高程"。
    let companion_job: Option<String> = if adopted.len() == 1 {
        Some(adopted[0].1.clone())
    } else if adopted.is_empty() {
        match image_hint {
            Some(p) if !p.as_os_str().is_empty() => Some(job_id_for(p)),
            _ => chm_meta_image(&out.join("chm.tif"))
                .map(|p| job_id_for(Path::new(&p)))
                .or_else(|| job_from_existing_results(&out)),
        }
    } else {
        None
    };

    // ---- 3. 配套产物跟着改名（每一步独立，失败不影响其它）----

    // 3a. 每个被采纳的老区块，它自己的瓦片缓存也跟着改名（迁入 `output/<job>/caches/`）
    for (old, job) in &adopted {
        if old == job {
            continue;
        }
        let from = new_cache.join(old);
        let to = job_cache_dir(base, job);
        if from.is_dir() && !to.exists() {
            if let Some(parent) = to.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            match std::fs::rename(&from, &to) {
                Ok(()) => notes.push(format!("瓦片缓存已按区块改名：{old} → {job}")),
                Err(e) => notes.push(format!("瓦片缓存改名失败（下次会全量重算）：{e}")),
            }
        }
    }

    if let Some(job) = companion_job {
        // 3b. 升级前写死的缓存目录：`caches/wgr17-desktop/` → `output/<job>/caches/`
        let legacy_job_cache = new_cache.join(LEGACY_JOB);
        let new_job_cache = job_cache_dir(base, &job);
        if legacy_job_cache.is_dir() && !new_job_cache.exists() {
            if let Some(parent) = new_job_cache.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            match std::fs::rename(&legacy_job_cache, &new_job_cache) {
                Ok(()) => notes.push(format!("瓦片缓存已按区块改名：{LEGACY_JOB} → {job}")),
                Err(e) => notes.push(format!("瓦片缓存改名失败（下次会全量重算）：{e}")),
            }
        }

        // 3c. 高度图：`output/chm.tif` → `output/<job>/<job>-chm.tif`
        let legacy_chm = out.join("chm.tif");
        let target_chm = job_chm_path(base, &job);
        if legacy_chm.is_file() && !target_chm.exists() {
            if let Some(parent) = target_chm.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            match std::fs::rename(&legacy_chm, &target_chm) {
                Ok(()) => notes.push(format!("高度图已按区块改名：chm.tif → {job}-chm.tif")),
                Err(e) => notes.push(format!("高度图改名失败（预检会提示缺高度图）：{e}")),
            }
        }

        // 3c'. 高度图的归属元数据跟着走：`output/chm.json` → `output/<job>/<job>-chm.json`
        let legacy_chm_meta = out.join("chm.json");
        let target_chm_meta = job_chm_meta_path(base, &job);
        if legacy_chm_meta.is_file() && !target_chm_meta.exists() {
            if let Some(parent) = target_chm_meta.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            match std::fs::rename(&legacy_chm_meta, &target_chm_meta) {
                Ok(()) => notes.push(format!(
                    "高度图归属元数据已按区块改名：chm.json → {job}-chm.json"
                )),
                Err(e) => notes.push(format!("高度图归属元数据改名失败（原文件未动）：{e}")),
            }
        }

        // 3d. 林地掩膜：`output/forest-mask*.geojson` → `output/<job>/<job>-forest-mask*.geojson`
        if let Ok(entries) = std::fs::read_dir(&out) {
            let jdir = job_dir(base, &job);
            for entry in entries.flatten() {
                let p = entry.path();
                if !p.is_file() {
                    continue;
                }
                let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_string()) else {
                    continue;
                };
                let lower = name.to_lowercase();
                if !lower.starts_with("forest-mask") || !lower.ends_with(".geojson") {
                    continue;
                }
                let target = jdir.join(format!("{job}-{name}"));
                if target.exists() {
                    continue;
                }
                let _ = std::fs::create_dir_all(&jdir);
                match std::fs::rename(&p, &target) {
                    Ok(()) => notes.push(format!("林地掩膜已按区块改名：{name} → {job}-{name}")),
                    Err(e) => notes.push(format!("林地掩膜 {name} 改名失败（原文件未动）：{e}")),
                }
            }
        }
    } else if out.join("chm.tif").is_file() {
        notes.push(format!(
            "{OUTPUT_DIR}/chm.tif 找不到归属的区块，暂不改名\
             （在界面里选一次影像，下次启动会自动改名；\
             也可以直接点「生成高度图」按区块重算）"
        ));
    }

    // ---- 4. 将其余扁平区块产物（<job>-chm.* / <job>-checkin.json / caches/<job> / desktop-export/<job>）归入 `output/<job>/` ----
    migrate_flat_jobs_to_subdirs(base, &mut notes);

    notes
}

/// 不覆盖地将文件或目录搬到区块专属路径（先建父目录再原子 rename）。
fn move_into_job_dir(src: &Path, dst: &Path, ok_msg: String, notes: &mut Vec<String>) {
    if !src.exists() || dst.exists() {
        return;
    }
    if let Some(parent) = dst.parent() {
        if let Err(e) = std::fs::create_dir_all(parent) {
            notes.push(format!("创建目录 {} 失败：{e}", parent.display()));
            return;
        }
    }
    match std::fs::rename(src, dst) {
        Ok(()) => notes.push(ok_msg),
        Err(e) => notes.push(format!(
            "迁移 {} 失败（原文件未动）：{e}",
            src.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default()
        )),
    }
}

/// 将已按区块命名但仍平铺在 `output/` 根下的 `*-gaps.geojson` 归入 `output/<job>/`。
fn migrate_flat_matching_gaps(base: &Path, notes: &mut Vec<String>) {
    let out = output_dir(base);
    let Ok(entries) = std::fs::read_dir(&out) else {
        return;
    };
    let mut files: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_file())
        .collect();
    files.sort();
    for p in files {
        let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_string()) else {
            continue;
        };
        let lower = name.to_lowercase();
        let Some(stem_raw) = lower.strip_suffix("-gaps.geojson") else {
            continue;
        };
        let stem = sanitize_job(stem_raw);
        if stem == LEGACY_JOB {
            continue;
        }
        let Some(src) = gaps_source_image(&p) else {
            continue;
        };
        if src.trim().is_empty() {
            continue;
        }
        let want = job_id_for(Path::new(src.trim()));
        if stem == want {
            let dst = job_gaps_path(base, &stem);
            move_into_job_dir(
                &p,
                &dst,
                format!("已将区块结果归入独立目录：{name} → {stem}/{name}"),
                notes,
            );
        }
    }
}

/// 将其余平铺在 `output/`、`output/caches/`、`output/desktop-export/` 下的区块产物
/// 归入 `output/<job>/`（只 rename、绝不覆盖或删除）。
fn migrate_flat_jobs_to_subdirs(base: &Path, notes: &mut Vec<String>) {
    let out = output_dir(base);
    if let Ok(entries) = std::fs::read_dir(&out) {
        let mut files: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_file())
            .collect();
        files.sort();
        for p in files {
            let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_string()) else {
                continue;
            };
            let lower = name.to_lowercase();
            let dst = if let Some(raw) = lower.strip_suffix("-chm.tif") {
                (!raw.is_empty()).then(|| job_chm_path(base, &sanitize_job(raw)))
            } else if let Some(raw) = lower.strip_suffix("-chm.json") {
                (!raw.is_empty()).then(|| job_chm_meta_path(base, &sanitize_job(raw)))
            } else if let Some(raw) = lower.strip_suffix("-checkin.json") {
                (!raw.is_empty()).then(|| job_checkin_path(base, &sanitize_job(raw)))
            } else if let Some(idx) = lower.find("-forest-mask") {
                if idx > 0 && lower.ends_with(".geojson") {
                    let job = sanitize_job(&lower[..idx]);
                    Some(job_dir(base, &job).join(&name))
                } else {
                    None
                }
            } else {
                None
            };
            if let Some(target) = dst {
                let job = target
                    .parent()
                    .and_then(|d| d.file_name())
                    .map(|n| n.to_string_lossy().to_string())
                    .unwrap_or_default();
                move_into_job_dir(
                    &p,
                    &target,
                    format!("已将区块产物归入独立目录：{name} → {job}/{name}"),
                    notes,
                );
            }
        }
    }

    // `output/caches/<job>/` → `output/<job>/caches/`
    let caches_root = out.join(CACHE_DIR);
    if let Ok(entries) = std::fs::read_dir(&caches_root) {
        let mut dirs: Vec<(String, PathBuf)> = entries
            .flatten()
            .filter(|e| e.path().is_dir())
            .map(|e| (e.file_name().to_string_lossy().to_string(), e.path()))
            .collect();
        dirs.sort_by(|a, b| a.0.cmp(&b.0));
        for (raw_name, from) in dirs {
            let job = sanitize_job(&raw_name);
            if job == LEGACY_JOB || job.is_empty() {
                continue;
            }
            let to = job_cache_dir(base, &job);
            move_into_job_dir(
                &from,
                &to,
                format!("已将缓存归入独立目录：{CACHE_DIR}/{raw_name} → {job}/{CACHE_DIR}"),
                notes,
            );
        }
        let _ = std::fs::remove_dir(&caches_root);
    }

    // `output/desktop-export/<job>/` → `output/<job>/export/`
    let legacy_exp = out.join(LEGACY_EXPORT_DIR);
    if let Ok(entries) = std::fs::read_dir(&legacy_exp) {
        let mut dirs: Vec<(String, PathBuf)> = entries
            .flatten()
            .filter(|e| e.path().is_dir())
            .map(|e| (e.file_name().to_string_lossy().to_string(), e.path()))
            .collect();
        dirs.sort_by(|a, b| a.0.cmp(&b.0));
        for (raw_name, from) in dirs {
            let job = sanitize_job(&raw_name);
            if job.is_empty() {
                continue;
            }
            let to = job_export_dir(base, &job);
            move_into_job_dir(
                &from,
                &to,
                format!("已将导出目录归入独立目录：{LEGACY_EXPORT_DIR}/{raw_name} → {job}/{EXPORT_DIR}"),
                notes,
            );
        }
        let _ = std::fs::remove_dir(&legacy_exp);
    }
}

/// `output/jobs` → `output/caches`；两个都在时**按区块合并**。
///
/// 为什么从"两个都在就什么都不动"改成合并（2026-10-24）：
/// 用户手动拷过一次缓存（或半路升级）后，`jobs/` 里那些区块的瓦片就成了孤儿 ——
/// 切到那些区块时 `caches/<job>/` 不存在 → 528 块全量重算（几十分钟），
/// 而界面上没有任何解释。**只搬"目标没有"的子目录，同名的两边都留着**，
/// 既不删数据，也不再有孤儿。
///
/// 收尾只在旧目录**已经空了**时才 `remove_dir`（它不会删任何内容），
/// 否则留着 —— 里面还有我们没搬的东西（比如用户自己放的文件）。
pub(crate) fn migrate_cache_root(out: &Path, notes: &mut Vec<String>) {
    let legacy = out.join(LEGACY_CACHE_DIR);
    let new = out.join(CACHE_DIR);
    if !legacy.is_dir() {
        return;
    }
    if !new.exists() {
        match std::fs::rename(&legacy, &new) {
            Ok(()) => notes.push(format!(
                "缓存目录已改名：{LEGACY_CACHE_DIR} → {CACHE_DIR}"
            )),
            Err(e) => notes.push(format!(
                "缓存目录改名失败（不影响使用，下次启动再试）：{e}"
            )),
        }
        return;
    }
    // 两个都在 → 按区块合并
    let mut moved = 0usize;
    let mut kept: Vec<String> = Vec::new();
    if let Ok(entries) = std::fs::read_dir(&legacy) {
        let mut items: Vec<(std::ffi::OsString, PathBuf)> = entries
            .flatten()
            .filter(|e| e.path().is_dir())
            .map(|e| (e.file_name(), e.path()))
            .collect();
        // 排序只为让日志与测试可复现
        items.sort_by(|a, b| a.0.cmp(&b.0));
        for (name, from) in items {
            let to = new.join(&name);
            if to.exists() {
                kept.push(name.to_string_lossy().to_string());
                continue;
            }
            if std::fs::rename(&from, &to).is_ok() {
                moved += 1;
            }
        }
    }
    if moved > 0 {
        notes.push(format!(
            "缓存目录已合并：{moved} 个区块从 {OUTPUT_DIR}/{LEGACY_CACHE_DIR}/ 搬到 \
             {OUTPUT_DIR}/{CACHE_DIR}/（原有内容一个字节都没动）"
        ));
    }
    if !kept.is_empty() {
        notes.push(format!(
            "警告：{} 个区块在 {OUTPUT_DIR}/{LEGACY_CACHE_DIR}/ 与 {OUTPUT_DIR}/{CACHE_DIR}/ 里都有\
             （{}），未做任何移动。确认 {OUTPUT_DIR}/{CACHE_DIR} 内容完整后可自行删除旧目录",
            kept.len(),
            kept.join("、")
        ));
    }
    // 只在真的空了的时候删（remove_dir 对非空目录会失败，正好是我们想要的保护）
    let _ = std::fs::remove_dir(&legacy);
}

/// 把"不按区块命名"的老结果改成 `<区块>-gaps.geojson`，返回 `(老名, 区块名)`。
///
/// 判据**不再写死某个历史名**（以前只认 `wgr17-desktop`，于是
/// `wgr17-final-gaps.geojson` 这类老结果永远不迁，用户看到的是"升级后没数据"）：
/// 凡是 `output/*-gaps.geojson` 里**文件名前缀 ≠ 它自己记的 `source_image`
/// 算出的区块名**，都算老命名，按内容改名。
///
/// 这样 `wgr17-desktop` / `wgr17-final` / 任何同事手工改过的名字都能被采纳，
/// 不需要再维护一张"历史名单"（那张名单永远会漏）。
///
/// ⚠️ 目标已存在时**绝不覆盖**：那份才是用户最近跑的。但仍然把 `(老名, 区块名)`
///    返回给调用方 —— 否则配套产物（chm/掩膜/缓存）会因为"老结果还在"而永远迁不过去。
pub(crate) fn adopt_legacy_results(base: &Path, notes: &mut Vec<String>) -> Vec<(String, String)> {
    let out = output_dir(base);
    let mut adopted: Vec<(String, String)> = Vec::new();
    let Ok(entries) = std::fs::read_dir(&out) else {
        return adopted;
    };
    let mut files: Vec<PathBuf> = entries
        .flatten()
        .map(|e| e.path())
        .filter(|p| p.is_file())
        .filter(|p| {
            p.file_name()
                .map(|n| n.to_string_lossy().to_lowercase().ends_with("-gaps.geojson"))
                .unwrap_or(false)
        })
        .collect();
    files.sort(); // 让日志与测试可复现
    for p in files {
        let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_string()) else {
            continue;
        };
        // ⚠️ 在**小写化之后**再切后缀：直接按原串字节长度切，遇到某些 Unicode
        //    字符（小写化会改变字节长度）会切在字符中间 → panic。
        let lower = name.to_lowercase();
        let Some(stem_raw) = lower.strip_suffix("-gaps.geojson") else {
            continue;
        };
        let stem = sanitize_job(stem_raw);
        let Some(src) = gaps_source_image(&p) else {
            // 读不出 source_image 就没法算区块名。只有"确认是老命名"的那个
            // 才值得提示一句，否则 `output/` 里任何第三方 geojson 都会刷屏。
            if stem == LEGACY_JOB {
                notes.push(format!(
                    "老结果 {name} 里读不出 source_image，保持原文件名不动\
                     （请手动改名为 <影像名>-gaps.geojson）"
                ));
            }
            continue;
        };
        if src.trim().is_empty() {
            continue;
        }
        let want = job_id_for(Path::new(src.trim()));
        if stem == want {
            continue; // 已经是规范名
        }
        let target = job_gaps_path(base, &want);
        if target.exists() {
            notes.push(format!(
                "{OUTPUT_DIR}/{want}/{} 已存在，老结果 {name} 保持原样（不覆盖）",
                file_label(&target),
            ));
            if !adopted.iter().any(|(_, j)| j == &want) {
                adopted.push((stem, want));
            }
            continue;
        }
        if let Some(parent) = target.parent() {
            if let Err(e) = std::fs::create_dir_all(parent) {
                notes.push(format!("老结果 {name} 创建目标目录失败：{e}"));
                continue;
            }
        }
        match std::fs::rename(&p, &target) {
            Ok(()) => {
                notes.push(format!("老结果已按区块改名：{stem}-gaps → {want}-gaps"));
                if !adopted.iter().any(|(_, j)| j == &want) {
                    adopted.push((stem, want));
                }
            }
            Err(e) => notes.push(format!("老结果 {name} 改名失败（原文件未动）：{e}")),
        }
    }
    adopted
}

/// 只取文件名（日志用；拿不到时给个占位符，绝不 panic）
pub(crate) fn file_label(p: &Path) -> String {
    p.file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "（未知文件名）".to_string())
}

/// 磁盘上**唯一**那份区块结果对应的 job（`output/<job>-gaps.geojson` 的 `<job>`）。
///
/// 用途只有一个：迁移"改了一半"的现场 —— 老结果已经改名成 `<job>-gaps.geojson`、
/// 但高度图还在 `chm.tif`，且这次启动既没有老结果文件也没有配好的影像。
/// 此时 `<job>-gaps.geojson` 就是唯一能说明"这个 chm 属于谁"的线索。
///
/// 有多份（多区块）→ 返回 `None`：**不猜**。给 A 改名成 B 的 chm，
/// 就是"拿别人的树高算这张影像的高程"，比不改糟得多。
pub(crate) fn job_from_existing_results(out: &Path) -> Option<String> {
    let mut found: Option<String> = None;
    let entries = std::fs::read_dir(out).ok()?;
    let mut candidates: Vec<PathBuf> = Vec::new();
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_file() {
            candidates.push(p);
        } else if p.is_dir() {
            let skip = p
                .file_name()
                .map(|n| is_reserved_output_subdir(&n.to_string_lossy()))
                .unwrap_or(false);
            if skip {
                continue;
            }
            if let Ok(sub_entries) = std::fs::read_dir(&p) {
                for se in sub_entries.flatten() {
                    let sp = se.path();
                    if sp.is_file() {
                        candidates.push(sp);
                    }
                }
            }
        }
    }
    for p in candidates {
        let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_string()) else {
            continue;
        };
        let lower = name.to_lowercase();
        let Some(stem) = lower.strip_suffix("-gaps.geojson") else {
            continue;
        };
        // 老名字（`wgr17-desktop-gaps.geojson`）不是"已采纳"的证据，跳过
        if stem == LEGACY_JOB || stem.is_empty() {
            continue;
        }
        match &found {
            Some(prev) if prev != stem => return None, // 多区块 → 判不出来，不猜
            Some(_) => {}
            None => found = Some(stem.to_string()),
        }
    }
    found
}

/// 在**一个目录**里找名字含 `gaps` 的 geojson，按 mtime 取最新。
///
/// 为什么是"含 gaps + 按 mtime"而不是写死文件名：
/// 产物名由 job 决定（`<job>-gaps.geojson`），换一张影像、换一台机器跑，
/// 写死的名字就永远对不上 —— 实测症状是"检测明明成功了（1,762 个要素在磁盘上），
/// 界面却说没有空地"。按特征 + mtime 发现，才能做到"谁最新用谁"，且与 job 名解耦。
///
/// ⚠️ 这个函数**只作兜底**（见 `resolve_gaps`）：多区块下"最新"不等于"当前区块"，
///    拿它当主路径会让用户切回 block A 时看到 block B 的结果。
pub(crate) fn scan_gaps(dir: &Path) -> Option<PathBuf> {
    let mut best: Option<(std::time::SystemTime, PathBuf)> = None;
    let mut consider = |p: PathBuf| {
        if !p.is_file() {
            return;
        }
        let Some(name) = p.file_name().map(|n| n.to_string_lossy().to_lowercase()) else {
            return;
        };
        if !name.contains("gaps") || !name.ends_with(".geojson") {
            return;
        }
        let mtime = std::fs::metadata(&p)
            .and_then(|m| m.modified())
            .unwrap_or(std::time::UNIX_EPOCH);
        if best.as_ref().map(|(t, _)| mtime > *t).unwrap_or(true) {
            best = Some((mtime, p));
        }
    };
    for entry in std::fs::read_dir(dir).ok()? {
        let Ok(e) = entry else { continue };
        let p = e.path();
        if p.is_file() {
            consider(p);
        } else if p.is_dir() {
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
                        consider(sp);
                    }
                }
            }
        }
    }
    best.map(|(_, p)| p)
}

/// 在数据根下找最新的检测结果：先看 `output/`，再退回数据根本身。
///
/// 顺序是刻意的：`output/` 是本项目约定的产物目录，数据根下偶尔会有
/// 用户手动拷出来的结果（排障/交付时很常见），作为兜底。
pub(crate) fn resolve_gaps_in(data: &Path) -> Option<PathBuf> {
    for sub in ["output", ""] {
        let dir = if sub.is_empty() {
            data.to_path_buf()
        } else {
            data.join(sub)
        };
        if let Some(p) = scan_gaps(&dir) {
            return Some(p);
        }
    }
    None
}

/// 结果文件：**当前区块**的优先，找不到才退回"按 mtime 取最新"。
///
/// 顺序（顺序即正确性，改之前先读下面这段）：
///   1. `cfg.gaps`（用户手动指定过就尊重他）
///   2. `output/<job>-gaps.geojson`（**当前影像自己的结果**）
///   3. 兜底：按 mtime 扫 `*gaps*.geojson`（兼容升级前的老数据）
///
/// ⚠️ 第 2 步不能省、也不能提到第 3 步之后。多区块下"最新"≠"当前"：
///    用户切回 block A 时，block B 的结果（刚跑完，mtime 更新）会被第 3 步选中，
///    于是地图上显示 B 的空地、底图却是 A 的影像 —— 这是本功能最危险的失败形态
///    （数字自洽、没有报错，只有到现场才发现坑挖错地方）。
pub(crate) fn resolve_gaps(app: &tauri::AppHandle) -> Option<PathBuf> {
    let cfg = load_config();
    if let Some(p) = cfg.gaps {
        let pb = PathBuf::from(p);
        if pb.exists() {
            return Some(pb);
        }
    }
    let data = data_base(app);
    if let Some(img) = resolve_image(app) {
        // 名字分配不出来（同名影像用尽候选名）→ 不做第 2 步，走 mtime 兜底。
        // 这里是**只读查询**，宁可少一个"精确命中"，也不能 panic 或拿错名字。
        if let Ok(job) = job_id_for_output(&data, &img) {
            let p = job_gaps_path(&data, &job);
            if p.exists() {
                return Some(p);
            }
        }
    }
    resolve_gaps_in(&data)
}

