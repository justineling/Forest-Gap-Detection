#!/usr/bin/env python3
"""一键自检：把所有自动化断言串起来跑一遍。

## 为什么需要它

477 个断言全靠"我记得跑一下" —— 单人项目最大的敌人不是不会写，是**忘了跑**。
这个脚本就是那条防线：跑一次 80 秒，覆盖 12 层（全量多一层契约测试，共 13 层）。

## 用法

    .venv/Scripts/python.exe scripts/check_all.py          # 全跑
    .venv/Scripts/python.exe scripts/check_all.py --fast   # 跳过 e2e（省 1 分钟）

退出码 0 = 全过；非 0 = 有失败（CI 与 pre-push 钩子都靠它判断）。

## 各层各有各的价值（不是凑数）

| 层 | 抓什么 | 耗时 |
|---|---|---|
| `tsc --noEmit` | 类型错误、未使用的 import | ~3 s |
| `npm test` | 前端断言（纯函数 / store / 一致性） | ~6 s |
| `ruff` | Python 语法错误 + **完全未定义**的名字 | ~0.2 s |
| **`--help` 冒烟** | **CLI 构造期的异常**（argparse 配置错、模块级 NameError） | ~2 s |
| `cargo test` | Rust 单测（预检 + 瓦片服务探活） | ~10 s |
| **金字塔体检** | **`--overviews-only` 的参数转发链路**（Rust 拼命令 → 入口分发 → argparse） | ~5 s |
| **多区块选结果** | **同名影像串台**（切回 block A 却读到 block B 的空地，不报错） | ~0.3 s |

> 各层的项数**刻意不写死**：每加一条断言就要来改一遍，忘了就是自检输出里
> 一个假数字（这比不写更糟 —— 看的人会以为测试没跑全）。项数以 `npm test` /
> `cargo test` 自己的输出为准；要看的基线在 `README.md` 里。
| **仓库卫生** | `.gitkeep` 是否仍被 git 跟踪（CI 编译期硬依赖） | ~0.1 s |
| 契约测试 | 127 项 sidecar 契约（R11 失败缓存 / R14 证据图约定 / R12 grid_cell 口径） | ~60 s |

### ⚠️ 为什么还要查 `.gitkeep`（2026-10-21 一天丢两次）

`desktop/runtime/desktop_entry/.gitkeep` 被 `bundle.resources` 的存在性检查与
CI 的干净 clone 同时依赖。它一天内丢过两次：一次是工程师误删，一次是
**打包脚本清理 `desktop\runtime` 时连带删掉，随后 `git add` 把删除一起提交**。

致命的地方在于**本地完全看不出来**：开发机那个目录里有真的 PyInstaller 产物，
`cargo test` 照样过；只有 CI 在干净 clone 上才炸，且报的是 build.rs 里
一句看不出因果的 resources 错误。所以必须有一条"它还在 git 里吗"的廉价断言。

### ⚠️ 关于 ruff 的能力边界（踩过）

外部评审建议用 `ruff check --select F821,F823,E9` 抓 `mask_skip` 那类 bug。
实测**抓不到** —— 因为 `mask_skip` 是"条件分支里赋值、另一分支使用"，
属于**可能未绑定（possibly-unbound）**，不是"未定义名称（undefined name）"。
pyflakes/ruff 不做流分析；要抓它得上 mypy/pyright。

所以这里补了一层**成本更低但有效**的检查：**每个 CLI 脚本都跑一次 `--help`**。
原因是 argparse 在构造期会执行所有 `add_argument`，能暴露：
· `help="...7.9%"` 这种裸百分号（argparse 的 %-格式化 → ValueError）
· 模块级导入错误
· 参数定义处的 NameError
（这层的现实价值：它当场抓出了 `process_image.py --help` 崩溃的真 bug。）

要真正抓 possibly-unbound，未来可以加 `pyright --level basic`（约 3 s），
但它会带出一批存量告警，需要先清债 —— 不在这一轮范围内。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

from check_baseline import resolve_baseline_gaps

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
if not PY.exists():
    PY = Path(sys.executable)  # 兜底：不在 venv 里也能跑

# ---- 每个 CLI 脚本都跑一次 --help（见文件头注释：这层抓的是构造期异常）----
CLI_SCRIPTS = [
    "scripts/process_image.py",
    "scripts/sidecar.py",
    "scripts/tile_server.py",
    "scripts/build_chm.py",
    "scripts/build_forest_mask.py",
    "scripts/build_derived.py",
    "scripts/export_arcgis.py",
    "scripts/apply_forest_mask.py",
    "scripts/planting_points.py",
    "scripts/report_summary.py",
    "scripts/field_companion.py",
    "scripts/change_detect.py",
    "scripts/diag_bundle.py",
    "scripts/eval_validation.py",
    "scripts/audit_alley_vacancy.py",
    "scripts/build_exam_sample.py",
    "scripts/check_all.py",
]


def _which(cmd: str) -> str:
    """Windows 上 npm / npx / cargo 都是 .cmd 或 .exe 包装，直接传裸名字会
    FileNotFoundError。用 shutil.which 解析成真实路径。

    ⚠️ 不用 shell=True：shell 会把参数再解释一遍，路径里带空格（本项目的
       "2. 智" 就有）会碎掉，且错误信息会变成 shell 的而不是命令本身的。
    """
    import shutil

    return shutil.which(cmd) or cmd


def run(cmd: list[str], cwd: Path, label: str, tail: int = 6,
        env: dict | None = None) -> tuple[bool, float]:
    t0 = time.time()
    cmd = [_which(cmd[0]), *cmd[1:]]
    p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env)
    dt = time.time() - t0
    ok = p.returncode == 0
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {label}  ({dt:.1f}s)")
    if not ok:
        out = (p.stdout or "") + (p.stderr or "")
        for line in out.strip().splitlines()[-tail:]:
            print(f"         {line}")
    return ok, dt


def main() -> int:
    ap = argparse.ArgumentParser(description="一键自检")
    ap.add_argument("--fast", action="store_true", help="跳过 e2e 与契约测试")
    args = ap.parse_args()

    results: list[tuple[str, bool, float]] = []

    def rec(label: str, ok: bool, dt: float) -> None:
        results.append((label, ok, dt))

    print("=" * 66)
    print("Forest Gap Detection · 一键自检")
    print("=" * 66)

    # ---- 1. TypeScript 类型 ----
    print("\n[1] 前端类型")
    ok, dt = run(["npx", "tsc", "--noEmit"], ROOT / "desktop", "tsc --noEmit")
    rec("tsc", ok, dt)

    # ---- 2. 前端断言 ----
    print("\n[2] 前端断言")
    # 跑前端估算对账前先按当前 Python 权威逻辑刷新 planting-grid.json（不改交付 GeoJSON），避免基准滞后
    if resolve_baseline_gaps(ROOT) is not None:
        run([str(PY), "scripts/planting_points.py"], ROOT, "刷新 planting-grid.json 基准")
    ok, dt = run(["npm", "test"], ROOT / "desktop", "npm test（前端断言）")
    rec("npm test", ok, dt)

    # ---- 3. Python 静态检查 ----
    print("\n[3] Python 静态检查")
    ok_ruff, dt = run(
        [str(PY), "-m", "ruff", "check", "--select", "F821,F823,E9", "--no-cache",
         "scripts/"],
        ROOT, "ruff（语法 + 未定义名）",
    )
    if not ok_ruff:
        # ruff 没装不算失败 —— CI 里会装，本地不强制
        code = subprocess.run([str(PY), "-m", "ruff", "--version"],
                              capture_output=True).returncode
        if code != 0:
            print("         （ruff 未安装，跳过；pip install ruff 可启用）")
            ok_ruff = True
    rec("ruff", ok_ruff, dt)

    # ---- 4. CLI --help 冒烟（见文件头：抓 argparse 构造期异常）----
    print("\n[4] CLI --help 冒烟")
    bad = []
    t0 = time.time()
    for s in CLI_SCRIPTS:
        p = subprocess.run([str(PY), s, "--help"], cwd=str(ROOT),
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if p.returncode != 0:
            bad.append(s)
            err = (p.stderr or "").strip().splitlines()
            print(f"  [FAIL] {s}")
            for line in err[-3:]:
                print(f"         {line}")
        else:
            print(f"  [OK  ] {s}")
    rec("cli-help", not bad, time.time() - t0)

    # ---- 5. Rust 单测 ----
    print("\n[5] Rust 单测")
    # ⚠️ 必须中和 CARGO_TARGET_DIR：本机可能指向外部目录，
    #    否则会与打包脚本争用同一份 target（踩过：两份 target + 锁文件警告）
    cargo_env = dict(os.environ)
    cargo_env.pop("CARGO_TARGET_DIR", None)
    cargo_cmd = ["cargo", "test", "--message-format=short"]
    ok, dt = run(cargo_cmd, ROOT / "desktop" / "src-tauri", "cargo test（Rust 单测）",
                 env=cargo_env)
    rec("cargo test", ok, dt)

    # ---- 6. 过期判定（纯逻辑，秒级）----
    print("\n[6] 结果过期判定")
    ok, dt = run([str(PY), "scripts/test_stale.py"], ROOT, "test_stale（13 项）")
    rec("stale", ok, dt)

    # ---- 7. 验证集评估脚本（用 fixture 跑一遍，确认能算）----
    print("\n[7] 验证集评估脚本")
    ok, dt = run(
        [str(PY), "scripts/eval_validation.py", "--selftest"],
        ROOT, "eval_validation --selftest",
    )
    rec("eval_validation", ok, dt)
    # C1 考试集抽样（合成数据：排除、配额、权重、可复现）
    ok, dt = run(
        [str(PY), "scripts/build_exam_sample.py", "--selftest"],
        ROOT, "build_exam_sample --selftest（考试集抽样）",
    )
    rec("build_exam_sample", ok, dt)
    # 原始数据位置发现（2026-12-04 起按区块分子文件夹；临时目录合成，不碰真实数据）
    ok, dt = run(
        [str(PY), "scripts/data_paths.py", "--selftest"],
        ROOT, "data_paths --selftest（drone data/<区块>/ 与旧平铺放法都能找到）",
    )
    rec("data_paths", ok, dt)

    # ---- 8. 导入期金字塔体检（迷你 tif 真跑一遍 --overviews-only 转发链路）----
    # 为什么放在这里而不是并进契约测试：它验的是**进程边界上的参数转发**
    # （Rust 拼命令 → desktop_entry 分发 → tile_server 的 argparse），
    # 单元测试与 import 级测试都碰不到；而它只要 5 秒，没理由等到全量跑。
    print("\n[8] 金字塔体检（迷你 tif 真跑转发链路）")
    # 标签里刻意不写断言条数：用例 5 会随"本机有没有 gdaladdo"在跑/跳过之间切换，
    # 写死一个数字迟早与现实不符（详见文件头"项数刻意不写死"那段）。
    ok, dt = run([str(PY), "scripts/test_overviews.py"], ROOT, "test_overviews（转发链路真跑）")
    rec("overviews", ok, dt)

    # ---- 9. 文档合规（HTML 三条红线）----
    print("\n[9] 文档合规")
    ok, dt = run([str(PY), "scripts/check_docs.py"], ROOT, "check_docs（6 个 HTML）")
    rec("docs", ok, dt)

    # ---- 10. 批处理括号安全 ----
    # CI 的 frontend job 跑在 ubuntu 上，cmd 的 if 块解析问题它天生抓不到；
    # 这类坑只在真机上炸（2026-10-20 公司电脑：echo 文本里的 (cargo) 让
    # if/else 双双执行、FG_NEED_RUST 没置位，脚本跳过自动安装直到构建才失败）。
    # 所以静态扫描是唯一防线，必须进本清单。
    print("\n[10] 批处理括号安全")
    ok, dt = run(
        [str(PY), "scripts/check_bat_safety.py"],
        ROOT, "check_bat_safety（7 个 bat）",
    )
    rec("bat-safety", ok, dt)

    # ---- 11. 仓库卫生：占位文件必须仍在 git 里 ----
    # 为什么不能用 Test-Path 判：开发机目录里有真产物，文件在不在都能过；
    # 要问的是"**git 跟踪它吗**"，因为 CI 拿到的是干净 clone。
    print("\n[11] 仓库卫生")
    t0 = time.time()
    keep = "desktop/runtime/desktop_entry/.gitkeep"
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", keep],
        cwd=ROOT, capture_output=True, text=True,
    )
    if tracked.returncode == 0:
        print(f"  [OK  ] {keep} 已被 git 跟踪")
        rec("gitkeep", True, time.time() - t0)
    else:
        print(f"  [FAIL] {keep} 不在 git 里 —— CI 干净 clone 上 tauri-build 会直接失败")
        print("         修法：git checkout <上一个还存在的提交> -- " + keep)
        rec("gitkeep", False, time.time() - t0)

    # ---- 12. 多区块选结果（同名影像不得串台）----
    # 守的是"切回 block A 却看到 block B 的空地"：数字自洽、没有报错，
    # 只有到现场放样才发现坑挖错地方。纯路径判定，秒级，所以进 --fast。
    print("\n[12] 多区块选结果（同名影像不串台）")
    ok, dt = run(
        [str(PY), "scripts/test_block_jobs.py"],
        ROOT, "test_block_jobs（按区块选结果）",
    )
    rec("block-jobs", ok, dt)

    # ---- 12b. 跨瓦片缝合（2026-11-04）----
    # 守的是"同一块空地被瓦片缝切开就算两遍 / 两半各判各的类"（评审文档 10-29 缺陷 A/A′）：
    # 面积虚高 12.6%、块数虚高一倍，数字自洽、不报错。纯合成几何，秒级，进 --fast。
    print("\n[12b] 跨瓦片缝合（一块就是一块、面积不多不少、与瓦片怎么切无关）")
    ok, dt = run(
        [str(PY), "scripts/test_stitch.py"],
        ROOT, "test_stitch（缝合 / 重分类 / 不变性 / 掩膜切开）",
    )
    rec("stitch", ok, dt)

    # ---- 12c. 周期图格网 + 局部相位（2026-11-04）----
    # 守的是"格网与真实树位不相关"（旧网格对齐率 = 随机撒点）：株距 / 方位能从分块相位不同的
    # 点集里恢复，局部相位能对准各自的种植块。纯合成点集，秒级，进 --fast。
    print("\n[12c] 周期图格网 + 局部相位（株距 / 方位 / 分块相位）")
    ok, dt = run([str(PY), "scripts/test_lattice.py"], ROOT,
                 "test_lattice（周期图 / 局部相位 / 随机对照 / 基矢约定）")
    rec("lattice", ok, dt)

    # ---- 12d. R1 株位吸附：Python 自测 + 共用夹具 ----
    # 守的是"交付导出（Python/UTM）与地图预览（TS/局部等距）株位对不上"：
    # Python 曾把连续格坐标各自 round，三角格网上会偏一整个株距。
    # 夹具入库、两端读同一份 JSON，逐点距离必须 < 1 cm。
    print("\n[12d] R1 株位吸附（Python 自测 + 共用夹具校验）")
    t0 = time.time()
    ok1, _ = run([str(PY), "scripts/planting_points.py", "--selftest"], ROOT,
                 "planting_points --selftest（含 R1 最近格点反例）")
    ok2, _ = run([str(PY), "scripts/test_shared_points.py", "--verify"], ROOT,
                 "test_shared_points --verify（夹具与 Python 一致）")
    rec("r1-snap", ok1 and ok2, time.time() - t0)

    # ---- 12e. R13 分单元相位 ----
    # 守的是"大空地腹地仍用全局相位、一半以上放样点没对上树行"：
    # 合成两块相位不同的种植区 + 横跨两者的大空地，要求每半边各自对准本侧格点。
    print("\n[12e] R13 分单元相位（两相位种植块 / 横跨大空地 / 每半边对准本侧）")
    ok, dt = run([str(PY), "scripts/test_cells.py"], ROOT,
                 "test_cells（分单元相位 / 合成对照）")
    rec("cells", ok, dt)

    # ---- 12e2. 工作投影（执行单第 14 节，2026-11-28）----
    # 守的是"检测写死 49 带、放样 / 导出按位置推导，换带后两套坐标混用、放样相位错乱"
    # （反例实测离格点 3.64 m）；以及 ROI 写了别的 UTM 带被当成经纬度。纯合成，秒级，进 --fast。
    print("\n[12e2] 工作投影（按位置选带 / 旧结果按 32649 / ROI 任意 EPSG）")
    ok, dt = run([str(PY), "scripts/test_work_crs.py"], ROOT,
                 "test_work_crs（分带 / grid_crs / 跨带放样 / ROI）")
    rec("work-crs", ok, dt)

    # ---- 12f. CPU 加速等价性（OpenCV 可选后端与纯 SciPy 零像素差异）----
    print("\n[12f] CPU 加速等价性（OpenCV vs SciPy 零精度漂移）")
    ok, dt = run([str(PY), "scripts/test_accel_equiv.py"], ROOT,
                 "test_accel_equiv（OpenCV / 跳过冗余 RGB 逐像素等价）")
    rec("accel-equiv", ok, dt)

    # ---- 12g. 交付报告、热切换瓦片服务、排障诊断包与外业/多期闭环自检 ----
    print("\n[12g] 管理层报告、热切换、诊断包、外业导航与多期变化监测自检")
    t0 = time.time()
    ok_rep, _ = run([str(PY), "scripts/report_summary.py", "--selftest"], ROOT,
                    "report_summary --selftest（含 SVG 总览图 / PDF 打印 / 签核栏）")
    ok_diag, _ = run([str(PY), "scripts/diag_bundle.py", "--selftest"], ROOT,
                     "diag_bundle --selftest（诊断包 .zip 结构校验）")
    ok_hs, _ = run([str(PY), "scripts/test_tile_hotswitch.py"], ROOT,
                   "test_tile_hotswitch（热切换影像 / LRU 句柄 / 瓦片隔离）")
    ok_fc, _ = run([str(PY), "scripts/field_companion.py", "--selftest"], ROOT,
                   "field_companion --selftest（纯离线移动端导航与拍照打卡 HTML）")
    ok_cd, _ = run([str(PY), "scripts/change_detect.py", "--selftest"], ROOT,
                   "change_detect --selftest（多期空间变化分类与补种成活率）")
    rec("report-diag-hs-loop", ok_rep and ok_diag and ok_hs and ok_fc and ok_cd, time.time() - t0)

    # ---- 12h. 本机影像服务加固（执行单 13.2 · P0-2，2026-11-28）----
    # 守的是"浏览器里任意网页都能读本机文件、往任意目录写文件"：令牌 / Host / CORS 白名单 /
    # 415 / 422 不回传字节 / 导出目录限制 / 外壳专用接口。起真 HTTP 服务，秒级，进 --fast。
    print("\n[12h] 本机影像服务加固（令牌 / Host / CORS / 422 / 路径限制）")
    ok, dt = run([str(PY), "scripts/test_tile_security.py"], ROOT,
                 "test_tile_security（13.2 验收 + 开发端口来源，37 项）")
    rec("tile-security", ok, dt)

    # ---- 12j. 交付基线与验证集样本一致性（执行单 15.9 ②，2026-12-02）----
    # 守的是"两台电脑的 output/_baseline 是不同文件、却都叫基线"（12-01 实际发生：MSI 1,258 块 /
    # 54BJ862 1,655 块）：样本文件记录了基线指纹，这里核对指纹、编号、类别与代表点。
    # 本机没有基线时只提示跳过。秒级，进 --fast。
    print("\n[12j] 交付基线与验证集样本一致性（指纹 / 编号 / 类别 / 代表点）")
    ok, dt = run([str(PY), "scripts/check_baseline.py"], ROOT,
                 "check_baseline（本机基线是当前基线，各样本对照自己抽自的基线）")
    rec("baseline", ok, dt)

    # ---- 12i. P2 缓存 / 相位 / 网格往返 / 分辨率换算回归（R5/R6/R7/R15/R16/O1）----
    print("\n[12i] P2 缓存指纹、--grid-from 局部相位与往返回归")
    ok, dt = run([str(PY), "scripts/test_p2_fixes.py"], ROOT,
                 "test_p2_fixes（R5 / R6 / R7 / R15 / R16 / O1）")
    rec("p2-fixes", ok, dt)

    # ---- 12k. Phase 1 混龄自动 CHM + 护叶/幼苗恢复 & Layer 3 平坦光滑泥水补检 ----
    print("\n[12k] Phase 1 Layer 0 自动混龄 CHM + Layer 3 泥水补检回归")
    ok, dt = run([str(PY), "scripts/test_phase1_layer0_3.py"], ROOT,
                 "test_phase1_layer0_3（ChmThresholdField / 护叶与幼苗 / 泥水补检）")
    rec("phase1-layer0-3", ok, dt)

    # ---- 12l. Phase 2 Layer 1 幼龄/混龄树位占领半径封缝 ----
    print("\n[12l] Phase 2 Layer 1 活树占领半径封缝回归")
    ok, dt = run([str(PY), "scripts/test_phase2_layer1.py"], ROOT,
                 "test_phase2_layer1（孤立幼树 / 成串中轴 / 成熟零膨胀 / 跨瓦片零接缝）")
    rec("phase2-layer1", ok, dt)

    # ---- 12m. Phase 3 Layer 2 点锚定矢量裁剪与多单元预计算加速 ----
    print("\n[12m] Phase 3 Layer 2 点锚定矢量裁剪回归")
    ok, dt = run([str(PY), "scripts/test_phase3_layer2.py"], ROOT,
                 "test_phase3_layer2（哑铃拆块 / 剪余翼 / 幂等 / 多单元 / 基线保点）")
    rec("phase3-layer2", ok, dt)

    # ---- 12o. 人工分区 · 排除区（ADR 0001，MVP 第 1 片）----
    # 守的是"不画分区结果逐字不变、排除区里不留成片可种空地、读分区文件不把不认识的类型当排除区"。
    # （12n 留给批次 2 的道路 / 杂草带 / 水渠回归，见批次 2 交接 Step 3。）纯合成几何，秒级，进 --fast。
    print("\n[12o] 人工分区 · 排除区回归")
    ok, dt = run([str(PY), "scripts/test_zones.py"], ROOT,
                 "test_zones（读分区 / 不画不变 / 区内不留可种空地 / 来源标注）")
    rec("zones", ok, dt)

    # ---- 12p. YOLO26 视觉树心安全区引擎 + GPS 小苗 KML 回归（ADR 0002，Slice B2/B3）----
    # 守的是"健康林零误报、缺株精准扣空地、无 CHM 也能拟合树阵网格、多区块小苗 KML 自动裁切、与 A3 分区联动"。
    # 纯合成几何，秒级，进 --fast。
    print("\n[12p] YOLO26 树心安全区与 GPS 小苗 KML 回归")
    t0 = time.time()
    ok1, _ = run([str(PY), "scripts/test_yolo26_engine.py"], ROOT,
                 "test_yolo26_engine（安全半径 / 缺株空地 / 树心网格 / A3 分区 / 森林开关）")
    ok2, _ = run([str(PY), "scripts/seedling_kml.py", "--selftest"], ROOT,
                 "seedling_kml --selftest（Garmin KML/KMZ/GeoJSON 解析与多区块自动裁切）")
    rec("yolo26-engine", ok1 and ok2, time.time() - t0)

    # ---- 13. 契约测试 ----
    if not args.fast:
        print("\n[13] 契约测试")
        ok, dt = run([str(PY), "scripts/test_sidecar_contract.py"], ROOT,
                     "test_sidecar_contract（127 项）")
        rec("contract", ok, dt)

        print("\n[14] 端到端导出链路（/gaps + /export + 换批次）")
        if resolve_baseline_gaps(ROOT) is not None:
            ok_e2e, dt_e2e = run(
                [str(PY), "desktop/tests/e2e/e2e_export_bundle.py"],
                ROOT,
                "e2e_export_bundle（基线动态期望）",
            )
            rec("e2e-export", ok_e2e, dt_e2e)
        else:
            print("  [SKIP] 无基线交付文件，跳过端到端导出测试")
            rec("e2e-export", True, 0.0)

    # ---- 汇总 ----
    total = sum(dt for _, _, dt in results)
    failed = [label for label, ok, _ in results if not ok]
    print("\n" + "=" * 66)
    if failed:
        print(f"❌ {len(failed)} 项失败：{', '.join(failed)}   （共 {total:.1f}s）")
        return 1
    print(f"✅ 全部通过 · {len(results)} 个检查 · {total:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
