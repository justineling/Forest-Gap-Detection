"""跨机器一致性核对（只读，不写任何文件）：两台电脑的数据与算出的结果是否相同。

为什么需要（2026-12-02）：MSI 与 54BJ862 曾经各自有一份不同的基线、不同的 Python 与库版本，
甚至同名影像 `WGR17.tif` 的字节数都不同（MSI 5,005,353,424 / 54BJ862 3,731,389,207）。
`check_baseline.py` 只能证明"两边的基线文件是同一份"；本脚本分三层往前追：

  ① 默认：冻结基线上的放样点 —— 两边**环境**算出的放样点是否逐点相同
     用冻结基线 + `output/_baseline/planting-grid.json` 的格网，按 `planting_points.py --emit-grid`
     同一段逻辑算 0.5 / 1.0 / 2.0 m 三档严格对行放样点，输出点数（与 reference_totals 比对）和
     点坐标指纹（UTM 坐标取整到毫米、排序后的 SHA-256 前 12 位）。
  ② `--inputs [目录]`：原始数据 —— 两边的影像 / DSM / 语义分割 / 树心表是否同一份
     栅格按 5×5 个 256 px 窗口抽样读像素算指纹（与压缩方式、文件大小无关：重新导出但像素相同，
     指纹也相同）；小文件直接算整文件 SHA-256。
  ③ `--result 结果.geojson`：一次检测的结果 —— 块数、各类块数与面积、确定需补种面积、格网参数，
     以及"几何指纹"（每块的类别、面积到 0.1 m²、质心经纬度到 1e-6° 排序后的 SHA-256）；
     同时给结果里记录的高度图 / 林区掩膜算指纹。

两台电脑的**指纹必须完全相同**（数量相同但指纹不同 = 有东西挪了位置或换了类别）。

用法：
  .venv/Scripts/python.exe scripts/check_cross_machine.py
  .venv/Scripts/python.exe scripts/check_cross_machine.py --inputs "drone data/WGR17"
  .venv/Scripts/python.exe scripts/check_cross_machine.py --result output/wgr17/wgr17-gaps.geojson
退出码：0 = 正常（① 还要求点数与 reference_totals 一致）；1 = ① 点数不一致；2 = 缺文件。
已知结果（写进执行单 15.13，换基线 / 换数据后作废）：
  ① 当前基线 v2（2026-12-02 MSI 升格）1,253 块 / 1b256d30e504 / 几何 d33cc34df5da：
    0.5 m 3,142 株 106118b7333c · 1.0 m 2,931 株 61792c10c994 · 2.0 m 2,470 株 910e9b434e40（MSI，Python 3.12.9）
    （v1 f994c20b65fa 时为 b87c0ef036ac / 83da663ca19e / 3717aaacec54，已作废）
  ③ B1 = 当前基线 v2 的来源：output/wgr17/wgr17-gaps.geojson 几何指纹 d33cc34df5da
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from data_paths import find_block_inputs  # noqa: E402


def _default_inputs_dir() -> Path:
    """`--inputs` 不带值时核对的目录：本机找到的 WGR17 原始数据目录（2026-12-04 起是 drone data/WGR17/）。"""
    inp = find_block_inputs("WGR17")
    return inp.dir or (ROOT / "drone data" / "WGR17")


# ② 原始数据：按文件名找（每台电脑放的位置不同，目录由 --inputs 指定）
RASTER_INPUTS = ("WGR17.tif", "dsm.tif", "segment.tif")
FILE_INPUTS = ("tree_info.json", "segment.tif")
SAMPLE_GRID = 5      # 5×5 个抽样窗口
SAMPLE_WIN = 256     # 每个窗口 256×256 px


def _sha12(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def _file_sha12(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:12]


def raster_fingerprint(path: Path) -> dict:
    """栅格的像素抽样指纹：在 5×5 个均匀分布的窗口读像素，按小端字节序拼起来算 SHA-256。

    只看像素和地理参照，不看文件字节 —— 同一份影像换个压缩方式重新导出，指纹不变；
    像素有任何一处不同（包括有损压缩带来的细微差别），抽到的窗口就会不同。
    """
    import numpy as np
    import rasterio
    from rasterio.windows import Window

    h = hashlib.sha256()
    with rasterio.open(path) as ds:
        w = min(SAMPLE_WIN, ds.width)
        hh = min(SAMPLE_WIN, ds.height)
        for i in range(SAMPLE_GRID):
            for j in range(SAMPLE_GRID):
                col = min(max(int((j + 0.5) * ds.width / SAMPLE_GRID) - w // 2, 0), ds.width - w)
                row = min(max(int((i + 0.5) * ds.height / SAMPLE_GRID) - hh // 2, 0), ds.height - hh)
                arr = ds.read(window=Window(col, row, w, hh))
                h.update(np.ascontiguousarray(arr, dtype=arr.dtype.newbyteorder("<")).tobytes())
        t = ds.transform
        return {
            "shape": f"{ds.width}×{ds.height}×{ds.count} {ds.dtypes[0]}",
            "compress": ds.profile.get("compress") or "none",
            "georef": f"{ds.crs} 原点 ({t.c:.7f}, {t.f:.7f}) 像元 {t.a:.3e}×{-t.e:.3e}",
            "pixels": h.hexdigest()[:12],
        }


def print_raster(label: str, path: Path) -> None:
    fp = raster_fingerprint(path)
    print(f"  {label}：{path.stat().st_size:,} 字节 · {fp['shape']} · 压缩 {fp['compress']}")
    print(f"      {fp['georef']}")
    print(f"      像素抽样指纹 {fp['pixels']}")


def check_inputs(data_dir: Path) -> int:
    print(f"原始数据目录：{data_dir}")
    missing = 0
    for name in RASTER_INPUTS:
        p = data_dir / name
        if p.exists():
            print_raster(name, p)
        else:
            print(f"  {name}：❌ 不存在")
            missing += 1
    for name in FILE_INPUTS:
        p = data_dir / name
        if p.exists():
            print(f"  {name}：{p.stat().st_size:,} 字节 · 整文件 sha256 {_file_sha12(p)}")
        elif name not in RASTER_INPUTS:
            print(f"  {name}：❌ 不存在")
            missing += 1
    return 2 if missing else 0


def _resolve(p: str) -> Path:
    """结果里记录的路径可能是另一台电脑的绝对路径，或带 \\\\?\\ 前缀，或相对仓库根。"""
    q = Path(p.removeprefix("\\\\?\\"))
    return q if q.is_absolute() else ROOT / q


def geometry_fingerprint(feats: list[dict]) -> str:
    """结果的几何指纹：每块（类别、面积到 0.1 m²、质心经纬度到 1e-6°）排序后的 SHA-256 前 12 位。

    只看业务内容，不看文件字节（`generated_at`、本机路径等每台电脑都不同）。
    `check_baseline.py` 写基线指纹时也用它，两边口径必须一致。
    """
    from shapely.geometry import shape

    rows = []
    for f in feats:
        pr = f["properties"]
        c = shape(f["geometry"]).centroid
        rows.append((pr.get("class"), round(float(pr.get("area_sqm") or 0.0), 1), round(c.x, 6), round(c.y, 6)))
    rows.sort()
    return _sha12(json.dumps(rows).encode("ascii"))


def check_result(path: Path) -> int:
    if not path.exists():
        print(f"❌ 结果文件不存在：{path}")
        return 2
    data = json.loads(path.read_text(encoding="utf-8"))
    feats = [f for b in data.get("blocks") or [] for f in b.get("gaps") or []] or data.get("features") or []
    n_cls: Counter = Counter()
    a_cls: dict = defaultdict(float)
    for f in feats:
        pr = f["properties"]
        cls = pr.get("class")
        n_cls[cls] += 1
        a_cls[cls] += float(pr.get("area_sqm") or 0.0)
    summ = data.get("summary") or {}
    pg = data.get("planting_grid") or {}
    definite = (summ.get("by_priority") or {}).get("definite_plant") or {}
    print(f"结果：{path.name} · {len(feats):,} 块 · 文件 sha256 {_file_sha12(path)} · 生成于 {data.get('generated_at')}")
    print(f"  格网：株距 {pg.get('plant_pitch_m', 0):.4f} m · 方位 {pg.get('row_azimuth_deg', 0):.3f}° · "
          f"q {pg.get('quality', 0):.3f} · {pg.get('method')}")
    print(f"  确定需补种：{definite.get('count')} 块 / {definite.get('area_sqm')} m²")
    for cls in sorted(n_cls, key=lambda k: -n_cls[k]):
        print(f"    {cls:<12} {n_cls[cls]:>5} 块  {a_cls[cls]:>12,.1f} m²")
    print(f"  几何指纹（类别 + 面积 0.1 m² + 质心 1e-6°）：{geometry_fingerprint(feats)}")
    params = data.get("params") or {}
    for key, label in (("chm_path", "高度图"), ("forest_mask_path", "林区掩膜")):
        raw = params.get(key)
        if not raw:
            continue
        p = _resolve(raw)
        if not p.exists():
            print(f"  {label}：{raw}（本机找不到，跳过）")
        elif p.suffix.lower() in (".tif", ".tiff"):
            print_raster(label, p)
        else:
            print(f"  {label}：{p.stat().st_size:,} 字节 · 整文件 sha256 {_file_sha12(p)}")
    return 0


def check_points() -> int:
    from check_baseline import resolve_baseline_gaps
    from grid_prior import GridModel
    from planting_points import generate_planting_points, grid_crs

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
        fp = _sha12(json.dumps(pts).encode("ascii"))
        ref = refs.get(f"{clr:.1f}")
        same = ref == res["total"]
        bad += 0 if same else 1
        print(f"  {clr:.1f} m：{res['total']} 株（reference_totals {ref}，{'一致' if same else '不一致'}）· 点坐标指纹 {fp}")
    return 0 if bad == 0 else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--inputs", nargs="?", const=str(_default_inputs_dir()), default=None,
                   help="核对原始数据目录（默认按 data_paths 找 WGR17：drone data/WGR17/，旧平铺放法也认）")
    g.add_argument("--result", default=None, help="核对一次检测结果（*-gaps.geojson）")
    a = ap.parse_args()

    import numpy
    import pyproj
    import scipy
    import shapely

    print(f"环境：Python {platform.python_version()} · numpy {numpy.__version__} · shapely {shapely.__version__}"
          f"（GEOS {shapely.geos_version_string}）· pyproj {pyproj.__version__} · scipy {scipy.__version__}")
    if a.inputs is not None:
        rc = check_inputs(Path(a.inputs))
    elif a.result is not None:
        rc = check_result(_resolve(a.result))
    else:
        rc = check_points()
    print("\n把上面的指纹与另一台电脑的输出逐字比对：完全相同才算两边一致。")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
