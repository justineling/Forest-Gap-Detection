# -*- coding: utf-8 -*-
"""交付包导出编排模块（从 `tile_server.py` 拆分独立）。

职责：
  1. 把桌面端人工复核后的要素组装为 `export_arcgis` 与 `planting_points` 可消费的对象；
  2. 按坐标中心动态推导 UTM 投影分带（跨地区园区自动适配，砂拉越默认 UTM 49N）；
  3. 按前端语言（`zh` / `en`）产出双语交付包、一页汇总报告与说明文档；
  4. 通过 `progress_cb(step, total, stage, files_done)` 上报细粒度导出进度，
     供 `/export-async` + `/export-status` 实时驱动前端进度条。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Callable

# 不可种植类别（与前端 lib/classes.ts 的 unplantable 组一致）
_UNPLANTABLE = {"road", "water", "office", "undeveloped"}

_TIER_META = {
    "definite_plant": ("确定需补种", "连片空地 + 株位空缺，可直接用于苗木量"),
    "review": ("待复核", "证据不足，人工确认后才计入"),
    "not_needed": ("无需补种", "林间空隙＝正常行间缝隙"),
    "unplantable": ("不可种植", "道路 / 水体 / 办公生活区 / 未开发林，已按像素扣除"),
}
_TIER_META_EN = {
    "definite_plant": ("Definite Replant", "Open patches + vacant slots, ready for seedling procurement"),
    "review": ("Needs Review", "Low confidence; confirm visually before ordering"),
    "not_needed": ("No Action", "Normal canopy alley gaps"),
    "unplantable": ("Unplantable", "Roads, water, offices, and undeveloped areas"),
}
_TIER_ORDER = ["definite_plant", "review", "not_needed", "unplantable"]

# CHM 高度阈值的三档林龄预设（与 desktop/src/lib/chm.ts 保持一致）
_CHM_PRESETS = [(5.2, 1.2, "成熟林", "Mature"), (3.5, 0.8, "中龄林", "Mid-age"), (2.2, 0.5, "幼龄林", "Young")]


def _chm_label(core: float, veto: float, lang: str = "zh") -> str:
    is_en = str(lang or "zh").lower().startswith("en")
    for c, v, name_zh, name_en in _CHM_PRESETS:
        if abs(c - core) < 0.05 and abs(v - veto) < 0.05:
            return name_en if is_en else name_zh
    return "Custom" if is_en else "自定义"


def _tier_of(cls: str) -> str:
    if cls in _UNPLANTABLE:
        return "unplantable"
    if cls in ("open_patch", "vacant_slot", "manual_add"):
        return "definite_plant"
    if cls == "uncertain":
        return "review"
    return "not_needed"


def _threshold_basis(payload: dict | None, target_density: float) -> tuple[float, str]:
    """解析前端传来的门槛换算密度与来源；缺失或非法时退回设计密度。"""
    raw = (payload or {}).get("threshold_density")
    try:
        val = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        val = 0.0
    if val <= 0:
        return target_density, "design"
    basis = str((payload or {}).get("threshold_basis") or "").strip().lower()
    return max(50.0, min(300.0, val)), ("grid" if basis == "grid" else "design")


def _divergence(points_total: int, definite_area_sqm: float,
                single_tree_sqm: float = 66.67) -> float:
    """排坑法 vs 面积法的差异百分比（面积法按 10000 / target_density 折算）。"""
    per_tree = single_tree_sqm if single_tree_sqm > 0 else 66.67
    by_area = definite_area_sqm / per_tree if definite_area_sqm else 0.0
    if by_area <= 0:
        return 0.0
    return abs(points_total - by_area) / by_area * 100.0


ProgressCallback = Callable[[int, int, str, int], None]


def export_bundle(
    payload: dict,
    outdir: Path,
    base_obj: dict | None = None,
    progress_cb: ProgressCallback | None = None,
) -> dict:
    """把**用户人工复核后的要素**导出成完整交付包。

    权威几何/属性全部复用 `scripts/export_arcgis.py`，补种点位复用 `planting_points.py`。
    支持动态 UTM 分带、中英双语交付物，以及可选的细粒度进度回调 `progress_cb`。

    ⚠️ **网格参数必须来自磁盘上的算法结果**（`base_obj["planting_grid"]`），
       不能只用前端传来的 —— 前端只有 `anchor_lon/lat`，缺 `origin_x_m/origin_y_m`，
       拿它构造 GridModel 会让所有放样点整体平移。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import export_arcgis as EA
    from report_summary import build_report_html

    outdir.mkdir(parents=True, exist_ok=True)
    lang = "en" if str((payload or {}).get("lang") or "zh").lower().startswith("en") else "zh"
    is_en = lang == "en"

    feats = (payload or {}).get("gaps", {}).get("features", []) or []
    if not feats:
        return {
            "ok": False,
            "error": (
                "No exportable features (gaps.features is empty)"
                if is_en
                else "没有可导出的要素（gaps.features 为空）"
            ),
            "outdir": str(outdir),
        }

    base = base_obj or {}
    # 网格：磁盘上的算法结果优先（含 UTM 原点），前端只作兜底
    grid = base.get("planting_grid") or (payload or {}).get("planting_grid") or {}
    clearance = float((payload or {}).get("clearance_m") or 0.5)
    min_plant_area = max(0.0, float((payload or {}).get("min_plant_area_sqm") or 0.0))
    threshold_mode = str((payload or {}).get("threshold_mode") or "trees").strip().lower()
    raw_min_trees = int((payload or {}).get("min_plant_trees") or 0)
    min_plant_trees = raw_min_trees if (threshold_mode == "trees" and raw_min_trees >= 2) else 0
    raw_density = float((payload or {}).get("target_density") or 150.0)
    target_density = max(50.0, min(300.0, raw_density))
    single_tree_sqm = 10000.0 / target_density
    # 起种门槛「株 ↔ 面积」实际换算用的密度（2026-12-02）：前端默认按检测格网实测密度换算，
    # 与设计密度可能不同（WGR17：157.9 vs 148）。README / 报告据此写「≥ N 株」，
    # 不能再拿设计密度从门槛面积反推株数 —— 否则界面「≥5 株」，README 写成「≥4 株」。
    # 旧前端不传 → 退回设计密度（与以前一致）。
    threshold_density, threshold_basis = _threshold_basis(payload, target_density)
    if (payload or {}).get("allow_off_row") is not None:
        allow_off_row = bool((payload or {})["allow_off_row"])
    else:
        allow_off_row = bool((base.get("params") or {}).get("allow_off_row", False))

    # 组装：顶层 features 给 export_arcgis，blocks 给 planting_points
    obj = {
        "type": "FeatureCollection",
        "features": feats,
        "planting_grid": grid,
        "blocks": [{"gaps": feats}],
    }
    features = EA.build_features(obj)
    plantable_all = EA.filter_plantable(features, min_area_sqm=0.0)
    plantable = EA.filter_plantable(features, min_area_sqm=min_plant_area)
    # U5 实排株数兜底：设了「按株数门槛 ≥K 株」时，若面积够大但排坑不足 K 株，也不得计入可补种区
    excluded_below_trees: set[str] = set()
    if min_plant_trees >= 2 and grid.get("plant_pitch_m"):
        try:
            import planting_points as PP
            from grid_prior import GridModel

            gm_chk = GridModel(
                plant_pitch_m=grid["plant_pitch_m"],
                row_pitch_m=grid["row_pitch_m"],
                skew_offset_m=grid.get("skew_offset_m", grid["plant_pitch_m"] / 2.0),
                origin_x_m=grid["origin_x_m"],
                origin_y_m=grid["origin_y_m"],
                row_azimuth_deg=grid.get("row_azimuth_deg") or grid.get("azimuth_deg") or 0.0,
                quality=float(grid.get("quality", 0.0)),
                method=str(grid.get("method", "")),
                density_per_ha=float(grid.get("density_per_ha", target_density)),
            )
            chk_res = PP.generate_planting_points(
                feats, gm_chk, clearance_m=clearance, min_area_sqm=min_plant_area,
                target_crs=PP.grid_crs(grid), min_trees=min_plant_trees,
                allow_off_row=allow_off_row,
            )
            excluded_below_trees = set(chk_res.get("skipped_below_trees") or [])
            if excluded_below_trees:
                plantable = [
                    (pr_p, rg_p) for pr_p, rg_p in plantable
                    if str(pr_p.get("gap_id") or "") not in excluded_below_trees
                ]
        except Exception:  # noqa: BLE001
            excluded_below_trees = set()
    below_count = max(0, len(plantable_all) - len(plantable))
    below_sqm = max(
        0.0,
        sum(p["area_sqm"] for p, _ in plantable_all) - sum(p["area_sqm"] for p, _ in plantable),
    )

    from planting_points import grid_crs as _grid_crs
    utm_spec = EA.resolve_utm_spec(features, crs_hint=_grid_crs(grid or None))
    files_map = EA.export_file_names(lang, utm_spec["label"])
    tr = EA.Transformer.from_crs(EA.WGS84, utm_spec["epsg"], always_xy=True)

    files: list[str] = []
    generated_paths: list[Path] = []
    notes: list[str] = []
    total_steps = 9

    def emit(step: int, zh_msg: str, en_msg: str) -> None:
        if progress_cb is not None:
            try:
                progress_cb(step, total_steps, en_msg if is_en else zh_msg, len(files))
            except Exception:  # noqa: BLE001
                pass

    def add(p: Path) -> None:
        if p.exists():
            files.append(str(p))
            generated_paths.append(p)

    # ---- 1) ★ 仅可补种区（Planting Area Only：ArcGIS 零配置首选 + 兼容 JSON）----
    emit(1, "生成仅可补种区矢量（GeoJSON / Esri JSON / Shapefile）…",
         "Writing planting-area-only layers (GeoJSON / Esri JSON / Shapefile)…")
    EA.write_geojson_wgs84(
        plantable, obj, outdir / files_map["planting_area_geojson_wgs"],
        strict_rfc7946=True,
    )
    add(outdir / files_map["planting_area_geojson_wgs"])
    EA.write_esri_json_utm(
        plantable, tr, outdir / files_map["planting_area_esri_utm"],
        wkid=utm_spec["wkid"], lang=lang,
    )
    add(outdir / files_map["planting_area_esri_utm"])
    try:
        EA.write_shp_zip(
            plantable, outdir / files_map["planting_area_shp_utm"],
            projected=True, tr=tr, prj=utm_spec["prj"],
            inner_stem=f"planting_area_{utm_spec['stem_suffix']}",
        )
        add(outdir / files_map["planting_area_shp_utm"])
    except Exception as e:  # noqa: BLE001
        notes.append(f"仅可补种区 Shapefile 生成失败（其余交付物不受影响）：{e}")

    # ---- 2) 全部地物双坐标系 GeoJSON ----
    emit(2, "生成全部地物双坐标系 GeoJSON…", "Writing all-features GeoJSON (WGS84 & UTM)…")
    EA.write_geojson_wgs84(features, obj, outdir / files_map["all_geojson_wgs"])
    add(outdir / files_map["all_geojson_wgs"])
    EA.write_geojson_utm(
        features, tr, outdir / files_map["all_geojson_utm"],
        epsg=utm_spec["epsg"], utm_human=utm_spec["human"], lang=lang,
    )
    add(outdir / files_map["all_geojson_utm"])

    # ---- 3) 全部地物 Shapefile（ArcGIS 用）----
    emit(3, "打包全部地物 Shapefile（WGS84 / UTM）…", "Packaging all-features Shapefiles (WGS84 & UTM)…")
    try:
        EA.write_shp_zip(features, outdir / files_map["all_shp_wgs"],
                         projected=False, prj=EA.PRJ_WGS84,
                         inner_stem="gaps_all_wgs84")
        add(outdir / files_map["all_shp_wgs"])
        EA.write_shp_zip(features, outdir / files_map["all_shp_utm"],
                         projected=True, tr=tr, prj=utm_spec["prj"],
                         inner_stem=f"gaps_all_{utm_spec['stem_suffix']}")
        add(outdir / files_map["all_shp_utm"])
    except Exception as e:  # noqa: BLE001
        notes.append(f"Shapefile 生成失败（其余交付物不受影响）：{e}")

    # ---- 4) KML（Google Earth / 奥维）----
    emit(4, "生成 Google Earth KML 图层…", "Writing Google Earth KML…")
    try:
        EA.write_kml(features, outdir / files_map["all_kml"], lang=lang)
        add(outdir / files_map["all_kml"])
    except Exception as e:  # noqa: BLE001
        notes.append(f"KML 生成失败：{e}")

    # ---- 5) 按类别分包 ----
    emit(5, "按类别拆分单层 Shapefile…", "Packaging per-class Shapefiles…")
    try:
        by_class_dir = outdir / files_map["by_class_dir"]
        by_class_dir.mkdir(exist_ok=True)
        buckets: dict[str, list] = {}
        for props, rings in features:
            buckets.setdefault(props["cls"], []).append((props, rings))
        for cls, sub in buckets.items():
            z = by_class_dir / EA.by_class_zip_name(cls, lang=lang, utm_label=utm_spec["label"])
            EA.write_shp_zip(sub, z, projected=True, tr=tr, prj=utm_spec["prj"],
                             inner_stem=f"gaps_{cls}_{utm_spec['stem_suffix']}")
            add(z)
    except Exception as e:  # noqa: BLE001
        notes.append(f"按类别分包失败：{e}")

    # ---- 6) 补种点位（权威结算 + 手机离线外业导航单文件）----
    emit(6, "计算并导出补种放样点位与外业离线导航页…",
         "Generating planting stakeout points & offline mobile field nav…")
    points_res = None
    field_app_path: Path | None = None
    if grid.get("plant_pitch_m"):
        try:
            points_res = EA.export_planting_points(
                obj, outdir, clearance_m=clearance, min_area_sqm=min_plant_area,
                lang=lang, utm_spec=utm_spec, min_trees=min_plant_trees,
                allow_off_row=allow_off_row,
            )
            for key in (
                "points_geojson_wgs",
                "points_geojson_utm",
                "points_shp_wgs",
                "points_shp_utm",
                "points_kml",
                "points_csv",
            ):
                add(outdir / files_map[key])
            pts_list = (points_res or {}).get("points") or []
            if pts_list:
                from field_companion import write_field_companion

                req_img_name = str(((payload or {}).get("image") or {}).get("name") or "")
                block_name = Path(req_img_name).stem if req_img_name else (
                    Path(str(base.get("source_image") or "")).stem or "block"
                )
                poly_outlines = []
                for f in feats:
                    pr_f = f.get("properties") or {}
                    if _tier_of(str(pr_f.get("class", ""))) != "definite_plant":
                        continue
                    if str(pr_f.get("gap_id") or "") in excluded_below_trees:
                        continue
                    g_f = f.get("geometry") or {}
                    gt = g_f.get("type")
                    cs = g_f.get("coordinates") or []
                    if gt == "Polygon" and cs:
                        poly_outlines.append({"rings": [cs[0]]})
                    elif gt == "MultiPolygon" and cs:
                        for po in cs:
                            if po and po[0]:
                                poly_outlines.append({"rings": [po[0]]})
                field_app_path = write_field_companion(
                    {
                        "lang": lang,
                        "block": block_name,
                        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
                        "clearance_m": clearance,
                        "target_density": target_density,
                        "points": pts_list,
                        "polygons": poly_outlines,
                    },
                    outdir / files_map["points_field_html"],
                )
                add(field_app_path)
        except Exception as e:  # noqa: BLE001
            notes.append(f"补种点位生成失败（其余交付物不受影响）：{e}")
    else:
        notes.append(
            "Missing planting_grid; skipped planting points (polygon layers only)"
            if is_en
            else "结果里缺少 planting_grid，已跳过放样点位（只有几何交付物）"
        )

    # ---- 7) 表格（业务方直接看）----
    emit(7, "写入全部地物明细表（CSV）…", "Writing all-features summary CSV…")
    csv_path = outdir / files_map["all_csv"]
    lines = ["gap_id,class,class_label,area_sqm,lon,lat,edited,source"]
    for f in feats:
        pr = f.get("properties", {}) or {}
        g = f.get("geometry", {}) or {}
        lon = lat = ""
        ring = None
        if g.get("type") == "Polygon" and g.get("coordinates"):
            ring = g["coordinates"][0]
        elif g.get("type") == "MultiPolygon" and g.get("coordinates"):
            ring = g["coordinates"][0][0]
        if ring:
            lon = f"{sum(pt[0] for pt in ring[:-1]) / max(1, len(ring) - 1):.7f}"
            lat = f"{sum(pt[1] for pt in ring[:-1]) / max(1, len(ring) - 1):.7f}"
        cls_code = str(pr.get("class", ""))
        lbl = EA.class_label(cls_code, lang) if is_en else str(pr.get("class_label", ""))
        lines.append(",".join([
            str(pr.get("gap_id", "")),
            cls_code,
            lbl,
            f"{float(pr.get('area_sqm') or 0):.1f}",
            lon, lat,
            "1" if pr.get("edited") else "0",
            str(pr.get("source", "algo")),
        ]))
    csv_path.write_text("\n".join(lines), encoding="utf-8-sig")
    add(csv_path)

    # ---- 8) 一页汇总报告 ----
    emit(8, "生成一页勘察汇总报告（HTML）…", "Building one-page survey report (HTML)…")
    report_path = outdir / files_map["report_html"]
    tier_meta = _TIER_META_EN if is_en else _TIER_META
    try:
        tier_acc: dict[str, dict] = {
            k: {"key": k, "label": tier_meta[k][0], "hint": tier_meta[k][1],
                "count": 0, "area_sqm": 0.0}
            for k in _TIER_ORDER
        }
        for f in feats:
            pr = f.get("properties", {}) or {}
            t = tier_acc[_tier_of(str(pr.get("class", "")))]
            t["count"] += 1
            t["area_sqm"] += float(pr.get("area_sqm") or 0)

        # 每块空地的放样点数（有权威点位就按 gap_id 数，否则按面积折算）
        per_gap_plants: dict[str, int] = {}
        if points_res and points_res.get("points"):
            for p in points_res["points"]:
                per_gap_plants[p["gap_id"]] = per_gap_plants.get(p["gap_id"], 0) + 1

        plantable_id_set = {p["gap_id"] for p, _ in plantable}
        top = sorted(
            (f for f in feats
             if _tier_of(str(f.get("properties", {}).get("class", ""))) == "definite_plant"
             and (min_plant_area <= 0.0 or str(f.get("properties", {}).get("gap_id", "")) in plantable_id_set)),
            key=lambda f: float(f.get("properties", {}).get("area_sqm") or 0),
            reverse=True,
        )[:20]

        top_rows = []
        for f in top:
            pr = f.get("properties", {}) or {}
            gid = str(pr.get("gap_id", ""))
            ring = None
            g = f.get("geometry", {}) or {}
            if g.get("type") == "Polygon" and g.get("coordinates"):
                ring = g["coordinates"][0]
            elif g.get("type") == "MultiPolygon" and g.get("coordinates"):
                ring = g["coordinates"][0][0]
            lon = lat = 0.0
            if ring:
                lon = sum(pt[0] for pt in ring[:-1]) / max(1, len(ring) - 1)
                lat = sum(pt[1] for pt in ring[:-1]) / max(1, len(ring) - 1)
            plants = per_gap_plants.get(gid)
            if plants is None:
                plants = int(float(pr.get("area_sqm") or 0) / single_tree_sqm)
            cls_code = str(pr.get("class", ""))
            cls_lbl = (
                EA.class_label(cls_code, lang)
                if is_en
                else str(pr.get("class_label") or EA.CLASS_LABEL_CN.get(cls_code, ""))
            )
            top_rows.append({
                "gap_id": gid,
                "cls_label": cls_lbl,
                "area_sqm": float(pr.get("area_sqm") or 0),
                "plants": plants,
                "lon": lon, "lat": lat,
            })

        audit = (payload or {}).get("audit") or {}
        added = int(audit.get("added") or sum(1 for f in feats
                                              if (f.get("properties") or {}).get("source") == "manual"))
        edited = int(audit.get("edited") or sum(
            1 for f in feats
            if (f.get("properties") or {}).get("edited") and
            (f.get("properties") or {}).get("source") != "manual"))
        deleted = int(audit.get("deleted") or 0)
        mex_count = int(audit.get("manual_exclude_count") or sum(
            1 for f in feats if (f.get("properties") or {}).get("class") == "manual_exclude"))
        mex_area = float(audit.get("manual_exclude_sqm") or sum(
            float((f.get("properties") or {}).get("area_sqm") or 0.0)
            for f in feats if (f.get("properties") or {}).get("class") == "manual_exclude"))

        img = (payload or {}).get("image") or {}
        if not img:
            proc = base.get("processing") or {}
            img = {
                "name": Path(str(base.get("source_image") or "")).name,
                "width": proc.get("width"), "height": proc.get("height"),
                "res_m": proc.get("res_m"), "crs": base.get("crs"),
            }

        # CHM 阈值：**以磁盘上的结果为准**（用户可能在检测后改过滑块）
        base_params = base.get("params") or {}
        chm_core = float(base_params.get("elevation_core_chm") or 5.2)
        chm_veto = float(base_params.get("elevation_veto_chm") or 1.2)

        pts = (points_res or {}).get("points") or []
        by_src = (points_res or {}).get("by_source") or {}
        active_def_area = (
            sum(p["area_sqm"] for p, _ in plantable)
            if min_plant_area > 0.0
            else sum(float(t["area_sqm"]) for t in (tier_acc["definite_plant"],))
        )
        # 构建嵌入式全园矢量总览图数据（供管理层报告内联 SVG 渲染，零外部依赖）
        map_features: list[dict] = []
        for f in feats:
            pr = f.get("properties", {}) or {}
            g = f.get("geometry", {}) or {}
            gtype = g.get("type")
            coords = g.get("coordinates") or []
            rings: list = []
            if gtype == "Polygon" and coords:
                rings.append(coords[0])
            elif gtype == "MultiPolygon" and coords:
                for poly in coords:
                    if poly and poly[0]:
                        rings.append(poly[0])
            if rings:
                map_features.append({
                    "tier": _tier_of(str(pr.get("class", ""))),
                    "rings": rings,
                })

        default_proj = "Forest Gap Detection · Replanting Survey" if is_en else "Forest Gap Detection · 补种勘察"
        report_html = build_report_html({
            "lang": lang,
            "project": (payload or {}).get("project") or default_proj,
            "generated_at": time.strftime("%Y-%m-%d %H:%M"),
            "image": img,
            "roi": (payload or {}).get("roi") or {"has_roi": False},
            "map_features": map_features,
            "grid": {
                "plant_pitch_m": grid.get("plant_pitch_m"),
                "row_pitch_m": grid.get("row_pitch_m"),
                "azimuth_deg": grid.get("row_azimuth_deg"),
                "density_per_ha": grid.get("density_per_ha"),
            },
            "clearance_m": clearance,
            "allow_off_row": allow_off_row,
            "target_density": target_density,
            "threshold_density": threshold_density,
            "threshold_basis": threshold_basis,
            "min_plant_area_sqm": min_plant_area,
            "below_threshold": {
                "count": below_count,
                "area_sqm": below_sqm,
            },
            "tiers": [tier_acc[k] for k in _TIER_ORDER],
            "estimate": {
                "by_grid": (points_res or {}).get("total") or 0,
                "by_area": int(active_def_area / single_tree_sqm),
                "divergence_pct": _divergence(
                    (points_res or {}).get("total") or 0,
                    active_def_area,
                    single_tree_sqm=single_tree_sqm,
                ),
                "points_total": len(pts),
                "points_grid": by_src.get("grid", 0),
                "points_snap": by_src.get("snap", 0),
                "points_slot": by_src.get("slot", 0),
            },
            "chm": {
                "core": chm_core,
                "veto": chm_veto,
                "label": _chm_label(chm_core, chm_veto, lang=lang),
                "is_default": abs(chm_core - 5.2) < 0.05 and abs(chm_veto - 1.2) < 0.05,
            },
            "audit": {
                "added": added,
                "edited": edited,
                "deleted": deleted,
                "manual_exclude_count": mex_count,
                "manual_exclude_sqm": mex_area,
            },
            "top": top_rows,
        })
        report_path.write_text(report_html, encoding="utf-8")
        add(report_path)
    except Exception as e:  # noqa: BLE001
        notes.append(f"报告生成失败：{e}")

    # ---- 9) 文件用途说明（00-文件用途说明.md / 00-README.md）----
    emit(9, "生成交付包说明文档…", "Writing deliverable guide (README)…")
    try:
        img_name = ""
        req_img = (payload or {}).get("image") or {}
        if req_img.get("name"):
            img_name = str(req_img["name"])
        elif base.get("source_image"):
            img_name = Path(str(base.get("source_image"))).name
        readme_path = EA.write_export_readme(
            outdir,
            all_features=features,
            plantable_features=plantable,
            generated_files=generated_paths,
            points_total=len((points_res or {}).get("points") or []),
            clearance_m=clearance,
            image_name=img_name,
            target_density=target_density,
            threshold_density=threshold_density,
            threshold_basis=threshold_basis,
            min_plant_area_sqm=min_plant_area,
            below_threshold_count=below_count,
            below_threshold_sqm=below_sqm,
            lang=lang,
            utm_spec=utm_spec,
            points_by_source=by_src,
            allow_off_row=allow_off_row,
        )
        add(readme_path)
    except Exception as e:  # noqa: BLE001
        notes.append(f"文件用途说明生成失败：{e}")

    # 按文件名顺序返回
    files.sort(key=lambda p: Path(p).relative_to(outdir).as_posix()
               if Path(p).is_relative_to(outdir) else p)

    return {
        "ok": True,
        "outdir": str(outdir),
        "files": files,
        "notes": notes,
        "lang": lang,
        "utm": {
            "epsg": utm_spec["epsg"],
            "wkid": utm_spec["wkid"],
            "label": utm_spec["label"],
        },
        "counts": {
            "features": len(features),
            "plantable_features": len(plantable),
            "planting_points": len((points_res or {}).get("points") or []),
        },
        "report": str(report_path) if report_path.exists() else None,
        "field_app": str(field_app_path) if (field_app_path and field_app_path.exists()) else None,
    }
