"""C1：从新算法结果里抽"考试集"样本（只评估、不调参），写成桌面端验证集页签能载入的 JSON。

背景（执行单 15.13 C1，2026-12-02）：旧 150 块真值已经用来调过阈值，是"练习题"；新规则要在**没见过**的块上考一次。
B3 发现"开阔真空位"（林间空隙里一圈树中间缺一棵、裸地 6~8 m）这一类标注口径不一致，用户选择在考试集里对它**过采样**。
这一类要用大疆树心才算得出来（`audit_alley_vacancy.py`），前端算不了，所以抽样放在 Python 做。

做法：
  1. 读检测结果，**排除**已有真值的块：编号相同，或多边形包含旧样本的代表点（防编号复用）；
  2. 按新类别分六层，林间空隙再按 B3 的判定拆出"开阔真空位"一层；
  3. 每层按配额无放回抽样（固定种子，可复现）；不足配额就整层全抽；
  4. 权重 = 该层可抽块数 / 抽中块数（Horvitz-Thompson），所以过采样不会让全园估计失真；
  5. 写出与桌面端 `GtSample` 同字段的样本（编号、层、权重、算法类别、面积、层总数、层抽中数、代表点）。

用法（仓库根目录）：
  .venv/Scripts/python.exe scripts/build_exam_sample.py                    # 默认：B1 结果 → output/_baseline/validation-sample-exam-90.json
  .venv/Scripts/python.exe scripts/build_exam_sample.py --selftest
已有输出文件时拒绝覆盖（标注可能已经开始），确实要重抽加 --force。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from data_paths import default_tree_info  # noqa: E402

# 层定义：键 → (标签, 配额)。键名以 X_ 开头，和练习集的 L1/L2/L3 区分开
STRATA: dict[str, tuple[str, int]] = {
    "X_open_vacancy": ("X 开阔真空位（林间空隙）", 20),
    "X_alley": ("X 其余林间空隙", 15),
    "X_vacant": ("X 株位空缺", 15),
    "X_open": ("X 连片空地", 15),
    "X_uncertain": ("X 不确定", 15),
    "X_unplantable": ("X 不可种植", 10),
}
UNPLANTABLE = ("road", "water", "office", "undeveloped")
DEFAULT_SEED = 20261202   # 抽样日期；换种子 = 换一套考题，已开始标注后不要改
OPEN_TIER = "③开阔真空位"


def stratum_of(cls: str, tier: str | None) -> str | None:
    if cls == "alley_gap":
        return "X_open_vacancy" if tier == OPEN_TIER else "X_alley"
    return {"vacant_slot": "X_vacant", "open_patch": "X_open", "uncertain": "X_uncertain"}.get(
        cls, "X_unplantable" if cls in UNPLANTABLE else None)


def draw_exam_sample(feats: list[dict], tiers: dict[str, str], exclude_ids: set[str],
                     exclude_pts: list[tuple[float, float]], seed: int,
                     quotas: dict[str, int] | None = None) -> tuple[list[dict], dict]:
    """纯函数：同输入 → 同输出。返回 (样本列表, 各层统计)。feats 为 WGS84 GeoJSON 要素。"""
    import shapely
    from shapely.geometry import shape

    quotas = quotas or {k: q for k, (_l, q) in STRATA.items()}
    geoms = [shape(f["geometry"]) for f in feats]
    hit_by_pt: set[int] = set()
    if exclude_pts:
        tree = shapely.STRtree(geoms)
        pts = shapely.points(exclude_pts)
        for _pi, gi in zip(*tree.query(pts, predicate="within")):
            hit_by_pt.add(int(gi))
    pools: dict[str, list[int]] = {k: [] for k in quotas}
    n_excluded = 0
    for i, f in enumerate(feats):
        pr = f["properties"]
        if pr["gap_id"] in exclude_ids or i in hit_by_pt:
            n_excluded += 1
            continue
        st = stratum_of(pr["class"], tiers.get(pr["gap_id"]))
        if st in pools:
            pools[st].append(i)
    rng = random.Random(seed)
    samples: list[dict] = []
    stats: dict[str, dict] = {}
    for st in quotas:                       # 按固定的层顺序抽，保证可复现
        pool = sorted(pools[st], key=lambda i: feats[i]["properties"]["gap_id"])
        k = min(quotas[st], len(pool))
        chosen = rng.sample(pool, k) if k < len(pool) else pool
        stats[st] = {"label": STRATA.get(st, (st, 0))[0], "pool": len(pool), "quota": quotas[st], "sampled": k}
        for i in chosen:
            pr = feats[i]["properties"]
            rp = geoms[i].representative_point()
            samples.append({
                "gap_id": pr["gap_id"], "stratum": st,
                "weight": len(pool) / k if k else 1.0,
                "algo_class": pr["class"], "area_sqm": float(pr.get("area_sqm") or 0.0),
                "stratum_total": len(pool), "stratum_sampled": k,
                "lon": round(rp.x, 8), "lat": round(rp.y, 8),
            })
    samples.sort(key=lambda s: -s["area_sqm"])   # 与练习集一致：面积大的先标
    stats["_excluded"] = n_excluded
    return samples, stats


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def compute_tiers(feats: list[dict], tree_info: Path) -> dict[str, str]:
    """只给林间空隙算 B3 分层（其余类别用不到，省时间）。"""
    import numpy as np
    import shapely
    from audit_alley_vacancy import DjiLattice, audit_block, tier
    from pyproj import Transformer
    from shapely.geometry import shape

    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
    dji = DjiLattice(tree_info, to_utm)
    out = {}
    for f in feats:
        if f["properties"]["class"] != "alley_gap":
            continue
        poly = shapely.transform(shape(f["geometry"]),
                                 lambda xy: np.column_stack(to_utm.transform(xy[:, 0], xy[:, 1])))
        out[f["properties"]["gap_id"]] = tier(audit_block(poly, dji))
    return out


def selftest() -> int:
    """合成数据：排除（编号 / 位置）、配额不足全抽、权重、可复现、过采样层。"""
    from shapely.geometry import Point, shape

    def sq(i: int, cls: str, gid: str | None = None) -> dict:
        x = 111.0 + i * 1e-3
        ring = [[x, 1.0], [x + 5e-4, 1.0], [x + 5e-4, 1.0005], [x, 1.0005], [x, 1.0]]
        return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
                "properties": {"gap_id": gid or f"g{i:03d}", "class": cls, "area_sqm": 100.0 + i}}

    feats = ([sq(i, "alley_gap") for i in range(60)] + [sq(i, "vacant_slot") for i in range(60, 100)]
             + [sq(i, "uncertain") for i in range(100, 105)] + [sq(i, "road") for i in range(105, 120)])
    tiers = {f"g{i:03d}": (OPEN_TIER if i < 10 else "无空格点") for i in range(60)}
    ex_ids = {"g000", "g061"}
    ex_pts = [(111.0 + 1 * 1e-3 + 2e-4, 1.0002)]        # 落在 g001 里（编号不同也要排除）
    s1, st1 = draw_exam_sample(feats, tiers, ex_ids, ex_pts, seed=7)
    s2, _ = draw_exam_sample(feats, tiers, ex_ids, ex_pts, seed=7)
    s3, _ = draw_exam_sample(feats, tiers, ex_ids, ex_pts, seed=8)
    ids = {s["gap_id"] for s in s1}
    by_id = {f["properties"]["gap_id"]: f for f in feats}
    checks = [
        ("排除：编号命中的不抽", not ({"g000", "g061"} & ids)),
        ("排除：代表点落在块内的不抽", "g001" not in ids),
        ("排除计数 = 3", st1["_excluded"] == 3),
        ("开阔真空位层：池 8、配额 20 → 全抽、权重 1", st1["X_open_vacancy"]["pool"] == 8
         and st1["X_open_vacancy"]["sampled"] == 8
         and all(s["weight"] == 1.0 for s in s1 if s["stratum"] == "X_open_vacancy")),
        ("其余林间空隙：池 50 抽 15，权重 50/15", st1["X_alley"]["sampled"] == 15
         and all(abs(s["weight"] - 50 / 15) < 1e-12 for s in s1 if s["stratum"] == "X_alley")),
        ("每层权重之和 = 池大小", all(
            abs(sum(s["weight"] for s in s1 if s["stratum"] == k) - v["pool"]) < 1e-9
            for k, v in st1.items() if k != "_excluded" and v["sampled"])),
        ("没有对应要素的层（连片）抽 0 块", st1["X_open"]["sampled"] == 0),
        ("同种子可复现", json.dumps(s1) == json.dumps(s2)),
        ("换种子换一套题", json.dumps(s1) != json.dumps(s3)),
        ("代表点落在自己的块内", all(
            shape(by_id[s["gap_id"]]["geometry"]).contains(Point(s["lon"], s["lat"])) for s in s1)),
        ("按面积降序", [s["area_sqm"] for s in s1] == sorted((s["area_sqm"] for s in s1), reverse=True)),
    ]
    bad = 0
    for name, ok in checks:
        print(f"  [{'OK  ' if ok else 'FAIL'}] {name}")
        bad += 0 if ok else 1
    print("  ✅ 全部通过" if not bad else f"  ❌ {bad} 项失败")
    return 1 if bad else 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("result", nargs="?", default=str(ROOT / "output" / "wgr17" / "wgr17-gaps.geojson"))
    ap.add_argument("--exclude", action="append", default=None,
                    help="已有真值文件（可重复）；默认 output/_baseline/validation-gt-150.json")
    ap.add_argument("--tree-info", default=str(default_tree_info("WGR17")))
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--out", default=None, help="默认 output/_baseline/validation-sample-exam-<样本数>.json")
    ap.add_argument("--force", action="store_true", help="覆盖已有输出（会让已开始的标注对不上）")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()

    from audit_alley_vacancy import load_feats

    res = Path(a.result)
    feats = load_feats(res)
    excl_files = [Path(p) for p in (a.exclude or [str(ROOT / "output" / "_baseline" / "validation-gt-150.json")])]
    ex_ids: set[str] = set()
    ex_pts: list[tuple[float, float]] = []
    excluded_meta = []
    for p in excl_files:
        blob = json.loads(p.read_text(encoding="utf-8"))
        ss = blob.get("samples") or []
        ex_ids |= {s["gap_id"] for s in ss}
        ex_pts += [(s["lon"], s["lat"]) for s in ss if s.get("lon") is not None]
        excluded_meta.append({"file": p.name, "sha256": _sha256(p)[:12], "samples": len(ss)})
    tiers = compute_tiers(feats, Path(a.tree_info))
    samples, stats = draw_exam_sample(feats, tiers, ex_ids, ex_pts, a.seed)
    out = Path(a.out) if a.out else ROOT / "output" / "_baseline" / f"validation-sample-exam-{len(samples)}.json"
    if out.exists() and not a.force:
        print(f"❌ {out} 已存在（标注可能已经开始）。确实要重抽请加 --force", file=sys.stderr)
        return 2
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True, check=False).stdout.strip()
    except OSError:
        head = ""
    blob = {
        "kind": "exam", "version": 1, "name": f"exam-{len(samples)}", "seed": a.seed,
        "generated_at": datetime.now(UTC).isoformat(), "code": head,
        "source": {"file": res.name, "gap_count": len(feats), "sha256": _sha256(res)[:12]},
        "excluded": excluded_meta,
        "tree_info": {"file": Path(a.tree_info).name, "sha256": _sha256(Path(a.tree_info))[:12]},
        "strata": {k: v for k, v in stats.items() if k != "_excluded"},
        "samples": samples,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果：{res.name} · {len(feats):,} 块（sha256 {blob['source']['sha256']}）· 排除已有真值 {stats['_excluded']} 块")
    print(f"{'层':<26}{'可抽':>6}{'配额':>6}{'抽中':>6}{'权重':>8}")
    for v in blob["strata"].values():
        w = v["pool"] / v["sampled"] if v["sampled"] else 0
        print(f"{v['label']:<24}{v['pool']:>6}{v['quota']:>6}{v['sampled']:>6}{w:>8.2f}")
    print(f"合计抽中 {len(samples)} 块 → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
