# -*- coding: utf-8 -*-
"""YOLO26 油棕单株树冠检测模型训练脚本（支持本地 GPU/CPU 与 Roboflow 导出包）。

业务用途与边界：
1. 读取 Roboflow 导出的 YOLO 格式数据集（支持目录、data.yaml 或直接传 .zip 自动解压到 datasets/）；
2. 使用 Ultralytics YOLO26（默认 yolo26n.pt，原生 NMS-free，CPU ONNX 推理比 YOLO11 快约 43%）
   并开启航拍俯视图专属增强（360° 旋转与上下/左右翻转）；
3. 训练结束后自动将 best.pt 与 NMS-free best.onnx 复制到 models/yolo26-palm/，
   方便后续桌面端离线 CPU 推理接入。

常用跑法：
  .venv/Scripts/python.exe scripts/train_palm_yolo.py --data datasets/sawit-detect-3/data.yaml
  .venv/Scripts/python.exe scripts/train_palm_yolo.py --data datasets/sawit-detect-3.zip --model yolo26s.pt --epochs 80
"""
from __future__ import annotations

import argparse
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASET_DIR = ROOT / "datasets" / "sawit-detect-3"
DEFAULT_RUNS_DIR = ROOT / "runs" / "yolo26-palm"
DEFAULT_EXPORT_DIR = ROOT / "models" / "yolo26-palm"


def resolve_data_yaml(data_arg: str) -> Path:
    """将用户传入的 data.yaml、数据集目录或 Roboflow .zip 解析为可用的 data.yaml 路径。"""
    p = Path(data_arg)
    if not p.is_absolute():
        p = (ROOT / p).resolve()
    if not p.exists():
        raise FileNotFoundError(
            f"找不到数据集：{p}\n"
            "请先从 Roboflow 下载 sawit-detect-3/dataset/5（格式选 YOLO26 / YOLOv11 / YOLOv8），"
            "放到项目内 datasets/sawit-detect-3/ 目录后重试。"
        )

    # 1. 若直接传入 .zip，解压到项目内 datasets/<stem>/
    if p.is_file() and p.suffix.lower() == ".zip":
        target = ROOT / "datasets" / p.stem
        if not (target / "data.yaml").exists():
            print(f"[解压] {p.name} -> {target}")
            target.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(p, "r") as zf:
                zf.extractall(target)
        p = target

    # 2. 若传入目录，自动查找其中的 data.yaml
    if p.is_dir():
        direct = p / "data.yaml"
        if direct.exists():
            return direct
        found = sorted(p.rglob("data.yaml"))
        if found:
            return found[0]
        raise FileNotFoundError(f"目录 {p} 下未找到 data.yaml，请确认导出格式为 YOLO（含 data.yaml）。")

    return p


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="基于 Roboflow YOLO 数据集训练油棕单株树冠检测模型（Ultralytics YOLO26）",
    )
    ap.add_argument(
        "--data",
        default=str(DEFAULT_DATASET_DIR),
        help="data.yaml 路径、解压后目录或 Roboflow .zip 路径（默认 datasets/sawit-detect-3）",
    )
    ap.add_argument(
        "--model",
        default="yolo26n.pt",
        help="预训练底模：yolo26n.pt（CPU 极速，默认）或 yolo26s.pt（精度更高）",
    )
    ap.add_argument("--epochs", type=int, default=60, help="训练轮数（默认 60）")
    ap.add_argument("--imgsz", type=int, default=640, help="输入分辨率（默认 640）")
    ap.add_argument("--batch", type=int, default=16, help="批大小（CPU 或小显存可改 8 或 4）")
    ap.add_argument(
        "--device",
        default="auto",
        help="训练设备：auto（自动选 CUDA GPU，否则回退 CPU）、0、cpu",
    )
    ap.add_argument("--name", default="sawit_v1", help="本次训练实验名（输出到 runs/yolo26-palm/<name>）")
    ap.add_argument(
        "--export-dir",
        default=str(DEFAULT_EXPORT_DIR),
        help="最佳权重 .pt 与 .onnx 输出目录（默认 models/yolo26-palm）",
    )
    ap.add_argument("--no-onnx", action="store_true", help="跳过导出 ONNX（仅保留 best.pt）")
    return ap


def main() -> int:
    args = build_parser().parse_args()

    # 1. 解析数据集与校验环境依赖
    data_yaml = resolve_data_yaml(args.data)
    try:
        import torch
        from ultralytics import YOLO
    except ImportError as e:
        print(
            f"❌ 缺少训练依赖：{e}\n"
            "请先安装 Ultralytics 与 PyTorch（建议使用 Python 3.12 独立训练环境或 Google Colab T4 GPU）：\n"
            "  pip install -U ultralytics onnx onnxslim",
            file=sys.stderr,
        )
        return 2

    # 2. 自动探测设备并在纯 CPU 时给出耗时提醒
    has_cuda = bool(torch.cuda.is_available())
    device = ("0" if has_cuda else "cpu") if args.device == "auto" else args.device
    if device == "cpu":
        print(
            "⚠️ 当前未检测到 NVIDIA CUDA GPU，将以 CPU 模式训练（2,300 张图 × 60 轮预计耗时 15 小时以上）。\n"
            "   建议改用项目内 scripts/train_yolo26_oilpalm_colab.ipynb 在 Google Colab 免费 T4 GPU 上 10 分钟跑完，"
            "   或调小 --epochs 5 --imgsz 512 仅作本机冒烟测试。"
        )
    else:
        print(f"✅ 检测到 GPU：{torch.cuda.get_device_name(0)}（device={device}）")

    # 3. 启动 YOLO26 训练（航拍正射图具备 360° 旋转与上下翻转不变性）
    print(f"[训练] model={args.model} | data={data_yaml} | epochs={args.epochs} | imgsz={args.imgsz} | batch={args.batch}")
    model = YOLO(args.model)
    results = model.train(
        data=str(data_yaml),
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        device=device,
        project=str(DEFAULT_RUNS_DIR),
        name=args.name,
        exist_ok=True,
        degrees=180.0,
        flipud=0.5,
        fliplr=0.5,
        scale=0.35,
        hsv_h=0.015,
        hsv_s=0.5,
        hsv_v=0.35,
        patience=20,
    )

    # 4. 收集 best.pt 并导出 NMS-free ONNX 供桌面端 CPU 推理
    save_dir = Path(getattr(results, "save_dir", DEFAULT_RUNS_DIR / args.name))
    best_pt = save_dir / "weights" / "best.pt"
    if not best_pt.exists():
        print(f"⚠️ 未找到最佳权重：{best_pt}", file=sys.stderr)
        return 1

    export_dir = Path(args.export_dir)
    if not export_dir.is_absolute():
        export_dir = (ROOT / export_dir).resolve()
    export_dir.mkdir(parents=True, exist_ok=True)

    dst_pt = export_dir / f"{args.name}-best.pt"
    shutil.copy2(best_pt, dst_pt)
    print(f"✅ 已保存 PyTorch 权重：{dst_pt}")

    if not args.no_onnx:
        best_model = YOLO(str(best_pt))
        onnx_path = Path(best_model.export(format="onnx", imgsz=args.imgsz, opset=17, simplify=True))
        dst_onnx = export_dir / f"{args.name}-best.onnx"
        shutil.copy2(onnx_path, dst_onnx)
        print(f"✅ 已导出桌面端推理 ONNX：{dst_onnx}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
