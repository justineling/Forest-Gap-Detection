# 给接手 AI 的说明（Forest Gap Detection）

## 先读这里

- **🔥 正在进行中（2026-12-28，阶段 A 与阶段 B Slice B0–B4 已全部验收结项并合入 `main`，标签 `v0.3.0-slice.1~3`、`v0.4.0-slice.b1~b4`，下一步可排期 Slice A4 或 P1）**：
  - **新引擎盲测与外形规整（2026-12-29）**：[`docs/项目评审/新引擎盲测与图斑外形规整_20261229.md`](docs/项目评审/新引擎盲测与图斑外形规整_20261229.md) —— WGR08、WGR24 盲测显示**新引擎还不能直接交付**（放样点约四成压树）；三处图斑外形已修好，用户 12-29 看图确认并合入 `main`；漏认油棕还没修，见功能清单待办总览。
  - **误判修复与避开细排水沟（2026-12-29，用户已看图确认）**：[`docs/项目评审/空地误判为办公区或水体修复_20261229.md`](docs/项目评审/空地误判为办公区或水体修复_20261229.md) —— 新引擎回原图复查水体、办公区和道路，盲测漏掉的真空地 16 块 → 6 块；另由 `scripts/narrow_ditches.py` 把 1~2 米宽的排水沟从空地里扣掉，补种点自动避开；已合入 `main`。WGR08、WGR24 的盲测样本已被看过，**不能再当考试集**。
  - **视觉模型补训方案（2026-12-29，草案，等用户同意）**：[`docs/需求与架构/视觉模型补训方案.md`](docs/需求与架构/视觉模型补训方案.md) —— 补训油棕，新训道路和水沟；第 0 步是修 `yolo26_engine.py` 的读图方式。**用户同意前不要改代码或训练**。
  - **全量功能清单与切片路线（开工必读）**：[`docs/需求与架构/功能清单与迭代路线.md`](docs/需求与架构/功能清单与迭代路线.md) —— 阶段 A（人工分区 A1–A3 已结项 `[x]`）与阶段 B（YOLO26 视觉模型 + GPS 小苗 KML 混合引擎）的统一三态追踪表。
  - **人工分区方向总入口**：[`docs/项目评审/人工分区方向交接指引_20261205.md`](docs/项目评审/人工分区方向交接指引_20261205.md) —— 为什么转向人工分区、WGR17 通用修复、人工分区第 1~3 片实景验收数据、待用户拍板事项与常用命令。
  - [`docs/项目评审/批次2交接与多区块回归指引_20261204.md`](docs/项目评审/批次2交接与多区块回归指引_20261204.md) —— 批次 2 算法升级背景与早期 MSI 实测。
  - **方向调整（已接受）**：[`docs/决策记录/0001-用人工分区先验代替按区块调参.md`](docs/决策记录/0001-用人工分区先验代替按区块调参.md) 与 [`docs/需求与架构/人工分区圈选MVP方案.md`](docs/需求与架构/人工分区圈选MVP方案.md) —— 第 ② 步多检测范围 / 排除区 / 标树大小 / 已知道路水体，按切片推进，**每片先和用户对齐范围、做完停下等验收**。
- **阶段收工与跨机交接总入口**：[`docs/项目评审/第四轮审查意见与执行单_20261105.md`](docs/项目评审/第四轮审查意见与执行单_20261105.md) 的**第 15.16 节**（2026-12-04 收工交接清单：Google Drive 同步三档、给后续 AI 的 6 条必读事项与待用户拍板事项）与 **第 15.15 节**（Phase 1~3 四层重构架构全部落地与 WGR15/WGR17 实测记录）。
  - **当前冻结基线仍为 v2**（12-02 MSI 升格：`1,253` 块 / `1b256d30e504` / 几何指纹 `d33cc34df5da`，记于受 git 跟踪的 `output/_baseline/baseline-fingerprint.json`）；升格 v3 前严禁改写基线。
  - **冻结运行时状态提醒**：`desktop/runtime/` 打包快照在 Phase 1~3 改动后已过期，开发态（`1. 启动桌面端.bat`）默认直跑最新 `scripts/` 源码；**对外发版/测打包态前必须运行 `2. 构建安装包.bat`** 触发自动重打。
  - 更早的 `15.13` / `15.14` 等小节保留为历史阶段决策与验收记录，改相关模块前可按需查阅。
- 文档总索引：[`docs/文档索引.md`](docs/文档索引.md)。开发与运行说明：[`desktop/README.md`](desktop/README.md)。

## 必须遵守

1. **不要推送**（`git push`），只在本地提交；提交信息里**不要**加 `Co-Authored-By` 之类的 AI 署名。
2. **验证集标完之前，不要重新生成交付文件**：冻结测试基线已于 2026-12-02（`445d186`）**由旧名 `wgr17-final-gaps.geojson` 正式改名为 `output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson`**。
   - **代码取用唯一入口**：Python 测试/脚本必须调用 `scripts/check_baseline.py::resolve_baseline_gaps()`（前端单测走 `desktop/tests/estimate.test.ts` 的 `GAPS_CANDIDATES`），**禁止在新代码里硬编码 `wgr17-final-gaps.geojson`**；旧名在过渡期会自动兼容回退并打印提示，避免尚未拷新文件的机器（如 MSI）中断。
   - 150 块样本（`output/_baseline/validation-sample-150.json`）按这份文件的编号和类别抽取，重跑会让它失效（执行单 15.2）。
3. **改完跑 `.venv/Scripts/python.exe scripts/check_all.py`，全过才算完成**；提交说明里写的验证结果必须是实际跑出来的。
4. **放样点有两份实现**：交付走 Python `scripts/planting_points.py`，地图预览走 `desktop/src/lib/estimate.ts`。改一边必须同步另一边，
   并用共用夹具 `scripts/test_shared_points.py`（`--verify`）和 `desktop/tests/sharedPoints.test.ts` 逐点对账。
5. **分类规则、放样算法的改动要有客观证据**：没有真值时，用大疆树心 `tree_info.json` 作独立裁判（方法见执行单 15.4、第 8 节），把改动前后的表格写进执行单。
   - **路径以仓库相对路径为准**：`drone data/WGR17/tree_info.json`、`output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson`。原始数据在每台电脑上的位置不同（例如 54BJ862 上在 `D:\WGR\drone original data\WGR17\`），需要时以本机实际位置为准，不要把某台机器的绝对路径当成通用约定。
   - **原始数据按区块分子文件夹**（2026-12-04 起）：`drone data/WGR15/`、`drone data/WGR17/`，每个里面是 `<区块>.tif`、`dsm.tif`、`segment.tif`、`tree_info.json`。新代码找原始数据一律用 `scripts/data_paths.py::find_block_inputs("WGR17")`（依次认 `FGD_<区块>_DIR` / `FGD_<区块>_TIF` 环境变量、`drone data/<区块>/`、旧的平铺 `drone data/`、`tasks.json`），**不要再写死 `drone data/WGR17.tif`**——实景探针找不到文件会 `[SKIP]` 而整体仍报通过，漏测没人发现。
   - **考试集只评估、不调参**：`validation-gt-exam-*.json` 的结果只能拿来报成绩，**禁止**照着它改阈值或规则；要调参只能用练习集（`validation-gt-150.json`）或大疆树心，调完再用考试集考一次。否则考试集就变成第二份练习题，分数又会虚高（执行单 15.13 C 类）。
   - **写进文档的数字必须注明是哪台机器、哪个文件**（至少写块数，最好写哈希前缀）。`output/` 不进版本库，两台机器的`_baseline` 曾经是两份不同的文件（MSI 1,258 块 / 54BJ862 1,655 块），同名不代表同一份数据。
6. 用 Python 一律用项目虚拟环境 `.venv/Scripts/python.exe`（系统 Python 缺 pyproj / shapely）。
7. **算法改动必须对所有区块通用**（2026-12-05 用户要求，见 ADR 0001）：
   - 不为单个区块加全局规则或调阈值；某个区块的特殊地物（水塘、排水沟、成熟林里的草地）先看能否让用户用分区表达；
   - 合入 `main` 前，**所有已有区块**（当前 WGR08、WGR15、WGR17、WGR24，其中 WGR08、WGR24 只有正射影像）都要做全幅回归，结果写进交接文档或执行单；
   - 评估要把"位置上已经对不上任何地块"的样本算作没找出（诊断口径见 `output/_tmp_batch2/acc_with_missing.py`）——`eval_validation.py` 目前只给对得上的样本打分，WGR17 的召回下降就是这样漏掉的。
8. **临时文件与数据集一律放项目内**：提交说明草稿、一次性脚本放根目录 `.tmp/`（用完即删）；回归产物放 `output/_tmp_<主题>/`；视觉模型训练数据集放 `datasets/`、训练输出放 `runs/`、最终权重放 `models/`（均已被 `.gitignore` 忽略，绝不写到系统临时目录或仓库外）。
9. **新版项目规范协作纪律（2026-12-09 同步 `project-conventions`）**：
   - **AI 全量读取、人类分步交付**：开工与汇报前重读 [`docs/需求与架构/功能清单与迭代路线.md`](docs/需求与架构/功能清单与迭代路线.md)，显式核对 `[x]` / `[~]` / `[ ]` 状态；仅在用户实测并答疑消化确认后标 `[x]` 并按 SemVer 2.0.0 打本地附注标签（如 `v0.3.0-slice.1`，只打本地绝不 `push`）。
   - **提交正文写原因不罗列 diff**：中文 Conventional Commits，UTF-8 无 BOM 文件传参（`git commit -F .tmp/commit_msg.txt`），正文讲清楚为什么改、为什么选该方案及验证结果，不写空洞套话。
   - **去 AI 味的清晰中文注释**：函数上方写 1–2 句业务用途与副作用，多步流程用 `1.` / `2.` / `3.` 编号分段，关键 UI 块写明设计意图（为什么这样布局/交互）。
   - **模块化单体与跨设备兜底**：核心算法、桌面端宿主、前端保持清晰边界不空转拆微服务；被 `.gitignore` 忽略的运行/训练产物均保留锁文件或重建脚本，不留单机隐形依赖。

## 换新电脑

1. 克隆仓库，双击 `scripts\一键配置环境.bat`。它会装 Python 3.12、Node、Rust 与依赖，并核查 `models\yolo26-palm\best.onnx`（默认跳过已废弃的 430 MB DeepForest/SAM；需时可传 `-WithLegacyModels`）。项目级 AI 配置（`.claude/settings.json` 与 `.claude/dual-explain.json`）已随仓库同步，无需另配。
2. 配置 git 本地选项（不随克隆走）：

   ```powershell
   git config core.quotepath false
   git config push.followTags true
   git config fetch.pruneTags false
   ```

3. 从仓库所有者的 Google Drive 取没进 git 的文件。文件夹叫 `Forest Gap Detection`，不公开，登录由仓库所有者来做，先看里面的 `先看这里.txt`（挂载 Google Drive 桌面版后可直接跑一键同步脚本 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sync_gdrive_assets.ps1`）：

   | Google Drive 里的位置 | 放到仓库的哪里 | 大小 | 什么时候需要 |
   |---|---|---|---|
   | `WGR\WGR Block 15\` | `drone data\WGR15\` | 约 5.1 GB | 检测和实景测试 |
   | `WGR\WGR Block 17\` | `drone data\WGR17\` | 约 5.9 GB | 检测和实景测试 |
   | `WGR\GPS Point\` | `drone data\GPS Point\` | 约 0.5 MB | Slice B3 现场小苗 GPS KML 导入与多区块自动裁切实测 |
   | `output\_baseline\` | `output\_baseline\` | 约 90 MB | 全量自检要用冻结基线。已在 git 里的 `validation-*.json` 和 `baseline-fingerprint.json` 不要覆盖 |
   | `output\wgr15\`、`output\wgr17\` 里的 `*-chm.tif`、`*-forest-mask.geojson` | 同名目录 | 约 130 MB | 可选，省去 10~30 分钟重建 |
   | `yolo26-palm\` | `models\yolo26-palm\` | 约 16 MB | 默认 YOLO26 视觉引擎必需（锁定 v1 权重，重训需显卡） |
   | `训练笔记本\` | 不用拷（浏览器用 Colab 打开） | < 0.1 MB | 需重训或微调 YOLO26 时使用（仓库 `scripts/*_colab.ipynb` 也有同源副本） |

4. 跑 `.venv\Scripts\python.exe scripts\data_paths.py`，两个区块都显示“找到”；再跑 `scripts\check_baseline.py` 和 `scripts\check_all.py`，都通过再开始改。原图缺失时有些测试会显示 `[SKIP]`，不算验证过。

原始数据、小苗 GPS KML、冻结基线或模型权重换了新版，要重新传到 Google Drive 的同一位置，并更新 `先看这里.txt`。
哪些文件走 git、哪些走 Google Drive、哪些不能同步，见 [跨机器协同工作流](docs/环境与部署/跨机器协同工作流.md)。

## 开发流程与交付清单

规则以上面的「必须遵守」为准，这里只列每次收尾要过的步骤：

1. 跑 `.venv/Scripts/python.exe scripts/check_all.py`，全过才算完成；改了算法，所有区块都要做全幅回归。
2. 文档放在同一个提交里：功能清单的状态、`docs/文档索引.md`、本文开头的“正在进行中”。
3. 三类工作：切片由用户验收后标 `[x]`，再经 `commit_guard.js` 打附注标签（如 `v0.4.0-slice.b4`）；缺陷修复跑完回归就提交；文档和脚本整理不打标签。
4. 只在本地提交，不 push（除非用户明确要求）。用 `git log --oneline --decorate "@{u}..HEAD"` 和 `git branch -vv` 看没推送的提交、标签和分支，提醒用户推送。没推送的内容，另一台电脑拿不到。

## 环境要点

- **`output/` 目录规范**（2026-11-30 起）：`output/_baseline/` 是冻结基线目录（含冻结测试基线 `FROZEN-BASELINE-wgr17-gaps.geojson`【原名 `wgr17-final-gaps.geojson`】、验证集样本 `validation-sample-150.json`、150 块人工真值 `validation-gt-150.json`【受 git 跟踪，**练习集：已用来调过阈值**】、90 块考试集样本 `validation-sample-exam-90.json` 与其真值 `validation-gt-exam-90.json`【受 git 跟踪，**只评估、不调参**，见执行单 15.13 C1】、当前基线指纹 `baseline-fingerprint.json`【受 git 跟踪，`check_baseline.py` 据它判断本机基线是否最新】、`planting-grid.json`），程序与重新检测都不改它；
  `output/<job>/` 是任务工作目录（结果、高度图、掩膜、`caches/`）；`output/_archive/` 是归档的旧产物（有 README）；以 `_` 或 `.` 开头的目录程序不读。

- Rust 编译产物在**项目根的 `src-tauri\target`**（`desktop/src-tauri/.cargo/config.toml` 指定，`_环境准备.bat` 的 `FG_TARGET` 与之同步）。
- 本机瓦片服务要求会话令牌：桌面端自动处理；浏览器开发模式要把 `tile_server.py` 启动时打印的令牌设成 `VITE_FGD_TOKEN`（见 `desktop/README.md` 第一节）。
- **开发模式（`1. 启动桌面端.bat` / `npm run tauri dev`）默认直接跑仓库源码**（`.venv` + `scripts/*.py`，2026-12-02 起，`config.rs` 的 `PREFER_DEV_SOURCE`），改了 `scripts/` 立刻生效；数据根是仓库根（`output/`）。
  安装包走打包运行时：`2. 构建安装包.bat` 会先用 `build_desktop_runtime.ps1 -CheckStale` 按**内容指纹**核对，源码 / 依赖库有任何变化就自动重打，确保装进去的是最新代码。
- **被 `.gitignore` 忽略的资产与外部凭据台账**（2026-12-10 补齐，详见 [`models/README.md`](models/README.md) 与 [`docs/环境与部署/跨机器协同工作流.md`](docs/环境与部署/跨机器协同工作流.md)）：
  - `models/yolo26-palm/`（`best.pt` / `best.onnx` / `classes.json`，~16 MB）：不进 Git，通过 Google Drive 跨机同步，缺省可用 `scripts/train_yolo26_oilpalm_colab.ipynb` + `scripts/finetune_yolo26_local_colab.ipynb` 重建；`models/README.md` 本身受 Git 跟踪（`!models/README.md`）。
  - `datasets/`、`runs/`：不进 Git；`datasets/local-finetune-wgr.zip` 可由 `scripts/build_local_finetune_dataset.py` 一键重建。
  - `drone data/GPS Point/20261124_WGR_Tree.kml`（~515 KB，SHA-256 `304086577c11`）：现场 Garmin 手持 GPS 小苗点位，不进 Git，已备份到 Google Drive `WGR/GPS Point/`。
  - **Roboflow API Key**（外部凭据）：严禁写入仓库，仅存在个人 Colab Secrets（`ROBOFLOW_API_KEY`）或本机环境变量。
- 每完成一次有实质内容的改动，在 `docs/项目讲解/ai-explained/` 生成专业版 + 小白版讲解（dual-explain）。
