# -*- coding: utf-8 -*-
"""本园轻量微调数据集自动切图与融合预标注脚本（Slice B1 微调）。

业务用途与边界：
1. 从 WGR15（50 张，侧重中等林与清场负样本）和 WGR17（30 张，侧重成熟林与林内空地）切出
   80 张 100 m × 100 m（640×640，等效 15.6 cm/px）正射切片，自动避开林区掩膜内的自然次生林与黑边；
2. 采用「现有 YOLO26 高置信框 + CHM 校验后的大疆 tree_info 树心」双源融合生成 5 类半自动标注：
   - 保留 YOLO26（conf ≥ 0.35）已精准框出的油棕与清场杂草（Grass）；
   - 用 CHM ≥ 2.2 m 且绿度达标的大疆树心补回 YOLO26 漏检的中等油棕，避免把杂草堆标成树；
3. 输出标准 Ultralytics YOLO 数据集到 `datasets/local-finetune-wgr/` 并打包
   `datasets/local-finetune-wgr.zip`（可直接上传 Colab 微调或导入 Roboflow 人工微修），
   同步生成 4×4 质检预览图 `output/_tmp_yolo26_finetune/preview_samples.png`。

跑法：
  .venv/Scripts/python.exe -X utf8 scripts/build_local_finetune_dataset.py
"""
from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import sys
import zipfile
from pathlib import Path

import cv2
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.windows import Window, from_bounds
from shapely.geometry import Point, box, shape
from shapely.ops import unary_union

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import eval_yolo26_palm as E  # noqa: E402
from data_paths import find_block_inputs  # noqa: E402

OUT_DATASET = ROOT / "datasets" / "local-finetune-wgr"
OUT_ZIP = ROOT / "datasets" / "local-finetune-wgr.zip"
OUT_PREVIEW = ROOT / "output" / "_tmp_yolo26_finetune"

# 与 sawit-detect-3/dataset/5 保持严格一致的 5 类编号，方便接着 best.pt 微调不破坏分类头
CLASS_NAMES = ["Dead", "Grass", "Healthy", "Small", "Yellow"]
CLS_TO_ID = {name: idx for idx, name in enumerate(CLASS_NAMES)}


def load_forest_mask_union(mask_path: Path):
    """读取非种植区（自然次生林）掩膜并集，采样和预标注均严格避开。"""
    if not mask_path.exists():
        return None
    gj = json.loads(mask_path.read_text(encoding="utf-8"))
    geoms = []
    for f in gj.get("features") or []:
        try:
            g = shape(f["geometry"])
            if not g.is_valid:
                g = g.buffer(0)
            if not g.is_empty:
                geoms.append(g)
        except Exception:
            continue
    return unary_union(geoms) if geoms else None


def sample_chm_max(chm_ds: rasterio.DatasetReader, lon: float, lat: float, radius_px: int = 3) -> float:
    """读取树心周边小窗的最大 CHM 高度（米），过滤贴地矮杂草与 NoData。"""
    c_f, r_f = (~chm_ds.transform) * (lon, lat)
    c0 = max(0, int(round(c_f)) - radius_px)
    r0 = max(0, int(round(r_f)) - radius_px)
    c1 = min(chm_ds.width, int(round(c_f)) + radius_px + 1)
    r1 = min(chm_ds.height, int(round(r_f)) + radius_px + 1)
    if c1 <= c0 or r1 <= r0:
        return -1.0
    arr = chm_ds.read(1, window=Window(c0, r0, c1 - c0, r1 - r0)).astype(np.float32)
    valid = np.isfinite(arr) & (arr > -9000.0)
    if not valid.any():
        return -1.0
    return float(np.percentile(arr[valid], 90))


def collect_candidate_tiles(
    blk: str,
    tile_m: float,
    step_m: float,
    imgsz: int,
    chm_min_tree: float,
) -> list[dict]:
    """扫描整幅影像生成避开黑边与自然次生林的候选 100 m 切片列表，并按树密度分桶。"""
    inp = find_block_inputs(blk)
    chm_path = ROOT / "output" / blk.lower() / f"{blk.lower()}-chm.tif"
    mask_path = ROOT / "output" / blk.lower() / f"{blk.lower()}-forest-mask.geojson"
    forest_u = load_forest_mask_union(mask_path)
    dji_centers = json.loads(inp.tree_info.read_text(encoding="utf-8")).get("center_list") or []

    cands: list[dict] = []
    with rasterio.open(inp.tif) as ds, rasterio.open(chm_path) as chm_ds:
        px_m = abs(ds.transform.a) * (111_000.0 if abs(ds.transform.a) < 0.01 else 1.0)
        tile_px = int(round(tile_m / px_m))
        step_px = int(round(step_m / px_m))

        # 预先把大疆树心转成像素坐标加速按瓦片检索
        inv = ~ds.transform
        dji_px = []
        for p in dji_centers:
            lo, la = float(p[0]), float(p[1])
            cf, rf = inv * (lo, la)
            dji_px.append((cf, rf, lo, la))

        for r in range(0, ds.height - tile_px + 1, step_px):
            for c in range(0, ds.width - tile_px + 1, step_px):
                lon0, lat1 = ds.transform * (c, r)
                lon1, lat0 = ds.transform * (c + tile_px, r + tile_px)
                tbox = box(lon0, lat0, lon1, lat1)

                # 1. 严格排除压到自然次生林掩膜 > 10% 的瓦片
                if forest_u is not None and forest_u.intersects(tbox):
                    if tbox.intersection(forest_u).area / max(tbox.area, 1e-12) > 0.10:
                        continue

                # 2. 低分辨率快检有效像素比例（必须 ≥ 96% 无黑边）
                thumb = ds.read([1, 2, 3], window=Window(c, r, tile_px, tile_px), out_shape=(3, 64, 64))
                if float((thumb.max(axis=0) > 0).mean()) < 0.96:
                    continue

                # 3. 统计该切片内落于种植区且 CHM 达标的大疆树心数与高度中位数
                trees_in = [
                    (cf, rf, lo, la)
                    for cf, rf, lo, la in dji_px
                    if c <= cf < c + tile_px and r <= rf < r + tile_px
                ]
                chm_vals = []
                for _cf, _rf, lo, la in trees_in:
                    if forest_u is not None and forest_u.contains(Point(lo, la)):
                        continue
                    h = sample_chm_max(chm_ds, lo, la)
                    if h >= chm_min_tree:
                        chm_vals.append(h)

                # 也检查瓦片整体 CHM 80 分位，区分清场草地 vs 中等林 vs 成熟林
                cwin = from_bounds(lon0, lat0, lon1, lat1, transform=chm_ds.transform)
                carr = chm_ds.read(1, window=cwin, out_shape=(64, 64)).astype(np.float32)
                cvalid = np.isfinite(carr) & (carr > -9000.0)
                tile_p80 = float(np.percentile(carr[cvalid], 80)) if cvalid.any() else 0.0

                n_t = len(chm_vals)
                med_h = float(np.median(chm_vals)) if chm_vals else 0.0
                if n_t >= 45 and med_h < 5.5:
                    bucket = "medium_dense"
                elif n_t >= 45:
                    bucket = "mature_dense"
                elif 12 <= n_t < 45:
                    bucket = "sparse_gap"
                elif n_t < 12 and tile_p80 < 4.5:
                    bucket = "cleared_neg"
                else:
                    bucket = "other"

                cands.append({
                    "block": blk, "r": r, "c": c, "tile_px": tile_px,
                    "n_trees": n_t, "med_h": round(med_h, 2), "tile_p80": round(tile_p80, 2),
                    "bucket": bucket,
                })
    return cands


def pick_stratified(cands: list[dict], quotas: dict[str, int], rng: random.Random) -> list[dict]:
    """按桶分层抽样，并尽量让相邻切片空间分散（不扎堆在同一角落）。"""
    picked: list[dict] = []
    used_rc: set[tuple[int, int]] = set()
    for bucket, target in quotas.items():
        pool = [x for x in cands if x["bucket"] == bucket]
        rng.shuffle(pool)
        # 优先挑与已选切片不相邻的，保证覆盖全区块不同航带和光照
        pool.sort(key=lambda x: min(
            (abs(x["r"] - ur) + abs(x["c"] - uc) for ur, uc in used_rc), default=10**9
        ), reverse=True)
        got = 0
        for item in pool:
            if got >= target:
                break
            key = (item["r"], item["c"])
            if key in used_rc:
                continue
            picked.append(item)
            used_rc.add(key)
            got += 1
        print(f"    桶 {bucket:14s}: 候选 {len(pool):3d} → 抽取 {got:2d} / 目标 {target}")
    return picked


def fuse_tile_labels(
    ds: rasterio.DatasetReader,
    chm_ds: rasterio.DatasetReader,
    forest_u,
    dji_centers: list[list[float]],
    net: cv2.dnn.Net,
    classes: dict[int, str],
    item: dict,
    *,
    tile_m: float = 100.0,
    imgsz: int = 640,
    yolo_conf: float = 0.35,
    chm_min_tree: float = 2.2,
    dedup_m: float = 3.6,
) -> tuple[np.ndarray, list[dict]]:
    """对单张 100 m 切片做「YOLO 高置信 + CHM 校验大疆树心」融合预标注。"""
    r, c, tile_px = item["r"], item["c"], item["tile_px"]
    rgb = ds.read([1, 2, 3], window=Window(c, r, tile_px, tile_px), out_shape=(3, imgsz, imgsz))
    img = np.ascontiguousarray(np.transpose(rgb, (1, 2, 0)), dtype=np.uint8)
    px_per_m = imgsz / float(tile_m)

    # 1. 运行已有 YOLO26 获取高置信油棕框与清场草地框
    ydets = E.infer_patch(net, img, classes, imgsz=imgsz, conf_thr=yolo_conf)
    labels: list[dict] = []
    tree_centers_px: list[tuple[float, float]] = []

    for d in ydets:
        cx = (d["x1"] + d["x2"]) * 0.5
        cy = (d["y1"] + d["y2"]) * 0.5
        bw = max(8.0, d["x2"] - d["x1"])
        bh = max(8.0, d["y2"] - d["y1"])
        cls_name = d["cls"]
        if cls_name == "Grass" and d["conf"] < 0.45:
            continue
        labels.append({
            "cls_id": CLS_TO_ID[cls_name], "cls": cls_name,
            "cx": cx, "cy": cy, "w": bw, "h": bh, "src": "yolo",
        })
        if cls_name in ("Healthy", "Small", "Yellow"):
            tree_centers_px.append((cx, cy))

    # 2. 用 CHM ≥ 2.2 m 且具绿度信号的大疆树心补回 YOLO 漏检的树（特别是 WGR15 中等林）
    inv = ~ds.transform
    sx = imgsz / float(tile_px)
    sy = imgsz / float(tile_px)
    dedup_px = dedup_m * px_per_m
    margin = 10.0  # 裁掉极贴边仅露出一小角的树心，避免半残框污染训练

    for p in dji_centers:
        lo, la = float(p[0]), float(p[1])
        cf, rf = inv * (lo, la)
        if not (c <= cf < c + tile_px and r <= rf < r + tile_px):
            continue
        px = (cf - c) * sx
        py = (rf - r) * sy
        if not (margin <= px <= imgsz - margin and margin <= py <= imgsz - margin):
            continue
        if forest_u is not None and forest_u.contains(Point(lo, la)):
            continue
        # 已有高置信 YOLO 框覆盖则不重复添加
        if any((px - tx) ** 2 + (py - ty) ** 2 <= dedup_px * dedup_px for tx, ty in tree_centers_px):
            continue

        chm_h = sample_chm_max(chm_ds, lo, la, radius_px=3)
        if chm_h < chm_min_tree:
            continue

        # 局部 9×9 RGB 绿度核验（ExG = 2G - R - B），挡住路边电杆或反光裸地
        ix, iy = int(round(px)), int(round(py))
        patch = img[max(0, iy - 4):min(imgsz, iy + 5), max(0, ix - 4):min(imgsz, ix + 5)].astype(np.float32)
        if patch.size == 0:
            continue
        exg = float(np.mean(2.0 * patch[:, :, 1] - patch[:, :, 0] - patch[:, :, 2]))
        if exg < 12.0:
            continue

        if chm_h >= 4.8:
            cls_name = "Healthy"
            diam_m = 7.8
        else:
            cls_name = "Small"
            # 2.2~4.8 m 冠高平滑映射 4.8~7.0 m 冠径
            t = max(0.0, min(1.0, (chm_h - 2.2) / 2.6))
            diam_m = 4.8 + t * 2.2

        box_px = diam_m * px_per_m
        labels.append({
            "cls_id": CLS_TO_ID[cls_name], "cls": cls_name,
            "cx": px, "cy": py, "w": box_px, "h": box_px, "src": "dji_rescue",
        })
        tree_centers_px.append((px, py))

    return img, labels


def render_preview_grid(samples: list[tuple[str, np.ndarray, list[dict]]], out_png: Path) -> None:
    """绘制 4×4 质检总览图（绿框=YOLO 保留，橙框=大疆+CHM 补回，紫框=Grass）。"""
    from PIL import Image, ImageDraw, ImageFont

    picked = samples[:16]
    cell = 440
    cols = 4
    rows = max(1, math.ceil(len(picked) / cols))
    header = 56
    gap = 10
    canvas = Image.new("RGB", (cols * cell + (cols - 1) * gap, header + rows * cell + (rows - 1) * gap), (18, 20, 26))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 20)
        font_sm = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 14)
    except Exception:
        font = ImageFont.load_default()
        font_sm = font

    draw.text(
        (16, 14),
        "WGR15 / WGR17 半自动微调样本质检（绿=YOLO26 高置信 · 橙=大疆+CHM 补回漏检树 · 紫=Grass）",
        fill=(240, 244, 248), font=font,
    )

    for idx, (tag, img_rgb, labs) in enumerate(picked):
        vis = img_rgb.copy()
        n_yolo = 0
        n_dji = 0
        for lb in labs:
            x1 = int(round(lb["cx"] - lb["w"] * 0.5))
            y1 = int(round(lb["cy"] - lb["h"] * 0.5))
            x2 = int(round(lb["cx"] + lb["w"] * 0.5))
            y2 = int(round(lb["cy"] + lb["h"] * 0.5))
            if lb["cls"] == "Grass":
                col = (168, 85, 247)
            elif lb["src"] == "dji_rescue":
                col = (251, 146, 60)
                n_dji += 1
            else:
                col = (34, 197, 94)
                n_yolo += 1
            cv2.rectangle(vis, (x1, y1), (x2, y2), col, 2, cv2.LINE_AA)
        pil_c = Image.fromarray(vis).resize((cell, cell), Image.Resampling.LANCZOS)
        d_c = ImageDraw.Draw(pil_c)
        d_c.rectangle((0, 0, cell, 24), fill=(15, 18, 24))
        d_c.text((8, 4), f"{tag} | YOLO {n_yolo} + 补回 {n_dji}", fill=(235, 240, 245), font=font_sm)
        rr, cc = divmod(idx, cols)
        canvas.paste(pil_c, (cc * (cell + gap), header + rr * (cell + gap)))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)


def main() -> int:
    ap = argparse.ArgumentParser(description="自动切取 WGR15/WGR17 100 m 切片并生成半自动 YOLO26 微调集")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tile-m", type=float, default=100.0)
    ap.add_argument("--step-m", type=float, default=110.0)
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--yolo-conf", type=float, default=0.35)
    ap.add_argument("--chm-min", type=float, default=2.2)
    args = ap.parse_args()

    rng = random.Random(args.seed)
    net = cv2.dnn.readNetFromONNX(str(E.DEFAULT_ONNX))
    classes = E.load_classes(E.DEFAULT_CLASSES)

    # 1. 分层抽取 WGR15（50 张）+ WGR17（30 张）= 80 张高覆盖率切片
    plan = {
        "WGR15": {"medium_dense": 26, "mature_dense": 6, "sparse_gap": 10, "cleared_neg": 8},
        "WGR17": {"mature_dense": 18, "medium_dense": 2, "sparse_gap": 8, "cleared_neg": 2},
    }
    selected: list[dict] = []
    for blk, quotas in plan.items():
        print(f"\n[扫描] {blk} 候选 100 m 切片（避开自然次生林与黑边）...", flush=True)
        cands = collect_candidate_tiles(blk, args.tile_m, args.step_m, args.imgsz, args.chm_min)
        picked = pick_stratified(cands, quotas, rng)
        selected.extend(picked)

    # 2. 重建输出目录结构（train 80% / valid 20%）
    if OUT_DATASET.exists():
        shutil.rmtree(OUT_DATASET)
    for split in ("train", "valid"):
        (OUT_DATASET / split / "images").mkdir(parents=True, exist_ok=True)
        (OUT_DATASET / split / "labels").mkdir(parents=True, exist_ok=True)

    rng.shuffle(selected)
    n_val = max(8, int(round(len(selected) * 0.20)))
    stats = {"total_tiles": len(selected), "train": 0, "valid": 0, "by_cls": {}, "by_src": {}}
    preview_samples: list[tuple[str, np.ndarray, list[dict]]] = []

    # 按区块分组复用文件句柄加速切图
    by_blk: dict[str, list[tuple[int, dict]]] = {}
    for idx, item in enumerate(selected):
        by_blk.setdefault(item["block"], []).append((idx, item))

    for blk, rows in by_blk.items():
        inp = find_block_inputs(blk)
        chm_path = ROOT / "output" / blk.lower() / f"{blk.lower()}-chm.tif"
        mask_path = ROOT / "output" / blk.lower() / f"{blk.lower()}-forest-mask.geojson"
        forest_u = load_forest_mask_union(mask_path)
        dji_centers = json.loads(inp.tree_info.read_text(encoding="utf-8")).get("center_list") or []
        with rasterio.open(inp.tif) as ds, rasterio.open(chm_path) as chm_ds:
            for idx, item in rows:
                split = "valid" if idx < n_val else "train"
                stats[split] += 1
                img_rgb, labs = fuse_tile_labels(
                    ds, chm_ds, forest_u, dji_centers, net, classes, item,
                    tile_m=args.tile_m, imgsz=args.imgsz,
                    yolo_conf=args.yolo_conf, chm_min_tree=args.chm_min,
                )
                stem = f"{blk.lower()}_{item['bucket']}_r{item['r']:05d}_c{item['c']:05d}"
                img_out = OUT_DATASET / split / "images" / f"{stem}.jpg"
                lbl_out = OUT_DATASET / split / "labels" / f"{stem}.txt"
                cv2.imwrite(str(img_out), cv2.cvtColor(img_rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 94])

                lines = []
                for lb in labs:
                    xc = max(0.0, min(1.0, lb["cx"] / args.imgsz))
                    yc = max(0.0, min(1.0, lb["cy"] / args.imgsz))
                    wn = max(0.005, min(1.0, lb["w"] / args.imgsz))
                    hn = max(0.005, min(1.0, lb["h"] / args.imgsz))
                    lines.append(f"{lb['cls_id']} {xc:.6f} {yc:.6f} {wn:.6f} {hn:.6f}")
                    stats["by_cls"][lb["cls"]] = stats["by_cls"].get(lb["cls"], 0) + 1
                    stats["by_src"][lb["src"]] = stats["by_src"].get(lb["src"], 0) + 1
                lbl_out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

                # 每类优先收几张进 4×4 质检预览图
                if len(preview_samples) < 16 and (item["bucket"] in ("medium_dense", "mature_dense", "sparse_gap", "cleared_neg")):
                    preview_samples.append((f"{blk}:{item['bucket'][:6]}", img_rgb, labs))

    # 3. 写 data.yaml、统计摘要并打 zip 供 Colab / Roboflow 直接上传
    yaml_text = (
        f"path: {OUT_DATASET.as_posix()}\n"
        "train: train/images\n"
        "val: valid/images\n"
        f"nc: {len(CLASS_NAMES)}\n"
        f"names: {CLASS_NAMES}\n"
    )
    (OUT_DATASET / "data.yaml").write_text(yaml_text, encoding="utf-8")
    (OUT_DATASET / "dataset_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")

    with zipfile.ZipFile(OUT_ZIP, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(OUT_DATASET.rglob("*")):
            if f.is_file():
                zf.write(f, arcname=f.relative_to(OUT_DATASET).as_posix())

    OUT_PREVIEW.mkdir(parents=True, exist_ok=True)
    preview_png = OUT_PREVIEW / "preview_samples.png"
    render_preview_grid(preview_samples, preview_png)

    print("\n" + "=" * 68, flush=True)
    print(f"✅ 微调数据集生成完成：{OUT_DATASET}", flush=True)
    print(f"   压缩包（直接上传 Colab）：{OUT_ZIP}（{OUT_ZIP.stat().st_size / 1024 / 1024:.1f} MB）", flush=True)
    print(f"   质检预览图：{preview_png}", flush=True)
    print(f"   切图统计：共 {stats['total_tiles']} 张（train {stats['train']} / valid {stats['valid']}）", flush=True)
    print(f"   标注来源：{stats['by_src']}", flush=True)
    print(f"   类别分布：{stats['by_cls']}", flush=True)
    print("=" * 68, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
