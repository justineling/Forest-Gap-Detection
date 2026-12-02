# 更新日志（Changelog）

本项目版本号遵循 [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html)（`MAJOR.MINOR.PATCH`），记录格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## 版本号管理规范

- **同步唯一真值**：以下三处版本号（以及对应锁文件 `package-lock.json` / `Cargo.lock`）必须在每次发版前保持一致：
  1. [`desktop/package.json`](desktop/package.json)（`"version"`）
  2. [`desktop/src-tauri/Cargo.toml`](desktop/src-tauri/Cargo.toml)（`[package].version`）
  3. [`desktop/src-tauri/tauri.conf.json`](desktop/src-tauri/tauri.conf.json)（`"version"`）
- **递增约定**：
  - `MAJOR`（如 `1.0.0`）：跨园区泛化定型、面向外部客户的里程碑大版本，或数据格式不向后兼容的变更；
  - `MINOR`（如 `0.2.0`）：引入重要新功能、算法核心升级或面向内部/合作方分发的阶段性版本；
  - `PATCH`（如 `0.2.1`）：向下兼容的缺陷修复、文档或打包细节调整。

---

## [0.2.0] - 2026-12-02

面向内部交付与跨机协同打包的功能升级版本（基于 150 块 WGR17 人工真值完成算法分类校准，并收齐商用 P1 打包规范）。

### 新增与算法升级
- **D2 人工真值驱动分类升级（`scripts/grid_prior.py`）**：
  - 合入 `O2`（`GridModel.nearest_node` 真最近格点）替代原 `xy_to_grid + round`，并清理死局部变量 `inrow_tol`；
  - 新增 **1.8 m 窄核防线**（`core_18_sqm < 10.0 m²`）与 GEOS 最大内切圆半径（`max_inscribed_r_m`）判据，拦回绕冠狭长/环形株位误报；
  - 对面积 `≥ 1.6` 格且 `max_inscribed_r_m >= 3.2 m` 的宽阔跨格 `uncertain` 斑块直接晋升 `open_patch`；
  - 在 150 块 WGR17 人工真值（`validation-gt-150.json`）重分类评估中，四分类 HT 准确率由 `51.4%` 提升至 `85.7%`（面积加权 `96.6% → 99.1%`），并经大疆 `tree_info.json`（16,544 株）独立复核。
- **周期图格网与自交合并（`R2` / `R9` / `R17`）**：
  - `R9` 按设计密度/先验株距 ±15% 搜索，拒绝卡边参数；`R2` 增加逐方向等边模型检验与局部质量评估；`R17` 合并反投影点接触自交多瓣；
  - `R2 × R6` 交互防护：当 CHM 格网被模型检验或卡边拒绝退回先验时同步清空 `_lattice_tops`。
- **弹性吸附策略 2 选 1（`N2`）**：默认严格对行（`allow_off_row=False`），可选允许离行 `≤ 2.2 m`，导出 CSV 扩展至 9 列并带 `source`（`grid` / `slot` / `snap`）分列。
- **离线外业导航页升级（`scripts/field_companion.py`）**：
  - 打卡记录与压缩现场照片存储从 `localStorage`（约 5 MB 上限）迁移至 **`IndexedDB`**（`fgd_field_companion_db`），支持无感自动迁移旧版 `localStorage` 数据并在受限浏览器自动回退。

### 桌面端体验与任务中心优化
- **验证集标注与 MD3 交互升级（5 项）**：
  - 载入结果即自动抽样/恢复 150 块验证集进度；
  - 验证集模式豁免起种门槛与左栏类别过滤，保证 150 块样本全量可见；
  - 对 `uncertain` 按 `Space`/`Enter` 弹出 MD3 居中确认弹窗并支持 `1/2/3/4` 快捷键直标；
  - 选中高亮升级为「深黑外框 + 明亮琥珀内框 + 半透填充 + 单选中心准星」；
  - 任务中心单任务/批量检测启动前统一弹出 `DetectSettings` 参数确认窗。
- **任务中心透明化与清理（`HomePage` / `task_commands.rs`）**：
  - 任务卡片显示实际输出目录标签（`output/<job>`），当目录名因同名影像避让加 `-2` 等后缀与任务名不同时给出醒目提示；
  - 移除任务对话框改用内置弹窗，新增默认不勾选的「同时删除磁盘输出目录 `output/<job>/`」选项（严格校验不删 `_baseline/` 等保留目录，保留原始 `.tif` 影像）。

### 工程、安全与发版合规
- **本机服务加固与测试隔离（P0）**：会话令牌、Host 校验、CORS 白名单、禁止文件字节回传，单实例互斥体支持测试隔离。
- **开发 / 打包代码一致性**：开发模式（`1. 启动桌面端.bat`）默认直跑 `.venv` 最新源码；冻结运行时校验（`build_desktop_runtime.ps1 -CheckStale`）改用 `source-manifest.json` 内容 SHA-256 指纹。
- **统一冻结测试基线规范**：正式更名为 `output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson`（54BJ862 1,253 块 / `f994c20b65fa`），由 `check_baseline.py::resolve_baseline_gaps()` 统一查找。
- **依赖锁定与开源许可**：锁定 `requirements.txt` 全部 9 项运行依赖精确版本（含 `opencv-python-headless==5.1.0.95`），CI 升级至 Python 3.12；补齐根目录 [`LICENSE`](LICENSE)（MIT）与 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。

---

## [0.1.0] - 2026-11-30

- 初始桌面端原型版本：Tauri v2 + React + MapLibre GL 桌面应用与 Python 冠层结构法 / CHM 周期图空地检测、放样点预览与交付包导出流水线，支持多任务目录隔离（`output/<job>/`）与 Windows NSIS 安装包构建。
