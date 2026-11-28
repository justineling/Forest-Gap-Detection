"""构建过程课第 3 课练习：用仓库里真实的 fuse_canopy，看高度救援、高度否决和"缺证据"三种情况。

运行（仓库根目录）：
    .venv/Scripts/python.exe docs/项目讲解/教程/练习代码/build_3_fuse.py
只读调用 scripts/elevation.py，不修改仓库文件。
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path("scripts").resolve()))
from elevation import ElevationParams, fuse_canopy, SEG_OTHER, SEG_TREE  # noqa: E402

# 一行 6 个像素，每个像素代表一种典型情况
cases = [
    ("分割=树，CHM 8.3 m（成熟油棕）", SEG_TREE, 8.3),
    ("分割=其他，CHM 6.0 m（分割漏检的树）", SEG_OTHER, 6.0),
    ("分割=树，CHM 0.6 m（分割误判的矮草）", SEG_TREE, 0.6),
    ("分割=其他，CHM 3.0 m（高草或灌丛）", SEG_OTHER, 3.0),
    ("分割=树，CHM 缺失（DSM 空洞）", SEG_TREE, np.nan),
    ("分割=其他，CHM 缺失（DSM 空洞）", SEG_OTHER, np.nan),
]
seg = np.array([[c[1] for c in cases]], dtype=np.uint8)
chm = np.array([[c[2] for c in cases]], dtype=np.float32)

canopy, stats = fuse_canopy(None, chm, seg, ElevationParams())
for (name, _s, _h), v in zip(cases, canopy[0]):
    print(f"{'树冠' if v else '空地候选'}  ←  {name}")
print("统计：", {k: stats[k] for k in ("rescue_core", "veto_chm", "chm_missing_px")})

# 换成幼龄林档位（救援 2.2 m / 否决 0.5 m），看第 3、4 个像素的结论怎样变
young, _ = fuse_canopy(None, chm, seg, ElevationParams(core_chm=2.2, veto_chm=0.5))
print("幼龄林档位：", ["树冠" if v else "空地候选" for v in young[0]])
