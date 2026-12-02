# 给接手 AI 的说明（Forest Gap Detection）

## 先读这里

- **当前待办的唯一入口**：[`docs/项目评审/第四轮审查意见与执行单_20261105.md`](docs/项目评审/第四轮审查意见与执行单_20261105.md) 的**第 15 节**
  （**12-03 起接手先读 15.14**：今天的提交、下一步待办 P1~P5——P1 是用户要求的"参数窗改为草稿 + 确认 / 取消"——以及参数三层、起种门槛换算、任务内锁定的技术细节和踩过的坑）
  （15.6 是完整待办清单，**15.8 是截至 2026-12-01 的三阶段交接路线图与下一步指引**，
  **15.9 是 12-02 的执行记录**：样本带位置、基线指纹检查、R17、R2 / R9 合入，R10 经全幅 A/B 不采用；
  **15.10 是按"需不需要标注 / 统一 geojson"分类的待办、已修 / 未修状态与建议顺序，接手先看这一节**；
  **15.11 是 12-02 54BJ862 统一基线升格（`1,253` 块 / `f994c20b65fa`，**已于 12-02 晚被 v2 取代**）、N2 复测与基线正式改名约定**；
  **当前冻结基线是 v2**（12-02 晚 MSI 升格：新分类规则的全流程结果 B1，`1,253` 块 / `1b256d30e504` / 几何指纹 `d33cc34df5da`），记录在受 git 跟踪的 `output/_baseline/baseline-fingerprint.json`，详见 15.13 D；
  **15.13 是 D2 真值之后的最新执行清单**（两机环境对齐 → 新算法全流程验证 → 考试集标注 → 升格基线），接手先看这一节；
  **在 54BJ862 上接手时，先做 15.13 的"需要在 54BJ862 上做的事"**：第 1 步就是换上 v2 冻结基线（拉代码后 `check_baseline` 报"本机基线不是当前基线"是预期提醒），再核对放样点与原始数据指纹，命令与 MSI 的对照值都在那里）。更早的章节是历史决策与验收记录，改相关代码前先读对应小节。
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
   - **路径以仓库相对路径为准**：`drone data/tree_info.json`、`output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson`。原始数据在每台电脑上的位置不同（例如 54BJ862 上在 `D:\WGR\drone original data\WGR17\`），需要时以本机实际位置为准，不要把某台机器的绝对路径当成通用约定。
   - **考试集只评估、不调参**：`validation-gt-exam-*.json` 的结果只能拿来报成绩，**禁止**照着它改阈值或规则；要调参只能用练习集（`validation-gt-150.json`）或大疆树心，调完再用考试集考一次。否则考试集就变成第二份练习题，分数又会虚高（执行单 15.13 C 类）。
   - **写进文档的数字必须注明是哪台机器、哪个文件**（至少写块数，最好写哈希前缀）。`output/` 不进版本库，两台机器的`_baseline` 曾经是两份不同的文件（MSI 1,258 块 / 54BJ862 1,655 块），同名不代表同一份数据。
6. 用 Python 一律用项目虚拟环境 `.venv/Scripts/python.exe`（系统 Python 缺 pyproj / shapely）。

## 环境要点

- **`output/` 目录规范**（2026-11-30 起）：`output/_baseline/` 是冻结基线目录（含冻结测试基线 `FROZEN-BASELINE-wgr17-gaps.geojson`【原名 `wgr17-final-gaps.geojson`】、验证集样本 `validation-sample-150.json`、150 块人工真值 `validation-gt-150.json`【受 git 跟踪，**练习集：已用来调过阈值**】、90 块考试集样本 `validation-sample-exam-90.json` 与其真值 `validation-gt-exam-90.json`【受 git 跟踪，**只评估、不调参**，见执行单 15.13 C1】、当前基线指纹 `baseline-fingerprint.json`【受 git 跟踪，`check_baseline.py` 据它判断本机基线是否最新】、`planting-grid.json`），程序与重新检测都不改它；
  `output/<job>/` 是任务工作目录（结果、高度图、掩膜、`caches/`）；`output/_archive/` 是归档的旧产物（有 README）；以 `_` 或 `.` 开头的目录程序不读。

- Rust 编译产物在**项目根的 `src-tauri\target`**（`desktop/src-tauri/.cargo/config.toml` 指定，`_环境准备.bat` 的 `FG_TARGET` 与之同步）。
- 本机瓦片服务要求会话令牌：桌面端自动处理；浏览器开发模式要把 `tile_server.py` 启动时打印的令牌设成 `VITE_FGD_TOKEN`（见 `desktop/README.md` 第一节）。
- **开发模式（`1. 启动桌面端.bat` / `npm run tauri dev`）默认直接跑仓库源码**（`.venv` + `scripts/*.py`，2026-12-02 起，`config.rs` 的 `PREFER_DEV_SOURCE`），改了 `scripts/` 立刻生效；数据根是仓库根（`output/`）。
  安装包走打包运行时：`2. 构建安装包.bat` 会先用 `build_desktop_runtime.ps1 -CheckStale` 按**内容指纹**核对，源码 / 依赖库有任何变化就自动重打，确保装进去的是最新代码。
- 每完成一次有实质内容的改动，在 `docs/项目讲解/ai-explained/` 生成专业版 + 小白版讲解（dual-explain）。
