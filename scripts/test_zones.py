"""人工分区（MVP 第 1~2 片：排除区 + 树龄分区）的回归测试。

纯合成几何与小型内存栅格、不读大影像，秒级，进 check_all --fast。要守住的性质：

1. **不画分区 = 不变**：分区文件里没有排除区 / 排除区碰不到任何空地时，要素逐字不变；
2. **排除区内不留成片的可种空地**：处理后每块仍是需补种的空地，与排除区的交集都小于面积门槛；
3. **改判的部分写清来源**：``class_method`` 以 ``+zone`` 结尾、``class_reason`` 写明"用户圈定的排除区"；
4. **只动需补种的 4 类**：道路 / 水体 / 已是非种植区的要素原样保留；
5. **读分区文件要宽容**：不认识的类型、非法树龄、非多边形、空几何跳过并给提示；
   带投影 crs 的文件会换算回经纬度；
6. **树龄分区覆盖阈值场**：按大树 / 中等树 / 小苗三档写入 ``ChmThresholdField``，重叠时首命中优先，
   兼容 ``from_constant`` 手动模式，且指纹对顺序 / 档位 / 几何敏感、空列表不污染缓存指纹。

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
    zone("age", ll_box(20, 0, 30, 10), "Z2", age="mature"),
    zone("age", ll_box(25, 0, 35, 10), "Z2b", age="invalid_age"),
    zone("future_kind", ll_box(30, 0, 40, 10), "Z2c"),
    zone(None, ll_box(40, 0, 50, 10), "Z3"),
    {"type": "Feature", "geometry": mapping(shp_transform(bwd, box(OX, OY, OX + 1, OY + 1)).centroid),
     "properties": {"zone_id": "Z4", "kind": "exclude"}},
    {"type": "Feature", "geometry": bowtie, "properties": {"zone_id": "Z5", "kind": "exclude"}},
])
zs, notes = PI.load_zones(p_mixed)
check(len(zs.get("exclude", [])) == 2, "只收 kind=exclude 的多边形（含修好的自相交）",
      f"exclude={len(zs.get('exclude', []))}")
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

# 夹具只在本次运行里用，跑完删掉（AGENTS.md 第 8 条：.tmp/ 里的东西用完即删）
shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{'全部通过' if failures == 0 else f'失败 {failures} 项'}")
sys.exit(1 if failures else 0)
