# -*- coding: utf-8 -*-
"""端到端：干净数据根上的 /gaps 与 /export（含"网格是否跟着换批次"）。

手工回归与全量自检用，**不进 `npm test`**（起子进程 + 真实导出，约 10~20 秒）。

为什么必须用"干净数据根"
------------------------
`gaps_search_dirs()` 的候选目录里包含 `ROOT/output` 与 `data_root()/output`。
如果拿带历史残余的目录直接跑测试，旧的 `*gaps*.geojson` 可能混进来干扰结果。

本脚本的做法：在临时目录里造一个完整的"数据根"
    <tmp>/WGR17-002.tif                          512×512 桩影像（只为让 /meta 与导出元数据可用）
    <tmp>/FROZEN-BASELINE-wgr17-gaps.geojson     从基线复制并改绑 source_image 到桩影像
    <tmp>/output/                                空
并以 `--source <tmp>/WGR17-002.tif --gaps <tmp>/FROZEN-BASELINE-wgr17-gaps.geojson`、
`FGD_DATA_ROOT=<tmp>` 启动服务；预期块数、类别与 0.5 m 放样点数从基线文件现场计算，
不再硬编码过时的 10-19 静态常量（执行单 N3）。

用法
----
    cd <仓库根>
    .venv/Scripts/python.exe desktop/tests/e2e/e2e_export_bundle.py

参数
----
    --keep   保留临时目录（排障时看产物）
    --port   服务端口，默认 0（自动选空闲本机端口）

退出码 0 = 全过。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from check_baseline import BASELINE_FILENAME, resolve_baseline_gaps  # noqa: E402

PY = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
REAL_GAPS = resolve_baseline_gaps(REPO_ROOT, warn=True) or (REPO_ROOT / "output" / "_baseline" / BASELINE_FILENAME)

fails = 0


def check(ok: bool, label: str, detail: str = "") -> None:
    global fails
    print(f"  [{'OK  ' if ok else 'FAIL'}] {label}" + (f"  ·  {detail}" if detail else ""))
    if not ok:
        fails += 1


def make_stub_image(path: Path) -> None:
    import numpy as np
    import rasterio
    from rasterio.transform import from_bounds

    tr = from_bounds(111.15, 1.14, 111.25, 1.22, 512, 512)
    with rasterio.open(
        path, "w", driver="GTiff", height=512, width=512, count=4,
        dtype="uint8", crs="EPSG:4326", transform=tr,
    ) as d:
        d.write(np.zeros((4, 512, 512), dtype="uint8"))


# 执行单 13.2：服务要求会话令牌；本脚本自己起服务，就自己发一个，经环境变量交给它
import secrets as _secrets  # noqa: E402
TOKEN = _secrets.token_hex(16)


def get_json(url: str, timeout: float = 180.0) -> dict:
    req = urllib.request.Request(url, headers={"X-FGD-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def post_json(url: str, body: dict, timeout: float = 300.0) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "X-FGD-Token": TOKEN},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def flatten(obj: dict) -> list:
    """算法原始产物：顶层 features 空，要素在 blocks[].gaps。前端也是这么拍的。"""
    feats = list(obj.get("features") or [])
    for b in obj.get("blocks") or []:
        feats.extend(b.get("gaps") or [])
    return feats


def wait_ready(port: int, proc: subprocess.Popen, timeout: float = 120.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            get_json(f"http://127.0.0.1:{port}/meta", timeout=5)
            return True
        except Exception:
            time.sleep(0.5)
    return False


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _compute_baseline_expectations(base_obj: dict) -> tuple[int, int, int]:
    """从当前交付基线现场算预期块数、类别数与 0.5 m 权威放样点数，避免期望值滞后。"""
    feats = flatten(base_obj)
    classes = {f.get("properties", {}).get("class") for f in feats}
    classes.discard(None)
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import planting_points as PP
    from grid_prior import GridModel

    g_cfg = base_obj.get("planting_grid") or {}
    gm = GridModel(
        plant_pitch_m=g_cfg["plant_pitch_m"],
        row_pitch_m=g_cfg["row_pitch_m"],
        skew_offset_m=g_cfg.get("skew_offset_m", g_cfg["plant_pitch_m"] / 2.0),
        origin_x_m=g_cfg["origin_x_m"],
        origin_y_m=g_cfg["origin_y_m"],
        row_azimuth_deg=g_cfg.get("row_azimuth_deg") or g_cfg.get("azimuth_deg") or 0.0,
        quality=float(g_cfg.get("quality", 0.0)),
        method=str(g_cfg.get("method", "")),
        density_per_ha=float(g_cfg.get("density_per_ha", 0.0)),
    )
    pts_total = int(
        PP.generate_planting_points(
            feats, gm, clearance_m=0.5, target_crs=PP.grid_crs(g_cfg),
        )["total"]
    )
    return len(feats), len(classes), pts_total


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()

    if not REAL_GAPS.exists():
        print(f"❌ 缺少真数据 {REAL_GAPS}，无法做端到端验收", file=sys.stderr)
        return 2
    if not PY.exists():
        print(f"❌ 缺少虚拟环境解释器 {PY}", file=sys.stderr)
        return 2

    base_obj = json.loads(REAL_GAPS.read_text(encoding="utf-8"))
    expect_features, expect_classes, expect_points = _compute_baseline_expectations(base_obj)
    if expect_features < 1000 or expect_classes < 6 or expect_points < 2000:
        print(
            f"❌ 基线异常：features={expect_features}, classes={expect_classes}, points={expect_points}",
            file=sys.stderr,
        )
        return 2

    port = args.port if args.port > 0 else _pick_free_port()
    td = Path(tempfile.mkdtemp(prefix="fgd-e2e-"))
    proc: subprocess.Popen | None = None
    try:
        root = td
        img = root / "WGR17-002.tif"
        explicit = root / BASELINE_FILENAME
        (root / "output").mkdir(parents=True, exist_ok=True)
        make_stub_image(img)
        # 重绑结果归属到临时桩影像（避免 tile_server.gaps_owner 因 source_image 不一致判为 foreign）
        explicit_obj = dict(base_obj)
        explicit_obj["source_image"] = img.name
        snap = dict(explicit_obj.get("inputs_snapshot") or {})
        snap["image"] = {"path": str(img)}
        explicit_obj["inputs_snapshot"] = snap
        explicit.write_text(json.dumps(explicit_obj, ensure_ascii=False), encoding="utf-8")

        # ⚠️ 显式文件的 mtime 必须**比仓库根 output/ 里所有残留都旧**，保证显式指定优先于残留
        junk = [
            p for p in (REPO_ROOT / "output").glob("*.geojson")
            if "gaps" in p.name.lower()
        ]
        if junk:
            newest_junk = max(p.stat().st_mtime for p in junk)
            old = newest_junk - 3600.0
            print(f"仓库根有 {len(junk)} 个 *gaps*.geojson 残留，最新一份在 "
                  f"{(time.time() - newest_junk) / 3600:.1f} 小时前")
            print("→ 把显式文件的 mtime 设成更旧（修复前必然被残留顶掉，用例才有效）")
        else:
            old = time.time() - 3600.0
        os.utime(explicit, (old, old))

        base = f"http://127.0.0.1:{port}"
        print(f"\n临时数据根：{root}（端口 {port}）")
        print(f"基线期望：{expect_features} 块 / {expect_classes} 类 / {expect_points} 个放样点（0.5 m）")
        print("启动服务（--source 桩影像 --gaps 显式指定基线）…")
        proc = subprocess.Popen(
            [str(PY), str(REPO_ROOT / "scripts" / "tile_server.py"),
             "--source", str(img), "--gaps", str(explicit), "--port", str(port)],
            cwd=str(REPO_ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            # 临时数据根不在仓库里：登记为允许根与 FGD_DATA_ROOT，确保缓存与导出都落在临时目录
            env={
                **os.environ,
                "FGD_TOKEN": TOKEN,
                "FGD_ALLOWED_ROOTS": str(root),
                "FGD_DATA_ROOT": str(root),
            },
        )
        if not wait_ready(port, proc):
            out = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            print("❌ 服务未就绪\n" + out[-2000:], file=sys.stderr)
            return 2

        # ---------- ⑤-a /gaps 应与基线完全一致 ----------
        print("\n⑤-a GET /gaps")
        g = get_json(f"{base}/gaps", timeout=120)
        feats = flatten(g)
        classes = {f.get("properties", {}).get("class") for f in feats}
        classes.discard(None)
        check(len(feats) == expect_features, f"/gaps 要素数 = {expect_features}",
              f"实际 {len(feats)}")
        check(len(classes) == expect_classes, f"类别数 = {expect_classes}",
              f"实际 {len(classes)}: {sorted(classes)}")
        grid_before = (g.get("planting_grid") or {})

        # ---------- ⑤-b /export 文件与点位应与当前基线一致 ----------
        print("\n⑤-b POST /export")
        outdir = root / "export1"
        r1 = post_json(f"{base}/export", {
            "gaps": {"type": "FeatureCollection", "features": feats},
            "outdir": str(outdir),
            "clearance_m": 0.5,
        })
        check(r1.get("ok") is True, "导出 ok=true", str(r1.get("error")))
        r1_files = r1.get("files") or []
        check(len(r1_files) >= 15, "交付文件数 >= 15", f"实际 {len(r1_files)}")
        pts = (r1.get("counts") or {}).get("planting_points")
        check(pts == expect_points, f"放样点位 = {expect_points}", f"实际 {pts}")

        report_raw = r1.get("report")
        report = Path(report_raw) if report_raw else None
        pts_comma = f"{expect_points:,}"
        if report and report.is_file():
            txt = report.read_text(encoding="utf-8", errors="replace")
            check(pts_comma in txt or str(expect_points) in txt, f"一页报告里出现 {pts_comma}",
                  f"报告 {report.name} {report.stat().st_size} B")
        else:
            check(False, "一页报告已生成", f"找不到 {report_raw}")

        # ---------- ⑤-c 启动后放一个更新的小样本 → 应接管，且网格随之换 ----------
        print("\n⑤-c 启动后新放入一个更新（更小）的结果文件")
        small_grid = dict(grid_before)
        small_grid.update({"plant_pitch_m": 8.35, "origin_x_m": 159.3191, "origin_y_m": 58.298})
        small_feats = [
            {"type": "Feature",
             "geometry": {"type": "Polygon", "coordinates": [[
                 [111.2000, 1.1800], [111.2020, 1.1800],
                 [111.2020, 1.1820], [111.2000, 1.1800]]]},
             "properties": {"gap_id": "S1", "class": "open_patch",
                            "class_label": "连片空地", "area_sqm": 40000, "source": "algo"}}
        ]
        small = root / "output" / "wgr17-desktop-gaps.geojson"
        small.write_text(json.dumps({
            "type": "FeatureCollection",
            "source_image": img.name,
            "inputs_snapshot": {"image": {"path": str(img)}},
            "features": [],
            "blocks": [{"block_id": "B1", "gaps": small_feats}],
            "planting_grid": small_grid,
        }), encoding="utf-8")

        g2 = get_json(f"{base}/gaps", timeout=120)
        feats2 = flatten(g2)
        check(len(feats2) == 1, "新样本接管：/gaps 变成 1 块",
              f"实际 {len(feats2)}")
        grid_after = (g2.get("planting_grid") or {})
        # 直接对齐新样本的绝对值（而不是与前一次比较）：
        # 比较式断言在"修复前首读就是错的"情况下会假绿
        check(
            float(grid_after.get("origin_x_m") or 0) == 159.3191,
            "planting_grid 等于新样本的（用户看到哪份，就按哪份放样）",
            f"origin_x_m 实际 {grid_after.get('origin_x_m')}（期望 159.3191）",
        )

        r2 = post_json(f"{base}/export", {
            "gaps": {"type": "FeatureCollection", "features": feats2},
            "outdir": str(root / "export2"),
            "clearance_m": 0.5,
        })
        check(r2.get("ok") is True, "换样本后导出仍成功", str(r2.get("error")))
        r2_files = r2.get("files") or []
        check(len(r2_files) < len(r1_files),
              "文件数随类别变少而减少（属预期）", f"实际 {len(r2_files)} < {len(r1_files)}")

        print("\n判据小结：显式优先生效 + 自动刷新未坏 + 导出数字与基线一致")
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
        if args.keep:
            print(f"\n（已保留临时目录 {td}）")
        else:
            shutil.rmtree(td, ignore_errors=True)

    print("\n" + ("❌ 存在失败项" if fails else "✅ 全部通过"))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
