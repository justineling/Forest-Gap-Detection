# Forest Gap Detection · 油棕园空地智能检测

> 把一张 5 GB 的无人机正射影像，变成一份「哪里该补种、补多少株、点位在哪」的可交付清单。

![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6)
![Version](https://img.shields.io/badge/version-0.2.0-blue)
![Tests](https://img.shields.io/badge/tests-check__all%2028%20checks-brightgreen)
![Runtime](https://img.shields.io/badge/runtime-Tauri%20v2%20%2B%20Python%203.12-24C8DB)

---

## 这是什么

**Forest Gap Detection** 是一套面向**油棕种植园**（不是普通森林）的 Windows 桌面应用。
它读入无人机拍的正射影像，自动找出「本该有树、实际是空」的地块，把候选地整理成清单，
最后导出可直接导入 ArcGIS / 手簿 / GPS 的补种成果。

一句话概括它的角色：**它不替代你的判断，它把全园上千块候选地按大小和类型摊在你面前，
让你用最短时间做完人工确认。**

## 它解决什么问题

| | 传统做法 | 本项目 |
|---|---|---|
| 找空地 | 人工走园或盯着航拍图逐块画 | 算法自动圈出候选地，附带面积、类型、置信度 |
| 工作量 | 全园上千块，人工勾画要几天 | 机器出候选，人工只做"是/否"确认 |
| 一致性 | 换个人画法就变，无法追溯 | 参数、输入、结果全部落盘，可复现 |
| 交付 | 手画 KML，坐标精度靠猜 | 直接出 Shapefile / KML / CSV + 一页汇总报告 |

**实测基线**（229.2 ha 的示范园区 `WGR17`；**当前冻结基线 v2：`1b256d30e504` / 几何指纹 `d33cc34df5da`**）：

- 全园识别出 **1,253 块 / 8 类**要素；确定需补种 **464 块 / 254,129 m²**，放样点 **3,142** 个；
- 人工真值评估已完成：**150 块练习集**全园无偏准确率 **85.7%**（面积加权 **99.1%**），**90 块考试集**无偏准确率 **80.9%**（真值已受 git 跟踪：`output/_baseline/validation-gt-*.json`）；
- **2026-12-04 四层算法重构（Phase 1~3）已全面落地主线**：新增 Layer 0 混龄自动 CHM 适配与护叶/绿苗恢复、Layer 1 幼树占领半径封缝（WGR15 最大单块从 **60.52 ha 降至 7.88 ha**）、Layer 2 点锚定矢量裁剪（WGR17 估株/实排 **1.30× → 1.02×**，保点 **99.97%**）与 Layer 3 平坦光滑泥水补检，并同步保留旧基线零漂移兼容；
- 历史演进与完整指标对照见 [第四轮审查意见与执行单](docs/项目评审/第四轮审查意见与执行单_20261105.md)（§15.11~§15.16）。

## 核心特性

- **双证据融合**：DSM 冠层高度 + 大疆语义分割 + 绿度判据，三条证据互相校验，不靠单一阈值。
- **种植网格先验**：按实测株距 8.35 m / 行距 7.23 m / 60° 三角形种植反推格点，区分"真空缺"与"林间缝隙"。
- **八类分类**：确定需补种 / 待复核 / 林间缝隙 / 道路 / 水体 / 办公区 / 未开发林 / 非种植区。
- **五步工作流**：导入渲染 → 圈选范围 → 检测 → 复核（撤销 / 框选 / 清单）→ 估算导出。
- **大图可用**：分块 + 多进程（6 workers 全园约 6 分钟），瓦片服务让 5 GB 影像在界面上流畅浏览。
- **可交付**：一次导出整套成果（分类矢量 + 双坐标系 + 放样点 + 一页报告 + 手机离线导航页；件数随数据变化，示范园为 26 件，导出前在窗里逐项列出）。
- **可复现**：同影像 + 同参数 → 结果逐位一致；契约测试锁死算法与外壳的接口。

## 快速开始

### 一、给使用者（不需要懂代码）

1. **安装**：双击 `Forest Gap Detection_0.2.0_x64-setup.exe`（约 103 MB，**已内置完整 Python 3.12 运行时**），一路下一步，无需管理员权限。
2. **首次启动**：点「选择影像文件…」选无人机拍的那张 `.tif`（3~5 GB），等 3~10 秒影像服务就绪。
3. **干活三步**：① 圈选要检测的地块（不想圈就点「跳过，跑整幅」）→ ② 开始检测（**会先让你确认参数**，3~6 分钟）→ ③ 估算株数并导出交付包。

> 检测的并行进程数会**按你的电脑核数自动推荐**；进度条按时间平滑推进。
> 底部状态栏会显示当前影像的加速结构来源（内部金字塔 / 外置 .ovr / 无）。

### 数据存在哪

程序把数据放在**自己旁边**（便携模式），不占 C 盘：

```
<安装目录>\data\
├── settings.json     记住你选的影像路径
├── output\           检测结果（界面靠它画多边形）
└── .tile-cache\      地图瓦片缓存
```

装到 `C://Program Files`（无写权限）时自动回退到 `%LOCALAPPDATA%\fgd\data`。
从旧版本升级会**自动迁移** `settings.json` 与 `output/`（影像本身不搬）。

> 给 ArcGIS / QGIS 用的文件在**导出的交付包**里（`desktop-export/`），
> 不要直接拿 `output/` 下的 `*-gaps.geojson` —— 那是界面用的中间格式
> （结果嵌在 `blocks[].gaps`，没有顶层 `features`，GIS 软件读不了）。

> 选过的路径会记住，下次直接进主界面。
> 完整图文步骤、快捷键、复核技巧见 **[桌面端使用手册](docs/桌面端/桌面端使用手册.md)**。

**构建会产出两个文件，别拿错**：

| 产物 | 体积 | 能独立运行吗 | 给谁 |
|---|---|---|---|
| `bundle/nsis/*-setup.exe`（安装包） | **~103 MB** | ✅ 外壳 + 完整 Python 运行时 | **发给别人用这个** |
| `fgd-desktop.exe`（便携 exe） | ~9 MB | ❌ 只是外壳，需要外部 `py-runtime/` | 仅开发机自测 |

便携 exe 之所以小，是因为完整 Python 运行时（~400 MB，含 numpy/rasterio/scipy/shapely/pyproj/cv2 及其 DLL）
没有打进去；安装包把它一起压缩进去了。**注意**：若源码更新后需要分发新版，请运行 `2. 构建安装包.bat`（会按内容指纹自动重打运行时）。

### 二、给开发者

**环境要求**：Windows 10/11 64 位、Python 3.11+、Node.js 20+、Rust 工具链（MSVC）、
[VS 2022 生成工具](https://visualstudio.microsoft.com/visual-cpp-build-tools/)（勾选「使用 C++ 的桌面开发」）。

> **全新电脑一键构建说明**（无需提前创建 `D:\dev-cache` 或配置环境变量）：
> - **自动安装**：Python 3.12、Node.js 20、Rust 工具链与全部缓存会自动装到 `D:\dev-cache`（无 D 盘时回退 `%LOCALAPPDATA%\dev-cache`），并在 `.venv`、`desktop\node_modules` 与项目根 `src-tauri\target` 完成构建。
> - **需人工提前准备**：**Git** 与 **VS 2022 生成工具**（勾选「使用 C++ 的桌面开发」，需管理员权限、约 2~6 GB；未安装时构建脚本会在阶段 3 前明确阻断并给出下载链接）。
> - **构建期间需联网**：首次构建需联网下载 Python/npm 依赖、PyInstaller、Rust crates 以及 NSIS/WiX 打包工具（部分从 GitHub / crates.io / PyPI 拉取）；最终打出的安装包分发给使用者时内置完整 Python 运行时（仅老系统缺 WebView2 时需在安装期联网补装，Win11 自带）。

```bat
:: ① 一键配齐全套开发/AI 环境（含 PyTorch 与模型权重，约 5-15 分钟）
scripts\一键配置环境.bat

:: ② 开发态启动桌面端（自动拉起 vite + 瓦片服务）
1. 启动桌面端.bat

:: ③ 打安装包（自动按最小构建依赖配齐环境 + PyInstaller 打包 Python 运行时，首次约 15-30 分钟）
2. 构建安装包.bat
```

> 中文会在部分 cmd 窗口显示为方块时，用英文入口 **`3. Build Installer.bat`**（输出全英文）。

## 工作原理

```
正射影像 + DSM + 语义分割 + 种植网格
        │
        ▼
① 分块读取 → ② 分割判据（ExG 分位 + 饱和度）→ ③ 形态学开运算
        │
        ▼
④ 网格先验（60° 三角格点，8.35 / 7.23 m）→ ⑤ 双证据融合（CHM 高度 + 分割类别）
        │
        ▼
⑥ 八类归属（补种 / 待复核 / 缝隙 / 道路 / 水体 / 办公 / 未开发林 / 非种植）
        │
        ▼
⑦ 多边形简化 + 面积闸门 → ⑧ 导出矢量 + 放样点 + 汇总报告
```

**进程模型**：Tauri 外壳（Rust）负责窗口、文件、子进程管理；算法跑在独立的 Python 进程里，
通过 **stdio NDJSON** 与外壳通信（主链路不走 HTTP）；只有瓦片服务走本地 HTTP
（端口从 8765 起，被占用会自动往后挪，前端自动跟随）。

## 技术栈

| 层 | 选型 |
|---|---|
| 桌面外壳 | Tauri v2（Rust）+ NSIS 打包 |
| 前端 | React 18 + TypeScript + Vite 5 + MapLibre GL 4 + Terra Draw + zustand |
| 算法 | Python 3.12 + numpy / rasterio / scipy / shapely / pyproj / OpenCV 5 |
| 通信 | stdio NDJSON（算法主链路）、HTTP（仅瓦片与元数据） |
| 打包 | PyInstaller onedir（Python 运行时）+ Tauri bundle.resources |

## 项目结构

```
├── 1. 启动桌面端.bat        开发态一键启动（自动拉起 vite + 瓦片服务）
├── 2. 构建安装包.bat        一键出安装包（自动打包 Python 运行时）
├── 3. Build Installer.bat   英文版构建入口（cmd 中文乱码时用）
├── 4. 诊断影像服务.bat      影像服务排障（只读，生成诊断报告）
├── _环境准备.bat            内部共享库，被上面几个脚本调用，不直接双击
│
├── desktop/                桌面端工程（Tauri + React）
│   ├── src/                前端：五步工作流 / 复核 / 估算导出
│   ├── src-tauri/          Rust 外壳：sidecar 进程 + 瓦片服务监督
│   └── README.md           ★ 坑清单（77 条）与实测数字，开发前必读
├── scripts/                算法与工具（纯 CLI，可单独运行）
│   ├── process_image.py    整幅检测主入口
│   ├── sidecar.py          桌面端调算法用的 NDJSON 通道
│   ├── tile_server.py      唯一的 HTTP 服务（瓦片）
│   └── check_all.py        全链路一键自检（28 项：类型 / 断言 / 契约 / 回归 / 端到端）
└── docs/                   全部项目资料（索引见 docs/文档索引.md）
```

## 开发与测试

```powershell
# 前端类型检查 + 断言（28 个测试文件）
cd desktop; npx.cmd tsc --noEmit; npm.cmd test

# Rust 单测
cd desktop/src-tauri; cargo test

# 算法契约测试（127 项，改算法后必跑）
.venv\Scripts\python.exe scripts\test_sidecar_contract.py

# 全量自检（28 项，含 Phase 1~3、契约与端到端导出；--fast 跳过契约与 e2e）
.venv\Scripts\python.exe scripts\check_all.py
```

**验收基线**：`tsc --noEmit` 0 错 · `npm test` 28 套件 · `cargo test` · 契约 127/127 · `check_all.py` 28 项全绿。
任何一项掉了都算回归。

## 文档索引

| 想看什么 | 去哪 |
|---|---|
| 全部文档总目录 | [docs/文档索引.md](docs/文档索引.md) |
| 软件怎么用（图文） | [桌面端使用手册](docs/桌面端/桌面端使用手册.md) |
| 实现原理（技术） | [桌面端实现说明](docs/桌面端/桌面端实现说明.html) |
| 算法怎么想出来的 | [算法说明与演进史](docs/算法与实测/算法说明与演进史.html) |
| 需要准备哪些文件 | [输入输出文件清单](docs/数据与交付/输入输出文件清单.html) |
| 当前缺陷与优先级 | [算法缺陷看板](docs/项目评审/算法缺陷与桌面端协同看板.html) |
| 接手开发（执行单） | [第四轮审查意见与执行单](docs/项目评审/第四轮审查意见与执行单_20261105.md) |
| 开发坑清单（77 条） | [desktop/README.md](desktop/README.md) |

> 所有 HTML 文档都是单文件自包含（图片内联），双击即可看，且都提供「专业版 + 小白版」两份。

## 已知限制

- **无 CHM 时纯光学易混淆**：关闭或缺少 DSM 高度图时高草与幼龄油棕仍较难分离；启用 CHM + Layer 0 自动混龄后已可自动区分（但幼苗太小且高度接近地面杂草的边缘地带仍建议复核）。
- **低规则度幼龄新垦区待复核多**：全局格网局部相干度中位 `< 0.15` 的混龄区会保守标为「不确定」交人工核对。
- **「待复核」地块不能盲跳过**：建议在工作区复核清单中按从大到小逐块确认。
- **Windows 专属**：NSIS 打包与路径处理按 Windows 设计，未适配 macOS/Linux。

## 维护

单人项目，由 [@justineling](https://github.com/justineling) 维护；许可声明见根目录 [`LICENSE`](LICENSE) 与 [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md)。
问题反馈请附带桌面端「导出诊断包」生成的 `.zip` 或 `%LOCALAPPDATA%\fgd\logs\app.log`。
