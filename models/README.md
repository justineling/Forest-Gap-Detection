# 模型权重

本目录存放 AI 推理所需的权重文件，**二进制权重不纳入 Git 版本控制**（`.gitignore` 忽略 `models/*`，但显式放行 `!models/README.md`，因此本说明文件受 Git 跟踪）。
自己训练的主线油棕树冠权重 `yolo26-palm/`（`best.pt`、`best.onnx`、`classes.json`）没有公开下载地址，换新电脑请从仓库所有者 Google Drive 的 `Forest Gap Detection/yolo26-palm/` 拷回本目录。

---

## 一、主线模型：YOLO26 油棕单株树冠检测（`yolo26-palm/`，当前锁定 v1）

当前视觉引擎主线权重，体积小（共 ~16 MB）、可直接由项目既有 **OpenCV 5.1 `cv2.dnn`** 离线加载，无需安装 PyTorch 或 ONNX Runtime。经 2026-12-10 实景图目视对比，主线正式锁定 **v1**（纯 `sawit-detect-3/dataset/5` 60 轮，林缘与杂草拒识最干净，决策见 [`docs/决策记录/0002-采用YOLO26视觉模型与GPS小苗KML重构空地检测引擎.md`](../docs/决策记录/0002-采用YOLO26视觉模型与GPS小苗KML重构空地检测引擎.md)）。

| 路径 | 作用 | 当前锁定版本 / 校验（v1 · 60 轮） | 获取 / 同步方式 |
|---|---|---|---|
| `yolo26-palm/best.onnx` | 桌面端 / Python 滑窗推理权重（640×640，100 m 地面滑窗） | `9.4 MB` · SHA12 `87B9D0C6BF49` | **放入 Google Drive 同步**（换机直接拷回即可推理） |
| `yolo26-palm/best.pt` | PyTorch 训练底模（用于后续继续微调） | `5.2 MB` · SHA12 `63DF6C89A351` | **放入 Google Drive 同步** |
| `yolo26-palm/classes.json` | 5 类编号映射（`Dead / Grass / Healthy / Small / Yellow`） | `84 B` | 随模型包一同拷回 |
| `yolo26-palm/results.csv`、`results.png`、`confusion_matrix_normalized.png` | 训练曲线与混淆矩阵留档 | 60 轮（Colab T4，mAP50 `95.54%`，`results.csv` 7.5 KB） | 随模型包留档 |

### 如何从零重建（若丢失权重）

1. **主线 v1 权重（60 轮，mAP50 `95.54%`）**：将仓库内受 Git 跟踪的 `scripts/train_yolo26_oilpalm_colab.ipynb` 上传 Google Colab（T4 GPU），在 Colab 左侧 🔑 Secrets 填入自己的 `ROBOFLOW_API_KEY`（数据集 `si-tumbung-lho92/sawit-detect-3/dataset/5`，CC BY 4.0，原生 `yolo26` 格式），全部运行后下载 `yolo26-palm-bundle.zip` 解压到本目录。
2. **验证推理**：运行 `.venv/Scripts/python.exe -X utf8 scripts/eval_yolo26_palm.py --demo-4scenes`。
3. **（可选留档）本园微调脚本**：`scripts/build_local_finetune_dataset.py` + `scripts/finetune_yolo26_local_colab.ipynb` 保留在仓库内供后续有纯人工精标样本时复用。

> 注：Google Colab 运行在 UTC 时区（比马来西亚/北京时间慢 8 小时），因此从 Colab 打包下载的 `.zip` 解压到 Windows 后，文件修改时间会显示早 8 小时（例如下午 16:33 训完显示 `08:33`），属正常时区现象，请以 `results.csv` 轮数与上方 SHA12 核对版本。

---

## 二、早期调研权重（历史留档，主线已不用）

运行 `scripts/setup_env.ps1` 可自动下载，也可手动按下方地址获取（合计约 430 MB）。

| 路径 | 模型 | 体积 | 许可证 |
|---|---|---|---|
| `deepforest-tree/model.safetensors` | DeepForest 树冠检测 | 123 MB | MIT |
| `deepforest-tree/config.json` | 同上，配置 | 1 KB | MIT |
| `sam2/sam2.1_hiera_base_plus.pt` | SAM 2.1 分割 | 308 MB | Apache 2.0 |

## 手动下载

```bash
# DeepForest 树冠检测
curl -L -o deepforest-tree/model.safetensors \
  https://huggingface.co/weecology/deepforest-tree/resolve/main/model.safetensors
curl -L -o deepforest-tree/config.json \
  https://huggingface.co/weecology/deepforest-tree/resolve/main/config.json

# SAM 2.1（base_plus）
curl -L -o sam2/sam2.1_hiera_base_plus.pt \
  https://dl.fbaipublicfiles.com/segment_anything_2/092824/sam2.1_hiera_base_plus.pt
```

## 使用须知

两个模型的许可均为宽松许可，可商用，保留署名即可。

**但请注意**：DeepForest 的预训练权重训练于北美/温带森林影像，实测**不能直接迁移到油棕正射影像**
（在 WGR17 上置信度中位仅 0.35，检出的框宽约 1.6 m，而油棕冠幅应为 7~9 m）。
当前检测流水线默认走结构法，DeepForest 留待用本地数据微调后再启用。
详见 `docs/gap-detection-feasibility.md` 与 `docs/model-strategy.md`。
