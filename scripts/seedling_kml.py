"""GPS 小苗点位（KML / KMZ / GeoJSON）解析、按当前区块自动裁切与安全区融合工具（ADR 0002 · Slice B3）。

为什么需要按区块自动裁切？
--------------------------
现场 Garmin 手持 GPS 导出的 KML（如 `20261124_WGR_Tree.kml`）往往把整个种植园多个 Block
的巡检点混放在同一个 `<Folder><name>Waypoints</name>` 下，点位本身不带 Block 字段。
用户无需在 Google Earth 或 ArcGIS 里手工拆分文件：只要把整园 KML 直接导入，本模块会自动按
**当前影像有效范围（及可选 ROI）+ 12 m 边缘缓冲**筛选出属于当前区块的小苗点，其余区块点位
自动忽略并透明回报数量。

CLI 独立用法（也可顺手把整园 KML 裁成单区块 KML 供 ArcGIS/Google Earth 使用）：
    .venv/Scripts/python.exe scripts/seedling_kml.py --selftest
    .venv/Scripts/python.exe scripts/seedling_kml.py \\
        --input "drone data/GPS Point/20261124_WGR_Tree.kml" \\
        --clip-to "drone data/WGR15/WGR15.tif" \\
        --out "output/wgr15/wgr15-seedlings.kml"
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from xml.sax.saxutils import escape as xml_escape

import numpy as np
from pyproj import Transformer
from scipy.spatial import cKDTree
from shapely.geometry import Point, box
from shapely.ops import transform as shp_transform
from shapely.prepared import prep

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))


@dataclass(frozen=True)
class SeedlingPoint:
    """单株现场 GPS 小苗记录（WGS84 经纬度）。"""

    lon: float
    lat: float
    name: str = ""
    description: str = ""


def _local_tag(tag: str) -> str:
    """剥离 XML 命名空间前缀，兼容标准 KML 2.2 / 无命名空间 / 第三方导出变体。"""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_coord_tokens(raw: str) -> list[tuple[float, float]]:
    """解析 KML `<coordinates>` 里的 `lon,lat[,alt]` 序列，过滤非有限与越界坐标。"""
    pts: list[tuple[float, float]] = []
    for tok in (raw or "").strip().split():
        parts = tok.split(",")
        if len(parts) < 2:
            continue
        try:
            lon = float(parts[0])
            lat = float(parts[1])
        except ValueError:
            continue
        if (
            math.isfinite(lon)
            and math.isfinite(lat)
            and -180.0 <= lon <= 180.0
            and -90.0 <= lat <= 90.0
            and not (lon == 0.0 and lat == 0.0)
        ):
            pts.append((lon, lat))
    return pts


def parse_kml_text(kml_text: str) -> list[SeedlingPoint]:
    """从 KML XML 文本提取全部点位（支持单个 Point 与 MultiGeometry）。"""
    # 去掉可能存在的 UTF-8 BOM
    text = kml_text.lstrip("\ufeff").strip()
    if not text:
        return []
    root = ET.fromstring(text)
    out: list[SeedlingPoint] = []

    # 1. 优先遍历所有 Placemark，保留点位名称与时间戳描述
    placemarks = [el for el in root.iter() if _local_tag(el.tag) == "Placemark"]
    if placemarks:
        for pm in placemarks:
            name = ""
            desc = ""
            for ch in pm:
                lt = _local_tag(ch.tag)
                if lt == "name" and ch.text:
                    name = ch.text.strip()
                elif lt == "description" and ch.text:
                    desc = ch.text.strip()
            for el in pm.iter():
                if _local_tag(el.tag) == "Point":
                    for c_el in el.iter():
                        if _local_tag(c_el.tag) == "coordinates" and c_el.text:
                            for lon, lat in _parse_coord_tokens(c_el.text):
                                out.append(SeedlingPoint(lon=lon, lat=lat, name=name, description=desc))
        return out

    # 2. 兜底：若 XML 没有 Placemark 包装，直接提取全部 Point/coordinates
    for el in root.iter():
        if _local_tag(el.tag) == "Point":
            for c_el in el.iter():
                if _local_tag(c_el.tag) == "coordinates" and c_el.text:
                    for lon, lat in _parse_coord_tokens(c_el.text):
                        out.append(SeedlingPoint(lon=lon, lat=lat))
    return out


def parse_geojson_obj(obj: dict) -> list[SeedlingPoint]:
    """从 GeoJSON FeatureCollection / Feature / Geometry 提取 Point / MultiPoint。"""
    out: list[SeedlingPoint] = []

    def visit_geom(geom: dict | None, name: str, desc: str) -> None:
        if not isinstance(geom, dict):
            return
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "Point" and isinstance(coords, (list, tuple)) and len(coords) >= 2:
            lon, lat = float(coords[0]), float(coords[1])
            if math.isfinite(lon) and math.isfinite(lat) and -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
                out.append(SeedlingPoint(lon=lon, lat=lat, name=name, description=desc))
        elif gtype == "MultiPoint" and isinstance(coords, list):
            for c in coords:
                if isinstance(c, (list, tuple)) and len(c) >= 2:
                    lon, lat = float(c[0]), float(c[1])
                    if math.isfinite(lon) and math.isfinite(lat) and -180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0:
                        out.append(SeedlingPoint(lon=lon, lat=lat, name=name, description=desc))
        elif gtype == "GeometryCollection":
            for g in geom.get("geometries") or []:
                visit_geom(g, name, desc)

    t = obj.get("type")
    if t == "FeatureCollection":
        for feat in obj.get("features") or []:
            if not isinstance(feat, dict):
                continue
            pr = feat.get("properties") or {}
            visit_geom(feat.get("geometry"), str(pr.get("name") or ""), str(pr.get("description") or ""))
    elif t == "Feature":
        pr = obj.get("properties") or {}
        visit_geom(obj.get("geometry"), str(pr.get("name") or ""), str(pr.get("description") or ""))
    else:
        visit_geom(obj, "", "")
    return out


def load_seedling_file(path: str | Path) -> list[SeedlingPoint]:
    """读取 `.kml` / `.kmz` / `.geojson` / `.json` 文件中的所有小苗点位。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到小苗 GPS 点位文件：{p}")
    suf = p.suffix.lower()
    if suf == ".kmz":
        with zipfile.ZipFile(p, "r") as zf:
            kml_names = [n for n in zf.namelist() if n.lower().endswith(".kml")]
            if not kml_names:
                raise ValueError(f"KMZ 压缩包内未找到 .kml 文件：{p}")
            # 优先 doc.kml，否则取第一个 .kml
            chosen = next((n for n in kml_names if Path(n).name.lower() == "doc.kml"), kml_names[0])
            text = zf.read(chosen).decode("utf-8", errors="replace")
            return parse_kml_text(text)

    raw_text = p.read_text(encoding="utf-8", errors="replace")
    trimmed = raw_text.lstrip("\ufeff").strip()
    if suf in (".geojson", ".json") or trimmed.startswith("{"):
        return parse_geojson_obj(json.loads(trimmed))
    return parse_kml_text(trimmed)


def filter_and_project_seedlings(
    points: Iterable[SeedlingPoint],
    work_crs_str: str,
    *,
    clip_poly_utm=None,
    margin_m: float = 12.0,
    dedup_m: float = 1.5,
) -> tuple[np.ndarray, list[SeedlingPoint], dict]:
    """把全园 GPS 点投影到 UTM，按当前区块边界自动裁切并合并原地双击重复点。

    1. 全部 WGS84 点投影到当前任务工作 UTM 带；
    2. 若给定 `clip_poly_utm`（当前影像有效范围 ∩ 可选 ROI），只保留落在外扩 `margin_m`
       范围内的点位，自动剔除其他 Block 的点；
    3. 按 `dedup_m`（默认 1.5 m）合并同一棵小苗上的手抖双击重复打点。
    """
    pts_list = list(points)
    total = len(pts_list)
    if total == 0:
        return np.empty((0, 2), dtype=np.float64), [], {
            "total_in_file": 0, "in_block": 0, "outside_block": 0, "deduped": 0, "used": 0,
        }

    lons = np.array([p.lon for p in pts_list], dtype=np.float64)
    lats = np.array([p.lat for p in pts_list], dtype=np.float64)
    to_utm = Transformer.from_crs("EPSG:4326", work_crs_str, always_xy=True)
    xs, ys = to_utm.transform(lons, lats)

    # 1. 空间裁切：自动过滤出当前区块内的点（快速包围盒预筛 + 精确 prepared 多边形测试）
    kept_idx: list[int] = []
    if clip_poly_utm is not None and not clip_poly_utm.is_empty:
        region = clip_poly_utm.buffer(float(margin_m), quad_segs=6) if margin_m > 0 else clip_poly_utm
        bx0, by0, bx1, by1 = region.bounds
        preg = prep(region)
        for i in range(total):
            x, y = float(xs[i]), float(ys[i])
            if bx0 <= x <= bx1 and by0 <= y <= by1 and preg.contains(Point(x, y)):
                kept_idx.append(i)
    else:
        kept_idx = list(range(total))

    in_block = len(kept_idx)
    outside_block = total - in_block
    if in_block == 0:
        return np.empty((0, 2), dtype=np.float64), [], {
            "total_in_file": total, "in_block": 0, "outside_block": outside_block,
            "deduped": 0, "used": 0,
        }

    xy_in = np.column_stack([xs[kept_idx], ys[kept_idx]])
    pts_in = [pts_list[i] for i in kept_idx]

    # 2. 原地重复打点合并（< 1.5 m 视为同一株小苗的重复点击）
    if dedup_m > 0 and len(xy_in) > 1:
        kd = cKDTree(xy_in)
        suppressed = np.zeros(len(xy_in), dtype=bool)
        uniq_idx: list[int] = []
        for i in range(len(xy_in)):
            if suppressed[i]:
                continue
            uniq_idx.append(i)
            for j in kd.query_ball_point(xy_in[i], float(dedup_m)):
                if j > i:
                    suppressed[j] = True
        xy_used = xy_in[uniq_idx]
        pts_used = [pts_in[i] for i in uniq_idx]
        deduped = in_block - len(uniq_idx)
    else:
        xy_used = xy_in
        pts_used = pts_in
        deduped = 0

    stats = {
        "total_in_file": total,
        "in_block": in_block,
        "outside_block": outside_block,
        "deduped": deduped,
        "used": len(pts_used),
    }
    return xy_used, pts_used, stats


def load_seedling_points_utm(
    path: str | Path,
    work_crs_str: str,
    *,
    clip_poly_utm=None,
    margin_m: float = 12.0,
    dedup_m: float = 1.5,
    say=None,
) -> tuple[np.ndarray, list[SeedlingPoint], dict]:
    """一步完成「读取文件 → 自动按当前区块裁切 → 去重 → 投影到 UTM」，并输出可读日志。"""
    say = say or (lambda *_a, **_kw: None)
    raw = load_seedling_file(path)
    xy, pts, stats = filter_and_project_seedlings(
        raw, work_crs_str, clip_poly_utm=clip_poly_utm, margin_m=margin_m, dedup_m=dedup_m,
    )
    fname = Path(path).name
    if stats["total_in_file"] == 0:
        say(f"小苗 GPS（{fname}）：文件内未解析到任何有效点位")
    elif stats["used"] == 0:
        say(
            f"⚠️ 小苗 GPS（{fname}）：文件共 {stats['total_in_file']:,} 个点，但落入当前区块范围 0 个"
            f"（其余 {stats['outside_block']:,} 个属于其他区块，已自动忽略）"
        )
    else:
        extra = f"，合并原地重复点击 {stats['deduped']} 个" if stats["deduped"] > 0 else ""
        say(
            f"小苗 GPS（{fname}）：全文件 {stats['total_in_file']:,} 个点 → "
            f"自动筛出当前区块 {stats['used']:,} 株（已忽略其他区块 {stats['outside_block']:,} 个{extra}）"
        )
    return xy, pts, stats


def write_points_kml(points: Iterable[SeedlingPoint], out_path: str | Path, doc_name: str = "Block Seedlings") -> Path:
    """将筛选后的当前区块小苗点位写出为标准 KML（可直接拖入 Google Earth / ArcGIS 核对）。"""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2">',
        "<Document>",
        f"  <name>{xml_escape(doc_name)}</name>",
        "  <Folder><name>Waypoints</name>",
    ]
    for i, pt in enumerate(points, 1):
        nm = xml_escape(pt.name or f"S{i:04d}")
        ds = f"<description>{xml_escape(pt.description)}</description>" if pt.description else ""
        lines.append(
            f"    <Placemark><name>{nm}</name>{ds}"
            f"<Point><coordinates>{pt.lon:.8f},{pt.lat:.8f},0</coordinates></Point></Placemark>"
        )
    lines.extend(["  </Folder>", "</Document>", "</kml>"])
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def _selftest() -> int:
    """离线自测：验证 Garmin KML / KMZ / GeoJSON 解析、多区块自动裁切、双击去重与单区块导出。"""
    import tempfile

    failures = 0

    def chk(ok: bool, label: str, detail: str = "") -> None:
        nonlocal failures
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{' · ' + detail if detail else ''}")
        if not ok:
            failures += 1

    # 1. 构造含 2 个区块 + 1 个原地双击重复点的 Garmin 风格 KML
    sample_kml = """<?xml version="1.0" encoding="utf-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document><Folder><name>Waypoints</name>
    <Placemark><name>A1</name><description>2026-11-10</description>
      <Point><coordinates>111.195000,1.180000,10.2</coordinates></Point></Placemark>
    <Placemark><name>A1_dup</name><description>2026-11-10</description>
      <Point><coordinates>111.195003,1.180002,10.2</coordinates></Point></Placemark>
    <Placemark><name>A2</name>
      <Point><coordinates>111.195080,1.180000,10.1</coordinates></Point></Placemark>
    <Placemark><name>OtherBlock1</name>
      <Point><coordinates>111.180000,1.168000,5.0</coordinates></Point></Placemark>
    <Placemark><name>OtherBlock2</name>
      <Point><coordinates>111.206000,1.196500,4.8</coordinates></Point></Placemark>
  </Folder></Document>
</kml>"""
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        kp = tdp / "estate.kml"
        kp.write_text(sample_kml, encoding="utf-8")
        raw = load_seedling_file(kp)
        chk(len(raw) == 5, "解析 Garmin KML 全部 5 个点位", f"got={len(raw)}")

        # 构造只包含 A1/A2 的目标区块 UTM 边界
        to_u = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
        cx, cy = to_u.transform(111.19504, 1.18000)
        blk_poly = box(cx - 50.0, cy - 50.0, cx + 50.0, cy + 50.0)
        xy, pts, st = load_seedling_points_utm(kp, "EPSG:32649", clip_poly_utm=blk_poly)
        chk(
            st["total_in_file"] == 5 and st["in_block"] == 3 and st["outside_block"] == 2
            and st["deduped"] == 1 and st["used"] == 2 and len(xy) == 2,
            "多区块 KML 自动裁切当前区块并合并 1.5m 双击重复点",
            str(st),
        )

        # 验证 KMZ 读写与单区块 KML 导出往返
        out_kml = write_points_kml(pts, tdp / "block_only.kml", "Block A")
        roundtrip = load_seedling_file(out_kml)
        chk(len(roundtrip) == 2 and roundtrip[0].name == "A1", "单区块 KML 导出往返无损", f"n={len(roundtrip)}")

        kmz_p = tdp / "estate.kmz"
        with zipfile.ZipFile(kmz_p, "w") as zf:
            zf.writestr("doc.kml", sample_kml)
        chk(len(load_seedling_file(kmz_p)) == 5, "支持 KMZ 压缩包直接读取")

        gj_p = tdp / "seedlings.geojson"
        gj_p.write_text(json.dumps({
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "properties": {"name": "G1"}, "geometry": {"type": "Point", "coordinates": [111.195, 1.18]}},
                {"type": "Feature", "properties": {"name": "G2"}, "geometry": {"type": "MultiPoint", "coordinates": [[111.1951, 1.18], [111.1952, 1.18]]}},
            ],
        }), encoding="utf-8")
        chk(len(load_seedling_file(gj_p)) == 3, "支持 GeoJSON Point / MultiPoint 解析")

    print(f"seedling_kml --selftest: {'全部通过' if failures == 0 else f'失败 {failures} 项'}")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="GPS 小苗 KML/KMZ/GeoJSON 按当前区块自动裁切与自测")
    ap.add_argument("--selftest", action="store_true", help="运行离线单元测试")
    ap.add_argument("--input", default="", help="整园 GPS 点位文件（.kml / .kmz / .geojson）")
    ap.add_argument("--clip-to", default="", help="当前区块正射影像（.tif），按其边界裁切点位")
    ap.add_argument("--margin-m", type=float, default=12.0, help="区块边界外扩缓冲（米，默认 12）")
    ap.add_argument("--out", default="", help="可选：导出裁切后的单区块 KML 路径")
    args = ap.parse_args()

    if args.selftest:
        return _selftest()
    if not args.input:
        ap.error("请提供 --input 或 --selftest")

    import rasterio
    from planting_points import utm_crs_for_lonlat

    clip_poly = None
    work_crs_str = "EPSG:32649"
    if args.clip_to:
        with rasterio.open(args.clip_to) as ds:
            b = ds.bounds
            lon, lat = Transformer.from_crs(ds.crs, "EPSG:4326", always_xy=True).transform(
                (b.left + b.right) * 0.5, (b.bottom + b.top) * 0.5
            )
            work_crs_str, _, _ = utm_crs_for_lonlat(lon, lat)
            to_utm = Transformer.from_crs(ds.crs, work_crs_str, always_xy=True).transform
            clip_poly = shp_transform(to_utm, box(b.left, b.bottom, b.right, b.top))

    _xy, pts, _st = load_seedling_points_utm(
        args.input, work_crs_str, clip_poly_utm=clip_poly, margin_m=args.margin_m, say=print,
    )
    if args.out:
        out_p = write_points_kml(pts, args.out, doc_name=Path(args.clip_to).stem if args.clip_to else "Seedlings")
        print(f"已导出单区块 KML：{out_p}（{len(pts):,} 个点）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
