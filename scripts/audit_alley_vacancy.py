"""B3：林间空隙里的"空格点"是不是被藏掉的真缺株（只读，用大疆树心作独立裁判 + 旧 150 块真值校准）。

背景（执行单 15.13 B3，2026-12-02）：新规则（`d670c62`：`core_18 < 10 m²` → 林间空隙）把 193 块株位空缺、
186 块不确定改判为林间空隙（不补种）。总表显示林间空隙里"该有树却没树"的空格点从 30 个涨到 156 个。
它们可能是"真缺株但四周树冠太挤、种不下"（判林间空隙是对的），也可能是窄核规则藏掉的真缺株。

对每块空地，用它周围 40 m 的**大疆树心**定局部格网（与算法输入的 CHM 无关，同 `desktop/tmp/ab/eval_class.py`），
取落在多边形里的格点，逐个分三层：
  ① 空格点：1.5 m 内没有大疆树心（eval_class 的口径）；
  ② 真空位：3 m 内也没有树心（3 m ≈ 算法的格点容差 0.35 × 株距）。1.5~3 m 内有树 = 树种偏了，不算缺株；
  ③ 开阔真空位：真空位到空地边界的距离（开阔半径）≥ 1.8 m，即格点本身落在 1.8 m 内缩后的开阔核心里。
再用旧 150 块真值看：人工标"真需补种"的块，是否更常带有开阔真空位 —— 这决定 ③ 能不能当"藏掉的真缺株"的信号。

用法（仓库根目录）：
  .venv/Scripts/python.exe scripts/audit_alley_vacancy.py output/wgr17/wgr17-gaps.geojson
  ... --sheet output/wgr17/b3-sheet --n 30        # 另出抽样影像拼图（JPG + 自包含的 index.html）
"""
from __future__ import annotations

import argparse
import base64
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import shapely
from pyproj import Transformer
from scipy.spatial import cKDTree
from shapely.geometry import Point, shape

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import grid_prior as GP
from check_baseline import resolve_baseline_gaps
from eval_validation import resolve_gt
from data_paths import default_ortho, default_tree_info  # noqa: E402

EMPTY_M = 1.5        # ① 空格点：1.5 m 内无树心（与 eval_class 一致）
VACANT_M = 3.0       # ② 真空位：3 m 内无树心（≈ node_tol 0.35 × 8.55 m）
OPEN_M = 1.8         # ③ 开阔：格点到空地边界 ≥ 1.8 m（与窄核规则的内缩距离一致）
PHASE_R = 40.0       # 局部格网相位半径
GT_NAME = {1: "真需补种", 2: "无需补种", 3: "不可种植", 4: "存疑"}
PLANT = ("vacant_slot", "alley_gap", "open_patch", "uncertain")


def load_feats(path: Path) -> list[dict]:
    d = json.loads(path.read_text(encoding="utf-8"))
    return [g for b in d.get("blocks") or [] for g in b.get("gaps") or []] or d.get("features") or []


class DjiLattice:
    """大疆树心 + 由它自己的周期图定出的格网（株距 / 方位全园一套，相位按块周围 40 m 求）。"""

    def __init__(self, tree_info: Path, to_utm: Transformer):
        tl = np.array(json.loads(tree_info.read_text(encoding="utf-8"))["center_list"])[:, :2]
        self.xy = np.column_stack(to_utm.transform(tl[:, 0], tl[:, 1]))
        self.kd = cKDTree(self.xy)
        lat = GP.lattice_from_tops(self.xy)
        self.p, self.r, self.s, self.a = lat["pitch"], lat["row"], lat["skew"], lat["azimuth_deg"]
        a1, a2, _k1, _k2 = GP._lattice_vectors(self.p, self.r, self.s, self.a)
        self.a1, self.a2 = a1, a2
        self.basis = np.column_stack([a1, a2])

    def nodes(self, poly) -> np.ndarray | None:
        """落在多边形里的格点（N×2，UTM）；周围树心太少或相位不可信时返回 None。"""
        c = np.array(poly.representative_point().coords[0])
        idx = self.kd.query_ball_point(c, PHASE_R)
        if len(idx) < 12:
            return None
        o, coh = GP.lattice_phase_origin(self.xy[idx], self.p, self.r, self.s, self.a, ref=c)
        if coh < 0.2:
            return None
        minx, miny, maxx, maxy = poly.bounds
        corners = np.array([[minx, miny], [minx, maxy], [maxx, miny], [maxx, maxy]]) - o
        g = np.linalg.solve(self.basis, corners.T).T
        i0, j0 = np.floor(g.min(0)).astype(int) - 1
        i1, j1 = np.ceil(g.max(0)).astype(int) + 1
        ii, jj = np.meshgrid(np.arange(i0, i1 + 1), np.arange(j0, j1 + 1))
        nd = o + np.column_stack([ii.ravel(), jj.ravel()]) @ np.vstack([self.a1, self.a2])
        return nd[shapely.contains_xy(poly, nd[:, 0], nd[:, 1])]


def audit_block(poly, dji: DjiLattice) -> dict | None:
    nd = dji.nodes(poly)
    if nd is None:
        return None
    out = {"nodes": len(nd), "empty": 0, "vacant": 0, "open": 0, "vac_nodes": []}
    if len(nd) == 0:
        return out
    d, _ = dji.kd.query(nd)
    bnd = poly.boundary
    for xy, dist in zip(nd, d):
        if dist <= EMPTY_M:
            continue
        out["empty"] += 1
        if dist <= VACANT_M:
            continue
        r_open = float(bnd.distance(Point(xy)))
        out["vacant"] += 1
        out["open"] += int(r_open >= OPEN_M)
        out["vac_nodes"].append((float(xy[0]), float(xy[1]), float(dist), r_open))
    return out


def tier(a: dict | None) -> str:
    if a is None:
        return "不可评"
    if a["open"]:
        return "③开阔真空位"
    if a["vacant"]:
        return "②真空位(挤)"
    if a["empty"]:
        return "①仅偏位"
    return "无空格点"


TIERS = ("③开阔真空位", "②真空位(挤)", "①仅偏位", "无空格点", "不可评")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("result", help="新算法的检测结果 *-gaps.geojson")
    ap.add_argument("--baseline", default=None, help="对照的旧结果（默认冻结基线），用来标注每块原来是什么类")
    ap.add_argument("--gt", default=str(ROOT / "output" / "_baseline" / "validation-gt-150.json"))
    ap.add_argument("--tree-info", default=str(default_tree_info("WGR17")))
    ap.add_argument("--sheet", default=None, help="输出抽样影像拼图的目录（PNG + index.html）")
    ap.add_argument("--image", default=str(default_ortho("WGR17")), help="拼图用的正射影像")
    ap.add_argument("--n", type=int, default=24, help="拼图块数")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--json", default=None, help="把逐块结果写成 JSON（给后续分析用）")
    a = ap.parse_args()

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
    res_path = Path(a.result)
    feats = load_feats(res_path)
    base_path = Path(a.baseline) if a.baseline else resolve_baseline_gaps(ROOT)
    old_cls = {f["properties"]["gap_id"]: f["properties"]["class"] for f in load_feats(base_path)} if base_path else {}
    gt_blob = json.loads(Path(a.gt).read_text(encoding="utf-8")) if Path(a.gt).exists() else {}
    gt = {}
    for s in gt_blob.get("samples") or []:
        v = resolve_gt(s, gt_blob.get("records") or {})
        if v is not None:
            gt[s["gap_id"]] = (v, s.get("weight", 1))
    dji = DjiLattice(Path(a.tree_info), to_utm)
    print(f"结果：{res_path.name} · {len(feats):,} 块 · 对照 {base_path.name if base_path else '无'} · "
          f"真值 {len(gt)} 块 · 大疆树心 {len(dji.xy):,} 棵（株距 {dji.p:.3f} m · 方位 {dji.a:.3f}°）")
    print(f"判据：空格点 {EMPTY_M} m 内无树心；真空位 {VACANT_M} m 内无树心；开阔 = 真空位到空地边界 ≥ {OPEN_M} m\n")

    rows = []
    for f in feats:
        pr = f["properties"]
        if pr["class"] not in PLANT:
            continue
        poly = shapely.transform(shape(f["geometry"]),
                                 lambda xy: np.column_stack(to_utm.transform(xy[:, 0], xy[:, 1])))
        geo = GP.gap_geometry(poly, pr["gap_id"], float(pr.get("area_sqm") or poly.area))
        au = audit_block(poly, dji)
        rows.append({
            "gap_id": pr["gap_id"], "cls": pr["class"], "old": old_cls.get(pr["gap_id"], "?"),
            "area": float(pr.get("area_sqm") or 0.0), "core18": float(geo.core_18_sqm),
            "max_r": float(geo.max_inscribed_r_m), "tier": tier(au), "audit": au,
            "gt": gt.get(pr["gap_id"], (None, 0))[0], "w": gt.get(pr["gap_id"], (None, 0))[1],
            "geom": f["geometry"],
        })

    # ---- 1. 林间空隙全体：按"原来是什么类"分开看 ----
    alley = [r for r in rows if r["cls"] == "alley_gap"]
    print("【1】林间空隙（新）按原类别 × 空格点分层（块数）")
    print("原类别".ljust(14) + "".join(t.rjust(12) for t in TIERS) + "     开阔真空位格点数")
    by_old = defaultdict(list)
    for r in alley:
        by_old[r["old"]].append(r)
    for old in sorted(by_old, key=lambda k: -len(by_old[k])):
        c = Counter(r["tier"] for r in by_old[old])
        n_open = sum((r["audit"] or {}).get("open", 0) for r in by_old[old])
        print(f"{old:<14}" + "".join(str(c[t]).rjust(12) for t in TIERS) + f"{n_open:>14}")
    c = Counter(r["tier"] for r in alley)
    print("合计".ljust(14) + "".join(str(c[t]).rjust(12) for t in TIERS)
          + f"{sum((r['audit'] or {}).get('open', 0) for r in alley):>14}")

    # ---- 2. 真值校准：人工标注 × 空格点分层（所有可种植类，按新类别分开） ----
    print("\n【2】真值校准：人工真值 × 空格点分层（150 块样本里落在可种植类的块）")
    for cls in ("alley_gap", "vacant_slot", "open_patch", "uncertain"):
        sub = [r for r in rows if r["cls"] == cls and r["gt"] is not None]
        if not sub:
            continue
        print(f"  新类别 {cls}（{len(sub)} 块）")
        for g in (1, 2, 3):
            cg = Counter(r["tier"] for r in sub if r["gt"] == g)
            if sum(cg.values()):
                print(f"    {GT_NAME[g]:<8}" + "".join(f"{t} {cg[t]:>2}   " for t in TIERS if cg[t]))

    # ---- 3. 判据有没有分辨力：在林间空隙里，开阔真空位 vs 人工"真需补种" ----
    sub = [r for r in alley if r["gt"] is not None]
    tp = sum(1 for r in sub if r["tier"] == "③开阔真空位" and r["gt"] == 1)
    fp = sum(1 for r in sub if r["tier"] == "③开阔真空位" and r["gt"] != 1)
    fn = sum(1 for r in sub if r["tier"] != "③开阔真空位" and r["gt"] == 1)
    print(f"\n【3】林间空隙里用「开阔真空位」找人工标的真需补种：命中 {tp} · 误报 {fp} · 漏掉 {fn}（样本 {len(sub)} 块）")
    w_all = sum(r["w"] for r in sub)
    w_need = sum(r["w"] for r in sub if r["gt"] == 1)
    w_vac = [r for r in sub if r["tier"] in ("③开阔真空位", "②真空位(挤)")]
    print(f"    按抽样权重（Horvitz-Thompson）估计：林间空隙里真需补种约 {w_need:.0f} 块"
          f"（占样本覆盖权重 {w_need / max(w_all, 1e-9) * 100:.1f}%）；"
          f"其中带真空位的样本 {len(w_vac)} 块，人工标真需补种 {sum(1 for r in w_vac if r['gt'] == 1)} 块")
    print("    人工标真需补种、却被判林间空隙的样本：")
    for r in sub:
        if r["gt"] == 1:
            au = r["audit"] or {}
            print(f"      {r['gap_id']:<24} 原 {r['old']:<12} 面积 {r['area']:6.1f} · 核心 {r['core18']:5.1f} · "
                  f"内切圆 {r['max_r']:.2f} · {r['tier']}（真空位 {au.get('vacant', 0)}）· 权重 {r['w']:.1f}")

    # ---- 3b. 真空位附近有多开阔：人工确认能种的 vs 林间空隙 ----
    print("\n【3b】带真空位的块：块内最开阔真空位的开阔半径（m）· 按新类别 × 人工真值")
    for cls in ("open_patch", "vacant_slot", "uncertain", "alley_gap"):
        for g in (1, 2, 3, None):
            grp = [r for r in rows if r["cls"] == cls and r["gt"] == g and (r["audit"] or {}).get("vac_nodes")]
            if not grp:
                continue
            mx = np.array([max(v[3] for v in r["audit"]["vac_nodes"]) for r in grp])
            lab = GT_NAME.get(g, "无真值")
            print(f"  {cls:<12} {lab:<6} {len(grp):>4} 块 · P10 {np.percentile(mx, 10):5.2f} · "
                  f"P50 {np.median(mx):5.2f} · P90 {np.percentile(mx, 90):5.2f} · ≥ 2.5 m {np.mean(mx >= 2.5) * 100:5.1f}%")

    # ---- 4. 几何：开阔真空位块 vs 其它 ----
    def med(xs):
        return float(np.median(xs)) if xs else float("nan")
    print("\n【4】林间空隙几何中位数（面积 m² / 1.8 m 核心 m² / 最大内切圆半径 m）")
    for t in TIERS[:4]:
        g = [r for r in alley if r["tier"] == t]
        if g:
            print(f"  {t:<10} {len(g):>4} 块 · {med([r['area'] for r in g]):7.1f} / "
                  f"{med([r['core18'] for r in g]):5.1f} / {med([r['max_r'] for r in g]):4.2f}")
    vn = [v for r in alley for v in (r["audit"] or {}).get("vac_nodes", [])]
    if vn:
        d = np.array([v[2] for v in vn])
        ro = np.array([v[3] for v in vn])
        print(f"  真空位格点 {len(vn)} 个：最近树心距离 P50 {np.median(d):.2f} m / P90 {np.percentile(d, 90):.2f} m；"
              f"开阔半径 P50 {np.median(ro):.2f} m / P90 {np.percentile(ro, 90):.2f} m / 最大 {ro.max():.2f} m")

    if a.json:
        Path(a.json).write_text(json.dumps(
            [{k: v for k, v in r.items() if k != "geom"} for r in rows], ensure_ascii=False, indent=1),
            encoding="utf-8")
        print(f"\n逐块结果 → {a.json}")
    if a.sheet:
        make_sheet(rows, Path(a.sheet), Path(a.image), a.n, a.seed, dji)
    return 0


# ---------------------------------------------------------------------------
# 抽样影像拼图：每块一张 PNG（正射 + 空地轮廓 + 大疆树心 + 格点），外加 index.html 方便目视
# ---------------------------------------------------------------------------
def pick_for_sheet(rows: list[dict], n: int, seed: int) -> list[tuple[str, dict]]:
    """优先级：真值里被判林间空隙的"真需补种"（漏判样本）→ 真值里带真空位、人工判不补的（对照）
    → 无真值的开阔真空位（新改判来的优先）→ 少量"挤的真空位"作对照。"""
    rnd = random.Random(seed)
    alley = [r for r in rows if r["cls"] == "alley_gap"]
    picked: list[tuple[str, dict]] = [("真值漏判", r) for r in alley if r["gt"] == 1]
    picked += [("真值对照（人工判不补）", r) for r in alley
               if r["gt"] in (2, 3) and r["tier"] in ("③开阔真空位", "②真空位(挤)")]
    seen = {r["gap_id"] for _, r in picked}
    open_new = [r for r in alley if r["tier"] == "③开阔真空位" and r["gt"] is None and r["gap_id"] not in seen]
    rnd.shuffle(open_new)
    open_new.sort(key=lambda r: r["old"] == "alley_gap")   # 新改判来的排前面（稳定排序保留随机次序）
    k_open = max(0, n - len(picked) - max(4, n // 6))
    picked += [("开阔真空位", r) for r in open_new[:k_open]]
    cramped = [r for r in alley if r["tier"] == "②真空位(挤)" and r["gt"] is None]
    rnd.shuffle(cramped)
    picked += [("挤的真空位（对照）", r) for r in cramped[: max(0, n - len(picked))]]
    return picked[:n]


def make_sheet(rows: list[dict], out: Path, image: Path, n: int, seed: int, dji: DjiLattice) -> None:
    import rasterio
    from PIL import Image, ImageDraw
    from rasterio.windows import from_bounds

    out.mkdir(parents=True, exist_ok=True)
    to_ll = Transformer.from_crs("EPSG:32649", "EPSG:4326", always_xy=True)
    picked = pick_for_sheet(rows, n, seed)
    lo, la = np.array(to_ll.transform(dji.xy[:, 0], dji.xy[:, 1]))
    cards = []
    with rasterio.open(image) as ds:
        for k, (why, r) in enumerate(picked, 1):
            g = shape(r["geom"])
            minx, miny, maxx, maxy = g.bounds
            pad = 9e-5   # 约 10 m
            minx, miny, maxx, maxy = minx - pad, miny - pad, maxx + pad, maxy + pad
            win = from_bounds(minx, miny, maxx, maxy, ds.transform)
            scale = max(win.width, win.height) / 640.0
            ow, oh = max(1, int(win.width / scale)), max(1, int(win.height / scale))
            arr = ds.read((1, 2, 3), window=win, out_shape=(3, oh, ow), boundless=True, fill_value=0)
            img = Image.fromarray(np.transpose(arr, (1, 2, 0)).astype(np.uint8))
            dr = ImageDraw.Draw(img)

            def px(lon, lat, b=(minx, miny, maxx, maxy), size=(ow, oh)):
                return ((lon - b[0]) / (b[2] - b[0]) * size[0], (b[3] - lat) / (b[3] - b[1]) * size[1])

            for ring in ([g.exterior] + list(g.interiors)) if g.geom_type == "Polygon" else \
                    [rr for p in g.geoms for rr in [p.exterior, *p.interiors]]:
                dr.line([px(x, y) for x, y in ring.coords], fill=(255, 230, 0), width=3)
            # 大疆树心（红点）
            m = (lo > minx) & (lo < maxx) & (la > miny) & (la < maxy)
            for x, y in zip(lo[m], la[m]):
                u, v = px(x, y)
                dr.ellipse([u - 4, v - 4, u + 4, v + 4], fill=(255, 40, 40))
            # 真空位格点：开阔 = 青色大圈，挤 = 橙色圈
            for x, y, _d, ro in (r["audit"] or {}).get("vac_nodes", []):
                lon, lat = to_ll.transform(x, y)
                u, v = px(lon, lat)
                col = (0, 230, 255) if ro >= OPEN_M else (255, 140, 0)
                rad = 9 if ro >= OPEN_M else 7
                dr.ellipse([u - rad, v - rad, u + rad, v + rad], outline=col, width=3)
            name = f"{k:02d}.jpg"
            img.save(out / name, quality=82)
            b64 = base64.b64encode((out / name).read_bytes()).decode("ascii")
            gt_txt = GT_NAME.get(r["gt"], "—") if r["gt"] else "—"
            cards.append(
                f'<figure><img src="data:image/jpeg;base64,{b64}" alt="{r["gap_id"]}">'
                f'<figcaption><b>{k:02d} · {why}</b><br>'
                f'{r["gap_id"]} · 原 {r["old"]} → 新 {r["cls"]}<br>面积 {r["area"]:.0f} m² · 1.8 m 核心 '
                f'{r["core18"]:.1f} m² · 内切圆 {r["max_r"]:.2f} m<br>真空位 {(r["audit"] or {}).get("vacant", 0)}'
                f'（开阔 {(r["audit"] or {}).get("open", 0)}）· 人工真值 {gt_txt}</figcaption></figure>')
    html = (
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>B3 林间空隙抽样</title><style>body{font-family:system-ui,sans-serif;margin:16px;background:#111;color:#eee}"
        "main{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px}"
        "figure{margin:0;background:#222;padding:8px;border-radius:8px}img{width:100%;display:block}"
        "figcaption{font-size:13px;line-height:1.45;margin-top:6px}</style>"
        "<h1>B3 林间空隙抽样</h1><p>黄线 = 空地轮廓；红点 = 大疆树心；青色大圈 = 开阔真空位"
        "（3 m 内无树心、离空地边界 ≥ 1.8 m）；橙色圈 = 挤的真空位。</p><main>"
        + "".join(cards) + "</main>")
    (out / "index.html").write_text(html, encoding="utf-8")
    print(f"\n拼图 {len(cards)} 块 → {out / 'index.html'}")


if __name__ == "__main__":
    raise SystemExit(main())
