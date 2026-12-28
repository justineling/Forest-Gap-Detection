// ============================================================================
//  预检单元测试
//  ---------------------------------------------------------------------------
//  这些测试**不依赖仓库里的真实数据**（output/ 是 gitignore 的，换台机器就没有），
//  每个用例自己在 temp 下搭一套最小目录，测完删掉。
// ============================================================================
use super::*;
use crate::overviews::OverviewPlan;
use std::fs;

/// 造一个独立的临时工作目录（用 pid + 计数器避免并行冲突）
fn scratch(tag: &str) -> PathBuf {
    use std::sync::atomic::{AtomicUsize, Ordering};
    static N: AtomicUsize = AtomicUsize::new(0);
    let n = N.fetch_add(1, Ordering::SeqCst);
    let d = std::env::temp_dir().join(format!(
        "fgd-pf-{}-{}-{}",
        std::process::id(),
        tag,
        n
    ));
    let _ = fs::remove_dir_all(&d);
    fs::create_dir_all(&d).unwrap();
    d
}

fn touch(p: &Path, bytes: usize) {
    if let Some(dir) = p.parent() {
        fs::create_dir_all(dir).unwrap();
    }
    fs::write(p, vec![b'x'; bytes]).unwrap();
}

/// 造一个文件并**显式设定 mtime**（自 UNIX_EPOCH 起的秒数）。
///
/// 为什么不用 sleep 制造"谁更新"：文件系统的时间戳粒度与刷新时机并不保证
/// "先写 A 后写 B 就一定 B 更新"，mtime 相同会让"取最新"退化成"取任意一个"，
/// 测试就会偶发失败。显式设时间戳，测试才是确定性的。
fn touch_at(p: &Path, bytes: usize, unix_secs: u64) {
    touch(p, bytes);
    let f = fs::File::options().write(true).open(p).unwrap();
    f.set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(unix_secs))
        .unwrap();
}

fn item<'a>(r: &'a PreflightResult, key: &str) -> &'a PreflightItem {
    r.items.iter().find(|i| i.key == key).expect("缺少预检项")
}

// ---- 「生成高度图 / 林地边界」的预检（derive_core）----
//
// 这一组测试的价值：生成是**不可逆的覆盖操作**（会盖掉 output/chm.tif），
// 而且它比检测更容易"静默失败" —— 缺 DSM 时如果不拦，用户点下去会等一分钟
// 然后拿到一句 python 的 KeyError。所以每一项都要在点按钮之前就判掉。

#[test]
fn derive_requires_image() {
    let base = scratch("dv-noimg");
    let r = derive_core(&base, &serde_json::json!({ "input": "" }));
    assert!(!r.ok, "没选影像必须拦住");
    assert_eq!(item(&r, "input").status, "error");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn derive_requires_dsm() {
    // 只有影像、没有 dsm.tif —— 这是最容易发生的情形（用户只拷了影像）
    let base = scratch("dv-nodsm");
    touch(&base.join("ortho.tif"), 2_000_000);
    let r = derive_core(&base, &serde_json::json!({ "input": "ortho.tif" }));
    assert!(!r.ok, "缺 DSM 是硬错误：没有它算不出树高");
    let it = item(&r, "dsm");
    assert_eq!(it.status, "error");
    assert!(
        it.detail.contains("dsm.tif"),
        "要说清缺的是哪个文件名：{}",
        it.detail
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn derive_finds_inputs_next_to_image() {
    let base = scratch("dv-ok");
    let dir = base.join("BlockC");
    touch(&dir.join("ortho.tif"), 2_000_000);
    touch(&dir.join("dsm.tif"), 300_000);
    touch(&dir.join("segment.tif"), 100_000);
    touch(&dir.join("tree_info.json"), 5_000);

    let r = derive_core(
        &base,
        &serde_json::json!({ "input": dir.join("ortho.tif").to_string_lossy() }),
    );
    assert!(r.ok, "四个输入都在同目录，应该放行：{:?}", r.items.iter().map(|i| (&i.key, &i.status, &i.detail)).collect::<Vec<_>>());
    for k in ["input", "dsm", "segment", "tree_info", "out_dir"] {
        assert_eq!(item(&r, k).status, "ok", "{k} 应为 ok");
    }
    // resolved 必须给出绝对输出路径 —— 前端不做路径拼接
    assert!(r.resolved.get("out_chm").is_some(), "要给出 chm 输出路径");
    assert!(r.resolved.get("out_mask").is_some());
    let chm = r.resolved["out_chm"].as_str().unwrap();
    assert!(chm.ends_with("chm.tif"), "实际 {chm}");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn derive_missing_segment_is_warn_not_error() {
    // 分割图只影响"水面在 CHM 里是否置空"，不该拦住生成
    let base = scratch("dv-noseg");
    let dir = base.join("B");
    touch(&dir.join("ortho.tif"), 2_000_000);
    touch(&dir.join("dsm.tif"), 300_000);
    touch(&dir.join("tree_info.json"), 5_000);

    let r = derive_core(
        &base,
        &serde_json::json!({ "input": dir.join("ortho.tif").to_string_lossy() }),
    );
    assert!(r.ok, "缺分割图不该拦");
    assert_eq!(item(&r, "segment").status, "warn");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn derive_missing_tree_info_skips_mask_but_allows() {
    // 树心表缺失 → 只出 CHM。这要能放行，但必须说清"林地边界会被跳过"，
    // 否则用户会以为掩膜也生成了，检测时才发现没生效。
    let base = scratch("dv-notree");
    let dir = base.join("B");
    touch(&dir.join("ortho.tif"), 2_000_000);
    touch(&dir.join("dsm.tif"), 300_000);

    let r = derive_core(
        &base,
        &serde_json::json!({ "input": dir.join("ortho.tif").to_string_lossy() }),
    );
    assert!(r.ok, "缺树心表应放行（只出 CHM）");
    let it = item(&r, "tree_info");
    assert_eq!(it.status, "info");
    assert!(
        it.detail.contains("只生成高度图") && it.detail.contains("跳过"),
        "必须说清后果：{}",
        it.detail
    );
    assert!(
        r.resolved.get("tree_info").is_none(),
        "没有树心表就不该往 resolved 里塞空值"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn derive_warns_before_overwriting_existing_files() {
    // 已经算过 CHM 再点一次 —— 会覆盖。不是错误，但用户必须知道。
    let base = scratch("dv-ow");
    let dir = base.join("B");
    touch(&dir.join("ortho.tif"), 2_000_000);
    touch(&dir.join("dsm.tif"), 300_000);
    touch(&dir.join("tree_info.json"), 5_000);
    // 这张影像（ortho.tif）自己已经有一份高度图 → job = ortho
    touch(&job_chm_path(&base, "ortho"), 1_000);

    let r = derive_core(
        &base,
        &serde_json::json!({ "input": dir.join("ortho.tif").to_string_lossy() }),
    );
    assert!(r.ok, "覆盖不是错误");
    let it = item(&r, "overwrite");
    assert_eq!(it.status, "warn");
    assert!(it.detail.contains("chm.tif"), "{}", it.detail);
    assert!(
        it.detail.contains("重跑一次检测"),
        "要提醒：换了高度图后旧检测结果口径变了"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn derive_reports_output_dir_writable() {
    let base = scratch("dv-wr");
    let dir = base.join("B");
    touch(&dir.join("ortho.tif"), 2_000_000);
    touch(&dir.join("dsm.tif"), 300_000);
    touch(&dir.join("tree_info.json"), 5_000);

    let r = derive_core(
        &base,
        &serde_json::json!({ "input": dir.join("ortho.tif").to_string_lossy() }),
    );
    let it = item(&r, "out_dir");
    assert_eq!(it.status, "ok");
    assert!(
        !base.join("output").join(".fgd-derive-probe").exists(),
        "探针文件必须被删掉，不能留在用户目录里"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn missing_image_blocks_start() {
    let base = scratch("noimage");
    let r = preflight_core(&base, &serde_json::json!({ "input": "nope.tif" }));
    assert!(!r.ok, "缺影像时必须拦住");
    assert_eq!(item(&r, "image").status, "error");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn empty_input_blocks_start() {
    let base = scratch("empty");
    let r = preflight_core(&base, &serde_json::json!({}));
    assert!(!r.ok);
    assert_eq!(item(&r, "image").status, "error");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn relative_paths_are_absolutized() {
    let base = scratch("abs");
    touch(&base.join("drone data/WGR17-002.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({ "input": "drone data/WGR17-002.tif" }),
    );
    let resolved = r.resolved.get("input").unwrap().as_str().unwrap();
    assert!(Path::new(resolved).is_absolute(), "input 必须是绝对路径");
    assert!(resolved.ends_with("WGR17-002.tif"));
    fs::remove_dir_all(&base).ok();
}

#[test]
fn missing_chm_is_warn_not_error() {
    // chm 缺失会退化但不该拦（旧结构法兼容验证）
    let base = scratch("nochm");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif",
            "method": "structural",
            "chm_path": "output/chm.tif",
            "segment_path": "drone data/segment.tif",
            "forest_mask_path": "",
            "work_dir": "output/jobs"
        }),
    );
    assert!(r.ok, "只有 warn 时 ok 必须为 true");
    assert_eq!(item(&r, "chm_path").status, "warn");
    assert_eq!(item(&r, "segment_path").status, "warn");
}

#[test]
fn preflight_auto_build_derived_marks_dsm_backed_chm_and_mask_as_info() {
    let base = scratch("pf-autobuild");
    touch(&base.join("img.tif"), 2_000_000);
    touch(&base.join("dsm.tif"), 200_000);
    touch(&base.join("tree_info.json"), 1_000);
    touch(&base.join("segment.tif"), 200_000);

    // 旧结构法启用 auto_build_derived 且旁有 dsm.tif + tree_info.json → CHM 与掩膜不报 warn
    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif",
            "method": "structural",
            "auto_build_derived": true
        }),
    );
    assert!(r.ok);
    assert_eq!(item(&r, "chm_path").status, "info");
    assert_eq!(item(&r, "forest_mask").status, "info");
    assert!(!r.items.iter().any(|it| it.status == "warn"), "不应弹警告弹窗");

    // 用户明确反对（auto_build_derived: false）→ 恢复 warn
    let r_off = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif",
            "method": "structural",
            "auto_build_derived": false
        }),
    );
    assert_eq!(item(&r_off, "chm_path").status, "warn");
    assert_eq!(item(&r_off, "forest_mask").status, "warn");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn forest_mask_is_auto_discovered() {
    let base = scratch("mask");
    touch(&base.join("img.tif"), 2_000_000);
    touch(&base.join("output/forest-mask-50m-exg60.geojson"), 100);
    let r = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "method": "structural", "work_dir": "output/jobs" }),
    );
    assert_eq!(item(&r, "forest_mask").status, "ok");
    let resolved = r.resolved.get("forest_mask_path").unwrap().as_str().unwrap();
    assert!(
        resolved.ends_with("forest-mask-50m-exg60.geojson"),
        "自动发现的掩膜必须写回 resolved，否则未开发林会被算成可补种"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn missing_forest_mask_warns_about_extra_points() {
    let base = scratch("nomask");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "method": "structural", "work_dir": "output/jobs" }),
    );
    let it = item(&r, "forest_mask");
    assert_eq!(it.status, "warn");
    assert!(it.detail.contains("偏多"), "必须说清后果：{}", it.detail);
}

#[test]
fn work_dir_is_created_and_writable() {
    let base = scratch("work");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "work_dir": "output/jobs" }),
    );
    assert_eq!(item(&r, "work_dir").status, "ok");
    assert!(base.join("output/jobs").is_dir());
    // 探针文件必须被清掉，不能留在用户的输出目录里
    assert!(!base.join("output/jobs/.fgd-write-probe").exists());
    fs::remove_dir_all(&base).ok();
}

#[test]
fn bad_worker_count_blocks() {
    let base = scratch("workers");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif", "workers": 99, "target_density_per_ha": 150,
            "work_dir": "output/jobs"
        }),
    );
    assert!(!r.ok);
    assert_eq!(item(&r, "workers").status, "error");
}

#[test]
fn bad_density_blocks() {
    let base = scratch("density");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif", "workers": 4, "target_density_per_ha": 5,
            "work_dir": "output/jobs"
        }),
    );
    assert!(!r.ok);
    assert_eq!(item(&r, "density").status, "error");
}

#[test]
fn companion_chm_found_next_to_image() {
    // 用户选了别的目录的影像：chm 就在它旁边，必须自动关联
    let base = scratch("comp1");
    let block = base.join("BlockB");
    touch(&block.join("ortho.tif"), 2_000_000);
    touch(&block.join("chm.tif"), 300_000);

    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": block.join("ortho.tif").to_string_lossy(),
            "method": "structural",
            "work_dir": "output/jobs"
        }),
    );
    let it = item(&r, "chm_path");
    assert_eq!(it.status, "ok", "应当自动找到同目录的 chm.tif：{}", it.detail);
    assert!(it.detail.contains("自动关联"));
    let resolved = r.resolved.get("chm_path").unwrap().as_str().unwrap();
    assert!(resolved.ends_with("chm.tif"));
    fs::remove_dir_all(&base).ok();
}

#[test]
fn companion_segment_found_in_output_subdir() {
    let base = scratch("comp2");
    let block = base.join("BlockB");
    touch(&block.join("ortho.tif"), 2_000_000);
    touch(&block.join("output/segment.tif"), 300_000);

    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": block.join("ortho.tif").to_string_lossy(),
            "method": "structural",
            "work_dir": "output/jobs"
        }),
    );
    assert_eq!(
        item(&r, "segment_path").status,
        "ok",
        "影像目录下的 output/segment.tif 也要能找到"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn forest_mask_found_next_to_image() {
    let base = scratch("comp3");
    let block = base.join("BlockB");
    touch(&block.join("ortho.tif"), 2_000_000);
    touch(&block.join("forest-mask-50m-exg60.geojson"), 100);

    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": block.join("ortho.tif").to_string_lossy(),
            "method": "structural",
            "work_dir": "output/jobs"
        }),
    );
    assert_eq!(item(&r, "forest_mask").status, "ok");
    let resolved = r.resolved.get("forest_mask_path").unwrap().as_str().unwrap();
    assert!(resolved.contains("BlockB"), "掩膜应来自影像同目录：{resolved}");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn missing_companion_says_where_it_looked() {
    let base = scratch("comp4");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "method": "structural", "work_dir": "output/jobs" }),
    );
    let it = item(&r, "chm_path");
    assert_eq!(it.status, "warn");
    assert!(
        it.detail.contains("同目录") && it.detail.contains("chm.tif"),
        "告警要说清找过哪里、缺的是哪个文件名：{}",
        it.detail
    );
}

// ---- CHM 高度阈值（缺陷台账 P1-3，旧结构法兼容）----

/// 造一个「除了 CHM 阈值以外全都正常」的旧结构法参数集
fn chm_params(core: f64, veto: f64) -> serde_json::Value {
    serde_json::json!({
        "input": "img.tif",
        "method": "structural",
        "work_dir": "output/jobs",
        "workers": 4,
        "target_density_per_ha": 150,
        "elevation_core_chm": core,
        "elevation_veto_chm": veto
    })
}

#[test]
fn default_chm_is_ok_and_labeled() {
    let base = scratch("chm-def");
    touch(&base.join("img.tif"), 2_000_000);
    // 不传 CHM 参数 → 走 Stage 14 默认 5.2 / 1.2
    let r = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "method": "structural", "work_dir": "output/jobs" }),
    );
    let it = item(&r, "chm");
    assert_eq!(it.status, "ok", "默认阈值不该报错：{}", it.detail);
    assert!(it.detail.contains("成熟林"), "要标出档位名：{}", it.detail);
    assert!(it.detail.contains("5.2") && it.detail.contains("1.2"));
    assert!(!it.detail.contains("非 Stage 14"), "默认档不该带「非基线」提示");
}

#[test]
fn veto_above_core_blocks() {
    let base = scratch("chm-bad1");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(&base, &chm_params(3.0, 4.0));
    assert!(!r.ok, "否决线高于救援线必须拦住");
    let it = item(&r, "chm");
    assert_eq!(it.status, "error");
    assert!(it.detail.contains("低至少 0.5 m"), "原因要说清：{}", it.detail);
}

#[test]
fn chm_gap_too_small_blocks() {
    let base = scratch("chm-bad2");
    touch(&base.join("img.tif"), 2_000_000);
    // 间距 0.4 < 0.5
    let r = preflight_core(&base, &chm_params(3.0, 2.6));
    assert!(!r.ok);
    assert_eq!(item(&r, "chm").status, "error");
}

#[test]
fn veto_below_floor_blocks() {
    let base = scratch("chm-bad3");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(&base, &chm_params(5.2, 0.1));
    assert!(!r.ok);
    assert!(item(&r, "chm").detail.contains("0.2"));
}

#[test]
fn young_preset_is_info_not_error() {
    let base = scratch("chm-young");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(&base, &chm_params(2.2, 0.5));
    assert!(r.ok, "幼龄林档位合法，不该拦");
    let it = item(&r, "chm");
    assert_eq!(it.status, "info", "非默认档用 info 提醒，不用 warn");
    assert!(it.detail.contains("幼龄林"), "要标出档位名：{}", it.detail);
    assert!(
        it.detail.contains("不可与历史交付数字直接对比"),
        "必须提醒口径变了：{}",
        it.detail
    );
}

#[test]
fn custom_chm_is_labeled_custom() {
    let base = scratch("chm-custom");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(&base, &chm_params(4.0, 1.0));
    assert!(r.ok);
    let it = item(&r, "chm");
    assert_eq!(it.status, "info");
    assert!(it.detail.contains("自定义"), "不在三档里要标「自定义」：{}", it.detail);
}

#[test]
fn yolo26_default_preflight_requires_model_and_has_no_legacy_warnings() {
    let base = scratch("y26-pf");
    touch(&base.join("img.tif"), 2_000_000);

    // 1. 缺 best.onnx 时拦住
    let r_miss = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "work_dir": "output/jobs" }),
    );
    assert!(!r_miss.ok, "缺 YOLO26 模型必须拦住");
    assert_eq!(item(&r_miss, "yolo_model").status, "error");
    assert_eq!(r_miss.resolved.get("method").and_then(|v| v.as_str()), Some("yolo26"));

    // 2. 放上 best.onnx 后，即使无 chm / segment / forest-mask 也 0 warn 放行
    touch(&base.join("models/yolo26-palm/best.onnx"), 9_000_000);
    touch(&base.join("dsm.tif"), 500_000);
    let r_ok = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif",
            "work_dir": "output/jobs",
            "seedlings_geojson": {
                "type": "FeatureCollection",
                "features": [
                    { "type": "Feature", "properties": {}, "geometry": { "type": "Point", "coordinates": [111.2, 1.18] } },
                    { "type": "Feature", "properties": {}, "geometry": { "type": "Point", "coordinates": [111.201, 1.18] } }
                ]
            }
        }),
    );
    assert!(r_ok.ok, "有模型时默认 YOLO26 预检应直接通过");
    assert!(!r_ok.items.iter().any(|it| it.status == "warn"), "默认 YOLO26 不应报旧 CHM/掩膜告警");
    assert_eq!(item(&r_ok, "yolo_model").status, "ok");
    assert_eq!(item(&r_ok, "chm_path").status, "ok");
    assert!(item(&r_ok, "chm_path").detail.contains("dsm.tif"));
    assert_eq!(item(&r_ok, "forest_mask").status, "ok");
    assert_eq!(item(&r_ok, "seedlings").status, "ok");
    assert!(item(&r_ok, "seedlings").detail.contains("2 株"));
    assert_eq!(item(&r_ok, "safety_radius").status, "ok");

    // 3. 安全半径越界拦截
    let r_bad = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif",
            "work_dir": "output/jobs",
            "tree_safety_radius_m": 9.5
        }),
    );
    assert!(!r_bad.ok, "安全半径越界应拦住");
    assert_eq!(item(&r_bad, "safety_radius").status, "error");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn roi_geojson_counts_as_roi() {
    let base = scratch("roi");
    touch(&base.join("img.tif"), 2_000_000);
    let r = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif", "work_dir": "output/jobs",
            "roi_geojson": { "type": "Polygon", "coordinates": [] }
        }),
    );
    assert_eq!(item(&r, "roi").status, "ok");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn zones_listed_only_when_drawn() {
    let base = scratch("zones");
    touch(&base.join("img.tif"), 2_000_000);
    let drawn = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif", "method": "structural", "work_dir": "output/jobs",
            "zones_geojson": { "type": "FeatureCollection", "features": [
                { "type": "Feature", "properties": { "kind": "exclude" },
                  "geometry": { "type": "Polygon", "coordinates": [] } },
                { "type": "Feature", "properties": { "kind": "exclude" },
                  "geometry": { "type": "Polygon", "coordinates": [] } },
                { "type": "Feature", "properties": { "kind": "age", "age": "mature" },
                  "geometry": { "type": "Polygon", "coordinates": [] } },
                { "type": "Feature", "properties": { "kind": "age", "age": "young" },
                  "geometry": { "type": "Polygon", "coordinates": [] } }
            ] }
        }),
    );
    let it = item(&drawn, "zones");
    assert_eq!(it.status, "ok");
    assert!(it.detail.contains("2 个排除区"), "{}", it.detail);
    let it_age = item(&drawn, "zones_age");
    assert_eq!(it_age.status, "ok");
    assert!(it_age.detail.contains("2 个树大小分区"), "{}", it_age.detail);
    assert!(it_age.detail.contains("大树/空地 1") && it_age.detail.contains("小苗 1"), "{}", it_age.detail);
    let none = preflight_core(
        &base,
        &serde_json::json!({ "input": "img.tif", "work_dir": "output/jobs" }),
    );
    assert!(none.items.iter().all(|i| i.key != "zones" && i.key != "zones_age"), "没画分区不该多一行");
    let typed = preflight_core(
        &base,
        &serde_json::json!({
            "input": "img.tif", "work_dir": "output/jobs",
            "zones_geojson": { "type": "FeatureCollection", "features": [
                { "type": "Feature", "properties": { "kind": "exclude" },
                  "geometry": { "type": "Polygon", "coordinates": [] } },
                { "type": "Feature", "properties": { "kind": "exclude", "as": "road" },
                  "geometry": { "type": "Polygon", "coordinates": [] } },
                { "type": "Feature", "properties": { "kind": "exclude", "as": "water" },
                  "geometry": { "type": "Polygon", "coordinates": [] } }
            ] }
        }),
    );
    let it_typed = item(&typed, "zones");
    assert_eq!(it_typed.status, "ok");
    assert!(
        it_typed.detail.contains("3 个排除区")
            && it_typed.detail.contains("不种 1")
            && it_typed.detail.contains("道路 1")
            && it_typed.detail.contains("水体 1"),
        "{}",
        it_typed.detail
    );
    fs::remove_dir_all(&base).ok();
}

// ---- 结果文件发现（缺陷：界面说"没有空地"，其实检测成功了）----

#[test]
fn latest_gaps_wins_by_mtime() {
    // 两个名字都含 gaps：a 更旧、b 更新 → 必须选 b
    let base = scratch("gaps-new");
    touch_at(&base.join("output/a-gaps.geojson"), 16, 1_600_000_000);
    touch_at(&base.join("output/b-gaps.geojson"), 16, 1_700_000_000);
    let got = resolve_gaps_in(&base).expect("必须找到一个结果文件");
    assert_eq!(
        got.file_name().unwrap().to_string_lossy(),
        "b-gaps.geojson",
        "必须按 mtime 取最新的那个，否则用户会一直看到上一轮的结果"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn gaps_name_is_not_hardcoded() {
    // 产物名由前端 `job` 决定（wgr17-desktop-gaps.geojson）——
    // 以前写死 wgr17-final-gaps / wgr17-elev-gaps，换 job 名就永远读不到
    let base = scratch("gaps-name");
    touch_at(&base.join("output/wgr17-desktop-gaps.geojson"), 16, 1_700_000_000);
    let got = resolve_gaps_in(&base).expect("不能只认写死的文件名");
    assert!(got.to_string_lossy().contains("wgr17-desktop-gaps"));
    fs::remove_dir_all(&base).ok();
}

#[test]
fn gaps_ignores_unrelated_geojson() {
    // `forest-mask-*.geojson` 名字里没有 gaps，绝不能当成检测结果
    let base = scratch("gaps-unrelated");
    touch_at(&base.join("output/forest-mask-50m-exg60.geojson"), 16, 1_700_000_000);
    touch_at(&base.join("output/ab-w1.geojson"), 16, 1_700_000_001);
    assert!(
        resolve_gaps_in(&base).is_none(),
        "非结果文件必须被忽略，否则会把掩膜当成空地展示"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn no_gaps_file_returns_none() {
    let base = scratch("gaps-none");
    fs::create_dir_all(base.join("output")).unwrap();
    assert!(resolve_gaps_in(&base).is_none());
    // output/ 不存在时也不能 panic（首次使用就是这种状态）
    let empty = scratch("gaps-noout");
    assert!(resolve_gaps_in(&empty).is_none());
    fs::remove_dir_all(&base).ok();
    fs::remove_dir_all(&empty).ok();
}

#[test]
fn gaps_falls_back_to_data_root() {
    // output/ 里没有、但数据根下有一份（用户手动拷出来排障的常见形态）
    let base = scratch("gaps-root");
    fs::create_dir_all(base.join("output")).unwrap();
    touch_at(&base.join("manual-gaps.geojson"), 16, 1_700_000_000);
    let got = resolve_gaps_in(&base).expect("数据根下的结果也要认");
    assert_eq!(got.file_name().unwrap().to_string_lossy(), "manual-gaps.geojson");
    fs::remove_dir_all(&base).ok();
}

// ---- 区块（job）标识 ----
//
// 这组测试守的是用户的核心诉求："检测完 block A 再检测 block B，
// 不能清空 A 的数据，切回 A 还能看到 A 的结果"。
// 以前 `job` 在前端写死成 `wgr17-desktop`，所有影像的结果都写到同一个文件 ——
// 跑完 B，A 的结果就没了（且没有任何提示）。

/// 造一个"结果文件"：结构对齐 `process_image.py` 的产物（只要能被
/// `gaps_source_image` / `gaps_source_path` 读出来即可）。
///
/// 为什么带 `inputs_snapshot.image.path`：真实结果里有这个字段，
/// 而它才是"这是哪一张影像"的**强**判据（文件名可能撞车）。
fn gaps_file(p: &Path, image: &Path, unix_secs: u64) {
    if let Some(d) = p.parent() {
        fs::create_dir_all(d).unwrap();
    }
    let name = image
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    let abs = image.to_string_lossy().replace('\\', "\\\\");
    let body = format!(
        "{{\"type\":\"FeatureCollection\",\"schema_version\":\"0.4\",\
         \"source_image\":\"{name}\",\
         \"inputs_snapshot\":{{\"image\":{{\"path\":\"{abs}\",\"mtime\":0,\"size\":0}}}},\
         \"features\":[]}}"
    );
    fs::write(p, body).unwrap();
    let f = fs::File::options().write(true).open(p).unwrap();
    f.set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(unix_secs))
        .unwrap();
}

#[test]
fn job_id_from_typical_image_name() {
    // 最常见形态：`WGR17-002.tif` → `wgr17-002`（大写转小写，`-` 保留）
    assert_eq!(job_id_for(Path::new("drone data/WGR17-002.tif")), "wgr17-002");
    assert_eq!(job_id_for(Path::new("D:/A/Block_A.1.tif")), "block_a.1");
    // 只看文件名 stem，不看目录 —— 换个盘放不该让缓存与结果全失效
    assert_eq!(job_id_for(Path::new("E:/别的目录/ortho.tif")), "ortho");
}

#[test]
fn job_id_replaces_unsafe_chars() {
    // 空格 / 中文 / 括号 / 连续分隔符 → 折叠成单个 `-`，并去掉首尾 `-`
    assert_eq!(job_id_for(Path::new("Block A.tif")), "block-a");
    assert_eq!(job_id_for(Path::new("WGR 17 (最终).tif")), "wgr-17");
    assert_eq!(job_id_for(Path::new("a__b  c.tif")), "a__b-c");
    assert_eq!(job_id_for(Path::new("  x  .tif")), "x");
}

#[test]
fn job_id_falls_back_to_block() {
    // 全是非法字符（例如纯中文名）→ 兜底 `block`，不能返回空串
    // （空串会拼出 `output/-gaps.geojson`，所有影像又共用一个文件）
    assert_eq!(job_id_for(Path::new("中文名.tif")), "block");
    assert_eq!(job_id_for(Path::new("---.tif")), "block");
    assert_eq!(job_id_for(Path::new("")), "block");
}

#[test]
fn job_id_truncates_long_names() {
    let long = format!("{}.tif", "a".repeat(120));
    let job = job_id_for(Path::new(&long));
    assert_eq!(job.chars().count(), JOB_MAX_LEN, "必须截断，否则会超 Windows 路径长度");
    assert!(!job.ends_with('-'), "截断后不能留下尾部 `-`");
}

#[test]
fn job_id_appends_suffix_when_name_taken_by_another_image() {
    // 两张不同目录的影像同名（都是 ortho.tif）→ 第二个必须换名字，
    // 否则 B 的结果会覆盖 A 的（这正是用户报的那个问题）
    let base = scratch("job-clash");
    let a = base.join("A/ortho.tif");
    let b = base.join("B/ortho.tif");
    touch(&a, 1_000);
    touch(&b, 1_000);

    // A 先跑：没有任何结果文件 → 用 `ortho`
    assert_eq!(job_id_for_output(&base, &a).unwrap(), "ortho");
    gaps_file(&job_gaps_path(&base, "ortho"), &a, 1_700_000_000);

    // B 再跑：`ortho-gaps.geojson` 里记的是 **A/ortho.tif**（不是 B）→ 加后缀
    assert_eq!(job_id_for_output(&base, &b).unwrap(), "ortho-2");
    // 关键：不能返回 `ortho`（那会覆盖 A 的结果）
    assert_ne!(job_id_for_output(&base, &b).unwrap(), "ortho");
}

#[test]
fn job_id_reuses_name_when_result_is_own() {
    // 同一张影像再跑一次 → **必须**复用同一个名字，否则每次检测都多一个文件
    let base = scratch("job-same");
    let img = base.join("block/A.tif");
    touch(&img, 1_000);
    gaps_file(&job_gaps_path(&base, "a"), &img, 1_700_000_000);
    assert_eq!(job_id_for_output(&base, &img).unwrap(), "a");
}

#[test]
fn job_id_falls_back_to_name_when_snapshot_missing() {
    // 老结果没有 `inputs_snapshot` → 只能按文件名判；同名就算自己的
    // （保守方向相反：这里"当作自己的"是必要的，否则每次升级都会多一个 `-2`）
    let base = scratch("job-nosnap");
    let img = base.join("A.tif");
    touch(&img, 1_000);
    let p = job_gaps_path(&base, "a");
    if let Some(d) = p.parent() {
        fs::create_dir_all(d).unwrap();
    }
    fs::write(
        &p,
        b"{\"type\":\"FeatureCollection\",\"source_image\":\"A.tif\",\"features\":[]}",
    )
    .unwrap();
    assert_eq!(job_id_for_output(&base, &img).unwrap(), "a");
}

#[test]
fn job_id_unreadable_result_counts_as_conflict() {
    // 结果文件损坏 / 不是我们的格式 → 读不出 source_image → 当冲突（保守方向：
    // 宁可多起一个名字，也不要把别人的结果当成自己的覆盖掉）
    let base = scratch("job-broken");
    let img = base.join("A.tif");
    touch(&img, 1_000);
    let p = job_gaps_path(&base, "a");
    if let Some(d) = p.parent() {
        fs::create_dir_all(d).unwrap();
    }
    fs::write(&p, b"{not json at all").unwrap();
    assert_eq!(job_id_for_output(&base, &img).unwrap(), "a-2");
}

#[test]
fn resolve_gaps_narrows_to_current_job_not_newest() {
    // ★ 这是本功能最危险的失败形态：按 mtime 取最新，会把**另一个区块**的结果
    //   画在当前区块的影像上（数字自洽、没有报错，只有到现场才发现坑挖错地方）。
    let base = scratch("gaps-job");
    let a = base.join("A.tif");
    let b = base.join("B.tif");
    touch(&a, 1_000);
    touch(&b, 1_000);
    gaps_file(&base.join("output/a-gaps.geojson"), &a, 1_600_000_000);
    gaps_file(&base.join("output/b-gaps.geojson"), &b, 1_700_000_000);

    // 当前影像是 A → 必须拿到 a-gaps.geojson
    let job = job_id_for_output(&base, &a).unwrap();
    assert_eq!(job, "a");
    let got = job_gaps_path(&base, &job);
    assert_eq!(got.file_name().unwrap().to_string_lossy(), "a-gaps.geojson");

    // 反证：只按 mtime 的旧逻辑会选 b（更新）→ 所以它不能当主路径
    let newest = resolve_gaps_in(&base).expect("按 mtime 也找得到");
    assert_eq!(newest.file_name().unwrap().to_string_lossy(), "b-gaps.geojson");
}

#[test]
fn job_gaps_path_is_none_before_first_run() {
    // 新影像还没跑过 → 不能"借"别人的结果文件
    let base = scratch("gaps-none-job");
    let img = base.join("C.tif");
    let other = base.join("A.tif");
    touch(&img, 1_000);
    touch(&other, 1_000);
    gaps_file(&base.join("output/a-gaps.geojson"), &other, 1_700_000_000);
    let job = job_id_for_output(&base, &img).unwrap();
    assert_eq!(job, "c");
    assert!(!job_gaps_path(&base, &job).exists());
}

#[test]
fn same_name_images_are_told_apart_by_snapshot_path() {
    // ★ 最容易漏的形态：两张影像**文件名相同**（只有目录不同）。
    //   只比 `source_image`（文件名）是判不出来的 —— 两边都叫 `WGR17-002.tif`，
    //   于是 B 的影像上会画出 A 的空地：不报错、数字自洽，最危险的那种错。
    //   判据的第一优先必须是 `inputs_snapshot.image.path`（完整路径）。
    //
    //   Python 侧（scripts/tile_server.py 的 `gaps_belongs_to`）用同一套判据，
    //   对应用例见 scripts/test_block_jobs.py 的 B 段。
    let base = scratch("job-samename");
    let a = base.join("区块A/WGR17-002.tif");
    let b = base.join("区块B/WGR17-002.tif");
    touch(&a, 1_000);
    touch(&b, 2_000);

    // 同名 → 都算出同一个 job（所以必须靠归属校验分开）
    assert_eq!(job_id_for(&a), "wgr17-002");
    assert_eq!(job_id_for(&b), "wgr17-002");

    // A 先跑：`wgr17-002-gaps.geojson` 属于 A
    assert_eq!(job_id_for_output(&base, &a).unwrap(), "wgr17-002");
    gaps_file(&job_gaps_path(&base, "wgr17-002"), &a, 1_700_000_000);
    assert!(gaps_belongs_to(&job_gaps_path(&base, "wgr17-002"), &a));
    assert!(
        !gaps_belongs_to(&job_gaps_path(&base, "wgr17-002"), &b),
        "★ 同名但不同文件：A 的结果不能算作 B 的"
    );

    // B 再跑：必须换名字，否则覆盖 A
    assert_eq!(job_id_for_output(&base, &b).unwrap(), "wgr17-002-2");
    gaps_file(&job_gaps_path(&base, "wgr17-002-2"), &b, 1_700_000_100);

    // 两边都要能找回自己那份（不会因为 A 的文件更新就串台）
    assert_eq!(job_id_for_output(&base, &a).unwrap(), "wgr17-002");
    assert_eq!(job_id_for_output(&base, &b).unwrap(), "wgr17-002-2");
    assert!(gaps_belongs_to(&job_gaps_path(&base, "wgr17-002-2"), &b));
    assert!(!gaps_belongs_to(&job_gaps_path(&base, "wgr17-002-2"), &a));
    fs::remove_dir_all(&base).ok();
}

#[test]
fn forest_mask_prefers_current_block() {
    // 拿 A 的掩膜去剔 B 的未开发林，会把 B 里合法的空地整片判掉，
    // 而且界面上完全看不出来 —— 所以必须优先用本区块自己的那份
    let base = scratch("mask-job");
    let dir = base.join("output");
    touch_at(&dir.join("forest-mask.geojson"), 16, 1_600_000_000);
    touch_at(&dir.join("b-forest-mask.geojson"), 16, 1_500_000_000);
    let got = scan_forest_mask(&dir, Some("b")).expect("要找到掩膜");
    assert_eq!(got.file_name().unwrap().to_string_lossy(), "b-forest-mask.geojson");
    // 没有本区块的 → 退回老名字（升级前的单区块产物）
    let legacy = scan_forest_mask(&dir, Some("c")).expect("老名字仍要认");
    assert_eq!(legacy.file_name().unwrap().to_string_lossy(), "forest-mask.geojson");
}

// ---- 目录布局迁移（jobs → caches、老结果按区块改名）----
//
// 这组测试的第一诉求是**不丢数据**：迁移只允许 rename，不允许删除。
// 所以每个用例都数一遍"迁移前后文件数不变"。

fn count_files(dir: &Path) -> usize {
    let mut n = 0;
    if let Ok(rd) = fs::read_dir(dir) {
        for e in rd.flatten() {
            let p = e.path();
            if p.is_dir() {
                n += count_files(&p);
            } else {
                n += 1;
            }
        }
    }
    n
}

#[test]
fn migration_renames_jobs_to_caches() {
    let base = scratch("mig-rename");
    touch(&base.join("output/jobs/keep/tiles/1.json"), 16);
    touch(&base.join("output/wgr17-desktop-gaps.geojson"), 16);
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base);

    assert!(base.join("output/keep/caches/tiles/1.json").is_file(), "缓存必须搬到 output/<job>/caches/");
    assert!(!base.join("output/jobs").exists(), "旧目录不该留下");
    assert_eq!(count_files(&base.join("output")), before, "文件一个都不能少");
    assert!(
        notes.iter().any(|n| n.contains("缓存目录已改名")),
        "要记日志：{notes:?}"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_merges_orphan_cache_dirs_when_both_exist() {
    // 两个都在（用户手动拷过一份 / 半路升级）→ **按区块合并**：
    // `caches/` 里没有的子目录搬过去，并最终归入 `output/<job>/caches/`，同名的两边都留着。
    let base = scratch("mig-both");
    touch(&base.join("output/jobs/x/tiles/1.json"), 16);
    touch(&base.join("output/caches/y/tiles/2.json"), 16);
    // 同名冲突：两边都有 z，内容不同 —— 一个字节都不能动
    touch(&base.join("output/jobs/z/tiles/old.json"), 16);
    touch(&base.join("output/caches/z/tiles/new.json"), 32);
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base);

    assert!(
        base.join("output/x/caches/tiles/1.json").is_file(),
        "★ 孤儿缓存要合并并归入 output/<job>/caches/（否则那个区块会全量重算）"
    );
    assert!(base.join("output/y/caches/tiles/2.json").is_file(), "原有内容不能动");
    assert!(
        base.join("output/z/caches/tiles/new.json").is_file(),
        "★ 同名区块：新目录里的那份必须原样保留"
    );
    assert!(
        base.join("output/jobs/z/tiles/old.json").is_file(),
        "★ 同名区块：旧目录里的那份也**不许删**（我们不替用户做选择）"
    );
    assert_eq!(count_files(&base.join("output")), before, "★ 合并绝不能删文件");
    assert!(
        notes.iter().any(|n| n.contains("缓存目录已合并")),
        "要记日志：{notes:?}"
    );
    assert!(
        notes.iter().any(|n| n.contains("都有")),
        "同名冲突要单独提示：{notes:?}"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_adopts_arbitrary_legacy_result_name() {
    let base = scratch("mig-anyname");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    gaps_file(
        &base.join("output/wgr17-final-gaps.geojson"),
        &img,
        1_700_000_000,
    );
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base);

    assert!(
        base.join("output/wgr17-002/wgr17-002-gaps.geojson").is_file(),
        "★ 任意老名字都要能按内容采纳并归入独立子目录"
    );
    assert!(!base.join("output/wgr17-final-gaps.geojson").exists());
    assert_eq!(count_files(&base.join("output")), before);
    assert!(
        notes.iter().any(|n| n.contains("老结果已按区块改名")),
        "{notes:?}"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_adopts_legacy_result_and_companions() {
    let base = scratch("mig-adopt");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    gaps_file(
        &base.join("output/wgr17-desktop-gaps.geojson"),
        &img,
        1_700_000_000,
    );
    touch(&base.join("output/chm.tif"), 64);
    touch(&base.join("output/forest-mask-50m.geojson"), 32);
    touch(&base.join("output/caches/wgr17-desktop/tiles/1.json"), 16);
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base);

    let jdir = base.join("output/wgr17-002");
    assert!(jdir.join("wgr17-002-gaps.geojson").is_file(), "老结果要按区块改名并归入子目录");
    assert!(!base.join("output/wgr17-desktop-gaps.geojson").exists(), "老名字不该留下（否则会有两份）");
    assert!(jdir.join("wgr17-002-chm.tif").is_file(), "高度图要跟着改名并归入子目录");
    assert!(jdir.join("wgr17-002-forest-mask-50m.geojson").is_file(), "掩膜要跟着改名并归入子目录");
    assert!(
        jdir.join("caches/tiles/1.json").is_file(),
        "瓦片缓存要跟着归入子目录（否则切区块后全量重算）"
    );
    assert_eq!(count_files(&base.join("output")), before, "★ 迁移绝不能删文件");
    assert_eq!(
        gaps_source_image(&jdir.join("wgr17-002-gaps.geojson")).as_deref(),
        Some("WGR17-002.tif")
    );
    assert!(
        notes.iter().any(|n| n.contains("老结果已按区块改名")),
        "要记日志：{notes:?}"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_never_overwrites_existing_job_result() {
    // 新结果已经存在（无论已在子目录或还是老平铺形态）→ 老结果**保持原样**，不覆盖
    let base = scratch("mig-noclobber");
    let img = base.join("WGR17-002.tif");
    touch(&img, 2_000_000);
    gaps_file(&base.join("output/wgr17-002-gaps.geojson"), &img, 1_700_000_000);
    gaps_file(
        &base.join("output/wgr17-desktop-gaps.geojson"),
        &img,
        1_600_000_000,
    );
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base);

    assert!(base.join("output/wgr17-002/wgr17-002-gaps.geojson").is_file());
    assert!(
        base.join("output/wgr17-desktop-gaps.geojson").is_file(),
        "老结果必须原样保留（绝不覆盖/删除用户数据）"
    );
    assert_eq!(count_files(&base.join("output")), before);
    assert!(notes.iter().any(|n| n.contains("保持原样")), "{notes:?}");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_is_idempotent() {
    let base = scratch("mig-idem");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    gaps_file(
        &base.join("output/wgr17-desktop-gaps.geojson"),
        &img,
        1_700_000_000,
    );
    touch(&base.join("output/chm.tif"), 64);
    touch(&base.join("output/jobs/wgr17-desktop/tiles/1.json"), 16);

    let first = migrate_output_layout(&base);
    assert!(
        !first.is_empty(),
        "★ 第一次必须真的做了迁移（空 Vec 说明这个用例什么都没测到）"
    );
    assert!(
        first.iter().any(|n| n.contains("老结果已按区块改名")),
        "第一次要采纳老结果：{first:?}"
    );
    let after_first = count_files(&base.join("output"));

    let second = migrate_output_layout(&base);
    assert!(second.is_empty(), "★ 第二次必须什么都不做：{second:?}");
    assert_eq!(
        count_files(&base.join("output")),
        after_first,
        "第二次不能再动文件"
    );
    assert!(base.join("output/wgr17-002/wgr17-002-gaps.geojson").is_file(), "结果仍在");
    assert!(base.join("output/wgr17-002/wgr17-002-chm.tif").is_file(), "高度图仍在");
    assert!(
        base.join("output/wgr17-002/caches/tiles/1.json").is_file(),
        "瓦片缓存仍在（且已归入独立子目录）"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_renames_chm_even_without_legacy_result() {
    let base = scratch("mig-chm-only");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    touch(&base.join("output/chm.tif"), 64);
    touch(&base.join("output/forest-mask-50m.geojson"), 32);
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout_with_hint(&base, Some(&img));

    let jdir = base.join("output/wgr17-002");
    assert!(
        jdir.join("wgr17-002-chm.tif").is_file(),
        "★ 没有老结果也必须把高度图改到区块子目录下：{notes:?}"
    );
    assert!(!base.join("output/chm.tif").exists(), "旧名字不该留下（否则下次还会被当成通用图）");
    assert!(
        jdir.join("wgr17-002-forest-mask-50m.geojson").is_file(),
        "掩膜同理"
    );
    assert_eq!(count_files(&base.join("output")), before, "★ 迁移只许 rename，不许删文件");
    assert!(
        notes.iter().any(|n| n.contains("高度图已按区块改名")),
        "要记日志：{notes:?}"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_completes_half_done_migration() {
    let base = scratch("mig-half");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    gaps_file(&base.join("output/wgr17-002-gaps.geojson"), &img, 1_700_000_000);
    touch(&base.join("output/chm.tif"), 64);
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base); // 注意：不给 hint

    assert!(
        base.join("output/wgr17-002/wgr17-002-chm.tif").is_file(),
        "★ 改了一半的现场再跑一次必须能补上并归入子目录：{notes:?}"
    );
    assert_eq!(count_files(&base.join("output")), before, "★ 只许 rename");

    let r = preflight_core(&base, &serde_json::json!({ "input": img.to_string_lossy() }));
    let chm = item(&r, "chm_path");
    assert_eq!(chm.status, "ok", "★ 预检必须拿到高度图：{} / {} / {}", chm.status, chm.path, chm.detail);
    assert!(
        chm.path.ends_with("wgr17-002-chm.tif"),
        "拿到的应是本区块那张：{}",
        chm.path
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migrated_chm_is_found_by_preflight_without_legacy_result() {
    let base = scratch("mig-chm-orphan");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    touch(&base.join("output/chm.tif"), 64);

    let _ = migrate_output_layout_with_hint(&base, Some(&img));
    assert!(base.join("output/wgr17-002/wgr17-002-chm.tif").is_file());

    assert_eq!(
        job_id_for_output(&base, &img).unwrap(),
        "wgr17-002",
        "★ 迁移后区块名必须保持一致，否则按名字找不到刚迁好的高度图"
    );
    let r = preflight_core(&base, &serde_json::json!({ "input": img.to_string_lossy() }));
    let chm = item(&r, "chm_path");
    assert_eq!(chm.status, "ok", "★ 预检必须拿到迁移后的高度图：{} / {} / {}", chm.status, chm.path, chm.detail);
    assert!(
        chm.path.ends_with("wgr17-002-chm.tif"),
        "拿到的应是本区块那张：{}",
        chm.path
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_moves_flat_job_artifacts_into_subdirs() {
    let base = scratch("mig-flat-subdirs");
    let img = base.join("WGR17-002.tif");
    touch(&img, 2_000_000);
    let out = base.join("output");
    gaps_file(&out.join("wgr17-002-gaps.geojson"), &img, 1_700_000_000);
    touch(&out.join("wgr17-002-chm.tif"), 64);
    touch(&out.join("wgr17-002-chm.json"), 16);
    touch(&out.join("wgr17-002-checkin.json"), 16);
    touch(&out.join("wgr17-002-forest-mask-50m.geojson"), 32);
    touch(&out.join("caches/wgr17-002/tiles/0.json"), 16);
    touch(&out.join("desktop-export/wgr17-002/00.md"), 16);
    let before = count_files(&out);

    let notes = migrate_output_layout(&base);

    assert!(!notes.is_empty());
    let jdir = out.join("wgr17-002");
    assert!(jdir.join("wgr17-002-gaps.geojson").is_file());
    assert!(jdir.join("wgr17-002-chm.tif").is_file());
    assert!(jdir.join("wgr17-002-chm.json").is_file());
    assert!(jdir.join("wgr17-002-checkin.json").is_file());
    assert!(jdir.join("wgr17-002-forest-mask-50m.geojson").is_file());
    assert!(jdir.join("caches/tiles/0.json").is_file());
    assert!(jdir.join("export/00.md").is_file());
    assert!(!out.join("caches").exists(), "空 caches 目录应清理");
    assert!(!out.join("desktop-export").exists(), "空 desktop-export 目录应清理");
    assert_eq!(count_files(&out), before, "迁移绝不能删文件");
    assert!(migrate_output_layout(&base).is_empty(), "再次执行必须幂等");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn reserved_output_subdirs_are_ignored_in_discovery() {
    let base = scratch("reserved-subdirs");
    let img = base.join("WGR17-002.tif");
    touch(&img, 2_000_000);
    let out = base.join("output");
    gaps_file(&out.join("_baseline/wgr17-final-gaps.geojson"), &img, 1_900_000_000);
    gaps_file(&out.join(".tile-cache/tmp-gaps.geojson"), &img, 1_950_000_000);
    gaps_file(&out.join("change-compare/t1-gaps.geojson"), &img, 1_960_000_000);

    assert!(scan_gaps(&out).is_none(), "系统保留子目录不能被 scan_gaps 扫成结果");
    assert!(job_from_existing_results(&out).is_none(), "系统保留子目录不能参与唯一区块推断");
    assert!(migrate_output_layout(&base).is_empty(), "系统保留子目录不应被迁移");
    fs::remove_dir_all(&base).ok();
}

// ---- 槽位占用：跑过检测的区块名不能被同名影像"重新分配"（P1）----
//
// 冲突消解原本只看 `<job>-gaps.geojson`，而瓦片缓存里**没有任何影像元数据**。
// 实测路径：A/B 同名影像 → 先跑 B 拿到 `wgr17-002`（于是有 `caches/wgr17-002/`）
// → 用户删掉 `output/wgr17-002-gaps.geojson` → 选 A → 槽位被判空出 →
// A 也拿到 `wgr17-002` → **A 挂上了 B 的高度图**（树高整体偏移、不报错）。

#[test]
fn job_slot_with_detection_evidence_is_not_reused() {
    let a = "区块A/WGR17-002.tif";
    let b = "区块B/WGR17-002.tif";

    // ① 结果文件被删，但高度图与瓦片缓存都还在（B 跑过检测的真实现场）
    let base = scratch("job-slot-cache");
    let img_a = base.join(a);
    touch(&img_a, 1_000);
    touch(&base.join(b), 2_000);
    touch(&job_chm_path(&base, "wgr17-002"), 64);
    fs::create_dir_all(job_cache_dir(&base, "wgr17-002").join("tiles")).unwrap();
    assert_eq!(
        job_id_for_output(&base, &img_a).unwrap(),
        "wgr17-002-2",
        "★ 结果文件被删也不许重新分配：那个区块名上跑过检测"
    );
    fs::remove_dir_all(&base).ok();

    // ② 只有缓存目录（连高度图都没有）→ 同样算占用
    let base = scratch("job-slot-cache-only");
    let img_a = base.join(a);
    touch(&img_a, 1_000);
    touch(&base.join(b), 2_000);
    fs::create_dir_all(job_cache_dir(&base, "wgr17-002")).unwrap();
    assert_eq!(
        job_id_for_output(&base, &img_a).unwrap(),
        "wgr17-002-2",
        "★ 只有缓存目录 → 也不能复用"
    );
    fs::remove_dir_all(&base).ok();

    // ③ 结果文件属于自己时**必须**复用（否则每次检测都多一个文件、缓存全废）
    let base = scratch("job-slot-own");
    let img_a = base.join(a);
    touch(&img_a, 1_000);
    gaps_file(&job_gaps_path(&base, "wgr17-002"), &img_a, 1_700_000_000);
    touch(&job_chm_path(&base, "wgr17-002"), 64);
    fs::create_dir_all(job_cache_dir(&base, "wgr17-002")).unwrap();
    assert_eq!(
        job_id_for_output(&base, &img_a).unwrap(),
        "wgr17-002",
        "★ 结果文件属于自己 → 名字就是它的（缓存与高度图都在也不该改名）"
    );
    fs::remove_dir_all(&base).ok();

    // ④ 只有高度图、没有任何检测痕迹 → **算空着**。
    let base = scratch("job-slot-chm-only");
    let img_a = base.join(a);
    touch(&img_a, 1_000);
    touch(&base.join(b), 2_000);
    touch(&job_chm_path(&base, "wgr17-002"), 64);
    assert_eq!(
        job_id_for_output(&base, &img_a).unwrap(),
        "wgr17-002",
        "只有高度图（没跑过检测）→ 算空着，否则生成高度图后永远找不到它"
    );
    fs::remove_dir_all(&base).ok();

    // ⑤ 中途取消续跑（没有结果文件，但缓存与 CHM 都属于**同一张影像**）→ **必须复用**，
    //    不能把同一张影像逼成 -2（否则预检提示缺高度图/林地边界，且丢掉已算瓦片）。
    let base = scratch("job-slot-resume-own");
    let img_a = base.join(a);
    touch(&img_a, 1_000);
    touch(&base.join(b), 2_000);
    let chm = job_chm_path(&base, "wgr17-002");
    touch(&chm, 64);
    chm_meta(&chm, &img_a);
    let cache = job_cache_dir(&base, "wgr17-002");
    fs::create_dir_all(cache.join("tiles")).unwrap();
    fs::write(
        cache.join("cache-owner.json"),
        serde_json::json!({
            "schema": "fgd-cache/1",
            "source_image": "WGR17-002.tif",
            "image_path": img_a.to_string_lossy()
        })
        .to_string(),
    )
    .unwrap();
    assert_eq!(
        job_id_for_output(&base, &img_a).unwrap(),
        "wgr17-002",
        "★ 同一张影像中途取消后重跑 → 仍分配原区块名并沿用缓存与 CHM"
    );
    assert_eq!(
        job_id_for_output(&base, &base.join(b)).unwrap(),
        "wgr17-002-2",
        "★ 另一张同名影像 B 仍必须避开，不得占用 A 的中断缓存"
    );
    fs::remove_dir_all(&base).ok();

    // ⑥ 即使没有 cache-owner.json（升级前中断的缓存），只要 CHM 元数据明确指向自己 → 也允许续跑
    let base = scratch("job-slot-resume-legacy-chm-owner");
    let img_a = base.join(a);
    touch(&img_a, 1_000);
    let chm = job_chm_path(&base, "wgr17-002");
    touch(&chm, 64);
    chm_meta(&chm, &img_a);
    fs::create_dir_all(job_cache_dir(&base, "wgr17-002").join("tiles")).unwrap();
    assert_eq!(
        job_id_for_output(&base, &img_a).unwrap(),
        "wgr17-002",
        "★ 旧版中断缓存 + 己方 CHM 元数据 → 续跑不断点重算"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn job_id_errors_when_all_slots_taken() {
    // 用尽 99 个候选名时必须**报错**，不能再兜底返回 `{base}-100`：
    // 那个名字 (a) 没做过归属校验，(b) Python 侧只扫到 `-99`
    //（`scripts/tile_server.py` 的 JOB_MAX_TRIES），于是第 100、101 张同名影像
    // 会拿到同一个名字互相覆盖，而界面永远读不到那份结果 ——
    // "检测成功了但没有空地"，正是本项目最贵的一类 bug。
    let base = scratch("job-exhaust");
    let img = base.join("A.tif");
    touch(&img, 1_000);
    for n in 1..=JOB_MAX_TRIES {
        let name = if n == 1 {
            "a".to_string()
        } else {
            format!("a-{n}")
        };
        // 每个槽位都用"跑过检测的缓存目录"占住（判据里最硬的那种证据）
        fs::create_dir_all(job_cache_dir(&base, &name)).unwrap();
    }

    let err = job_id_for_output(&base, &img).expect_err("★ 99 个都被占 → 必须报错");
    assert!(err.contains("改个名"), "错误要说清怎么办：{err}");
    assert!(
        !err.contains("a-100"),
        "不许再兜底造一个撞车的名字：{err}"
    );
    fs::remove_dir_all(&base).ok();
}

// ---- 瓦片服务身份校验 ----
//
// 这组测试守的是一个**具体事故**：8765 被别的程序占住时，
// `start_tile_server` 曾经无条件 `return Ok("复用现有服务")`。
// 外壳以为就绪，前端等 120 秒拿不到 /meta，最后弹三条毫不相干的猜测。
// 所以"这个应答是不是我们的"必须判得准，且**不能把旧版自己当外人**。

#[test]
fn meta_with_app_id_is_ours() {
    let body = r#"{"app":"fgd-tile-server","ok":true,"source":"a.tif","tile_url":"/tiles/{z}/{x}/{y}.png"}"#;
    assert!(is_our_meta(body));
}

#[test]
fn meta_from_other_app_is_foreign() {
    // 别人的服务也可能返回 ok:true —— 只判 ok 就会误认为就绪
    let body = r#"{"app":"other-service","ok":true,"source":"whatever"}"#;
    assert!(!is_our_meta(body), "app 字段不认识就必须判为外人");
    let body = r#"{"ok":true,"message":"hello"}"#;
    assert!(!is_our_meta(body));
    // 非 JSON（HTML 报错页 / 纯文本）不能 panic，一律当外人
    assert!(!is_our_meta("<html>not found</html>"));
    assert!(!is_our_meta(""));
}

#[test]
fn meta_from_older_build_is_still_ours() {
    // 兼容：本次改动之前构建的瓦片服务没有 app 字段。
    // 若判成外人，用户升级外壳后会被自己上一版的残留进程挡住（更糟）。
    let body = r#"{"ok":true,"source":"D:/data/a.tif","width":100,"tile_url":"/tiles/{z}/{x}/{y}.png"}"#;
    assert!(is_our_meta(body));
}

#[test]
fn meta_missing_essentials_is_foreign() {
    // 有 ok 但缺 source/tile_url —— 不足以认亲
    assert!(!is_our_meta(r#"{"ok":true}"#));
    assert!(!is_our_meta(r#"{"ok":false,"source":"a.tif","tile_url":"x"}"#));
}

#[test]
fn clip_chars_respects_utf8_boundary() {
    // 按字节切会把中文切成半个 UTF-8 序列 → 前端拿到乱码/替换符
    assert_eq!(clip_chars("abcdef", 10), "abcdef");
    assert_eq!(clip_chars("abcdef", 3), "abc…");
    let s = clip_chars("油棕园空地检测", 3);
    assert_eq!(s, "油棕园…");
    assert_eq!(s.chars().count(), 4, "3 个字 + 省略号");
}

#[test]
fn http_access_log_is_not_written_to_app_log() {
    // 满屏瓦片的地图每秒几十行访问日志，全写进 app.log 会把真错误冲掉
    assert!(is_http_access_log(r#""GET /tiles/15/1/2.png" 200 -"#));
    assert!(is_http_access_log(r#"  "POST /export HTTP/1.1" 200 -"#));
    assert!(!is_http_access_log("Traceback (most recent call last):"));
    assert!(!is_http_access_log("  ⚠️ 影像无金字塔"));
    assert!(!is_http_access_log(r#"RasterioIOError: D:/a.tif"#));
}

/// 起一个只会应答一次的玩具 HTTP 服务，返回真实端口。
///
/// 为什么不用 mock：`http_get_meta` 手写了 TCP 请求与报文解析，
/// 出错的地方恰恰在"真的发出去、真的读回来"这一步（响应头切分、状态码判断、
/// 对端不关连接时阻塞）。纯逻辑测试覆盖不到它。
fn spawn_fake_http(status_line: &'static str, body: &'static str) -> u16 {
    use std::io::Write as _;
    use std::net::TcpListener;

    let listener = TcpListener::bind("127.0.0.1:0").expect("监听失败");
    let port = listener.local_addr().unwrap().port();
    std::thread::spawn(move || {
        if let Ok((mut s, _)) = listener.accept() {
            // 必须先读完请求头，否则对端可能因 RST 丢应答（Windows 常见）
            let mut req = [0u8; 1024];
            let _ = std::io::Read::read(&mut s, &mut req);
            let resp = format!(
                "HTTP/1.0 {status_line}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            );
            let _ = s.write_all(resp.as_bytes());
            let _ = s.flush();
        }
    });
    port
}

#[test]
fn http_get_meta_reads_our_service() {
    let port = spawn_fake_http(
        "200 OK",
        r#"{"app":"fgd-tile-server","ok":true,"source":"a.tif","tile_url":"/tiles"}"#,
    );
    let body = http_get_meta(port).expect("/meta 应当读得到");
    assert!(body.starts_with('{'), "拿到的应该是响应体而不是响应头");
    assert!(is_our_meta(&body), "真实握手后应认出是自己人");
}

#[test]
fn http_get_meta_rejects_non_200() {
    let port = spawn_fake_http("500 Internal Server Error", r#"{"ok":false}"#);
    let err = http_get_meta(port).unwrap_err();
    assert!(err.contains("500"), "错误里要带状态码，便于排障：{err}");
}

// ---- 端口复用必须校验"服务的是不是这张影像" ----
//
// 这组测试守的是一个**看不见**的故障：上次异常退出留下指向旧影像的僵尸服务，
// 身份校验通过 → 直接复用 → 地图显示旧影像、检测用新影像，
// 界面上没有任何提示（比"换影像跳复核"更难发现）。

#[test]
fn reuse_only_when_source_matches() {
    let ours = r#"{"app":"fgd-tile-server","auth":"token-v1","source":"D:/a/WGR17-002.tif"}"#;
    // 身份对 + 影像一致 → 复用
    assert!(should_reuse_service(ours, Some(Path::new("D:/a/WGR17-002.tif"))));
    // 身份对 + 影像不同 → 不复用（僵尸服务指向旧影像）
    assert!(!should_reuse_service(ours, Some(Path::new("D:/a/OTHER.tif"))));
    // 没有期望影像（还没选）→ 只看身份
    assert!(should_reuse_service(ours, None));
    // 别人的服务 → 不复用
    assert!(!should_reuse_service(r#"{"ok":true}"#, None));
    // 是我们的但 meta 里没有 source → 无法确认，保守不复用
    assert!(!should_reuse_service(r#"{"app":"fgd-tile-server"}"#, Some(Path::new("D:/a/x.tif"))));
    // 执行单 13.2：是我们的、影像也对，但不认会话令牌（旧运行时）→ 不复用
    let old = r#"{"app":"fgd-tile-server","source":"D:/a/WGR17-002.tif"}"#;
    assert!(!should_reuse_service(old, Some(Path::new("D:/a/WGR17-002.tif"))));
    assert!(meta_supports_auth(ours));
    assert!(!meta_supports_auth(old));
}

/// 两个都不存在的路径：不能因为"都 canonicalize 失败"就判成一致
/// （否则指向已删除旧影像的僵尸服务会被复用）。
#[test]
fn missing_paths_are_not_assumed_equal() {
    assert!(same_file_path(Path::new("D:/no/such/a.tif"), Path::new("D:/no/such/a.tif")));
    assert!(!same_file_path(Path::new("D:/no/such/a.tif"), Path::new("D:/no/such/b.tif")));
    // 真实存在的路径走 canonicalize：同一文件的不同写法应判一致
    let base = scratch("same-path");
    let f = base.join("a.tif");
    touch(&f, 8);
    assert!(same_file_path(&f, &f));
    assert!(same_file_path(&base.join(".").join("a.tif"), &f));
    fs::remove_dir_all(&base).ok();
}

/// 用 `tile_server.py --overviews-only --dry-run` 的**真实输出**钉住字段名。
///
/// 为什么值得有：`OverviewPlan` 与 python 的 `overview_plan()` 靠**字符串键名**
/// 对齐，改名不会有任何编译错误，只会在运行时变成"体检结果字段不完整"——
/// 而那行错误用户看不懂、我们也容易当成偶发。这里贴一段真输出，
/// 谁改键名谁立刻红。
#[test]
fn overview_plan_deserializes_python_output() {
    let real = r#"{"event":"plan","elapsed_s":0.0,"source":"output\\_tests\\no-ovr.tif",
        "has_overviews":false,"levels":[],"width":600,"height":400,"size_bytes":720978,
        "extra_bytes":1081467,"gdaladdo":null,"mode":"auto","action":"copy",
        "why":"无 gdaladdo，复制副本（源文件不动，约占原图 100%）","touches_source":false,
        "target_dir":"D:\\repo\\output\\.tile-cache","free_bytes":176997703680,
        "need_bytes":1081467,"enough_space":true}"#;
    let plan: OverviewPlan = serde_json::from_str(real).expect("字段名必须与 python 一致");
    assert_eq!(plan.action, "copy");
    assert!(!plan.has_overviews);
    assert!(plan.enough_space);
    assert!(!plan.touches_source);
    assert_eq!(plan.need_bytes, 1_081_467);
    assert!(plan.gdaladdo.is_none(), "python 侧是 null，Rust 必须是 None");
    assert!(plan.target_dir.contains(".tile-cache"));

    // 有 gdaladdo 的情形：字符串要能进 Option<String>
    let with_gdal = r#"{"event":"plan","action":"ovr","why":"x","has_overviews":false,
        "size_bytes":1,"need_bytes":1,"free_bytes":2,"enough_space":true,
        "target_dir":"D:/a","gdaladdo":"C:/GDAL/gdaladdo.exe","touches_source":false}"#;
    let p2: OverviewPlan = serde_json::from_str(with_gdal).expect("gdaladdo 字符串要能解析");
    assert_eq!(p2.gdaladdo.as_deref(), Some("C:/GDAL/gdaladdo.exe"));
}

#[test]
fn http_get_meta_on_closed_port_errors() {
    // 端口没人听：必须返回 Err 而不是 panic —— 这是"服务没起来"的常规路径
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    drop(listener);
    assert!(http_get_meta(port).is_err());
}

// ---- 换影像后清掉旧结果 ----
//
// 这组测试守的是 2026-10-21 的事故：换影像后旧结果还挂着，
// 前端据此认为"检测已完成"，直接跳到「复核结果」并弹"结果没读到"。
// 四个分支都要覆盖 —— 少判一条就会变成"重选同一张影像把结果抹了"（反向事故）。

#[test]
fn image_change_clears_stale_gaps() {
    let a = Some("A.tif".to_string());
    let b = Some("B.tif".to_string());
    // 换影像 + 没给新结果 → 清空
    // 影像变了 + 没给结果 → 清（原行为）
    assert!(should_clear_gaps(&a, &b, false));
    // 换影像 + 同时给了新结果 → 不清（新结果会覆盖）
    assert!(!should_clear_gaps(&a, &b, true));
    // 同一张影像 + 没给结果 → 不清（重选同一张不该抹掉现有结果）
    // ★ 影像没变 + 没给结果 → **也要清**（2026-10-23 口径变更）：
    //   用户点「换一张影像」再选同一张 tif，意图是重新开始。
    assert!(should_clear_gaps(&a, &a, false));
    // 影像没变 + 明确给了结果 → 不清
    assert!(!should_clear_gaps(&a, &a, true));
    // 首次选择（原来没有影像）→ 清空（可能残留上一次会话的结果）
    assert!(should_clear_gaps(&None, &a, false));
}

// ========================================================================
//  独立审计 7 条（A~G）的回归测试
//  ---------------------------------------------------------------------
//  每条都对应一个"数字自洽、不报错、只有到现场才发现"的故障。
//  写断言时统一问一句：**什么情况下它会红？**（空集合上恒真的断言不算测试）
// ========================================================================

// ---- A. 影像挪目录后，旧结果不能变成"别人的" ----

#[test]
fn moved_image_still_owns_its_result() {
    let base = scratch("moved-own");
    // 结果里记的是"影像当初在哪"，而影像现在被挪走了（旧路径已不存在）
    let gone = base.join("old place").join("WGR17-002.tif"); // 刻意不创建
    let now = base.join("new place").join("WGR17-002.tif");
    touch(&now, 1024);
    let gaps = base.join("output").join("wgr17-002-gaps.geojson");
    gaps_file(&gaps, &gone, 1_700_000_000);

    assert!(
        gaps_belongs_to(&gaps, &now),
        "★ 影像被挪走 → 旧结果仍算自己的（否则 6 分钟白跑、复核编辑全成孤儿）"
    );

    // 反证：两张同名影像**都真实存在**时必须仍然分开 ——
    // 这是多区块功能赖以存在的场景，不能被 A 条的修法判穿。
    let other = base.join("another").join("WGR17-002.tif");
    touch(&other, 2048);
    let gaps2 = base.join("output").join("wgr17-002-2-gaps.geojson");
    gaps_file(&gaps2, &now, 1_700_000_000);
    assert!(gaps_belongs_to(&gaps2, &now), "记录的就是 now → 属于它");
    assert!(
        !gaps_belongs_to(&gaps2, &other),
        "★ 两张都在时不能混为一谈（否则 B 会认领 A 的结果）"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn moved_image_falls_back_to_recorded_path_filename() {
    // 更老的产物连 `source_image` 都没有 → 用记录路径自己的文件名兜底。
    // 不兜这一层的话，这类结果在影像挪动后会**永远**被判成别人的。
    let base = scratch("moved-noname");
    let now = base.join("now").join("Block_A.tif");
    touch(&now, 512);
    let p = base.join("output").join("block_a-gaps.geojson");
    fs::create_dir_all(p.parent().unwrap()).unwrap();
    fs::write(
        &p,
        "{\"type\":\"FeatureCollection\",\
         \"inputs_snapshot\":{\"image\":{\"path\":\"D:\\\\gone\\\\Block_A.tif\"}},\
         \"features\":[]}",
    )
    .unwrap();
    assert!(gaps_belongs_to(&p, &now), "★ 记录路径失效 → 退到文件名");
    let other = base.join("now").join("Other.tif");
    touch(&other, 512);
    assert!(!gaps_belongs_to(&p, &other), "文件名对不上就不认");
    fs::remove_dir_all(&base).ok();
}

// ---- B. 配置：原子写 + 坏配置留证据 ----

#[test]
fn config_write_is_atomic_and_leaves_no_temp_file() {
    let base = scratch("cfg-atomic");
    let p = base.join("settings.json");
    write_config_atomic(&p, "{\"image\":null}").unwrap();
    assert_eq!(fs::read_to_string(&p).unwrap(), "{\"image\":null}");
    // 覆盖写已存在的文件：Windows 上 rename 必须能替换（否则第二次保存就失败）
    write_config_atomic(&p, "{\"image\":\"D:/a.tif\"}").unwrap();
    assert!(fs::read_to_string(&p).unwrap().contains("D:/a.tif"));

    let leftovers: Vec<String> = fs::read_dir(&base)
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().to_string())
        .filter(|n| n.contains(".tmp-"))
        .collect();
    assert!(
        leftovers.is_empty(),
        "★ 临时文件必须清干净（否则目录里越攒越多）：{leftovers:?}"
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn corrupt_config_is_backed_up_not_silently_reset() {
    // 断电时留下的半个 JSON。旧实现 `unwrap_or_default()` 会让用户
    // 每次启动都"回到出厂状态"，而原文件还在那儿 —— 谁也想不到坏在括号上。
    let base = scratch("cfg-bad");
    let p = base.join("settings.json");
    fs::write(&p, "{\"image\": \"D:/a.tif\"").unwrap();

    let got = read_config_file(&p);

    assert!(got.is_none(), "坏配置不能返回半份数据（宁可默认值）");
    assert!(!p.exists(), "★ 坏文件必须改名挪走（否则下次启动继续坏）");
    let bad: Vec<String> = fs::read_dir(&base)
        .unwrap()
        .flatten()
        .map(|e| e.file_name().to_string_lossy().to_string())
        .filter(|n| n.starts_with("settings.json.bad-"))
        .collect();
    assert_eq!(bad.len(), 1, "要留一份 .bad-<时间戳> 备份：{bad:?}");
    // 是"改名"不是"重写"：内容必须原样留着，用户才可能自己修好
    assert!(fs::read_to_string(base.join(&bad[0]))
        .unwrap()
        .contains("D:/a.tif"));
    fs::remove_dir_all(&base).ok();
}

// ---- B. 单实例 ----

#[test]
#[cfg(windows)]
fn second_instance_is_detected() {
    // 同一进程里连续两次 CreateMutexW：第一次新建 → false，
    // 第二次拿到同一个内核对象并报 ERROR_ALREADY_EXISTS → true。
    // 这条真的在测机制本身，而不是"函数返回了 false 所以通过"。
    //
    // 执行单 13.3：用带进程号 + 随机后缀的名字，**不用产品的名字** ——
    // 否则用户开着 fgd-desktop.exe 时"第一次"就被拦住，测试结果取决于本机状态。
    let mut r = [0u8; 8];
    getrandom::fill(&mut r).expect("系统随机数");
    let name = format!(
        "Local\\fgd-test-single-instance-{}-{}",
        std::process::id(),
        r.iter().map(|b| format!("{b:02x}")).collect::<String>()
    );
    assert!(!mutex_already_exists(&name), "第一次必须放行");
    assert!(
        mutex_already_exists(&name),
        "★ 第二次必须拦住 —— 否则两个进程会各起一个服务并互相覆盖配置"
    );
}

#[test]
fn product_mutex_name_is_stable() {
    // 改了名字，新旧两个版本就能同时打开、互相覆盖配置 —— 必须是有意为之
    assert_eq!(PRODUCT_MUTEX, "Local\\fgd-desktop-single-instance");
}

// ---- C. 区块清单 ----

#[test]
fn block_list_only_accepts_canonical_results() {
    let base = scratch("blocks");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 1024);
    let out = base.join("output");
    let mine = job_gaps_path(&base, "wgr17-002");
    gaps_file(&mine, &img, 1_700_000_000);
    touch(&job_chm_path(&base, "wgr17-002"), 64);
    // 老命名（前缀与 source_image 对不上）→ 不算区块：列出来用户会点，
    // 点进去必然失败（结果文件不叫这个名字）
    gaps_file(&out.join("wgr17-desktop-gaps.geojson"), &img, 1_600_000_000);
    // 掩膜不是结果
    touch(&job_mask_path(&base, "wgr17-002"), 16);

    let cur = mine.display().to_string();
    let a = block_info_for(&base, &mine, Some(&cur)).expect("规范名要能列出来");
    assert_eq!(a.job, "wgr17-002");
    assert!(a.current, "当前在用的那块要标出来（否则用户不知道自己在哪块）");
    assert!(a.chm.is_some(), "有高度图要报出来");
    assert!(a.image_exists, "影像还在");
    assert_eq!(a.modified, 1_700_000_000, "修改时间要真的读出来（清单按它排序）");

    assert!(
        block_info_for(&base, &out.join("wgr17-desktop-gaps.geojson"), None).is_none(),
        "★ 老命名不算一个区块"
    );
    assert!(
        block_info_for(&base, &job_mask_path(&base, "wgr17-002"), None).is_none(),
        "掩膜不算一个区块"
    );
    assert!(block_info_for(&base, &out.join("nope-gaps.geojson"), None).is_none());
    fs::remove_dir_all(&base).ok();
}

#[test]
fn block_job_name_is_validated() {
    assert_eq!(normalize_block_job("wgr17-002").unwrap(), "wgr17-002");
    assert_eq!(
        normalize_block_job("WGR17-002").unwrap(),
        "wgr17-002",
        "大小写不敏感（前端可能传大写）"
    );
    assert!(
        normalize_block_job("../evil").is_err(),
        "★ 目录穿越必须拒（`../` 会被拼进 output/ 的路径）"
    );
    assert!(
        normalize_block_job("区块A").is_err(),
        "会被改写的名字要拒 —— 否则用户点到的和实际用的不是同一个名字"
    );
    assert!(normalize_block_job("").is_err());
}

#[test]
fn find_image_by_name_checks_data_root_and_drone_dir() {
    let base = scratch("findimg");
    touch(&base.join("drone data/WGR17-002.tif"), 16);
    touch(&base.join("WGR17.tif"), 16);
    assert!(find_image_by_name(&base, "WGR17-002.tif").is_some(), "drone data/ 里要找到");
    assert!(find_image_by_name(&base, "WGR17.tif").is_some(), "数据根本层也要找到");
    assert!(find_image_by_name(&base, "nope.tif").is_none());
    assert!(find_image_by_name(&base, "").is_none(), "空名字不能当通配");
    fs::remove_dir_all(&base).ok();
}

// ========================================================================
//  高度图归属元数据（§16.1 第 2 条的残留，2026-10-24 堵）
//  ---------------------------------------------------------------------
//  唯一要防的场景：A/B **同名**，B **只生成过高度图、没跑过检测**。
//  那时磁盘上既没有 B 的结果、也没有 B 的缓存目录 —— 所有"占用证据"都看不到，
//  于是选 A 时算出的还是 `wgr17-002` → **A 用上了 B 的树高**。
//  高程整体偏移、结果看着正常、全程不报错，只有到现场才发现坑挖错地方。
// ========================================================================

/// 写一份高度图归属元数据（格式与 `build_chm.write_chm_meta` 一致）
fn chm_meta(chm: &Path, image: &Path) {
    let name = image
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_default();
    let abs = image.to_string_lossy().replace('\\', "\\\\");
    let body = format!(
        "{{\"schema\":\"fgd-chm/1\",\"source_image\":\"{name}\",\
         \"image_path\":\"{abs}\",\"created_at\":0}}"
    );
    fs::write(chm.with_extension("json"), body).unwrap();
}

#[test]
fn chm_meta_marks_slot_occupied_for_other_image() {
    let base = scratch("chm-own");
    let a = base.join("区块A/WGR17-002.tif");
    let b = base.join("区块B/WGR17-002.tif");
    touch(&a, 1024);
    touch(&b, 2048);
    // B 只生成过高度图（没有结果、没有缓存目录）
    let chm = job_chm_path(&base, "wgr17-002");
    touch(&chm, 64);
    chm_meta(&chm, &b);

    assert_eq!(
        chm_owner(&base, "wgr17-002", &b),
        Some(true),
        "元数据指向 B → 是 B 的"
    );
    assert_eq!(
        chm_owner(&base, "wgr17-002", &a),
        Some(false),
        "★ 元数据指向 B → 对 A 就是别人的"
    );
    assert!(
        !job_slot_is_free(&base, "wgr17-002", &a),
        "★ 只有别人的高度图也算占用（这就是原来那个洞）"
    );
    assert!(
        job_slot_is_free(&base, "wgr17-002", &b),
        "B 自己 → 名字是它的（不能把自己的高度图判成别人的）"
    );
    assert_eq!(
        job_id_for_output(&base, &a).unwrap(),
        "wgr17-002-2",
        "★ 于是 A 会拿到 -2，而不是挂上 B 的树高"
    );
    // 拿到 -2 之后，A 的高度图路径也必须是 -2 的（不存在 → 提示去生成）
    assert!(usable_chm(&base, "wgr17-002-2", &a).is_none());
    assert!(usable_chm(&base, "wgr17-002", &a).is_none(), "★ 别人的高度图不能给 A 用");
    assert!(usable_chm(&base, "wgr17-002", &b).is_some());
    fs::remove_dir_all(&base).ok();
}

#[test]
fn chm_without_meta_is_still_usable() {
    // 老产物（升级前生成 / 迁移过来的）没有元数据 → 判不出归属。
    // 这里必须**放行**：否则"生成高度图 → 检测"会无限换名
    //（`migration_completes_half_done_migration` 也要求迁移后区块名不变）。
    let base = scratch("chm-nometa");
    let a = base.join("A/WGR17-002.tif");
    touch(&a, 1024);
    let chm = job_chm_path(&base, "wgr17-002");
    touch(&chm, 64);

    assert_eq!(chm_owner(&base, "wgr17-002", &a), None, "没有元数据 → 判不出");
    assert!(job_slot_is_free(&base, "wgr17-002", &a), "★ 判不出 → 按空着（不换名）");
    assert!(usable_chm(&base, "wgr17-002", &a).is_some(), "★ 老高度图仍然要用");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn chm_meta_survives_moved_image() {
    // 影像被挪走 → 记录里的路径失效 → 退回文件名（与结果文件同一套退化规则）。
    // 不退化的话，用户整理一次目录就会被告知"你的高度图是别人的"。
    let base = scratch("chm-moved");
    let gone = base.join("old/WGR17-002.tif"); // 不创建
    let now = base.join("new/WGR17-002.tif");
    touch(&now, 1024);
    let chm = job_chm_path(&base, "wgr17-002");
    touch(&chm, 64);
    chm_meta(&chm, &gone);

    assert_eq!(chm_owner(&base, "wgr17-002", &now), Some(true), "★ 路径失效 → 比文件名");
    let other = base.join("new/Other.tif");
    touch(&other, 1024);
    assert_eq!(chm_owner(&base, "wgr17-002", &other), Some(false), "文件名不同 → 别人的");
    fs::remove_dir_all(&base).ok();
}

#[test]
fn preflight_rejects_foreign_chm() {
    // 端到端：预检是检测前的最后一道门。它如果把别人的高度图报成 ok，
    // 用户就会照常点检测，然后拿到一份"树高整体偏移"的结果。
    //
    // 两条防线分别验：
    //   ① 自动关联：区块名分配就会避开（A 拿到 -2 → 找不到 -2 的高度图 → warn）
    //   ② 显式指定（前端带着旧配置里的 `chm_path` 进来）：必须认出"这是别人的"
    let base = scratch("pf-foreign-chm");
    let a = base.join("区块A/WGR17-002.tif");
    let b = base.join("区块B/WGR17-002.tif");
    touch(&a, 2_000_000);
    touch(&b, 2_000_000);
    let chm = job_chm_path(&base, "wgr17-002");
    touch(&chm, 64);
    chm_meta(&chm, &b); // 这份高度图是 B 的

    // ① 自动关联
    let r = preflight_core(&base, &serde_json::json!({ "input": a.to_string_lossy() }));
    let chm_item = item(&r, "chm_path");
    assert_ne!(
        chm_item.status, "ok",
        "★ A 的预检不能把 B 的高度图报成 ok：{} / {}",
        chm_item.status, chm_item.path
    );
    assert!(
        chm_item.path.is_empty(),
        "★ 更不能把它填进 chm_path 交给检测：{}",
        chm_item.path
    );

    // ② 显式指定（旧配置 / 前端缓存里带着那个路径）
    let r2 = preflight_core(
        &base,
        &serde_json::json!({
            "input": a.to_string_lossy(),
            "chm_path": chm.to_string_lossy(),
        }),
    );
    let it2 = item(&r2, "chm_path");
    assert_eq!(
        it2.status, "warn",
        "★ 显式指定的别人的高度图也要拦：{}",
        it2.path
    );
    assert!(it2.path.is_empty(), "★ 不许回填：{}", it2.path);
    assert!(
        it2.detail.contains("别的影像"),
        "说明文字要讲清为什么：{}",
        it2.detail
    );

    // 反证：B 自己的预检要拿到这张（否则说明上面只是"什么都没找到"）
    let rb = preflight_core(&base, &serde_json::json!({ "input": b.to_string_lossy() }));
    let itb = item(&rb, "chm_path");
    assert_eq!(itb.status, "ok", "B 应该能用自己那张：{}", itb.detail);
    fs::remove_dir_all(&base).ok();
}

#[test]
fn migration_moves_chm_meta_with_the_tif() {
    // 老布局 `chm.tif` + `chm.json` → `<job>-chm.tif` + `<job>-chm.json`。
    // 元数据不跟着走的话，迁移完就"判不出归属"，等于白补。
    let base = scratch("mig-chm-meta");
    let img = base.join("drone data/WGR17-002.tif");
    touch(&img, 2_000_000);
    let legacy = base.join("output/chm.tif");
    touch(&legacy, 64);
    chm_meta(&legacy, &img);
    assert!(base.join("output/chm.json").is_file(), "前置：元数据已就位");
    let before = count_files(&base.join("output"));

    let notes = migrate_output_layout(&base);

    assert!(base.join("output/wgr17-002/wgr17-002-chm.tif").is_file());
    assert!(
        base.join("output/wgr17-002/wgr17-002-chm.json").is_file(),
        "★ 元数据必须跟着高度图改名并归入子目录：{notes:?}"
    );
    assert!(!base.join("output/chm.json").exists());
    assert_eq!(count_files(&base.join("output")), before, "只许 rename");
    assert!(
        notes.iter().any(|n| n.contains("归属元数据")),
        "要记日志：{notes:?}"
    );
    fs::remove_dir_all(&base).ok();
}

// ============================================================================
//  sidecar 事件 → 队列状态：用与 scripts/sidecar.py 同形状的真实事件样本驱动
//  （2026-11-28：旧代码读 `pct` / `summary.total_gaps`，契约里分别是
//   `ratio` / `summary.total_gap_count`，两边各自的测试都绿，没有一个测试跨过两边）
// ============================================================================

#[test]
fn queue_progress_reads_contract_ratio() {
    // 与 sidecar.py run_pipeline 的 emit("progress", …) 字段一致（无 pct 字段）
    let mid: serde_json::Value = serde_json::from_str(
        r#"{"event":"progress","stage":"tile_processing","done":132,"total":528,"ratio":0.25,"elapsed_s":61.2,"eta_s":183.6,"tiles_new":132,"tiles_cached":0}"#,
    )
    .unwrap();
    assert!((detect_progress_pct(&mid) - 32.5).abs() < 1e-9, "25% 的检测应显示 32.5%（10 + 0.25×90）");

    let start = serde_json::json!({"event": "progress", "ratio": 0.0});
    let end = serde_json::json!({"event": "progress", "ratio": 1.0});
    assert_eq!(detect_progress_pct(&start), 10.0, "检测起点接在 CHM 前置的 10% 之后");
    assert_eq!(detect_progress_pct(&end), 100.0);

    // 缺字段或越界：不报错、不越界
    assert_eq!(detect_progress_pct(&serde_json::json!({"event": "progress"})), 10.0);
    assert_eq!(detect_progress_pct(&serde_json::json!({"event": "progress", "ratio": 3.0})), 100.0);
}

#[test]
fn queue_result_reads_contract_gap_count() {
    // 与 sidecar.py run_pipeline 返回的 result 字段一致：summary 来自 build_full_geojson
    let result: serde_json::Value = serde_json::from_str(
        r#"{"event":"result","job":"wgr17-full","out_json":"output/wgr17-full-gaps.geojson","elapsed_s":310.0,"summary":{"total_gap_count":1258,"total_area_sqm":302841.2,"total_area_ha":30.284}}"#,
    )
    .unwrap();
    assert_eq!(result_gap_count(&result), Some(1258));

    // 旧版兼容：total_gaps / 顶层 gaps
    assert_eq!(
        result_gap_count(&serde_json::json!({"event": "result", "summary": {"total_gaps": 7}})),
        Some(7)
    );
    assert_eq!(result_gap_count(&serde_json::json!({"event": "result", "gaps": 3})), Some(3));
    assert_eq!(result_gap_count(&serde_json::json!({"event": "result"})), None);
}

#[test]
fn dev_build_prefers_latest_python_source() {
    // 2026-12-02：开发构建（tauri dev / cargo test 都是 debug）必须优先跑仓库源码，
    // 否则开发模式会悄悄用 target/debug/py-runtime 里上一次打包的旧算法。
    assert!(PREFER_DEV_SOURCE, "cargo test 是 debug 构建，应当优先源码");
    assert_eq!(PREFER_DEV_SOURCE, cfg!(debug_assertions), "开关必须跟着构建类型走，不能写死");
    assert_eq!(
        backend_search_order(true),
        [BackendSource::DevSource, BackendSource::Bundled],
        "开发构建：.venv 源码优先，打包运行时只作兜底"
    );
    // 发布构建（安装包）：打包运行时优先 —— 用户机器上没有仓库和 .venv
    assert_eq!(
        backend_search_order(false),
        [BackendSource::Bundled, BackendSource::DevSource],
        "发布构建：打包运行时优先"
    );
}

#[test]
fn open_output_dir_resolves_to_data_root_output_not_cwd() {
    let base = scratch("open-out");
    let expected = base.join("output");

    assert_eq!(resolve_output_dir_to_open(None, &base), expected);
    assert_eq!(resolve_output_dir_to_open(Some(Path::new("")), &base), expected);
    assert_eq!(
        resolve_output_dir_to_open(Some(&base.join("missing")), &base),
        expected
    );

    let export_dir = expected.join("wgr17").join("export");
    fs::create_dir_all(&export_dir).unwrap();
    assert_eq!(
        resolve_output_dir_to_open(Some(&export_dir), &base),
        export_dir
    );
    fs::remove_dir_all(&base).ok();
}

#[test]
fn remove_job_output_dir_safe_guards_reserved_and_removes_normal_job() {
    let base = scratch("rm-job-out");
    let baseline = base.join("output").join("_baseline");
    let tile_cache = base.join("output").join(".tile-cache");
    let normal = base.join("output").join("wgr17-2");
    touch(&baseline.join("keep.geojson"), 12);
    touch(&tile_cache.join("keep.tif"), 12);
    touch(&normal.join("wgr17-2-chm.tif"), 12);

    // 正常区块可安全删除
    assert_eq!(crate::task_commands::remove_job_output_dir_safe(&base, "wgr17-2").unwrap(), true);
    assert!(!normal.exists(), "wgr17-2 目录应当已被删除");
    // 再次删除不存在的目录返回 Ok(false)
    assert_eq!(crate::task_commands::remove_job_output_dir_safe(&base, "wgr17-2").unwrap(), false);

    // 保留目录与越界名称必须拒绝，且不能碰文件
    for bad in ["", "_baseline", ".tile-cache", "caches", "../escape", "a/b", "a\\b", "."] {
        assert!(
            crate::task_commands::remove_job_output_dir_safe(&base, bad).is_err(),
            "必须拒绝非法/保留目录名: {bad:?}"
        );
    }
    assert!(baseline.join("keep.geojson").is_file());
    assert!(tile_cache.join("keep.tif").is_file());
    fs::remove_dir_all(&base).ok();
}

/// 2026-12-02 用户反馈：单任务检测时回到任务中心，卡片不显示「检测中」。
/// 原因是列表刷新时的"自愈"把不在队列里的 running 一律改回 done / idle。
#[test]
fn single_run_detection_keeps_running_status_while_process_alive() {
    use crate::task_commands::should_heal_stale_status as heal;
    // 单任务检测正在跑（不在队列里，但本进程有检测子进程）→ 保留 running
    assert!(!heal("running", false, true));
    // 没有任何子进程在跑 → 上次异常退出的残留，自愈
    assert!(heal("running", false, false));
    // queued 却不在队列里 → 总是残留
    assert!(heal("queued", false, true));
    assert!(heal("queued", false, false));
    // 在队列里的由队列管，不动
    assert!(!heal("running", true, false));
    assert!(!heal("queued", true, false));
    // 其它状态不动
    assert!(!heal("done", false, false));
    assert!(!heal("idle", false, true));
}
