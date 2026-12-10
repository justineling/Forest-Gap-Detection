# 模型权重

本目录存放 AI 推理所需的权重文件，**二进制权重不纳入 Git 版本控制**（`.gitignore` 忽略 `models/*`，但显式放行 `!models/README.md`，因此本说明文件受 Git 跟踪）。

---

## 一、主线模型：YOLO26 油棕单株树冠检测（`yolo26-palm/`，2026-12-09 起）

当前视觉引擎主线权重，体积小（共 ~16 MB）、可直接由项目既有 **OpenCV 5.1 `cv2.dnn`** 离线加载，无需安装 PyTorch 或 ONNX Runtime。

| 路径 | 作用 | 当前版本 / 校验（2026-12-10 v2） | 获取 / 同步方式 |
|---|---|---|---|
| `yolo26-palm/best.onnx` | 桌面端 / Python 滑窗推理权重（640×640，100 m 地面滑窗） | `9.4 MB` · SHA12 `05BC2FD7E184` | **放入 Google Drive 同步**（换机直接拷回即可推理） |
| `yolo26-palm/best.pt` | PyTorch 训练底模（用于后续继续微调） | `5.2 MB` · SHA12 `1FA5D26C3F16` | **放入 Google Drive 同步** |
| `yolo26-palm/classes.json` | 5 类编号映射（`Dead / Grass / Healthy / Small / Yellow`） | `84 B` | 随模型包一同拷回 |
| `yolo26-palm/results.csv`、`results.png`、`confusion_matrix_normalized.png` | 训练曲线与混淆矩阵留档 | 25 轮微调（Colab T4，112.7 s） | 随模型包留档 |

### 如何从零重建（若丢失权重）

1. **v1 基础权重（60 轮，mAP50 95.5%）**：将 `scripts/train_yolo26_oilpalm_colab.ipynb` 上传 Google Colab（T4 GPU），在 Colab 左侧 🔑 Secrets 填入自己的 `ROBOFLOW_API_KEY`（对应 `si-tumbung-lho92/sawit-detect-3/dataset/5`，导出格式 `yolo26`），全部运行后下载解压。
2. **v2 本园微调权重（25 轮）**：本机运行 `.venv/Scripts/python.exe -X utf8 scripts/build_local_finetune_dataset.py` 生成 `datasets/local-finetune-wgr.zip`（59 张 WGR15/WGR17 100 m 切片），再用 `scripts/finetune_yolo26_local_colab.ipynb` 在 Colab 加载 v1 `best.pt` + 该 zip 跑 25 轮，下载 `yolo26-palm-v2-bundle.zip` 解压到本目录。
3. **验证推理**：运行 `.venv/Scripts/python.exe -X utf8 scripts/eval_yolo26_palm.py --demo-4scenes`。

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
