# 第三方开源组件与许可声明（Third-Party Notices）

本软件（**Forest Gap Detection**，主仓库以 MIT 许可开源，见 [`LICENSE`](LICENSE)）在源码构建、桌面端前端、Rust 外壳及随 Windows 安装包分发的冻结 Python 运行时中，使用并随附以下第三方开源组件。各组件保留其原有版权与许可证条款；如与主仓库许可存在叠加要求（例如随附版权与免责声明，或动态库替换约定），以对应组件原许可证为准。

> 打包后的 Windows 安装包 / 免安装运行时目录 `desktop_entry/_internal/*.dist-info/licenses/` 中随附各 Python 发行包的原始许可文件副本。

---

## 一、Python 科学计算、地理空间与打包运行时栈

| 组件 | 锁定版本（`requirements.txt` / 运行时） | 许可证 | 用途与说明 |
|---|---:|---|---|
| **NumPy** | `2.5.4` | BSD-3-Clause | 栅格数组运算与矢量几何数值计算 |
| **SciPy** | `1.18.1` | BSD-3-Clause | 形态学过滤、周期图格网与空间近邻计算 |
| **pandas** | `3.0.6` | BSD-3-Clause | 交付汇总表与实验统计数据整理 |
| **Rasterio**（含随附 **GDAL**） | `1.5.2` | BSD-3-Clause（Rasterio）/ MIT/X（GDAL） | GeoTIFF 正射影像 / DSM / CHM 读写与坐标重采样 |
| **Shapely**（含随附 **GEOS**） | `2.2.0` | BSD-3-Clause（Shapely）/ **LGPL-2.1**（GEOS） | 多边形拓扑校验、1.2 m / 1.8 m 负缓冲与最大内切圆分析 |
| **pyproj**（含随附 **PROJ**） | `3.8.0` | MIT（pyproj & PROJ） | UTM 分带自动推导、EPSG 投影与经纬度转换 |
| **pyshp**（`shapefile`） | `3.1.6` | MIT | ArcGIS Shapefile（`.shp`/`.dbf`/`.shx`/`.prj`）导出 |
| **Pillow** | `13.0.0` | MIT-CMU | 瓦片图像编码、缩略图与示意图输出 |
| **OpenCV（`opencv-python-headless`）** | `5.1.0.95` | Apache-2.0 | 距离变换、形态学与仿射重采样 CPU 加速路径 |
| **PyInstaller**（构建打包器） | `6.22.3` | GPL-2.0-or-later with Bootloader Exception | 将桌面后端单入口（`desktop_entry.py`）打包为 `--onedir` 可执行运行时；根据 Bootloader Exception，不影响随附脚本与主程序许可 |

### 关于 GEOS（LGPL-2.1）的分发与动态链接说明

Shapely 随附的 GEOS 几何引擎（`geos_c.dll` / `geos.dll` 等）采用 **GNU Lesser General Public License v2.1 (LGPL-2.1)** 授权：
- 本项目使用 PyInstaller `--onedir` 目录模式分发，GEOS 以独立动态链接库文件存放在 `py-runtime/desktop_entry/_internal/` 中（非 `--onefile` 静态混合）。
- 用户可自由检查、修改并替换上述 `_internal/` 中的 GEOS 兼容动态库版本，而不受限制。

---

## 二、桌面端前端依赖（`desktop/package.json`）

| 组件 | 版本范围（`package.json`） | 许可证 | 用途 |
|---|---|---|---|
| **Tauri API & Dialog Plugin**（`@tauri-apps/api`, `@tauri-apps/plugin-dialog`） | `^2.12.4`, `^2.8.3` | Apache-2.0 OR MIT | 桌面端 IPC 命令与系统原生文件/保存对话框 |
| **React / React DOM** | `^18.3.1` | MIT | 桌面端 UI 渲染 |
| **MapLibre GL JS** | `^4.7.1` | BSD-3-Clause | 矢量多边形与正射瓦片地图交互渲染 |
| **Terra Draw & MapLibre Adapter** | `^1.37.0`, `^1.5.0` | MIT | 圈选 ROI 与交互式多边形绘制/编辑 |
| **Zustand** | `^4.5.5` | MIT | 前端工作区状态管理 |
| **TypeScript / Vite / esbuild**（开发构建工具） | `~5.6.3` / `^5.4.11` / `^0.21.5` | Apache-2.0 / MIT | 类型检查、打包与单元测试执行器 |

---

## 三、Rust 桌面外壳直接依赖（`desktop/src-tauri/Cargo.toml`）

| Crate | 版本 | 许可证 | 用途 |
|---|---|---|---|
| **tauri / tauri-build / tauri-plugin-dialog** | `2` | Apache-2.0 OR MIT | 桌面端宿主进程、窗口管理、NSIS 安装器打包 |
| **serde / serde_json** | `1` | Apache-2.0 OR MIT | JSON 配置文件与任务清单读写 |
| **getrandom** | `0.3` | Apache-2.0 OR MIT | 生成本机瓦片服务会话令牌（CSPRNG） |
| **windows-sys** | `0.61` | Apache-2.0 OR MIT | Windows 命名互斥体单实例锁与进程低优先级调度 |

---

## 四、可选历史研究/模型资产声明（未随桌面安装包打包）

以下权重仅位于离线研发环境的 `models/` 目录（`.gitignore` 排除，不包含在桌面端安装包内）：
- **DeepForest**（weecology）：MIT License
- **Segment Anything 2 / SAM 2.1**（Meta）：Apache-2.0 License
