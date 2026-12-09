"""人工分区（MVP 第 1~3 片：排除区 + 树龄分区 + 已知道路/水体）的回归测试。

纯合成几何与小型内存栅格、不读大影像，秒级，进 check_all --fast。要守住的性质：

1. **不画分区 = 不变**：分区文件里没有排除区 / 排除区碰不到任何空地时，要素逐字不变；
2. **排除区内不留成片的可种空地**：处理后每块仍是需补种的空地，与排除区的交集都小于面积门槛；
3. **改判的部分写清来源**：``class_method`` 以 ``+zone`` 结尾、``class_reason`` 写明"用户圈定的排除区"；
4. **只动需补种的 4 类**：道路 / 水体 / 已是非种植区的要素原样保留；
5. **读分区文件要宽容**：不认识的类型、非法树龄、非多边形、空几何跳过并给提示；
   非法 exclude.as 回退普通排除区并提示；带投影 crs 的文件会换算回经纬度；
6. **树龄分区覆盖阈值场**：按大树 / 中等树 / 小苗三档写入 ``ChmThresholdField``，重叠时首命中优先，
   兼容 ``from_constant`` 手动模式，且指纹对顺序 / 档位 / 几何敏感、空列表不污染缓存指纹；
7. **已知道路 / 水体（第 3 片）**：最高优先级写入 ``road`` / ``water``（``class_method="user_zone"``），
   硬切相交空地且零重叠、保留窄沟/小塘（≥ 1 m²）、道路压过水体时零重叠。

跑法：.venv/Scripts/python.exe scripts/test_zones.py
"""
from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pyproj import Transformer  # noqa: E402
from shapely.geometry import box, mapping, shape  # noqa: E402
from shapely.ops import unary_union  # noqa: E402

import process_image as PI  # noqa: E402

shp_transform = PI.shp_transform

sys.stdout.reconfigure(encoding="utf-8")
failures = 0

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / ".tmp" / "test_zones"
TMP.mkdir(parents=True, exist_ok=True)


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
    if not ok:
        failures += 1


SRC = "EPSG:4326"
TO_UTM = Transformer.from_crs(SRC, PI.work_crs(), always_xy=True)
TO_SRC = Transformer.from_crs(PI.work_crs(), SRC, always_xy=True)


def fwd(x, y, z=None):
    return TO_UTM.transform(x, y)


def bwd(x, y, z=None):
    return TO_SRC.transform(x, y)


# 真实园区附近取一个 UTM 原点，所有合成几何按米画
OX, OY = TO_UTM.transform(111.2000, 1.1800)
ARGS = SimpleNamespace(min_area=30.0, node_tol_ratio=0.35, elongate_ratio=2.2,
                       min_coverage_for_slot=0.15)
MIN_AREA = ARGS.min_area


def ll_box(x0, y0, x1, y1):
    """以 (OX, OY) 为原点、单位米的矩形 → 经纬度多边形。"""
    return shp_transform(bwd, box(OX + x0, OY + y0, OX + x1, OY + y1))


def gap(gid: str, cls: str, x0, y0, x1, y1) -> dict:
    g = ll_box(x0, y0, x1, y1)
    a = shp_transform(fwd, g).area
    return {"type": "Feature", "geometry": mapping(g), "properties": {
        "gap_id": gid, "class": cls, "class_label": PI.CLASS_LABEL_CN.get(cls, cls),
        "class_method": "planting_grid_prior", "area_sqm": round(a, 2),
        "centroid_utm": [0.0, 0.0]}}


def write_zones(name: str, feats: list[dict], crs_name: str | None = None) -> str:
    fc: dict = {"type": "FeatureCollection", "features": feats}
    if crs_name:
        fc["crs"] = {"type": "name", "properties": {"name": crs_name}}
    p = TMP / name
    p.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
    return str(p)


def zone(kind: str | None, geom, zid: str = "Z1", **extra) -> dict:
    props = {"zone_id": zid, **extra}
    if kind is not None:
        props["kind"] = kind
    return {"type": "Feature", "geometry": mapping(geom), "properties": props}


def area_m2(geom) -> float:
    return shp_transform(fwd, geom).area


def run_excl(features: list[dict], zones_path: str):
    logs: list[str] = []
    out, n, a = PI._apply_exclusion_zones(copy.deepcopy(features), zones_path,
                                         say=logs.append, grid=None, args=ARGS, src_crs=SRC)
    return out, n, a, logs


def plantable_inside(out: list[dict], excl_geom) -> list[tuple[str, float]]:
    res = []
    for f in out:
        pr = f["properties"]
        if pr["class"] in PI.PLANTABLE_GAP_CLASSES:
            a = area_m2(shape(f["geometry"]).intersection(excl_geom))
            res.append((pr["gap_id"], a))
    return res


# ---------------------------------------------------------------------------
print("\n[1] 读分区文件")
bowtie = {"type": "Polygon", "coordinates": [[
    list(bwd(OX, OY)), list(bwd(OX + 10, OY + 10)), list(bwd(OX + 10, OY)),
    list(bwd(OX, OY + 10)), list(bwd(OX, OY))]]}
p_mixed = write_zones("mixed.geojson", [
    zone("exclude", ll_box(0, 0, 10, 10), "Z1"),
    {"type": "Feature", "geometry": mapping(ll_box(5, 0, 12, 10)),
     "properties": {"zone_id": "Z1r", "kind": "exclude", "as": "road"}},
    {"type": "Feature", "geometry": mapping(ll_box(12, 0, 18, 10)),
     "properties": {"zone_id": "Z1w", "kind": "exclude", "as": "water"}},
    {"type": "Feature", "geometry": mapping(ll_box(18, 0, 20, 10)),
     "properties": {"zone_id": "Z1bad", "kind": "exclude", "as": "alien"}},
    zone("age", ll_box(20, 0, 30, 10), "Z2", age="mature"),
    zone("age", ll_box(25, 0, 35, 10), "Z2b", age="invalid_age"),
    zone("future_kind", ll_box(30, 0, 40, 10), "Z2c"),
    zone(None, ll_box(40, 0, 50, 10), "Z3"),
    {"type": "Feature", "geometry": mapping(shp_transform(bwd, box(OX, OY, OX + 1, OY + 1)).centroid),
     "properties": {"zone_id": "Z4", "kind": "exclude"}},
    {"type": "Feature", "geometry": bowtie, "properties": {"zone_id": "Z5", "kind": "exclude"}},
])
zs, notes = PI.load_zones(p_mixed)
check(len(zs.get("exclude", [])) == 3, "普通排除区收 3 个（Z1 + 回退的 Z1bad + 修好的自相交 Z5）",
      f"exclude={len(zs.get('exclude', []))}")
check(len(zs.get("exclude_road", [])) == 1 and len(zs.get("exclude_water", [])) == 1,
      "识别 as=road 与 as=water 并分别归组",
      f"road={len(zs.get('exclude_road', []))}, water={len(zs.get('exclude_water', []))}")
check(any("Z1bad" in n and "普通排除区" in n for n in notes), "非法 as 值回退普通排除区并提示")
check(len(zs.get("age", [])) == 1 and zs["age"][0][0] == "mature",
      "收有效 kind=age（mature）的树龄分区，不当成排除区",
      f"age={[(a, round(area_m2(g), 1)) for a, g in zs.get('age', [])]}")
check(any("Z2b" in n and "age" in n for n in notes), "非法 age 值的树龄分区跳过并提示")
check(any("Z2c" in n and "不支持" in n for n in notes), "不认识的 kind 给出「不支持」提示")
check(any("Z3" in n and "未标注" in n for n in notes), "没标 kind 的分区给出提示")
check(any("Z4" in n and "多边形" in n for n in notes), "点要素给出「只支持多边形」提示")

utm_zone = {"type": "Feature", "geometry": mapping(box(OX, OY, OX + 10, OY + 10)),
            "properties": {"zone_id": "U1", "kind": "exclude"}}
p_utm = write_zones("utm.geojson", [utm_zone], crs_name=PI.work_crs())
zs_utm, _ = PI.load_zones(p_utm)
g_utm = zs_utm["exclude"][0]
check(abs(area_m2(g_utm) - 100.0) < 0.5 and g_utm.bounds[0] < 180,
      "带投影 crs 的分区换算回经纬度", f"面积 {area_m2(g_utm):.2f} m²")

try:
    PI.load_zones(str(TMP / "missing.geojson"))
    check(False, "分区文件不存在时报错")
except FileNotFoundError:
    check(True, "分区文件不存在时报错")

# ---------------------------------------------------------------------------
print("\n[2] 不画分区 = 不变")
FEATS = [
    gap("G1", PI.CLASS_OPEN_PATCH, 0, 0, 20, 20),        # 400 m²
    gap("G2", PI.CLASS_VACANT_SLOT, 40, 0, 48, 8),       # 64 m²
    gap("R1", "road", 0, 30, 60, 36),                    # 道路
]
p_far = write_zones("far.geojson", [zone("exclude", ll_box(200, 200, 220, 220))])
out, n, a, logs = run_excl(FEATS, p_far)
check(out == FEATS and n == 0 and a == 0.0, "排除区碰不到任何空地 → 要素逐字不变")
p_age_only = write_zones("age_only.geojson", [zone("age", ll_box(0, 0, 20, 20), age="young")])
out, n, a, logs = run_excl(FEATS, p_age_only)
check(out == FEATS and any("没有排除区" in x for x in logs), "只有树龄分区、无排除区 → 排除区后处理不变并提示")
out, n, a, logs = run_excl(FEATS, str(TMP / "nope.geojson"))
check(out == FEATS and any("读取失败" in x for x in logs), "分区文件读不了 → 不中断、不变")

# ---------------------------------------------------------------------------
print("\n[3] 排除区内不留成片的可种空地")
cases = {
    "整块盖住": ll_box(-5, -5, 25, 25),
    "盖住左半": ll_box(-5, -5, 10, 25),
    "擦边 1 m 宽（20 m²）": ll_box(-5, -5, 1, 25),
    "盖住大半、区外剩 2 m（40 m²）": ll_box(-5, -5, 18, 25),
    "斜穿": shp_transform(bwd, box(OX - 5, OY + 8, OX + 60, OY + 12)),
}
for label, eg in cases.items():
    p = write_zones("case.geojson", [zone("exclude", eg)])
    try:
        out, n, a, logs = run_excl(FEATS, p)
    except NotImplementedError as e:
        check(False, f"{label}", f"{e}")
        continue
    ins = plantable_inside(out, eg)
    worst = max((x for _gid, x in ins), default=0.0)
    check(worst < MIN_AREA, f"{label}：区内可种面积 < {MIN_AREA:g} m²", f"最大 {worst:.1f} m²，改判 {n} 块 / {a:.0f} m²")
    und = [f for f in out if f["properties"]["class"] == PI.CLASS_UNDEVELOPED]
    tagged = all(f["properties"]["class_method"].endswith("+zone")
                 and "用户圈定的排除区" in f["properties"]["class_reason"] for f in und)
    check(tagged, f"{label}：改判部分写明来源（+zone / 用户圈定的排除区）", f"{len(und)} 块")
    road = [f for f in out if f["properties"]["class"] == "road"]
    check(road == [FEATS[2]], f"{label}：道路原样保留")
    ids = [f["properties"]["gap_id"] for f in out]
    check(len(ids) == len(set(ids)), f"{label}：ID 不重复", ",".join(ids))
    kept = unary_union([shape(f["geometry"]) for f in out
                        if f["properties"]["class"] in PI.PLANTABLE_GAP_CLASSES
                        or f["properties"]["class"] == PI.CLASS_UNDEVELOPED]) if out else None
    orig = unary_union([shape(f["geometry"]) for f in FEATS[:2]])
    grew = area_m2(kept.difference(orig)) if kept is not None else 0.0
    check(grew < 0.01, f"{label}：不会长出原来没有的面积", f"{grew:.3f} m²")

# ---------------------------------------------------------------------------
print("\n[4] 已是非种植区的要素不再处理")
und_feat = gap("U1", PI.CLASS_UNDEVELOPED, 0, 0, 20, 20)
und_feat["properties"]["class_method"] = "planting_grid_prior+mask"
p_all = write_zones("all.geojson", [zone("exclude", ll_box(-5, -5, 25, 25))])
try:
    out, n, a, logs = run_excl([und_feat], p_all)
    check(out == [und_feat] and n == 0, "林区掩膜已改判的块不再加 +zone")
except NotImplementedError as e:
    check(False, "林区掩膜已改判的块不再加 +zone", str(e))

# ---------------------------------------------------------------------------
print("\n[5] 树龄分区覆盖 ChmThresholdField（首命中 / 手动底值 / 指纹隔离）")
import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from rasterio.transform import from_bounds as _from_bounds  # noqa: E402
import elevation as ELEV  # noqa: E402

b_ll = ll_box(0, 0, 200, 200).bounds
chm_tif = TMP / "syn_young_chm.tif"
tr_ll = _from_bounds(*b_ll, 100, 100)
with rasterio.open(
    chm_tif, "w", driver="GTiff", height=100, width=100, count=1,
    dtype="float32", crs="EPSG:4326", transform=tr_ll,
) as dst:
    dst.write(np.full((1, 100, 100), 1.5, dtype=np.float32))


def sample_field(field: ELEV.ChmThresholdField, xm: float, ym: float) -> tuple[float, float]:
    lon, lat = bwd(OX + xm, OY + ym)
    col, row = (~field.grid_transform) * (lon, lat)
    r = max(0, min(field.core_grid.shape[0] - 1, int(row)))
    c = max(0, min(field.core_grid.shape[1] - 1, int(col)))
    return float(field.core_grid[r, c]), float(field.veto_grid[r, c])


fld = ELEV.ChmThresholdField(chm_tif)
c0, v0 = sample_field(fld, 30, 100)
check(abs(c0 - 2.0) < 0.05 and abs(v0 - 0.45) < 0.05,
      "全幼苗底图自动阈值场初始为 2.0 / 0.45 m", f"{c0:.2f}/{v0:.2f}")

st_apply = fld.apply_age_zones([
    ("mature", ll_box(0, 0, 120, 200)),
    ("young", ll_box(60, 0, 160, 200)),
    ("mid", ll_box(160, 0, 200, 200)),
])
check(st_apply["zones"] == 3 and st_apply["cells"] > 0, "apply_age_zones 应用 3 个树龄分区", str(st_apply))
c_left, v_left = sample_field(fld, 30, 100)
c_ov, v_ov = sample_field(fld, 90, 100)
c_yng, v_yng = sample_field(fld, 140, 100)
c_mid, v_mid = sample_field(fld, 180, 100)
check(abs(c_left - 5.2) < 1e-4 and abs(v_left - 1.2) < 1e-4,
      "大树/空地区（mature）覆盖为 5.2 / 1.2 m", f"{c_left:.2f}/{v_left:.2f}")
check(abs(c_ov - 5.2) < 1e-4 and abs(v_ov - 1.2) < 1e-4,
      "重叠区遵循首命中优先（先画的 mature 不被后画的 young 覆盖）", f"{c_ov:.2f}/{v_ov:.2f}")
check(abs(c_yng - 2.0) < 1e-4 and abs(v_yng - 0.45) < 1e-4,
      "小苗区（young）覆盖为 2.0 / 0.45 m", f"{c_yng:.2f}/{v_yng:.2f}")
check(abs(c_mid - 3.5) < 1e-4 and abs(v_mid - 0.8) < 1e-4,
      "中等树区（mid）覆盖为 3.5 / 0.8 m", f"{c_mid:.2f}/{v_mid:.2f}")

fld_const = ELEV.ChmThresholdField.from_constant(chm_tif, core_chm=5.2, veto_chm=1.2)
fld_const.apply_age_zones([("young", ll_box(0, 0, 100, 200))])
cc_in, vc_in = sample_field(fld_const, 50, 100)
cc_out, vc_out = sample_field(fld_const, 150, 100)
check(abs(cc_in - 2.0) < 1e-4 and abs(vc_in - 0.45) < 1e-4
      and abs(cc_out - 5.2) < 1e-4 and abs(vc_out - 1.2) < 1e-4,
      "手动 CHM 模式（from_constant）+ 小苗分区：区内 2.0/0.45，区外保持 5.2/1.2",
      f"in={cc_in:.2f}/{vc_in:.2f}, out={cc_out:.2f}/{vc_out:.2f}")

sig_empty = PI._age_zones_fingerprint([])
sig_a1 = PI._age_zones_fingerprint([("mature", ll_box(0, 0, 50, 50))])
sig_a2 = PI._age_zones_fingerprint([("mature", ll_box(0, 0, 50, 50))])
sig_b = PI._age_zones_fingerprint([("mid", ll_box(0, 0, 50, 50))])
sig_c = PI._age_zones_fingerprint([("mature", ll_box(10, 0, 60, 50))])
check(sig_empty == "" and len(sig_a1) == 16 and sig_a1 == sig_a2,
      "树龄分区指纹：空列表为空串，同输入稳定复现 16 位哈希", sig_a1)
check(sig_a1 != sig_b and sig_a1 != sig_c,
      "改树龄档位或改位置都会触发新瓦片缓存指纹", f"{sig_a1} vs {sig_b} vs {sig_c}")

# ---------------------------------------------------------------------------
print("\n[6] 已知道路 / 水体（第 3 片：最高优先级写入 + 硬切零重叠 + 窄沟保留）")
# 6a. 一条 2 m 宽排水沟横穿 20x20 m 连片空地（400 m²）→ 切成南北两半 + 写入 water 且零重叠
ditch = ll_box(-2, 9, 22, 11)  # 24 m × 2 m = 48 m²
p_ditch = write_zones("ditch.geojson", [{
    "type": "Feature", "geometry": mapping(ditch),
    "properties": {"zone_id": "X1", "kind": "exclude", "as": "water"},
}])
out_d, n_d, a_d, logs_d = run_excl(FEATS, p_ditch)
waters = [f for f in out_d if f["properties"]["class"] == "water"]
plant_d = [f for f in out_d if f["properties"]["class"] in PI.PLANTABLE_GAP_CLASSES]
w_union = unary_union([shape(f["geometry"]) for f in waters])
ov_d = sum(area_m2(shape(f["geometry"]).intersection(w_union)) for f in plant_d)
check(len(waters) == 1 and waters[0]["properties"]["class_method"] == "user_zone",
      "排水沟写入 water 要素且标明 user_zone", f"n={len(waters)}, id={waters[0]['properties']['gap_id'] if waters else ''}")
check(len(plant_d) == 3 and ov_d < 1e-3,
      "跨沟空地被硬切成两块独立可种块（+ 原 G2 共 3 块）且与水体零重叠",
      f"plantable={len(plant_d)}, overlap={ov_d:.4f} m²")
check(len({f["properties"]["gap_id"] for f in out_d}) == len(out_d), "切分后所有 ID 唯一")

# 6b. 水塘整块盖住 G1 → G1 消失、完全变成 water
pond = ll_box(-2, -2, 22, 22)
p_pond = write_zones("pond.geojson", [{
    "type": "Feature", "geometry": mapping(pond),
    "properties": {"zone_id": "X2", "kind": "exclude", "as": "water"},
}])
out_p, _, _, _ = run_excl(FEATS, p_pond)
ov_p = sum(area_m2(shape(f["geometry"]).intersection(pond))
           for f in out_p if f["properties"]["class"] in PI.PLANTABLE_GAP_CLASSES)
check(ov_p < 1e-3 and any(f["properties"]["class"] == "water" for f in out_p),
      "水塘盖住整块空地 → 0 m² 可种空地残留，转为 water", f"overlap={ov_p:.4f} m²")

# 6c. 道路与水体交叉 → 道路优先级高于水体，两者零重叠
road_z = ll_box(8, -2, 12, 22)
p_rw = write_zones("road_water.geojson", [
    {"type": "Feature", "geometry": mapping(ditch), "properties": {"zone_id": "X1", "kind": "exclude", "as": "water"}},
    {"type": "Feature", "geometry": mapping(road_z), "properties": {"zone_id": "X2", "kind": "exclude", "as": "road"}},
])
out_rw, _, _, _ = run_excl(FEATS, p_rw)
r_u = unary_union([shape(f["geometry"]) for f in out_rw if f["properties"]["class"] == "road"])
w_u = unary_union([shape(f["geometry"]) for f in out_rw if f["properties"]["class"] == "water"])
rw_ov = area_m2(r_u.intersection(w_u))
check(rw_ov < 1e-3 and area_m2(r_u) > 90.0 and area_m2(w_u) > 35.0,
      "用户道路压过用户水体 → 道路胜出、水体让位，两者零重叠",
      f"road={area_m2(r_u):.1f} m², water={area_m2(w_u):.1f} m², ov={rw_ov:.4f} m²")

# 6d. 窄水沟（1.5 m × 12 m = 18 m² < 30 m² min_area）仍显式写入 water 且切开空地
narrow_ditch = ll_box(4, 9.25, 16, 10.75)  # 18 m²
p_narrow = write_zones("narrow_ditch.geojson", [{
    "type": "Feature", "geometry": mapping(narrow_ditch),
    "properties": {"zone_id": "X3", "kind": "exclude", "as": "water"},
}])
out_n, _, _, _ = run_excl(FEATS, p_narrow)
narrow_w = [f for f in out_n if f["properties"]["class"] == "water"]
check(len(narrow_w) == 1 and abs(narrow_w[0]["properties"]["area_sqm"] - 18.0) < 0.5,
      "小于 30 m² 的手画窄排水沟（18 m²）仍保留写入 water",
      f"area={narrow_w[0]['properties']['area_sqm'] if narrow_w else 0}")

# 夹具只在本次运行里用，跑完删掉（AGENTS.md 第 8 条：.tmp/ 里的东西用完即删）
shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'全部通过' if failures == 0 else f'失败 {failures} 项'}")
sys.exit(1 if failures else 0)
