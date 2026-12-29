# -*- coding: utf-8 -*-
"""R1 共用夹具：Python `planting_points` 与前端 `estimate()` 逐点对账。

为什么要有这份"两端读同一个 JSON"的夹具（执行单 R1 验收 2）
------------------------------------------------------------
交付导出走 Python（UTM 绝对格点 + pyproj 严格换算），地图预览走 TS
（局部等距近似）。同一块空地，两边算出来的株位**必须逐点一致**：
否则现场按 CSV 放样、办公室在地图上看的却是另一个位置，几乎没有比这更糟的错。

第四轮之前两边"株位空缺吸附"的写法就不一样（Python 用 xy_to_grid 各自 round，
TS 试 floor/ceil 两行取近者），交付点与地图点能差一整个株距。R1 修好 Python 后，
用这份夹具把一致性钉死；以后任一侧再改算法，CI 会立刻报出来。

夹具内容
--------
`desktop/tests/fixtures/points-shared.json`（**入库**，TS 测试不需要 Python 环境）：
  · grid        —— 给 TS `estimate({planting_grid})` 的网格参数与全局锚点
  · clearance_m —— 退让
  · features    —— 同一组 GeoJSON：凸形株位 / 凹形株位 / 改判来的株位 / 带洞多边形
                    / 无局部相位的连片空地 / 被沟切成两块的空地，每块都带 `lattice_origin_utm` 与
                    `lattice_origin_lonlat`（两者由 pyproj 严格互算，不能各写各的）
  · python_points —— Python `generate_planting_points()` 的权威结果

用法
----
    .venv/Scripts/python.exe scripts/test_shared_points.py            # 重新生成夹具
    .venv/Scripts/python.exe scripts/test_shared_points.py --verify   # 校验已提交夹具仍与 Python 一致

`--verify` 进 `check_all.py` 第 12d 层：防止有人改了 Python 算法却忘了重生成夹具，
让 TS 侧的"对账"变成和一份过期答案对账。
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pyproj import Transformer  # noqa: E402
from shapely.geometry import LineString, Point, Polygon, box, mapping  # noqa: E402
from shapely.ops import transform as shp_transform  # noqa: E402

import grid_prior as GP  # noqa: E402
from planting_points import dedup_radius, generate_planting_points, preview_frame  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "desktop" / "tests" / "fixtures" / "points-shared.json"

TARGET_CRS = "EPSG:32649"       # UTM 49N
WGS84 = "EPSG:4326"
CLEARANCE_M = 0.5

# 用**旋转**格网（30°），别用 0°：0° 会把"投影到 (du,dv)"这一步退化成坐标轴，
# 掩盖错行 / 方位相关的错误。株距行距沿用本园实测规格。
PITCH = 8.45
ROW = 7.32
SKEW = PITCH / 2
AZ = 30.0
ORIGIN_X, ORIGIN_Y = 522700.0, 131500.0

TR_TO_WGS = Transformer.from_crs(TARGET_CRS, WGS84, always_xy=True)


def to_lonlat(x: float, y: float) -> list[float]:
    lon, lat = TR_TO_WGS.transform(x, y)
    return [float(lon), float(lat)]


def grid_model() -> GP.GridModel:
    return GP.GridModel(
        plant_pitch_m=PITCH, row_pitch_m=ROW, skew_offset_m=SKEW,
        origin_x_m=ORIGIN_X, origin_y_m=ORIGIN_Y, row_azimuth_deg=AZ,
        quality=0.9, method="fixture", density_per_ha=1e4 / (PITCH * ROW),
    )


def nearby_node(target: tuple[float, float], base: tuple[float, float] | None = None) -> tuple[float, float]:
    """取 base 格网上离 target 最近的一个**格点**当局部相位原点。

    为什么要绕这一圈：TS 用局部等距近似（metersPerDeg），Python 用 UTM
    （含 k0=0.9996 的投影比例）。离原点 500 m 时两者能差 25 cm —— 这是
    **既有口径差异，不是 R1 的 bug**，但会淹没 < 1 cm 的对账线。
    真实结果里 ``lattice_origin_utm`` 本来就是"这块空地附近的格点"
    （`lattice_phase_origin` 按空地质心求得），所以夹具也要照做：
    把原点平移若干个整格（**格点集合完全不变**），让两端都在要素附近比较。
    """
    bx, by = base if base is not None else (ORIGIN_X, ORIGIN_Y)
    a = math.radians(AZ)
    ux, uy, vx, vy = math.cos(a), math.sin(a), -math.sin(a), math.cos(a)
    dx, dy = target[0] - bx, target[1] - by
    j = round((dx * vx + dy * vy) / ROW)
    i = round((dx * ux + dy * uy - j * SKEW) / PITCH)
    # 平移 (i, j) 个基矢 = 同一个格点集合换一个 (0,0)
    return (bx + i * PITCH * ux + j * SKEW * ux + j * ROW * vx,
            by + i * PITCH * uy + j * SKEW * uy + j * ROW * vy)


def feature(gap_id: str, cls: str, geom, local_origin: tuple[float, float] | None):
    """UTM 几何 → WGS84 GeoJSON，并写入两端各自读的局部相位属性。"""
    geom_wgs = shp_transform(TR_TO_WGS.transform, geom)
    props: dict = {"gap_id": gap_id, "class": cls, "area_sqm": round(float(geom.area), 3)}
    if local_origin is not None:
        props["lattice_origin_utm"] = [round(local_origin[0], 6), round(local_origin[1], 6)]
        props["lattice_origin_lonlat"] = [round(v, 10) for v in to_lonlat(*local_origin)]
        props["lattice_phase"] = "local"
    return {"type": "Feature", "geometry": mapping(geom_wgs), "properties": props}


def build_cells_feature(gap_id: str = "S6-cells-two-units",
                        dx2: float = 2.5, dy2: float = 1.7) -> dict:
    """R13：一块横跨两个 80 m 单元的大空地，两端必须逐点一致。

    两个单元给**不同的相位**（右边那个整体偏移 dx2 / dy2），每半边各自
    对准本侧格点。Python 用 `cell` 索引算 UTM 方框，TS 用同一单元投影出的
    `rect_lonlat` 裁剪 —— 这个用例就是在卡这两种表示是否等价。
    """
    cell = GP.LATTICE_CELL_M
    i0 = int(math.floor(ORIGIN_X / cell))
    j0 = int(math.floor(ORIGIN_Y / cell))
    x0, y0 = i0 * cell, j0 * cell
    big = box(x0 + 20, y0 + 10, x0 + 140, y0 + 70)       # 横跨 x0+cell 的单元边界
    cells = []
    for k, ci in enumerate((i0, i0 + 1)):
        cx0, cy0 = ci * cell, j0 * cell
        base = (ORIGIN_X + (dx2 if k else 0.0), ORIGIN_Y + (dy2 if k else 0.0))
        o = nearby_node((cx0 + cell / 2, cy0 + cell / 2), base=base)
        corners = [to_lonlat(px, py) for px, py in
                   ((cx0, cy0), (cx0 + cell, cy0),
                    (cx0 + cell, cy0 + cell), (cx0, cy0 + cell))]
        cells.append({
            "cell": [ci, j0],
            "origin_utm": [round(o[0], 6), round(o[1], 6)],
            "origin_lonlat": [round(v, 10) for v in to_lonlat(*o)],
            "rect_lonlat": [round(min(float(c[0]) for c in corners), 10),
                            round(min(float(c[1]) for c in corners), 10),
                            round(max(float(c[0]) for c in corners), 10),
                            round(max(float(c[1]) for c in corners), 10)],
            "coherence": 0.6, "support": 53, "source": "own",
        })
    geom_wgs = shp_transform(TR_TO_WGS.transform, big)
    return {
        "type": "Feature", "geometry": mapping(geom_wgs),
        "properties": {
            "gap_id": gap_id, "class": "open_patch",
            "area_sqm": round(float(big.area), 3),
            "lattice_phase": "cells", "lattice_cells": cells,
        },
    }


def build_features() -> list[dict]:
    feats: list[dict] = []

    # ① 凸形株位空缺 —— R1 的反例坐标（审查探针在 30° 格网上实测）：
    #    质心离真最近格点 4.342 m，旧 xy_to_grid+round 会选到隔壁行的格点（偏一个株距）。
    p1 = (522681.0796, 131500.7145)
    feats.append(feature("S1-convex-slot", "vacant_slot",
                         box(p1[0] - 6, p1[1] - 6, p1[0] + 6, p1[1] + 6),
                         nearby_node(p1)))

    # ② 凹形（L 形）株位空缺：质心必须仍在面内，否则两边"面内点"的取法不同，
    #    测的就不是吸附算法而是回退策略了。这里用一个浅缺口的 L 形。
    L = Polygon([
        (522800.0, 131600.0), (522824.0, 131600.0), (522824.0, 131612.0),
        (522812.0, 131612.0), (522812.0, 131624.0), (522800.0, 131624.0),
    ])
    assert L.contains(L.centroid), "凹形用例的质心必须落在面内"
    feats.append(feature("S2-concave-slot", "vacant_slot", L,
                         nearby_node((float(L.centroid.x), float(L.centroid.y)))))

    # ③ 人工改判来的株位空缺（原本是连片空地大小，改判后固定 1 株）——
    #    这是 R1 描述里最容易触发的真实场景：质心本来离格点 3.7~4.9 m。
    c3 = (522910.0, 131710.0)
    feats.append(feature("S3-relabeled-slot", "vacant_slot",
                         box(522900.0, 131700.0, 522920.0, 131720.0),
                         nearby_node(c3)))

    # ④ 带洞多边形（连片空地）：格点必须避开内环，且用**另一个局部相位**，
    #    验证"每块空地各自原点"在两端一致。
    outer = box(523002.0, 131802.0, 523034.0, 131834.0)
    hole = box(523013.0, 131813.0, 523023.0, 131823.0)
    with_hole = Polygon(outer.exterior.coords, [hole.exterior.coords])
    phase_base = (ORIGIN_X + 2.3, ORIGIN_Y - 1.7)     # 与全局相位不同的另一块
    feats.append(feature("S4-open-with-hole", "open_patch", with_hole,
                         nearby_node((523018.0, 131818.0), base=phase_base)))

    # ⑤ 没有局部相位的连片空地（手画 / 编辑过）：两端都必须退回全局锚点。
    #    （远处的情况见 ⑦：有 preview_frame 之前，离锚点 566 m 就差 25 cm。）
    feats.append(feature("S5-open-global", "open_patch",
                         box(522707.0, 131507.0, 522717.0, 131517.0), None))

    # ⑥ R13：跨两个 80 m 单元的大空地，每个单元一个相位
    feats.append(build_cells_feature())

    # ⑦ 执行单 14.6：离全局锚点约 1.4 km 的手画空地（没有局部相位）。
    #    以前夹具故意不放远处（见 ⑤ 的注释），把"前端局部等距 vs UTM"的差异藏起来了；
    #    真实的手画空地可以在园区任何位置。grid.preview_frame 修好后必须 < 1 cm。
    feats.append(feature("S7-far-manual", "manual_add",
                         box(523900.0, 132300.0, 523912.0, 132312.0), None))

    # ⑨ 执行单 15.3：两单元边界近邻交界去重用例 —— 相邻单元相位只差 1.0 m，
    #    专抓「逐块计算时前端漏做块内去重」导致的双点重影（间距 < 5.12 m）。
    feats.append(build_cells_feature("S9-cells-seam-dedup", dx2=0.8, dy2=0.6))

    # ⑩ 被 2 m 宽的排水沟斜着切成两块的连片空地（新引擎避开细水沟，2026-12-29）：
    #    同一编号、几何是 MultiPolygon，两端都要两块各自排点，且沟里和沟边 0.5 m 内没有点。
    patch = box(523202.0, 132002.0, 523242.0, 132032.0)
    ditch = LineString([(523210.0, 132000.0), (523236.0, 132034.0)]).buffer(1.0, cap_style="flat")
    halves = patch.difference(ditch)
    assert halves.geom_type == "MultiPolygon" and len(halves.geoms) == 2, "用例要被切成正好两块"
    feats.append(feature("S10-split-by-ditch", "open_patch", halves,
                         nearby_node((523222.0, 132017.0))))

    return feats


def build_overlap_case() -> tuple[list[dict], list[dict]]:
    """R3a：一套局部相位 + 一套全局相位（手画）叠在同一块地上，两端必须给同一批点。

    手画要素刻意放在列表**最前面**，验证两端都按"可信度"排序而不是靠调用方给对顺序。
    局部相位相对全局格网偏移到**格点三角形的外心**（(u+v)/3，距离 0.577×株距），
    这是 R3a 审查探针里最坏的一种偏移：旧阈值 0.5×株距 时两套点会全部留下
    （56 → 112 点）。`nearby_node` 平移整数个基矢不改变相位差，只把原点挪到
    要素附近，好让 TS 的局部等距近似与 UTM 的偏差不淹没 1 cm 对账线。
    """
    ov = box(ORIGIN_X - 18, ORIGIN_Y - 18, ORIGIN_X + 6, ORIGIN_Y + 6)
    geom_wgs = shp_transform(TR_TO_WGS.transform, ov)
    geo = mapping(geom_wgs)

    # 30° 格网的两个基矢 → 三角形外心（等边时即重心）
    _a = math.radians(AZ)
    ux, uy = PITCH * math.cos(_a), PITCH * math.sin(_a)
    vx = SKEW * math.cos(_a) - ROW * math.sin(_a)
    vy = SKEW * math.sin(_a) + ROW * math.cos(_a)
    worst = ((ux + vx) / 3.0, (uy + vy) / 3.0)
    local = nearby_node((ORIGIN_X - 6, ORIGIN_Y - 6),
                        base=(ORIGIN_X + worst[0], ORIGIN_Y + worst[1]))
    f_local = {
        "type": "Feature", "geometry": geo,
        "properties": {
            "gap_id": "OV-local", "class": "open_patch",
            "area_sqm": round(float(ov.area), 3),
            "lattice_phase": "local",
            "lattice_origin_utm": [round(local[0], 6), round(local[1], 6)],
            "lattice_origin_lonlat": [round(v, 10) for v in to_lonlat(*local)],
        },
    }
    # 同一几何给两个要素（共享 geometry 对象在 JSON 里会各写一份，没问题）
    f_manual = {
        "type": "Feature", "geometry": mapping(geom_wgs),
        "properties": {
            "gap_id": "OV-manual", "class": "manual_add",
            "area_sqm": round(float(ov.area), 3),
            "source": "manual", "edited": True,
        },
    }
    feats = [f_manual, f_local]        # 低优先级在前
    g = grid_model()
    r = generate_planting_points(feats, g, clearance_m=CLEARANCE_M)
    pts = [{"gap_id": p["gap_id"], "lon": float(p["lon"]), "lat": float(p["lat"]),
            "utm_x": float(p["utm_x"]), "utm_y": float(p["utm_y"])} for p in r["points"]]
    return feats, pts


def build_off_row_case() -> tuple[dict, int, list[dict]]:
    """N2：放样树行策略 2 选 1 专用夹具（严格对行 0 m 拒收 vs 允许脱离树行 ≤2.2 m 吸附）。"""
    o10 = (523400.0, 132000.0)
    f10 = feature("S8-elastic-snap", "open_patch",
                  box(o10[0] + 0.9, o10[1] - 4.0, o10[0] + 6.5, o10[1] + 4.0), o10)
    g = grid_model()
    r_strict = generate_planting_points([f10], g, clearance_m=CLEARANCE_M, allow_off_row=False)
    r_flex = generate_planting_points([f10], g, clearance_m=CLEARANCE_M, allow_off_row=True)
    flex_pts = [
        {"gap_id": p["gap_id"], "source": p["source"], "lon": float(p["lon"]), "lat": float(p["lat"]),
         "utm_x": float(p["utm_x"]), "utm_y": float(p["utm_y"])}
        for p in r_flex["points"]
    ]
    return f10, int(r_strict["total"]), flex_pts


def python_points(feats: list[dict], allow_off_row: bool = False) -> list[dict]:
    g = grid_model()
    out: list[dict] = []
    # 逐块跑：跨要素去重是 R3 的范围，这里要卡的是"同一块空地两端逐点一致"，
    # 逐块比较比整组比较更严格（整组时两块互相去重可能掩盖各自多算/少算）。
    for f in feats:
        r = generate_planting_points([f], g, clearance_m=CLEARANCE_M, allow_off_row=allow_off_row)
        for p in r["points"]:
            out.append({
                "gap_id": p["gap_id"],
                "source": p["source"],
                "lon": float(p["lon"]),
                "lat": float(p["lat"]),
                "utm_x": float(p["utm_x"]),
                "utm_y": float(p["utm_y"]),
            })
    return out


def build_fixture() -> dict:
    feats = build_features()
    pts = python_points(feats, allow_off_row=False)
    ov_feats, ov_pts = build_overlap_case()
    off_feat, off_strict, off_flex = build_off_row_case()
    anchor = to_lonlat(ORIGIN_X, ORIGIN_Y)
    return {
        "schema": "fgd-points-fixture/1",
        "description": "R1 / N2 共用夹具：Python planting_points 与 TS estimate 逐点与 source 对账（< 1 cm）",
        "grid": {
            "plant_pitch_m": PITCH,
            "row_pitch_m": ROW,
            "skew_offset_m": SKEW,
            "row_azimuth_deg": AZ,
            "azimuth_deg": AZ,
            "anchor_lon": anchor[0],
            "anchor_lat": anchor[1],
            "quality": 0.9,
            "crs": TARGET_CRS,
            # 与 /gaps 的 grid_anchor_wgs84 同一个函数算（执行单 14.6）
            "preview_frame": preview_frame(TR_TO_WGS, ORIGIN_X, ORIGIN_Y, PITCH, ROW, SKEW, AZ),
        },
        "clearance_m": CLEARANCE_M,
        "features": feats,
        "python_points": pts,
        # R3：重叠 + 两套相位的一组（整组一起跑，才会走跨要素去重）
        "overlap": {"features": ov_feats, "python_points": ov_pts},
        # N2：2 选 1 树行策略对照（严格对行=0 vs 允许离行=1 且 source=snap）
        "off_row": {
            "feature": off_feat,
            "strict_total": off_strict,
            "flex_points": off_flex,
        },
    }


def verify(data: dict) -> int:
    """校验入库夹具仍与 Python 当前实现逐点一致。"""
    expected = python_points(data["features"])
    got = data["python_points"]
    failures = 0

    def chk(ok: bool, label: str, detail: str = "") -> None:
        nonlocal failures
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
        if not ok:
            failures += 1

    chk(len(expected) == len(got), "点数一致", f"Python {len(expected)} / 夹具 {len(got)}")
    if len(expected) == len(got):
        worst = 0.0
        for a, b in zip(expected, got):
            if a["gap_id"] != b["gap_id"]:
                chk(False, "gap_id 顺序一致", f"{a['gap_id']} vs {b['gap_id']}")
                break
            worst = max(worst, math.hypot(a["utm_x"] - b["utm_x"],
                                          a["utm_y"] - b["utm_y"]))
        else:
            chk(worst < 0.01, "逐点 UTM 距离 < 1 cm", f"最大 {worst:.4f} m")
    # 每类用例都必须真的产生点，否则"两边都是 0 点"也能假装通过
    by_gap: dict[str, int] = {}
    for p in got:
        by_gap[p["gap_id"]] = by_gap.get(p["gap_id"], 0) + 1
    for f in data["features"]:
        gid = f["properties"]["gap_id"]
        chk(by_gap.get(gid, 0) >= 1, f"{gid} 有点位", f"{by_gap.get(gid, 0)} 个")
    chk(by_gap.get("S4-open-with-hole", 0) > 5, "带洞多边形排坑数合理",
        f"{by_gap.get('S4-open-with-hole', 0)} 个")

    # ---- R3 重叠用例：整组跑出来的点必须与夹具一致 ----
    ov = data.get("overlap")
    if not ov:
        chk(False, "夹具有 R3 重叠用例")
    else:
        # 用夹具里的 features 重算（不能用硬编码的 build_overlap_case，
        # 否则改了夹具要素却仍与旧答案自比，校验就形同虚设）
        r_ov = generate_planting_points(ov["features"], grid_model(),
                                        clearance_m=CLEARANCE_M)
        expected_ov = [
            {"gap_id": p["gap_id"], "lon": float(p["lon"]), "lat": float(p["lat"]),
             "utm_x": float(p["utm_x"]), "utm_y": float(p["utm_y"])}
            for p in r_ov["points"]
        ]
        got_ov = ov["python_points"]
        chk(len(expected_ov) == len(got_ov), "R3 重叠组点数一致",
            f"Python {len(expected_ov)} / 夹具 {len(got_ov)}")
        if len(expected_ov) == len(got_ov):
            worst_ov = max(
                (math.hypot(a["utm_x"] - b["utm_x"], a["utm_y"] - b["utm_y"])
                 for a, b in zip(expected_ov, got_ov)), default=0.0)
            chk(worst_ov < 0.01, "R3 重叠组逐点一致", f"最大 {worst_ov:.4f} m")
        # 任意两点间距 >= 1.05 × 覆盖半径（R3a 验收线）
        xy = [(p["utm_x"], p["utm_y"]) for p in got_ov]
        min_d = min((math.hypot(a[0] - b[0], a[1] - b[1])
                     for i, a in enumerate(xy) for b in xy[i + 1:]), default=999.0)
        thr = dedup_radius(PITCH, ROW, SKEW)
        chk(min_d >= thr - 0.01, "R3a 任意两点间距 >= 1.05 × 覆盖半径",
            f"最小 {min_d:.3f} m / 门槛 {thr:.3f} m")

    # ---- N2 树行策略 2 选 1 用例 ----
    off = data.get("off_row")
    if not off:
        chk(False, "夹具有 N2 树行策略对照用例")
    else:
        g = grid_model()
        f10 = off["feature"]
        rs = generate_planting_points([f10], g, clearance_m=CLEARANCE_M, allow_off_row=False)
        rf = generate_planting_points([f10], g, clearance_m=CLEARANCE_M, allow_off_row=True)
        chk(rs["total"] == 0 and off.get("strict_total") == 0,
            "N2 严格对行（0 m）拒收偏位空腔", f"strict={rs['total']}")
        want_f = off.get("flex_points") or []
        chk(rf["total"] == len(want_f) and rf["total"] >= 1
            and all(p["source"] == "snap" for p in rf["points"]),
            "N2 允许脱离树行（≤2.2 m）吸附入腔且 source='snap'",
            f"flex={rf['total']}")

    print(f"\n{'✅ 全部通过' if failures == 0 else f'❌ {failures} 项失败'}")
    return 0 if failures == 0 else 1


def main() -> int:
    if "--verify" in sys.argv:
        if not FIXTURE.exists():
            print(f"[FAIL] 找不到夹具 {FIXTURE}；先不带参数跑一次生成")
            return 1
        print("=== R1 共用夹具校验（Python 侧） ===")
        return verify(json.loads(FIXTURE.read_text(encoding="utf-8")))

    data = build_fixture()
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已生成 {FIXTURE.relative_to(ROOT)}：{len(data['features'])} 个要素 / "
          f"{len(data['python_points'])} 个权威点")
    print("=== 生成后即时校验 ===")
    return verify(data)


if __name__ == "__main__":
    sys.exit(main())
