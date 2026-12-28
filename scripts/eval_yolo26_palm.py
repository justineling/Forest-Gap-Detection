# -*- coding: utf-8 -*-
"""YOLO26 油棕单株树冠 ONNX 滑窗推理与实景评测脚本（Slice B1）。

业务用途与边界：
1. 直接复用项目已装的 OpenCV 5.1 `cv2.dnn` 加载 `models/yolo26-palm/best.onnx`（无需额外安装 PyTorch/ORT），
   按地面物理尺度（默认 85 m 滑窗、15 m 重叠，等效 13.3 cm/px）对厘米级正射影像做滑窗推理与跨窗去重；
2. 与大疆 `tree_info.json` 做 1-to-1 空间对账，统计召回率、中心点定位中位误差、类别分布与纯 CPU 耗时；
3. 输出 GeoJSON 树心点集与高分辨率可视化对比图（绿=Healthy、黄=Yellow、青=Small、红=Dead、白十字=大疆树心）。

常用跑法：
  .venv/Scripts/python.exe -X utf8 scripts/eval_yolo26_palm.py --demo-4scenes
  .venv/Scripts/python.exe -X utf8 scripts/eval_yolo26_palm.py --block WGR17 --tile-m 85 --conf 0.30
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.windows import Window
from scipy.spatial import cKDTree

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from data_paths import find_block_inputs  # noqa: E402

DEFAULT_ONNX = ROOT / "models" / "yolo26-palm" / "best.onnx"
DEFAULT_CLASSES = ROOT / "models" / "yolo26-palm" / "classes.json"
DEFAULT_OUT = ROOT / "output" / "_tmp_yolo26_eval"

LIVE_PALM_CLASSES = {"Healthy", "Yellow", "Small"}
CLASS_COLORS_RGB = {
    "Healthy": (34, 197, 94),    # 翠绿
    "Yellow": (250, 204, 21),    # 亮黄
    "Small": (56, 189, 248),     # 天蓝
    "Dead": (239, 68, 68),       # 红
    "Grass": (168, 85, 247),     # 紫（仅调试可见，不计入活树）
}


def load_classes(path: Path) -> dict[int, str]:
    """读取训练时保存的 classes.json 类别映射。"""
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {int(k): str(v) for k, v in raw.items()}
    return {0: "Dead", 1: "Grass", 2: "Healthy", 3: "Small", 4: "Yellow"}


def infer_patch(
    net: cv2.dnn.Net,
    img_rgb: np.ndarray,
    classes: dict[int, str],
    *,
    imgsz: int = 640,
    conf_thr: float = 0.30,
    iou_thr: float = 0.45,
) -> list[dict]:
    """对单张 RGB 切片做 YOLO26 ONNX 推理，兼容 (1, 4+nc, N) 与 (1, N, 6) 两种输出。"""
    # 1. OpenCV blobFromImage 在输入已是 RGB 时设 swapRB=False，避免红蓝通道颠倒
    blob = cv2.dnn.blobFromImage(
        img_rgb, 1.0 / 255.0, (imgsz, imgsz), swapRB=False, crop=False
    )
    net.setInput(blob)
    raw = net.forward()[0]

    # 2. 解析输出张量：若为 end-to-end (N, 6) 直接过滤，否则转置并做快速 NMS
    dets: list[dict] = []
    if raw.ndim == 2 and raw.shape[1] == 6:
        for x1, y1, x2, y2, conf, cid in raw:
            if float(conf) < conf_thr:
                continue
            ci = int(round(float(cid)))
            dets.append({
                "x1": float(x1), "y1": float(y1), "x2": float(x2), "y2": float(y2),
                "conf": float(conf), "cls_id": ci, "cls": classes.get(ci, str(ci)),
            })
        return dets

    preds = raw.T if raw.shape[0] < raw.shape[1] else raw
    scores = preds[:, 4:]
    cls_ids = np.argmax(scores, axis=1)
    confs = scores[np.arange(len(preds)), cls_ids]
    keep = confs >= conf_thr
    if not np.any(keep):
        return []

    boxes = preds[keep, :4]
    c_k = confs[keep]
    id_k = cls_ids[keep]
    xywh = [
        [float(b[0] - b[2] * 0.5), float(b[1] - b[3] * 0.5), float(b[2]), float(b[3])]
        for b in boxes
    ]
    idxs = cv2.dnn.NMSBoxes(xywh, c_k.tolist(), conf_thr, iou_thr)
    if len(idxs) == 0:
        return []
    for i in np.array(idxs).ravel().tolist():
        cx, cy, bw, bh = boxes[i]
        ci = int(id_k[i])
        dets.append({
            "x1": float(cx - bw * 0.5), "y1": float(cy - bh * 0.5),
            "x2": float(cx + bw * 0.5), "y2": float(cy + bh * 0.5),
            "conf": float(c_k[i]), "cls_id": ci, "cls": classes.get(ci, str(ci)),
        })
    return dets


def detect_window(
    ds: rasterio.DatasetReader,
    net: cv2.dnn.Net,
    classes: dict[int, str],
    row0: int,
    col0: int,
    row1: int,
    col1: int,
    *,
    tile_m: float = 85.0,
    overlap_m: float = 18.0,
    imgsz: int = 640,
    conf_thr: float = 0.30,
    dedup_m: float = 3.5,
) -> tuple[list[dict], dict]:
    """对正射影像指定像素矩形做地面等尺度滑窗检测，并按 UTM 坐标做跨窗去重。"""
    tr = ds.transform
    px_m = abs(tr.a) * (111_000.0 if abs(tr.a) < 0.01 else 1.0)
    tile_px = max(64, int(round(tile_m / px_m)))
    step_px = max(32, int(round((tile_m - overlap_m) / px_m)))

    to_utm = Transformer.from_crs(str(ds.crs or "EPSG:4326"), "EPSG:32649", always_xy=True)

    # 1. 生成覆盖 [row0..row1, col0..col1] 的滑窗网格
    rows = list(range(row0, max(row0 + 1, row1 - tile_px + 1), step_px))
    if not rows or rows[-1] + tile_px < row1:
        rows.append(max(row0, row1 - tile_px))
    cols = list(range(col0, max(col0 + 1, col1 - tile_px + 1), step_px))
    if not cols or cols[-1] + tile_px < col1:
        cols.append(max(col0, col1 - tile_px))

    raw_dets: list[dict] = []
    t_infer = 0.0
    n_tiles = 0

    for r in rows:
        for c in cols:
            w = min(tile_px, ds.width - c)
            h = min(tile_px, ds.height - r)
            if w < 64 or h < 64:
                continue
            win = Window(c, r, w, h)
            rgb = ds.read([1, 2, 3], window=win, out_shape=(3, imgsz, imgsz))
            # 跳过纯黑边 NoData 瓦片
            if float((rgb.max(axis=0) > 0).mean()) < 0.05:
                continue
            img = np.ascontiguousarray(np.transpose(rgb, (1, 2, 0)), dtype=np.uint8)
            t0 = time.perf_counter()
            dets = infer_patch(net, img, classes, imgsz=imgsz, conf_thr=conf_thr)
            t_infer += time.perf_counter() - t0
            n_tiles += 1

            sx = w / float(imgsz)
            sy = h / float(imgsz)
            for d in dets:
                cx_px = c + (d["x1"] + d["x2"]) * 0.5 * sx
                cy_px = r + (d["y1"] + d["y2"]) * 0.5 * sy
                if not (col0 <= cx_px <= col1 and row0 <= cy_px <= row1):
                    continue
                lon, lat = tr * (cx_px, cy_px)
                ux, uy = to_utm.transform(lon, lat)
                bw_m = (d["x2"] - d["x1"]) * sx * px_m
                bh_m = (d["y2"] - d["y1"]) * sy * px_m
                raw_dets.append({
                    "cls": d["cls"],
                    "conf": d["conf"],
                    "lon": float(lon),
                    "lat": float(lat),
                    "utm_x": float(ux),
                    "utm_y": float(uy),
                    "cx_px": float(cx_px),
                    "cy_px": float(cy_px),
                    "w_px": float((d["x2"] - d["x1"]) * sx),
                    "h_px": float((d["y2"] - d["y1"]) * sy),
                    "crown_m": round(float((bw_m + bh_m) * 0.5), 2),
                })

    # 2. 按置信度降序做跨窗空间去重（同属树类的 3.5 m 内只保留置信度最高的一株）
    raw_dets.sort(key=lambda x: -x["conf"])
    kept: list[dict] = []
    tree_pts: list[tuple[float, float]] = []
    for d in raw_dets:
        if d["cls"] == "Grass":
            kept.append(d)
            continue
        ux, uy = d["utm_x"], d["utm_y"]
        dup = False
        for px, py in tree_pts:
            if (ux - px) ** 2 + (uy - py) ** 2 <= dedup_m * dedup_m:
                dup = True
                break
        if not dup:
            kept.append(d)
            tree_pts.append((ux, uy))

    meta = {
        "tiles": n_tiles,
        "infer_s": round(t_infer, 2),
        "ms_per_tile": round(t_infer / max(1, n_tiles) * 1000.0, 1),
        "raw_count": len(raw_dets),
        "kept_count": len(kept),
        "tile_m": tile_m,
        "gsd_cm": round(tile_m / imgsz * 100.0, 1),
    }
    return kept, meta


def eval_against_dji(
    dets: list[dict],
    dji_centers: list[list[float]],
    bounds_ll: tuple[float, float, float, float],
    *,
    match_m: float = 4.0,
) -> dict:
    """将 YOLO 活树树心与大疆 tree_info.json 在同范围内做 1-to-1 空间对账。"""
    to_utm = Transformer.from_crs("EPSG:4326", "EPSG:32649", always_xy=True)
    x0, y0, x1, y1 = bounds_ll
    dji_in = [
        (float(p[0]), float(p[1]))
        for p in dji_centers
        if x0 <= float(p[0]) <= x1 and y0 <= float(p[1]) <= y1
    ]
    live = [d for d in dets if d["cls"] in LIVE_PALM_CLASSES]
    by_cls: dict[str, int] = {}
    for d in dets:
        by_cls[d["cls"]] = by_cls.get(d["cls"], 0) + 1

    if not dji_in or not live:
        return {
            "dji_count": len(dji_in),
            "yolo_live": len(live),
            "matched": 0,
            "recall_vs_dji_pct": 0.0,
            "precision_vs_dji_pct": 0.0,
            "median_err_m": None,
            "by_cls": by_cls,
            "dji_pts_ll": dji_in,
        }

    dji_xy = np.array([to_utm.transform(lo, la) for lo, la in dji_in], dtype=np.float64)
    yolo_xy = np.array([[d["utm_x"], d["utm_y"]] for d in live], dtype=np.float64)

    # 贪心最近邻 1-to-1 匹配（距离 ≤ match_m）
    kd = cKDTree(yolo_xy)
    dists, idxs = kd.query(dji_xy, k=1, distance_upper_bound=match_m)
    pairs = sorted(
        [(float(dist), int(di), int(yi)) for di, (dist, yi) in enumerate(zip(dists, idxs)) if math.isfinite(dist)],
        key=lambda x: x[0],
    )
    used_d: set[int] = set()
    used_y: set[int] = set()
    errs: list[float] = []
    for dist, di, yi in pairs:
        if di in used_d or yi in used_y:
            continue
        used_d.add(di)
        used_y.add(yi)
        errs.append(dist)

    return {
        "dji_count": len(dji_in),
        "yolo_live": len(live),
        "matched": len(errs),
        "recall_vs_dji_pct": round(len(errs) / len(dji_in) * 100.0, 1),
        "precision_vs_dji_pct": round(len(errs) / len(live) * 100.0, 1),
        "median_err_m": round(float(np.median(errs)), 2) if errs else None,
        "by_cls": by_cls,
        "dji_pts_ll": dji_in,
    }


def render_scene_png(
    ds: rasterio.DatasetReader,
    row0: int,
    col0: int,
    row1: int,
    col1: int,
    dets: list[dict],
    dji_pts_ll: list[tuple[float, float]],
    title: str,
    subtitle: str,
    out_png: Path,
) -> None:
    """绘制单场景高分辨率可视化图（彩框=YOLO26，白十字=大疆树心参考）。"""
    from PIL import Image, ImageDraw, ImageFont

    h_src = row1 - row0
    w_src = col1 - col0
    w_out = 1200
    h_out = max(200, int(round(w_out * (h_src / w_src))))
    rgb = ds.read([1, 2, 3], window=Window(col0, row0, w_src, h_src), out_shape=(3, h_out, w_out))
    img = np.ascontiguousarray(np.transpose(rgb, (1, 2, 0)), dtype=np.uint8)
    sx = w_out / float(w_src)
    sy = h_out / float(h_src)

    # 1. 画 YOLO 检测框与树心圆点
    for d in dets:
        if d["cls"] == "Grass":
            continue
        col = CLASS_COLORS_RGB.get(d["cls"], (255, 255, 255))
        cx = int(round((d["cx_px"] - col0) * sx))
        cy = int(round((d["cy_px"] - row0) * sy))
        hw = max(4, int(round(d["w_px"] * 0.5 * sx)))
        hh = max(4, int(round(d["h_px"] * 0.5 * sy)))
        cv2.rectangle(img, (cx - hw, cy - hh), (cx + hw, cy + hh), col, 2, cv2.LINE_AA)
        cv2.circle(img, (cx, cy), 4, col, -1, cv2.LINE_AA)

    # 2. 叠加白色小十字标出大疆 tree_info 树心，直观对比一致与救回
    inv = ~ds.transform
    for lon, lat in dji_pts_ll:
        c_px, r_px = inv * (lon, lat)
        px = int(round((c_px - col0) * sx))
        py = int(round((r_px - row0) * sy))
        if 0 <= px < w_out and 0 <= py < h_out:
            cv2.line(img, (px - 5, py), (px + 5, py), (255, 255, 255), 1, cv2.LINE_AA)
            cv2.line(img, (px, py - 5), (px, py + 5), (255, 255, 255), 1, cv2.LINE_AA)

    # 3. 顶部信息栏
    header = 72
    canvas = np.full((h_out + header, w_out, 3), 20, dtype=np.uint8)
    canvas[header:, :] = img
    pil = Image.fromarray(canvas)
    draw = ImageDraw.Draw(pil)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 22)
        font_sm = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 16)
    except Exception:
        font = ImageFont.load_default()
        font_sm = font
    draw.text((16, 10), title, fill=(240, 244, 248), font=font)
    draw.text((16, 42), subtitle, fill=(180, 190, 205), font=font_sm)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    pil.save(out_png)


def run_demo_4scenes(args) -> int:
    """在 WGR17 与 WGR15 的 4 个典型实景区域上跑评测并输出 2x2 拼图与单场景详图。"""
    from PIL import Image

    net = cv2.dnn.readNetFromONNX(str(args.onnx))
    classes = load_classes(Path(args.classes))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 覆盖成熟林+空地、水塘草地/林缘、WGR15 成熟中等林与 WGR15 清场/小苗区四类典型场景
    scenes = [
        ("WGR17", "wgr17_mature_gap", "WGR17 成熟油棕林 + 林内空地", 16000, 19000, 22500, 25500),
        ("WGR17", "wgr17_pond_grass", "WGR17 南部林缘 / 水塘周边", 36500, 27500, 42500, 33500),
        ("WGR15", "wgr15_south_mature", "WGR15 成熟 / 中等油棕林", 30000, 24000, 36500, 30500),
        ("WGR15", "wgr15_cleared_young", "WGR15 清场区（北）+ 真小苗区（南）", 15360, 26624, 22528, 34816),
    ]

    summary_rows: list[dict] = []
    panel_paths: list[Path] = []

    for blk, slug, cn_name, r0, c0, r1, c1 in scenes:
        inp = find_block_inputs(blk)
        dji_raw = json.loads(inp.tree_info.read_text(encoding="utf-8"))
        dji_centers = dji_raw.get("center_list") or []
        with rasterio.open(inp.tif) as ds:
            r1 = min(r1, ds.height)
            c1 = min(c1, ds.width)
            dets, meta = detect_window(
                ds, net, classes, r0, c0, r1, c1,
                tile_m=args.tile_m, overlap_m=args.overlap_m,
                conf_thr=args.conf, dedup_m=args.dedup_m,
            )
            lon0, lat1 = ds.transform * (c0, r0)
            lon1, lat0 = ds.transform * (c1, r1)
            ev = eval_against_dji(dets, dji_centers, (lon0, lat0, lon1, lat1))
            area_ha = ((r1 - r0) * (c1 - c0) * (abs(ds.transform.a) * 111_000.0) ** 2) / 1e4

            title = f"{cn_name}（{area_ha:.2f} ha · 滑窗 {meta['tile_m']:g} m / {meta['ms_per_tile']} ms）"
            sub = (
                f"YOLO 活树 {ev['yolo_live']} 株（Healthy {ev['by_cls'].get('Healthy', 0)} · "
                f"Yellow {ev['by_cls'].get('Yellow', 0)} · Small {ev['by_cls'].get('Small', 0)} · "
                f"Dead {ev['by_cls'].get('Dead', 0)}）| 大疆参考 {ev['dji_count']} 株 · "
                f"对上 {ev['matched']}（召回 {ev['recall_vs_dji_pct']}% · 中位误差 {ev['median_err_m']} m）"
            )
            png_path = out_dir / f"{slug}.png"
            render_scene_png(ds, r0, c0, r1, c1, dets, ev["dji_pts_ll"], title, sub, png_path)
            panel_paths.append(png_path)

            row = {
                "scene": slug, "name": cn_name, "block": blk, "area_ha": round(area_ha, 2),
                **meta,
                **{k: v for k, v in ev.items() if k != "dji_pts_ll"},
            }
            summary_rows.append(row)
            print(f"[{slug}] {sub}", flush=True)

    # 拼一张 2x2 总览图便于一眼查看四个场景
    imgs = [Image.open(p) for p in panel_paths]
    tw = 960
    resized = [im.resize((tw, int(round(tw * im.height / im.width))), Image.Resampling.LANCZOS) for im in imgs]
    h_top = max(resized[0].height, resized[1].height)
    h_bot = max(resized[2].height, resized[3].height)
    gap = 16
    grid_img = Image.new("RGB", (tw * 2 + gap, h_top + h_bot + gap), (15, 18, 24))
    grid_img.paste(resized[0], (0, 0))
    grid_img.paste(resized[1], (tw + gap, 0))
    grid_img.paste(resized[2], (0, h_top + gap))
    grid_img.paste(resized[3], (tw + gap, h_top + gap))
    overview_png = out_dir / "yolo26-4scenes-overview.png"
    grid_img.save(overview_png)
    (out_dir / "eval_summary.json").write_text(json.dumps(summary_rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n✅ 4 场景实测完成！总览图：{overview_png}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="YOLO26 油棕单株树冠 ONNX 滑窗推理与实景评测")
    ap.add_argument("--onnx", default=str(DEFAULT_ONNX), help="ONNX 权重路径")
    ap.add_argument("--classes", default=str(DEFAULT_CLASSES), help="classes.json 路径")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT), help="输出目录")
    ap.add_argument("--tile-m", type=float, default=100.0, help="滑窗地面边长（米，默认 100 m ≈ 15.6 cm/px）")
    ap.add_argument("--overlap-m", type=float, default=20.0, help="相邻滑窗重叠（米，默认 20 m）")
    ap.add_argument("--conf", type=float, default=0.25, help="置信度门槛（默认 0.25）")
    ap.add_argument("--dedup-m", type=float, default=3.5, help="跨窗去重半径（米，默认 3.5 m）")
    ap.add_argument("--demo-4scenes", action="store_true", help="运行 WGR17 + WGR15 四个典型场景实测并出图")
    args = ap.parse_args()
    if args.demo_4scenes:
        return run_demo_4scenes(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
