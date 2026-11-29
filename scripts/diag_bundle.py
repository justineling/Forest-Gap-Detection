# -*- coding: utf-8 -*-
"""一键排障诊断包生成器（纯 Python 标准库，零新依赖）。

用途：
  当客户或现场同事遇到“打不开影像 / 检测报错 / 导出失败”等问题时，点击桌面端
  「导出诊断包 (.zip)」即可打包以下只读诊断信息（绝不包含任何 .tif 影像或敏感凭据）：
    1. summary.json       —— 操作系统、Python/核心库版本（含 cv2/rasterio/proj）、CPU/磁盘与 /meta 实时状态
    2. settings.json      —— 当前应用配置快照
    3. tasks.json         —— 任务中心清单快照
    4. app.log            —— 最近 512 KB 桌面端运行日志
    5. tile_server.log    —— 最近瓦片服务 stderr 环形缓冲
    6. README.txt         —— 说明文件内容与隐私承诺

用法：
    python scripts/diag_bundle.py --data-root D:/data --out D:/data/output/fgd-diag.zip --port 8765
    python scripts/diag_bundle.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

MAX_LOG_BYTES = 512 * 1024  # 单份日志最多采集尾部 512 KB，保证诊断包轻巧秒发


def _probe_packages() -> dict:
    pkgs = {}
    for name in ("numpy", "rasterio", "shapely", "pyproj", "scipy", "cv2", "PIL", "pandas"):
        try:
            mod = __import__(name)
            pkgs[name] = getattr(mod, "__version__", "ok")
        except Exception as e:  # noqa: BLE001
            pkgs[name] = f"MISSING ({type(e).__name__})"
    return pkgs


def _probe_meta(port: int) -> dict | None:
    if port <= 0:
        return None
    url = f"http://127.0.0.1:{port}/meta"
    try:
        # 执行单 13.2：服务要求会话令牌。令牌由外壳经环境变量传入，只放请求头，
        # **不写进诊断包**（本文件不收集环境变量）。
        import os
        hdrs = {"Accept": "application/json"}
        tok = os.environ.get("FGD_TOKEN", "")
        if tok:
            hdrs["X-FGD-Token"] = tok
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return json.loads(resp.read(64 * 1024).decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _read_tail_bytes(path: Path, max_bytes: int = MAX_LOG_BYTES) -> bytes | None:
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                prefix = f"... [truncated {size - max_bytes:,} bytes] ...\n".encode("utf-8")
                return prefix + f.read()
            return f.read()
    except OSError:
        return None


def build_diagnostic_bundle(
    data_root: Path,
    out_zip: Path,
    *,
    port: int = 8765,
    app_log: Path | None = None,
    tile_log_file: Path | None = None,
    backend_desc: str = "",
) -> dict:
    """生成诊断包 `.zip`，返回结构化结果字典。"""
    data_root = Path(data_root)
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)

    disk_free_gb = None
    try:
        usage = shutil.disk_usage(data_root if data_root.exists() else out_zip.parent)
        disk_free_gb = round(usage.free / (1024 ** 3), 2)
    except OSError:
        pass

    summary = {
        "schema": "fgd-diagnostics/1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "local_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
        },
        "python": {
            "version": sys.version.split()[0],
            "frozen": bool(getattr(sys, "frozen", False)),
            "executable": sys.executable,
            "cpu_count": os.cpu_count(),
        },
        "backend": backend_desc or None,
        "data_root": str(data_root),
        "disk_free_gb": disk_free_gb,
        "packages": _probe_packages(),
        "tile_server_port": port,
        "tile_server_meta": _probe_meta(port),
    }

    entries: list[str] = []
    tmp_zip = out_zip.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "README.txt",
            (
                "Forest Gap Detection - Diagnostic Bundle\n"
                "========================================\n"
                "This archive contains read-only diagnostic logs and configuration snapshots\n"
                "to help troubleshoot issues quickly. No GeoTIFF imagery or credentials are included.\n\n"
                "本压缩包仅包含运行环境摘要、配置快照与日志尾部，不含任何正射影像(.tif)或账号凭据，\n"
                "可直接发给技术支持用于快速定位问题。\n"
            ),
        )
        entries.append("README.txt")

        zf.writestr("summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
        entries.append("summary.json")

        for fname in ("settings.json", "tasks.json"):
            p = data_root / fname
            if p.is_file():
                try:
                    zf.write(p, arcname=fname)
                    entries.append(fname)
                except OSError:
                    pass

        # 收集 app.log（优先显式路径，再回退常见日志目录）
        log_candidates = []
        if app_log is not None:
            log_candidates.append(Path(app_log))
        log_candidates.append(data_root / "logs" / "app.log")
        log_candidates.append(data_root / "app.log")
        for lp in log_candidates:
            raw = _read_tail_bytes(lp)
            if raw is not None:
                zf.writestr("app.log", raw)
                entries.append("app.log")
                break

        if tile_log_file is not None:
            raw = _read_tail_bytes(Path(tile_log_file))
            if raw is not None:
                zf.writestr("tile_server.log", raw)
                entries.append("tile_server.log")

    os.replace(tmp_zip, out_zip)
    size_kb = round(out_zip.stat().st_size / 1024.0, 1)
    return {
        "ok": True,
        "zip": str(out_zip),
        "size_kb": size_kb,
        "entries": entries,
    }


def _selftest() -> int:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fgd-diag-test-") as td:
        root = Path(td)
        (root / "settings.json").write_text('{"image": "demo.tif"}', encoding="utf-8")
        (root / "tasks.json").write_text('{"schema": 1, "tasks": []}', encoding="utf-8")
        log_p = root / "app.log"
        log_p.write_text("2026-11-28 INFO startup ok\n", encoding="utf-8")
        out_zip = root / "output" / "diag.zip"
        res = build_diagnostic_bundle(root, out_zip, port=0, app_log=log_p)
        assert res["ok"] is True
        assert out_zip.is_file()
        with zipfile.ZipFile(out_zip, "r") as zf:
            names = set(zf.namelist())
            assert {"README.txt", "summary.json", "settings.json", "tasks.json", "app.log"} <= names
            summ = json.loads(zf.read("summary.json").decode("utf-8"))
            assert summ["schema"] == "fgd-diagnostics/1"
    print("diag_bundle --selftest: ALL PASSED")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成一键排障诊断包 (.zip)")
    ap.add_argument("--selftest", action="store_true", help="运行自测")
    ap.add_argument("--data-root", default=".", help="数据根目录（含 settings.json / tasks.json）")
    ap.add_argument("--out", default="", help="输出 .zip 路径")
    ap.add_argument("--port", type=int, default=8765, help="当前瓦片服务端口")
    ap.add_argument("--app-log", default="", help="app.log 路径")
    ap.add_argument("--tile-log-file", default="", help="瓦片服务日志尾部临时文件")
    ap.add_argument("--backend", default="", help="后端描述字符串")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    data_root = Path(args.data_root)
    if args.out:
        out_zip = Path(args.out)
    else:
        ts = time.strftime("%Y%m%d-%H%M%S")
        out_zip = data_root / "output" / f"fgd-diagnostics-{ts}.zip"

    res = build_diagnostic_bundle(
        data_root,
        out_zip,
        port=args.port,
        app_log=Path(args.app_log) if args.app_log else None,
        tile_log_file=Path(args.tile_log_file) if args.tile_log_file else None,
        backend_desc=args.backend,
    )
    print(json.dumps(res, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
