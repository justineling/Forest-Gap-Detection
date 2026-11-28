"""技术入门课第 6 课练习：用周期图从一堆"树心"里找回格网的株距、方位和相位。

运行：.venv/Scripts/python.exe docs/项目讲解/教程/练习代码/basics_6_lattice.py
"""
import numpy as np

rng = np.random.default_rng(1)
pitch, az = 8.35, 17.0                     # 真值：株距 8.35 m，行方位 17°
row = pitch * np.sin(np.radians(60))       # 等边三角形格网：行距 = 株距 x sin60°，约 7.23 m
a = np.radians(az)
u, v = np.array([np.cos(a), np.sin(a)]), np.array([-np.sin(a), np.cos(a)])
origin = np.array([3.0, -2.0])             # 真值相位：某个格点在 (3, -2)
pts = np.array([origin + (i * pitch + j * pitch / 2) * u + j * row * v
                for j in range(-15, 16) for i in range(-15, 16)])
keep = rng.random(len(pts)) > 0.15         # 随机缺 15% 的树
P = pts[keep] + rng.normal(0, 0.4, (int(keep.sum()), 2))   # 树心定位有 0.4 m 噪声
print("树心数", len(P))


def energy(th, km):
    e = 0.0
    for d in (0, np.pi / 3, 2 * np.pi / 3):       # 三角格网的三个等价方向
        k = km * np.array([np.cos(th + d), np.sin(th + d)])
        e += np.square(abs(np.exp(2j * np.pi * (P @ k)).sum()))
    return e / len(P)


e_pk, th, km = max((energy(t, k), t, k) for t in np.radians(np.arange(0, 60, 0.5))
                   for k in np.linspace(1 / 7.9, 1 / 6.8, 46))
pitch_est = (1 / km) / np.sin(np.radians(60))
print("估计株距 %.2f m（真值 %.2f），行方位 %.1f°（真值 %.1f）" % (
    pitch_est, pitch, (np.degrees(th) + 90) % 60, az))
ring = [energy(t, km) for t in np.radians(np.arange(0, 60, 2.5)) if abs(t - th) > np.radians(4)]
print("对比度（峰值 / 同半径环上的中位）%.0f" % (e_pk / np.median(ring)))

# 相位：用真值方向构造倒格矢，取两个傅里叶系数的辐角
k1 = (u - (pitch / 2 / row) * v) / pitch
k2 = v / row
z1, z2 = np.exp(2j * np.pi * (P @ k1)).mean(), np.exp(2j * np.pi * (P @ k2)).mean()
off = np.linalg.solve(np.vstack([k1, k2]), np.array([np.angle(z1), np.angle(z2)]) / (2 * np.pi))
A = np.column_stack([pitch * u, pitch / 2 * u + row * v])
g = np.linalg.solve(A, off - origin)
print("估计格点与真值格点相差", np.round(g, 3), "个格（应接近整数）")
print("相干度 %.2f（1 = 全在格点上，0 = 毫无规律）" % min(abs(z1), abs(z2)))

# 对照：同样数量、同样范围的随机点
R = rng.uniform(P.min(0), P.max(0), P.shape)
zr1, zr2 = np.exp(2j * np.pi * (R @ k1)).mean(), np.exp(2j * np.pi * (R @ k2)).mean()
print("随机点的相干度 %.3f" % min(abs(zr1), abs(zr2)))
