"""动手实现课第 6 课参考答案：放样点体检（复制到 scripts/points_audit.py 后使用，练习完删除，不要提交）。

用法（仓库根目录）：
    .venv/Scripts/python.exe scripts/points_audit.py [--input 结果文件] [--clearance 0.5]

它做三件事：
  1. 用与交付相同的 generate_planting_points 生成放样点；
  2. 算每个点到最近邻点的距离，报告最小值与"比去重阈值还近"的点对数（应为 0）；
  3. 按来源（grid 网格排坑 / slot 株位）汇总点数。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from grid_prior import GridModel  # noqa: E402
from planting_points import dedup_radius, generate_planting_points  # noqa: E402


def grid_from_dict(g: dict) -> GridModel:
    """与 planting_points.py 命令行入口相同的构造方式。"""
    return GridModel(
        plant_pitch_m=g["plant_pitch_m"], row_pitch_m=g["row_pitch_m"],
        skew_offset_m=g["skew_offset_m"],
        origin_x_m=g["origin_x_m"], origin_y_m=g["origin_y_m"],
        row_azimuth_deg=g["row_azimuth_deg"],
        quality=g.get("quality", 0.0), method=g.get("method", ""),
        density_per_ha=g.get("density_per_ha", 0.0),
    )


def audit_points(xy: np.ndarray, threshold: float) -> dict:
    """最近邻体检：xy 为 (N, 2) 的 UTM 坐标（米）。"""
    if len(xy) < 2:
        return {"n": int(len(xy)), "min_nn_m": None, "close_pairs": 0}
    tree = cKDTree(xy)
    d, _ = tree.query(xy, k=2)          # k=2：第 0 列是点自己（距离 0），第 1 列才是最近邻
    nn = d[:, 1]
    close = tree.query_pairs(r=threshold * 0.999)   # 留一点浮点余量
    return {"n": int(len(xy)), "min_nn_m": float(nn.min()), "close_pairs": len(close)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="放样点体检：最近邻距离与去重阈值对照")
    default_in = next(
        (p for p in (
            "output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson",
            "output/_baseline/wgr17-final-gaps.geojson",
        ) if Path(p).exists()),
        "output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson",
    )
    ap.add_argument("--input", default=default_in)
    ap.add_argument("--clearance", type=float, default=0.5)
    a = ap.parse_args(argv)

    data = json.loads(Path(a.input).read_text(encoding="utf-8"))
    feats = [f for b in data.get("blocks", []) for f in b.get("gaps", [])]
    grid = grid_from_dict(data["planting_grid"])
    res = generate_planting_points(feats, grid, clearance_m=a.clearance)
    xy = np.array([[p["utm_x"], p["utm_y"]] for p in res["points"]], dtype=float)
    thr = dedup_radius(grid.plant_pitch_m, grid.row_pitch_m, grid.skew_offset_m)
    rep = audit_points(xy, thr)

    print(f"放样点 {res['total']} 个  按来源 {res['by_source']}")
    print(f"去重阈值 {thr:.3f} m（株距 {grid.plant_pitch_m:.3f} m）")
    print(f"最近邻最小距离 {rep['min_nn_m']:.3f} m = {rep['min_nn_m'] / grid.plant_pitch_m:.3f} × 株距")
    print(f"比去重阈值还近的点对 {rep['close_pairs']}")
    return 0 if rep["close_pairs"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
