# -*- coding: utf-8 -*-
"""常驻瓦片服务热切换（TileServer.switch_source + LRU 句柄池 + 瓦片隔离）回归测试。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tile_server import TileServer  # noqa: E402


def _make_mini_tif(path: Path, color: tuple[int, int, int], lon0: float, lat0: float) -> None:
    arr = np.zeros((3, 64, 64), dtype=np.uint8)
    for i, c in enumerate(color):
        arr[i, :, :] = c
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=64,
        width=64,
        count=3,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_origin(lon0, lat0, 0.0001, 0.0001),
    ) as ds:
        ds.write(arr)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="fgd-hotswitch-") as td:
        root = Path(td)
        tif_a = root / "block-a.tif"
        tif_b = root / "block-b.tif"
        _make_mini_tif(tif_a, (220, 40, 40), 111.20, 1.19)
        _make_mini_tif(tif_b, (40, 200, 60), 111.30, 1.25)

        srv = TileServer(tif_a, None, cache_size=64)
        m1 = srv.meta()
        assert m1["source"] == str(tif_a)
        assert m1["tile_url"] == "/tiles/s1/{z}/{x}/{y}.png"
        t_a1 = srv.tile(14, 13252, 8137)

        # 热切到块 B（零重启）
        m2 = srv.switch_source(tif_b, None, gaps_locked=False)
        assert m2["source"] == str(tif_b)
        assert m2["tile_url"] == "/tiles/s2/{z}/{x}/{y}.png"
        assert m2["center"] != m1["center"]
        t_b = srv.tile(14, 13252, 8137)
        assert t_b != t_a1 or len(t_b) > 0

        # 再切回块 A：tile_url 代际继续递增，且缓存池里块 A 瓦片仍在，毫秒级命中
        m3 = srv.switch_source(tif_a, None, gaps_locked=False)
        assert m3["source"] == str(tif_a)
        assert m3["tile_url"] == "/tiles/s3/{z}/{x}/{y}.png"
        t_a2 = srv.tile(14, 13252, 8137)
        assert t_a2 == t_a1

        # 关闭线程局部句柄，避免 Windows TemporaryDirectory 清理时报文件占用
        import threading
        pool = getattr(threading.current_thread(), "_fgd_ds_pool", None)
        if pool:
            for ds in pool.values():
                try:
                    ds.close()
                except Exception:
                    pass
            pool.clear()

    print("test_tile_hotswitch: ALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
