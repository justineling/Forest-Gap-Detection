"""动手实现课第 6 课参考答案：points_audit 的测试（复制到 scripts/test_points_audit.py，练习完删除，不要提交）。

运行：.venv/Scripts/python.exe scripts/test_points_audit.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from points_audit import audit_points  # noqa: E402

fails = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global fails
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
    if not ok:
        fails += 1


# 1) 一条直线上间距 8 m 的 5 个点：最近邻 8 m，阈值 5 m 时没有过近点对
line = np.array([[i * 8.0, 0.0] for i in range(5)])
r = audit_points(line, threshold=5.0)
check(abs(r["min_nn_m"] - 8.0) < 1e-9, "等间距 8 m：最近邻 = 8 m", f"{r['min_nn_m']}")
check(r["close_pairs"] == 0, "等间距 8 m：阈值 5 m 下没有过近点对", f"{r['close_pairs']}")

# 2) 再放一个点在 (0, 3)：它和 (0, 0) 只差 3 m，必须被报出来
bad = np.vstack([line, [[0.0, 3.0]]])
r = audit_points(bad, threshold=5.0)
check(abs(r["min_nn_m"] - 3.0) < 1e-9, "插入近点后：最近邻 = 3 m", f"{r['min_nn_m']}")
check(r["close_pairs"] == 1, "插入近点后：恰好 1 对过近", f"{r['close_pairs']}")

# 3) 边界：少于 2 个点不报错
r = audit_points(np.zeros((1, 2)), threshold=5.0)
check(r["min_nn_m"] is None and r["close_pairs"] == 0, "单点：不报错、无点对")

print("\n✅ 全部通过" if fails == 0 else f"\n❌ {fails} 项失败")
sys.exit(1 if fails else 0)
