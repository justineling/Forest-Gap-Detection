"""多期航拍变化监测引擎（Multi-Temporal Change Detection）。

对比同一地块「一期基准（T1）」与「二期复飞（T2）」的检测结果，自动计算：
  1. 已恢复 / 补种成活（recovered）：T1 存在空地，T2 重叠占比 < 25%（冠层已闭合）；
  2. 持续空缺（persisted）：T1 与 T2 空间重叠 >= 25%（未补种或补种未成活），附面积变化 delta；
  3. 新发枯死 / 新增缺株（new_gap）：T2 新出现空地（与 T1 重叠占比 < 25%）；
  4. 精确「上次补种成活率」：
     - 优先使用 T1 外业回传验收包（`--checkin`，`fgd_field_checkin_v1` 中 `status=="planted"` 坑位）；
     - 其次使用 T1 放样点位 GeoJSON（`--planting-points`）；
     - 将每个补种点按 1.5 m GPS 缓冲与 T2 可补种空地做空间叠加：不再落入空地 = 成活，仍落入空地 = 需二次补种。
  5. 产出：
     - `change-detection.geojson`（WGS84 RFC 7946，含 change_status / t1_area_sqm / t2_area_sqm / delta_area_sqm）
     - `change-report.html`（零外部依赖管理层变化监测报告：双期 KPI、成活率仪表盘、内联 SVG 空间变化图、一键打印 PDF、签核栏）
     - `change-summary.json`（完整结构化摘要，同步在 stdout 最后一行输出单行 JSON 供桌面端 IPC 解析）

用法：
  python scripts/change_detect.py --baseline t1.geojson --followup t2.geojson --outdir out/
  python scripts/change_detect.py --selftest
"""

from __future__ import annotations

import argparse
import html
import json
import sys
import tempfile
import time
from pathlib import Path

from pyproj import Transformer
from shapely.geometry import Point, shape
from shapely.ops import transform as shp_transform
from shapely.strtree import STRtree

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import export_arcgis as EA

_PLANTABLE_CLASSES = {"open_patch", "vacant_slot", "manual_add"}

_STATUS_LABEL_ZH = {
    "recovered": "已恢复 / 补种成活",
    "persisted": "持续空缺（未补/未活）",
    "new_gap": "新发枯死 / 新增缺株",
}
_STATUS_LABEL_EN = {
    "recovered": "Recovered / Survived",
    "persisted": "Persisted Gap",
    "new_gap": "New Mortality / Gap",
}


def _load_plantable_features(path: Path) -> list[dict]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    feats = obj.get("features") or []
    out = []
    for f in feats:
        props = f.get("properties") or {}
        cls = str(props.get("class") or "open_patch")
        if cls not in _PLANTABLE_CLASSES:
            continue
        geom = f.get("geometry")
        if not geom:
            continue
        try:
            g = shape(geom)
            if not g.is_valid:
                g = g.buffer(0)
            if g.is_empty:
                continue
        except Exception:  # noqa: BLE001
            continue
        out.append({"feature": f, "props": props, "geom_wgs": g})
    return out


def _load_planted_points(checkin_path: Path | None, points_path: Path | None) -> tuple[str, list[dict]]:
    """加载一期已补种点位。优先外业回传验收包，其次放样点 GeoJSON。"""
    if checkin_path and checkin_path.is_file():
        obj = json.loads(checkin_path.read_text(encoding="utf-8"))
        pts = []
        for rec in obj.get("records") or []:
            if str(rec.get("status") or "") != "planted":
                continue
            lon = rec.get("gps_lon") if rec.get("gps_lon") is not None else rec.get("planned_lon")
            lat = rec.get("gps_lat") if rec.get("gps_lat") is not None else rec.get("planned_lat")
            if lon is None or lat is None:
                continue
            pts.append(
                {
                    "point_id": str(rec.get("point_id") or ""),
                    "gap_id": str(rec.get("gap_id") or ""),
                    "lon": float(lon),
                    "lat": float(lat),
                    "worker": str(rec.get("worker") or ""),
                }
            )
        if pts:
            return "field_checkin", pts

    if points_path and points_path.is_file():
        obj = json.loads(points_path.read_text(encoding="utf-8"))
        pts = []
        for idx, feat in enumerate(obj.get("features") or [], 1):
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates")
            if geom.get("type") != "Point" or not coords or len(coords) < 2:
                continue
            pr = feat.get("properties") or {}
            pts.append(
                {
                    "point_id": str(pr.get("point_id") or f"P{idx:04d}"),
                    "gap_id": str(pr.get("gap_id") or ""),
                    "lon": float(coords[0]),
                    "lat": float(coords[1]),
                    "worker": "",
                }
            )
        if pts:
            return "planting_points", pts

    return "none", []


def _extract_rings(geom_dict: dict) -> list:
    gtype = geom_dict.get("type")
    coords = geom_dict.get("coordinates") or []
    rings = []
    if gtype == "Polygon" and coords:
        rings.append(coords[0])
    elif gtype == "MultiPolygon" and coords:
        for poly in coords:
            if poly and poly[0]:
                rings.append(poly[0])
    return rings


def _change_map_svg(features: list[dict], is_en: bool) -> str:
    """生成零依赖内联 SVG 双期空间变化总览图（绿=已恢复，橙=持续空缺，红=新发缺株）。"""
    xs: list[float] = []
    ys: list[float] = []
    items: list[tuple[str, list]] = []
    for f in features:
        st = str((f.get("properties") or {}).get("change_status") or "persisted")
        rings = _extract_rings(f.get("geometry") or {})
        if not rings:
            continue
        items.append((st, rings))
        for ring in rings:
            for pt in ring:
                if len(pt) >= 2:
                    xs.append(float(pt[0]))
                    ys.append(float(pt[1]))
    if not xs or not ys:
        return ""

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    dx = max(max_x - min_x, 1e-6)
    dy = max(max_y - min_y, 1e-6)
    w, h, pad = 760.0, 260.0, 14.0
    scale = min((w - 2 * pad) / dx, (h - 2 * pad) / dy)
    ox = (w - dx * scale) / 2.0
    oy = (h - dy * scale) / 2.0

    def tx(x: float) -> float:
        return ox + (x - min_x) * scale

    def ty(y: float) -> float:
        return h - oy - (y - min_y) * scale

    colors = {
        "recovered": ("#16a34a", "0.78"),
        "persisted": ("#d97706", "0.78"),
        "new_gap": ("#dc2626", "0.86"),
    }
    order = {"persisted": 0, "recovered": 1, "new_gap": 2}
    items.sort(key=lambda it: order.get(it[0], 0))

    paths: list[str] = []
    for st, rings in items:
        fill, op = colors.get(st, ("#64748b", "0.7"))
        d_parts = []
        for ring in rings:
            if len(ring) < 3:
                continue
            step = max(1, len(ring) // 24)
            pts = ring[::step]
            cmds = [f"M{tx(float(pts[0][0])):.1f},{ty(float(pts[0][1])):.1f}"]
            for p in pts[1:]:
                cmds.append(f"L{tx(float(p[0])):.1f},{ty(float(p[1])):.1f}")
            cmds.append("Z")
            d_parts.append("".join(cmds))
        if d_parts:
            paths.append(f'<path d="{" ".join(d_parts)}" fill="{fill}" fill-opacity="{op}" stroke="{fill}" stroke-width="0.6"/>')

    leg = (
        [("#16a34a", "Recovered / Survived"), ("#d97706", "Persisted Gap"), ("#dc2626", "New Mortality")]
        if is_en
        else [("#16a34a", "已恢复 / 补种成活"), ("#d97706", "持续空缺"), ("#dc2626", "新发枯死 / 缺株")]
    )
    leg_html = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:5px;margin-right:14px;font-size:11px;color:#334155">'
        f'<i style="width:10px;height:10px;border-radius:2px;background:{c};display:inline-block"></i>{lbl}</span>'
        for c, lbl in leg
    )
    title = "Multi-Temporal Spatial Change Overview" if is_en else "双期空间变化分布总览图（按实际经纬度比例）"
    return (
        f'<div class="sec"><div class="sec-t">{title}</div>'
        f'<div style="border:1px solid #e2e8f0;border-radius:8px;padding:10px;background:#f8fafc">'
        f'<div style="margin-bottom:8px">{leg_html}</div>'
        f'<svg viewBox="0 0 {int(w)} {int(h)}" style="width:100%;height:auto;max-height:240px;display:block;background:#fff;border-radius:6px">'
        f'{"".join(paths)}</svg></div></div>'
    )


def build_change_report_html(summary: dict, features: list[dict], lang: str = "zh") -> str:
    """构建零外部依赖的多期变化监测管理层报告（支持一键打印 A4 PDF）。"""
    is_en = str(lang or "zh").lower().startswith("en")
    t1_lbl = html.escape(str(summary.get("baseline_label") or "T1"))
    t2_lbl = html.escape(str(summary.get("followup_label") or "T2"))
    gen_at = html.escape(str(summary.get("generated_at") or time.strftime("%Y-%m-%d %H:%M")))
    c = summary["counts"]
    a = summary["area_sqm"]
    surv = summary["survival"]

    def ha(sqm: float) -> str:
        return f"{sqm / 10000.0:.2f} ha"

    net_sqm = float(a["net_change"])
    net_sign = "+" if net_sqm > 0 else ""
    net_color = "#dc2626" if net_sqm > 0 else "#16a34a"

    if surv["source"] != "none" and surv["evaluated_points"] > 0:
        surv_main = f"{surv['survival_rate_pct']:.1f}%"
        surv_sub = (
            f"{surv['survived_points']} / {surv['evaluated_points']} pits survived ({surv['source']})"
            if is_en
            else f"{surv['survived_points']} / {surv['evaluated_points']} 株成活（来源：{'外业回传打卡' if surv['source'] == 'field_checkin' else '一期放样点位'}）"
        )
    else:
        surv_main = f"{summary['canopy_recovery_pct']:.1f}%"
        surv_sub = (
            "Canopy area recovery rate (import T1 check-in for pit-level survival)"
            if is_en
            else "冠层面积恢复率（导入一期外业打卡可精确到单株成活率）"
        )

    new_gaps = sorted(
        (f for f in features if (f.get("properties") or {}).get("change_status") == "new_gap"),
        key=lambda f: float((f.get("properties") or {}).get("t2_area_sqm") or 0),
        reverse=True,
    )[:15]
    rows_html = ""
    for f in new_gaps:
        pr = f.get("properties") or {}
        rows_html += (
            f"<tr><td class='mono'>{html.escape(str(pr.get('gap_id') or '-'))}</td>"
            f"<td>{html.escape(str(pr.get('change_label') or ''))}</td>"
            f"<td class='num'>{float(pr.get('t2_area_sqm') or 0):,.1f} m²</td>"
            f"<td class='mono'>{float(pr.get('lat') or 0):.5f}, {float(pr.get('lon') or 0):.5f}</td></tr>"
        )
    if not rows_html:
        rows_html = (
            f"<tr><td colspan='4' style='text-align:center;color:#64748b'>"
            f"{'No new mortality gaps detected.' if is_en else '本期未发现新发枯死缺株。'}</td></tr>"
        )

    svg_block = _change_map_svg(features, is_en)
    title = (
        f"Multi-Temporal Canopy Change Report · {t1_lbl} vs {t2_lbl}"
        if is_en
        else f"多期航拍变化监测与补种成活率报告 · {t1_lbl} → {t2_lbl}"
    )

    return f"""<!DOCTYPE html>
<html lang="{'en' if is_en else 'zh-CN'}">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{title}</title>
<style>
@page {{ size: A4; margin: 12mm; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; padding:0; background:#f1f5f9; color:#0f172a;
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
.bar {{ position:sticky; top:0; z-index:10; background:#0f172a; color:#f8fafc; padding:10px 20px;
  display:flex; align-items:center; justify-content:space-between; font-size:13px; }}
.bar button {{ background:#22d3ee; color:#04121d; border:none; border-radius:6px; padding:7px 14px;
  font-weight:700; cursor:pointer; }}
.page {{ max-width:900px; margin:20px auto; background:#fff; padding:28px 32px; border-radius:10px;
  box-shadow:0 4px 20px rgba(15,23,42,.08); }}
h1 {{ margin:0 0 6px; font-size:21px; }}
.meta {{ font-size:12px; color:#64748b; margin-bottom:18px; display:flex; gap:16px; flex-wrap:wrap; }}
.kpis {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:18px; }}
.kpi {{ border:1px solid #e2e8f0; border-radius:8px; padding:12px; background:#f8fafc; }}
.kpi .k {{ font-size:11px; color:#64748b; }}
.kpi .v {{ font-size:22px; font-weight:800; margin:4px 0 2px; font-variant-numeric:tabular-nums; }}
.kpi .s {{ font-size:11px; color:#475569; }}
.sec {{ margin-top:18px; }}
.sec-t {{ font-size:14px; font-weight:700; margin-bottom:8px; padding-left:8px; border-left:3px solid #0284c7; }}
table {{ width:100%; border-collapse:collapse; font-size:12px; }}
th,td {{ border-bottom:1px solid #e2e8f0; padding:7px 8px; text-align:left; }}
th {{ background:#f8fafc; color:#475569; font-weight:700; }}
.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
.mono {{ font-family:ui-monospace,Consolas,monospace; }}
.sign {{ margin-top:24px; padding-top:14px; border-top:1px dashed #cbd5e1;
  display:grid; grid-template-columns:repeat(3,1fr); gap:16px; font-size:12px; color:#475569; }}
.sign div {{ border-bottom:1px solid #94a3b8; padding-bottom:20px; }}
@media print {{
  body {{ background:#fff; }}
  .bar {{ display:none !important; }}
  .page {{ margin:0; box-shadow:none; padding:0; max-width:none; }}
}}
</style>
</head>
<body>
<div class="bar">
  <span>{'Multi-Temporal Change Report · Offline Ready' if is_en else '多期航拍变化监测报告 · 纯离线可归档'}</span>
  <button onclick="window.print()">{'Print / Save A4 PDF' if is_en else '打印 / 导出 A4 PDF'}</button>
</div>
<div class="page">
  <h1>{title}</h1>
  <div class="meta">
    <span>{'Baseline (T1): ' if is_en else '一期基准：'}<b>{t1_lbl}</b> ({c['t1_total']} {'gaps' if is_en else '块'} · {ha(a['t1_total'])})</span>
    <span>{'Follow-up (T2): ' if is_en else '二期复飞：'}<b>{t2_lbl}</b> ({c['t2_total']} {'gaps' if is_en else '块'} · {ha(a['t2_total'])})</span>
    <span>{'Generated: ' if is_en else '生成时间：'}{gen_at}</span>
  </div>

  <div class="kpis">
    <div class="kpi">
      <div class="k">{'Replanting Survival / Recovery' if is_en else '补种成活 / 冠层恢复率'}</div>
      <div class="v" style="color:#16a34a">{surv_main}</div>
      <div class="s">{html.escape(surv_sub)}</div>
    </div>
    <div class="kpi">
      <div class="k">{'Recovered Gaps' if is_en else '已恢复 / 补种成活'}</div>
      <div class="v" style="color:#16a34a">{c['recovered']}</div>
      <div class="s">{ha(a['recovered'])} ({a['recovered']:,.0f} m²)</div>
    </div>
    <div class="kpi">
      <div class="k">{'Persisted Gaps' if is_en else '持续空缺（未补/未活）'}</div>
      <div class="v" style="color:#d97706">{c['persisted']}</div>
      <div class="s">{ha(a['persisted_t2'])} (T1: {ha(a['persisted_t1'])})</div>
    </div>
    <div class="kpi">
      <div class="k">{'New Mortality / Gaps' if is_en else '新发枯死 / 新增缺株'}</div>
      <div class="v" style="color:#dc2626">{c['new_gap']}</div>
      <div class="s">{ha(a['new_gap'])} · {'Net' if is_en else '净变化'} <b style="color:{net_color}">{net_sign}{ha(net_sqm)}</b></div>
    </div>
  </div>

  {svg_block}

  <div class="sec">
    <div class="sec-t">{'Top New Mortality / Emerging Gaps (Priority Dispatch)' if is_en else '新发枯死缺株重点清单（按面积降序，优先派工）'}</div>
    <table>
      <thead><tr>
        <th>{'Gap ID' if is_en else '空地编号'}</th>
        <th>{'Change Status' if is_en else '变化类别'}</th>
        <th class="num">{'Area (m²)' if is_en else '二期面积'}</th>
        <th>{'Centroid (Lat, Lon)' if is_en else '中心坐标 (纬, 经)'}</th>
      </tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
  </div>

  <div class="sign">
    <div>{'Survey Engineer' if is_en else '航测复核工程师签名'}：</div>
    <div>{'Field Supervisor' if is_en else '林场现场主管签核'}：</div>
    <div>{'Date' if is_en else '验收日期'}：</div>
  </div>
</div>
</body>
</html>
"""


def compare_periods(
    baseline_path: Path,
    followup_path: Path,
    outdir: Path,
    *,
    baseline_label: str = "",
    followup_label: str = "",
    checkin_path: Path | None = None,
    planting_points_path: Path | None = None,
    overlap_threshold: float = 0.25,
    lang: str = "zh",
) -> dict:
    """执行双期空间变化检测，生成变化 GeoJSON、管理层 HTML 报告与结构化摘要。"""
    is_en = str(lang or "zh").lower().startswith("en")
    labels_map = _STATUS_LABEL_EN if is_en else _STATUS_LABEL_ZH

    t1_items = _load_plantable_features(baseline_path)
    t2_items = _load_plantable_features(followup_path)
    if not t1_items and not t2_items:
        raise ValueError("两期结果中均未包含可补种空地要素，无法执行对比。")

    # 自动推导米制 UTM 投影（兼容全球任意园区）
    probe = []
    for it in (t1_items + t2_items)[:20]:
        c = it["geom_wgs"].centroid
        probe.append(({"area_sqm": 0.0}, [[[c.x, c.y], [c.x, c.y], [c.x, c.y]]]))
    utm_spec = EA.resolve_utm_spec(probe)
    tr = Transformer.from_crs("EPSG:4326", utm_spec["epsg"], always_xy=True)

    def to_utm(g):
        return shp_transform(tr.transform, g)

    t1_utm = [to_utm(it["geom_wgs"]) for it in t1_items]
    t2_utm = [to_utm(it["geom_wgs"]) for it in t2_items]
    t1_areas = [max(0.0, float(g.area)) for g in t1_utm]
    t2_areas = [max(0.0, float(g.area)) for g in t2_utm]

    tree_t2 = STRtree(t2_utm) if t2_utm else None
    tree_t1 = STRtree(t1_utm) if t1_utm else None

    out_features: list[dict] = []
    recovered_count = 0
    recovered_area = 0.0
    persisted_count = 0
    persisted_t1_area = 0.0
    persisted_t2_area = 0.0
    new_count = 0
    new_area = 0.0

    # 1) 判定 T1 每个空地是「已恢复」还是「持续空缺」
    for i, it in enumerate(t1_items):
        g1 = t1_utm[i]
        a1 = t1_areas[i]
        inter_area = 0.0
        if tree_t2 is not None and a1 > 0:
            for j in tree_t2.query(g1):
                g2 = t2_utm[int(j)]
                if g1.intersects(g2):
                    inter_area += g1.intersection(g2).area
        ratio = inter_area / a1 if a1 > 0 else 0.0
        cen = it["geom_wgs"].centroid
        gid = str(it["props"].get("gap_id") or f"T1-{i + 1:04d}")
        if ratio < overlap_threshold:
            recovered_count += 1
            recovered_area += a1
            out_features.append(
                {
                    "type": "Feature",
                    "geometry": it["feature"]["geometry"],
                    "properties": {
                        "gap_id": gid,
                        "change_status": "recovered",
                        "change_label": labels_map["recovered"],
                        "t1_area_sqm": round(a1, 1),
                        "t2_area_sqm": 0.0,
                        "delta_area_sqm": round(-a1, 1),
                        "overlap_ratio": round(ratio, 3),
                        "lon": round(cen.x, 7),
                        "lat": round(cen.y, 7),
                    },
                }
            )
        else:
            persisted_t1_area += a1

    # 2) 判定 T2 每个空地是「持续空缺」还是「新发枯死」
    for j, it in enumerate(t2_items):
        g2 = t2_utm[j]
        a2 = t2_areas[j]
        inter_area = 0.0
        matched_t1_area = 0.0
        if tree_t1 is not None and a2 > 0:
            for i in tree_t1.query(g2):
                g1 = t1_utm[int(i)]
                if g2.intersects(g1):
                    ia = g2.intersection(g1).area
                    inter_area += ia
                    if ia > 0:
                        matched_t1_area += t1_areas[int(i)]
        ratio = inter_area / a2 if a2 > 0 else 0.0
        cen = it["geom_wgs"].centroid
        gid = str(it["props"].get("gap_id") or f"T2-{j + 1:04d}")
        if ratio < overlap_threshold:
            new_count += 1
            new_area += a2
            out_features.append(
                {
                    "type": "Feature",
                    "geometry": it["feature"]["geometry"],
                    "properties": {
                        "gap_id": gid,
                        "change_status": "new_gap",
                        "change_label": labels_map["new_gap"],
                        "t1_area_sqm": 0.0,
                        "t2_area_sqm": round(a2, 1),
                        "delta_area_sqm": round(a2, 1),
                        "overlap_ratio": round(ratio, 3),
                        "lon": round(cen.x, 7),
                        "lat": round(cen.y, 7),
                    },
                }
            )
        else:
            persisted_count += 1
            persisted_t2_area += a2
            out_features.append(
                {
                    "type": "Feature",
                    "geometry": it["feature"]["geometry"],
                    "properties": {
                        "gap_id": gid,
                        "change_status": "persisted",
                        "change_label": labels_map["persisted"],
                        "t1_area_sqm": round(matched_t1_area, 1),
                        "t2_area_sqm": round(a2, 1),
                        "delta_area_sqm": round(a2 - matched_t1_area, 1),
                        "overlap_ratio": round(ratio, 3),
                        "lon": round(cen.x, 7),
                        "lat": round(cen.y, 7),
                    },
                }
            )

    # 3) 精确点位级「上次补种成活率」统计
    surv_src, planted_pts = _load_planted_points(checkin_path, planting_points_path)
    survived_pts = 0
    failed_pts = 0
    for pt in planted_pts:
        px, py = tr.transform(pt["lon"], pt["lat"])
        # 1.5 m GPS 定位误差缓冲：缓冲与二期空地有交集 => 仍为空地（未成活/未闭合）
        buf = Point(px, py).buffer(1.5)
        still_gap = False
        if tree_t2 is not None:
            for j in tree_t2.query(buf):
                if buf.intersects(t2_utm[int(j)]):
                    still_gap = True
                    break
        if still_gap:
            failed_pts += 1
        else:
            survived_pts += 1

    eval_pts = survived_pts + failed_pts
    surv_pct = round(survived_pts / eval_pts * 100.0, 1) if eval_pts > 0 else None

    t1_total_area = sum(t1_areas)
    t2_total_area = sum(t2_areas)
    canopy_recovery_pct = round(recovered_area / t1_total_area * 100.0, 1) if t1_total_area > 0 else 0.0

    outdir.mkdir(parents=True, exist_ok=True)
    geojson_path = outdir / "change-detection.geojson"
    report_path = outdir / "change-report.html"
    summary_path = outdir / "change-summary.json"

    b_label = baseline_label.strip() or baseline_path.stem
    f_label = followup_label.strip() or followup_path.stem

    top_new = sorted(
        (
            {
                "gap_id": str((f["properties"]).get("gap_id") or ""),
                "area_sqm": float((f["properties"]).get("t2_area_sqm") or 0),
                "lon": float((f["properties"]).get("lon") or 0),
                "lat": float((f["properties"]).get("lat") or 0),
            }
            for f in out_features
            if f["properties"]["change_status"] == "new_gap"
        ),
        key=lambda x: x["area_sqm"],
        reverse=True,
    )[:10]

    summary = {
        "ok": True,
        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
        "baseline_label": b_label,
        "followup_label": f_label,
        "utm_epsg": utm_spec["epsg"],
        "counts": {
            "t1_total": len(t1_items),
            "t2_total": len(t2_items),
            "recovered": recovered_count,
            "persisted": persisted_count,
            "new_gap": new_count,
        },
        "area_sqm": {
            "t1_total": round(t1_total_area, 1),
            "t2_total": round(t2_total_area, 1),
            "recovered": round(recovered_area, 1),
            "persisted_t1": round(persisted_t1_area, 1),
            "persisted_t2": round(persisted_t2_area, 1),
            "new_gap": round(new_area, 1),
            "net_change": round(t2_total_area - t1_total_area, 1),
        },
        "canopy_recovery_pct": canopy_recovery_pct,
        "survival": {
            "source": surv_src,
            "evaluated_points": eval_pts,
            "survived_points": survived_pts,
            "failed_points": failed_pts,
            "survival_rate_pct": surv_pct,
        },
        "top_new_gaps": top_new,
        "outdir": str(outdir),
        "geojson": str(geojson_path),
        "report": str(report_path),
        "summary_json": str(summary_path),
    }

    geojson_obj = {
        "type": "FeatureCollection",
        "name": "fgd_change_detection",
        "metadata": {
            "baseline_label": b_label,
            "followup_label": f_label,
            "generated_at": summary["generated_at"],
            "canopy_recovery_pct": canopy_recovery_pct,
            "survival": summary["survival"],
        },
        "features": out_features,
    }
    geojson_path.write_text(json.dumps(geojson_obj, ensure_ascii=False, indent=2), encoding="utf-8")
    report_html = build_change_report_html(summary, out_features, lang=lang)
    report_path.write_text(report_html, encoding="utf-8")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def _selftest() -> int:
    def rect(lon: float, lat: float, d: float = 0.0002) -> dict:
        return {
            "type": "Polygon",
            "coordinates": [[[lon, lat], [lon + d, lat], [lon + d, lat + d], [lon, lat + d], [lon, lat]]],
        }

    t1 = {
        "type": "FeatureCollection",
        "features": [
            # G1: T1 有，T2 消失 => recovered
            {"type": "Feature", "properties": {"gap_id": "G001", "class": "open_patch"}, "geometry": rect(111.2000, 1.1800)},
            # G2: T1 有，T2 仍在 => persisted
            {"type": "Feature", "properties": {"gap_id": "G002", "class": "open_patch"}, "geometry": rect(111.2010, 1.1800)},
            # G_ROAD: 不可种植，应被忽略
            {"type": "Feature", "properties": {"gap_id": "G099", "class": "road"}, "geometry": rect(111.2050, 1.1800)},
        ],
    }
    t2 = {
        "type": "FeatureCollection",
        "features": [
            # G2 持续空缺
            {"type": "Feature", "properties": {"gap_id": "G201", "class": "open_patch"}, "geometry": rect(111.2010, 1.1800)},
            # G3 二期新发枯死 => new_gap
            {"type": "Feature", "properties": {"gap_id": "G202", "class": "vacant_slot"}, "geometry": rect(111.2020, 1.1800)},
        ],
    }
    checkin = {
        "schema": "fgd_field_checkin_v1",
        "block": "TEST-BLOCK",
        "records": [
            # 落在 G1 内（二期已恢复）=> survived
            {"point_id": "P1", "gap_id": "G001", "status": "planted", "gps_lon": 111.2001, "gps_lat": 1.1801},
            {"point_id": "P2", "gap_id": "G001", "status": "planted", "gps_lon": 111.20012, "gps_lat": 1.18012},
            # 落在 G2 内（二期仍空缺）=> failed
            {"point_id": "P3", "gap_id": "G002", "status": "planted", "gps_lon": 111.2011, "gps_lat": 1.1801},
            # blocked 不计入已补种成活率分母
            {"point_id": "P4", "gap_id": "G002", "status": "blocked", "gps_lon": 111.20115, "gps_lat": 1.18015},
        ],
    }

    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        p1 = d / "t1.geojson"
        p2 = d / "t2.geojson"
        pc = d / "checkin.json"
        out = d / "out"
        p1.write_text(json.dumps(t1), encoding="utf-8")
        p2.write_text(json.dumps(t2), encoding="utf-8")
        pc.write_text(json.dumps(checkin), encoding="utf-8")

        res = compare_periods(
            p1, p2, out,
            baseline_label="2026-04 一期",
            followup_label="2026-10 二期",
            checkin_path=pc,
            lang="zh",
        )
        assert res["counts"]["recovered"] == 1, res["counts"]
        assert res["counts"]["persisted"] == 1, res["counts"]
        assert res["counts"]["new_gap"] == 1, res["counts"]
        assert res["survival"]["source"] == "field_checkin"
        assert res["survival"]["evaluated_points"] == 3
        assert res["survival"]["survived_points"] == 2
        assert res["survival"]["failed_points"] == 1
        assert abs(res["survival"]["survival_rate_pct"] - 66.7) < 0.2
        assert Path(res["geojson"]).is_file()
        rep_txt = Path(res["report"]).read_text(encoding="utf-8")
        assert "<svg" in rep_txt and "window.print()" in rep_txt and "66.7%" in rep_txt

    print("change_detect --selftest OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="多期航拍空地变化监测与补种成活率统计")
    ap.add_argument("--selftest", action="store_true", help="运行自检")
    ap.add_argument("--baseline", type=Path, help="一期基准检测结果 GeoJSON")
    ap.add_argument("--followup", type=Path, help="二期复飞检测结果 GeoJSON")
    ap.add_argument("--outdir", type=Path, help="输出目录")
    ap.add_argument("--baseline-label", default="", help="一期显示名称")
    ap.add_argument("--followup-label", default="", help="二期显示名称")
    ap.add_argument("--checkin", type=Path, default=None, help="可选：一期外业补种回传 JSON")
    ap.add_argument("--planting-points", type=Path, default=None, help="可选：一期补种放样点 GeoJSON")
    ap.add_argument("--lang", default="zh", choices=["zh", "en"], help="报告语言")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()
    if not args.baseline or not args.followup or not args.outdir:
        ap.error("需要同时指定 --baseline、--followup 与 --outdir（或使用 --selftest）")
    res = compare_periods(
        args.baseline,
        args.followup,
        args.outdir,
        baseline_label=args.baseline_label,
        followup_label=args.followup_label,
        checkin_path=args.checkin,
        planting_points_path=args.planting_points,
        lang=args.lang,
    )
    print(json.dumps(res, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
