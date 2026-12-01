"""周期图格网 + 局部相位（grid_prior.lattice_from_tops / lattice_phase_origin）的回归测试。

纯合成点集、不读影像，秒级，可进 CI。造一个"像真园子"的场景：
两块种植区**相位不同**（起点错开半个株距）、树位有 0.4 m 抖动、20% 缺株，再混入 5% 杂点。
要守住的性质：

1. 周期图能从全图点集恢复株距与方位（不受两块相位不同的影响）；
2. 每块区域内单独求的相位能把该区域的真实格点对准（全局一个相位对不准另一块）；
3. 随机点的周期图对比度远低于真实格网（据此判"不是规整种植园"→ 退回旧勘察）。

跑法：.venv/Scripts/python.exe scripts/test_lattice.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import grid_prior as GP  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
failures = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global failures
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
    if not ok:
        failures += 1


PITCH, AZ = 8.55, 59.0
ROW, SKEW = PITCH * np.sin(np.radians(60)), PITCH / 2
rng = np.random.default_rng(42)


def block(origin, x_range, y_range):
    """一块种植区：真实格点（裁到范围内）+ 抖动 + 缺株。"""
    a1, a2, _k1, _k2 = GP._lattice_vectors(PITCH, ROW, SKEW, AZ)
    ij = np.array([(i, j) for i in range(-120, 121) for j in range(-120, 121)], dtype=float)
    nodes = origin + ij @ np.vstack([a1, a2])
    keep = ((nodes[:, 0] >= x_range[0]) & (nodes[:, 0] < x_range[1])
            & (nodes[:, 1] >= y_range[0]) & (nodes[:, 1] < y_range[1]))
    nodes = nodes[keep]
    alive = nodes[rng.random(len(nodes)) > 0.2]
    pts = alive + rng.normal(0, 0.4, alive.shape)
    return nodes, pts


oA = np.array([500000.0, 130000.0])
oB = oA + np.array([PITCH / 2, 1.3])                    # 第二块：起点错开半个株距、再偏 1.3 m
nodesA, ptsA = block(oA, (499700, 500000), (129700, 130300))
nodesB, ptsB = block(oB, (500000, 500300), (129700, 130300))
noise = rng.uniform((499700, 129700), (500300, 130300), (int(0.05 * (len(ptsA) + len(ptsB))), 2))
tops = np.vstack([ptsA, ptsB, noise])

print("A. 全图周期图恢复株距与方位（两块相位不同、抖动、缺株、杂点）")
L = GP.lattice_from_tops(tops)
check(L is not None and abs(L["pitch"] - PITCH) / PITCH < 0.005, "★ 株距误差 < 0.5%", f"{L['pitch']:.3f} vs {PITCH}")
daz = abs(((L["azimuth_deg"] - AZ) + 30) % 60 - 30)
check(daz < 0.3, "★ 方位误差 < 0.3°（模 60°）", f"{L['azimuth_deg']:.3f}° vs {AZ}°")

print("\nB. 局部相位（与管线一致：一块空地周围 40 m 内的点）—— 每块单独求才对得准")
# ⚠️ 不能拿整块 300 m 的区域测：周期图参数哪怕只差 0.2%，35 个株距累积下来也有 0.6 m。
#    管线里相位只用空地周围 40 m 的树求，参数误差几乎不累积 —— 测试必须与用法同尺度。
for name, nodes, pts, c in (("A 块", nodesA, ptsA, np.array([499850.0, 130000.0])),
                            ("B 块", nodesB, ptsB, np.array([500150.0, 130000.0]))):
    near = pts[np.hypot(*(pts - c).T) <= 40]
    o, coh = GP.lattice_phase_origin(near, L["pitch"], L["row"], L["skew"], L["azimuth_deg"], ref=c)
    nd = nodes[np.hypot(*(nodes - c).T) <= 40]
    d = GP.lattice_node_distance(nd, o, L["pitch"], L["row"], L["skew"], L["azimuth_deg"])
    check(np.median(d) < 0.3 and coh > 0.5, f"★ {name}：40 m 内真实格点到局部格网 P50 < 0.3 m，相干度 > 0.5",
          f"P50 {np.median(d):.3f} m · 相干度 {coh:.2f} · {len(near)} 个点")
oG, cohG = GP.lattice_phase_origin(tops, L["pitch"], L["row"], L["skew"], L["azimuth_deg"])
dA = GP.lattice_node_distance(nodesA, oG, L["pitch"], L["row"], L["skew"], L["azimuth_deg"])
dB = GP.lattice_node_distance(nodesB, oG, L["pitch"], L["row"], L["skew"], L["azimuth_deg"])
check(max(np.median(dA), np.median(dB)) > 1.5, "对照：全局一个相位时，至少一块对不准（> 1.5 m）",
      f"A {np.median(dA):.2f} m / B {np.median(dB):.2f} m")

print("\nC. 随机点的周期性远弱于真实格网")
Lr = GP.lattice_from_tops(rng.uniform((499700, 129700), (500300, 130300), (len(tops), 2)))
check(Lr["contrast"] < 30 < L["contrast"], "★ 随机点对比度 < 30 < 真实格网对比度",
      f"随机 {Lr['contrast']:.1f} / 格网 {L['contrast']:.0f}")
check(GP.lattice_from_tops(tops[:50]) is None, "点太少（< 200）→ 不估，交给旧勘察")

print("\nD. 格网约定与 GridModel 一致（node_at / xy_to_grid 同一套基矢）")
gm = GP.GridModel(plant_pitch_m=PITCH, row_pitch_m=ROW, skew_offset_m=SKEW,
                  origin_x_m=float(oA[0]), origin_y_m=float(oA[1]), row_azimuth_deg=AZ,
                  quality=0.6, method=GP.PERIODOGRAM_METHOD, density_per_ha=1e4 / (PITCH * ROW))
nx, ny = gm.node_at(7, -3)
check(GP.lattice_node_distance(np.array([[nx, ny]]), oA, PITCH, ROW, SKEW, AZ)[0] < 1e-6
      and gm.xy_to_grid(nx, ny)[2] < 1e-6, "GridModel.node_at 的格点落在 lattice_node_distance 的格网上")

# ---------------------------------------------------------------- 第四轮 ④：R9 / R2 / R10
# 合成"多块随机相位"园区：每块种植区各自平移一个随机相位，带抖动、缺株、杂点。
# 基矢 a1 / a2 可以不是等边三角形 —— 用来造正方形 / 矩形 / 等腰的反例。
import types  # noqa: E402

from shapely.geometry import box as _box, mapping as _mapping  # noqa: E402
from shapely.ops import transform as _shp_transform  # noqa: E402

import process_image as PI  # noqa: E402
from detect import TARGET_CRS, set_work_crs  # noqa: E402


def plantation(a1, a2, seed, rot_deg, blocks=(2, 2), block_m=180.0, jitter=0.4, miss=0.2, noise=0.05):
    r = np.random.default_rng(seed)
    c, s = np.cos(np.radians(rot_deg)), np.sin(np.radians(rot_deg))
    A = np.vstack([np.array([[c, -s], [s, c]]) @ a1, np.array([[c, -s], [s, c]]) @ a2])
    base = np.array([(i, j) for i in range(-45, 46) for j in range(-45, 46)], dtype=float) @ A
    pts = []
    for bx in range(blocks[0]):
        for by in range(blocks[1]):
            n = base + r.uniform(0, 1, 2) @ A + np.array([bx * block_m, by * block_m])
            n = n[(n[:, 0] >= bx * block_m) & (n[:, 0] < (bx + 1) * block_m)
                  & (n[:, 1] >= by * block_m) & (n[:, 1] < (by + 1) * block_m)]
            n = n[r.random(len(n)) > miss]
            pts.append(n + r.normal(0, jitter, n.shape))
    P_ = np.vstack(pts)
    ext = np.array(blocks) * block_m
    return np.vstack([P_, r.uniform((0, 0), ext, (int(noise * len(P_)), 2))]) + np.array([500000.0, 130000.0])


def tri(p, h=None):
    return np.array([p, 0.0]), np.array([p / 2, p * np.sin(np.radians(60)) if h is None else h])


ROTS = {1: 59.0, 2: 23.0, 3: 41.5}

print("\nE. R9：株距搜索范围 = 先验 ±15%，峰卡在边缘就退回（不允许「卡边采用」）")
P94 = plantation(*tri(9.4), seed=1, rot_deg=ROTS[1])
L94 = GP.lattice_from_tops(P94, prior_pitch_m=8.45)
err = abs(L94["pitch"] / 9.4 - 1)
check(L94["at_edge"] or err < 0.005, "★ 合成 9.4 m 三角种植（先验 8.45 m）：估对（< 0.5%）或判为卡边",
      f"{L94['pitch']:.3f} m（误差 {err * 100:.2f}%）· 搜索 {L94['pitch_range'][0]:.2f}~{L94['pitch_range'][1]:.2f} m")
Lold = GP.lattice_from_tops(P94, kmag_range=(1 / 7.9, 1 / 6.8))
check(Lold["at_edge"], "对照：旧的写死范围（≤ 9.12 m）对 9.4 m 园区 → 峰卡在边缘，现在会被识别出来",
      f"旧范围估成 {Lold['pitch']:.3f} m · at_edge={Lold['at_edge']}")
P105 = plantation(*tri(10.5), seed=2, rot_deg=ROTS[2])
_lat, _fit, why, _d = PI.fit_chm_lattice(P105, 8.45)
check(why is not None and "超出先验范围" in why, "★ 10.5 m 园区、先验 8.45 m（范围 7.18~9.72 m）→ 退回旧勘察，日志写明原因",
      why or "（被采用了）")
_lat, _fit, why, _d = PI.fit_chm_lattice(P105, 10.0)
# 只验 R9（范围对了就采用、不卡边）；株距准不准是 R10 的事 —— 2×2 块随机相位时相干估计会偏 ~1%，
# 逐方向拟合不受影响（见 G 节），所以这里用逐方向拟合的株距验"估对"。
check(why is None and not _lat["at_edge"] and abs(_fit["pitch"] / 10.5 - 1) < 0.005,
      "同一园区把先验改成 10 m → 正常采用、不卡边，逐方向拟合株距误差 < 0.5%",
      f"逐方向 {_fit['pitch']:.3f} m · 相干 {_lat['pitch']:.3f} m" if _fit else (why or "None"))
ns = types.SimpleNamespace
check(abs(PI.lattice_prior_pitch(ns(prior_pitch_m=GP.DEFAULT_PRIOR_PITCH_M, target_density=136.0)) - 9.214) < 0.01
      and PI.lattice_prior_pitch(ns(prior_pitch_m=9.0, target_density=136.0)) == 9.0
      and PI.lattice_prior_pitch(ns(prior_pitch_m=GP.DEFAULT_PRIOR_PITCH_M,
                                    target_density=GP.DEFAULT_TARGET_DENSITY_PER_HA)) == GP.DEFAULT_PRIOR_PITCH_M,
      "先验来源：改了 --prior-pitch-m 用它；只改了 --target-density 按密度换算（136 株/ha → 9.21 m）；都默认 → 8.45 m")

print("\nF. R2 第 1 条：逐方向拟合（窗口内相干、窗口间非相干）挡住非等边种植（各 3 个随机种子）")
BAD = {"正方形 7.5 m": (np.array([7.5, 0.0]), np.array([0.0, 7.5])),
       "正方形 8.0 m": (np.array([8.0, 0.0]), np.array([0.0, 8.0])),
       "矩形 8.45×7.3 m": (np.array([8.45, 0.0]), np.array([0.0, 7.3])),
       "等腰 9.0×7.5 m": tri(9.0, 7.5)}
for name, (a1, a2) in BAD.items():
    whys = [PI.fit_chm_lattice(plantation(a1, a2, seed=s, rot_deg=ROTS[s]), 8.45)[2] for s in (1, 2, 3)]
    check(all(w is not None for w in whys), f"★ {name} → 3/3 退回旧勘察", " | ".join((w or "采用")[:46] for w in whys))
oks = []
for s in (1, 2, 3):
    lat_, fit_, why_, det_ = PI.fit_chm_lattice(plantation(*tri(8.55), seed=s, rot_deg=ROTS[s]), 8.45)
    oks.append((why_ is None, det_))
check(all(o for o, _ in oks), "★ 等边 8.55 m → 3/3 通过模型检验", " | ".join((d or "")[:40] for _, d in oks))

print("\nG. R10：多块随机相位时，逐方向拟合（窗口间非相干）的株距 / 方位误差")
# 只断言窗口化估计；相干估计的误差打印出来作对照（18 组合成实测：相干 RMS 0.86%、最大 1.76% / 1.25°，
# 窗口化 RMS 0.12%、最大 0.26% / 0.27°）。块宽 170 m 故意不与 100 m 窗口对齐 —— 对齐时窗口里没有相位跳变，
# 结果会好得不真实。本园真实数据上采用哪个由全幅 A/B + 大疆树心裁决（执行单 15.9），不由本测试决定。
for s in (1, 2, 3):
    Pm = plantation(*tri(8.55), seed=s, rot_deg=ROTS[s], blocks=(3, 3), block_m=170.0)
    Lc = GP.lattice_from_tops(Pm, prior_pitch_m=8.45)
    Fw = GP.lattice_direction_fit(Pm, Lc["row"], Lc["azimuth_deg"])
    ew, aw = Fw["pitch"] / 8.55 - 1, ((Fw["azimuth_deg"] - ROTS[s] % 60) + 30) % 60 - 30
    ec, ac = Lc["pitch"] / 8.55 - 1, ((Lc["azimuth_deg"] - ROTS[s] % 60) + 30) % 60 - 30
    check(abs(ew) < 0.005 and abs(aw) < 0.3, f"★ 种子 {s}：窗口化估计误差 < 0.5% / 0.3°",
          f"窗口化 {ew * 100:+.2f}% / {aw:+.2f}° · 对照 相干 {ec * 100:+.2f}% / {ac:+.2f}°")

print("\nH. R2 第 3 条：局部相位门槛随支撑点数缩放，纯随机点（N = 12~20）通过率 ≤ 1%")
rr = np.random.default_rng(7)
hit_fixed = hit_scaled = trials = 0
for N in range(12, 21):
    for _ in range(1000):
        rad = 40 * np.sqrt(rr.random(N))
        ang = rr.random(N) * 2 * np.pi
        pts = np.column_stack([rad * np.cos(ang), rad * np.sin(ang)]) + [500000.0, 130000.0]
        _o, coh = GP.lattice_phase_origin(pts, PITCH, ROW, SKEW, AZ, ref=(500000.0, 130000.0))
        hit_fixed += coh >= 0.2
        hit_scaled += coh >= PI.lattice_coherence_threshold(N)
        trials += 1
check(hit_scaled / trials <= 0.01, "★ 缩放门槛下随机点通过率 ≤ 1%",
      f"{hit_scaled / trials:.2%}（对照：固定 0.2 时 {hit_fixed / trials:.1%}，{trials} 次）")

print("\nI. R2 第 2 条：局部质量用局部相干度 —— 种植区 35% + 随机林 65%（全局 q < 0.15）")
set_work_crs(TARGET_CRS)
_to_ll = PI.Transformer.from_crs(TARGET_CRS, "EPSG:4326", always_xy=True)
_a1, _a2, _k1, _k2 = GP._lattice_vectors(PITCH, ROW, SKEW, AZ)
_ij = np.array([(i, j) for i in range(-30, 31) for j in range(-30, 31)], dtype=float)
_o = np.array([600000.0, 150000.0])
_nodes = _o + _ij @ np.vstack([_a1, _a2])
_plant = _nodes[(_nodes[:, 0] >= 599900) & (_nodes[:, 0] < 600010) & (np.abs(_nodes[:, 1] - 150000) < 150)]
_hole = np.hypot(*(_plant - (599955.0, 150000.0)).T) < 9.0          # 种植区里挖掉几棵 → 一块空地
_plant = _plant[~_hole] + rr.normal(0, 0.3, (int((~_hole).sum()), 2))
_forest = rr.uniform((600010, 149850), (600210, 150150), (int(len(_plant) * 65 / 35), 2))
tops_mix = np.vstack([_plant, _forest])


def _gap_feat(gid, poly_utm):
    g_ll = _shp_transform(lambda x, y, z=None: _to_ll.transform(x, y), poly_utm)
    return {"type": "Feature", "geometry": _mapping(g_ll),
            "properties": {"gap_id": gid, "class": "open_patch", "area_sqm": float(poly_utm.area)}}


feats = [_gap_feat("T-PLANT", _box(599947.0, 149992.0, 599963.0, 150008.0)),
         _gap_feat("T-FOREST", _box(600100.0, 149992.0, 600116.0, 150008.0))]
g_low = GP.GridModel(plant_pitch_m=PITCH, row_pitch_m=ROW, skew_offset_m=SKEW,
                     origin_x_m=0.0, origin_y_m=0.0, row_azimuth_deg=AZ, quality=0.10,
                     method=GP.PERIODOGRAM_METHOD, density_per_ha=1e4 / (PITCH * ROW), regularity=0.10)
args_mix = ns(_lattice_tops=tops_mix, min_area=30.0, node_tol_ratio=0.35, elongate_ratio=2.2,
              min_coverage_for_slot=0.15)
out = PI.relabel_with_local_lattice(feats, g_low, args_mix, "EPSG:4326", say=lambda _m: None)
pp = {f["properties"]["gap_id"]: f["properties"] for f in out}
check(pp["T-PLANT"]["lattice_phase"] == "local" and pp["T-PLANT"]["class"] != "uncertain",
      "★ 种植区里的空地：局部相位可信 → 正常分类（不被全局 q = 0.10 拖成「不确定」）",
      f"{pp['T-PLANT']['class']} · 相干度 {pp['T-PLANT'].get('lattice_coherence')}")
check(pp["T-FOREST"]["class"] == "uncertain", "★ 随机林里的空地：没有可信相位 → 仍是「不确定」",
      f"{pp['T-FOREST']['class']} · {pp['T-FOREST']['lattice_phase']}")

print(f"\n{'✅ 全部通过' if failures == 0 else f'❌ {failures} 项失败'}")
sys.exit(0 if failures == 0 else 1)
