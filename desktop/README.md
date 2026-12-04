# Forest Gap Detection · 桌面端原型（前端）

Tauri v2 桌面端的**前端部分**，同时可脱离 Tauri 直接用浏览器调试。
按 5 步工作流实现：导入渲染 → 圈选 Target Block → 分类渲染与过滤 → 增删多边形 → 估算与导出。

决策依据见 `docs/01-需求与架构/桌面端交互需求与实现映射.md`（v0.4）。

---


## 零、三分钟上手（给第一次用的人）

**第 1 步 · 安装**
双击 `Forest Gap Detection_0.1.0_x64-setup.exe`，一路下一步。
（装到哪都行，默认装在当前用户目录，不需要管理员权限。）

**第 2 步 · 第一次启动会看到「开始使用」卡片**

| 卡片上的步骤 | 你要做的事 |
|---|---|
| ① 选择正射影像（必填） | 点「选择影像文件…」→ 选无人机拍的那张大图（`.tif`，3~5 GB） |
| ② 选择检测结果（可选） | 有之前跑出来的 `.geojson` 就选，没有就跳过 |
| 点「开始使用 →」 | 软件会启动影像服务，首次约 3~10 秒 |

> 选过的路径会记住，下次启动直接进主界面，不用再选。
> 想换数据 → 点右上角「数据」。

**第 3 步 · 干活（三步）**

1. **① 圈选 Target Block** —— 在地图上框出要检测的那块地（不圈就是整幅）
2. **② 开始检测** —— 等 3~6 分钟（圈选后通常 2~3 分钟），结果自动显示
3. **⚡ 估算可种植数量 → 导出交付包** —— 得到株数与可导入 ArcGIS / GPS 的成果

**遇到问题看哪里**

| 现象 | 怎么办 |
|---|---|
| 地图是空的、写着「影像未连接」 | 点右上角「数据」重新选影像；或等几秒（首次要建索引） |
| 启动后窗口一闪就没了 | 看 `%LOCALAPPDATA%\fgd\logs\app.log`（release 版没有控制台） |
| 检测按钮点了没反应 | 需要先在桌面应用里运行；纯浏览器打开不能跑检测 |
| 数字看起来不对 | 先确认选的是**交付版**结果 `wgr17-final-gaps.geojson`（不是 `-elev-` 中间版） |


## 一、怎么跑起来

```bash
# ① 启动本地瓦片 / 辅助服务（零新依赖：标准库 + rasterio）
#    首次建议加 --build-overviews（一次性建金字塔）
#    单独启动时它会生成一个会话令牌，打印在启动横幅的「会话令牌」一行
.venv/Scripts/python.exe scripts/tile_server.py --build-overviews

# ② 启动前端（另开一个终端），把上面那 32 位令牌交给前端
cd desktop
npm install                                   # 首次
VITE_FGD_TOKEN=<启动横幅里的令牌> npm run dev   # → http://localhost:5173
# PowerShell：$env:VITE_FGD_TOKEN='<令牌>'; npm run dev
```

浏览器打开 `http://localhost:5173` 即可。

> **为什么要令牌**（执行单 13.2，2026-11-29）：瓦片服务只听 127.0.0.1，但浏览器里打开的**任何网页**
> 都能向它发请求。现在服务对每个请求校验请求头 `X-FGD-Token`，不带或不对一律 401；
> 只有桌面端自己的来源（`http://tauri.localhost`、`tauri://localhost`、开发用的 `http://localhost:5173`，以及 5173 被占时启动脚本换用的 `http://localhost:5174`~`5199`）拿得到 CORS 放行。
> 桌面应用里令牌由 Rust 外壳每次启动生成、经环境变量交给服务，**不需要手动处理**。
> 没有"关闭鉴权"的开关。用 curl 调试时：`curl -H "X-FGD-Token: <令牌>" http://127.0.0.1:8765/meta`。

**跑成桌面应用**（Tauri v2 外壳已就绪）

```bash
cd desktop
npm run tauri:dev      # 起窗口，自动拉起 vite（8765 的服务已在跑则复用）
npm run tauri:build    # 出 msi / nsis 安装包（首次编译 5~15 分钟）
```

外壳会：① 起窗口加载前端；② 若 8765 未监听则用仓库 `.venv` 拉起
`scripts/tile_server.py`（可用 `FGD_PYTHON` 覆盖解释器）；③ 退出时 kill 子进程。
**刻意不引入 `tauri-plugin-shell`** —— 标准库 `std::process` 就够，少一层权限配置。
细节见 `src-tauri/src/lib.rs` 顶部注释与交接简报 §16。

### 一键脚本（推荐，双击即用）

| 脚本（**在项目根目录**） | 给谁用 | 做什么 |
|---|---|---|
| `..\1. 启动桌面端.bat` | **开发** | 检查环境 → 缺什么自动装（调 `scripts/一键配置环境.bat`）→ 挑端口 → `tauri dev` |
| `..\2. 构建安装包.bat` | **发布** | 检查环境 → `npm run build` → `tauri build` → 报告产物并自动弹安装程序 |
| `..\3. Build Installer.bat` | **发布（英文）** | 同「2. 构建安装包.bat」，用于 cmd 控制台中文乱码的环境 |
| `..\_环境准备.bat` | 上面两个的**共享模块** | 阶段提示 / 心跳 / 端口探测 / 旧产物归档 / 搬家自愈 |

> 四个脚本放在**项目根目录**（与 `drone data/`、`output/` 同级），不是 `desktop/` 下 ——
> 因为要检查影像与结果文件，放根目录路径更直观。脚本内部用 `pushd "%~dp0desktop"`
> 进前端工程跑 npm，跑完 `popd`。

**编译产物固定在项目根的 `src-tauri\target\`**（与本机其它 Tauri 项目的布局一致），安装包在
`src-tauri\target\release\bundle\nsis\`。位置由 `desktop\src-tauri\.cargo\config.toml` 的
`build.target-dir` 决定，`cargo test`、`tauri dev`、`tauri build`、`check_all.py` 都读它；
`_环境准备.bat` 的 `FG_TARGET` 必须与它一致。

> **为什么不是 `desktop\src-tauri\target`**（2026-11-29）：本机 `D:\学习目标_笔记` 下**已有目录**全部带
> Windows"只读"属性（新建的目录不带）。`autocfg`（`indexmap` 等的构建脚本）会检查 `OUT_DIR` 的只读位，
> 报 `output path is not a writable directory`，依赖一重编就整体失败。换到一个新建目录即可，与中文路径无关。
> 旧的 `desktop\src-tauri\target`（约 4.5 GB）已不再使用，可以手动删除。

> 脚本会在编译前**临时清空当前进程的 `CARGO_TARGET_DIR`**（只影响这一次运行，
> 不动系统环境变量），否则 cargo 会把产物甩到那个变量指向的目录去。
> 想恢复"用外部 target"（多项目共用编译缓存）：设 `FGD_USE_EXTERNAL_TARGET=1` 再跑脚本。

四个脚本都遵循同一套约定（与同作者的 KIRA Manager 脚本一致）：

- **自动下载环境**：`.venv` / `node_modules` / `cargo` 缺任一项 → 自动调项目自带的环境向导
- **心跳**：长任务（npm install / Rust 编译 / 链接）每 ~10 秒打一行"已用 X 分 Y 秒"，
  避免用户以为卡死。心跳是**独立进程 + 哨兵文件**，不用 taskkill（不会误杀别的窗口），
  且**自限时**（默认 90 分钟，主脚本异常退出也不会留孤儿）
- **端口兜底**：5173 被占 → 自动换 5174~5199，并生成**临时 tauri 配置**覆盖
  `devUrl` 与 `beforeDevCommand`（因为 `vite.config` 的 `strictPort=true` 会直接失败，
  而 `tauri.conf.json` 的 devUrl 写死 5173 —— 必须两边同时改）；8765 被占 → **自动换 8766~8776**
  （前端跟随实际端口，见坑 48）。⚠️ 瓦片服务的 CORS 白名单（`tile_server.py` 的 `DEV_ORIGIN_PORTS`）
  必须覆盖同一个 5173~5199 范围：2026-12-05 白名单只写了 5173，换到 5174 的开发窗口所有请求被预检拦下，
  第 ① 步卡在"正在加载影像"
- **旧产物归档**：构建前把上次的安装包挪到 `bundle/_stale/`，构建后查找**只可能**命中本次产物。
  零命中就如实说"本次未产出"，**绝不弹上一次的旧包**
- **搬家自愈**：编译缓存里记的是绝对路径，项目移动后自动清理（**仅限项目根的 `src-tauri/target`**，
  `CARGO_TARGET_DIR` 指向项目外时跳过 —— 那是多项目共用目录，删了会伤到别人）

> ⚠️ 四个 `.bat` 必须存成 **UTF-8 无 BOM + CRLF 行尾**。
> 用 LF 行尾时 cmd 会把中文路径拆断（实测报 `'D://...//2.' is not recognized`）。

> ⚠️ **`--build-overviews` 会就地修改源影像**（对本 BigTIFF 是**写入文件内部**，
> 不是 `.ovr` 边车）：实测 **3.48 GB → 4.66 GB（+1.19 GB）**，耗时 174 s。
> 换来的是瓦片从 **104 s → 0.7 s**（z=13）、**35 s → 0.6 s**（z=15）。
> 这与架构文档 STEP 01「TIF 建金字塔」是同一件事，ArcGIS/QGIS 打开大图时也会做。
> **回退方式**：需要 GDAL CLI 的 `gdaladdo -clean <file>`（本机 venv 内没有 gdaladdo/rio
> 的清理命令），最稳的是重新拷一份原始影像。**执行前请确认你有原图副本。**

> **不启后端也能用**：前端会自动退回内置样例数据
> （`public/sample-gaps.geojson`，从真实结果按类别分层抽样 280 个要素），
> 地图上只是没有影像底图，多边形查看 / 编辑 / 估算 / 导出全部可用。

---

## 二、5 步需求 → 实现位置对照

| 需求 | 状态 | 实现位置 |
|---|---|---|
| ① 导入文件并渲染地图 | ✅ 已跑通 | `scripts/tile_server.py`（`/meta` + `/tiles/{z}/{x}/{y}.png`）· `src/components/MapCanvas.tsx` |
| ② 圈选 Target Block，只检测圈内 | ✅ **前后端都已就绪** | 前端：工具栏「① 圈选 Target Block」→ `store.setRoi` · 算法侧：`process_image.py --roi`（两层裁剪；A/B 瓦片 -77%、耗时 -62%、面积差 -0.39%） |
| ③ 按 class 渲染 + 勾选过滤 | ✅ 已跑通（有回归测试） | `src/lib/classes.ts`（8 类 + 人工新增，配色与 `export_arcgis.py` 一致）· `src/components/LeftPanel.tsx` |
| ④ add / delete / edit polygon | ✅ 已跑通（有回归测试） | Terra Draw（`MapCanvas.tsx` 的绘制/选择模式）+ `store` 的 `addGap` / `deleteGap` / `updateGapGeometry` / `setGapClass` |
| ⑤ 估算可种植数量 + 导出 | ✅ 已跑通 | 估算：`src/lib/estimate.ts`（已对齐算法锚点，与 Python 差 0.00%）· 点位：`GET /planting-points`（Python/UTM 权威结算，右面板一键下载 GeoJSON/CSV）· 交付包：`POST /export` |

### 本机服务的安全边界（执行单 13.2 · P0-2，2026-11-29）

| 层 | 行为 | 代码 |
|---|---|---|
| 会话令牌 | 外壳每次启动生成 128 位令牌（`getrandom`），经环境变量 `FGD_TOKEN` 交给服务、经 `backend_token` 命令交给前端；前端所有请求与 MapLibre 瓦片带 `X-FGD-Token`。**令牌不进 URL、不进日志** | `tile_server.rs::session_tokens`、`api/backend.ts`、`MapCanvas.tsx` |
| 管理令牌 | 只留在外壳（`FGD_ADMIN_TOKEN`）：`/switch-source`（换影像）、`/allow-root`（登记对话框选的导出目录）只有外壳能调 | `tile_server.rs::http_post_switch_source / http_post_allow_root` |
| Host / CORS | Host 只认本机；CORS 白名单；POST 必须 `application/json`（否则 415） | `tile_server.py::_guard / _cors` |
| /gaps | 不是 JSON 的文件 → 422，不回传字节 | `TileServer.gaps_json` |
| 导出目录 | `outdir` 规范化后必须在允许根内（数据根、工作目录、`FGD_ALLOWED_ROOTS`、外壳登记的目录），否则 403 | `path_allowed`、`allow_export_dir` 命令 |

验收：`scripts/test_tile_security.py`（23 项，进 `check_all.py` 第 12h 层）。

✅ **2026-12-02 起，`npm run tauri dev`（含 `1. 启动桌面端.bat`）默认直接跑仓库源码**（`.venv` + `scripts/*.py`），
改了 `tile_server.py` / `process_image.py` 立刻生效，不再需要设 `FGD_BACKEND` 或重新打包运行时。
以前开发态也是"打包运行时优先"，会悄悄跑 `target/debug/py-runtime/desktop_entry.exe` 里上一次打包的旧代码。
开关在 `desktop/src-tauri/src/config.rs` 的 `PREFER_DEV_SOURCE`（= `cfg!(debug_assertions)`）。
想在开发态专门测打包运行时：设 `FGD_BACKEND=<仓库>\desktop\runtime\desktop_entry\desktop_entry.exe`。
新前端配旧运行时时，`/meta` 里没有 `"auth": "token-v1"`，外壳会认出来（`tile_diagnose` 的 `auth_ok=false`），
启动日志直接提示"运行时版本过旧，请重建"，而不是只报 Failed to fetch。

🧪 **验证集（练习集 / 考试集）只在开发构建出现**（2026-12-02）：右侧"验证集"页签、练习集自动抽样、"载入考试集样本…"
只在 `npm run tauri dev` / `npm run dev`（Vite `DEV=true`）里显示；`2. 构建安装包.bat` 打出的安装包里隐藏。
判据在 `src/lib/validation.ts::isValidationEnabled`。导出标注与载入考试集的对话框默认打开数据根下的 `output\_baseline\`。

### 打包分发：Python 运行时（`scripts/build_desktop_runtime.ps1`）

桌面端要拉起**两个** Python 进程（tile_server 常驻 + sidecar 按需）。
如果各打一个 `--onedir`，rasterio/numpy/scipy/shapely/pyproj 的动态库会被复制
两遍（~350 MB → ~700 MB）。所以做了**单入口**：

```
desktop_entry.exe --run-tile-server [...]   # 转发给 tile_server
desktop_entry.exe [sidecar 参数...]         # 默认走 sidecar
desktop_entry.exe --self-test               # 冻结态自检（JSON 输出）
```

打包结果：`desktop/runtime/desktop_entry/`（**179 MB**），
`tauri.conf.json` 把它映射成 `py-runtime/desktop_entry/`。

```bat
:: 一条命令：装 PyInstaller（如需）→ 打包 → 可选冒烟
powershell -ExecutionPolicy Bypass -File scripts\build_desktop_runtime.ps1 -Smoke
```

**四条打包红线**

1. **`multiprocessing.freeze_support()` 必须是 `__main__` 的第一行**。
   打包后进程池的子进程是「重新执行同一个 exe」并带 `--multiprocessing-fork`；
   若先跑 argparse，这个参数会被当未知参数拦掉 → `--workers > 1` 直接崩。
2. **`--collect-all rasterio / pyproj / shapely`**：这些包的 Cython `.pyd` 与数据
   文件（`proj.db` / `gdal_data`）静态分析抓不全，漏了就是运行期
   `ModuleNotFoundError` / `Cannot find proj.db`。
3. **`PROJ_DATA` 必须指向 rasterio 的 `proj_data`，不是 pyproj 的**
   （见坑 20）。冻结态还要自己定位（`sys._MEIPASS`），因为这两个库只认环境变量。
4. **打包态的工作目录必须可写**：装到 `Program Files` 时安装目录只读，
   写 `output/` 与瓦片缓存会失败。数据根按
   `FGD_DATA_ROOT` → `resources/data` → `%LOCALAPPDATA%\fgd\data`（自动创建）
   → 主程序同级 的顺序解析。

**Rust 侧双模寻址**（2026-12-02 起按构建类型分：开发构建源码优先，发布构建打包优先）：

| 顺序 | 开发构建（`tauri dev`，debug） | 发布构建（`tauri build`，安装包） |
|---|---|---|
| 1 | `FGD_BACKEND` 环境变量（排障时强制指定） | 同左 |
| 2 | 仓库 `.venv/Scripts/python.exe` + `scripts/*.py`（**最新源码**） | `resources/py-runtime/desktop_entry.exe`（安装包） |
| 3 | 打包运行时（`.venv` 不存在时兜底） | 主程序同级 `py-runtime/desktop_entry.exe`（免安装 zip） |
| 4 | — | 仓库 `.venv`（兜底） |

⚠️ 后端形态同时决定**数据根**（`lib.rs` 的 `data_base`）：源码后端 = 仓库根（`drone data/`、`output/`），
打包后端 = `bundled_data_root`（安装目录旁的 `data/` 或 `%LOCALAPPDATA%\fgd\data`）。
所以 12-02 之后开发模式的任务在仓库 `output/` 下；以前开发模式的数据在 `src-tauri\target\debug\data\`（编译产物目录，`cargo clean` 会一并删掉）。

打包态还会把 params 里的**相对路径**（`drone data/...`、`output/chm.tif`）
补成数据根下的绝对路径 —— 打包版没有"仓库根"这回事。

**冻结态实测（脱离 .venv 直接调 exe）**

| 项 | 结果 |
|---|---|
| `--self-test` | ✅ `proj_ok: true` · `gdal_driver_ok: true` · exit 0 |
| 瓦片服务 `/meta` | ✅ 47130×44686 · EPSG:4326 · 0.033 m/px · 金字塔=True |
| 单张瓦片 | ✅ z=15 61 KB / 598 ms · z=17 150 KB / 538 ms（真实影像，非空白） |
| 多进程 + ROI 检测 | ✅ `workers=2` + `limit 4`，ROI 528→121→4，**exit 0，30.9 秒**，输出 227 KB |

**端到端实测（装成安装包 → 启动 → 加载影像）**

安装包 `Forest Gap Detection_0.1.0_x64-setup.exe` = **67.66 MiB**
（179 MB 运行时经 NSIS 压缩），静默装到 `%LOCALAPPDATA%\Forest Gap Detection`：

| 检查 | 结果 |
|---|---|
| 安装包内容 | ✅ 1,447 个 `py-runtime` 文件 · `desktop_entry.exe` / `proj.db`×2 / `gdal_data` 162 项 |
| 安装后自检 | ✅ `frozen: true` · `proj_ok` · `gdal_driver_ok` · exit 0 |
| 启动桌面端 | ✅ 日志：`瓦片服务后端：打包运行时 ...\py-runtime\desktop_entry\desktop_entry.exe` |
| 瓦片服务 | ✅ `/meta` → `ok=True` · 47130×44686 · EPSG:4326 · 0.033 m/px |
| 进程 | ✅ `fgd-desktop.exe` + `desktop_entry.exe` 并存 |

> **排障入口**：release 版没有控制台，所有关键信息写在
> `%LOCALAPPDATA%\fgd\logs\app.log`（后端形态与绝对路径、瓦片服务是否起来、数据根）。

### 导入范围 · 导出交付包 · 一页报告（2026-10-18）

**导入范围**（工具栏「导入范围」）：选 `.kml` / `.geojson` → 解析 → 地图自动
`fitBounds` 到该区块。解析走 `lib/roiImport.ts` 纯函数（28 项断言）。

- **三维坐标会被剥掉**：大疆智图 / Google Earth / 奥维 导出的 KML 是
  `111.205,1.179,0`（lon,lat,alt）。第 3 维混进 geometry 会让面积与 Terra Draw 全错。
- **多多边形取最大**：一个 KML 里常同时有"目标区块 + 图例框"，合并会虚增范围。
- KMZ（压缩包）会明确提示"请先解压"，UTM 米坐标会提示"请先转经纬度"。

**导出交付包**（工具栏「导出交付包」）：

```
POST /export { gaps(编辑后), outdir, clearance_m, planting_grid, audit, image, roi }
  → gaps-all-wgs84.geojson / gaps-all-utm49n.geojson
  → gaps-all-{wgs84,utm49n}-shp.zip
  → by-class/gaps-{类}-utm49n-shp.zip（8 类）
  → gaps-all.kml
  → planting-points-{wgs84,utm49n}.geojson / -shp.zip / .kml / .csv
  → gaps-edited.csv
  → 补种勘察一页报告.html
```

实测（真实数据）：**1,726 要素 → 21 个文件 + 3,691 个放样点**。

输出目录用系统文件夹对话框选（浏览器模式下可手填），存 localStorage。
导出完成后有「📂 打开文件夹」。

**一页报告**（`scripts/report_summary.py`）：五章 —— 参数卡片 / 三档口径
（内联 SVG 堆叠条 + 逐档条形）/ 苗木估算对比 / 人工复核留痕 / Top 20 明细。
**单文件自包含**（内联 CSS + 手写 SVG，零外部依赖），`@media print` 按 A4 排版，
`Ctrl+P` 直接出 PDF。**浅色主题**：给主管签字的东西要省墨、可黑白打印。

### 复核三件套：撤销/重做 · 框选批量 · 复核清单（2026-10-18）

```
① 框选多选（拖矩形）或 Shift/Ctrl + 点击
     ↓ 只命中当前勾选可见的类别（防盲删）
② 地图底部批量栏：已选 3 块 · 合计 553 m² → 改判 / 删除
     ↓ 一次操作 = 一步撤销
③ Ctrl+Z 整批恢复；Ctrl+Y 重做
```

**右面板「复核」标签**：全部 / 待复核(465) / 已改过 / 人工新增 + 最小面积过滤，
**按面积降序** —— 前 30 个大斑块通常占 80% 的争议面积。点一行会自动打开该类别、
选中并飞过去（「不确定」默认隐藏，不打开就飞过去也看不见）。

**撤销栈**：40 步，快照是 `gaps.slice()`（要素对象不可变，结构共享，约 14 KB/步）。
改「并行进程数」这类参数不进历史；载入新结果会清空历史（换基线了）。

| 操作 | 快捷键 |
|---|---|
| 撤销 | `Ctrl+Z` |
| 重做 | `Ctrl+Y` / `Ctrl+Shift+Z` |
| 删除选中（可多选） | `Delete` / `Backspace` |
| 退出当前模式 / 取消选择 | `Esc` |
| 加选 / 减选 | `Shift` / `Ctrl` + 点击 |

> 焦点在输入框（`INPUT` / `TEXTAREA` / `SELECT` / contenteditable）时，
> 以上快捷键**全部让位** —— 否则在搜索框按 Ctrl+Z 会把多边形撤销掉。

### 结果文件发现：不写死文件名（2026-10-19）

**曾经的问题**：用户跑完检测，界面显示"没有空地"，但产物里躺着 1,762 块。

三方路径互不相认：

| 环节 | 它认为结果在哪 |
|---|---|
| sidecar 写 | `output/{job}-gaps.geojson`，job=`wgr17-desktop` |
| Rust `resolve_gaps` | 只认 `wgr17-final-gaps.geojson` / `wgr17-elev-gaps.geojson` |
| tile_server `GAPS_CANDIDATES` | 同样写死，且基于 `ROOT=Path(__file__).parent.parent`；打包态 ROOT 指向 `py-runtime/desktop_entry/`，那里没有 output/ |

现在两边都改成 **"扫目录里名字含 gaps 的 .geojson，按 mtime 取最新"**：

- Rust：`scan_gaps(dir)` → `resolve_gaps_in(data_base)`，看 `output/` 与数据根本身
- tile_server：`discover_gaps(source)` 按优先级去重 ——
  ① 影像同目录 ② 影像目录/output ③ ROOT/output（开发态）④ **cwd/output（打包态）**

**懒发现**：`gaps_json()` / `current_gaps()` 每次请求都重新确认"当前文件是否仍是最新"，
缓存按 `(path, mtime_ns, size)` 失效 —— 检测完**不用重启服务**也能看到新结果。

### 顶部工具栏：五步工作流（2026-10-19）

**改之前**：14 个平铺按钮 —— 影像状态 / 载入结果 / 数据 / 撤销 / 重做 /
圈选 / 导入范围 / 清除 / 框选 / 开始检测 / 参数 / 新增空地 / 估算 / 导出。
每个单独看都合理，堆在一起就是"我不知道先点哪个"。

**改之后**：`品牌 + 五步进度条 + 4 个图标`。

| 原来 | 现在 |
|---|---|
| ① 圈选 / 导入范围 / 清除 | 第 2 步的次按钮（手绘范围 / 导入 KML） |
| ② 开始检测 / ⚙ 参数 | 第 3 步主按钮；参数进「更多」 |
| 框选多选 / 新增空地 | 第 4 步次按钮；补画进「更多」 |
| 估算 / 导出 | 第 5 步；估算进「更多」 |
| 数据 / 载入结果 | 第 1 步；重载进「更多」 |
| 撤销 / 重做 | **留在 header**（随时要用，藏起来会让人不敢改） |

三个核心文件：

- `lib/workflow.ts` —— 状态机纯函数：`computeSteps()` 算五步状态，
  `nextAction()` 给"此刻唯一的下一步"。**可单测**（按钮顺序错乱是商用软件里
  最难被人发现的一类 bug）。
- `components/StepRail.tsx` —— 顶部进度条。done 可点（回看），active 高亮，
  todo 禁用。**不做成 5 个按钮**：否则用户会以为随时能点，点了没反应。
- `components/NextStepCard.tsx` —— 右下角卡片。始终只有 1 个主动作 +
  最多 2 个次动作；走完自动换内容；可折叠成胶囊；有选中项时上移让开批量栏。

### CHM 高度阈值：三档林龄预设（2026-10-18）

缺陷台账 P1-3 说 CHM 阈值「对树龄与 DSM 平滑度高度敏感」——`5.2 / 1.2 m`
只在单一成熟园区、用 5 个真值点标定过。自动标定（GMM 双峰）需要标注验证集，
而当前标注样本为 **0**，所以先给现场一个可调的旋钮。

| 档位 | 救援线 | 否决线 | 对应真树高 | 说明 |
|---|---|---|---|---|
| **成熟林**（默认） | 5.2 m | 1.2 m | 8~15 m | Stage 14 基线，对应 702 块 / 309,143 m² |
| 中龄林 | 3.5 m | 0.8 m | 5~8 m | 约 4~7 年生 |
| 幼龄林 | 2.2 m | 0.5 m | 2.5~4.5 m | 约 2~4 年生，⚠️ 与高草高度接近 |

数值已按「大疆 DSM 平滑导致树高低估约 40%」折算成 CHM 读数。

**互锁**：`0.2 ≤ veto ≤ core − 0.5`，前端（`lib/chm.ts`）与 Rust 预检各拦一道。
⚠️ 改阈值会改变瓦片缓存的**参数指纹** → 旧瓦片不再命中 → 需要重跑（全量约 6 分钟）。

### 检测面板：预检 → 参数 → 进度（2026-10-18）

```
点「② 开始检测」
   ↓ preflight_detect(params)          ← Rust：文件 / 掩膜 / 输出目录 / 参数
   ├─ 全绿 ──────────────────────────→ 直接开跑（不打扰）
   └─ 有 warn / error ─→ 预检卡片 ─→「仍然开始」/「去选择数据」
   ↓ run_detect(resolved)
   工具栏下方进度带：检测中 24% · 128/528 块 · 已用 1:25 · 剩余 4:24 · 已发现 312 块
   ↓ result
   进度带变成「✓ 检测完成 · 1,443 块 · 383,426 m² · 用时 5:50」，结果自动载入
```

**为什么要预检**：`chm_path` / `segment_path` 缺失时 sidecar **不报错**，
只回一条 `W1004` 就照常跑完 —— 结果是"纯 RGB"版本。用户 350 秒后拿到一份
看着正常、语义全错的数据，这是最坏的一种失败。

| 预检项 | 缺失后果 | 级别 |
|---|---|---|
| 正射影像 | 无法检测 | error |
| CHM | 退化成纯 RGB，水体/低矮植被大量误判 | warn |
| 语义分割 | 水塘识别率 98% → 8% | warn |
| 森林掩膜 | 未开发林算成可补种，**放样点多 221 个** | warn |
| 输出目录 | 白跑 350 秒才发现写不进去 | error |
| workers / 密度 | sidecar 报 E1002 | error |

森林掩膜按 `output/forest-mask*.geojson` 前缀**自动发现**（文件名随实验变过），
并写回 `resolved.forest_mask_path`。输出目录会**真写一个探针文件再删掉**
（建得出来 ≠ 写不进去）。

**参数**（齿轮按钮）：并行进程数 1/2/4/6 · 目标密度 120/150/180 ·
只跑圈选范围。存 localStorage，改 workers 不会让瓦片缓存失效。

**浏览器预览**：`?detect=1` 看进度条、`?pf=1` 看预检卡片（截图 / 回归用）。

### 检测链路：Tauri ↔ sidecar（stdio NDJSON）

```
点「② 开始检测」
   ↓ invoke('run_detect', { params })     ← params 严格对齐 sidecar 参数表
Rust: spawn python sidecar.py --params-json <json>
   ├─ 线程 A：stdout → 逐行 JSON → emit('sidecar-event') → 前端日志/进度
   └─ 线程 B：stderr → emit('sidecar-log')   → 前端状态栏
   ↓ 收到 event=result
前端: fetch('/gaps') → mergeManualEdits() → 替换要素（重放人工编辑）
```

**三条硬约束（都是会"卡死/白屏/静默错数"的）**

1. **必须两个线程分别读 stdout 与 stderr**。Windows 匿名管道缓冲区只有 ~64 KB，
   只读 stdout 时 stderr 会被每个瓦片的日志填满 → Python 的 `log()` 阻塞在 write
   上 → 整个 sidecar 永久卡死。症状是"进度停在 30%、CPU 归零、没有任何报错"。
2. **参数名必须严格对齐**：`chm_path` / `segment_path` / `target_density_per_ha`
   （不是 `chm` / `segment` / `target_density`）。写错不会报错，只会回一条
   `W1001 未知字段已忽略` 然后**照常跑完** —— 结果退化成"纯 RGB + 默认密度"。
3. **`limit` 必须在 `roi` 之后应用**（先圈定范围再截断试跑数量）。
   顺序反了时 `--limit 3 --roi 中部` 会得到 0 个瓦片并报 E3001。

**ROI 传递**：前端画的多边形以 `roi_geojson` 传进来，Rust 落成临时 `.geojson`
再作为 `roi` 路径给 sidecar（sidecar 的 `roi` 只接受文件路径）。

**取消**：`cancel_detect` 直接 kill 子进程；窗口关闭时也会清（否则关窗后
后台还在跑 350 秒的批处理）。

**浏览器模式（Headless Chrome）**：`isTauri()` 判断 `'__TAURI_INTERNALS__' in window`，
浏览器下 `runDetect` 返回"请用桌面应用打开"的提示而**不碰任何 Tauri API**；
`@tauri-apps/api` 用动态 `import()`，所以浏览器产物里不会多出运行时依赖
（构建后能看到 `core-*.js` 0.2 kB / `event-*.js` 1.1 kB 两个独立分包）。

### 编辑后重跑的合并策略（`lib/mergeEdits.ts`）

算法重跑后 `gap_id` 全部重编。直接替换会让**用户上一轮删掉的误报复活、
改判的类别被算法改回去**。所以重跑要能把人工操作「重放」到新结果上。

| 模式 | 行为 |
|---|---|
| `keep_manual`（默认） | 保留全部人工新增；重放删除与改判 |
| `overwrite` | 完全回到算法结果，丢弃全部人工痕迹 |

匹配判据（**不算真正的多边形 IoU**，前端零依赖）：

1. **质心落入**：新要素质心落在旧多边形内 → 同一对象（强判据）
2. **外接框 IoU > 0.5 且面积比 ∈ [0.5, 2]** → 兜底（弱判据，会写 warning）

重放改判时保留 `original_class` / `edited` / `edited_by`，并新增
`replayed_from`（指向旧 `gap_id`）以便事后核对"这次重放是不是猜错了"。

删除快照存在 store 的 `deletedFeatures`（**存几何不存 id** —— 重跑后 id 全变了，
只能靠几何认）。

### 多进程跑批（`--workers`，2026-10-17）

```bash
# 全量重算，4~6 个进程（8 核机器推荐 4；本机实测见下表）
.venv/Scripts/python.exe scripts/process_image.py \
  --input "drone data/WGR17/WGR17.tif" --chm output/wgr17/wgr17-chm.tif \
  --segment "drone data/WGR17/segment.tif" --workers 4 --force

# 桌面端 / sidecar 调用时传 workers 参数（契约参数，不进指纹）
# 只跑圈选范围时 ROI 已经能省 60%+，两者叠加效果最好
```

**实测（本机 8 核）**

| 场景 | workers | 耗时 | 加速比 | 逐位一致 |
|---|---|---|---|---|
| ROI 121 瓦片 | 1（串行） | **462 s** | 1.00× | 基准 |
| ROI 121 瓦片 | 4 | **195 s** | **2.37×** | ✅ 639 要素全等 |
| 全量 528 瓦片 | 1（历史基线） | 1,048 s | 1.00× | 基准 |
| 全量 528 瓦片 | 6 | **350 s** | **3.00×** | 见下注 |

**逐位一致性验证**：ROI 那组 639 个要素的几何 + 属性（排除 `generated_at`）
与 13 个 `summary` 字段**全部完全相等**。

> ℹ️ **建金字塔后网格从 8.45/7.32 变成 8.35/7.23 —— 这是变准了，不是变差了。**
> 中间影像被建过金字塔（3.48 → 4.66 GB），`order_tiles_by_validity` 用 overview
> 判定有效性，降采样方式一变，边界瓦片的"有效/空白"判定会翻转 → 采样瓦片不同。
> 而 **8.35 m × 7.23 m 恰好是早期用「频域自相关」与「树心 NND 峰值」两套独立方法
> 互证出来的真实物理株行距**（MEMORY.md §3）—— 没建金字塔时全分辨率跨步近邻抽样
> 有混叠噪声，才把网格略微撑大到 8.45/7.32；建完后 `survey_grid` 收敛到了真值。
> 所以这是**影像文件层面的改善**，与 workers 无关；同一影像文件下 workers=1/4
> 已实测逐位一致。跨影像版本的对比仍需重新立基线。

**四条护栏（缺一条就会"提速了但数字变了"或"反而更慢"）**

1. **按 `tile_idx` 排序后再累加** —— 并发完成顺序是随机的，而串行版是按 tiles
   顺序累加 `all_features` / `class_totals` / `area_total`。不排序 → 浮点加法顺序变化
   → 末位抖动 → 破坏"逐位可复现"红线。做法：worker 返回 `(idx, ...)`，
   主进程 `results.sort(key=idx)` 后再累加。
2. **子进程只开一次大文件句柄** —— Windows 用 spawn，`DatasetReader` 不可 pickle。
   若每瓦片都 `rasterio.open` 一次正射影像 + CHM + segment，528 瓦片就是 1,500+ 次
   4.6 GB 文件的头部解析，提速全被吃掉。做法：`ProcessPoolExecutor(initializer=...)`。
3. **锁死底层线程数** —— numpy/scipy/GDAL 默认各自多线程；6 worker × 每进程 8~16 线程
   = 上百线程抢 CPU 与磁盘锁，实测会比单进程还慢。做法：initializer 里设
   `OMP/MKL/OPENBLAS/NUMEXPR/GDAL_NUM_THREADS=1`。
4. **子进程绝不写 stdout** —— sidecar 的 stdout 是 NDJSON 数据通道。进度事件全部
   由主进程在 `as_completed` 循环里输出，并调 `multiprocessing.freeze_support()`
   为打包做准备。

> ⚠️ `workers` **不进参数指纹**：进程数不影响单瓦片结果，改它不该让 528 个瓦片的
> 缓存全部失效（重跑一次 1,048 秒）。
> ⚠️ 瓦片数少于 `max(4, workers*2)` 时自动退回串行 —— Windows 每个子进程启动约 1 秒，
> 小批量起进程池反而更慢（也让契约测试的合成小影像保持确定性）。

### 跑测试

```bash
cd desktop
npm test        # 打包 store.test.ts / estimate.test.ts 后用 Node 直跑（约 5 秒）
```

- `tests/store.test.ts` —— 需求③④的纯逻辑回归（30 项断言）：
  默认可见性、整组勾选/取消、新增（含面积重算与留痕）、
  改判（`original_class` 保留原值、二次改判不覆盖）、改边界、删除、
  编辑留痕计数、**编辑后旧估算结果必须失效**
- `tests/estimate.test.ts` —— 需求⑤的数值回归（15 项断言）：
  面积 vs Python/UTM 一致性、双口径、点位自检（越界/退让）、
  退让单调性、`vacant_slot` 两个口径都等于块数（每块 1 株）

> 测试不依赖浏览器与 `output/`（`store` 用构造要素；`estimate` 找不到结果文件时
> 自动跳过并说明），因此换机器也能跑。

---

## 三、目录结构

```
desktop/
├─ index.html · vite.config.ts · tsconfig.json · package.json
├─ public/sample-gaps.geojson     # 离线演示数据（真实结果抽样）
├─ tests/
│  ├─ store.test.ts               # 需求③④ 纯逻辑回归（npm test）
│  └─ estimate.test.ts            # 需求⑤ 数值回归（npm test）
└─ src/
   ├─ main.tsx · App.tsx · styles.css
   ├─ types.ts                    # 与 Python 侧 schema 对齐的领域类型
   ├─ lib/
   │  ├─ classes.ts               # 8 类 + 人工新增的标签/配色/业务分组
   │  ├─ geometry.ts              # 零依赖几何工具（面积/质心/点在内/到边界距离）
   │  └─ estimate.ts              # 双口径估算 + 网格排坑模拟
   ├─ store/useAppStore.ts        # zustand：数据 / 可见性 / ROI / 编辑留痕 / 日志
   ├─ api/backend.ts              # 只封装必须走 HTTP 的端点（瓦片/元数据/结果/导出）
   └─ components/
      ├─ TopToolbar.tsx · LeftPanel.tsx · MapCanvas.tsx
      ├─ RightPanel.tsx · StatusBar.tsx
```

---

## 四、与 `架构方案.html` 的差异（都已在决策文档里说明）

| 项 | 架构文档 | 本原型 | 原因 |
|---|---|---|---|
| 前端框架 | React 18 + TS | ✅ 一致 | — |
| 地图引擎 | MapLibre GL 4 | ✅ 一致 | — |
| 绘图库 | （未指定） | **Terra Draw** | Leaflet-Geoman 只支持 Leaflet；Terra Draw 是 MapLibre 生态的对应物 |
| 样式方案 | `tailwindcss@3.4` | **手写 CSS** | 原型阶段降低构建面（少 3 个配置文件）；组件已按块组织，迁移 Tailwind 成本低 |
| 瓦片服务 | Rust GDAL `TileService`（axum） | **Python 标准库 + rasterio** | 本机没有 fastapi/uvicorn/rio-tiler，且算法已全在 Python；**是否改架构待用户拍板**（决策文档 §4.1） |
| 地理内核 | Rust `geo/*` | **保留在 Python** | `process_image.py` 里已实现并过 528 瓦片实测，重写等于把"已验证"换成"未验证"（决策文档 §4.2） |
| 项目位置 | 仓库根目录 `src/` `src-tauri/` | **`desktop/` 子目录** | 仓库根目录已有 `scripts/ docs/ output/ .venv/ drone data/`；Node 工程放子目录避免与 Python 混在一起 |
| 检测触发 | `Tauri Command` + sidecar | 浏览器里**故意留空**并说明原因 | 浏览器无法 spawn 子进程；Tauri 版才接 `scripts/sidecar.py` 的 NDJSON 契约 |

---

## 五、已验证 / 未验证

**已验证**

- `tsc --noEmit` 零错误；`vite build` 成功（JS 1.1 MB / gzip 310 KB，主要是 maplibre-gl）
- 瓦片服务：`/meta` 返回实测元数据（47,130×44,686 · EPSG:4326 · 0.033 m/px）；
  `/tiles/...png` 返回真实影像像素（抽样核对 min 19 / max 255 / mean 110）；
  `/gaps` 返回 13.6 MB 真实结果；园区外瓦片返回透明瓦片而不是抛错
- **估算模块用真实结果跑通**（`.workbuddy-ai/tmp/ui/verify_estimate.ts`，
  用 esbuild 打包后 Node 直跑，1,726 个要素）：

| 项 | 实测 |
|---|---|
| 面积核对（TS vs Python/UTM） | 435,071 vs 434,729 m²，**单块最大相对误差 0.09%** |
| 参与面积 | 309,145 m²（与 `summary.plantable_area_definite_sqm` 差 0.00%） |
| 口径A 面积折算 | **4,420 株** |
| 口径B 网格排坑 | **2,152 株** |
| 点位自检 | 越界 0 · 退让不足 0 · 株位标记 253 |
| 单次耗时 | 306 ms（1,726 个多边形） |

> **两个"面积口径"数字为什么不一样（4,420 vs 4,636）**：
> - `summary` 的 4,636 = 确定需补种总面积 309,143 ÷ 66.67（**不考虑形状**）；
> - 本模块的 4,420 = 逐块 `floor(area/66.67)`（449 块连片空地）+ 每块 1 株（253 块株位空缺）。
> 后者更保守：逐块取整会损失一点，而株位空缺按"一个单元缺 1 棵"计比按面积算更合理。
> 两个都远大于排坑口径 2,152 —— 因为排坑要满足 2 m 退让与 8.45 m 间距的几何约束。

**退让距离敏感度**（这是需要业务拍板的关键参数）：

| 退让 | 排坑口径 | 与面积口径差异 |
|---|---|---|
| 0.5 m | 3,594 株 | 18.7% |
| 1.0 m | 3,009 株 | 31.9% |
| **2.0 m（默认）** | **2,152 株** | **51.3%** |
| 3.0 m | 1,569 株 | 64.5% |

**结论（重要）**：面积口径 `area/66.67` 是**上界**（它假设整块面积都可种），
几何口径才是真实可放样的数量。两者差异主要来自 **449 块 `open_patch` 中的 123 块
（31,155 m²）是窄条** —— 2 m 退让后一个格点都放不下。
这既说明面积口径偏乐观，也提示 `open_patch` / `alley_gap` 的分类边界值得复核。
UI 对差异 > 30% 的多边形标黄，正是为了让用户逐个判断。

**未验证 / 未做**

- 后端 `/export` 只出 geojson / csv / kml；**Shapefile 仍由 `scripts/export_arcgis.py` 出**
  （它需要 `blocks` 结构与 CRS 元数据，本机无 `osgeo`/`fiona`）
- `detect`（真正的检测）未接 —— 需先实现算法侧 ROI 裁剪
- 未做 Tauri 外壳（窗口、文件对话框、sidecar 进程监督）
- 未做 1,700+ 多边形在低配机器上的渲染压测
- 未做交互动作的端到端验证：**页面渲染**已截图确认，但"点击圈选 / 拖拽顶点 /
  按 Delete 删除"这些**鼠标交互**仍未经我实测（需要真实浏览器操作）。
  逻辑层已由 `npm test` 覆盖（43 项），交互层请自行在 `http://localhost:5173` 操作确认。

### 视觉验证（2026-10-17 已打通）

headless Chrome 此前静默退出、不产出文件；环境放开权限后已可截图，并且**立刻暴露了一个真 bug**：

| 状态 | 截图体积 | 唯一颜色数 | 结论 |
|---|---|---|---|
| 修复前 | 6,886 B | **1**（纯背景色） | ⚠️ 整页白屏（见下方坑 4） |
| 修复后 | **607,510 B** | **112,028** | ✅ 正常渲染 |

修复后分区像素统计（说明各区域都有内容）：

| 区域 | 颜色数 | 平均色 |
|---|---|---|
| 顶栏 | 1,621 | RGB(30, 37, 41) |
| 左面板 | 575 | RGB(32, 39, 43) |
| **地图** | **109,675** | **RGB(35, 40, 26) —— G 通道最高，即真实植被影像** |
| 右面板 | 260 | RGB(23, 29, 33) |
| 底栏 | 202 | RGB(29, 36, 40) |

界面截图已存档：`docs/07-检测成果/桌面端原型界面.png`

---

## 六、已知坑（都已修，留作记录）

**瓦片服务侧**

1. **`Window.intersection` 在无交集时抛 `WindowError`**，不是返回空窗口 ——
   园区外的瓦片必须捕获异常后返回透明瓦片，否则每个请求都抛栈。
2. **波段索引别把 Alpha 算进去**：本影像 4 波段（第 4 波段恒 255），
   把 4 个波段送进目标是 3 波段的 `reproject` 会直接报错 → 瓦片全黑。
3. **影像没有金字塔**：低缩放级瓦片窗口覆盖大半个影像，GDAL 只能全分辨率读
   → 实测 z=15 约 35 s、z=13 约 104 s。必须 `--build-overviews`（一次性）。

**估算模块侧**（这两个只有跑真实数据才会暴露，类型检查完全看不出来）

4. **网格索引 i 的范围必须逐 j 计算**：格点沿行方向的投影是
   `alongU = i*pitch + j*skew`，反解 `i = (du - j*skew)/pitch`。
   `j*skew` 在离原点较远的要素上可达 ±50 个格位；若用「全局 iMin/iMax」
   一次算死，**远处的要素一个格点都取不到** ——
   实测症状：5,771 m² 的连片空地得 0 株，全园排坑只有 286 株（应为 2,152）。
5. **按类别分口径**：`vacant_slot` 是"一个种植单元里少了 1 棵树"
   （实测 253 块 / 16,043 m² ≈ 63 m²/块），
   ① 网格法用 2 m 退让铺 8.45 m 间距的格点会大量落空；
   ② 面积法 `floor(63/66.67) = 0`。
   两个口径都必须记 **1 株**，点位取质心。
6. **经纬度→米的换算不能用「1° ≈ 111320 m」这个常数**：
   在纬度 1.18° 处子午圈每度只有 **110,577 m**，用常数会让面积系统性偏大
   **+0.67%**（实测 TS 合计比 Python/UTM 大 0.75%）。必须用大地测量曲率半径
   （`M` 子午圈 / `N` 卯酉圈），修正后误差降到 0.09%。

**类型侧**

7. **`match` 表达式的 TS 类型**：MapLibre 的表达式是变长元组，TS 无法从 `flatMap`
   推断，已收敛到 `lib/classes.ts` 的 `classColorExpr()` 一处做断言。

8. **组件抛错会卸载整棵 React 树 → 整页白屏**（最隐蔽的一个）

   ```text
   Uncaught Error: Style is not done loading.
   The above error occurred in the <MapCanvas> component:
   Consider adding an error boundary to your tree …
   ```

   Terra Draw 的 MapLibre adapter 在 `start()` 时会向地图注册自己的 source / layer；
   若此时 map style 未加载完，就抛 `Style is not done loading.`。
   因为它在 React 的 effect 里，**React 18 未捕获时会卸载整棵树** ——
   用户看到的是"整个界面消失"，而不是"地图坏掉"。

   **两处修法（缺一不可）**：
   - Terra Draw 的创建 + `start()` **必须放进 `map.on('load')` 回调内**；
   - 给每个区域包 `ErrorBoundary`（地图挂了，工具栏 / 图层面板 / 状态栏仍可用）。

   > 这个坑极易被误判成"环境问题"而查错方向：本地浏览器打开时 style 加载快、
   > 时序刚好躲过去；headless / 网络慢 / 低配机器上就复现。

**数据契约侧**（这三个都不会报错，只会让数字悄悄不对）

9. **算法输出的正式结构是 `blocks[].gaps`，不是扁平 `features`**

   `output/*.geojson` 的顶层是
   `{ type, crs, planting_grid, blocks: [{ block_id, block_name, gaps: [...] }], summary }`
   —— **没有顶层 `features`**。前端若按 `fc.features ?? []` 读，会拿到**空数组**：
   界面显示「后端在线」、地图有影像，但**一个多边形都不出现，也不报错**。
   更坑的是：内置样例 `public/sample-gaps.geojson` 是扁平结构，
   所以**离线演示时反而正常**，更容易掩盖这个 bug。
   修法：`api/backend.ts` 的 `normalizeCollection()` 统一摊平。

10. **点位必须基于 `wgr17-final-gaps.geojson`（交付版），不是 `-elev-gaps`（中间版）**

    两版都是 1,726 要素，但类别不同：elev 版 `open_patch` 464 / `vacant_slot` 256，
    final 版 449 / 253（那 18 块归入 `undeveloped`）。
    在 elev 版上跑点位得 **3,912**，在 final 版上得 **3,691** ——
    多出来的 221 个点等于**把未开发林当成可补种**。CLI `--input` 默认已改为 final。

11. **前端网格原点必须用算法锚点，不能用「要素顶点均值」**

    前端自取原点时相位是**任意**的，与 Python 侧实测差 **+8.8%**（3,594 vs 3,912 那次）。
    `/gaps` 响应会动态补 `planting_grid.anchor_lon/anchor_lat`
    （结果中心最近的格点，**不改磁盘文件**），前端拿它当原点后 0.5 m 档
    **3,691 = 3,691（0.00%）**。`estimate()` 的 `origin_source` 字段会告诉你实际用了哪个。

    > 顺带纠正一个曾被误读的结论：树心到最近格点 P50 = 3.15 m **不是"比随机还差"**。
    > 二维晶格随机基准是 `r₅₀ = √(A/2π) = 3.137 m`、`P(≤1m) = π/A = 5.08%`
    > （A = 8.45×7.3179 = 61.836 m²），实测 3.15 / 5.1% 就是**完美随机**。
    > 一维基准 `8.45/4 = 2.11 m` 是用错了模型。

**Tauri 外壳侧**

12. **Windows 下 `cargo check` 会因缺 `icons/icon.ico` 直接失败**

    ```text
    `…/icons/icon.ico` not found; required for generating a Windows Resource file during tauri-build
    ```

    只有 `icon.png` 不够 —— Windows 资源编译必须 `.ico`（含 16/32/64/128/256 多尺寸）。
    已用 PIL 从 `icon.png` 生成。

13. **退出时不清子进程 → 下次启动"端口被占"**

    `RunEvent::Exit` 里必须 kill 掉 tile_server，否则孤儿 python 进程一直占着 8765，
    下次启动会误判"服务已在运行"而复用**旧版本**的服务进程（改了代码却不生效）。

**一键脚本侧**（`.bat` 的两个坑，都实测踩过）

14. **`.bat` 必须是 UTF-8 无 BOM + CRLF 行尾**

    用 LF 行尾时 cmd 会把含中文的路径行**拆断**，报出这种毫无线索的错误：

    ```text
    'D://学习目标_笔记//2.' is not recognized as an internal or external command
    'e' is not recognized as an internal or external command
    ```

    看起来像路径被空格切了，实际是**行尾 + 编码**共同作用。修法：
    `python -c "b=open(p,'rb').read(); open(p,'wb').write(b.replace(b'\r\n',b'\n').replace(b'\n',b'\r\n'))"`

15. **`call 文件.bat 标签 参数` 不是"跳到文件内标签"**

    cmd 里 `call other.bat stage_begin 1 5 "..."` 会把 `stage_begin` 当成 `%1`
    **传给文件、文件从头执行**。共享模块必须自己分发：

    ```bat
    set "FG_LIB_ENTRY=%~1"
    if not defined FG_LIB_ENTRY exit /b 0
    shift
    goto %FG_LIB_ENTRY%
    ```

    并且**顶层不能 `setlocal`** —— 否则 `FG_NEED_*` / `FG_DEV_PORT` 这些结果变量
    在 `call` 返回后全部丢失，调用方永远拿到空值（实测症状：`check_runtime`
    三项都打印"已就绪"，但 `FG_NEED_PY` 是空的）。

16. **搬家自愈会误删共享的 `CARGO_TARGET_DIR`**（最危险的一个）

    本机把 `CARGO_TARGET_DIR` 指到了 `D://forest-gap-tools//rust//target`。
    那个目录里没有本项目的路径标记，`.d` 文件记录的也是**别的项目**的路径 →
    "搬家检测"判定为项目移动过 → `rmdir /s /q` 清空 → **把别的项目的编译缓存删了**。

    修法：**只对项目内的 `src-tauri\target` 做搬家检测**，
    `CARGO_TARGET_DIR` 指向项目外时直接跳过（并打印一行提示）。

**IPC 桥接侧**

17. **只读 stdout 不读 stderr → sidecar 永久死锁**

    Windows 匿名管道缓冲区约 64 KB。跑批时每个瓦片都会往 stderr 写日志，
    若 Rust 只读 stdout、打算"等进程结束再读 stderr"，缓冲区很快填满 →
    Python 的 `log()` 阻塞在 `write` 上 → 整个进程卡死。
    **症状极具误导性**：进度条停在 30% 不动、CPU 归零、**没有任何报错**。
    修法：spawn 之后立刻起**两个线程**分别 `BufReader::new(stdout).lines()` 与
    `stderr.lines()`，各自 `emit` 到前端。

18. **sidecar 参数名写错不会报错，只会静默退化**

    正确名字是 `chm_path` / `segment_path` / `target_density_per_ha`。
    写成 `chm` / `segment` / `target_density` 时只回一条
    `W1001 未知字段已忽略`，然后**照常跑完** —— 结果变成"纯 RGB + 默认密度"，
    数字看起来合理但语义完全不同。前端传参处必须与 `sidecar.PARAM_SPECS` 逐字对齐。

19. **`limit` 必须在 `roi` 之后应用**

    顺序反了（先截前 N 块再按 ROI 过滤）时，如果前 N 块恰好都在圈外，
    会得到 0 个瓦片并报 `E3001 没有可处理的瓦片`。
    正确顺序：**先 ROI 过滤缩小范围，再 limit 截断试跑数量**。

20. **`proj.db` 版本冲突：rasterio 与 pyproj 各带一份，版本可能不同**

    ```
    CRSError: The EPSG code is unknown. PROJ: proj_create_from_database:
    ... proj.db contains DATABASE.LAYOUT.VERSION.MINOR = 4
    whereas a number >= 5 is expected. It comes from another PROJ installation.
    ```

    本机实测：rasterio 1.4.4（GDAL 3.10.3）自带 `rasterio/proj_data/proj.db`
    是 **MINOR=5**，而 pyproj 3.7.2 的 pip 包里带的是 **MINOR=4**（旧）。
    若把 `PROJ_DATA` 指向 pyproj 那份，rasterio 的 GDAL 直接拒绝加载 →
    所有 `CRS.from_epsg(...)` 失败、瓦片服务全崩。

    **修法：`PROJ_DATA` 优先指向 rasterio 的 `proj_data`**（更新），
    pyproj 只作兜底 —— PROJ 向前兼容，pyproj 读新库没问题。
    这个坑**只在冻结态出现**（开发态两个库各自找自己的数据，互不干扰），
    所以必须靠 `--self-test` 里的 `gdal_driver_ok` 才能发现。

21. **`resources` 用 `**/*` 会把子目录展平 → MSI 打包失败**

    ```
    error LGHT0204: ICE30: The target file 'Mountain' is installed in
    '...\py-runtime\desktop_entry\' by two different components
    ```

    PyInstaller 的 `tzdata/zoneinfo/` 下有 `Canada/Mountain` 与 `US/Mountain`
    （还有 `Pacific` 既是文件又是目录）。`"../runtime/desktop_entry/**/*"`
    把它们**平铺**到同一个目标目录 → 同名冲突。

    **修法**：用**目录映射**（不带通配符）：
    `"../runtime/desktop_entry": "py-runtime/desktop_entry"`，子目录结构才会保留。

22. **`bundle.icon` 只列 png → 打包阶段直接失败**

    ```
    failed to bundle project: `Couldn't find a .ico icon`
    ```

    `cargo check` 与 `tauri dev` 都不报，只有 bundle 需要 `.ico`
    （Windows 资源文件）。要同时列 `icons/icon.ico` 与多尺寸 png。

23. **目录映射后，后端路径多一层 → 装好了却"找不到后端"**

    映射产物是 `py-runtime/desktop_entry/desktop_entry.exe`（多一层
    `desktop_entry/`），而 `resolve_backend` 只找了 `py-runtime/desktop_entry.exe`。
    这个错**不会报错**，只会让 `start_tile_server` 返回"找不到后端"、
    前端提示"影像瓦片服务未连接"。

    **修法**：搜索路径同时认两种布局；并靠 `app.log` 里的
    「瓦片服务后端：…」一行确认实际用的是哪个 exe。

24. **反复"静默安装 → 手动删目录 → 再安装"会让 NSIS 弹 `Unable to install`**

    测试安装包时图快，用 `rm -rf` 直接删安装目录（绕过 `uninstall.exe`），
    注册表/文件锁状态就不一致了；再跑安装器时 NSIS 检测到冲突，
    会弹一个安装向导 + 一个 "Unable to install" 错误框。

    **正确姿势**：卸载走 `uninstall.exe` 或「设置 → 应用」；
    测试时想换目录就换个 `/D=` 目标，不要手删。
    （这次的弹窗就是测试副作用，与安装包本身无关。）

25. **`warn` 事件没处理 → 所有"会算偏但不会报错"的告警都被丢掉**

    sidecar 的 `warn`（W1001 未知字段 / W1004 CHM 缺失 / W3001 水体 …）走的是
    独立事件类型。前端事件处理只写了 `progress` / `result` / `error` / `log`，
    **`warn` 直接落进 else 被忽略** —— 界面上一条提示都没有。

    这比报错危险：用户以为检测正常，其实结果已经退化。
    修法：加 `warn` 分支，以 `⚠️ [W1004] ...` 的形式进日志。

26. **`forest_mask_path` 从来没传过 → 桌面端结果一直包含未开发林**

    CLI 版本靠 `--forest-mask` 传掩膜，桌面端拼参数时漏了这个字段 →
    掩膜为空 → 未开发林被算成可补种。这正是 `wgr17-elev-gaps` 与
    `wgr17-final-gaps` 的差（**221 个放样点**）。

    ⚠️ 但**不要**把文件名写死（`forest-mask-50m-exg60.geojson` 是实验名，
    换影像后会变）—— 交给 `preflight_detect` 按前缀自动发现。

27. **`.app` 用 `grid-template-rows: auto 1fr auto` + 可选孩子 → 布局错位**

    加了检测进度条之后，`.app` 的孩子数在 3 与 4 之间变化。
    grid 的固定行数在少一个孩子时会把 `1fr` 分给**状态栏**，
    body 反而变成 `auto` —— 地图区被压成内容高度。

    修法：改成 `display: flex; flex-direction: column`，body 用 `flex: 1`。
    **凡是"可选出现的条带"都别用固定行数的 grid。**

28. **TerraDraw 拖拽的 `change` 洪水会吃光撤销栈**

    拖一个顶点时 TerraDraw **每移动几个像素就触发一次 `change`**，
    一次拖拽能产生几十次 `updateGapGeometry`。如果每次都压历史，
    拖一次就把 40 步栈填满 —— 用户按 `Ctrl+Z` 看到的是"边界一点点回退"，
    而不是"回到拖之前"。

    修法：1.5 秒内**同一要素**的连续几何更新只压第一条快照
    （实测 12 次更新 → 1 步）。`setGaps` 要重置这个窗口，
    否则换基线后的第一次编辑会被误判成"上次拖拽的后续"。

29. **框选必须传 `visibleClasses`，否则会盲删隐藏层**

    默认只勾选「确定需补种」两个类别，`road` / `water` / `alley_gap` 是隐藏的。
    如果框选遍历全部要素，一次"批量删除"就把看不见的道路水塘一起删了，
    **地图上完全看不出来**（它们本来就不显示），交付包却少了 180 条道路。

    修法：`selectGapsInBox(features, bbox, visibleClasses)` 强制传可见性。
    单测里有一条专门反证："全部可见时三个都命中 / 隐藏时只命中空地"。

30. **框选用 `queryRenderedFeatures` 会"看缩放级别给结果"**

    它只认当前渲染出来的要素：同一块地在 z14 命中、z12 因为太小没渲染就漏掉。
    而且它跑在 WebGL 里，`npm test` 完全测不到。

    修法：地图只负责给一个经纬度矩形（`map.unproject` 两个角），
    选谁由 `lib/selection.ts` 的纯函数决定 —— 可测、可复现、与缩放无关。
    另外进框选模式时**必须 disable `dragPan` / `boxZoom`**，
    MapLibre 默认把 `Shift+拖拽` 绑成拉框放大。

31. **KML 的 `<coordinates>` 是三维的（`lon,lat,alt`）**

    大疆智图 / Google Earth / 奥维 导出的 KML 一律带第 3 维：
    `111.205,1.179,0`。第 3 维混进 geometry 后 `polygonAreaM2` 与 Terra Draw
    都会算错，而且**不会报错**，只是面积偏、图形怪。

    修法：解析时显式只取前两维，并回传 `strippedAltitude` 让界面提示
    "已忽略高程"。单测里专门有一条断言 `ring.every(p => p.length === 2)`。

32. **导出的网格参数必须来自磁盘上的算法结果，不能用前端传的**

    前端 `/gaps` 里的 `planting_grid` 只有 `anchor_lon/lat`，
    **缺 `origin_x_m` / `origin_y_m`（UTM 原点）**。
    拿它构造 `GridModel` 会让所有放样点整体平移 —— 数字看着正常，点位全错。

    修法：`/export` 路由把 `tile_server.gaps_path` 读出来，
    用磁盘对象里的完整网格；前端传的只作兜底。

33. **"单文件自包含"的自检不能搜 `"http://"`**

    内联 SVG 必须写 `xmlns="http://www.w3.org/2000/svg"` ——
    那是**命名空间标识符，不会发起任何请求**。用 `"http://" not in html`
    判断会直接误判成"有外部依赖"。

    修法：只查真正会拉资源的 `<link href>` / `<script src>` / `<img src>` /
    `@import` / `url(`。

34. **CHM 阈值改一下，交付数字就变一成 —— 而且瓦片缓存会全部失效**

    `elevation_core_chm` / `elevation_veto_chm` 在参数指纹里，所以换档位 =
    528 个瓦片缓存全部不命中 = 重跑 6 分钟。这是**正确行为**（阈值不同结果就该不同），
    但 UI 必须提前说清，否则用户会以为软件坏了。

    另外两条容易踩：
    · **互锁 `0.2 ≤ veto ≤ core − 0.5` 必须在两处都拦**。只在前端拦的话，
      直接调 sidecar 或改 localStorage 就能绕过；只在后端拦的话，
      用户拖滑块时会看到"数值变了但结果没变"的困惑。
    · **区间反转是静默的**：core=3.0 / veto=4.0 时，树高 3.5 m 同时满足
      「≥ core」和「< veto」，结果取决于代码里两个 if 的先后 —— 必须报错，不能算。

35. **"可选步骤"和"不阻塞"是两件事，别合成一个字段**

    ② 确定范围：可选、**会停在 active，但不会卡死** —— 主按钮「圈定范围」，
    次按钮「导入 KML」/「跳过，跑整幅」。关键是 `isStepDone('range')` 把
    `detected || hasResult` 也算完成：跳过跑完整幅后这一步自己变绿，
    否则用户会被永远要求回去圈一个他根本不打算圈的范围。
    ④ 复核结果：可选，**但阻塞** —— 它是最该被引导的一步（1,726 块混着误报），
    跳过的方式是点主按钮「复核完成，去导出」，而不是让界面悄悄越过。

    第一版把两者合成一个 `optional` 字段，结果"有结果时第 4 步永远不亮"，
    用户会以为不需要复核。

36. **流程会倒退 —— 三个具体的倒退点**

    · **删光要素**：`gaps.length === 0` 会让第 3 步变回未完成，界面要求"再跑一次"，
      用户以为数据丢了。区分 `hasGaps`（当前有要素）与 `hasResult`（载入过结果）。
    · **从菜单直接导出**：`reviewed` 仍是 false → 界面继续提示"去复核"。
      `isStepDone('review')` 必须纳入 `exported`。
    · **换数据**：`setGaps` 要重置 `manualAdded/Deleted/Edited`，否则上一轮的
      "删了 5 块"记在新交付上，状态栏数字对不上。

37. **"下一步"卡片的文案不能出现技术术语**

    测试里有一条硬断言：正文不得包含 `sidecar` / `W1004` / `CHM` / `geojson` /
    `参数指纹` / `HTTP`。用户要知道的是"少了这个文件，水塘会被当成空地"，
    不是"W1004 冠层数据缺失"。

38. **结果文件的路径不能写死文件名 —— 它由 `job` 决定，而 `job` 是契约的一部分**

    `job='wgr17-desktop'` → 产物叫 `wgr17-desktop-gaps.geojson`。
    Rust 与 tile_server 却各自写死了 `wgr17-final-gaps` / `wgr17-elev-gaps`，
    于是"检测成功、界面全空"。

    正确做法：**扫目录 + 名字含 `gaps` + 按 mtime 取最新**。
    注意三个细节：① 必须判 `is_file()`（`gaps-archive/` 这种目录名也含 gaps）；
    ② `forest-mask-*.geojson` 名字里没有 gaps，天然被排除；
    ③ 打包态的 `ROOT` 指向 `py-runtime/desktop_entry/`，**候选目录必须包含 `cwd/output`**
    （打包时 cwd 是数据根）。

39. **结果文件的缓存必须按 mtime 失效，否则"检测完看不到新结果"**

    旧实现只在首次读盘后缓存 `_gaps_cache`。用户检测完、文件已更新，
    但服务还返回旧内容（或空）—— 只能重启软件。
    现在按 `(path, mtime_ns, size)` 判断，且每次请求都重新确认"当前文件是否最新"。

40. **空响应绝不能覆盖已有数据**

    `loadGaps({rerun:true})` 走 `applyRerun(feats)`。若 `/gaps` 返回空
    （文件正在写 / 路径不对 / 损坏），`applyRerun([])` 会把用户 1,762 块**清空** ——
    比"看不到结果"更糟。

    `lib/gapsLoad.ts` 的 `decideGapsLoad()` 把判断抽成纯函数，关键是区分
    **"算法自报 0 块"** 与 **"没收到报告"**：前者允许清空，后者必须保留。
    测试里有一条反证（`applyRerun([])` 真的会清空），证明这道保护不是多余的。

41. **显式 `--gaps` 被"更新的残留文件"顶掉 → 网格串批次，点位全偏**

    **已修（`94f1aab`）**，但后果值得记牢：它不是"选错文件"这么轻。

    **根因** —— `TileServer._pick_gaps()` 原规则是「取 mtime 更新的那个」：

    ```python
    best = explicit if (explicit and explicit.exists()) else None
    found = discover_gaps(self.source)            # 扫目录 + 名字含 gaps + 取最新
    if found and (best is None or _mtime_ns(found) > _mtime_ns(best)):
        best = found                              # ← 显式指定的被盖掉
    ```

    **同一个数据目录里只要存在一个比它更新的 `*gaps*.geojson`，
    `--gaps` 指定的文件就永远读不到。** 而 `output/` 在真实使用中必然累积
    多轮检测/试验产物（本仓库开发态就有 20 个匹配 `*gaps*.geojson` 的文件，
    最新的几份是只有 12 / 12 / 8 / 14 块的小样本残留）。

    **★ 真正的危害：网格串批次 → 点位偏，而块数可能完全正确**

    `/export` 里**要素**来自前端 POST，但 **`planting_grid` 取自
    `current_gaps()`（同一个"当前生效文件"）**。所以一旦发现到另一批文件：

    | | 要素 | 网格（来自另一批） | 结果 |
    |---|---|---|---|
    | 正常 | 1,726 | `origin_x_m=158.95` / `pitch=8.45` | **3,691 点** |
    | 串了批 | 1,726 | `origin_x_m=159.32` / `pitch=8.35` | **3,713 点** |

    要素数一模一样、类别数一模一样、报告看起来完全正常，
    **但每一株的点位坐标都按错的网格结算了 —— 到场就挖错地方。**
    这比"块数不对"危险得多，因为用户看不出来。实测 A/B（同一批 1,726 要素、
    只换网格基准）点数在 **3,656 ~ 3,713** 之间变动、首点坐标同步漂移
    （`111.20402232, 1.19012672` → `111.20412956, 1.19002759`）。

    **接口全程 `ok: true`，没有任何报错。**

    **修法（已落地）** —— 关键认识：**"用户选文件的时刻"和"文件自身的 mtime"
    是两件事**，不能直接拿 mtime 比大小。

    ```python
    # __init__：用户"指定"这一刻只记一次。
    #   ⚠️ 绝不能记在 _pick_gaps() 里 —— 那个方法每个请求都调，
    #   时间戳会永远等于"现在"，mtime > now 恒为假，
    #   等于把"检测完自动刷新"（坑 42）彻底弄回去。
    self.gaps_explicit_at_ns = int(time.time() * 1e9) if gaps is not None else None

    # _pick_gaps：只有"指定之后新产生"的文件才允许接管
    if found is not None:
        if best is None:                                   take = True
        elif self.gaps_explicit_at_ns is not None:         take = _mtime_ns(found) > self.gaps_explicit_at_ns
        else:                                              take = _mtime_ns(found) > _mtime_ns(best)
        if take: best = found
    ```

    三条边界都对上了：① 检测完写的新文件 mtime > 启动时刻 → **自动刷新仍在**；
    ② 仓库里的旧残留 mtime < 启动时刻 → **不再抢**；
    ③ 用户无显式指定时（`gaps_explicit_at_ns is None`）→ 仍然纯按 mtime 取最新。
    不需要动 Rust（"用户指定"的时机恰好就是 `set_data_paths` 重启服务之时）。

    **回归用例**（`desktop/tests/e2e/regress_gaps_selection.py`，秒级）：
    同一实例依次读到 **3 / 7 / 11**（原地覆盖 + 出现更新文件都能刷新）；
    显式文件被 mtime 调旧后仍**胜出**（读到 1,726）；启动后新写的文件能接管；
    名字不含 `gaps` 的 geojson（掩膜 / A-B 试验）不被误选。

    **临时规避**（排查历史问题时仍有用）：给一个**干净的数据根**再起服务
    （只放目标那一个文件），或把同目录里更新的文件临时移走。

    > 排查教训：**别用"块数对不对"判断有没有串批次** —— 要素和网格来自
    > 两个不同来源，块数正确时点位仍可能整体偏移。要直接看
    > `planting_grid.origin_x_m` / `plant_pitch_m` 是否与预期的批次一致。

42. **"生成派生数据"这类写文件的长任务：子进程不能直接 print，也不能允许中途取消**

    `scripts/build_derived.py` 包装 `build_chm.py` / `build_forest_mask.py` 时踩到三点：

    · **不能改算法脚本**。两个脚本加起来几十条 `log()`，改写它们等于把算法文件
      变成 UI 的一部分（以后动算法就得考虑 UI）。正确做法是**替换模块级引用**：
      `BC.log = my_logger` —— 脚本不知道自己被包装了，一行算法代码没动。
    · **stdout 必须设防**。宿主逐行解析 NDJSON，而 GDAL/rasterio 会往 stdout 打
      版本警告 → 多一行就多一条 `raw` 事件。用一个只放行 JSON 的 `sys.stdout` 守卫，
      其余转 stderr。实测 21 个事件 / 0 个非 JSON。
    · **这类任务不能允许取消**。检测可以 cancel（半成品无害），但生成中途杀掉会留下
      **半个 CHM**，而检测读到它**根本不会报错**（NaN 区域变少但仍是有效栅格）。
      所以运行时把关闭按钮也禁掉 —— 半成品比没有更糟。

**验证集侧**（这三条都是"数字算出来了但没意义"）

43. **`uncertain` 层不能允许"直接确认"—— 否则这一层白抽**

    验证集的 L2 层抽的正是算法标 `uncertain` 的块。而 `Space` 的语义沿用了
    "按算法类别确认"，于是在 L2 上按 `Space` 得到的就是"存疑"——
    **存进标注文件的是算法的输出，不是人的判断**。用算法检验算法，准确率必然好看且毫无意义。

    实测：第一次真实抽样后，L2 的 60 块里 **51 块**真值是"存疑"，该层贡献归零。

    修法：`canConfirm(cls)` 拦住 `uncertain`，`Space` 改成提示「请按 1/2/3 选一个真值」。
    教训：单测数据全是"人会好好判"的理想情况，抓不到这类退化 ——
    **要看「每层的真值分布」，不是只看"总进度走到 100%"**。

44. **加权准确率必须有一个不依赖真值的恒等式自检：`Σwᵢ = N`**

    Horvitz-Thompson 权重 `w_h = N_h / n_h` 满足
    `Σ wᵢ = Σ_h (N_h / n_h · n_h) = Σ_h N_h = N`。
    算错的典型表现是**一个看起来非常正常的百分比**（把 72% 算成 94%），肉眼分辨不出来。

    所以评估脚本必须打印 `权重和`，并断言它等于全园块数 ——
    实测 `权重和 1726.0`，与 `summary` 的总块数逐位一致。
    权重公式写反、层号配错、抽中块被人工删掉后没重算，都会让这个和不成立。
    已写进 `eval_validation.py --selftest` 与 `validation.test.ts`。

45. **`localStorage` 持久化的 effect 依赖写窄了 = 重新抽样 + 抹掉进度**

    现象：界面显示「进度 0/—」且列表为空，刷新一次又正常。
    原因：`initValidation` 的 effect 只依赖 `gaps`，React StrictMode 开发态双跑时
    第二次命中**旧闭包** → 用旧 scope 重新 `buildValidationSample` → 覆盖已存进度。

    修法：依赖补 `validation.scope` / `samples.length`；
    并删掉 `|| 150` 这类兜底默认值 —— 它把"抽了 0 块"这个错误状态伪装成了正常状态。

**构建与进程生命周期侧**（这五条都是"包/服务/子进程"层面的，不影响算法数字，但会让交付翻车）

46. **`park_stale` 挪旧安装包必须晚于 `FG_REL` / `FG_STALE_DIR` 赋值，否则归档保护静默失效**

    现象：本次没产出安装包时，构建完却把上一次的旧包当本次产物报告，
    甚至自动弹出了旧安装程序；有时还在盘根多出一个 `bundle\_stale` 目录。
    原因：commit dba6d11 把 `set "FG_REL=..."` / `set "FG_STALE_DIR=..."`
    挪到了 `call prepare_build_env` 之后，但同一阶段的 `park_stale` 两行没跟着挪 ——
    执行时两个变量还是空的，`"%FG_REL%\bundle\nsis\*.exe"` 被当成盘根相对路径
    `\bundle\nsis\*.exe`，归档保护不报错、静默失效。
    修法：`park_stale` 两行（连同注释块）必须放在 `set "FG_STALE_DIR=..."` 之后、
    `call mark_project_path` 之前（2026-10-20 修复）。

47. **瓦片服务"端口已在监听"绝不能盲信，且 stderr 必须落盘，否则真因彻底消失**

    现象（2026-10-20 公司电脑实测，交付级的坑）：安装版点「开始使用」→ 选好 tif →
    弹「影像服务没能启动。请确认：① 文件没被其它程序占用；② 文件是标准的 GeoTIFF；
    ③ 磁盘剩余空间足够。」同一份文件、同一份安装包，在家里电脑完全正常。

    为什么难查，三层原因叠在一起：

    - **那句提示是纯猜测**。它唯一的事实依据是 `waitBackend(120s)` 返回 false，
      即"120 秒内 `/meta` 没应答"。三条建议没有任何证据支撑。
    - **真正的原因被丢掉了**。瓦片服务的 traceback 只 `eprintln!` 到 stderr，
      而 release 是 `windows_subsystem = "windows"` —— 没有控制台，stderr 无人接收。
      `app.log` 里永远只有"已用 … 启动瓦片服务"这一行，之后是空白。
    - **端口复用是无条件的**。`if port_open(8765) { return Ok("复用现有服务") }`：
      只要是"有人在听"就当成自己的服务。别人的程序占着 8765 时，外壳以为就绪，
      前端永远等不到 `/meta`。

    修法（四件事，缺一不可）：

    1. `tile_server.py` 的 `/meta` 增加身份字段 `"app": "fgd-tile-server"`；
       外壳复用端口前先 `GET /meta` 校验身份（`is_our_meta`），
       不是自己人就**明确失败并说明是谁占了**，绝不 kill 对方进程。
       兼容：本次改动之前构建的后端没有 `app` 字段，按 `ok`+`source`+`tile_url` 认亲，
       否则升级外壳后会被自己上一版的残留进程挡住。
    2. 子进程 stderr **逐行转存 `app.log`**（HTTP 访问日志除外 —— 瓦片地图每秒几十行，
       会把真错误冲掉），并在内存里留 200 行环形缓冲给前端回放。
    3. 起一个监视线程用 `try_wait()` 记下**退出码**。杀软拦截 / DLL 缺失的指纹是
       "spawn 成功但秒退"：`0xC0000135` DLL 找不到、`0xC0000142` DLL 初始化失败。
       以前这个数字从未被读取，"秒退"和"服务活着但前端连不上"在日志里长得一模一样。
    4. `set_data_paths` 的启动失败必须**当场抛回前端**，不能吞进日志 ——
       否则用户要空等 120 秒才看到一句毫无帮助的猜测。

    界面侧：新增 `tile_diagnose` 命令（端口/身份/退出码/日志尾一屏可见），
    失败文案按证据分流到「端口被占 / 进程秒退 / 进程活着但端口没开 / 没起来 / 真超时」，
    每条都给可执行的下一步（查占用 PID 的命令、要加白名单的目录）。

    回归：`cargo test` 41 项（含 `http_get_meta` 的真 TCP 握手测试）、
    `tileService.test.ts` 27 项（身份校验 8 + 真因翻译 16 + 退出码格式化 3）。

48. **瓦片服务端口不能写死 8765 —— 被别的程序占住就自动换**

    现象（2026-10-21 公司电脑实测）：装上新包后弹「端口 8765 被其它程序占用：
    应答 /meta 的不是本应用」，功能直接不可用。8765 是很多内网工具、调试代理、
    抓包软件的默认端口，公司环境里撞车概率不低 —— 而坑 47 的修复只是"明确失败
    并告诉你是谁占了"，用户仍然用不了。

    修法：`pick_backend_port()` 从 8765 起试 12 个端口（8765~8776）：
    **空闲**就用；端口上是**我们自己的**服务（上一版残留）就复用；
    被**别的程序**占住就跳到下一个（绝不 kill 占用者）。
    选定后写进 `ACTIVE_PORT`，spawn 时显式传 `--port <n>`；
    前端不再硬编码 `BACKEND_BASE`，改由 `backend_url` 命令取实际端口
    （`backend.ts` 的 `ensurePort()`，首次请求前取一次并缓存）。
    `tile_diagnose` / `service_status` / `get_status` 全部改读实际端口。

49. **"运行时存在"不等于"运行时新鲜" —— 只判存在会让 Python 侧的修复永远打不进包**

    现象（2026-10-21 家机实测，差点白跑一整轮）：修好 `[E4099]` 编码崩溃后，
    跑 `2. 构建安装包.bat` 时脚本打印「[已就绪] Python 运行时」直接跳过打包。
    可 `desktop\runtime\desktop_entry\desktop_entry.exe` 还是 **10-19** 冻的旧产物，
    编码修复在 `desktop_entry.py` / `build_derived.py` 里 —— 根本没进包。
    装到真机上 bug 依旧，极容易被误判成"修复无效"。

    根因：`ensure_py_runtime` 的判据是 `if exist <exe> goto :ready`。
    它对"缺文件"有效，对"文件旧了"完全失效 —— 而后者才是修完 bug 后的常态。

    修法：`build_desktop_runtime.ps1` 新增 `-CheckStale`（退出码 0 新鲜 / 1 过期 /
    2 未打包），比较 **exe 的 LastWriteTimeUtc** 与 `scripts\*.py`（排除
    `check_*` / `test_*`）+ `requirements.txt`；`ensure_py_runtime` 先问它，
    过期就重建并打印「[过期] … 需重建：tile_server.py、desktop_entry.py」，
    与「[缺失]」严格区分（否则用户以为包被打没了）。

    实测：改前 exe 10-19、源码 10-21 → 正确判过期并重建（3m22s，158 MB）；
    重建后再判 → `[已就绪]（与源码同步）`。

    2026-12-02 升级为**按内容判**：打包成功时写 `desktop/runtime/desktop_entry/source-manifest.json`
    （`scripts\*.py`、`requirements.txt` 的 SHA-256 + `pip freeze` 的 SHA-256 + 提交号），`-CheckStale`
    重算后逐项比对。修改时间判不出的三种情况现在都会判过期：带旧时间戳复制进来的改动、删掉的模块、
    `.venv` 里升级的库；只被 git 切换"碰过"、内容没变的文件也不再触发白白的重建。
    没有指纹文件（12-02 之前打的包）一律判过期。指纹随运行时进安装包，装好的程序也能查到是哪份代码打的。

50. **`desktop/runtime/desktop_entry/.gitkeep` 会被打包清掉，随后被 `git add` 一起提交**

    现象：CI 在干净 clone 上 `cargo test` 编译期报 `bundle.resources` 相关错误，
    而本地怎么跑都绿 —— 一天之内丢了两次（工程师误删一次、打包脚本一次）。

    根因：`build_desktop_runtime.ps1` 阶段 2 会
    `Remove-Item -Recurse desktop\runtime` 清旧产物，`.gitkeep` 一起没了；
    打包完成后 `git add` 把这条删除一并提交。而 `tauri.conf.json` 的
    `bundle.resources` 指向 `../runtime/desktop_entry`，`tauri-build` 对它做
    **存在性硬检查**：干净 clone 上目录不存在 → 编译期直接失败。
    本地看不出来，因为开发机那个目录里有真的 PyInstaller 产物。

    修法（两条防线）：
    ① 打包脚本在"打包完成"后自动补回 `.gitkeep`（不指望人记得）；
    ② `check_all.py` 新增第 10 层「仓库卫生」：`git ls-files --error-unmatch`
       断言它仍被跟踪 —— 必须问 git，不能用 `Test-Path`（本地永远存在）。

51. **"运行时新鲜"≠"运行时完整" —— 必须过 `--self-test`**

    `ensure_py_runtime` 原来只比时间戳。但 PyInstaller 在 **COLLECT 阶段被打断**
    会留下**半截 `_internal`**（实测打断后 1161 个文件），缺 `unicodedata`：

    ```json
    {"rasterio": "IMPORT_FAIL: ModuleNotFoundError: No module named 'unicodedata'", "ok": false}
    ```

    ⚠️ **文件数不能当绝对判据**（2026-10-23 修正）：正常值**随机器不同** ——
    实测家机 1446 个、公司机 1459 个，两边 `--self-test` 都是 `"ok": true`。
    以前文档写死"正常 1459"，会把家机的好包判成坏包。
    **判据以 `desktop_entry.exe --self-test` 输出 `"ok": true` 为准**；
    文件数只在**同一台机器**上前后对比才有意义（同机这次 1446、下次 1300 才是被打断）。

    而 exe 时间戳是**新的** → 下一次构建照样复用 → 打出 rasterio 不可用的坏包，
    真机上报"影像读取失败"，完全看不出是打包问题。
    现在：时间戳通过后再跑 `desktop_entry.exe --self-test`（失败返回 3），
    不过就 `[损坏]` + 强制重建。
    **教训：永远不要中途 Ctrl+C 杀正在打包的构建。**

52. **后端不可用时不能自动塞演示样例**

    `loadGaps` 的 catch 分支原本在后端不可用时 `fetch('/sample-gaps.geojson')`
    塞进 store（本意"界面能独立演示"）。用户重启后影像服务没连上，界面却出现
    一片空地多边形 —— 他第一反应是"我的检测结果怎么还在"，实际那是**演示数据**。
    现在样例只在 URL 带 `?demo=1` 时加载。
    **推论：任何"为了演示"的兜底数据，都必须有显式的开关，不能默认生效。**

53. **`if (...)` 块里的 `goto` 挪到块外时，必须补"缺失"分支**

    给 `ensure_py_runtime` 加 self-test 门槛时，把
    `if not errorlevel 1 goto :epr_ready_silent`（原本在 `if exist (...)` 块内）
    挪到了块外，却没给"exe 不存在"补标志：

    ```bat
    if exist "...desktop_entry.exe" ( ...检查... )
    if not defined FG_PYR_STALE goto :epr_ready_silent   :: ← 无条件执行
    ```

    exe 不存在时 `FG_PYR_STALE` 未定义 → 直接跳"就绪" → 跳过重建 →
    tauri build 拿**空目录**打包 → 打出 **2.3 MB** 的安装包（正常 71 MB）。
    **改 if 块结构必须穷举分支：存在 / 缺失 / 过期 / 损坏，并用桩测跑一遍。**

54. **early return 不能出现在任何 hook 之前 —— 会白屏报 React error #310**

    为了"检测中隐藏卡片"，在 `NextStepCard` 里写了：

    ```tsx
    if (input.detectRunning) return null   // ← 早退
    const action = nextAction(...)
    useEffect(...)                          // ← 家机原有的 effect，在它后面
    ```

    检测一开始，组件从 3 个 hook 变成 2 个 →
    `Minified React error #310: Rendered more hooks than during the previous render`
    → **整块区域白屏**（地图/工具栏还在，只有卡片区域挂掉）。

    **规则**：所有 `useState / useEffect / useMemo / useCallback / useAppStore`
    必须在任何 `return` 之前调用。改完组件 grep 一遍这些行号，确认全在 return 上面。

    ⚠️ **`npm test` 抓不到这个**：项目的单测是纯函数/纯逻辑（不渲染组件），
    `tsc` 只查类型。目前**没有**任何自动化手段能发现"组件渲染崩了"——
    这是已知缺口，待补组件级渲染冒烟测试。

55. **`settings.json` 在 `%LOCALAPPDATA%\fgd\`，不在 `data/` 里**

    `config_path()` 返回的是 `%LOCALAPPDATA%\fgd\settings.json`，
    而数据根是 `%LOCALAPPDATA%\fgd\data` —— **差一级**。

    做"数据目录迁移"时如果按 `data/settings.json` 去找，永远找不到，
    表现就是"新目录里只有 output/，没有 settings.json"（2026-10-23 实测）。

    现在：`config_target()` 便携优先（`程序目录/data/settings.json`），
    `load_config()` 目标不存在时读 `legacy_config_path()` 并顺手迁移过去。

56. **数据目录搬家后，`settings.json` 里的绝对路径不会自己变**

    `migrate_from_localappdata` 只复制文件，不改内容。于是 `gaps` 还指向旧位置：

    ```json
    "gaps": "C:////Users////...////AppData////Local////fgd////data////output////wgr17-desktop-gaps.geojson"
    ```

    而文件其实已复制到 `D:////Forest Gap Detection\\data\\output\\`。
    向导里显示「✓ 结果文件」（只显示文件名），一点「开始使用」就报
    「结果文件不存在」→ **卡在第一步**（2026-10-23 用户实测）。

    修法：`rebase_to_data_root(old)` —— 拿文件名去数据根下的 `output/` 与根目录
    各找一次，找到就返回新路径（**只改路径、不搬文件**）。
    `load_config()` 自愈并写回；`set_data_paths()` 兜底前端传旧路径的情形。

    **推论**：任何"把数据换个地方"的迁移，都要问
    **"配置文件里的绝对路径谁来更新？"**

57. **`explorer.exe` 不认 `\\?\` 前缀 —— 会静默退化成打开父目录**

    `open_path` 原样把路径交给 explorer：

    ```rust
    cmd.arg(target.as_os_str());   // \\?\D://Forest Gap Detection\data
    ```

    结果打开的是 `D://Forest Gap Detection`（父目录）—— **不报错**，
    只是"差一级"，用户以为功能坏了（2026-10-23 实测）。

    修：`strip_long_prefix_str()` 剥掉 `\\?\`（UNC 还原成 `\\server\share`），
    `open_path` 与 `bundled_data_root` 两处都剥。

    **推论**：凡把路径交给**外部程序**（explorer / 编辑器 / CLI 工具）的地方，
    都要先剥前缀。这类失败不会抛错，只会行为差一点。

**界面侧**（2026-10-25 depth 3 重构 + 两轮评审修复踩到的；都属于"看起来对、其实在骗人"）

58. **`display:none` 会让文本从 `innerText` 里消失 —— 折叠日志不能用它**

    状态栏日志默认折叠成"只留最新一条"。第一版写成
    `.sb-logs.is-1line .log-line:not(:last-child){display:none}` ——
    界面上完全正确，但 `tests/e2e/verify_render.mjs` 有 12 处断言靠
    `.sb-logs` 的 `innerText` 判断"某句话出现过"，**全部假失败**
    （实测场景 12 的「导出完成」直接红）。

    修：`max-height: 1.55em + overflow: hidden`。裁剪只改可见性，不改 `innerText`。

    **推论**：凡是用 `innerText` 做断言的回归脚本，被断言区域**不许**用
    `display:none` 藏东西；要藏就用裁剪。

59. **布局层（`styles.css`）写 `display` 会被设计层（`ark.css`）覆盖**

    窄窗隐藏品牌块，写在 `@media (max-width:760px){ .tb-brand{display:none} }` 里 ——
    实测**完全不生效**：`ark.css` 后 import，且 `.tb-brand{display:flex}` 是同样的
    单类名特异性，后者胜出。

    修：把这类规则搬进 `ark.css` 的响应式段。同理，`border-radius` 归零不要靠
    `ark.css` 逐个覆盖 —— 当时 `styles.css` 里还躺着 **51 处**历史圆角声明，
    漏一个就破一次硬约束（`.exp-plan-list` 就是这么漏的）。直接在原处改。

60. **MapLibre 只监听 window resize，不监听容器**

    depth 3 之后地图容器的高度会**在不改窗口大小的情况下**变化：
    命令条展开/折叠（64 ↔ 28）、批量栏出现/消失（40）、侧栏折叠（宽度）。
    不补 `ResizeObserver → map.resize()`，canvas 保持旧尺寸被 CSS 拉伸 ——
    影像纵向压扁，而多边形是矢量图层（跟着投影走），于是**图形与影像错位**。
    截图里只是"有点糊"，但量面积的人会直接算错。

61. **每行独立 grid 的 `auto` 列宽逐行不同**

    复核清单每行是一个 `.rv-item`（独立 grid）。面积列写 `minmax(64px,auto)` 时，
    宽度按**每一行自己**最宽的数字定 —— 于是"连片空地"这几个字在每行的 x 位置
    都不一样，整列读起来像锯齿。

    修：面积列定宽（88px）+ `text-align:right` + `tabular-nums`。
    **推论**：凡"多行对齐"的表格，列宽必须是定值或由同一个 grid 容器统一分配，
    不能靠每行的 `auto`。

62. **"瓦片能读出来"不能只看 `/meta` 应答，也不能用 `sourcedata.isSourceLoaded`**

    影像被移动/锁住时 `/meta` 照样 200，但每张瓦片都失败 —— 舞台纯黑，
    而顶栏绿点、`SERVICE ONLINE`、状态栏「影像已就绪」三处**同时在说谎**，
    用户正对着这片黑判断"这块是不是空地"。

    而 `sourcedata` 的 `isSourceLoaded` 在**瓦片全失败时也会触发** ——
    拿它当"成功"恰好会把最该报警的情况判成正常。

    修：`store.tilesState`（`unknown/ok/failed`）。
    `map.on('data')` 带 `tile` → `ok`（一旦 ok 不回退，缩放级变化偶发失败是正常的）；
    `map.on('error')` 只认 `sourceId === 'ortho'`、**排除 404**（那一级没瓦片属正常），
    连续 3 次且从未成功过 → `failed`。`setBackend` 时重置为 `unknown`。
    四个消费者（绿点 / kicker / 状态栏 / 空舞台说明）读同一个值，一处修四处一致。

    ⚠️ 判定要**宽松**：宁可漏报也不能误报 —— 误报会让"影像读不出来"变成狼来了。

**估算与复核持久化侧**（2026-11-03；都属于"数字对、位置错"或"存了、但存错了基线"）

63. **经纬度绝对值直接做鞋带叉积，质心偏几十米**

    `x1*y2 - x2*y1` 在 111.2°E / 1.18°N 是两个 ≈131 的大数相减，而一块 10 m 的株位空缺
    二倍面积只有 ~1e-8 度² —— 有效数字被抵消殆尽。旧 `centroid()` 在真实 1,726 块上
    株位空缺 **P50 偏 17 m**、全部类别最大偏 260 m，1,280 块（74%）的"质心"落在自己多边形外；
    地图上 253 个株位点有 225 个画在老树冠上。面积为什么没错：`ringAreaM2` 先换算成
    局部米制再叉积，恰好躲过了。

    修：先平移到第一个顶点再算；外环 / 洞按**第几个环**定、不按绕向定（GEOS 同法 ——
    别的工具导出或手画的多边形绕向不保证，两块绕向相反的 MultiPolygon 会让质心飞到 1e17 m 外）。**推论**：任何在经纬度上做的乘法累加都要先减局部原点；
    测试几何要放在**真实园区坐标**上（放在 (0,0) 附近永远测不出来，见 `tests/geometry.test.ts`）。

64. **质心不一定在多边形里；测试"豁免"会把这类 bug 藏起来**

    U 形、带洞的株位空缺（真实数据 24/253 块）真质心就在缺口外。Python 侧
    `planting_points._slot_point` 早有 `representative_point()` 兜底，前端没有。
    这个 bug 能藏这么久，是因为 `estimate.test.ts` 的点位自检对 `vacant_slot`
    **整条豁免**（"株位标记不适用退让"），连"在不在面内"都没查。

    修：`insidePoint()` = 质心在内用质心，否则扫描线取面内点（与 GEOS InteriorPointArea 同法）。
    **推论**：豁免一条检查时只豁免它不适用的那一半（退让），别把"点在面内"一起豁免掉。

65. **"一个点落入旧块"不足以判定是同一块**

    瓦片接缝两侧的多边形会互相压一条窄缝（真实数据 363 对）。凹形块的面内点可能恰好落在
    只占它 1%~12% 的那条缝里 —— 用户删掉邻块，重跑后这块**从没碰过的**空地也被"重放删除"，
    而且强判据命中不写 warning，悄无声息。

    修：`matchFeature` 的强判据要求新块 ≥ 50% 的面内采样点（8×8）也落在旧块里。
    实测自匹配仍 1,726/1,726 走强判据，外接框兜底警告 243 → 25 条。

66. **复核草稿：只存差异；基线必须随撤销一起还原；换基线前先按旧基线落盘**

    全量结果 13.5 MB 超过 WebView 的 localStorage 配额，只能存"相对基线"的差异
    （删除 id / 改过的 properties / 拖过的几何 / 补画整块），真实数据一次改动约 700 字节。
    三个坑：
    ① `applyRerun` 会换基线，但**撤销重跑**时基线若不跟着回去，草稿就拿旧数据比新基线 ——
       每块都成了"改过"，膨胀到 12 MB 写不进去，还谎报"存储已满"。`HistoryEntry` 必须带
       `baseGaps/baseSig`；
    ② 防抖 800 ms 窗口里换了基线（换区块 / 重跑 / 撤销重跑），定时器到点时 `getState()`
       已经是新基线 —— 旧基线最后几下修改丢了。订阅里检测到 `baseSig` 变化要**立刻按 prev 落盘**；
    ③ 恢复是一步可撤销操作，说明条（`draftRestored`）要进快照：撤销恢复时它必须消失，
       否则界面继续宣称"已恢复"；
    ④ **基线自己也可能带人工块**（重新打开导出的交付包当结果文件）：只有基线里没有的人工块才算
       "补画"，否则没改任何东西也存出草稿，每次启动多贴一份（3 → 4 → 5 块）；续号也要从基线取；
    ⑤ **撤销「重跑合并」换回的基线，磁盘上已经被新结果覆盖了**：此时要删掉被离开那份基线的草稿
       （`baselineSwitchAction` → `remove-prev`），否则下次启动恢复的是用户亲手撤销掉的状态。
       换区块 / 重新载入换的基线则相反 —— 旧草稿仍有效，要按旧基线立刻落盘（`flush-prev`）。

67. **"已导出"要带版本号，而且版本号不能复用**

    `workflow.exported` 一旦为真就不再变 → 导出后再删 30 块，卡片照样"全部完成"。
    改成记导出那一刻的 `editRev` + 退让：撤销时版本号随快照还原（撤销回去 = 自动恢复"已导出"），
    新操作永远从只增不减的发号器拿新号 —— 若用"当前号 + 1"，"撤销 → 改别的"会撞回
    导出时的号，把不同的数据判成"没变"。

68. **重跑合并后删除记录不能清空**

    `applyRerun` 以前合并完就 `deletedFeatures: []` —— 同一会话里**第二次**重跑时，
    第一次之前删掉的误报全部复活（第一次重放删除后，删除记录已经空了）。
    而中途重启过的话，草稿恢复（`applyDraft`）会从基线重建删除记录 —— 同一份数据，
    重启与否合并出两种结果。

    修：合并后删除记录 = **新基线里被合并丢掉的那些块**（与 `applyDraft` 同一口径），
    下一次重跑拿它们的新几何接着重放。

69. **拖拽合并窗口必须被撤销 / 重做 / 任何独立提交打断**

    1.5 s 内同一块的连续几何更新只压一条快照（坑 28 的设计）。但 `undo` / `redo` 不重置窗口时：
    "拖 A → Ctrl+Z → 1.5 s 内再拖 A"，新拖拽被当成上一次的后续帧 —— 不进撤销栈、不清重做分支，
    下一次 Ctrl+Z 会连带撤掉一步**无关**的旧操作，而按钮上写的是那步旧操作的名字。

    修：`undo` / `redo` / `commit()` 都把 `lastGeomEdit` 清零；`updateGapGeometry` 在
    `commit()` **之后**再记新的窗口（反过来会被 commit 立刻清掉，合并永远不生效）。

**算法管线侧**（2026-11-04）

70. **CLI 与桌面端各写一份后处理，桌面端漏了林地掩膜**

    `process_image.main()` 与 `sidecar.run_pipeline()` 各自实现"收集瓦片 → 掩膜 → 输出"。
    sidecar 那份**从来没调用 `_apply_forest_mask`** —— Rust 预检找到掩膜、把路径传进去、
    界面写着「已自动启用（剔除未开发林）」，结果却把南部天然林算成需补种。
    数字自洽、不报错，只有拿 CLI 结果逐块对账才看得出来（10-17 的"桌面端跑纯 RGB"是同一个形状）。

    修：后处理收进唯一入口 `finalize_features`（跨瓦片缝合 + 林地掩膜），两条路径都只调它。
    **推论**：凡是"两条路径都要做"的步骤，不要靠记忆同步 —— 让它们调用同一个函数。

**算法管线侧 · 第四轮**（2026-11-04 夜，证据见评审文档第四轮）

71. **证据图配准用 floor/ceil 取窗口再拉伸 —— 结果随瓦片怎么切而变**

    旧 `_read_aligned` 把正射窗口的地理范围 floor/ceil 到 CHM / 分割图像素格，再整块缩放到瓦片大小：
    每块瓦片的拉伸比例不同，同一个地面点在两种瓦片切法下读到的 CHM 差最多一个 CHM 像素（25 cm）。
    有分割图时**这才是**瓦片配置依赖的主因（小区域对称差 4.91%），不是 ExG 阈值（标准模式下光学证据
    全由分割图替代，ExG 根本不参与）。修：`rasterio.warp.reproject` 按像素中心精确重采样（源窗口外扩 2 px）。
    **推论**：判断"哪一步依赖窗口"要先确认那一步在当前模式下**生效**，再去量它。

72. **`binary_fill_holes` 不分大小 —— 被树冠围住的缺株永远检测不到**

    纯 RGB 回退路径的 `canopy_structural` 把树冠掩膜里**所有**孔洞填成树冠：一圈树围住的单株缺株（≈60 m²）
    整块消失；而"围没围住"取决于窗口边界落在哪（窗口切开那圈树，孔就不再是孔）。修：只填 ≤ 4 m² 的叶隙。

73. **各类各自 `simplify` —— 相邻地物互相压出细丝，DP 系统性削掉凹形小空地**

    空地与道路 / 水体 / 办公区分别矢量化、分别 Douglas-Peucker：同一条边界两侧各拉各的直线（全幅跨类重叠
    288 m²），DP 拉直锯齿时偏向削掉凹处（单块瓦片面积偏差最多 −4.5%）。修：四类写进一张唯一标签栅格只描边一次，
    `shapely.coverage_simplify`（Visvalingam–Whyatt）让共享边只简化一次 → 跨类重叠 0。

74. **"修复后不是 Polygon 就跳过" —— 静默丢掉整块空地**

    UTM 里有效的多边形反投影回经纬度后可能自交（两个近乎相切的顶点交叉）。`_own_core` 用 `buffer(0)`
    正确修成了两块的 MultiPolygon，下一行却因 `geom_type != "Polygon"` 整块丢掉（最大 1,841 m²）；
    两种瓦片配置丢的块不同 → 总面积差 0.83%。另有 `clip_by_rect` 对个别几何抛 GEOS 异常，整块瓦片失败。
    修：**先 `make_valid` 再裁剪**（`clip_by_rect` 对无效输入结果无定义：实测 738 m² 的自交多边形被裁出
    8,116 m²），修复结果用 `_polygon_parts` 拆成单多边形，一块都不丢；`STITCH_VERSION` 升 v3 让旧缓存失效。

75. **RGB 网格勘察与真实树位不相关**

    旧网格（RGB 勘察 + 全局一个相位）给出的放样点到"大疆树心定出的树行格网"P50 = 3.32 m，
    均匀随机撒点的理论值是 3.17 m —— 等于没对齐。修：CHM 树冠顶点周期图定株距 / 方位，每块空地用周围 40 m 的
    树冠顶点定自己的相位（`relabel_with_local_lattice`）→ P50 1.16 m、1 m 内 5.9% → 47.7%。

76. **sidecar 的 stdout 被 `log()` 污染（潜伏 bug，换采样后才暴露）**

    `process_image` / `detect` 的 `log()` 是 `print()` 到 stdout。`_survey_global_grid` 只在剔除对偶轴离群块时
    打一行日志 —— 契约测试的迷你影像以前恰好没触发；`--overlap` 改按参考分辨率换算后瓦片外扩变了、采样变了，
    那行日志插进 NDJSON 数据通道，宿主解析失败。修：`sidecar.main()` 运行期把 `sys.stdout` 指向 stderr
    （事件走 import 时取好的 `_STDOUT`），一次堵住所有 `print()`；`build_derived` 早就是这个做法。

77. **heredoc 补丁把 `"\n"` 写成真换行 —— 本地不跑 ruff 就带着语法错误进提交**

    用 `python - <<'EOF'` 打补丁时，补丁文本里的 `\n` 被当成真换行写进目标文件：`check_all.py` 出现跨行字符串
    字面量，整个检查脚本 SyntaxError（CI 的 `ruff --select E9` 能抓到，但那是推送之后）。
    **推论**：提交前本地跑 `ruff check --select F821,F823,E9 scripts/` 和 `python -m py_compile`。

78. **宿主读的契约字段名与 sidecar 发的不一致 —— 两边各自的测试都绿**

    `detect_runner.rs` 从 progress 事件读 `pct`、从 result 事件读 `summary.total_gaps`；sidecar 实际发的是
    `ratio` 与 `summary.total_gap_count`。`unwrap_or(0.0)` / `None` 安静地兜底：后台队列检测期间横幅一直 0%，
    tasks.json 的块数检测完不更新（打开工作区后前端补写才掩盖了它）。契约测试只验 sidecar 输出，
    cargo test 不读真实事件，所以没有一个测试跨过两边。修：抽 `detect_progress_pct` / `result_gap_count`
    两个纯函数，`tests.rs` 用与 sidecar 同形状的事件样本驱动（2026-11-28，提交 9166342）。
    同日顺带修了帮助里写死的"10~20 个文件"（实际 26，第二次踩"写死文件数"），`helpContent.test.ts` 第 H 节钉住。
