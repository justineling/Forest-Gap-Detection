# -*- coding: utf-8 -*-
"""CPU 加速路径（OpenCV 可选后端 + 跳过冗余 RGB 树冠）与纯 SciPy 基准的等价性测试。

确保加速优化不降低准确率：
  1. separate_gap_units：OpenCV 与 SciPy 逐像素 0 差异
  2. detect_unplantable（road / office / water）：OpenCV 与 SciPy 逐像素 0 差异
  3. fuse_canopy(base_canopy=None, ...) 与传入 base_canopy 逐像素 0 差异
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import detect  # noqa: E402
import elevation  # noqa: E402
import landcover  # noqa: E402


def _make_synthetic_tile(h: int = 512, w: int = 512):
    rng = np.random.default_rng(20261128)
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgb[..., 0] = rng.integers(60, 110, size=(h, w))
    rgb[..., 1] = rng.integers(100, 150, size=(h, w))
    rgb[..., 2] = rng.integers(40, 80, size=(h, w))
    # 细长白路
    rgb[100:106, 20:490] = (205, 205, 200)
    rgb[20:490, 200:206] = (205, 205, 200)
    # 紧凑办公区
    rgb[340:420, 340:440] = (202, 202, 198)
    # 蓝水塘 + 暗平滑深水
    rgb[350:440, 40:140] = (55, 95, 130)
    rgb[40:90, 350:430] = (30, 34, 38)

    valid = np.ones((h, w), dtype=bool)
    valid[:8, :] = False

    gap = np.zeros((h, w), dtype=bool)
    gap[60:220, 60:240] = True
    gap[210:220, 240:320] = True  # 窄通道，应被开运算抹掉
    gap[200:340, 320:460] = True
    gap &= valid

    seg = np.zeros((h, w), dtype=np.uint8)
    seg[120:260, 120:260] = elevation.SEG_TREE
    seg[360:420, 50:130] = elevation.SEG_WATER
    chm = rng.uniform(0.5, 9.0, size=(h, w)).astype(np.float32)
    chm[10:25, 10:25] = np.nan
    return rgb, valid, gap, seg, chm


def test_separate_gap_units_equiv():
    _, _, gap, _, _ = _make_synthetic_tile()
    orig_cv2 = detect._cv2
    try:
        detect._cv2 = None
        ref = detect.separate_gap_units(gap, 1.6, 0.05, min_blob_px=80, quiet=True)
        detect._cv2 = orig_cv2
        acc = detect.separate_gap_units(gap, 1.6, 0.05, min_blob_px=80, quiet=True)
    finally:
        detect._cv2 = orig_cv2
    diff = int((ref != acc).sum())
    assert diff == 0, f"separate_gap_units OpenCV vs SciPy 存在 {diff} 像素差异"


def test_landcover_equiv():
    rgb, valid, _, seg, _ = _make_synthetic_tile()
    orig_cv2 = landcover._cv2
    try:
        landcover._cv2 = None
        ref = landcover.detect_unplantable(rgb, valid, 0.5, seg=seg)
        landcover._cv2 = orig_cv2
        acc = landcover.detect_unplantable(rgb, valid, 0.5, seg=seg)
    finally:
        landcover._cv2 = orig_cv2
    for key in ("road", "water", "office"):
        diff = int((ref[key] != acc[key]).sum())
        assert diff == 0, f"landcover[{key}] OpenCV vs SciPy 存在 {diff} 像素差异"


def test_fuse_canopy_skip_base_equiv():
    rgb, valid, _, seg, chm = _make_synthetic_tile()
    base = detect.canopy_structural(rgb, quiet=True, px_m=0.5) & valid
    p = elevation.ElevationParams()
    c_full, _ = elevation.fuse_canopy(base, chm, seg, p)
    c_skip, _ = elevation.fuse_canopy(None, chm, seg, p)
    diff = int((c_full != c_skip).sum())
    assert diff == 0, f"fuse_canopy(None) 与 fuse_canopy(base) 存在 {diff} 像素差异"


def main() -> int:
    test_separate_gap_units_equiv()
    test_landcover_equiv()
    test_fuse_canopy_skip_base_equiv()
    print(f"test_accel_equiv: ALL PASSED (cv2={'on' if detect._cv2 is not None else 'off'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
