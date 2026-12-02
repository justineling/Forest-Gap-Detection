"""一页汇总报告生成器（单文件自包含 HTML）。

设计红线（交接简报 §11 第 2 条）：
  · **100% 单文件自包含** —— 内联 CSS、手写内联 SVG，零外部图片 / CDN / 字体；
  · 兼容浏览器 `Ctrl + P` 一键打印成 A4 PDF；
  · **浅色主题**：应用界面是深色，但交给主管签字的东西必须省墨、可黑白打印。

用法（在 tile_server 的 /export 里调用）：

    from report_summary import build_report_html
    html = build_report_html(data)      # data 结构见 build_report_html 的 docstring

单独自检：

    python scripts/report_summary.py --selftest
"""

from __future__ import annotations

import html
import json
import math
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

# 与前端 lib/classes.ts 的分组配色保持一致（浅色版本，打印友好）
TIER_COLORS = {
    "definite_plant": "#d9542b",
    "review": "#b8860b",
    "not_needed": "#8a8a8a",
    "unplantable": "#5b6b7a",
}


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _n(v: Any, nd: int = 0) -> str:
    try:
        return f"{float(v):,.{nd}f}"
    except (TypeError, ValueError):
        return "—"


def _ha(area_sqm: Any) -> str:
    try:
        ha = max(0.0, float(area_sqm)) / 10000.0
    except (TypeError, ValueError):
        return "—"
    if ha <= 0.0:
        return "0.00 ha"
    return f"{ha:.3f} ha" if ha < 0.1 else f"{ha:.2f} ha"


def _bar_svg(tiers: list[dict]) -> str:
    """横向条形图：每档一行，宽度按面积占比。纯 SVG，无外部依赖。"""
    if not tiers:
        return ""
    max_area = max((float(t.get("area_sqm") or 0) for t in tiers), default=0.0) or 1.0
    row_h = 34
    label_w = 108
    bar_w = 420
    h = row_h * len(tiers) + 8
    parts = [
        f'<svg viewBox="0 0 620 {h}" width="100%" role="img" '
        f'aria-label="各口径面积占比" xmlns="http://www.w3.org/2000/svg">'
    ]
    for i, t in enumerate(tiers):
        y = i * row_h + 4
        area = float(t.get("area_sqm") or 0)
        w = max(2.0, bar_w * area / max_area)
        color = TIER_COLORS.get(str(t.get("key")), "#6b7280")
        parts.append(
            f'<text x="0" y="{y + 15}" font-family="system-ui,-apple-system,Segoe UI,sans-serif" '
            f'font-size="12.5" fill="#222">{_e(t.get("label"))}</text>'
        )
        parts.append(
            f'<rect x="{label_w}" y="{y + 4}" width="{bar_w}" height="16" rx="3" fill="#eef1f3"/>'
        )
        parts.append(
            f'<rect x="{label_w}" y="{y + 4}" width="{w:.1f}" height="16" rx="3" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{label_w + bar_w + 10}" y="{y + 16}" '
            f'font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="12" fill="#444">'
            f'{_n(area)} m² · {int(t.get("count") or 0)} 块</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _stack_svg(tiers: list[dict], total_area: float, lang: str = "zh") -> str:
    """一根堆叠条，直观看出"可补种"占全园多少。"""
    total_area = total_area or sum(float(t.get("area_sqm") or 0) for t in tiers) or 1.0
    w_total = 600
    x = 0.0
    aria = "Area composition" if str(lang).lower().startswith("en") else "面积构成"
    parts = [
        f'<svg viewBox="0 0 600 26" width="100%" role="img" aria-label="{aria}" '
        'xmlns="http://www.w3.org/2000/svg">'
    ]
    for t in tiers:
        area = float(t.get("area_sqm") or 0)
        if area <= 0:
            continue
        w = w_total * area / total_area
        color = TIER_COLORS.get(str(t.get("key")), "#6b7280")
        parts.append(
            f'<rect x="{x:.1f}" y="0" width="{w:.1f}" height="26" fill="{color}"/>'
        )
        x += w
    parts.append("</svg>")
    return "".join(parts)


def _spatial_map_svg(map_features: list[dict], lang: str = "zh") -> str:
    """全园空地空间分布矢量总览图（100% 内联 SVG，零外部图片，支持无损缩放与 A4 PDF 打印）。

    `map_features`: `[{"tier": "definite_plant"|"review"|"not_needed"|"unplantable", "rings": [[(lon,lat),...]]}]`
    """
    if not map_features:
        return ""

    # 1) 统计经纬度外接框
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    valid_feats: list[tuple[str, list[list[tuple[float, float]]]]] = []
    for item in map_features:
        tier = str(item.get("tier") or "not_needed")
        rings = item.get("rings") or []
        clean_rings: list[list[tuple[float, float]]] = []
        for ring in rings:
            if not ring or len(ring) < 3:
                continue
            # 轻度抽稀顶点：保证 2,000 块多边形整份 HTML 仍保持轻量、浏览器打印秒开
            step = max(1, len(ring) // 48)
            pts = [(float(pt[0]), float(pt[1])) for pt in ring[::step]]
            if len(pts) < 3:
                pts = [(float(pt[0]), float(pt[1])) for pt in ring[:4]]
            for x, y in pts:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
            clean_rings.append(pts)
        if clean_rings:
            valid_feats.append((tier, clean_rings))

    if not valid_feats or not (math.isfinite(min_x) and math.isfinite(max_x)):
        return ""

    # 2) 按中位纬度修正经度余弦缩放，防止高/中纬投影变形
    mid_lat = 0.5 * (min_y + max_y)
    cos_lat = max(0.2, math.cos(math.radians(mid_lat)))
    span_x_m = max((max_x - min_x) * 111320.0 * cos_lat, 1.0)
    span_y_m = max((max_y - min_y) * 110540.0, 1.0)

    W, H = 820.0, 320.0
    pad_x, pad_y = 24.0, 22.0
    avail_w = W - 2 * pad_x
    avail_h = H - 2 * pad_y - 26.0  # 底部留给比例尺与经纬度说明
    scale = min(avail_w / span_x_m, avail_h / span_y_m)
    draw_w = span_x_m * scale
    draw_h = span_y_m * scale
    ox = pad_x + (avail_w - draw_w) * 0.5
    oy = pad_y + (avail_h - draw_h) * 0.5

    def proj(lon: float, lat: float) -> tuple[float, float]:
        px = ox + (lon - min_x) * 111320.0 * cos_lat * scale
        py = oy + (max_y - lat) * 110540.0 * scale
        return px, py

    # 3) 按层次顺序绘制（底层的不可种植/无需补种先画，最关键的确定需补种压在最上层）
    draw_order = ("unplantable", "not_needed", "review", "definite_plant")
    opacity_map = {
        "unplantable": "0.55",
        "not_needed": "0.45",
        "review": "0.78",
        "definite_plant": "0.88",
    }
    grouped_paths: dict[str, list[str]] = {k: [] for k in draw_order}
    for tier, rings in valid_feats:
        tkey = tier if tier in grouped_paths else "not_needed"
        for ring in rings:
            coords = [proj(x, y) for x, y in ring]
            d_str = "M" + "L".join(f"{x:.1f},{y:.1f}" for x, y in coords) + "Z"
            grouped_paths[tkey].append(d_str)

    # 4) 自动挑选整百/整十米比例尺
    target_m = 110.0 / max(scale, 1e-6)
    nice_steps = (10, 20, 50, 100, 200, 250, 500, 1000, 2000, 5000)
    bar_m = min(nice_steps, key=lambda v: abs(v - target_m))
    bar_px = max(32.0, min(160.0, bar_m * scale))
    bar_label = f"{bar_m // 1000} km" if bar_m >= 1000 and bar_m % 1000 == 0 else f"{bar_m} m"

    is_en = str(lang).lower().startswith("en")
    aria = "Spatial overview map of detected planting gaps" if is_en else "全园空地空间分布总览图"
    legend_items = (
        [
            ("definite_plant", "Definite Replant"),
            ("review", "Needs Review"),
            ("unplantable", "Unplantable"),
            ("not_needed", "No Action"),
        ]
        if is_en
        else [
            ("definite_plant", "确定需补种"),
            ("review", "待复核"),
            ("unplantable", "不可种植"),
            ("not_needed", "无需补种"),
        ]
    )

    parts = [
        f'<div class="map-box">',
        f'<svg viewBox="0 0 {int(W)} {int(H)}" width="100%" role="img" aria-label="{aria}" '
        'xmlns="http://www.w3.org/2000/svg">',
        f'<rect x="0" y="0" width="{int(W)}" height="{int(H)}" rx="6" fill="#f7f9fa" stroke="#d7dee3"/>',
        # 淡色经纬参考框
        f'<rect x="{ox - 4:.1f}" y="{oy - 4:.1f}" width="{draw_w + 8:.1f}" height="{draw_h + 8:.1f}" '
        'fill="#ffffff" stroke="#e2e8ee" stroke-dasharray="3,3"/>',
    ]
    for tkey in draw_order:
        ds = grouped_paths[tkey]
        if not ds:
            continue
        color = TIER_COLORS.get(tkey, "#6b7280")
        op = opacity_map[tkey]
        parts.append(
            f'<path d="{" ".join(ds)}" fill="{color}" fill-opacity="{op}" '
            f'stroke="{color}" stroke-width="0.45" stroke-opacity="0.9"/>'
        )

    # 指北针（右上角）
    nx, ny = W - 26.0, 26.0
    parts.append(
        f'<g transform="translate({nx:.0f},{ny:.0f})">'
        '<circle cx="0" cy="0" r="13" fill="#ffffff" fill-opacity="0.9" stroke="#cbd5df"/>'
        '<polygon points="0,-9 3.5,3 0,0.5 -3.5,3" fill="#1b2126"/>'
        '<text x="0" y="10.5" text-anchor="middle" font-size="7.5" font-weight="700" '
        'font-family="system-ui,sans-serif" fill="#1b2126">N</text></g>'
    )

    # 比例尺（左下角）
    sx, sy = 18.0, H - 14.0
    parts.append(
        f'<line x1="{sx:.1f}" y1="{sy:.1f}" x2="{sx + bar_px:.1f}" y2="{sy:.1f}" '
        'stroke="#1b2126" stroke-width="2"/>'
        f'<line x1="{sx:.1f}" y1="{sy - 4:.1f}" x2="{sx:.1f}" y2="{sy + 2:.1f}" stroke="#1b2126" stroke-width="1.5"/>'
        f'<line x1="{sx + bar_px:.1f}" y1="{sy - 4:.1f}" x2="{sx + bar_px:.1f}" y2="{sy + 2:.1f}" stroke="#1b2126" stroke-width="1.5"/>'
        f'<text x="{sx + bar_px + 6:.1f}" y="{sy + 3:.1f}" font-size="10.5" '
        f'font-family="ui-monospace,Consolas,monospace" fill="#4a5560">{bar_label}</text>'
    )

    # 范围经纬度角标（右下角）
    bbox_txt = f"{min_x:.4f}°E–{max_x:.4f}°E · {min_y:.4f}°N–{max_y:.4f}°N"
    parts.append(
        f'<text x="{W - 14:.1f}" y="{H - 11:.1f}" text-anchor="end" font-size="10" '
        f'font-family="ui-monospace,Consolas,monospace" fill="#64748b">{bbox_txt}</text>'
    )
    parts.append("</svg>")

    # 图例条
    leg = "".join(
        f'<span class="map-leg-item"><span class="sw" style="background:{TIER_COLORS[k]}"></span>{_e(lbl)}</span>'
        for k, lbl in legend_items
    )
    parts.append(f'<div class="map-legend">{leg}</div></div>')
    return "".join(parts)


def build_report_html(d: dict) -> str:
    """生成报告 HTML。

    `d` 结构（缺字段一律按 0 / 空处理，不会抛错）：

        project      str   工程名（默认 Forest Gap Detection）
        generated_at str   生成时间（已格式化）
        image        dict  {name, width, height, res_m, crs}
        roi          dict  {has_roi, area_sqm}
        grid         dict  {plant_pitch_m, row_pitch_m, azimuth_deg, density_per_ha}
        clearance_m  float 排坑退让距离
        tiers        list  [{key, label, count, area_sqm, hint}]
        estimate     dict  {by_grid, by_area, divergence_pct,
                            points_total, points_grid, points_slot}
        audit        dict  {added, edited, deleted}
        top          list  [{gap_id, cls_label, area_sqm, plants, lon, lat}]
    """
    img = d.get("image") or {}
    roi = d.get("roi") or {}
    grid = d.get("grid") or {}
    est = d.get("estimate") or {}
    audit = d.get("audit") or {}
    tiers = d.get("tiers") or []
    top = d.get("top") or []
    chm = d.get("chm") or {}
    chm_core = chm.get("core")
    chm_veto = chm.get("veto")
    chm_label = chm.get("label") or ""
    chm_default = bool(chm.get("is_default", True))
    is_en = str(d.get("lang") or "zh").lower().startswith("en")

    target_density = float(d.get("target_density") or 150.0)
    if target_density <= 0:
        target_density = 150.0
    single_tree_sqm = 10000.0 / target_density
    min_plant_area = max(0.0, float(d.get("min_plant_area_sqm") or 0.0))
    # 门槛株数按「门槛实际换算用的密度」反推（2026-12-02；默认检测格网实测），没传就按设计密度
    try:
        thr_density = float(d.get("threshold_density") or 0.0)
    except (TypeError, ValueError):
        thr_density = 0.0
    thr_is_grid = thr_density > 0 and str(d.get("threshold_basis") or "").lower() == "grid"
    if thr_density <= 0:
        thr_density = target_density
    min_plant_trees = max(1, round((min_plant_area / 10000.0) * thr_density)) if min_plant_area > 0 else 1
    below = d.get("below_threshold") or {}
    below_count = int(below.get("count") or 0)
    below_sqm = float(below.get("area_sqm") or 0.0)
    if is_en:
        threshold_label = (
            f"≥ {min_plant_trees} trees / {_ha(min_plant_area)}"
            + (f" (per {'detected grid' if thr_is_grid else 'target density'} {thr_density:g}/ha)")
            if min_plant_area > 0
            else "No minimum (all gaps)"
        )
    else:
        threshold_label = (
            f"≥ {min_plant_trees} 株 / {_ha(min_plant_area)}"
            + f"（按{'检测格网' if thr_is_grid else '设计密度'} {thr_density:g} 株/ha）"
            if min_plant_area > 0
            else "不限（含单株）"
        )

    total_area = sum(float(t.get("area_sqm") or 0) for t in tiers)
    total_count = sum(int(t.get("count") or 0) for t in tiers)
    definite = next((t for t in tiers if t.get("key") == "definite_plant"), {})
    def_area = float(definite.get("area_sqm") or 0)
    share = (def_area / total_area * 100) if total_area else 0.0
    spatial_svg = _spatial_map_svg(d.get("map_features") or [], lang="en" if is_en else "zh")

    tier_rows = "".join(
        "<tr>"
        f'<td><span class="sw" style="background:{TIER_COLORS.get(str(t.get("key")), "#6b7280")}"></span>'
        f'{_e(t.get("label"))}</td>'
        f'<td class="num">{int(t.get("count") or 0):,}</td>'
        f'<td class="num">{_ha(t.get("area_sqm"))}<span class="s">({_n(t.get("area_sqm"))} m²)</span></td>'
        f'<td class="num">{(float(t.get("area_sqm") or 0) / total_area * 100) if total_area else 0:.1f}%</td>'
        f'<td class="hint">{_e(t.get("hint", ""))}</td>'
        "</tr>"
        for t in tiers
    )

    top_rows = "".join(
        "<tr>"
        f'<td class="num">{i + 1}</td>'
        f'<td class="mono">{_e(r.get("gap_id"))}</td>'
        f'<td>{_e(r.get("cls_label"))}</td>'
        f'<td class="num">{_ha(r.get("area_sqm"))} <span class="s">({_n(r.get("area_sqm"))} m²)</span></td>'
        f'<td class="num"><b>{_n(r.get("plants"))}</b></td>'
        f'<td class="mono">{float(r.get("lon") or 0):.6f}, {float(r.get("lat") or 0):.6f}</td>'
        "</tr>"
        for i, r in enumerate(top)
    )

    div = float(est.get("divergence_pct") or 0)
    if is_en:
        div_note = (
            f'<span class="warn">Divergence {div:.1f}% — fragmented shapes or edge clearance reduced spots; manual review advised</span>'
            if div > 30
            else f'<span class="ok">Divergence {div:.1f}% — grid and area estimates agree well</span>'
        )
        scope = (
            f'ROI ({_ha(roi.get("area_sqm"))} / {_n(roi.get("area_sqm"))} m²)'
            if roi.get("has_roi")
            else "Full Imagery"
        )
    else:
        div_note = (
            f'<span class="warn">差异 {div:.1f}%，形状破碎或退让吃掉面积，建议复核</span>'
            if div > 30
            else f'<span class="ok">差异 {div:.1f}%，两个口径互相印证</span>'
        )
        scope = (
            f'圈选范围（{_ha(roi.get("area_sqm"))} / {_n(roi.get("area_sqm"))} m²）'
            if roi.get("has_roi")
            else "整幅影像"
        )

    if is_en:
        chm_warn_banner = (
            '<p class="sub" style="margin:8px 0 0;color:#8a5a00">'
            f'⚠️ Non-baseline CHM thresholds used (core {_n(chm_core, 1)} m / veto {_n(chm_veto, 1)} m, {_e(chm_label)}). '
            'Results are <b>not directly comparable</b> to baseline deliveries; cite tree counts under these parameters.</p>'
            if not chm_default else ""
        )
        below_note = (
            f' Under the min. planting threshold ({_e(threshold_label)}), '
            f'<b>{below_count:,}</b> gaps / <b>{_ha(below_sqm)}</b> ({_n(below_sqm)} m²) fall below threshold '
            'and are excluded from planting areas and stakeout points.'
            if min_plant_area > 0 and below_count > 0 else ""
        )
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Planting Gap Survey Report · {_e(img.get("name") or "Forest Gap Detection")}</title>
<style>
  :root {{
    --ink: #1b2126;
    --ink-2: #4a5560;
    --line: #d7dee3;
    --bg-soft: #f5f7f8;
    --accent: #1f7a4d;
    --warn: #b45309;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 26px 30px 40px;
    background: #fff;
    color: var(--ink);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    font-size: 13px;
    line-height: 1.6;
    max-width: 900px;
    margin-inline: auto;
  }}
  h1 {{ font-size: 21px; margin: 0 0 4px; letter-spacing: .2px; }}
  h2 {{
    font-size: 14px; margin: 22px 0 8px; padding-bottom: 4px;
    border-bottom: 1px solid var(--line); color: var(--ink);
  }}
  .sub {{ color: var(--ink-2); font-size: 12px; margin: 0 0 16px; }}
  .cards {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .card {{
    flex: 1 1 130px; border: 1px solid var(--line); border-radius: 8px;
    padding: 8px 10px; background: var(--bg-soft);
  }}
  .card .k {{ font-size: 11px; color: var(--ink-2); }}
  .card .v {{ font-size: 14px; font-weight: 600; margin-top: 1px; }}
  .card .s {{ font-size: 11px; color: var(--ink-2); margin-left: 4px; font-weight: 400; }}
  .card.warn-card {{ border-color: #d9a441; background: #fdf6e6; }}
  .card.warn-card .k {{ color: #8a5a00; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ padding: 5px 6px; border-bottom: 1px solid var(--line); text-align: left; }}
  th {{ font-size: 11.5px; color: var(--ink-2); font-weight: 600; background: var(--bg-soft); }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  td.hint {{ color: var(--ink-2); font-size: 11.5px; }}
  .mono {{ font-family: ui-monospace, Consolas, monospace; font-size: 11.5px; }}
  .sw {{ display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 6px; }}
  .kpi {{ display: flex; gap: 22px; flex-wrap: wrap; margin: 8px 0 4px; }}
  .kpi .n {{ font-size: 20px; font-weight: 700; }}
  .kpi .l {{ font-size: 11.5px; color: var(--ink-2); }}
  .ok {{ color: var(--accent); }}
  .warn {{ color: var(--warn); font-weight: 600; }}
  .note {{
    margin-top: 18px; padding: 10px 12px; border-radius: 8px;
    background: var(--bg-soft); color: var(--ink-2); font-size: 11.5px; line-height: 1.7;
  }}
  .print-bar {{
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 8px 12px; margin: 0 0 16px; border: 1px solid var(--line); border-radius: 8px;
    background: var(--bg-soft); font-size: 12px; color: var(--ink-2);
  }}
  .print-btn {{
    padding: 5px 12px; border: 1px solid var(--accent); border-radius: 5px;
    background: var(--accent); color: #fff; font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .print-btn:hover {{ opacity: .9; }}
  .map-box {{ margin: 8px 0 10px; page-break-inside: avoid; }}
  .map-legend {{
    display: flex; gap: 14px; flex-wrap: wrap; justify-content: center;
    margin-top: 6px; font-size: 11.5px; color: var(--ink-2);
  }}
  .map-leg-item {{ display: inline-flex; align-items: center; }}
  .sign-grid {{
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px;
    margin-top: 16px; padding-top: 10px; border-top: 1px dashed var(--line);
    font-size: 11.5px; color: var(--ink-2); page-break-inside: avoid;
  }}
  .sign-cell {{ display: flex; flex-direction: column; gap: 18px; }}
  .sign-line {{ border-bottom: 1px solid #9aa5b1; height: 1px; }}
  .foot {{ margin-top: 14px; color: var(--ink-2); font-size: 11px; }}
  @media print {{
    @page {{ size: A4 portrait; margin: 12mm 12mm 14mm; }}
    body {{ padding: 0; max-width: none; font-size: 11.5px; }}
    .no-print {{ display: none !important; }}
    h2 {{ page-break-after: avoid; }}
    table {{ page-break-inside: auto; }}
    tr {{ page-break-inside: avoid; }}
    .note {{ background: #fff; border: 1px solid var(--line); }}
  }}
</style>
</head>
<body>

<div class="print-bar no-print">
  <span>Executive Survey Report · Self-contained HTML ready for A4 PDF export</span>
  <button type="button" class="print-btn" onclick="window.print()">Print / Save as PDF</button>
</div>

<h1>Planting Gap Survey Report</h1>
<p class="sub">
  {_e(d.get("project") or "Forest Gap Detection")} ·
  Generated {_e(d.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M"))}
</p>

<h2>1. Imagery &amp; Detection Parameters</h2>
<div class="cards">
  <div class="card"><div class="k">Orthomosaic</div><div class="v" style="font-size:12.5px">{_e(img.get("name") or "—")}</div></div>
  <div class="card"><div class="k">Dimensions</div><div class="v">{_n(img.get("width"))} × {_n(img.get("height"))} px</div></div>
  <div class="card"><div class="k">Resolution</div><div class="v">{_n(img.get("res_m"), 3)} m/px</div></div>
  <div class="card"><div class="k">CRS</div><div class="v" style="font-size:12.5px">{_e(img.get("crs") or "EPSG:4326")}</div></div>
</div>
<div class="cards" style="margin-top:8px">
  <div class="card"><div class="k">Scope</div><div class="v" style="font-size:12.5px">{_e(scope)}</div></div>
  <div class="card"><div class="k">Plant × Row Pitch</div><div class="v">{_n(grid.get("plant_pitch_m"), 2)} × {_n(grid.get("row_pitch_m"), 2)} m</div></div>
  <div class="card"><div class="k">Row Azimuth</div><div class="v">{_n(grid.get("azimuth_deg"), 2)}°</div></div>
  <div class="card"><div class="k">Edge Clearance</div><div class="v">{_n(d.get("clearance_m"), 1)} m<span class="s">{'Off-row ≤2.2 m' if d.get('allow_off_row') else 'Row-aligned (0 m)'}</span></div></div>
  <div class="card"><div class="k">Target Density</div><div class="v">1 ha = {target_density:g} trees<span class="s">{single_tree_sqm:.2f} m²/tree</span></div></div>
  <div class="card"><div class="k">Min. Threshold</div><div class="v" style="font-size:12.5px">{_e(threshold_label)}</div></div>
  <div class="card{' warn-card' if not chm_default else ''}">
    <div class="k">CHM Height Threshold{' · Custom' if not chm_default else ''}</div>
    <div class="v">{_n(chm_core, 1)} / {_n(chm_veto, 1)} m<span class="s">{_e(chm_label)}</span></div>
  </div>
</div>
{chm_warn_banner}

<h2>2. Summary by Planting Tier</h2>
{spatial_svg}
{_stack_svg(tiers, total_area, lang="en")}
<p class="sub" style="margin:6px 0 10px">Total <b>{total_count:,}</b> polygons covering <b>{_ha(total_area)}</b> ({_n(total_area)} m²);
"Definite Replant" accounts for <b class="ok">{int(definite.get("count") or 0):,}</b> gaps /
<b class="ok">{_ha(def_area)}</b> ({_n(def_area)} m²), or <b>{share:.1f}%</b>.{below_note}</p>
<table>
  <thead><tr><th>Tier</th><th class="num">Count</th><th class="num">Area (ha / m²)</th><th class="num">Share</th><th>Description</th></tr></thead>
  <tbody>{tier_rows}</tbody>
</table>

<h2>3. Seedling Procurement &amp; Stakeout Estimate</h2>
<div class="kpi">
  <div><div class="n ok">{_n(est.get("by_grid"))}</div><div class="l">Grid Placement (Authoritative)</div></div>
  <div><div class="n">{_n(est.get("by_area"))}</div><div class="l">Area Conversion (Quick Est.)</div></div>
  <div><div class="n">{_n(est.get("points_total"))}</div><div class="l">Generated Stakeout Points</div></div>
</div>
<p class="sub" style="margin:2px 0 0">
  Point breakdown: Open-patch grid <b>{_n(est.get("points_grid"))}</b> + Edge snap <b>{_n(est.get("points_snap", 0))}</b> + Vacant slots <b>{_n(est.get("points_slot"))}</b> ·
  {div_note}
</p>

<h2>4. Manual Review Audit Trail</h2>
<div class="kpi">
  <div><div class="n">{_n(audit.get("added"))}</div><div class="l">Manual Added</div></div>
  <div><div class="n">{_n(audit.get("edited"))}</div><div class="l">Manual Edited</div></div>
  <div><div class="n">{_n(audit.get("deleted"))}</div><div class="l">Manual Deleted</div></div>
  <div><div class="n">{_n(audit.get("manual_exclude_count", 0))}</div><div class="l">Manual Excluded ({_n(audit.get("manual_exclude_sqm", 0.0), 1)} m²)</div></div>
</div>
<p class="sub" style="margin:2px 0 0">
  Manual excluded: {_n(audit.get("manual_exclude_count", 0))} gaps / {_n(audit.get("manual_exclude_sqm", 0.0), 1)} m².
  Per-feature audit flags (<span class="mono">edited</span> / <span class="mono">source</span>) are preserved in
  <span class="mono">04-All-Features-Summary.csv</span>; see <span class="mono">00-README.md</span> for bundle usage.
</p>

<h2>5. Top {len(top)} Priority Planting Gaps</h2>
<table>
  <thead><tr><th class="num">#</th><th>Gap ID</th><th>Class</th><th class="num">Area (ha / m²)</th><th class="num">Est. Trees</th><th>Centroid (Lon, Lat)</th></tr></thead>
  <tbody>{top_rows or '<tr><td colspan="6" style="color:#8a8a8a">No data</td></tr>'}</tbody>
</table>

<div class="note">
  <b>Methodology Notes</b><br>
  1. "Definite Replant" = Open Patch + Vacant Slot + Manual Add; "Needs Review" requires visual confirmation;
  "No Action" covers normal alley gaps; "Unplantable" covers roads, water, offices, and undeveloped areas.<br>
  2. Grid placement uses a <span class="mono">{_n(grid.get("plant_pitch_m"), 2)} m × {_n(grid.get("row_pitch_m"), 2)} m</span>
  triangular planting lattice with <span class="mono">{_n(d.get("clearance_m"), 1)} m</span> edge clearance;
  area conversion uses <span class="mono">{single_tree_sqm:.2f} m²/tree</span> (<span class="mono">1 ha = {target_density:g} trees</span>),
  min. threshold <span class="mono">{_e(threshold_label)}</span>.<br>
  3. Field stakeout reminder: young palms may exist nearby, verify on site.<br>
  4. CHM height threshold (core <span class="mono">{_n(chm_core, 1)} m</span> / veto <span class="mono">{_n(chm_veto, 1)} m</span>, {_e(chm_label)})
  defines canopy height cutoffs.<br>
  5. Self-contained single-file HTML; press <span class="mono">Ctrl + P</span> to print or save as A4 PDF.
</div>

<div class="sign-grid">
  <div class="sign-cell"><span>Surveyed By / Date</span><span class="sign-line"></span></div>
  <div class="sign-cell"><span>Reviewed By / Date</span><span class="sign-line"></span></div>
  <div class="sign-cell"><span>Approved By / Date</span><span class="sign-line"></span></div>
</div>

<p class="foot">Forest Gap Detection · Planting Gap Survey Report · Generated by Desktop App</p>

</body>
</html>
"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>补种勘察一页报告 · {_e(img.get("name") or "Forest Gap Detection")}</title>
<style>
  :root {{
    --ink: #1b2126;
    --ink-2: #4a5560;
    --line: #d7dee3;
    --bg-soft: #f5f7f8;
    --accent: #1f7a4d;
    --warn: #b45309;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 26px 30px 40px;
    background: #fff;
    color: var(--ink);
    font-family: system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
    font-size: 13px;
    line-height: 1.6;
    max-width: 900px;
    margin-inline: auto;
  }}
  h1 {{ font-size: 21px; margin: 0 0 4px; letter-spacing: .3px; }}
  h2 {{
    font-size: 14px; margin: 22px 0 8px; padding-bottom: 4px;
    border-bottom: 1px solid var(--line); color: var(--ink);
  }}
  .sub {{ color: var(--ink-2); font-size: 12px; margin: 0 0 16px; }}
  .cards {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .card {{
    flex: 1 1 130px; border: 1px solid var(--line); border-radius: 8px;
    padding: 8px 10px; background: var(--bg-soft);
  }}
  .card .k {{ font-size: 11px; color: var(--ink-2); }}
  .card .v {{ font-size: 14px; font-weight: 600; margin-top: 1px; }}
  .card .s {{ font-size: 11px; color: var(--ink-2); margin-left: 4px; font-weight: 400; }}
  /* 非默认 CHM 阈值：整张卡片描黄边，避免被当成基线数字引用 */
  .card.warn-card {{ border-color: #d9a441; background: #fdf6e6; }}
  .card.warn-card .k {{ color: #8a5a00; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
  th, td {{ padding: 5px 6px; border-bottom: 1px solid var(--line); text-align: left; }}
  th {{ font-size: 11.5px; color: var(--ink-2); font-weight: 600; background: var(--bg-soft); }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  td.hint {{ color: var(--ink-2); font-size: 11.5px; }}
  .mono {{ font-family: ui-monospace, Consolas, monospace; font-size: 11.5px; }}
  .sw {{ display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 6px; }}
  .kpi {{ display: flex; gap: 22px; flex-wrap: wrap; margin: 8px 0 4px; }}
  .kpi div {{ }}
  .kpi .n {{ font-size: 20px; font-weight: 700; }}
  .kpi .l {{ font-size: 11.5px; color: var(--ink-2); }}
  .ok {{ color: var(--accent); }}
  .warn {{ color: var(--warn); font-weight: 600; }}
  .note {{
    margin-top: 18px; padding: 10px 12px; border-radius: 8px;
    background: var(--bg-soft); color: var(--ink-2); font-size: 11.5px; line-height: 1.7;
  }}
  .print-bar {{
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 8px 12px; margin: 0 0 16px; border: 1px solid var(--line); border-radius: 8px;
    background: var(--bg-soft); font-size: 12px; color: var(--ink-2);
  }}
  .print-btn {{
    padding: 5px 12px; border: 1px solid var(--accent); border-radius: 5px;
    background: var(--accent); color: #fff; font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .print-btn:hover {{ opacity: .9; }}
  .map-box {{ margin: 8px 0 10px; page-break-inside: avoid; }}
  .map-legend {{
    display: flex; gap: 14px; flex-wrap: wrap; justify-content: center;
    margin-top: 6px; font-size: 11.5px; color: var(--ink-2);
  }}
  .map-leg-item {{ display: inline-flex; align-items: center; }}
  .sign-grid {{
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px;
    margin-top: 16px; padding-top: 10px; border-top: 1px dashed var(--line);
    font-size: 11.5px; color: var(--ink-2); page-break-inside: avoid;
  }}
  .sign-cell {{ display: flex; flex-direction: column; gap: 18px; }}
  .sign-line {{ border-bottom: 1px solid #9aa5b1; height: 1px; }}
  .foot {{ margin-top: 14px; color: var(--ink-2); font-size: 11px; }}
  @media print {{
    @page {{ size: A4 portrait; margin: 12mm 12mm 14mm; }}
    body {{ padding: 0; max-width: none; font-size: 11.5px; }}
    .no-print {{ display: none !important; }}
    h2 {{ page-break-after: avoid; }}
    table {{ page-break-inside: auto; }}
    tr {{ page-break-inside: avoid; }}
    .note {{ background: #fff; border: 1px solid var(--line); }}
  }}
</style>
</head>
<body>

<div class="print-bar no-print">
  <span>管理层勘察交付报告 · 单文件自包含 HTML，支持一键打印或另存为 A4 PDF</span>
  <button type="button" class="print-btn" onclick="window.print()">打印 / 保存 PDF</button>
</div>

<h1>补种勘察一页报告</h1>
<p class="sub">
  {_e(d.get("project") or "Forest Gap Detection")} ·
  生成于 {_e(d.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M"))}
</p>

<h2>一、影像与检测参数</h2>
<div class="cards">
  <div class="card"><div class="k">正射影像</div><div class="v" style="font-size:12.5px">{_e(img.get("name") or "—")}</div></div>
  <div class="card"><div class="k">影像尺寸</div><div class="v">{_n(img.get("width"))} × {_n(img.get("height"))} px</div></div>
  <div class="card"><div class="k">地面分辨率</div><div class="v">{_n(img.get("res_m"), 3)} m/px</div></div>
  <div class="card"><div class="k">坐标系</div><div class="v" style="font-size:12.5px">{_e(img.get("crs") or "EPSG:4326")}</div></div>
</div>
<div class="cards" style="margin-top:8px">
  <div class="card"><div class="k">检测范围</div><div class="v" style="font-size:12.5px">{_e(scope)}</div></div>
  <div class="card"><div class="k">株距 × 行距</div><div class="v">{_n(grid.get("plant_pitch_m"), 2)} × {_n(grid.get("row_pitch_m"), 2)} m</div></div>
  <div class="card"><div class="k">行向方位角</div><div class="v">{_n(grid.get("azimuth_deg"), 2)}°</div></div>
  <div class="card"><div class="k">排坑退让与策略</div><div class="v">{_n(d.get("clearance_m"), 1)} m<span class="s">{'允许离行 ≤2.2 m' if d.get('allow_off_row') else '严格对行 0 m'}</span></div></div>
  <div class="card"><div class="k">设计密度</div><div class="v">1 ha = {target_density:g} 株<span class="s">{single_tree_sqm:.2f} m²/株</span></div></div>
  <div class="card"><div class="k">最小起种门槛</div><div class="v" style="font-size:12.5px">{_e(threshold_label)}</div></div>
  <div class="card{' warn-card' if not chm_default else ''}">
    <div class="k">CHM 高度阈值{' · 非默认' if not chm_default else ''}</div>
    <div class="v">{_n(chm_core, 1)} / {_n(chm_veto, 1)} m<span class="s">{_e(chm_label)}</span></div>
  </div>
</div>
{'<p class="sub" style="margin:8px 0 0;color:#8a5a00">⚠️ 本次使用<b>非 Stage 14 基线</b>的 CHM 阈值（救援 ' + _n(chm_core, 1) + ' m / 否决 ' + _n(chm_veto, 1) + ' m，' + _e(chm_label) + '）。结果<b>不可与历史交付数字直接对比</b>，苗木量与放样点数需按本报告口径引用。</p>' if not chm_default else ''}

<h2>二、业务口径汇总</h2>
{spatial_svg}
{_stack_svg(tiers, total_area)}
<p class="sub" style="margin:6px 0 10px">全园共 <b>{total_count:,}</b> 个多边形，合计 <b>{_ha(total_area)}</b>（{_n(total_area)} m²）；
其中可直接用于苗木量的「确定需补种」为 <b class="ok">{int(definite.get("count") or 0):,}</b> 块 /
<b class="ok">{_ha(def_area)}</b>（{_n(def_area)} m²），占 <b>{share:.1f}%</b>。
{f'按最小起种门槛（{_e(threshold_label)}），另有 <b>{below_count:,}</b> 块 / <b>{_ha(below_sqm)}</b>（{_n(below_sqm)} m²）归入「低于起种规模」，未计入本次仅可补种区与放样点。' if min_plant_area > 0 and below_count > 0 else ''}</p>
<table>
  <thead><tr><th>口径</th><th class="num">块数</th><th class="num">面积 (ha / m²)</th><th class="num">占比</th><th>说明</th></tr></thead>
  <tbody>{tier_rows}</tbody>
</table>

<h2>三、苗木采购与放样估算</h2>
<div class="kpi">
  <div><div class="n ok">{_n(est.get("by_grid"))}</div><div class="l">网格排坑法（权威放样点数）</div></div>
  <div><div class="n">{_n(est.get("by_area"))}</div><div class="l">面积折算法（快速估算）</div></div>
  <div><div class="n">{_n(est.get("points_total"))}</div><div class="l">实际生成放样点</div></div>
</div>
<p class="sub" style="margin:2px 0 0">
  放样点构成：连片正格点 <b>{_n(est.get("points_grid"))}</b> 个 + 边缘吸附 <b>{_n(est.get("points_snap", 0))}</b> 个 + 单株空缺 <b>{_n(est.get("points_slot"))}</b> 个 ·
  {div_note}
</p>

<h2>四、人工复核留痕</h2>
<div class="kpi">
  <div><div class="n">{_n(audit.get("added"))}</div><div class="l">人工新增（补画漏检）</div></div>
  <div><div class="n">{_n(audit.get("edited"))}</div><div class="l">人工改判（含边界修正）</div></div>
  <div><div class="n">{_n(audit.get("deleted"))}</div><div class="l">人工剔除（误报）</div></div>
  <div><div class="n">{_n(audit.get("manual_exclude_count", 0))}</div><div class="l">人工排除（{_n(audit.get("manual_exclude_sqm", 0.0), 1)} m²）</div></div>
</div>
<p class="sub" style="margin:2px 0 0">
  人工排除 {_n(audit.get("manual_exclude_count", 0))} 块 / {_n(audit.get("manual_exclude_sqm", 0.0), 1)} m²；以上为本交付包相对算法原始结果的净改动；改判与剔除的原始记录保存在交付包的
  <span class="mono">04-全部地物汇总表.csv</span> 中（<span class="mono">edited</span> /
  <span class="mono">source</span> 字段），各文件用途见 <span class="mono">00-文件用途说明.md</span>。
</p>

<h2>五、重点连片空地 Top {len(top)}</h2>
<table>
  <thead><tr><th class="num">#</th><th>编号</th><th>类别</th><th class="num">面积 (m²)</th><th class="num">预计株数</th><th>中心经纬度</th></tr></thead>
  <tbody>{top_rows or '<tr><td colspan="6" style="color:#8a8a8a">无数据</td></tr>'}</tbody>
</table>

<div class="note">
  <b>口径说明</b><br>
  ① 「确定需补种」= 连片空地 + 株位空缺，可直接用于苗木采购；「待复核」需人工确认后才计入；
  「无需补种」为林间空隙（正常行间缝隙）；「不可种植」为道路 / 水体 / 办公生活区 / 未开发林，已按像素扣除。<br>
  ② 排坑法按 <span class="mono">{_n(grid.get("plant_pitch_m"), 2)} m × {_n(grid.get("row_pitch_m"), 2)} m</span>
  三角种植网格逐格判定，退让 <span class="mono">{_n(d.get("clearance_m"), 1)} m</span>；
  面积法按 <span class="mono">{single_tree_sqm:.2f} m²/株</span>折算（<span class="mono">1 ha = {target_density:g} 株</span>），最小起种门槛为 <span class="mono">{_e(threshold_label)}</span>。两者差异大于 30% 时说明斑块形状破碎，应以排坑法为准。<br>
  ③ 放样点现场施工提醒：附近可能有小树，现场确认。<br>
  ④ CHM 高度阈值（救援 <span class="mono">{_n(chm_core, 1)} m</span> / 否决 <span class="mono">{_n(chm_veto, 1)} m</span>，
  {_e(chm_label)}档）决定「多高才算树」。大疆 DSM 平滑会让树高被低估约 40%，
  换到幼龄林时需在桌面端「⚙ 检测参数」里切档，否则会大面积误判。<br>
  ⑤ 本报告为单文件 HTML，可直接 <span class="mono">Ctrl + P</span> 打印为 A4 PDF，无外部依赖。
</div>

<div class="sign-grid">
  <div class="sign-cell"><span>勘察 / 制图（签字 &amp; 日期）</span><span class="sign-line"></span></div>
  <div class="sign-cell"><span>人工复核确认（签字 &amp; 日期）</span><span class="sign-line"></span></div>
  <div class="sign-cell"><span>园区主管审批（签字 &amp; 日期）</span><span class="sign-line"></span></div>
</div>

<p class="foot">Forest Gap Detection · 补种勘察一页报告 · 由桌面端自动生成</p>

</body>
</html>
"""


# ============================================================================
#  自检
# ============================================================================
def _selftest() -> int:
    sample = {
        "project": "WGR17 油棕园",
        "generated_at": "2026-10-18 17:40",
        "image": {"name": "WGR17-002.tif", "width": 47130, "height": 44686,
                  "res_m": 0.033, "crs": "EPSG:4326"},
        "roi": {"has_roi": True, "area_sqm": 1_234_567},
        "grid": {"plant_pitch_m": 8.35, "row_pitch_m": 7.23,
                 "azimuth_deg": 0.67, "density_per_ha": 161.7},
        "clearance_m": 0.5,
        "tiers": [
            {"key": "definite_plant", "label": "确定需补种", "count": 702,
             "area_sqm": 309143, "hint": "连片空地 + 株位空缺"},
            {"key": "review", "label": "待复核", "count": 465,
             "area_sqm": 40593, "hint": "证据不足"},
            {"key": "not_needed", "label": "无需补种", "count": 251,
             "area_sqm": 13277, "hint": "林间空隙"},
            {"key": "unplantable", "label": "不可种植", "count": 308,
             "area_sqm": 71715, "hint": "道路/水体/建筑/未开发"},
        ],
        "estimate": {"by_grid": 3691, "by_area": 4637, "divergence_pct": 25.7,
                     "points_total": 3691, "points_grid": 3320, "points_snap": 80, "points_slot": 291},
        "chm": {"core": 5.2, "veto": 1.2, "label": "成熟林", "is_default": True},
        "audit": {"added": 12, "edited": 37, "deleted": 64, "manual_exclude_count": 5, "manual_exclude_sqm": 320.5},
        "top": [
            {"gap_id": "r038912_c020480-G0001", "cls_label": "连片空地",
             "area_sqm": 5771.53, "plants": 86, "lon": 111.2039, "lat": 1.1838},
        ],
        "map_features": [
            {
                "tier": "definite_plant",
                "rings": [[(111.200, 1.180), (111.202, 1.180), (111.202, 1.182), (111.200, 1.182), (111.200, 1.180)]],
            },
            {
                "tier": "unplantable",
                "rings": [[(111.203, 1.181), (111.204, 1.181), (111.204, 1.183), (111.203, 1.183), (111.203, 1.181)]],
            },
        ],
    }
    out = build_report_html(sample)
    # ⚠️ 不能直接搜 "http://" —— 内联 SVG 的 xmlns 就是 http://www.w3.org/2000/svg，
    #    那是**命名空间标识符，不会发起请求**。要查的是真正会拉资源的东西。
    import re as _re
    external = _re.findall(
        r'(?:<link\b[^>]*href|<script\b[^>]*src|<img\b[^>]*src|@import|url\()\s*["\']?(https?:)?//',
        out,
        _re.I,
    )
    checks = [
        ("单文件自包含（无外部 link/script/img/@import）", not external),
        ("无外部图片", "<img" not in out),
        ("有打印样式", "@media print" in out and "A4" in out),
        ("有内联 SVG", "<svg" in out),
        ("含嵌入式空间分布矢量总览图", "全园空地空间分布总览图" in out and 'class="map-box"' in out),
        ("含一键打印 PDF 按钮", "window.print()" in out),
        ("含管理层签核栏", 'class="sign-grid"' in out),
        ("含三档口径", "确定需补种" in out and "待复核" in out and "不可种植" in out),
        ("含放样估算", "网格排坑法" in out and "3,691" in out),
        ("含人工留痕", "人工新增" in out and "人工剔除" in out),
        ("含人工排除（U4）", "人工排除 5 块 / 320.5 m²" in out),
        ("含 Top 表", "r038912_c020480-G0001" in out),
        ("含放样点现场施工提醒（U0）", "附近可能有小树，现场确认" in out),
        ("含参数卡片", "8.35" in out and "7.23" in out and "0.67" in out),
        ("含 CHM 阈值卡片", "CHM 高度阈值" in out and "5.2 / 1.2 m" in out),
        # ⚠️ 不能搜 "非默认" —— CSS 注释里也有这三个字，会永远命中。
        #    要搜**渲染出来的卡片标题**。
        ("默认档不标「非默认」", "CHM 高度阈值 · 非默认" not in out),
        ("HTML 结构完整", out.startswith("<!DOCTYPE html>") and out.rstrip().endswith("</html>")),
    ]
    bad = 0
    for label, ok in checks:
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}")
        if not ok:
            bad += 1
    # 非默认档：卡片描黄边 + 顶部提示"不可与历史数字对比"
    sample2 = dict(sample)
    sample2["chm"] = {"core": 2.2, "veto": 0.5, "label": "幼龄林", "is_default": False}
    out2 = build_report_html(sample2)
    checks2 = [
        ("非默认档高亮卡片", "warn-card" in out2),
        ("非默认档标出档位名", "幼龄林" in out2),
        ("非默认档给出不可对比提示", "不可与历史交付数字直接对比" in out2),
        ("非默认档写出实际阈值", "2.2 / 0.5 m" in out2),
    ]
    for label, ok in checks2:
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}")
        if not ok:
            bad += 1

    # U5：自定义密度 + 最小起种门槛 + 公顷（ha）展示
    sample3 = dict(sample)
    sample3["target_density"] = 136
    sample3["min_plant_area_sqm"] = 367.65
    sample3["below_threshold"] = {"count": 120, "area_sqm": 18500.0}
    out3 = build_report_html(sample3)
    checks3 = [
        ("U5 含公顷单位（ha）", "30.91 ha" in out3),
        ("U5 含自定义密度（1 ha = 136 株）", "1 ha = 136 株" in out3 and "73.53 m²/株" in out3),
        ("U5 含最小起种门槛卡片", "最小起种门槛" in out3 and "≥ 5 株 / 0.037 ha" in out3),
        ("U5 含低于起种规模统计", "低于起种规模" in out3 and "1.85 ha" in out3),
    ]
    for label, ok in checks3:
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}")
        if not ok:
            bad += 1

    # 2026-12-02：门槛按检测格网实测密度换算 —— 株数按格网密度反推，并写明依据
    # （设计 148 → 5 株 = 338 m²；格网 157.9 → 5 株 = 316.66 m²。按设计密度反推 316.66 m² 只得 5 株，
    #   这里用 300 m²：格网 157.9 → 4.7 ≈ 5 株，设计 148 → 4.4 ≈ 4 株，两种口径给出不同株数）
    sample4 = dict(sample)
    sample4["target_density"] = 148
    sample4["threshold_density"] = 157.9
    sample4["threshold_basis"] = "grid"
    sample4["min_plant_area_sqm"] = 300.0
    out4 = build_report_html(sample4)
    sample4b = dict(sample4)
    sample4b.pop("threshold_density")
    sample4b.pop("threshold_basis")
    out4b = build_report_html(sample4b)
    checks4 = [
        ("门槛按格网密度反推株数（≥ 5 株）", "≥ 5 株 / 0.030 ha" in out4),
        ("门槛写明按检测格网换算", "按检测格网 157.9 株/ha" in out4),
        ("设计密度卡片仍写 148", "1 ha = 148 株" in out4),
        ("旧前端不传 → 按设计密度（≥ 4 株）", "≥ 4 株 / 0.030 ha" in out4b and "按设计密度 148 株/ha" in out4b),
    ]
    for label, ok in checks4:
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}")
        if not ok:
            bad += 1

    # 英文报告自检
    sample_en = dict(sample3)
    sample_en["lang"] = "en"
    out_en = build_report_html(sample_en)
    checks_en = [
        ("英文报告声明 lang=en", '<html lang="en">' in out_en),
        ("英文报告含标题与章节", "Planting Gap Survey Report" in out_en and "Summary by Planting Tier" in out_en),
        ("英文报告含密度与门槛", "1 ha = 136 trees" in out_en and "Min. Threshold" in out_en),
        ("英文报告无外部图片与资源", "<img" not in out_en and "@media print" in out_en),
    ]
    for label, ok in checks_en:
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}")
        if not ok:
            bad += 1

    # 空数据不能崩
    try:
        build_report_html({})
        print("  [OK  ] 空数据不崩")
    except Exception as e:  # noqa: BLE001
        print(f"  [FAIL] 空数据不崩：{e}")
        bad += 1
    print(f"\n{'✅ 全部通过' if bad == 0 else f'❌ {bad} 项失败'}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    if "--demo" in sys.argv:
        p = Path("output/补种勘察一页报告.html")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(build_report_html(json.loads(sys.stdin.read() or "{}")), encoding="utf-8")
        print(p)
        sys.exit(0)
    print("用法：python scripts/report_summary.py --selftest | --demo < data.json")
