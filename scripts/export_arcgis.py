# -*- coding: utf-8 -*-
"""ArcGIS 交付包生成器。

读取 `process_image.py` 产出的整幅 GeoJSON（**几何为 WGS84**）或桌面端人工复核后的
FeatureCollection，生成一套文件名清晰易懂、可直接用于 ArcGIS Pro / ArcMap 10.x /
QGIS / Google Earth / 手持 GPS 的中文命名交付包：

    <输出目录>/
      00-文件用途说明.md                           每个文件的用途与 ArcGIS 导入指南
      01-补种勘察一页报告.html                      一页汇总报告（桌面端导出生成）
      02-仅可补种区-ArcGIS矢量-UTM49N-shp.zip       仅可补种区 Shapefile（ArcGIS 零配置首选）
      02-仅可补种区-ArcGIS通用JSON-UTM49N.json     仅可补种区 Esri JSON（ArcMap 10.x & Pro 通用）
      02-仅可补种区-通用地图-WGS84.geojson          仅可补种区 RFC 7946 GeoJSON（ArcGIS Pro / QGIS）
      03-补种放样点-*                              补种放样点位（CSV / KML / SHP×2 / GeoJSON×2）
      04-全部地物-*                                全部类别完整存档（含道路/水体/不可种植等）
      按类别分包/分类-<中文名>-UTM49N-shp.zip       按类别拆分的单层 Shapefile

⚠️ Shapefile `.zip` 外部采用易懂的中文文件名，**压缩包内部的 `.shp/.dbf/.prj/.cpg`
   仍保持纯英文 ASCII 文件名**，避免老版 ArcMap 10.x 或英文系统解压后乱码/打不开。

用法：
    .venv/Scripts/python.exe scripts/export_arcgis.py
    .venv/Scripts/python.exe scripts/export_arcgis.py \
        --input output/wgr17-full-gaps.geojson --outdir output/arcgis
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import shapefile  # pyshp
from pyproj import CRS, Transformer

WGS84 = "EPSG:4326"
UTM49N = "EPSG:32649"   # 马来西亚砂拉越在 UTM 49N（中央经线 111°E）

# 仅可补种区（Planting Area Only）包含的类别 —— 与 planting_points.PLANTABLE_CLASSES
# 及前端 classes.ts 的 definite_plant 分组保持完全一致。
PLANTABLE_CLASSES = ("open_patch", "vacant_slot", "manual_add")

# 类别顺序：需补种的在前，不可种植的在后
CLASS_ORDER = [
    "vacant_slot", "alley_gap", "open_patch", "uncertain",
    "road", "water", "office", "undeveloped",
    "manual_add", "manual_exclude",
]
CLASS_LABEL_CN = {
    "vacant_slot": "株位空缺",
    "alley_gap": "林间空隙",
    "open_patch": "连片空地",
    "uncertain": "不确定",
    "road": "道路",
    "water": "水体",
    "office": "办公生活区",
    "undeveloped": "非种植区",
    "manual_add": "人工新增",
    "manual_exclude": "人工排除",
}
CLASS_LABEL_EN = {
    "vacant_slot": "Vacant Slot",
    "alley_gap": "Alley Gap",
    "open_patch": "Open Patch",
    "uncertain": "Uncertain",
    "road": "Road",
    "water": "Water",
    "office": "Office & Camp",
    "undeveloped": "Undeveloped",
    "manual_add": "Manual Add",
    "manual_exclude": "Manual Exclude",
}


def class_label(cls: str, lang: str = "zh") -> str:
    """按语言返回类别可读名称。"""
    if str(lang or "zh").lower().startswith("en"):
        return CLASS_LABEL_EN.get(cls, cls)
    return CLASS_LABEL_CN.get(cls, cls)


# 交付包统一中文文件名表（按数字前缀排序，最常用的排在最前面）
# ⚠️ 默认 UTM49N 中文名保持不变以兼容既有测试与用户习惯；
#    动态 UTM 分带或英文导出通过 `export_file_names(lang, utm_label)` 获取。
EXPORT_FILES = {
    "readme_md":                 "00-文件用途说明.md",
    "report_html":               "01-补种勘察一页报告.html",
    # 02: 仅可补种区（Planting Area Only）
    "planting_area_shp_utm":     "02-仅可补种区-ArcGIS矢量-UTM49N-shp.zip",
    "planting_area_esri_utm":    "02-仅可补种区-ArcGIS通用JSON-UTM49N.json",
    "planting_area_geojson_wgs": "02-仅可补种区-通用地图-WGS84.geojson",
    # 03: 补种放样点位
    "points_field_html":         "03-外业补种导航-手机离线版.html",
    "points_csv":                "03-补种放样点-GPS坐标表.csv",
    "points_kml":                "03-补种放样点-GoogleEarth导航.kml",
    "points_shp_utm":            "03-补种放样点-ArcGIS矢量-UTM49N-shp.zip",
    "points_shp_wgs":            "03-补种放样点-ArcGIS矢量-WGS84-shp.zip",
    "points_geojson_wgs":        "03-补种放样点-通用地图-WGS84.geojson",
    "points_geojson_utm":        "03-补种放样点-米制坐标-UTM49N.geojson",
    # 04: 全部地物（含道路/水体/不可种植等完整存档）
    "all_csv":                   "04-全部地物汇总表.csv",
    "all_kml":                   "04-全部地物-GoogleEarth.kml",
    "all_shp_utm":               "04-全部地物-ArcGIS矢量-UTM49N-shp.zip",
    "all_shp_wgs":               "04-全部地物-ArcGIS矢量-WGS84-shp.zip",
    "all_geojson_wgs":           "04-全部地物-通用地图-WGS84.geojson",
    "all_geojson_utm":           "04-全部地物-米制坐标-UTM49N.geojson",
    # 按类别拆分子目录
    "by_class_dir":              "按类别分包",
}


def export_file_names(lang: str = "zh", utm_label: str = "UTM49N") -> dict[str, str]:
    """按语言与动态 UTM 分带生成交付包文件名映射。"""
    u = str(utm_label or "UTM49N").strip() or "UTM49N"
    if str(lang or "zh").lower().startswith("en"):
        return {
            "readme_md":                 "00-README.md",
            "report_html":               "01-Planting-Gap-Report.html",
            "planting_area_shp_utm":     f"02-Planting-Area-Only-ArcGIS-{u}-shp.zip",
            "planting_area_esri_utm":    f"02-Planting-Area-Only-EsriJSON-{u}.json",
            "planting_area_geojson_wgs": "02-Planting-Area-Only-WGS84.geojson",
            "points_field_html":         "03-Field-Nav-Offline.html",
            "points_csv":                "03-Planting-Points-GPS.csv",
            "points_kml":                "03-Planting-Points-GoogleEarth.kml",
            "points_shp_utm":            f"03-Planting-Points-ArcGIS-{u}-shp.zip",
            "points_shp_wgs":            "03-Planting-Points-ArcGIS-WGS84-shp.zip",
            "points_geojson_wgs":        "03-Planting-Points-WGS84.geojson",
            "points_geojson_utm":        f"03-Planting-Points-{u}.geojson",
            "all_csv":                   "04-All-Features-Summary.csv",
            "all_kml":                   "04-All-Features-GoogleEarth.kml",
            "all_shp_utm":               f"04-All-Features-ArcGIS-{u}-shp.zip",
            "all_shp_wgs":               "04-All-Features-ArcGIS-WGS84-shp.zip",
            "all_geojson_wgs":           "04-All-Features-WGS84.geojson",
            "all_geojson_utm":           f"04-All-Features-{u}.geojson",
            "by_class_dir":              "by-class",
        }
    return {k: v.replace("UTM49N", u) for k, v in EXPORT_FILES.items()}


def by_class_zip_name(cls: str, lang: str = "zh", utm_label: str = "UTM49N") -> str:
    """按类别分包的压缩包名（压缩包内 .shp 仍为纯英文）。"""
    u = str(utm_label or "UTM49N").strip() or "UTM49N"
    if str(lang or "zh").lower().startswith("en"):
        return f"class-{cls}-{u}-shp.zip"
    label = CLASS_LABEL_CN.get(cls, cls)
    return f"分类-{label}-{u}-shp.zip"

# .prj 内容（ArcGIS 靠它识别坐标系，必须与几何真实 CRS 一致）
PRJ_UTM49N = (
    'PROJCS["WGS_1984_UTM_Zone_49N",GEOGCS["GCS_WGS_1984",'
    'DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],'
    'PROJECTION["Transverse_Mercator"],PARAMETER["False_Easting",500000.0],'
    'PARAMETER["False_Northing",0.0],PARAMETER["Central_Meridian",111.0],'
    'PARAMETER["Scale_Factor",0.9996],PARAMETER["Latitude_Of_Origin",0.0],'
    'UNIT["Meter",1.0]]'
)
PRJ_WGS84 = (
    'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
    'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
    'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'
)


def utm_spec_for_epsg(wkid: int) -> dict:
    """按 UTM EPSG 编号（32601..32660 / 32701..32760）返回完整投影元数据。"""
    if not ((32601 <= wkid <= 32660) or (32701 <= wkid <= 32760)):
        wkid = 32649
    zone = wkid % 100
    hemi = "N" if wkid < 32700 else "S"
    label = f"UTM{zone}{hemi}"
    human = f"UTM {zone}{hemi}"
    epsg = f"EPSG:{wkid}"
    if wkid == 32649:
        prj = PRJ_UTM49N
    else:
        try:
            prj = CRS.from_epsg(wkid).to_wkt("WKT1_ESRI")
        except Exception:  # noqa: BLE001
            prj = PRJ_UTM49N
    return {
        "epsg": epsg,
        "wkid": wkid,
        "zone": zone,
        "hemi": hemi,
        "label": label,
        "human": human,
        "stem_suffix": label.lower(),
        "prj": prj,
    }


def _center_lonlat_from_features(features) -> tuple[float, float] | None:
    """从 `build_features` 输出 `[(props, rings)]` 或 GeoJSON feature 列表算外接框中心。"""
    minx = miny = float("inf")
    maxx = maxy = -float("inf")
    for item in features or ():
        if isinstance(item, tuple) and len(item) == 2:
            rings = item[1] or ()
            for ring in rings:
                for pt in ring:
                    if len(pt) >= 2:
                        x, y = float(pt[0]), float(pt[1])
                        minx, maxx = min(minx, x), max(maxx, x)
                        miny, maxy = min(miny, y), max(maxy, y)
        elif isinstance(item, dict):
            for ring in iter_rings(item.get("geometry") or {}):
                for x, y in ring:
                    minx, maxx = min(minx, x), max(maxx, x)
                    miny, maxy = min(miny, y), max(maxy, y)
    if minx == float("inf"):
        return None
    cx, cy = (minx + maxx) / 2.0, (miny + maxy) / 2.0
    if not (math.isfinite(cx) and math.isfinite(cy)) or (cx == 0.0 and cy == 0.0):
        return None
    if abs(cx) > 180.0 or abs(cy) > 90.0:
        return None
    return cx, cy


def resolve_utm_spec(features=None, crs_hint: str | None = None) -> dict:
    """动态解析导出所用 UTM 分带：优先显式 `crs_hint`，否则按要素中心经纬度推导，兜底 UTM 49N。"""
    if isinstance(crs_hint, str) and crs_hint.strip():
        m = re.search(r"EPSG[:/]+(326\d{2}|327\d{2})\b", crs_hint.strip(), re.I)
        if m:
            return utm_spec_for_epsg(int(m.group(1)))
    center = _center_lonlat_from_features(features)
    if center is not None:
        from planting_points import utm_crs_for_lonlat  # 唯一的分带实现，别在这里再抄一份
        return utm_spec_for_epsg(utm_crs_for_lonlat(*center)[1])
    return utm_spec_for_epsg(32649)

# shapefile 字段名上限 10 字符
SHP_FIELDS = [
    ("gap_id", "C", 40),
    ("cls", "C", 16),
    ("cls_label", "C", 24),
    ("area_sqm", "N", 18, 2),
    ("cls_conf", "N", 8, 3),
    ("cls_meth", "C", 24),
]


def log(msg: str) -> None:
    print(msg, flush=True)


def iter_rings(geom: dict):
    """把 Polygon / MultiPolygon 拆成一组「外环」，每环为 [(lon, lat), ...]。"""
    if not geom:
        return
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    if gtype == "Polygon":
        polygons = [coords]
    elif gtype == "MultiPolygon":
        polygons = coords
    else:
        return
    for poly in polygons:
        if not poly:
            continue
        ring = poly[0]  # 外环；本数据无洞，忽略内环
        if len(ring) >= 3:
            yield [(float(x), float(y)) for x, y in ring]


def props_row(p: dict) -> dict:
    return {
        "gap_id": str(p.get("gap_id", "")),
        "cls": str(p.get("class", "uncertain")),
        "cls_label": str(p.get("class_label", CLASS_LABEL_CN.get(
            p.get("class", "uncertain"), ""))),
        "area_sqm": float(p.get("area_sqm") or 0.0),
        "cls_conf": float(p.get("class_confidence") or 0.0),
        "cls_meth": str(p.get("class_method", "")),
    }


def build_features(obj: dict):
    """把任意结果对象转成 `[(props_row, rings)]`。

    单独抽出来是为了让**桌面端**能把「用户人工复核后的要素」直接喂进来 ——
    以前只能从磁盘读文件，编辑结果落不了 Shapefile。

    ⚠️ 两处兼容：
      · `process_image.py` 的整幅结果把要素放在 `blocks[*].gaps` 下，顶层没有 features；
        只读顶层会得到 0 个要素（踩过）。
      · 桌面端传进来的是标准 FeatureCollection（顶层 features）。
    """
    feats = obj.get("features")
    if not feats:
        feats = []
        for b in obj.get("blocks", []):
            feats.extend(b.get("gaps", []))
    out = []
    for f in feats:
        rings = list(iter_rings(f.get("geometry") or {}))
        if not rings:
            continue
        out.append((props_row(f.get("properties") or {}), rings))
    return out


def load_features(path: Path):
    obj = json.loads(path.read_text(encoding="utf-8"))
    return obj, build_features(obj)


def filter_plantable(features, min_area_sqm: float = 0.0):
    """筛选「仅可补种区（Planting Area Only）」要素。

    仅保留 `PLANTABLE_CLASSES`（连片空地 / 株位空缺 / 人工新增），
    剔除道路、水体、办公区、非种植区、林间空隙、不确定、人工排除。
    当 `min_area_sqm > 0` 时，同时跳过面积小于起种门槛的非人工新增要素（U5）。
    """
    thr = max(0.0, float(min_area_sqm or 0.0))
    out = []
    for props, rings in features:
        cls = props.get("cls")
        if cls not in PLANTABLE_CLASSES:
            continue
        if thr > 0.0 and cls != "manual_add" and props.get("source") != "manual":
            if float(props.get("area_sqm") or 0.0) < thr:
                continue
        out.append((props, rings))
    return out


def _close_ring(ring) -> list[list[float]]:
    pts = [[float(x), float(y)] for x, y in ring]
    if len(pts) >= 3 and pts[0] != pts[-1]:
        pts.append(pts[0])
    return pts


def _signed_area(ring: list[list[float]]) -> float:
    """Shoelace 有向面积：> 0 为逆时针（CCW），< 0 为顺时针（CW）。"""
    area = 0.0
    n = len(ring)
    for i in range(n - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        area += x1 * y2 - x2 * y1
    return 0.5 * area


def _orient_ring(ring, *, ccw: bool) -> list[list[float]]:
    """确保环首尾闭合，并按目标绕向排列（RFC 7946 外环 CCW；Esri JSON 外环 CW）。"""
    pts = _close_ring(ring)
    area = _signed_area(pts)
    if (ccw and area < 0) or ((not ccw) and area > 0):
        pts.reverse()
    return pts


def write_geojson_wgs84(features, src_obj: dict, out: Path, *,
                        strict_rfc7946: bool = False,
                        scope: str | None = None) -> None:
    """WGS84 GeoJSON：输出标准 FeatureCollection（几何已是 WGS84）。

    ⚠️ 不能直接把源文件原样落盘 —— 整幅结果的要素藏在 blocks[*].gaps 下，
    ArcGIS 只认顶层 features，原样落盘会得到"0 个要素"。

    当 `strict_rfc7946=True` 时（用于「仅可补种区」）：
      - 省略 RFC 7946 已废弃的 `crs` 字段；
      - 外环强制逆时针（CCW）且首尾闭合，ArcGIS Pro / QGIS / WebGIS 零警告直读。
    """
    if strict_rfc7946:
        fc = {
            "type": "FeatureCollection",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "scope": scope or "planting_area_only",
            "included_classes": list(PLANTABLE_CLASSES),
            "features": [],
        }
    else:
        fc = {
            "type": "FeatureCollection",
            "crs": {"type": "name", "properties": {"name": WGS84}},
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_image": src_obj.get("source_image"),
            "summary": src_obj.get("summary"),
            "features": [],
        }
    for props, rings in features:
        norm = [_orient_ring(r, ccw=True) if strict_rfc7946 else _close_ring(r)
                for r in rings]
        if len(norm) == 1:
            geom = {"type": "Polygon", "coordinates": [norm[0]]}
        else:
            geom = {"type": "MultiPolygon", "coordinates": [[r] for r in norm]}
        fc["features"].append({"type": "Feature", "properties": props, "geometry": geom})
    out.write_text(json.dumps(fc, ensure_ascii=False, indent=1), encoding="utf-8")


def write_esri_json_utm(features, tr, out: Path, *, wkid: int = 32649,
                        lang: str = "zh") -> None:
    """Esri Featureset JSON（动态 UTM，默认 wkid=32649）。

    为什么单独提供这份 JSON：
      - ArcMap 10.x 的 `JSON To Features` 工具**不认 GeoJSON**，只认 Esri JSON；
      - ArcGIS Pro 同样原生支持 Esri JSON，且会直接读取 `spatialReference.wkid`，
        不像 UTM GeoJSON 那样忽略 `crs` 导致坐标跑偏；
      - 外环按 Esri Geometry 规范排列为顺时针（CW）且首尾闭合。
    """
    is_en = str(lang or "zh").lower().startswith("en")
    esri_feats = []
    for idx, (props, rings) in enumerate(features, start=1):
        cw_rings = []
        for ring in rings:
            xs, ys = tr.transform([p[0] for p in ring], [p[1] for p in ring])
            utm_ring = [[round(float(x), 2), round(float(y), 2)]
                        for x, y in zip(xs, ys)]
            cw_rings.append(_orient_ring(utm_ring, ccw=False))
        esri_feats.append({
            "attributes": {
                "OBJECTID": idx,
                "gap_id": props["gap_id"],
                "cls": props["cls"],
                "cls_label": class_label(props["cls"], lang) if is_en else props["cls_label"],
                "area_sqm": round(float(props["area_sqm"]), 2),
                "cls_conf": round(float(props["cls_conf"]), 3),
                "cls_meth": props["cls_meth"],
            },
            "geometry": {
                "rings": cw_rings,
            },
        })

    aliases = (
        {
            "OBJECTID": "OBJECTID",
            "gap_id": "Gap ID",
            "cls": "Class Code",
            "cls_label": "Class Label",
            "area_sqm": "Area (m²)",
            "cls_conf": "Confidence",
            "cls_meth": "Method",
        }
        if is_en
        else {
            "OBJECTID": "OBJECTID",
            "gap_id": "空地编号",
            "cls": "类别代码",
            "cls_label": "类别名称",
            "area_sqm": "面积(平方米)",
            "cls_conf": "置信度",
            "cls_meth": "判据方法",
        }
    )

    doc = {
        "displayFieldName": "gap_id",
        "fieldAliases": aliases,
        "geometryType": "esriGeometryPolygon",
        "spatialReference": {
            "wkid": int(wkid),
            "latestWkid": int(wkid),
        },
        "fields": [
            {"name": "OBJECTID", "type": "esriFieldTypeOID", "alias": aliases["OBJECTID"]},
            {"name": "gap_id", "type": "esriFieldTypeString", "alias": aliases["gap_id"], "length": 64},
            {"name": "cls", "type": "esriFieldTypeString", "alias": aliases["cls"], "length": 32},
            {"name": "cls_label", "type": "esriFieldTypeString", "alias": aliases["cls_label"], "length": 64},
            {"name": "area_sqm", "type": "esriFieldTypeDouble", "alias": aliases["area_sqm"]},
            {"name": "cls_conf", "type": "esriFieldTypeDouble", "alias": aliases["cls_conf"]},
            {"name": "cls_meth", "type": "esriFieldTypeString", "alias": aliases["cls_meth"], "length": 32},
        ],
        "features": esri_feats,
    }
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")


def write_geojson_utm(features, tr, out: Path, *, epsg: str = UTM49N,
                      utm_human: str = "UTM 49N", lang: str = "zh") -> None:
    is_en = str(lang or "zh").lower().startswith("en")
    note = (
        f"Projected to {utm_human} (meters, {epsg}). ArcGIS ignores GeoJSON crs; "
        f"use -shp.zip or Esri JSON (.json) for zero-config ArcGIS overlay."
        if is_en
        else f"几何已投影到 {utm_human}（米，{epsg}）。ArcGIS 导入 GeoJSON 时会忽略 crs，"
             "如需在 ArcGIS 里直接叠加请改用 -shp.zip 或 ArcGIS通用JSON(.json)。"
    )
    fc = {
        "type": "FeatureCollection",
        "crs": {"type": "name", "properties": {"name": epsg}},
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "note": note,
        "features": [],
    }
    for props, rings in features:
        new_rings = []
        for ring in rings:
            xs, ys = tr.transform([p[0] for p in ring], [p[1] for p in ring])
            nr = [[round(x, 2), round(y, 2)] for x, y in zip(xs, ys)]
            if nr[0] != nr[-1]:
                nr.append(nr[0])
            new_rings.append(nr)
        fc["features"].append({
            "type": "Feature",
            "properties": props,
            "geometry": {"type": "Polygon", "coordinates": [new_rings[0]]}
            if len(new_rings) == 1 else
            {"type": "MultiPolygon", "coordinates": [[r] for r in new_rings]},
        })
    out.write_text(json.dumps(fc, ensure_ascii=False, indent=1),
                   encoding="utf-8")


def write_shp_zip(features, out_zip: Path, projected: bool, tr=None,
                  prj: str = PRJ_UTM49N, inner_stem: str | None = None) -> int:
    """写 Shapefile 并打包成 .zip（含 .prj / .cpg）。返回要素数。

    `inner_stem` 指定压缩包内 `.shp/.shx/.dbf/.prj/.cpg` 的纯英文文件名，
    让外层 `.zip` 可以用易懂的中文名，而解压后的 Shapefile 本体绝不因中文路径/
    ZIP 编码在 ArcMap 10.x 或英文系统里乱码。
    """
    stem = inner_stem or out_zip.with_suffix("").name
    tmpdir = out_zip.parent / ("__shp_" + stem)
    tmpdir.mkdir(parents=True, exist_ok=True)

    shp = tmpdir / f"{stem}.shp"
    w = shapefile.Writer(str(shp), shapeType=shapefile.POLYGON, encoding="utf-8")
    for fname, ftype, *rest in SHP_FIELDS:
        w.field(fname, ftype, *rest)

    n = 0
    for props, rings in features:
        parts = []
        for ring in rings:
            if projected and tr is not None:
                xs, ys = tr.transform([p[0] for p in ring], [p[1] for p in ring])
                parts.append([(round(x, 2), round(y, 2)) for x, y in zip(xs, ys)])
            else:
                parts.append([(round(x, 7), round(y, 7)) for x, y in ring])
        if not parts:
            continue
        w.poly(parts)
        w.record(props["gap_id"], props["cls"], props["cls_label"],
                 props["area_sqm"], props["cls_conf"], props["cls_meth"])
        n += 1
    w.close()

    (tmpdir / f"{stem}.prj").write_text(prj, encoding="ascii")
    (tmpdir / f"{stem}.cpg").write_text("UTF-8", encoding="ascii")

    if out_zip.exists():
        out_zip.unlink()
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            f = tmpdir / f"{stem}{ext}"
            if f.exists():
                z.write(f, arcname=f"{stem}{ext}")
    for f in tmpdir.glob("*"):
        f.unlink()
    tmpdir.rmdir()
    return n


# ---------------------------------------------------------------------------
# 补种点位导出（需求 R-P1-7，2026-10-17）
# ---------------------------------------------------------------------------
# Shapefile 字段名上限 10 字符
POINT_SHP_FIELDS = [
    ("point_id", "C", 12),
    ("gap_id", "C", 40),
    ("cls", "C", 20),
    ("lon", "N", 12, 7),
    ("lat", "N", 12, 7),
    ("utm_x", "N", 14, 2),
    ("utm_y", "N", 14, 2),
    ("clearance", "N", 6, 2),
]


def write_points_shp_zip(points, out_zip: Path, projected: bool,
                         prj: str = PRJ_UTM49N,
                         inner_stem: str | None = None) -> int:
    """写点位 Shapefile 并打包成 .zip。projected=True 用 UTM，否则经纬度。"""
    stem = inner_stem or out_zip.with_suffix("").name
    tmpdir = out_zip.parent / ("__shp_" + stem)
    tmpdir.mkdir(parents=True, exist_ok=True)

    shp = tmpdir / f"{stem}.shp"
    w = shapefile.Writer(str(shp), shapeType=shapefile.POINT, encoding="utf-8")
    for fname, ftype, *rest in POINT_SHP_FIELDS:
        w.field(fname, ftype, *rest)

    n = 0
    for p in points:
        if projected:
            w.point(round(p["utm_x"], 2), round(p["utm_y"], 2))
        else:
            w.point(round(p["lon"], 7), round(p["lat"], 7))
        w.record(p["point_id"], p["gap_id"], p["class"], p["lon"], p["lat"],
                 p["utm_x"], p["utm_y"], p["clearance_m"])
        n += 1
    w.close()

    (tmpdir / f"{stem}.prj").write_text(prj, encoding="ascii")
    (tmpdir / f"{stem}.cpg").write_text("UTF-8", encoding="ascii")

    if out_zip.exists():
        out_zip.unlink()
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
            f = tmpdir / f"{stem}{ext}"
            if f.exists():
                z.write(f, arcname=f"{stem}{ext}")
    for f in tmpdir.glob("*"):
        f.unlink()
    tmpdir.rmdir()
    return n


def export_planting_points(src_obj: dict, outdir: Path,
                           clearance_m: float = 0.5,
                           min_area_sqm: float = 0.0,
                           *,
                           lang: str = "zh",
                           utm_spec: dict | None = None,
                           min_trees: int = 0,
                           allow_off_row: bool = False) -> dict:
    """生成补种点位交付物：GeoJSON(×2) / Shapefile(×2) / KML / CSV。

    返回 `planting_points.generate_planting_points` 的结果字典。
    """
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    import planting_points as PP
    from grid_prior import GridModel

    g = src_obj.get("planting_grid") or {}
    if not g.get("plant_pitch_m"):
        raise ValueError("结果里缺少 planting_grid（请先跑 process_image.py）")

    grid = GridModel(
        plant_pitch_m=g["plant_pitch_m"],
        row_pitch_m=g["row_pitch_m"],
        skew_offset_m=g.get("skew_offset_m", g["plant_pitch_m"] / 2.0),
        origin_x_m=g["origin_x_m"],
        origin_y_m=g["origin_y_m"],
        row_azimuth_deg=g["row_azimuth_deg"],
        quality=float(g.get("quality", 0.0)),
        method=str(g.get("method", "")),
        density_per_ha=float(g.get("density_per_ha", 0.0)),
    )

    feats = [f for b in src_obj.get("blocks", []) for f in b.get("gaps", [])]
    if not feats:
        feats = src_obj.get("features") or []
    spec = utm_spec or resolve_utm_spec(feats, crs_hint=PP.grid_crs(g))
    files_map = export_file_names(lang, spec["label"])
    is_en = str(lang or "zh").lower().startswith("en")

    res = PP.generate_planting_points(
        feats, grid, clearance_m=clearance_m, min_area_sqm=min_area_sqm,
        target_crs=spec["epsg"], min_trees=min_trees,
        allow_off_row=allow_off_row,
    )
    pts = res["points"]
    if not pts:
        log("  ⚠️ 没有生成任何补种点位（检查 planting_grid 与需补种类别）")
        return res

    # 1) WGS84 GeoJSON（RFC 7946，ArcGIS Pro / QGIS / WebGIS 直接可用）
    gj_wgs = {
        "type": "FeatureCollection",
        "planting_points_meta": res["grid"],
        "features": [{
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [p["lon"], p["lat"]]},
            "properties": {k: v for k, v in p.items() if k not in ("lon", "lat")},
        } for p in pts],
    }
    (outdir / files_map["points_geojson_wgs"]).write_text(
        json.dumps(gj_wgs, ensure_ascii=False), encoding="utf-8")

    # 2) 动态 UTM GeoJSON（米制坐标）
    gj_utm = {
        "type": "FeatureCollection",
        "crs": {"type": "name", "properties": {
            "name": f"urn:ogc:def:crs:EPSG::{spec['wkid']}"}},
        "planting_points_meta": res["grid"],
        "features": [{
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [p["utm_x"], p["utm_y"]]},
            "properties": {k: v for k, v in p.items() if k not in ("utm_x", "utm_y")},
        } for p in pts],
    }
    (outdir / files_map["points_geojson_utm"]).write_text(
        json.dumps(gj_utm, ensure_ascii=False), encoding="utf-8")

    # 3) Shapefile ×2（内层纯英文 .shp 防 ArcMap 乱码）
    write_points_shp_zip(pts, outdir / files_map["points_shp_wgs"],
                         projected=False, prj=PRJ_WGS84,
                         inner_stem="planting_points_wgs84")
    write_points_shp_zip(pts, outdir / files_map["points_shp_utm"],
                         projected=True, prj=spec["prj"],
                         inner_stem=f"planting_points_{spec['stem_suffix']}")

    # 4) KML（独立 Folder，Google Earth 里可单独开关）
    if is_en:
        kml = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
               '<name>Forest Gap Detection · Planting Points</name>',
               '<description>Field reminder: young palms may exist nearby, verify on site.</description>',
               '<Folder><name>Planting Points</name>',
               '<open>1</open>']
        for p in pts:
            src_code = p.get("source") or "grid"
            kml.append(
                f'<Placemark><name>{p["point_id"]}</name>'
                f'<description>Gap {p["gap_id"]} · {p["class"]} · source={src_code} · '
                f'Clearance {p["clearance_m"]:g} m</description>'
                f'<Point><coordinates>{p["lon"]:.8f},{p["lat"]:.8f},0'
                f'</coordinates></Point></Placemark>')
    else:
        kml = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
               '<name>Forest Gap Detection · 补种放样点位</name>',
               '<description>现场确认提醒：附近可能有小树，现场确认。</description>',
               '<Folder><name>补种放样点位</name>',
               '<open>1</open>']
        src_cn = {"grid": "正格点", "snap": "吸附微调", "slot": "株位"}
        for p in pts:
            src_code = p.get("source") or "grid"
            kml.append(
                f'<Placemark><name>{p["point_id"]}</name>'
                f'<description>缺口 {p["gap_id"]} · {p["class"]} · {src_cn.get(src_code, src_code)} · '
                f'退让 {p["clearance_m"]:g} m</description>'
                f'<Point><coordinates>{p["lon"]:.8f},{p["lat"]:.8f},0'
                f'</coordinates></Point></Placemark>')
    kml += ['</Folder>', '</Document></kml>']
    (outdir / files_map["points_kml"]).write_text("".join(kml), encoding="utf-8")

    # 5) CSV 放样坐标表（手持 GPS / 表格直接导入）
    rows = PP.points_to_csv_rows(pts)
    (outdir / files_map["points_csv"]).write_text(
        "\n".join(",".join(r) for r in rows), encoding="utf-8-sig")

    return res


def _kml_coords(ring) -> str:
    pts = [f"{x:.8f},{y:.8f},0" for x, y in ring]
    if pts[0].split(",")[:2] != pts[-1].split(",")[:2]:
        pts.append(pts[0])
    return " ".join(pts)


def write_kml(features, out: Path, *, lang: str = "zh") -> tuple[int, int]:
    """写 KML：按类别分 Folder。返回 (placemark 数, folder 数)。"""
    is_en = str(lang or "zh").lower().startswith("en")
    by_class: dict[str, list] = {}
    for props, rings in features:
        by_class.setdefault(props["cls"], []).append((props, rings))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2">',
        "<Document>",
        "<name>Oil Palm Planting Gaps</name>" if is_en else "<name>油棕园需补种空地分布</name>",
    ]
    styles = {
        "vacant_slot": "ff0000ff", "alley_gap": "ff00a5ff",
        "open_patch": "ff00ffff", "uncertain": "ff808080",
        "road": "ff646464", "water": "ffff0000", "office": "ff00ffff",
        "manual_add": "ff94b800", "manual_exclude": "ff726e63",
    }
    for cls, color in styles.items():
        lines += [
            f'<Style id="s_{cls}">',
            "<LineStyle><color>ff000000</color><width>1</width></LineStyle>",
            f"<PolyStyle><color>{color}</color></PolyStyle>",
            "</Style>",
        ]

    pm = 0
    folder = 0
    for cls in CLASS_ORDER:
        if cls not in by_class:
            continue
        folder += 1
        label = class_label(cls, lang)
        folder_name = f"{label} ({len(by_class[cls])})" if is_en else f"{label}（{len(by_class[cls])}）"
        lines += [f"<Folder><name>{folder_name}</name>"]
        for props, rings in by_class[cls]:
            pm += 1
            for ring in rings:
                desc = (
                    f"Area {props['area_sqm']:.1f} m²; Method {props['cls_meth']}; Confidence {props['cls_conf']:.2f}"
                    if is_en
                    else f"面积 {props['area_sqm']:.1f} m²；判据 {props['cls_meth']}；置信度 {props['cls_conf']:.2f}"
                )
                lines += [
                    "<Placemark>",
                    f"<name>{label} {props['gap_id']}</name>",
                    f"<description>{desc}</description>",
                    f'<styleUrl>#s_{cls}</styleUrl>',
                    "<Polygon><outerBoundaryIs><LinearRing><coordinates>",
                    _kml_coords(ring),
                    "</coordinates></LinearRing></outerBoundaryIs></Polygon>",
                    "</Placemark>",
                ]
        lines.append("</Folder>")
    lines += ["</Document>", "</kml>"]
    out.write_text("\n".join(lines), encoding="utf-8")
    return pm, folder


# 文件用途说明表（用于生成 `00-文件用途说明.md`）
# 字段：(文件名键, 坐标系, 包含范围, 适用软件与用途)
_README_FILE_META = [
    ("readme_md", "—", "说明文档", "本说明文件：快速查清每个文件给谁用、ArcGIS 怎么导入"),
    ("report_html", "—", "全部汇总", "给主管审阅 / 签字：浏览器双击打开，按 Ctrl+P 打印或存为 A4 PDF"),
    ("planting_area_shp_utm", "UTM 49N (米)", "★ 仅可补种区", "ArcGIS Pro / ArcMap 10.x 最稳首选：解压后拖入 .shp 零配置对齐影像（内含纯英文文件名防乱码）"),
    ("planting_area_esri_utm", "UTM 49N (米)", "★ 仅可补种区", "ArcGIS 通用 Esri JSON：ArcMap 10.x 与 ArcGIS Pro 的「JSON To Features」工具均可零配置直读并自动识别 UTM 49N"),
    ("planting_area_geojson_wgs", "WGS84 (经纬度)", "★ 仅可补种区", "标准 GeoJSON (RFC 7946)：ArcGIS Pro / ArcGIS Online / QGIS / 网页地图直接打开（旧版 ArcMap 10.x 请改用上面两份）"),
    ("points_csv", "WGS84 + UTM 49N", "补种放样点", "现场施工首选：手持 GPS / 大疆遥控器 / Excel 直接导入，一行一个补种坑位"),
    ("points_kml", "WGS84 (经纬度)", "补种放样点", "手机奥维互动地图 / Google Earth 打开，可直接导航到每个补种坑位"),
    ("points_shp_utm", "UTM 49N (米)", "补种放样点", "ArcGIS 放样点图层（米制投影，自带 .prj，零配置叠加）"),
    ("points_shp_wgs", "WGS84 (经纬度)", "补种放样点", "ArcGIS / QGIS 放样点图层（经纬度版，自带 .prj）"),
    ("points_geojson_wgs", "WGS84 (经纬度)", "补种放样点", "放样点标准 GeoJSON（ArcGIS Pro / QGIS / WebGIS）"),
    ("points_geojson_utm", "UTM 49N (米)", "补种放样点", "放样点米制 GeoJSON（⚠️ ArcGIS 导入会忽略 crs，请优先用 -shp.zip 或 WGS84 版）"),
    ("all_csv", "WGS84 (中心点)", "全部地物", "全部地块明细表（含编号、类别、面积、中心坐标、人工修改标记），Excel 直接打开"),
    ("all_kml", "WGS84 (经纬度)", "全部地物", "Google Earth / 奥维查看全部类别（按类别分好文件夹，可逐层开关）"),
    ("all_shp_utm", "UTM 49N (米)", "全部地物", "全部类别完整存档 Shapefile（ArcGIS Pro / ArcMap 零配置打开）"),
    ("all_shp_wgs", "WGS84 (经纬度)", "全部地物", "全部类别完整存档 Shapefile（WGS84 经纬度版）"),
    ("all_geojson_wgs", "WGS84 (经纬度)", "全部地物", "全部类别标准 GeoJSON（ArcGIS Pro / QGIS 存档用；只看可补种区请用 02-仅可补种区-*）"),
    ("all_geojson_utm", "UTM 49N (米)", "全部地物", "全部类别米制 GeoJSON（⚠️ ArcGIS 导入会忽略 crs，需手动 Define Projection 为 EPSG:32649）"),
]


_README_FILE_META_EN = [
    ("readme_md", "—", "Guide", "This guide: who uses each file and how to import into ArcGIS"),
    ("report_html", "—", "Executive Summary", "For management sign-off: double-click in browser and press Ctrl+P for A4 PDF"),
    ("planting_area_shp_utm", "{utm_human} (m)", "★ Planting Area Only", "Best choice for ArcGIS Pro / ArcMap 10.x: unzip and drag .shp onto imagery (zero-config)"),
    ("planting_area_esri_utm", "{utm_human} (m)", "★ Planting Area Only", "Universal Esri JSON: works with JSON To Features in both ArcMap 10.x and ArcGIS Pro ({epsg})"),
    ("planting_area_geojson_wgs", "WGS84 (Lon/Lat)", "★ Planting Area Only", "Standard RFC 7946 GeoJSON: ArcGIS Pro / ArcGIS Online / QGIS / WebGIS"),
    ("points_csv", "WGS84 + {utm_human}", "Planting Points", "Field crew first choice: direct import into handheld GPS / DJI controller / Excel"),
    ("points_kml", "WGS84 (Lon/Lat)", "Planting Points", "Open in Google Earth / mobile GIS apps to navigate to each planting spot"),
    ("points_shp_utm", "{utm_human} (m)", "Planting Points", "ArcGIS planting points shapefile (metric projection with .prj)"),
    ("points_shp_wgs", "WGS84 (Lon/Lat)", "Planting Points", "ArcGIS / QGIS planting points shapefile (WGS84 lon/lat with .prj)"),
    ("points_geojson_wgs", "WGS84 (Lon/Lat)", "Planting Points", "Planting points RFC 7946 GeoJSON (ArcGIS Pro / QGIS / WebGIS)"),
    ("points_geojson_utm", "{utm_human} (m)", "Planting Points", "Metric GeoJSON (ArcGIS ignores GeoJSON crs; prefer -shp.zip or WGS84)"),
    ("all_csv", "WGS84 (Centroid)", "All Features", "Full feature attribute table (ID, class, area, centroid, audit flags) for Excel"),
    ("all_kml", "WGS84 (Lon/Lat)", "All Features", "View all classes in Google Earth with per-class folders"),
    ("all_shp_utm", "{utm_human} (m)", "All Features", "Full archive Shapefile in {utm_human} for ArcGIS Pro / ArcMap"),
    ("all_shp_wgs", "WGS84 (Lon/Lat)", "All Features", "Full archive Shapefile in WGS84"),
    ("all_geojson_wgs", "WGS84 (Lon/Lat)", "All Features", "Full archive GeoJSON (for planting areas only, use 02-Planting-Area-Only-*)"),
    ("all_geojson_utm", "{utm_human} (m)", "All Features", "Metric archive GeoJSON (requires Define Projection to {epsg} in ArcGIS)"),
]


def _fmt_ha(area_sqm: float) -> str:
    ha = max(0.0, float(area_sqm)) / 10000.0
    if ha <= 0.0:
        return "0.00 ha"
    return f"{ha:.3f} ha" if ha < 0.1 else f"{ha:.2f} ha"


def write_export_readme(
    outdir: Path,
    *,
    all_features,
    plantable_features,
    generated_files: list[Path],
    points_total: int = 0,
    clearance_m: float = 0.5,
    image_name: str = "",
    target_density: float = 150.0,
    min_plant_area_sqm: float = 0.0,
    below_threshold_count: int = 0,
    below_threshold_sqm: float = 0.0,
    lang: str = "zh",
    utm_spec: dict | None = None,
    points_by_source: dict | None = None,
    allow_off_row: bool = False,
    threshold_density: float | None = None,
    threshold_basis: str = "design",
) -> Path:
    """在交付包根目录生成说明文件（中文 `00-文件用途说明.md` / 英文 `00-README.md`）。

    `threshold_density`：起种门槛「株 ↔ 面积」实际换算用的密度（前端默认按检测格网实测密度）；
    不传则按设计密度 `target_density`。`threshold_basis`：`grid` / `design`，写进说明里。
    """
    spec = utm_spec or utm_spec_for_epsg(32649)
    utm_label = spec["label"]
    utm_human = spec["human"]
    utm_epsg = spec["epsg"]
    utm_wkid = spec["wkid"]
    is_en = str(lang or "zh").lower().startswith("en")
    files_map = export_file_names(lang, utm_label)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    all_area = sum(p["area_sqm"] for p, _ in all_features)
    plant_area = sum(p["area_sqm"] for p, _ in plantable_features)
    density = max(50.0, min(300.0, float(target_density or 150.0)))
    min_area = max(0.0, float(min_plant_area_sqm or 0.0))
    # 门槛株数必须按「门槛实际换算用的密度」反推，与界面一致（2026-12-02）
    thr_density = (
        max(50.0, min(300.0, float(threshold_density)))
        if threshold_density and float(threshold_density) > 0
        else density
    )
    thr_is_grid = str(threshold_basis or "").lower() == "grid" and threshold_density is not None
    min_trees = max(1, round((min_area / 10000.0) * thr_density)) if min_area > 0 else 1
    thr_note_en = f"converted at {'detected grid' if thr_is_grid else 'target density'} {thr_density:g} trees/ha"
    thr_note_zh = f"按{'检测格网实测' if thr_is_grid else '设计密度'} {thr_density:g} 株/ha 换算"

    # 收集实际生成的文件（按相对路径）
    rel_set = set()
    by_class_files: list[str] = []
    by_class_prefix = files_map["by_class_dir"] + "/"
    for p in generated_files:
        try:
            rel = p.relative_to(outdir).as_posix()
        except ValueError:
            rel = p.name
        rel_set.add(rel)
        if rel.startswith(by_class_prefix):
            by_class_files.append(rel)
    rel_set.add(files_map["readme_md"])

    if is_en:
        threshold_desc = (
            f"≥ {min_trees} trees / {_fmt_ha(min_area)} ({min_area:,.1f} m², {thr_note_en})"
            if min_area > 0
            else "No minimum (includes single-tree gaps)"
        )
        lines: list[str] = [
            "# Deliverable Bundle Guide",
            "",
            f"- **Exported At**: {now_str}",
        ]
        if image_name:
            lines.append(f"- **Source Imagery**: `{image_name}`")
        lines += [
            f"- **Projected CRS**: `{utm_epsg}` ({utm_human})",
            f"- **Target Planting Density**: 1 ha = {density:g} trees ({10000.0 / density:.2f} m²/tree)",
        ]
        if thr_is_grid:
            lines.append(
                f"- **Detected Grid Density**: 1 ha = {thr_density:g} trees ({10000.0 / thr_density:.2f} m²/tree; "
                "the minimum threshold is converted with it, same grid as the planting points)"
            )
        lines += [
            f"- **Min. Planting Threshold**: {threshold_desc}",
            f"- **Planting Area Only**: **{len(plantable_features):,} gaps / {_fmt_ha(plant_area)} ({plant_area:,.1f} m²)** "
            "(includes Vacant Slot + Open Patch + Manual Add; excludes roads, water, offices, undeveloped, alley gaps, uncertain, and manual exclusions)",
        ]
        if min_area > 0 and below_threshold_count > 0:
            lines.append(
                f"- **Below Min. Threshold (excluded from planting)**: {below_threshold_count:,} gaps / "
                f"{_fmt_ha(below_threshold_sqm)} ({below_threshold_sqm:,.1f} m²; still preserved in `04-All-Features-*`)"
            )
        by_src_txt = ""
        if points_by_source:
            by_src_txt = (
                f"; grid {points_by_source.get('grid', 0):,} + "
                f"snap {points_by_source.get('snap', 0):,} + "
                f"slot {points_by_source.get('slot', 0):,}"
            )
        row_mode_en = (
            "Allow off-row snap (≤2.2 m)" if allow_off_row
            else "Strict row-aligned (0 m off-row)"
        )
        lines += [
            f"- **All Features (Full Archive)**: {len(all_features):,} polygons / {_fmt_ha(all_area)} ({all_area:,.1f} m²)",
            f"- **Planting Points**: {points_total:,} points (edge clearance {clearance_m:g} m · {row_mode_en}{by_src_txt}; verify on site for young palms)",
            "",
            "---",
            "",
            "## 1. Quick Pick by Role",
            "",
            "| Goal | File to Use |",
            "|---|---|",
        ]
        if files_map["report_html"] in rel_set:
            lines.append(
                f"| **Management Review / Print Sign-off** | `{files_map['report_html']}` (open in browser, `Ctrl+P` to save A4 PDF) |"
            )
        lines += [
            f"| **ArcGIS Pro / ArcMap 10.x (Zero-config Planting Area)** | `{files_map['planting_area_shp_utm']}` (unzip and drag `.shp` onto imagery) |",
            f"| **ArcGIS JSON (ArcMap 10.x & Pro)** | `{files_map['planting_area_esri_utm']}` (run `JSON To Features`, auto-reads `{utm_epsg}`) |",
            f"| **ArcGIS Pro / QGIS / WebGIS GeoJSON** | `{files_map['planting_area_geojson_wgs']}` (RFC 7946 WGS84) |",
        ]
        if files_map["points_csv"] in rel_set:
            lines.append(
                f"| **Field Crew / Handheld GPS Stakeout** | `{files_map['points_csv']}` (Excel/GPS) or `{files_map['points_kml']}` (Google Earth) |"
            )
        lines += [
            f"| **Full Archive (all classes)** | `04-All-Features-*` and `{files_map['by_class_dir']}/` |",
            "",
            "---",
            "",
            "## 2. Full File Manifest",
            "",
            "| File | CRS | Scope | Purpose & Recommended Software |",
            "|---|---|---|---|",
        ]
        for key, crs_tpl, scope_label, desc_tpl in _README_FILE_META_EN:
            fname = files_map[key]
            if fname in rel_set:
                crs_label = crs_tpl.format(utm_human=utm_human, epsg=utm_epsg)
                desc = desc_tpl.format(utm_human=utm_human, epsg=utm_epsg)
                lines.append(f"| `{fname}` | {crs_label} | {scope_label} | {desc} |")
        if by_class_files:
            lines.append(
                f"| `{files_map['by_class_dir']}/` ({len(by_class_files)} `.zip` files) | {utm_human} (m) | Per Class | "
                "Individual ArcGIS Shapefile zips per feature class |"
            )
        lines += [
            "",
            "---",
            "",
            "## 3. ArcGIS Import Notes",
            "",
            "| Format | ArcGIS Pro / Online | ArcMap 10.x | Notes |",
            "|---|---|---|---|",
            f"| `*-{utm_label}-shp.zip` (Shapefile) | ✅ Ready | ✅ Ready | **Recommended**. Unzip all `.shp/.shx/.dbf/.prj/.cpg` into one folder before loading. |",
            f"| `*-EsriJSON-{utm_label}.json` (Esri JSON) | ✅ Ready | ✅ Ready | Use `Conversion Tools → JSON → JSON To Features`; embeds `wkid={utm_wkid}`. |",
            "| `*-WGS84.geojson` (RFC 7946 GeoJSON) | ✅ Ready | ❌ Unsupported | Direct Add Data in ArcGIS Pro / QGIS; ArcMap 10.x should use Shapefile or Esri JSON above. |",
            f"| `*-{utm_label}.geojson` (Metric GeoJSON) | ⚠️ Offset risk | ❌ Unsupported | ArcGIS ignores GeoJSON `crs`; run `Define Projection` to `{utm_epsg}` or use `-shp.zip`. |",
            "",
            "### Attribute Fields",
            "",
            "- `gap_id`: Unique gap polygon identifier",
            "- `cls` / `cls_label`: Class code and readable label (`open_patch`, `vacant_slot`, `manual_add`, etc.)",
            f"- `area_sqm`: Area in square meters ({utm_human})",
            "- `cls_conf`: Classifier confidence (0–1)",
            "- `cls_meth`: Classification rule/method",
            "",
        ]
        out = outdir / files_map["readme_md"]
        out.write_text("\n".join(lines), encoding="utf-8")
        return out

    lines = [
        "# 交付包文件用途说明",
        "",
        f"- **导出时间**：{now_str}",
    ]
    if image_name:
        lines.append(f"- **源影像**：`{image_name}`")
    threshold_desc = (
        f"≥ {min_trees} 株 / {_fmt_ha(min_area)}（{min_area:,.1f} m²，{thr_note_zh}）"
        if min_area > 0
        else "不限（含单株空缺）"
    )
    lines += [
        f"- **投影坐标系**：`{utm_epsg}`（{utm_human}）",
        f"- **设计种植密度**：1 ha = {density:g} 株（单株理论占地 {10000.0 / density:.2f} m²）",
    ]
    if thr_is_grid:
        lines.append(
            f"- **检测格网实测密度**：1 ha = {thr_density:g} 株（单株 {10000.0 / thr_density:.2f} m²；"
            "起种门槛按它换算，与放样点同一张格网）"
        )
    lines += [
        f"- **最小起种门槛**：{threshold_desc}",
        f"- **仅可补种区（Planting Area Only）**：**{len(plantable_features):,} 块 / {_fmt_ha(plant_area)}（{plant_area:,.1f} m²）**"
        "（仅含：株位空缺 + 连片空地 + 人工新增；已排除道路、水体、办公区、非种植区、林间空隙、不确定、人工排除）",
    ]
    if min_area > 0 and below_threshold_count > 0:
        lines.append(
            f"- **低于起种规模（未计入本次补种）**：{below_threshold_count:,} 块 / "
            f"{_fmt_ha(below_threshold_sqm)}（{below_threshold_sqm:,.1f} m²；仍完整保留在 `04-全部地物-*` 中）"
        )
    by_src_txt = ""
    if points_by_source:
        by_src_txt = (
            f"；正格点 {points_by_source.get('grid', 0):,} + "
            f"边缘吸附 {points_by_source.get('snap', 0):,} + "
            f"单株空缺 {points_by_source.get('slot', 0):,}"
        )
    row_mode_zh = (
        "允许脱离树行（吸附 ≤2.2 m）" if allow_off_row
        else "严格对行（0 m 偏离，仅正格点）"
    )
    lines += [
        f"- **全部地物（完整存档）**：{len(all_features):,} 块 / {_fmt_ha(all_area)}（{all_area:,.1f} m²）",
        f"- **补种放样点**：{points_total:,} 个（退让 {clearance_m:g} m · {row_mode_zh}{by_src_txt}；现场施工前请确认附近无已种小树）",
        "",
        "---",
        "",
        "## 一、按角色快速拿文件（大部分情况只需拿 1~3 个）",
        "",
        "| 你想做什么 | 直接拿这个文件 |",
        "|---|---|",
    ]
    if files_map["report_html"] in rel_set:
        lines.append(
            f"| **给主管汇报 / 签字打印** | `{files_map['report_html']}`（双击浏览器打开，`Ctrl+P` 存 PDF） |"
        )
    lines += [
        f"| **ArcGIS（Pro 或 ArcMap 10.x）看可补种地块（最稳零配置）** | `{files_map['planting_area_shp_utm']}`（解压后把 `.shp` 拖进地图即可对齐影像） |",
        f"| **ArcGIS 导入可补种 JSON（同时兼容 ArcMap 10.x 与 Pro）** | `{files_map['planting_area_esri_utm']}`（在 ArcGIS 跑 `JSON To Features`，自动识别 {utm_human}） |",
        f"| **ArcGIS Pro / QGIS / 网页地图导入标准 GeoJSON** | `{files_map['planting_area_geojson_wgs']}`（标准 RFC 7946，WGS84 经纬度） |",
    ]
    if files_map["points_csv"] in rel_set:
        lines.append(
            f"| **下地施工 / 手持 GPS 找补种坑位** | `{files_map['points_csv']}`（Excel/GPS）或 `{files_map['points_kml']}`（手机奥维 / Google Earth） |"
        )
    lines += [
        f"| **完整存档（包含道路、水体、不可种植等全部类别）** | `04-全部地物-*` 与 `{files_map['by_class_dir']}/` 目录 |",
        "",
        "---",
        "",
        "## 二、本次导出的全部文件清单",
        "",
        "| 文件名 | 坐标系 | 包含范围 | 用途与推荐软件 |",
        "|---|---|---|---|",
    ]

    for key, crs_label, scope_label, desc in _README_FILE_META:
        fname = files_map[key]
        if fname in rel_set:
            c_txt = crs_label.replace("UTM 49N", utm_human)
            d_txt = desc.replace("UTM 49N", utm_human).replace("EPSG:32649", utm_epsg)
            lines.append(f"| `{fname}` | {c_txt} | {scope_label} | {d_txt} |")

    if by_class_files:
        lines.append(
            f"| `{files_map['by_class_dir']}/`（共 {len(by_class_files)} 个 `.zip`） | {utm_human} (米) | 按单类拆分 | "
            "每个地物类别单独一个 ArcGIS Shapefile 压缩包（例如只看道路或只看连片空地），压缩包内 `.shp` 为纯英文名防乱码 |"
        )

    lines += [
        "",
        "---",
        "",
        "## 三、ArcGIS 导入避坑指南（重要）",
        "",
        "| 文件类型 | ArcGIS Pro / Online | 旧版 ArcMap 10.x | 注意事项 |",
        "|---|---|---|---|",
        f"| `*-{utm_label}-shp.zip`（Shapefile） | ✅ 直接可用 | ✅ 直接可用 | **最稳首选**。务必把压缩包里的 `.shp/.shx/.dbf/.prj/.cpg` 解压到同一文件夹再加载。包内文件名为纯英文，防止老版 ArcMap 乱码。 |",
        f"| `*-ArcGIS通用JSON-{utm_label}.json`（Esri JSON） | ✅ 直接可用 | ✅ 直接可用 | 使用工具箱 `Conversion Tools → JSON → JSON To Features` 导入；文件内置 `wkid={utm_wkid}`，**无需手动指定坐标系**。 |",
        "| `*-WGS84.geojson`（标准 GeoJSON） | ✅ 直接可用 | ❌ 默认不支持 | 符合 RFC 7946（WGS84 经纬度）。ArcGIS Pro 可直接 Add Data 或用 `JSON To Features`（选 GeoJSON）；ArcMap 10.x 默认只认 Esri JSON，请改用上面两份。 |",
        f"| `*-{utm_label}.geojson`（米制 GeoJSON） | ⚠️ 坐标会跑偏 | ❌ 不支持 | ArcGIS 读 GeoJSON 时会**忽略 `crs` 字段**，把米制坐标当经纬度处理。若导入后跑偏或挤成直线，需手动 `Define Projection` 为 `{utm_epsg}`（{utm_human}）；建议优先用 `-shp.zip` 或 `ArcGIS通用JSON`。 |",
        "| 软件目录 `output/*-gaps.geojson`（内部结果） | ❌ 不可用 | ❌ 不可用 | 这是桌面端内部数据格式（要素嵌套在 `blocks[].gaps` 下，顶层无 `features`），**不要直接拿去导入 GIS**，请一律使用本交付包里的文件。 |",
        "",
        "### 字段说明（属性表）",
        "",
        "- `gap_id`：空地唯一编号",
        "- `cls` / `cls_label`：类别代码与中文名（如 `open_patch`=连片空地、`vacant_slot`=株位空缺、`manual_add`=人工新增）",
        f"- `area_sqm`：面积（平方米，{utm_human} 精确计算）",
        "- `cls_conf`：算法分类置信度（0~1）",
        "- `cls_meth`：分类判据来源",
        "",
    ]

    out = outdir / files_map["readme_md"]
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    try:
        from check_baseline import BASELINE_FILENAME, resolve_baseline_gaps
        _found = resolve_baseline_gaps(warn=True)
        _default_in = str(_found) if _found else f"output/_baseline/{BASELINE_FILENAME}"
    except ImportError:
        _default_in = next(
            (p for p in (
                "output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson",
                "output/_baseline/wgr17-final-gaps.geojson",
                "output/wgr17-final-gaps.geojson",
            ) if Path(p).exists()),
            "output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson",
        )
    ap = argparse.ArgumentParser(description="生成 ArcGIS / Google Earth 交付包")
    ap.add_argument("--input", default=_default_in,
                    help="整幅 GeoJSON（process_image.py 产出；默认冻结测试基线 output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson，"
                         "原默认的 wgr17-full-gaps.geojson 是 10-14 的实验结果，已归档到 output/_archive/）")
    ap.add_argument("--outdir", default="output/arcgis", help="输出目录")
    ap.add_argument("--clearance-m", type=float, default=0.5,
                    help="补种点位的排坑退让距离（米）。默认 0.5 —— 依据见 "
                         "desktop/src/lib/estimate.ts 的 DEFAULT_GRID 注释"
                         "（open_patch 边界是树冠叶尖外缘，已距树干约 4.2 m）")
    ap.add_argument("--min-plant-area", type=float, default=0.0,
                    help="最小起种门槛面积（m²，默认 0 不筛小块），仅作用于 02-仅可补种区 与 03-补种放样点")
    ap.add_argument("--target-density", type=float, default=150.0,
                    help="目标种植密度（株/公顷，默认 150）")
    ap.add_argument("--lang", choices=["zh", "en"], default="zh",
                    help="交付包语言（zh=中文，en=英文，默认 zh）")
    ap.add_argument("--no-points", action="store_true", help="不生成补种点位图层")
    args = ap.parse_args()

    src = Path(args.input)
    if not src.exists():
        log(f"[错误] 找不到输入文件：{src}")
        log("       请先跑 scripts/process_image.py 生成整幅结果。")
        return 2

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    src_obj, features = load_features(src)
    min_plant_area = max(0.0, float(args.min_plant_area or 0.0))
    plantable_all = filter_plantable(features, min_area_sqm=0.0)
    plantable = filter_plantable(features, min_area_sqm=min_plant_area)
    below_count = max(0, len(plantable_all) - len(plantable))
    below_sqm = max(0.0, sum(p["area_sqm"] for p, _ in plantable_all) - sum(p["area_sqm"] for p, _ in plantable))
    total_area = sum(p["area_sqm"] for p, _ in features)
    plant_area = sum(p["area_sqm"] for p, _ in plantable)
    from planting_points import grid_crs as _grid_crs
    grid_crs = _grid_crs(src_obj.get("planting_grid") or None)
    utm_spec = resolve_utm_spec(features, crs_hint=grid_crs)
    files_map = export_file_names(args.lang, utm_spec["label"])
    log(f"读取 {src}：共 {len(features)} 个要素（{total_area:,.1f} m²），"
        f"其中仅可补种区 {len(plantable)} 块（{plant_area:,.1f} m²），"
        f"投影 {utm_spec['epsg']} ({utm_spec['human']})")

    tr = Transformer.from_crs(WGS84, utm_spec["epsg"], always_xy=True)
    generated: list[Path] = []

    def track(p: Path) -> Path:
        if p.exists():
            generated.append(p)
        return p

    # 0) ★ 仅可补种区（Planting Area Only）
    p_gj = outdir / files_map["planting_area_geojson_wgs"]
    write_geojson_wgs84(plantable, src_obj, p_gj, strict_rfc7946=True)
    track(p_gj)
    log(f"  ✓ {p_gj.name}（{len(plantable)} 要素，RFC 7946）")

    p_esri = outdir / files_map["planting_area_esri_utm"]
    write_esri_json_utm(plantable, tr, p_esri, wkid=utm_spec["wkid"], lang=args.lang)
    track(p_esri)
    log(f"  ✓ {p_esri.name}（{len(plantable)} 要素，Esri JSON {utm_spec['label']}）")

    p_shp = outdir / files_map["planting_area_shp_utm"]
    n_p = write_shp_zip(plantable, p_shp, projected=True, tr=tr,
                        prj=utm_spec["prj"], inner_stem=f"planting_area_{utm_spec['stem_suffix']}")
    track(p_shp)
    log(f"  ✓ {p_shp.name}（{n_p} 要素）")

    # 1) 全量双坐标系 GeoJSON
    p_all_wgs = outdir / files_map["all_geojson_wgs"]
    write_geojson_wgs84(features, src_obj, p_all_wgs)
    track(p_all_wgs)
    log(f"  ✓ {p_all_wgs.name}")

    p_all_utm = outdir / files_map["all_geojson_utm"]
    write_geojson_utm(features, tr, p_all_utm, epsg=utm_spec["epsg"],
                      utm_human=utm_spec["human"], lang=args.lang)
    track(p_all_utm)
    log(f"  ✓ {p_all_utm.name}")

    # 2) 全量 Shapefile ×2
    p_shp_wgs = outdir / files_map["all_shp_wgs"]
    n1 = write_shp_zip(features, p_shp_wgs, projected=False, prj=PRJ_WGS84,
                       inner_stem="gaps_all_wgs84")
    track(p_shp_wgs)
    log(f"  ✓ {p_shp_wgs.name}（{n1} 要素）")

    p_shp_utm = outdir / files_map["all_shp_utm"]
    n2 = write_shp_zip(features, p_shp_utm, projected=True, tr=tr,
                       prj=utm_spec["prj"], inner_stem=f"gaps_all_{utm_spec['stem_suffix']}")
    track(p_shp_utm)
    log(f"  ✓ {p_shp_utm.name}（{n2} 要素）")

    # 3) KML
    p_kml = outdir / files_map["all_kml"]
    pm, folder = write_kml(features, p_kml, lang=args.lang)
    track(p_kml)
    log(f"  ✓ {p_kml.name}（{pm} Placemark / {folder} Folder）")

    # 4) 按类别拆分
    by_class_dir = outdir / files_map["by_class_dir"]
    by_class_dir.mkdir(exist_ok=True)
    by_class: dict[str, list] = {}
    for props, rings in features:
        by_class.setdefault(props["cls"], []).append((props, rings))
    log("  按类别拆分：")
    for cls in CLASS_ORDER:
        if cls not in by_class:
            continue
        sub = by_class[cls]
        z = by_class_dir / by_class_zip_name(cls, lang=args.lang, utm_label=utm_spec["label"])
        m = write_shp_zip(sub, z, projected=True, tr=tr, prj=utm_spec["prj"],
                          inner_stem=f"gaps_{cls}_{utm_spec['stem_suffix']}")
        track(z)
        area = sum(p["area_sqm"] for p, _ in sub)
        log(f"    - {cls:<14} {m:>4} 要素  {area:>12,.1f} m²  → {z.name}")

    # 5) 补种点位（R-P1-7，2026-10-17）
    points_total = 0
    if not args.no_points:
        log("  补种点位：")
        try:
            pr = export_planting_points(src_obj, outdir,
                                        clearance_m=args.clearance_m,
                                        min_area_sqm=min_plant_area,
                                        lang=args.lang,
                                        utm_spec=utm_spec)
            if pr["points"]:
                points_total = int(pr["total"])
                for key in (
                    "points_geojson_wgs", "points_geojson_utm",
                    "points_shp_wgs", "points_shp_utm",
                    "points_kml", "points_csv",
                ):
                    track(outdir / files_map[key])
                log(f"    - 共 {pr['total']} 个点位"
                    f"（网格排坑 {pr['by_source']['grid']} + 株位 {pr['by_source']['slot']}）"
                    f"，退让 {args.clearance_m:g} m")
                if pr["skipped_narrow"]:
                    log(f"    - 窄条提示：{len(pr['skipped_narrow'])} 块空地退让后放不下格点")
        except Exception as e:  # noqa: BLE001
            log(f"    ⚠️ 补种点位生成失败（其余交付物不受影响）：{e}")

    # 6) 文件用途说明 Markdown
    readme = write_export_readme(
        outdir,
        all_features=features,
        plantable_features=plantable,
        generated_files=generated,
        points_total=points_total,
        clearance_m=args.clearance_m,
        image_name=Path(str(src_obj.get("source_image") or "")).name,
        target_density=float(args.target_density or 150.0),
        min_plant_area_sqm=min_plant_area,
        below_threshold_count=below_count,
        below_threshold_sqm=below_sqm,
        lang=args.lang,
        utm_spec=utm_spec,
    )
    log(f"  ✓ {readme.name}")

    log(f"\n完成。交付包目录：{outdir}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
