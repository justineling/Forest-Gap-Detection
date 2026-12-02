"""P2 导出链路端到端测试（无需浏览器 / 无需起服务）。

验证「用户人工复核后的要素」真的能落进 Shapefile / KML / 放样点位 / 一页报告：

  1. 双坐标系 GeoJSON（WGS84 / UTM49N）
  2. Shapefile ×2 + 按类别分包
  3. KML
  4. 补种点位（GeoJSON×2 / shp×2 / kml / csv）
  5. 一页汇总报告（单文件自包含 + 关键章节齐全）
  6. **人工改判的类别必须出现在交付物里** —— 这是整条链路的意义所在

用法：
    python scripts/test_p2_export.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from check_baseline import BASELINE_FILENAME, resolve_baseline_gaps  # noqa: E402
import export_arcgis as EA  # noqa: E402
import tile_server as TS  # noqa: E402

FAILED = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global FAILED
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
    if not ok:
        FAILED += 1


def main() -> int:
    base_path = resolve_baseline_gaps(ROOT, warn=True)
    if base_path is None:
        print(f"[跳过] 找不到 output/_baseline/{BASELINE_FILENAME}")
        print("       本测试需要一份真实检测结果（含 planting_grid）才能验证放样点位。")
        return 0

    base_obj = json.loads(base_path.read_text(encoding="utf-8"))
    raw = []
    for b in base_obj.get("blocks", []):
        raw.extend(b.get("gaps", []))
    if len(raw) < 5:
        print("[跳过] 结果里要素太少")
        return 0

    # 取样要有讲究：**必须含够数量的可补种块**，否则放样点位为 0
    # （结果文件按瓦片顺序排，前几块常常是道路/林间空隙）。
    plantable = [f for f in raw if (f.get("properties") or {}).get("class")
                 in ("open_patch", "vacant_slot")]
    others = [f for f in raw if f not in plantable]
    if len(plantable) < 4:
        print("[跳过] 可补种块不足 4 个")
        return 0
    picked = plantable[:4] + others[:2]

    # 人为制造「人工复核」痕迹：
    #   · 第 1 块改判为非种植区（模拟用户把误报标成不可种植）
    #   · 第 2 块标 edited（模拟改边界）
    #   · 第 3 块改成 source=manual（模拟人工补画）
    #   · 第 4 块只标 reviewed=True（U4 规则 1：只标记已复核，不改类别，不标 edited）
    #   · 第 5 块改为 manual_exclude（U4 规则 3：简化模式标记不可种）
    feats = [dict(f) for f in picked]
    for i, f in enumerate(feats):
        f["properties"] = dict(f.get("properties") or {})

    feats[0]["properties"].update({
        "class": "undeveloped",
        "class_label": "非种植区",
        "edited": True,
        "original_class": feats[0]["properties"].get("class"),
    })
    feats[1]["properties"]["edited"] = True
    feats[2]["properties"].update({"class": "manual_add", "class_label": "人工新增",
                                   "source": "manual", "edited": True})
    feats[3]["properties"]["reviewed"] = True
    feats[4]["properties"].update({
        "class": "manual_exclude",
        "class_label": "人工排除",
        "edited": True,
        "reviewed": True,
        "area_sqm": 250.0,
    })

    payload = {
        "gaps": {"type": "FeatureCollection", "features": feats},
        "clearance_m": 0.5,
        "audit": {"added": 1, "edited": 2, "deleted": 3},
        "image": {"name": "WGR17-002.tif", "width": 47130, "height": 44686,
                  "res_m": 0.033, "crs": "EPSG:4326"},
        "roi": {"has_roi": False},
    }

    outdir = Path(tempfile.mkdtemp(prefix="fgd-export-"))
    print(f"\n输出目录：{outdir}")
    try:
        res = TS.export_bundle(payload, outdir, base_obj)
        print(f"返回：ok={res.get('ok')} files={len(res.get('files') or [])} "
              f"counts={res.get('counts')}")
        if res.get("notes"):
            for n in res["notes"]:
                print(f"  note: {n}")

        print("\nA. 基础交付物（中文命名 + 00-文件用途说明.md）")
        check(res.get("ok") is True, "导出返回 ok")
        for key in (
            "readme_md",
            "report_html",
            "planting_area_geojson_wgs",
            "planting_area_esri_utm",
            "planting_area_shp_utm",
            "all_geojson_wgs",
            "all_geojson_utm",
            "all_shp_wgs",
            "all_shp_utm",
            "all_kml",
            "all_csv",
        ):
            name = EA.EXPORT_FILES[key]
            check((outdir / name).exists(), f"{name} 已生成")

        # 00-文件用途说明.md 内容验证
        readme_text = (outdir / EA.EXPORT_FILES["readme_md"]).read_text(encoding="utf-8")
        check(
            EA.EXPORT_FILES["planting_area_esri_utm"] in readme_text
            and EA.EXPORT_FILES["planting_area_geojson_wgs"] in readme_text,
            "★ 00-文件用途说明.md 列出仅可补种区 JSON 文件",
        )
        check(
            "ArcMap 10.x" in readme_text and "ArcGIS Pro" in readme_text,
            "★ 00-文件用途说明.md 包含 ArcGIS Pro 与 ArcMap 10.x 兼容性说明",
        )

        print("\nA2. ★ 仅可补种区（Planting Area Only）内容与 ArcGIS 兼容性")
        pa_gj = json.loads(
            (outdir / EA.EXPORT_FILES["planting_area_geojson_wgs"]).read_text(encoding="utf-8")
        )
        pa_classes = {f["properties"]["cls"] for f in pa_gj.get("features", [])}
        check("crs" not in pa_gj, "★ 仅可补种区 WGS84 GeoJSON 符合 RFC 7946（不含已废弃 crs）")
        check(
            pa_classes.issubset(set(EA.PLANTABLE_CLASSES)) and len(pa_gj["features"]) == 3,
            "★ 仅可补种区 WGS84 GeoJSON 只含可补种类别（剔除 undeveloped/manual_exclude/其他）",
            f"n={len(pa_gj['features'])}, classes={sorted(pa_classes)}",
        )
        # 验证外环闭合且逆时针（CCW）
        pa_ring0 = pa_gj["features"][0]["geometry"]["coordinates"][0]
        check(
            pa_ring0[0] == pa_ring0[-1] and EA._signed_area(pa_ring0) > 0,
            "★ 仅可补种区 WGS84 GeoJSON 外环闭合且逆时针（RFC 7946）",
        )

        pa_esri = json.loads(
            (outdir / EA.EXPORT_FILES["planting_area_esri_utm"]).read_text(encoding="utf-8")
        )
        esri_classes = {f["attributes"]["cls"] for f in pa_esri.get("features", [])}
        check(
            pa_esri.get("geometryType") == "esriGeometryPolygon"
            and (pa_esri.get("spatialReference") or {}).get("wkid") == 32649,
            "★ 仅可补种区 Esri JSON 声明 esriGeometryPolygon + wkid=32649（兼容 ArcMap 10.x & Pro）",
        )
        check(
            esri_classes.issubset(set(EA.PLANTABLE_CLASSES)) and len(pa_esri["features"]) == 3,
            "★ 仅可补种区 Esri JSON 只含可补种类别",
            f"n={len(pa_esri['features'])}, classes={sorted(esri_classes)}",
        )
        esri_ring0 = pa_esri["features"][0]["geometry"]["rings"][0]
        check(
            esri_ring0[0] == esri_ring0[-1] and EA._signed_area(esri_ring0) < 0,
            "★ 仅可补种区 Esri JSON 外环闭合且顺时针（Esri 几何规范）",
        )

        with zipfile.ZipFile(outdir / EA.EXPORT_FILES["planting_area_shp_utm"]) as zf:
            znames = zf.namelist()
        check(
            "planting_area_utm49n.shp" in znames
            and "planting_area_utm49n.prj" in znames
            and all(n.isascii() for n in znames),
            "★ 仅可补种区 Shapefile 外层中文名、内层纯英文防 ArcMap 乱码",
            ",".join(znames),
        )

        print("\nB. 按类别分包（中文目录与中文压缩包，内部纯英文 .shp）")
        by_class_dir = outdir / EA.EXPORT_FILES["by_class_dir"]
        by_class = sorted(by_class_dir.glob("*.zip")) if by_class_dir.exists() else []
        check(len(by_class) > 0, "按类别分包/ 下有分包", f"{len(by_class)} 个")
        check(
            any("非种植区" in p.name for p in by_class),
            "★ 人工改判出的非种植区（undeveloped）有自己的中文分包",
            ",".join(p.name for p in by_class)[:90],
        )
        check(
            any("人工排除" in p.name for p in by_class),
            "★ U4 验收：人工排除（manual_exclude）类有自己的中文分包",
            ",".join(p.name for p in by_class)[:90],
        )

        print("\nC. 补种点位")
        for key in (
            "points_geojson_wgs",
            "points_geojson_utm",
            "points_shp_wgs",
            "points_shp_utm",
            "points_kml",
            "points_csv",
        ):
            name = EA.EXPORT_FILES[key]
            check((outdir / name).exists(), f"{name} 已生成")
        check((res.get("counts") or {}).get("planting_points", 0) > 0,
              "放样点位数 > 0", str((res.get("counts") or {}).get("planting_points")))

        pts_gj = json.loads(
            (outdir / EA.EXPORT_FILES["points_geojson_wgs"]).read_text(encoding="utf-8")
        )
        pts_gids = {p["properties"]["gap_id"] for p in pts_gj.get("features", [])}
        mex_id = feats[4]["properties"]["gap_id"]
        check(mex_id not in pts_gids, "★ U4 验收：manual_exclude 不生成放样点", f"excluded_id={mex_id}")
        rev_id = feats[3]["properties"]["gap_id"]
        check(rev_id in pts_gids, "★ U4 验收：只标了 reviewed（未改类别）的空地正常生成放样点", f"reviewed_id={rev_id}")

        print("\nD. ★ 人工编辑真的进了交付物")
        gj = json.loads(
            (outdir / EA.EXPORT_FILES["all_geojson_wgs"]).read_text(encoding="utf-8")
        )
        ids = {f["properties"]["gap_id"] for f in gj["features"]}
        edited_id = feats[0]["properties"]["gap_id"]
        check(edited_id in ids, "改判的那块在全部地物 WGS84 交付物里")
        got = next(f for f in gj["features"] if f["properties"]["gap_id"] == edited_id)
        check(got["properties"]["cls"] == "undeveloped",
              "★ 交付物里的类别 = 用户改判值（不是算法原判）",
              f"cls={got['properties']['cls']} 原判={feats[0]['properties'].get('original_class')}")
        check(got["properties"]["cls_label"] == "非种植区", "中文标签同步")

        print("\nE. 一页报告")
        rp = outdir / EA.EXPORT_FILES["report_html"]
        check(rp.exists(), "报告已生成")
        if rp.exists():
            h = rp.read_text(encoding="utf-8")
            check(h.startswith("<!DOCTYPE html>"), "是完整 HTML")
            check("@media print" in h and "A4" in h, "有 A4 打印样式")
            check("<svg" in h, "含内联 SVG 图表")
            check("<img" not in h, "无外部图片")
            check(not any(k in h for k in ("<link ", "src=\"http", "@import")), "无外部资源引用")
            for kw in ("确定需补种", "待复核", "不可种植", "网格排坑法",
                       "人工复核留痕", "重点连片空地"):
                check(kw in h, f"含章节「{kw}」")
            check("人工排除 1 块 / 250.0 m²" in h, "★ U4 验收：汇总报告单列「人工排除 n 块 / x m²」")
            check("非种植区" in h or "不可种植" in h, "改判结果体现在口径表里")
            check("CHM 高度阈值" in h, "报告含 CHM 阈值卡片")
            # 基准结果的 params 是 5.2 / 1.2（成熟林）→ 不该标"非默认"
            # 注意：CSS 注释里也有"非默认"，所以要查渲染出来的标题
            check(
                "CHM 高度阈值 · 非默认" not in h,
                "基线阈值不标「非默认」",
                "5.2/1.2",
            )

        print("\nF. 空输入不崩")
        r2 = TS.export_bundle({"gaps": {"features": []}}, outdir / "empty", base_obj)
        check(r2.get("ok") is False and "没有可导出" in (r2.get("error") or ""),
              "空要素返回可读错误而不是抛异常")

        print("\nG. ★ U5 验收：自定义密度与最小起种门槛（min_plant_area_sqm=333.33）")
        # 构造测试集：保留原 feats，并把 feats[3] 改成 200 m² 的小连片空地（低于 333.33 门槛），
        # feats[1] 保持大块（> 333.33），feats[2] 是人工新增（默认豁免门槛）。
        u5_feats = [json.loads(json.dumps(f)) for f in feats]
        u5_feats[1]["properties"]["area_sqm"] = 800.0
        u5_feats[3]["properties"]["area_sqm"] = 200.0
        u5_feats[3]["properties"]["class"] = "open_patch"
        u5_feats[3]["properties"]["class_label"] = "连片空地"
        u5_small_id = u5_feats[3]["properties"]["gap_id"]
        u5_big_id = u5_feats[1]["properties"]["gap_id"]
        u5_dir = outdir / "u5-threshold"
        r3 = TS.export_bundle(
            {
                "gaps": {"type": "FeatureCollection", "features": u5_feats},
                "clearance_m": 0.5,
                "min_plant_area_sqm": 333.33,
                "target_density": 136,
                "audit": {"added": 1, "edited": 1, "deleted": 0},
                "image": {"name": "WGR17-002.tif", "width": 47130, "height": 44686, "res_m": 0.033},
                "roi": {"has_roi": False},
            },
            u5_dir,
            base_obj,
        )
        check(r3.get("ok") is True, "U5 带门槛导出成功")
        u5_pa_gj = json.loads(
            (u5_dir / EA.EXPORT_FILES["planting_area_geojson_wgs"]).read_text(encoding="utf-8")
        )
        u5_pa_ids = {f["properties"]["gap_id"] for f in u5_pa_gj["features"]}
        check(
            u5_small_id not in u5_pa_ids and u5_big_id in u5_pa_ids,
            "★ U5：02-仅可补种区 GeoJSON 严格剔除 < 333.33 m² 小块并保留大块",
            f"pa_ids={sorted(u5_pa_ids)}",
        )
        u5_pa_esri = json.loads(
            (u5_dir / EA.EXPORT_FILES["planting_area_esri_utm"]).read_text(encoding="utf-8")
        )
        u5_esri_ids = {f["attributes"]["gap_id"] for f in u5_pa_esri["features"]}
        check(
            u5_small_id not in u5_esri_ids and u5_big_id in u5_esri_ids,
            "★ U5：02-仅可补种区 Esri JSON 同步剔除小块",
        )
        u5_all_gj = json.loads(
            (u5_dir / EA.EXPORT_FILES["all_geojson_wgs"]).read_text(encoding="utf-8")
        )
        u5_all_ids = {f["properties"]["gap_id"] for f in u5_all_gj["features"]}
        check(
            u5_small_id in u5_all_ids and len(u5_all_ids) == len(u5_feats),
            "★ U5：04-全部地物仍完整保留全量要素（不丢数据）",
            f"all={len(u5_all_ids)}",
        )
        u5_pts_gj = json.loads(
            (u5_dir / EA.EXPORT_FILES["points_geojson_wgs"]).read_text(encoding="utf-8")
        )
        u5_pts_gids = {p["properties"]["gap_id"] for p in u5_pts_gj.get("features", [])}
        check(
            u5_small_id not in u5_pts_gids,
            "★ U5：03-补种放样点跳过 < 333.33 m² 的小块",
            f"pts_gids={sorted(u5_pts_gids)}",
        )
        u5_html = (u5_dir / EA.EXPORT_FILES["report_html"]).read_text(encoding="utf-8")
        check(
            "1 ha = 136 株" in u5_html and "最小起种门槛" in u5_html and "低于起种规模" in u5_html,
            "★ U5：一页汇总报告包含密度与最小起种门槛信息",
        )
        u5_readme = (u5_dir / EA.EXPORT_FILES["readme_md"]).read_text(encoding="utf-8")
        check(
            "1 ha = 136 株" in u5_readme and "最小起种门槛" in u5_readme and "ha" in u5_readme,
            "★ U5：00-文件用途说明.md 包含公顷、密度与最小起种门槛信息",
        )
        check(
            "按设计密度 136 株/ha 换算" in u5_readme and "检测格网实测密度" not in u5_readme,
            "旧前端不传 threshold_density → README 门槛按设计密度换算并写明依据",
        )

        print("\nG2. ★ 起种门槛按检测格网实测密度换算（2026-12-02）")
        # 设计 148、格网 157.9：界面「≥ 5 株」= 5 / 157.9 ha = 316.66 m²。
        # README 若仍按设计密度反推，316.66 m² × 148 / 1e4 = 4.7 → 也是 5；
        # 用 300 m² 区分两种口径：格网 4.74 → 5 株，设计 4.44 → 4 株。
        g2_dir = outdir / "g2-grid-basis"
        r_g2 = TS.export_bundle(
            {
                "gaps": {"type": "FeatureCollection", "features": u5_feats},
                "clearance_m": 0.5,
                "min_plant_area_sqm": 300.0,
                "target_density": 148,
                "threshold_density": 157.9,
                "threshold_basis": "grid",
                "image": {"name": "WGR17-002.tif", "width": 47130, "height": 44686, "res_m": 0.033},
                "roi": {"has_roi": False},
            },
            g2_dir,
            base_obj,
        )
        check(r_g2.get("ok") is True, "G2 带格网换算依据导出成功")
        g2_readme = (g2_dir / EA.EXPORT_FILES["readme_md"]).read_text(encoding="utf-8")
        check(
            "≥ 5 株" in g2_readme and "按检测格网实测 157.9 株/ha 换算" in g2_readme,
            "★ G2：README 门槛株数按格网密度反推（≥ 5 株）并写明依据",
        )
        check(
            "1 ha = 148 株" in g2_readme and "检测格网实测密度" in g2_readme,
            "★ G2：README 同时写设计密度 148 与检测格网实测密度",
        )
        g2_html = (g2_dir / EA.EXPORT_FILES["report_html"]).read_text(encoding="utf-8")
        check("按检测格网 157.9 株/ha" in g2_html, "★ G2：一页报告门槛写明按检测格网换算")

        print("\nH. ★ 英文交付包与报告（lang='en'）+ 细粒度进度回调")
        en_dir = outdir / "en-bundle"
        prog_events: list[tuple[int, int, str, int]] = []
        r_en = TS.export_bundle(
            {
                "gaps": {"type": "FeatureCollection", "features": feats},
                "clearance_m": 0.5,
                "audit": {"added": 1, "edited": 2, "deleted": 3},
                "image": {"name": "WGR17-002.tif", "width": 47130, "height": 44686,
                          "res_m": 0.033, "crs": "EPSG:4326"},
                "roi": {"has_roi": False},
                "lang": "en",
            },
            en_dir,
            base_obj,
            progress_cb=lambda s, t, st, n: prog_events.append((s, t, st, n)),
        )
        en_files = EA.export_file_names("en", "UTM49N")
        check(r_en.get("ok") is True and r_en.get("lang") == "en", "英文导出返回 ok 且 lang=en")
        for key in ("readme_md", "report_html", "planting_area_shp_utm",
                    "planting_area_esri_utm", "points_csv", "all_csv"):
            check((en_dir / en_files[key]).exists(), f"英文交付物 {en_files[key]} 已生成")
        check((en_dir / en_files["by_class_dir"]).is_dir(), "英文按类分包目录 by-class/ 已生成")
        en_html = (en_dir / en_files["report_html"]).read_text(encoding="utf-8")
        check(
            '<html lang="en">' in en_html and "Planting Gap Survey Report" in en_html,
            "英文一页报告含完整英文内容",
        )
        en_readme = (en_dir / en_files["readme_md"]).read_text(encoding="utf-8")
        check(
            "Deliverable Bundle Guide" in en_readme and "02-Planting-Area-Only" in en_readme,
            "00-README.md 含完整英文说明",
        )
        steps_seen = [e[0] for e in prog_events]
        check(
            steps_seen == list(range(1, 10)) and all(bool(e[2]) for e in prog_events),
            "progress_cb 收到全部 9 个单调递增阶段回调",
            f"steps={steps_seen}",
        )

        print("\nI. ★ 动态 UTM 分带推导（非 UTM49N：马来半岛 101.7°E, 3.14°N → UTM47N / EPSG:32647）")
        utm47_feat = {
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [101.7000, 3.1400],
                    [101.7005, 3.1400],
                    [101.7005, 3.1405],
                    [101.7000, 3.1405],
                    [101.7000, 3.1400],
                ]],
            },
            "properties": {
                "gap_id": "KL-G001",
                "class": "open_patch",
                "class_label": "连片空地",
                "area_sqm": 3080.0,
            },
        }
        utm47_dir = outdir / "utm47n"
        r47 = TS.export_bundle(
            {
                "gaps": {"type": "FeatureCollection", "features": [utm47_feat]},
                "clearance_m": 0.5,
                "image": {"name": "KL-block.tif", "width": 1000, "height": 1000,
                          "res_m": 0.05, "crs": "EPSG:4326"},
                "roi": {"has_roi": False},
            },
            utm47_dir,
            base_obj={},
        )
        f47 = EA.export_file_names("zh", "UTM47N")
        check(
            r47.get("ok") is True and (r47.get("utm") or {}).get("wkid") == 32647,
            "动态推导 UTM47N (EPSG:32647)",
            str(r47.get("utm")),
        )
        check((utm47_dir / f47["planting_area_esri_utm"]).exists(), f"{f47['planting_area_esri_utm']} 已生成")
        esri47 = json.loads((utm47_dir / f47["planting_area_esri_utm"]).read_text(encoding="utf-8"))
        check(
            (esri47.get("spatialReference") or {}).get("wkid") == 32647,
            "Esri JSON spatialReference.wkid == 32647",
        )
        with zipfile.ZipFile(utm47_dir / f47["planting_area_shp_utm"]) as zf47:
            prj47 = zf47.read("planting_area_utm47n.prj").decode("ascii")
        check(
            "47N" in prj47 and "99" in prj47,
            "Shapefile .prj 为 UTM Zone 47N（中央经线 99°E）",
        )
    finally:
        shutil.rmtree(outdir, ignore_errors=True)

    print()
    if FAILED == 0:
        print("✅ 全部通过")
    else:
        print(f"❌ {FAILED} 项失败")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
