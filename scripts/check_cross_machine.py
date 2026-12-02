"""跨机器一致性核对：两台电脑在**同一份冻结基线**上算出的放样点是否逐点相同（只读，不写任何文件）。

为什么需要（2026-12-02）：MSI 与 54BJ862 曾经各自有一份不同的基线、不同的 Python 与库版本，
同一份代码在两台电脑上可能算出不同的数，而这正是"统一数据"要避免的。
`check_baseline.py` 只能证明"两边的基线文件是同一份"；本脚本进一步证明"两边的环境算出的结果相同"。

做法：用冻结基线 + `output/_baseline/planting-grid.json` 的格网，按 `planting_points.py --emit-grid`
同一段逻辑算 0.5 / 1.0 / 2.0 m 三档严格对行放样点，输出：
  · 点数，并与 planting-grid.json 的 reference_totals（生成基线那台电脑算的）比对；
  · 点坐标指纹：所有点 UTM 坐标取整到毫米、排序后的 SHA-256 前 12 位。
两台电脑的**指纹必须完全相同**（点数相同但指纹不同 = 有点挪了位置）。

用法：.venv/Scripts/python.exe scripts/check_cross_machine.py
退出码：0 = 点数与 reference_totals 一致；1 = 不一致；2 = 缺基线或格网文件。
已知结果（写进执行单 15.13，换基线后作废）：
  基线 1,253 块 / f994c20b65fa · 0.5 m b87c0ef036ac · 1.0 m 83da663ca19e · 2.0 m 3717aaacec54
  （MSI，Python 3.12.9 与旧 3.11.5 环境结果相同）
"""
from __future__ import annotations

import hashlib
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    import numpy
    import pyproj
    import scipy
    import shapely

    from check_baseline import resolve_baseline_gaps
    from grid_prior import GridModel
    from planting_points import generate_planting_points, grid_crs

    print(f"环境：Python {platform.python_version()} · numpy {numpy.__version__} · shapely {shapely.__version__}"
          f"（GEOS {shapely.geos_version_string}）· pyproj {pyproj.__version__} · scipy {scipy.__version__}")
    gaps_path = resolve_baseline_gaps(ROOT)
    grid_path = ROOT / "output" / "_baseline" / "planting-grid.json"
    if gaps_path is None or not grid_path.exists():
        print("❌ 缺冻结基线或 planting-grid.json，无法核对")
        return 2
    data = json.loads(gaps_path.read_text(encoding="utf-8"))
    feats = [f for b in data.get("blocks") or [] for f in b.get("gaps") or []] or data.get("features") or []
    grid = json.loads(grid_path.read_text(encoding="utf-8"))
    gm = GridModel(
        plant_pitch_m=grid["plant_pitch_m"], row_pitch_m=grid["row_pitch_m"],
        skew_offset_m=grid["skew_offset_m"],
        origin_x_m=grid["origin_x_m"], origin_y_m=grid["origin_y_m"],
        row_azimuth_deg=grid["row_azimuth_deg"],
        quality=grid.get("quality", 0.0), method=grid.get("method", ""),
        density_per_ha=grid.get("density_per_ha", 0.0),
    )
    sha = hashlib.sha256(gaps_path.read_bytes()).hexdigest()[:12]
    print(f"基线：{gaps_path.name} · {len(feats)} 块 · sha256 {sha}")
    refs = grid.get("reference_totals") or {}
    bad = 0
    for clr in (0.5, 1.0, 2.0):
        res = generate_planting_points(feats, gm, clearance_m=clr, target_crs=grid_crs(grid))
        pts = sorted((round(p["utm_x"], 3), round(p["utm_y"], 3)) for p in res["points"])
        fp = hashlib.sha256(json.dumps(pts).encode("ascii")).hexdigest()[:12]
        ref = refs.get(f"{clr:.1f}")
        same = ref == res["total"]
        bad += 0 if same else 1
        print(f"  {clr:.1f} m：{res['total']} 株（reference_totals {ref}，{'一致' if same else '不一致'}）· 点坐标指纹 {fp}")
    print("\n把上面三行指纹与另一台电脑的输出逐字比对：完全相同才算两边环境一致。")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
