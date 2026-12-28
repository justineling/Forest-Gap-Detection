# -*- coding: utf-8 -*-
"""桌面端原型的本地瓦片 / 辅助服务（**零新依赖**：标准库 + rasterio）。

按 `docs/01-需求与架构/桌面端交互需求与实现映射.md` §0.2 的裁定：
- 算法主链路仍走 stdio NDJSON sidecar（`scripts/sidecar.py`），**不走 HTTP**；
- 只有「浏览器必须用 HTTP 取的东西」才开这个端点：影像瓦片、元数据、
  读取最近一次检测结果、导出。

提供：
    GET  /meta                     影像元数据（外接框 / CRS / 分辨率 / 建议缩放级）
    GET  /tiles/{z}/{x}/{y}.png    XYZ 瓦片（Web Mercator）
    GET  /gaps                     最近一次检测结果 GeoJSON（含算法网格锚点）
    GET  /planting-points?clearance=0.5   补种点位（Python/UTM 权威结算）
    POST /export                   把前端编辑后的要素导出为 geojson / csv / kml

用法：
    .venv/Scripts/python.exe scripts/tile_server.py
    # 换影像 / 换端口
    .venv/Scripts/python.exe scripts/tile_server.py --source "drone data/WGR17-002.tif" --port 8765

⚠️ 本影像**没有金字塔（overviews 为空）**，若直接让 GDAL 自己算源窗口，
   低缩放级会尝试整幅读取（47k×44k×3 ≈ 6 GB）而爆内存。
   因此这里自己做「窗口抽取 + 降采样读」，把内存钉死在几百 KB 级。
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.transform import from_bounds as transform_from_bounds
from rasterio.warp import reproject, transform_bounds

ROOT = Path(__file__).resolve().parent.parent


def data_root() -> Path:
    """可写数据根：优先 FGD_DATA_ROOT，冻结态取 cwd（Rust 已切到数据根），开发态回退 ROOT。"""
    env = os.environ.get("FGD_DATA_ROOT", "").strip()
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        return Path.cwd()
    return ROOT

TILE_SIZE = 256
# 每次服务启动生成随机标识，配合 (source_gen, mtime_ns, size) 构成瓦片内容指纹，
# 防止开启浏览器缓存后跨进程重启“s1 撞 s1”显示成上一幅影像的旧瓦片。
_SERVER_BOOT_TAG = secrets.token_hex(4)
# 区块名（job）长度上限，必须与 `desktop/src-tauri/src/lib.rs` 的 JOB_MAX_LEN 一致
JOB_MAX_LEN = 40
# 同名影像的候选名上限（`job`、`job-2` … `job-99`），与 Rust 的 JOB_MAX_TRIES 一致。
#
# ⚠️ 两边必须同值：Rust 负责**分配**名字（第 15 个同名影像拿到 `job-15`），
#    这里负责**找回**名字。上限不一样就会出现"Rust 写了 job-15、Python 只找到
#    job-9"，症状又是"检测成功了但界面没有空地"。
JOB_MAX_TRIES = 99
WEB_MERCATOR = "EPSG:3857"


# --------------------------------------------------------------------------
# 本机服务加固（执行单 13.2 · P0-2，2026-11-28）
#
# 服务只听 127.0.0.1，但浏览器里打开的**任何网页**都能向它发请求。加固前：
# CORS 是 `*`、POST 不鉴权且不看 Content-Type（text/plain 不触发预检），
# 于是网页可以 /switch-source 把 gaps 指向任意本机文件、再 GET /gaps 读回原始字节，
# 或 /export 往任意目录写文件。现在五层：
#   1. 会话令牌：每个请求（OPTIONS 除外）带 `X-FGD-Token`，常量时间比较，不符 401。
#      令牌只经环境变量传入、只放请求头，**绝不进 URL 与日志**。
#      `/switch-source` 与 `/allow-root` 只有 Rust 外壳能调，另需 `X-FGD-Admin`。
#   2. Host 头只认 127.0.0.1 / localhost / [::1]（防 DNS 重绑定），不符 403。
#   3. CORS 白名单：只给桌面端自身来源回显 Allow-Origin；POST 必须 application/json，否则 415。
#   4. /gaps 解析失败返回 422，不回传文件字节；gaps 只接受 .geojson / .json。
#   5. /export 的 outdir 必须在允许的根目录内（规范化后比较，消掉 .. 与大小写差异），否则 403。
# **没有"关闭鉴权"的开关。**
# --------------------------------------------------------------------------
TOKEN_ENV = "FGD_TOKEN"
ADMIN_TOKEN_ENV = "FGD_ADMIN_TOKEN"
ALLOWED_ROOTS_ENV = "FGD_ALLOWED_ROOTS"
TOKEN_HEADER = "X-FGD-Token"
ADMIN_HEADER = "X-FGD-Admin"
ALLOWED_ORIGINS = frozenset({
    "http://tauri.localhost",   # Tauri 2 / Windows 打包态
    "tauri://localhost",        # Tauri 2 / macOS、Linux
    "http://localhost:5173",    # 开发模式（vite）
})
# 开发模式的前端端口不一定是 5173：`1. 启动桌面端.bat` 在 5173 被占时依次换 5174~5199
# （`_环境准备.bat pick_port 5173 27`），并用临时 tauri 配置把 devUrl 一起改掉。
# ⚠️ 白名单只写 5173 时，换了端口的开发窗口**每个请求的预检都拿不到 Allow-Origin**，
#    第 ① 步卡在"正在加载影像"直到 120 秒超时，服务端日志只有一串 `OPTIONS /meta 204`
#    （2026-12-05 实际发生：另一个 vite 占着 5173）。两边的范围要一起改。
DEV_ORIGIN_HOST = "http://localhost:"
DEV_ORIGIN_PORTS = range(5173, 5200)


def origin_allowed(origin: str) -> bool:
    """这个来源能不能拿到 CORS 放行：桌面端自身来源，或开发模式的 localhost:5173~5199。"""
    if origin in ALLOWED_ORIGINS:
        return True
    if not origin.startswith(DEV_ORIGIN_HOST):
        return False
    port = origin[len(DEV_ORIGIN_HOST):]
    # 只认浏览器真实会发的十进制写法（"05174"、"5174/"、"5174.evil" 都不算）
    return port.isascii() and port.isdigit() and str(int(port)) == port \
        and int(port) in DEV_ORIGIN_PORTS
ALLOWED_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
GAPS_SUFFIXES = (".geojson", ".json")


class GapsUnreadable(ValueError):
    """结果文件不是合法 JSON：/gaps 返回 422，且**不回传文件内容**。"""


def _strip_verbatim(s: str) -> str:
    r"""去掉 Windows 的扩展长度前缀：``\\?\D:\x`` → ``D:\x``，``\\?\UNC\srv\share`` → ``\\srv\share``。

    Rust 的 ``std::fs::canonicalize`` 在 Windows 上一律返回带 ``\\?\`` 的路径，外壳把它原样
    交给检测（写进结果的 ``inputs_snapshot.image.path``）和瓦片服务。Python 的
    ``realpath`` / ``resolve`` **不会**去掉这个前缀，于是同一个文件的两种写法比较时被判成
    "不是同一张影像"：桌面端跑出的结果被当成别的区块的，地图上显示"未找到检测结果"
    （2026-12-05 实际发生）。所有路径比较都先过这一步。
    """
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def _canon(p: object) -> str:
    """规范绝对路径：展开 ~、解析 .. 与符号链接，Windows 下统一大小写、去掉扩展长度前缀。"""
    return os.path.normcase(_strip_verbatim(os.path.realpath(os.path.expanduser(str(p)))))


def _within(child: str, root: str) -> bool:
    try:
        return os.path.commonpath([child, root]) == root
    except ValueError:      # 不同盘符
        return False


class _Auth:
    """令牌与允许根目录（进程级，测试可用 configure_auth 重设）。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.token = ""
        self.admin_token = ""
        self.roots: list[str] = []

    def roots_snapshot(self) -> list[str]:
        with self.lock:
            return list(self.roots)

    def add_root(self, p: object) -> str:
        c = _canon(p)
        with self.lock:
            if c not in self.roots:
                self.roots.append(c)
        return c


AUTH = _Auth()


def configure_auth(token: str | None = None, admin_token: str | None = None,
                   roots: list | None = None) -> tuple[str, str]:
    """设置令牌与允许根。没给令牌时自己生成（单独用命令行启动时）。返回 (token, admin_token)。"""
    import secrets
    AUTH.token = token or secrets.token_hex(16)            # 128 位
    AUTH.admin_token = admin_token or secrets.token_hex(16)
    with AUTH.lock:
        AUTH.roots = []
    for r in (roots if roots is not None else _default_roots()):
        if r:
            AUTH.add_root(r)
    return AUTH.token, AUTH.admin_token


def _default_roots() -> list:
    """应用自己的数据根（打包态是可写工作目录，开发态是仓库根）+ 外壳传来的额外根。"""
    extra = [s for s in os.environ.get(ALLOWED_ROOTS_ENV, "").split(os.pathsep) if s.strip()]
    return [data_root(), ROOT, Path.cwd(), *extra]


def path_allowed(p: object) -> bool:
    c = _canon(p)
    return any(_within(c, r) for r in AUTH.roots_snapshot())


def _host_ok(host_header: str | None, port: int) -> bool:
    h = (host_header or "").strip().lower()
    if not h:
        return False
    if h.startswith("["):                       # [::1] 或 [::1]:port
        name, _, rest = h.partition("]")
        name += "]"
        port_s = rest[1:] if rest.startswith(":") else ""
    else:
        name, _, port_s = h.partition(":")
    if name not in ALLOWED_HOSTNAMES:
        return False
    return port_s == "" or port_s == str(port)


def _token_ok(given: str | None, expected: str) -> bool:
    import hmac
    if not expected or not given:
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))
WGS84 = "EPSG:4326"
R_EARTH = 6378137.0

# 建金字塔要多少额外磁盘（相对原图体积的倍数）。
#
# 实测：3.48 GB 的影像就地写入 overviews 后变成 4.66 GB —— **涨 34%**。
# 三条路径按同一个实测比例估算：
#   ovr     = 0.34x（外置文件，压缩比与内部金字塔同一量级）
#   inplace = 0.34x（直接写进原图，就是上面那次实测）
#   copy    = 1.34x（副本 1x + 写进副本的 overviews 0.34x），取 1.5x 留余量
#
# 为什么必须估准而不是"写的时候再说"：
#   - inplace 不可逆，空间不足时写到一半失败会毁掉用户原图；
#   - copy 空间不足会让用户白等几分钟才发现失败。
# 预检（overview_plan）与实际执行（ensure_overviews）**必须用同一个常量** ——
# 两边算法不一致会出现"预检说够、点下去立刻被拦"的错位。
OVR_SPACE_FACTOR = 1.5

# 原始数据优先从仓库内按区块分子文件夹（drone data/WGR17/）与环境变量读取；保留旧平铺兼容。
SOURCE_CANDIDATES = [
    *([Path(os.environ["FGD_WGR17_TIF"])] if os.environ.get("FGD_WGR17_TIF") else []),
    ROOT / "drone data" / "WGR17" / "WGR17.tif",
    ROOT / "drone data" / "WGR17-002.tif",
    ROOT / "drone data" / "WGR17.tif",
]


# --------------------------------------------------------------------------
# 检测结果发现
# --------------------------------------------------------------------------
# ⚠️ 为什么不能写死文件名（`wgr17-final-gaps.geojson` 这类）：
#   产物名由前端传的 `job` 决定（当前是 `wgr17-desktop-gaps.geojson`），
#   换一个 job 名、换一台机器、或者打包态（ROOT 指向 py-runtime/desktop_entry，
#   那里根本没有 output/）就永远对不上 —— 实测症状是"检测成功了 1,762 个要素
#   在磁盘上，界面却报没有空地"。所以改成按名字特征 + mtime 发现。
def gaps_search_dirs(source: Path | None) -> list[Path]:
    """找结果文件的候选目录，**按优先级**去重（同目录只算一次）。

    ① 影像同目录（用户把一套数据放一起时命中）
    ② 影像目录下的 `output/`（本项目约定）
    ③ 仓库根 `output/`（开发态）
    ④ 进程工作目录下的 `output/`（打包态 cwd 是数据根，这里才有产物）
    """
    cands: list[Path] = []
    if source is not None:
        src = Path(source)
        cands.append(src.parent)
        cands.append(src.parent / "output")
    cands.append(data_root() / "output")
    cands.append(ROOT / "output")
    cands.append(Path.cwd() / "output")

    out: list[Path] = []
    seen: set[str] = set()
    for d in cands:
        try:
            key = str(d.resolve())
        except OSError:
            key = str(d)
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


def sanitize_job(raw: str) -> str:
    """文件名 stem → 可安全用作目录名的区块名（与 Rust 侧 `job_id_for` **同一套规则**）。

    两处必须逐字一致：Rust 用它决定**写**哪个文件，这里用它决定**读**哪个文件。
    规则不一致的后果是"检测明明成功了（要素在磁盘上），界面却说没有空地" ——
    这个故障在历史上真实发生过，代价是一整轮现场排查。

    规则：小写 → `[a-z0-9._-]` 之外换成 `-` → 折叠连续 `-` → 去首尾 `-`
          → 空串兜底 `block` → 截到 `JOB_MAX_LEN` 个字符。
    """
    out: list[str] = []
    last_dash = False
    for ch in raw.lower():
        keep = ch.isascii() and (ch.isalnum() or ch in "._-")
        if keep and not (ch == "-" and last_dash):
            out.append(ch)
            last_dash = ch == "-"
        elif not keep and not last_dash:
            out.append("-")
            last_dash = True
    s = "".join(out).strip("-")[:JOB_MAX_LEN].strip("-")
    return s or "block"


def job_id_for(source: Path | None) -> str | None:
    """这张影像的区块名（`None` = 没有影像，算不出来）。"""
    if source is None:
        return None
    return sanitize_job(Path(source).stem)


def _result_source_image(p: Path) -> str | None:
    """读结果文件里的 `source_image`（影像文件名）；读不出来返回 None。

    只读前 256 KB：这个字段在 JSON 最外层前半段，而结果文件有 15 MB
    （`features` 才是体积所在），为一次名字比对读整份不值。
    """
    try:
        with p.open("rb") as f:
            head = f.read(256 * 1024).decode("utf-8", "replace")
    except OSError:
        return None
    m = re.search(r'"source_image"\s*:\s*"([^"]*)"', head)
    return m.group(1) if m else None


def _result_source_path(p: Path) -> str | None:
    """读结果文件里记的影像**完整路径**（`inputs_snapshot.image.path`）。

    为什么需要它（同名影像）：`source_image` 只有文件名，而用户完全可能有
    `区块A/WGR17-002.tif` 与 `区块B/WGR17-002.tif` 两个区块 —— 只比文件名
    会把它们当成同一张，于是 B 的影像上画出 A 的空地。

    与 Rust 的 `gaps_source_path` 逐字对应（先找 `inputs_snapshot`，再找
    其中的 `image`，再取 `path`），两边判据必须一致。
    """
    try:
        with p.open("rb") as f:
            head = f.read(256 * 1024).decode("utf-8", "replace")
    except OSError:
        return None
    i1 = head.find('"inputs_snapshot"')
    if i1 < 0:
        return None
    tail = head[i1:]
    i2 = tail.find('"image"')
    if i2 < 0:
        return None
    tail = tail[i2:]
    m = re.search(r'"path"\s*:\s*"((?:[^"\\]|\\.)*)"', tail)
    if not m:
        return None
    # JSON 里反斜杠是转义过的（Windows 路径会写成 `D:\\data\\a.tif`）
    return m.group(1).replace("\\\\", "\\")


def _same_file_path(a: Path, b: Path) -> bool:
    """两个路径是否指向同一个文件（与 Rust 的 `same_file_path` 同语义）。

    能规范化就比规范化结果（Windows 上顺带消掉大小写差异和扩展长度前缀），
    规范化失败就退化成规范化绝对路径的字符串比较 —— 保守方向是"判不同"。
    """
    try:
        ra = os.path.normcase(_strip_verbatim(str(Path(a).resolve(strict=False))))
        rb = os.path.normcase(_strip_verbatim(str(Path(b).resolve(strict=False))))
        return ra == rb
    except OSError:
        return os.path.normcase(_strip_verbatim(os.path.abspath(str(a)))) == os.path.normcase(
            _strip_verbatim(os.path.abspath(str(b)))
        )


def gaps_owner(p: Path, source: Path | None) -> str:
    """这份结果**属于谁**：`own` / `foreign` / `unknown`（三态，不是布尔）。

    为什么必须三态：两种调用方对"读不出元数据"的期望正好相反 ——

    · `job_gaps_path` / 自动发现：宁可不认（unknown → 当 foreign）。
      认错了 = 别人的空地画在你的影像上，不报错、数字自洽，最危险。
    · 用户在向导里**亲手指定**的结果文件：必须认。
      那可能是同事给的、或手工整理过的 geojson，本来就没有我们的元数据；
      当 foreign 拒掉会变成"我选了文件却不生效"。

    判据强度（与 Rust 的 `gaps_belongs_to` 依次退化一致）：
      1. `inputs_snapshot.image.path`（完整路径）**且那个路径还在** → 决定性
      2. 记录的路径已经不存在（影像被挪走/改名/换盘）→ 退回文件名
      3. `source_image`（文件名）—— 老结果没有快照时用
      4. 都没有 → `unknown`

    ⚠️ 第 2 条（2026-10-24 修，与 Rust 同步）：以前只有第 1 条，用户把影像
    从 `D:/A/x.tif` 挪到 `E:/B/x.tif` 后，记录里的旧路径 resolve 出来还在（但不存在）
    → 判 foreign → 旧结果成孤儿、白跑 6 分钟。影像挪走时"同名"是唯一还剩的证据。

    ⚠️ 为什么不干脆"job 名相同即 own"：那会把同名双区块
    （`区块A/WGR17-002.tif` 与 `区块B/WGR17-002.tif`）判穿 ——
    B 认领 A 的结果，A 的影像上画 B 的空地。只在记录路径失效时才退到文件名。
    """
    if source is None:
        return "own"
    rec_path = _result_source_path(p)
    if rec_path and rec_path.strip():
        rec = Path(rec_path.strip())
        if rec.exists():
            return "own" if _same_file_path(rec, Path(source)) else "foreign"
        # 影像已被移动 → 退到文件名
        name = _result_source_image(p) or rec.name
        if not name or not name.strip():
            return "unknown"
        return "own" if name.strip().lower() == Path(source).name.lower() else "foreign"
    rec = _result_source_image(p)
    if rec is None:
        return "unknown"
    return "own" if rec.strip().lower() == Path(source).name.lower() else "foreign"


def gaps_belongs_to(p: Path, source: Path | None) -> bool:
    """这份结果是不是**当前影像**跑出来的（保守版：`unknown` 也算"不是"）。

    为什么要判（多区块的安全阀）：`output/` 下会同时躺着几个区块的结果。
    只按 mtime 取最新的话，用户切回 block A 时会读到 block B 的结果 ——
    地图上是 A 的影像配 B 的空地，数字自洽、没有报错，是最危险的一种错。

    没有影像（`source is None`，服务还没起来）→ 不拦，保持旧行为。
    """
    return gaps_owner(p, source) == "own"


def job_gaps_path(source: Path | None, job: str | None) -> Path | None:
    """本区块自己的结果 `output/<候选>-gaps.geojson`（**存在且属于这张影像**才返回）。

    为什么需要它（多区块的核心）：`output/` 下会同时躺着
    `block-a-gaps.geojson` 与 `block-b-gaps.geojson`。
    只按 mtime 取最新的话，用户切回 block A 会读到 block B 的结果 ——
    地图上是 A 的影像配 B 的空地，数字自洽、没有报错，是最危险的一种错。

    ⚠️ 候选名必须**与 Rust 的冲突消解同规则**：`job`、`job-2`、`job-3`…
    （Rust 侧是 `job_id_for_output`）。只在 `job` 上找是不够的 ——
    两张影像同名时（`区块A/WGR17-002.tif` 与 `区块B/WGR17-002.tif`），
    Rust 给 B 算出的名字是 `wgr17-002-2`，只找 `wgr17-002-gaps.geojson`
    会命中 **A 的** 结果，于是 B 的影像上画 A 的空地。

    每个候选都要过 `gaps_belongs_to`：名字对上但内容属于别人 → 继续往后试。
    """
    if not job:
        return None
    dirs = gaps_search_dirs(source)
    for n in range(1, JOB_MAX_TRIES + 1):
        cand = job if n == 1 else f"{job}-{n}"
        for d in dirs:
            for p in (d / cand / f"{cand}-gaps.geojson", d / f"{cand}-gaps.geojson"):
                try:
                    if p.is_file() and gaps_belongs_to(p, source):
                        return p
                except OSError:
                    continue
    return None


def export_outdir(raw_out: object, job: str | None, root: Path | None = None) -> Path:
    """算出交付包该落在哪个目录 —— **永远**带上区块名那一层。

    ## 为什么"用户自己选了目录"也还要再分一层

    交付包里的文件名是**固定的**（`gaps-all-wgs84.geojson` / `gaps-all.kml` /
    `补种勘察一页报告.html` …）。两块导出到同一个目录时，block B 会把 block A
    的交付包**整个盖掉，而且不报错** —— 用户拿到的"上一批"其实是这一批，
    到现场才发现放样点错了一片。这类"看起来正常"的错是本项目最贵的。

    而"用户选了目录"不是罕见分支：前端 `useAppStore` 会记住上次选的导出目录，
    所以**第二次导出之后的常态**就是带着 `outdir` 进来。因此这里不能把 outdir
    当成"整份交付包的落点"，只能当成**父目录**，再拼一级 `<区块>/`。

    唯一例外：outdir 的**末段已经是这个区块名**（用户手动指到 `.../wgr17-002`）
    → 说明他自己分好了，不再套娃（否则会出现 `wgr17-002/wgr17-002/`）。

    参数：
        raw_out: 前端传来的 `outdir`（可能是空串 / None / 非字符串脏值）
        job:     当前区块名（`None` → 用 `block`）
        root:    解析相对路径的基准（默认模块级 `ROOT`，测试会替换它做隔离）

    返回：绝对路径（不做 mkdir，由 `export_bundle` 负责）。
    """
    base = data_root() if root is None else root
    block = sanitize_job(job or "")
    if not isinstance(raw_out, str) or not raw_out.strip():
        # 没选目录 → 默认 `output/<区块>/export/`
        return base / "output" / block / "export"
    d = Path(raw_out.strip())
    if not d.is_absolute():
        d = base / d
    # 末段已经是区块名（大小写不敏感：Windows 用户可能手打大写）→ 不套娃
    if d.name.lower() == block.lower():
        return d
    return d / block


def discover_gaps(source: Path | None) -> Path | None:
    """在候选目录里找**最新的** `*gaps*.geojson`（按 mtime）。

    为什么用"名字含 gaps"而不是后缀通配：`output/` 里同时躺着
    `forest-mask-*.geojson`（森林掩膜）、`ab-w1.geojson`（A/B 试验）等
    一堆 geojson，拿错一个会把掩膜当成空地展示 —— 比报错糟糕得多。
    """
    best: tuple[int, Path] | None = None

    def _consider(p: Path) -> None:
        nonlocal best
        name = p.name.lower()
        if "gaps" not in name or not name.endswith(".geojson"):
            return
        try:
            if not p.is_file():
                return
            mtime_ns = p.stat().st_mtime_ns
        except OSError:
            return
        if best is None or mtime_ns > best[0]:
            best = (mtime_ns, p)

    for d in gaps_search_dirs(source):
        try:
            if not d.is_dir():
                continue
            entries = list(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if p.is_file():
                _consider(p)
            elif p.is_dir():
                lname = p.name.lower()
                if lname.startswith((".", "_")) or lname in (
                    "change-compare",
                    "caches",
                    "jobs",
                    "desktop-export",
                    "arcgis",
                ):
                    continue
                try:
                    for sp in p.iterdir():
                        if sp.is_file():
                            _consider(sp)
                except OSError:
                    continue
    return best[1] if best else None


def _file_sig(p: Path) -> tuple[str, int, int] | None:
    """缓存签名 `(绝对路径, mtime_ns, size)`；文件不在时返回 None。"""
    try:
        st = p.stat()
    except OSError:
        return None
    return (str(p), st.st_mtime_ns, st.st_size)


def _stale_warnings(obj: dict) -> list[str]:
    """检查「这份结果是不是用旧的高度图 / 分割图算的」。

    ## 为什么需要

    换园区时的正常流程是：生成高度图（40 秒）→ 重跑检测（6 分钟）→ 导出。
    但用户很容易漏掉第二步 —— 生成完直接去导出了。

    这时报告里的株数是**按旧 CHM 算的**，而界面上：
    · 数字自洽（块数、面积、株数都对应同一份旧结果）
    · 报告完整（没有缺字段、没有空值）
    · 没有任何报错

    只有到现场才发现坑挖错了地方。这类"看起来正常"的错是最贵的。

    ## 判据

    结果里存了 `inputs_snapshot`（每个输入文件的 mtime + size）。
    如果磁盘上当前文件的 mtime **比结果里记的新**，说明换过了。

    只报不拦 —— 用户可能是故意的（比如只想看旧结果）。
    """
    snap = obj.get("inputs_snapshot")
    if not isinstance(snap, dict):
        # 老结果没有这份快照。**不能**当成"过期"（会产生假警报），
        # 但也说不了"没问题" —— 所以静默跳过。
        return []

    names = {
        "chm": "高度图（chm.tif）",
        "segment": "语义分割（segment.tif）",
        "forest_mask": "林地边界（forest-mask）",
        "image": "正射影像",
    }
    out: list[str] = []
    for key, label in names.items():
        rec = snap.get(key)
        if not isinstance(rec, dict):
            continue
        p = Path(str(rec.get("path") or ""))
        if not p.exists():
            continue
        old_mtime = int(rec.get("mtime") or 0)
        try:
            now_mtime = int(p.stat().st_mtime)
        except OSError:
            continue
        # 留 2 秒容差：文件系统时间戳粒度 + 复制时的 mtime 抖动
        if now_mtime - old_mtime > 2:
            out.append(
                f"{label} 在本次检测之后更新过 —— 当前结果是按旧版本算的，"
                f"建议重新运行检测"
            )
    return out


def _mtime_ns(p: Path) -> int:
    """文件 mtime（纳秒）；读不到当 0（= 最旧），不抛错。"""
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return 0


# --------------------------------------------------------------------------
# 瓦片数学
# --------------------------------------------------------------------------
def tile_bounds_wgs84(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """XYZ 瓦片 → (west, south, east, north)，WGS84 经纬度。"""
    n = 2 ** z
    west = x / n * 360.0 - 180.0
    east = (x + 1) / n * 360.0 - 180.0

    def lat(yy: int) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yy / n))))

    north = lat(y)
    south = lat(y + 1)
    return west, south, east, north


def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    lat = max(min(lat, 85.05112878), -85.05112878)
    mx = lon * math.pi / 180.0 * R_EARTH
    my = math.log(math.tan(math.pi / 4.0 + lat * math.pi / 360.0)) * R_EARTH
    return mx, my


# --------------------------------------------------------------------------
# 服务
# --------------------------------------------------------------------------
class TileServer:
    def __init__(
        self,
        source: Path,
        gaps: Path | None,
        cache_size: int = 512,
        gaps_locked: bool = False,
    ):
        self.source = source
        # 用户/宿主显式指定的结果文件（`--gaps`）。**不是**最终生效值：
        # 每次 `/gaps` 请求都会再确认一次"它还是不是最新的"，见 _pick_gaps。
        self.gaps_explicit = gaps
        self.gaps_path = gaps
        # `--gaps-locked`：宿主（Rust）已经替我们算好了"当前区块该用哪份结果"，
        # 这个模式下**不再自己发现**（不扫目录、不比 mtime）。
        #
        # 为什么要有它（2026-10-24 审计 D 条）：路径解析以前有三份实现
        # （Rust / Python / 前端），已经漂移过 —— 搜索目录数不一样、兜底判据不一样。
        # 现在口径是"Rust 一份，Python 只负责按给定路径读"。
        # 锁定失效（文件被删 / 被换成别人的）时**自愈解锁**，退回自动发现，
        # 否则删掉结果再重跑就会永远读不到新结果。
        self.gaps_locked = bool(gaps_locked) and gaps is not None
        # 用户"指定这一刻"的时间戳（服务启动 ≈ 用户刚选了文件，因为
        # `set_data_paths` 会重启服务）。
        #
        # ⚠️ 为什么需要它：以前只比"文件 mtime 谁大"。但**用户选文件的时间**
        #    和**文件自身的时间**是两回事 —— 用户主动去回看一个旧批次时，
        #    目录里更新的试验文件会把他选的那份静默顶掉。
        #
        #    危害不只是"块数变了"：`/export` 的 `planting_grid` 取自这里
        #    （要素来自前端 POST，网格来自本文件），所以串批次时**块数完全正确、
        #    但放样点位的网格是另一批的** —— 实测 3,691 → 3,713 点，首点坐标也漂。
        #    交付物看着正常、坑挖错地方，且用户看不出来。这是交付级错误。
        #
        #    规则：只有**比"指定时刻"更新**的文件才允许接管。
        #    · 检测完写的新结果（mtime 更新）→ 接管 ✅（自动刷新不能被弄坏）
        #    · 仓库里历史试验残留（mtime 更旧）→ 不再抢 ✅
        self.gaps_explicit_at_ns: int | None = int(time.time() * 1e9) if gaps is not None else None
        # 热切换代际号 + 按 (source_key, z, x, y) 隔离的瓦片 LRU 缓存：
        # 切到块 B 再切回块 A 时，A 的已渲染瓦片与打开句柄仍在缓存池中，实现毫秒级秒切。
        self._source_gen: int = 1
        self._source_key: str = str(source)
        self._tile_v: str = self._compute_tile_v(source, self._source_gen)
        self.cache: OrderedDict[tuple[str, int, int, int], bytes] = OrderedDict()
        self.cache_size = cache_size
        self.lock = threading.Lock()
        # 限制并发实时渲染线程数：检测期间多进程抢核时避免数十个瓦片同时重投影打满 CPU
        self._render_sem = threading.BoundedSemaphore(max(2, min(4, os.cpu_count() or 2)))
        self._ds = None
        self._meta: dict | None = None
        self._gaps_cache: bytes | None = None
        # 缓存签名 (path, mtime_ns, size)：文件被重写但路径没变时也要失效
        self._gaps_sig: tuple[str, int, int] | None = None
        self._gaps_obj: dict | None = None
        self._gaps_obj_sig: tuple[str, int, int] | None = None
        self._pp_cache: dict[tuple[float, float, int], bytes] = {}
        # 结果文件是**每次请求**都要校验的（懒发现），而 /gaps 与
        # /planting-points 可能并发进来 —— 用一把独立的锁，不占瓦片缓存的锁
        self._gaps_lock = threading.RLock()

    # ---- 数据集（每线程维护最多 6 个影像的 LRU 句柄池，避免跨线程冲突与切换重开延迟）----
    def dataset(self, source: Path | None = None):
        target = Path(source) if source is not None else self.source
        key = str(target)
        pool: OrderedDict | None = getattr(threading.current_thread(), "_fgd_ds_pool", None)
        if pool is None:
            pool = OrderedDict()
            setattr(threading.current_thread(), "_fgd_ds_pool", pool)
        ds = pool.get(key)
        if ds is not None and not ds.closed:
            pool.move_to_end(key)
            return ds
        ds = rasterio.open(target)
        pool[key] = ds
        if len(pool) > 6:
            _, evicted = pool.popitem(last=False)
            try:
                evicted.close()
            except Exception:
                pass
        return ds

    def switch_source(
        self,
        source: Path,
        gaps: Path | None = None,
        gaps_locked: bool = False,
    ) -> dict:
        """热切换当前服务的正射影像与结果路径（零进程重启）。

        切回近期访问过的影像时可复用线程内 LRU 句柄池与瓦片内存缓存，耗时 < 100 ms。
        """
        src = Path(source)
        if not src.is_file():
            raise FileNotFoundError(f"影像文件不存在：{src}")
        with self._gaps_lock:
            with self.lock:
                self.source = src
                self._source_key = str(src)
                self._source_gen += 1
                self._tile_v = self._compute_tile_v(src, self._source_gen)
                self._meta = None
            self.gaps_explicit = Path(gaps) if gaps else None
            self.gaps_path = self.gaps_explicit
            self.gaps_locked = bool(gaps_locked) and self.gaps_explicit is not None
            self.gaps_explicit_at_ns = (
                int(time.time() * 1e9) if self.gaps_explicit is not None else None
            )
            self._gaps_cache = None
            self._gaps_sig = None
            self._gaps_obj = None
            self._gaps_obj_sig = None
            self._pp_cache.clear()
        return self.meta()

    def meta(self) -> dict:
        if self._meta is not None:
            return self._meta
        with rasterio.open(self.source) as ds:
            w, s, e, n = transform_bounds(ds.crs, WGS84, *ds.bounds)
            cx, cy = (w + e) / 2.0, (s + n) / 2.0
            # 建议初始缩放级：让影像宽度约铺满 1000 px 视口
            span_lon = max(e - w, 1e-9)
            z = math.log2(360.0 / span_lon * 1000.0 / 256.0)
            zoom = float(max(10.0, min(19.0, round(z, 2))))
            # U5：估算影像覆盖面积（公顷，ha），投影坐标系直接米制算，地理坐标系用经纬度余弦换算
            if ds.crs and ds.crs.is_projected:
                res_m = float(abs(ds.res[0]))
                area_sqm = abs(ds.bounds.right - ds.bounds.left) * abs(ds.bounds.top - ds.bounds.bottom)
            else:
                res_m = abs(ds.res[0]) * 111320.0
                dx_m = abs(e - w) * 111320.0 * math.cos(math.radians(cy))
                dy_m = abs(n - s) * 110540.0
                area_sqm = dx_m * dy_m
            self._meta = {
                # ⚠️ 身份标识：桌面端外壳用它判断"8765 上应答的是不是自己人"。
                #    端口被别的软件占住时，`port_open()` 只能看到"有人在听"，
                #    盲信会直接跳过启动 → 前端永远拿不到 /meta（2026-10-20 事故）。
                #    改这里必须同步 `desktop/src-tauri/src/lib.rs` 的 TILE_APP_ID。
                "app": "fgd-tile-server",
                # 执行单 13.2：声明本服务要求会话令牌。外壳据此识别"旧运行时"
                # （没有这个字段 = 不认令牌、CORS 也不放行 X-FGD-Token，新前端连不上）。
                "auth": "token-v1",
                "ok": True,
                "source": str(self.source),
                "width": ds.width,
                "height": ds.height,
                "bands": ds.count,
                "crs": str(ds.crs),
                "res_m": res_m,
                "area_ha": round(area_sqm / 10000.0, 2),
                "bounds_wgs84": [w, s, e, n],
                "center": [cx, cy],
                "zoom": zoom,
                "has_overviews": bool(ds.overviews(1)),
                "tile_url": f"/tiles/s{self._source_gen}/{{z}}/{{x}}/{{y}}.png",
                "tile_v": self._tile_v,
            }
        return self._meta

    @staticmethod
    def _compute_tile_v(source: Path, gen: int) -> str:
        try:
            st = Path(source).stat()
            return f"{_SERVER_BOOT_TAG}-s{gen}-{st.st_mtime_ns:x}-{st.st_size:x}"
        except OSError:
            return f"{_SERVER_BOOT_TAG}-s{gen}"

    def tile_version(self) -> str:
        with self.lock:
            return self._tile_v

    # ---- 瓦片 ----
    def tile(self, z: int, x: int, y: int) -> bytes:
        with self.lock:
            src_key = self._source_key
            src_path = self.source
            key = (src_key, z, x, y)
            hit = self.cache.get(key)
            if hit is not None:
                self.cache.move_to_end(key)
                return hit

        png = self._render_tile(z, x, y, src_path)

        with self.lock:
            self.cache[key] = png
            if len(self.cache) > self.cache_size:
                self.cache.popitem(last=False)
        return png

    def _render_tile(self, z: int, x: int, y: int, source: Path | None = None) -> bytes:
        ds = self.dataset(source)
        west, south, east, north = tile_bounds_wgs84(z, x, y)

        # 1) 瓦片范围 → 影像 CRS
        try:
            sw, ss, se, sn = transform_bounds(WGS84, ds.crs, west, south, east, north)
        except Exception:
            return blank_png()

        # 2) 与影像外接框求交，取像素窗口
        #    ⚠️ rasterio 的 Window.intersection 在**无交集时会抛 WindowError**
        #    （不是返回空窗口）。低缩放级/园区外的瓦片必然走到这里，
        #    必须捕获后返回透明瓦片，否则每个请求都会抛栈。
        full = rasterio.windows.Window(0, 0, ds.width, ds.height)
        try:
            win = rasterio.windows.from_bounds(sw, ss, se, sn, transform=ds.transform)
            win = win.intersection(full)
        except Exception:
            return blank_png()
        if win.width < 1 or win.height < 1:
            return blank_png()
        try:
            win = win.round_offsets().round_lengths()
        except Exception:
            return blank_png()
        if win.width < 1 or win.height < 1:
            return blank_png()

        # 3) 降采样读：把源窗口压到「目标瓦片 2 倍量级」，减少重投影计算量同时保持放大后清晰度。
        #    ⚠️ 只取 RGB 前 3 个波段。本影像第 4 波段恒为 255（Alpha），
        #    若把 4 个波段一起送进 reproject 而目标是 3 波段，GDAL 会直接报错。
        budget = TILE_SIZE * 2
        decim = max(1, int(math.ceil(max(win.width, win.height) / budget)))
        out_w = max(1, int(round(win.width / decim)))
        out_h = max(1, int(round(win.height / decim)))
        if ds.count >= 3:
            indexes = [1, 2, 3]
        else:
            indexes = [1] * 3
        with self._render_sem:
            try:
                arr = ds.read(
                    indexes,
                    window=win,
                    out_shape=(3, out_h, out_w),
                    resampling=Resampling.average,
                    boundless=False,
                )
            except Exception:
                return blank_png()
            if arr.size == 0:
                return blank_png()

            # 4) 小图 → 3857 的 256×256
            bw, bs, be, bn = rasterio.windows.bounds(win, ds.transform)
            src_transform = transform_from_bounds(bw, bs, be, bn, arr.shape[2], arr.shape[1])
            mx0, my0 = lonlat_to_mercator(west, south)
            mx1, my1 = lonlat_to_mercator(east, north)
            dst_transform = transform_from_bounds(mx0, my0, mx1, my1, TILE_SIZE, TILE_SIZE)
            dst = np.zeros((3, TILE_SIZE, TILE_SIZE), dtype=np.uint8)
            try:
                reproject(
                    source=arr,
                    destination=dst,
                    src_transform=src_transform,
                    src_crs=ds.crs,
                    dst_transform=dst_transform,
                    dst_crs=WEB_MERCATOR,
                    resampling=Resampling.bilinear,
                    dst_nodata=0,
                    num_threads=1,
                )
            except Exception:
                return blank_png()

            rgb = np.moveaxis(dst, 0, -1)
            img = Image.fromarray(rgb, mode="RGB")
            buf = io.BytesIO()
            # 本地回环传输不缺带宽，compress_level=1 显著降低 CPU 压缩耗时
            img.save(buf, format="PNG", optimize=False, compress_level=1)
            return buf.getvalue()

    # ---- 检测结果 ----
    def _pick_gaps(self) -> Path | None:
        """确认"此刻该用哪个结果文件"，必要时重新发现一次。

        为什么要**每次请求**都确认（而不是启动时发现一次就固定）：
        检测跑完**不会重启瓦片服务**（Rust 只在启动 / 换影像时拉服务）。
        如果只在启动时发现一次，用户跑完 6 分钟的检测回来，看到的还是上一轮
        结果，或者永远"未找到" —— 只能重启整个应用，这显然不可接受。

        选择规则（顺序即正确性，改之前先读这段）：
          ⓪ 宿主锁定（`--gaps-locked`）：**直接用** Rust 给的绝对路径，不发现、不比 mtime
          ① 本区块自己的 `output/<候选>-gaps.geojson`（候选含冲突消解，且**验归属**）
          ② 用户显式指定的 `--gaps`（只在**确定属于别的区块**时才拒）
          ③ 兜底：按 mtime 找最新的，但**只接受属于当前影像的**
          ①② 都命中时取 mtime 更新的那个 —— 本区块文件被重跑后会更新，
          自动刷新不能被弄坏。

        ⚠️ ① 不能省、也不能挪到最后。多区块下"最新"≠"当前"：
        用户切回 block A 时，刚跑完的 block B 结果 mtime 更新，按 mtime 取会
        把 B 的空地画在 A 的影像上 —— 数字自洽、没有报错，只有到现场才发现
        坑挖错地方（交付级错误）。
        """
        with self._gaps_lock:
            # ⓪ 宿主锁定模式：路径由 Rust 算好，这里**不做任何发现**
            #
            # 为什么要这个分支：Rust 侧的 `resolve_gaps` 已经把"当前区块"算准了
            #（它知道 job、知道配置、知道迁移结果），Python 再自己扫一遍目录
            # 只会引入第二套判据 —— 两套判据漂移时，症状是"同一个区块，
            # 界面和报告用的是不同的结果文件"，而且没有报错。
            #
            # 失效自愈：文件被删 / 被替换成别人的 → 解锁，走下面的老逻辑。
            # 不这么做的话，"删掉结果 → 重新检测"会永远读不到新结果（服务不重启）。
            if self.gaps_locked:
                locked = self.gaps_explicit
                if (
                    locked is not None
                    and locked.exists()
                    and gaps_owner(locked, self.source) != "foreign"
                ):
                    if locked != self.gaps_path:
                        self.gaps_path = locked
                        self._gaps_cache = None
                        self._gaps_sig = None
                        self._gaps_obj = None
                        self._gaps_obj_sig = None
                        self._pp_cache.clear()
                        print(f"  检测结果（宿主指定）：{locked}", file=sys.stderr)
                        sys.stderr.flush()
                    return locked
                self.gaps_locked = False
                print(
                    "  ⚠️ 宿主指定的结果文件不可用（已删除或不属于当前影像），"
                    "改为自动发现",
                    file=sys.stderr,
                )
                sys.stderr.flush()

            # ① 本区块自己的结果
            #
            # ⚠️ 第二道防线：`job_gaps_path` 内部已经按 `gaps_belongs_to` 筛过一遍，
            #    这里再断言一次。理由是这个错误的代价太高（别人的空地画在你的影像上，
            #    不报错、数字自洽，只有到现场才发现坑挖错地方），而多一次判定的成本
            #    只是读一个文件头 —— 将来若有人改了 ① 的筛选顺序，这条仍然兜得住。
            own = job_gaps_path(self.source, job_id_for(self.source))
            if own is not None and not gaps_belongs_to(own, self.source):
                own = None
            # ② 显式指定的（不存在、或**确定属于别的区块** → 不认）
            #
            # 注意这里只拒 `foreign`，不拒 `unknown`：用户亲手选的结果文件
            # 可能没有我们的元数据（同事给的、手工整理的 geojson），
            # 那属于"他明确要看这份"，拒掉就变成"选了却不生效"。
            explicit = self.gaps_explicit
            if explicit is not None and not explicit.exists():
                explicit = None
            if explicit is not None and gaps_owner(explicit, self.source) == "foreign":
                explicit = None

            if own is not None and explicit is not None:
                # 平局归用户的明确选择：只有本区块结果**确实更新**（被重跑过）才接管。
                # 原来用 `>=`，两份文件在同一个时间戳刻度内写完时 mtime 相等，平局判给了 own，
                # 用户亲手指定的文件时灵时不灵（test_block_jobs 12 次失败 4 次，2026-12-02）。
                best: Path | None = (
                    own if _mtime_ns(own) > _mtime_ns(explicit) else explicit
                )
            else:
                best = own if own is not None else explicit

            # ③ 兜底：按 mtime 找最新的（**只认属于当前影像的**）
            #
            # 这里只看"最新的那一个"：它属于别人就直接放弃兜底，不再往回找第二新的。
            # 取舍理由：兜底只为升级前的老数据服务（那时只有一个区块），
            # 而"多试几个候选"每次请求都要多读几个文件头；正常路径由 ① 覆盖。
            found = discover_gaps(self.source)
            if found is not None and not gaps_belongs_to(found, self.source):
                found = None
            # 谁有资格接管已有的候选？
            #   · 当前还没有任何候选（best is None）→ 用找到的
            #   · 用户指定过 → 只接受"比指定时刻更新"的文件（= 指定之后新产生的）
            #   · 用户没指定（自动发现模式）→ 按 mtime 取最新
            if found is not None:
                if best is None:
                    take = True
                elif self.gaps_explicit_at_ns is not None:
                    take = _mtime_ns(found) > self.gaps_explicit_at_ns
                else:
                    take = _mtime_ns(found) > _mtime_ns(best)
                if take:
                    best = found
            if best != self.gaps_path:
                self.gaps_path = best
                # 换了文件 → 三份缓存全部作废。否则会拿旧文件的字节配新路径，
                # 放样点位也会按上一轮的空地算（数字对不上，且极难发现）
                self._gaps_cache = None
                self._gaps_sig = None
                self._gaps_obj = None
                self._gaps_obj_sig = None
                self._pp_cache.clear()
                where = str(best) if best else "（未找到 *gaps*.geojson）"
                print(f"  检测结果：{where}", file=sys.stderr)
                sys.stderr.flush()
            return best

    def current_gaps(self) -> Path | None:
        """当前生效的结果文件路径（顺带做一次懒发现）。

        给 `/export` 这类"只想拿路径、不想读 14 MB 内容"的端点用 —— 它们也必须
        看到最新的文件，否则导出的报告会按上一轮的空地算株数。
        """
        return self._pick_gaps()

    def gaps_json(self) -> bytes:
        """返回检测结果 GeoJSON，并**动态补上网格锚点**（不改磁盘文件）。

        为什么需要补：`planting_grid` 里的 `origin_x_m / origin_y_m` 是 UTM 49N
        绝对坐标下的数学锚点（离园区约 451 km），前端在经纬度空间没法直接用它
        铺格点。这里补一个「园区中心附近最近格点」的经纬度 `anchor_lon/anchor_lat`
        —— 前端用 anchor + 同样的 pitch/row/skew/azimuth 就能重建**逐格一致**
        的格点集合，从而与 Python 侧点位数逐株对账（否则两边差 +8.8%，
        原因就是前端自己拿「首个顶点均值」当原点，相位是任意的）。

        只在内存里 enrich，不写回文件 —— 重跑算法不必为此付费。
        缓存按 `(路径, mtime_ns, size)` 失效：同一路径被重写也要重读。
        """
        path = self._pick_gaps()
        with self._gaps_lock:
            if path is None:
                looked = "、".join(str(d) for d in gaps_search_dirs(self.source))
                return json.dumps(
                    {
                        "type": "FeatureCollection",
                        "features": [],
                        # 前端会把这句原样显示给用户，所以要说清"找过哪里"——
                        # 只写"未找到"的话，用户根本不知道该把文件放哪
                        "error": f"未找到检测结果文件（已查找：{looked}）",
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
            sig = _file_sig(path)
            if self._gaps_cache is not None and sig is not None and self._gaps_sig == sig:
                return self._gaps_cache
            if self._gaps_sig != sig:
                # 同一路径被重写：解析结果与放样点位都得重算
                self._gaps_obj = None
                self._gaps_obj_sig = None
                self._pp_cache.clear()
            raw = path.read_bytes()
            try:
                obj = json.loads(raw)
            except Exception as e:  # noqa: BLE001
                # 13.2 第 4 层：以前这里"原样返回"文件字节 —— 配合 /switch-source
                # 能读出本机任意文件。现在只说明原因，绝不回传内容。
                self._gaps_cache = None
                self._gaps_sig = None
                raise GapsUnreadable(f"结果文件不是合法的 JSON：{path.name}（{type(e).__name__}）") from None
            try:
                grid = obj.get("planting_grid")
                if isinstance(grid, dict) and "anchor_lon" not in grid:
                    obj["planting_grid"] = _enrich_grid_anchor(obj, grid)
                # 「结果是否已过期」：拿结果里记的 inputs_snapshot 对比磁盘现状。
                # 前端据此在状态栏挂一条警示 —— 详见 _stale_warnings 的注释。
                stale = _stale_warnings(obj)
                if stale:
                    obj["stale_warnings"] = stale
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            except Exception as e:  # 结果格式异常时不要拖垮端点，原样返回
                print(f"  ⚠️ planting_grid 锚点补算失败（原样返回）：{e}", file=sys.stderr)
            self._gaps_cache = raw
            self._gaps_sig = sig
            return raw

    # ---- 补种点位（权威结算在 Python，前端只展示/导出）----
    def _gaps_data(self) -> dict:
        """解析后的结果对象（含补算好的 planting_grid）。"""
        self.gaps_json()  # 触发懒发现 + 缓存校验 + 锚点补算
        with self._gaps_lock:
            if self._gaps_obj is None or self._gaps_obj_sig != self._gaps_sig:
                self._gaps_obj = json.loads(self._gaps_cache or b"{}")
                self._gaps_obj_sig = self._gaps_sig
            return self._gaps_obj

    def planting_points_json(self, clearance_m: float = 0.5,
                             min_area_sqm: float = 0.0,
                             min_trees: int = 0,
                             allow_off_row: bool | None = None) -> bytes:
        """按退让距离、最小起种门槛与树行策略生成补种点位（GeoJSON FeatureCollection）。

        为什么放在服务端：前端 TS 用局部等距圆柱近似，与 Python 的 UTM 结算
        在 0.5 m 档已实测**完全一致**，但 1.0/2.0 m 档仍有数值边界微差。
        **对外报数与放样一律以本端点为准**，前端自算只用于拖动时的即时反馈。
        """
        clr = round(float(clearance_m), 3)
        min_area = round(max(0.0, float(min_area_sqm or 0.0)), 2)
        min_tr = max(0, int(min_trees or 0))
        # ⚠️ 先取数据再查缓存：`_gaps_data()` 会顺带做"结果文件是否已更新"的
        #    校验，文件变了会把 _pp_cache 清空。
        obj = self._gaps_data()
        raw_grid = obj.get("planting_grid")
        eff_off_row = (
            bool(raw_grid.get("allow_off_row", False))
            if (allow_off_row is None and isinstance(raw_grid, dict))
            else bool(allow_off_row or False)
        )
        cache_key = (clr, min_area, min_tr, eff_off_row)
        if cache_key in self._pp_cache:
            return self._pp_cache[cache_key]

        import planting_points as PP
        from grid_prior import GridModel

        grid = raw_grid
        if not isinstance(grid, dict):
            payload = {"type": "FeatureCollection", "features": [],
                       "error": "结果里没有 planting_grid，无法生成点位"}
            return json.dumps(payload, ensure_ascii=False).encode("utf-8")

        feats = [f for blk in (obj.get("blocks") or []) for f in (blk.get("gaps") or [])]
        if not feats:
            feats = obj.get("features") or []

        gm = GridModel(
            plant_pitch_m=grid["plant_pitch_m"],
            row_pitch_m=grid["row_pitch_m"],
            skew_offset_m=grid.get("skew_offset_m") or grid["plant_pitch_m"] / 2.0,
            origin_x_m=grid["origin_x_m"],
            origin_y_m=grid["origin_y_m"],
            row_azimuth_deg=grid.get("row_azimuth_deg") or grid.get("azimuth_deg") or 0.0,
            quality=grid.get("quality", 0.0),
            method=grid.get("method", ""),
            density_per_ha=grid.get("density_per_ha", 0.0),
        )
        res = PP.generate_planting_points(
            feats, gm, clearance_m=clr, min_area_sqm=min_area,
            target_crs=PP.grid_crs(grid), min_trees=min_tr,
            allow_off_row=eff_off_row,
        )
        used_crs = (res.get("grid") or {}).get("crs") or PP.TARGET_CRS
        out = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [p["lon"], p["lat"]]},
                    "properties": {
                        "point_id": p["point_id"],
                        "gap_id": p["gap_id"],
                        "class": p["class"],
                        "source": p["source"],
                        "utm_x": p["utm_x"],
                        "utm_y": p["utm_y"],
                        "clearance_m": p["clearance_m"],
                    },
                }
                for p in res["points"]
            ],
            "meta": {
                "total": res["total"],
                "by_class": res["by_class"],
                "by_source": res["by_source"],
                "clearance_m": clr,
                "min_area_sqm": min_area,
                "min_trees": min_tr,
                "allow_off_row": eff_off_row,
                "crs": "EPSG:4326",
                "utm_crs": used_crs,
                "authority": f"python/planting_points.py（{used_crs} 结算）",
            },
        }
        raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self._pp_cache[cache_key] = raw
        return raw


def _enrich_grid_anchor(obj: dict, grid: dict) -> dict:
    """为 `planting_grid` 补一个 WGS84 锚点（**实现只有一份**，在 planting_points）。

    锚点 = **结果范围中心最近的那个格点**。前端拿 anchor 当局部原点，
    配合同样的 pitch / row / skew / azimuth 铺格点，就能重建与 Python 侧
    **逐格一致**的格点集合 —— 这是前端报数与 Python 3,912 株对得上的前提。
    """
    import planting_points as PP

    feats = [f for blk in (obj.get("blocks") or []) for f in (blk.get("gaps") or [])]
    if not feats:
        feats = obj.get("features") or []
    lon, lat = PP.features_center_wgs84(feats)
    return PP.grid_anchor_wgs84(grid, lon, lat)



def blank_png() -> bytes:
    img = Image.new("RGBA", (TILE_SIZE, TILE_SIZE), (0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _find_gdaladdo() -> str | None:
    """在 PATH 与常见 GDAL 安装目录里找 gdaladdo（有它才能零额外空间生成外置 .ovr）。"""
    import shutil as _sh

    exe = _sh.which("gdaladdo")
    if exe:
        return exe
    pf = os.environ.get("ProgramFiles", "")
    sd = os.environ.get("SystemDrive", "")
    candidates = [
        *([Path(pf) / "GDAL" / "gdaladdo.exe"] if pf else []),
        *([Path(f"{sd}\\OSGeo4W64\\bin\\gdaladdo.exe"), Path(f"{sd}\\OSGeo4W\\bin\\gdaladdo.exe")] if sd else []),
        ROOT / ".venv" / "Scripts" / "gdaladdo.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def _has_overviews(source: Path) -> bool:
    """影像是否真的带金字塔（读不出来也算"没有"）。

    为什么单独抽一个函数：`gdaladdo` 返回 0、`ds.overviews(1)` 为空、文件被锁住
    三种情况在调用方都要做同一件事（删掉可疑产物 + 报错重试），
    判定散在多处很容易只改了其中一条。

    ⚠️ 打不开时返回 False 而不是抛异常：这条路径的调用方是"刚跑完 gdaladdo 的收尾校验"，
       此刻宁可让用户重试一次，也不要留着一个可能是半截的 .ovr 让下次误判为"已建好"。
    """
    try:
        with rasterio.open(source) as ds:
            return bool(ds.overviews(1))
    except Exception:
        return False


def _free_bytes(path: Path) -> int:
    """`path` 所在卷的可用字节数；目录不存在时向上找最近的存在祖先。

    为什么不能直接 `shutil.disk_usage(path)`：copy 模式的目标是
    `output/.tile-cache`，**首次运行时它还不存在** → 抛 FileNotFoundError →
    只能填 0 → 界面把"要复制 4.7 GB 副本"误判成"磁盘不够"而拦住用户。
    同一分区上可用空间本来就是同一个数，查父目录完全等价。

    真的查不到（连盘符根都读不了）才返回 0 —— 这时调用方会判成空间不足，
    属于保守方向：宁可让用户自己看一眼磁盘，也不要让他等 3 分钟后写满盘。
    """
    import shutil as _sh

    p = path
    for _ in range(8):  # 最多上溯 8 层，防止根目录 parent == self 时死循环
        try:
            return _sh.disk_usage(p).free
        except OSError:
            parent = p.parent
            if parent == p:
                return 0
            p = parent
    return 0


def ensure_overviews(
    source: Path, cache_dir: Path, mode: str = "auto"
) -> tuple[Path, str]:
    """确保影像有金字塔，且**默认不修改用户的原始文件**。

    为什么需要这一步：本影像没有 overviews，低缩放级瓦片窗口会覆盖大半个影像，
    GDAL 只能按全分辨率读 → 实测 z=13 约 104 秒、z=15 约 35 秒一张瓦片。
    建完金字塔后 z=13 降到 700 ms（149×）。

    ⚠️ 但**建金字塔不能污染用户的原始数据**。本 BigTIFF 在可写模式下
    GDAL 会把概览**写进文件内部**（实测 3.48 GB → 4.66 GB，且无法用 rio 回退）。
    因此这里按策略选路径：

    | mode | 行为 | 是否改源文件 | 额外磁盘 |
    |---|---|---|---|
    | `auto`（默认） | 有金字塔→原图；有 gdaladdo→`-ro` 外置 `.ovr`；否则→**复制副本**建内部金字塔 | **否** | 0 或约等于原图 |
    | `copy` | 总是复制副本 | 否 | 约等于原图 |
    | `gdal` | 必须用 `gdaladdo -ro` 生成外置 `.ovr`，没有则报错 | 否 | 约 1/3 原图 |
    | `inplace` | 就地写入（**旧行为，会改源文件**） | **是** | +1.19 GB |

    返回 `(实际用于服务的影像路径, 说明文字)`。
    """
    import shutil as _sh

    with rasterio.open(source) as ds:
        if ds.overviews(1):
            return source, "源影像已有金字塔"

    levels = ["2", "4", "8", "16", "32", "64"]

    # ---- 策略 1：有 gdaladdo 就用只读模式生成外置 .ovr（零额外空间，不碰原图）----
    if mode in ("auto", "gdal"):
        exe = _find_gdaladdo()
        if exe:
            print(f"  用 {exe} -ro 生成外置 .ovr（源文件不动）…", file=sys.stderr)
            sys.stderr.flush()
            t0 = time.time()
            cmd = [
                exe, "-ro",
                "--config", "COMPRESS_OVERVIEW", "DEFLATE",
                "--config", "GDAL_TIFF_OVR_BLOCKSIZE", "256",
                str(source), *levels,
            ]
            r = __import__("subprocess").run(cmd, capture_output=True, text=True)
            if r.returncode == 0:
                ovr = Path(str(source) + ".ovr")
                # ⚠️ gdaladdo 返回 0 不等于 .ovr 可用：磁盘写满、进程被强杀都可能
                #    留下一个零字节或半截的 .ovr，而它会让后续每次打开影像都读到
                #    "有 overviews" 的假象（或者干脆读不出来）。这里用 rasterio 复核一次。
                #    校验不过就删掉 —— 留着比没有更糟：下次 auto 模式会以为已经建好了。
                if not _has_overviews(source):
                    try:
                        ovr.unlink()
                    except OSError:
                        pass
                    raise RuntimeError("外置 .ovr 生成后校验失败，已删除，请重试")
                return source, f"已生成外置 .ovr（{time.time() - t0:.0f}s，源文件未改动，{ovr.name}）"
            print(f"  ⚠️ gdaladdo 失败：{r.stderr.strip()[:200]}", file=sys.stderr)
        elif mode == "gdal":
            raise RuntimeError("找不到 gdaladdo，无法生成外置 .ovr（请安装 GDAL 或用 --ovr-mode copy）")

    # ---- 策略 2：就地写入（旧行为，会改源文件，需显式指定）----
    if mode == "inplace":
        print("  ⚠️ --ovr-mode inplace：将就地写入源文件（不可逆，请确认有原图副本）", file=sys.stderr)
        with rasterio.open(source, "r+") as ds:
            t0 = time.time()
            ds.build_overviews([int(v) for v in levels], Resampling.average)
        return source, f"已就地写入源文件（{time.time() - t0:.0f}s，⚠️ 源文件已被修改）"

    # ---- 策略 3：复制副本再建内部金字塔（最安全的兜底）----
    #
    # ⚠️ 必须**原子写入**：以前是 copy2 到最终路径再就地建金字塔，
    #    中途强退（用户等不及点关闭 / 断电）会留下一个"存在但没有金字塔"的副本，
    #    而上面的 `if copy_path.exists()` 会认它存在 → 下次直接复用这个坏文件，
    #    用户每次开图都慢 100 倍却看不出原因。
    #    现在先写 `.part`，建完金字塔再 os.replace 转正 —— 最终路径要么不存在，
    #    要么是完整的。os.replace 在同一分区上是原子的。
    cache_dir.mkdir(parents=True, exist_ok=True)
    copy_path = cache_dir / source.name
    part_path = copy_path.with_suffix(copy_path.suffix + ".part")
    if copy_path.exists():
        with rasterio.open(copy_path) as ds:
            if ds.overviews(1):
                # 复用分支也要清 `.part`：否则"副本已建好 + 某次中断留下半截 .part"
                # 这个组合会把一份完整副本大小的垃圾永久留在用户盘上（真机可能 4.7 GB）。
                # 只有走到这里才可能同时存在两者 —— 见 test_overviews.py 用例 C。
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return copy_path, "复用已有副本（源文件未改动）"

    # 门槛与预检共用 OVR_SPACE_FACTOR：副本(1x) + 写进副本的 overviews(0.34x)，取 1.5x 留余量
    need = int(source.stat().st_size * OVR_SPACE_FACTOR)
    free = _sh.disk_usage(cache_dir).free
    if free < need:
        raise RuntimeError(
            f"磁盘空间不足：需要约 {need / 1024**3:.1f} GB，可用 {free / 1024**3:.1f} GB。"
            f"可改用 --ovr-mode gdal（需安装 GDAL）或自行腾出空间。"
        )

    # 上一次被打断留下的半截副本：先清掉，否则 copy2 会覆盖但残留大小可能不对
    if part_path.exists():
        try:
            part_path.unlink()
        except OSError:
            pass

    print(f"  复制副本 → {copy_path}（源文件不动，请稍候）…", file=sys.stderr)
    sys.stderr.flush()
    t0 = time.time()
    try:
        _sh.copy2(source, part_path)
        with rasterio.open(part_path, "r+") as ds:
            ds.build_overviews([int(v) for v in levels], Resampling.average)
        os.replace(part_path, copy_path)  # 原子转正
    except BaseException:
        # 包括 KeyboardInterrupt / 进程被 kill 之外的异常：不留垃圾文件。
        # 用 BaseException 而不是 Exception，是为了让 Ctrl+C 也走清理。
        try:
            part_path.unlink()
        except OSError:
            pass
        raise
    return copy_path, (
        f"已复制副本并建金字塔（{time.time() - t0:.0f}s，源文件未改动；"
        f"副本 {copy_path}，可随时删除）"
    )


# --------------------------------------------------------------------------
# 导入期的金字塔体检（桌面端"选了影像之后"调用）
# --------------------------------------------------------------------------
def overview_plan(source: Path, mode: str = "auto") -> dict:
    """只做判断、**不写任何文件**：这张影像要不要建金字塔、会走哪条路。

    为什么单独抽出来：桌面端需要先告诉用户"要花多少磁盘、会不会动你的原图"，
    再让他点确认。如果直接执行，用户是**在不知情的情况下**等了 3 分钟、
    磁盘少了 4.7 GB，而且原图可能已经被改。
    """
    source = Path(source)
    with rasterio.open(source) as ds:
        levels = [int(v) for v in ds.overviews(1)]
        width, height = ds.width, ds.height
    size = source.stat().st_size
    gdaladdo = _find_gdaladdo()

    # 加速结构来自哪里（给界面显示用）：
    #   internal = 金字塔写在 tif 内部（原图自带，或 copy 模式生成的副本）
    #   external = 同名 .ovr 外置文件（GDAL 的 PAM 机制自动加载）
    #   none     = 没有任何金字塔，缩放到远处会很慢
    # ⚠️ rasterio 的 ds.overviews(1) **包含**外置 .ovr（PAM 自动挂载），
    #    所以只能靠"同名 .ovr 是否存在"来区分内部还是外置。
    ovr_path = source.with_name(source.name + ".ovr")
    if not levels:
        kind = "none"
    elif ovr_path.exists():
        kind = "external"
    else:
        kind = "internal"

    if levels:
        action, why = "none", "已有金字塔，无需处理"
    elif mode == "inplace":
        action, why = "inplace", "就地写入源文件（不可逆，+约 25%）"
    elif mode == "gdal":
        if gdaladdo:
            action, why = "ovr", "生成外置 .ovr（源文件不动，约占原图 1/3）"
        else:
            action, why = "error", "找不到 gdaladdo，无法生成外置 .ovr"
    elif mode == "copy":
        action, why = "copy", "复制副本后建内部金字塔（源文件不动，约占原图 100%）"
    else:  # auto
        if gdaladdo:
            action, why = "ovr", "生成外置 .ovr（源文件不动，约占原图 1/3）"
        else:
            action, why = "copy", "无 gdaladdo，复制副本（源文件不动，约占原图 100%）"

    # 额外磁盘估算（比例见 OVR_SPACE_FACTOR 的注释，同一个实测来源）。
    # copy 直接用那个常量 —— 与 ensure_overviews 的门槛保持同一个数。
    factor = {
        "none": 0.0,
        "ovr": 0.34,
        "copy": OVR_SPACE_FACTOR,
        "inplace": 0.34,
        "error": 0.0,
    }[action]

    # ---- 磁盘预检 ----
    # 为什么要预检而不是"写到一半再说"：copy 模式要占一倍原图空间（4.7 GB 影像 ≈ 4.7 GB），
    # 磁盘不够时 gdaladdo / rasterio 会写到一半报 IO 错，留下一个**没有金字塔的半截副本**；
    # 更糟的是用户等了 3 分钟才看到失败。所以判断阶段就把"够不够"算出来给界面看。
    # 目标目录按 action 选：ovr / inplace 写在源文件旁边，copy 写在 output/.tile-cache。
    # `_free_bytes` 会处理"缓存目录还不存在"（首次运行必然如此）——
    # 直接 disk_usage 会抛 FileNotFoundError，只能填 0，界面就会把
    # "要复制 4.7 GB 副本"误判成"磁盘不够"而拦住用户。
    target_dir = data_root() / "output" / ".tile-cache" if action == "copy" else source.parent
    free = _free_bytes(target_dir)
    # 比例本身已含余量（copy 的 1.5x 对 1.34x 的实际峰值留了 12%），不再额外乘系数
    need = int(size * factor)

    return {
        "source": str(source),
        "has_overviews": bool(levels),
        "kind": kind,
        "ovr_path": str(ovr_path) if kind == "external" else None,
        "levels": levels,
        "width": width,
        "height": height,
        "size_bytes": size,
        "extra_bytes": int(size * factor),
        "gdaladdo": gdaladdo,
        "mode": mode,
        "action": action,
        "why": why,
        "touches_source": action == "inplace",
        "target_dir": str(target_dir),
        "free_bytes": free,
        "need_bytes": need,
        # action=none 时不需要额外空间 —— 此时 need 是 0，但 free 可能查不到（0），
        # 若直接比较会得出"空间不够"的错误结论，所以显式放行
        "enough_space": free >= need or action == "none",
    }


def build_overviews_only(source: Path, mode: str, dry_run: bool = False) -> int:
    """一次性建金字塔后退出（不启动服务）。stdout 每行一个 JSON 事件。

    stdout 是**数据通道**（与 sidecar 同一约定）：只输出 JSON，
    人类可读的话一律走 stderr —— 否则宿主解析时会多出无法识别的行。
    """
    def emit(obj: dict) -> None:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    # 耗时从"进函数"开始算，而不是从"开始建"算 —— 用户感知的等待包含读元数据与查磁盘
    t0 = time.time()
    plan = overview_plan(source, mode)
    emit({"event": "plan", "elapsed_s": 0.0, **plan})

    if dry_run or plan["action"] == "none":
        emit({
            "event": "done", "ok": True, "note": plan["why"], "served": str(source),
            "elapsed_s": round(time.time() - t0, 1),
        })
        return 0
    if plan["action"] == "error":
        emit({
            "event": "done", "ok": False, "error": plan["why"],
            "elapsed_s": round(time.time() - t0, 1),
        })
        return 3

    try:
        served, note = ensure_overviews(Path(source), data_root() / "output" / ".tile-cache", mode)
    except RuntimeError as e:
        emit({
            "event": "done", "ok": False, "error": str(e),
            "elapsed_s": round(time.time() - t0, 1),
        })
        return 3
    emit({
        "event": "done", "ok": True, "note": note, "served": str(served),
        "elapsed_s": round(time.time() - t0, 1),
    })
    return 0


# --------------------------------------------------------------------------
# 导出（已拆分至 `scripts/export_bundle.py`，此处重导出保持向后兼容）
# --------------------------------------------------------------------------
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_bundle import (  # noqa: E402, F401
    _CHM_PRESETS,
    _TIER_META,
    _TIER_ORDER,
    _UNPLANTABLE,
    _chm_label,
    _divergence,
    _tier_of,
    export_bundle,
)

# 异步导出任务注册表（供 POST /export-async 与 GET /export-status?task_id=... 使用）
_EXPORT_TASKS: dict[str, dict] = {}
_EXPORT_LOCK = threading.Lock()
_EXPORT_MAX_HISTORY = 32


def _prune_export_tasks() -> None:
    """只保留最近 N 条已完成任务，防止长时间运行内存增长。"""
    finished = [
        (t.get("updated_at", 0.0), tid)
        for tid, t in _EXPORT_TASKS.items()
        if t.get("status") != "running"
    ]
    if len(finished) <= _EXPORT_MAX_HISTORY:
        return
    finished.sort()
    for _, tid in finished[: len(finished) - _EXPORT_MAX_HISTORY]:
        _EXPORT_TASKS.pop(tid, None)


def _start_export_task(payload: dict, outdir: Path, base_obj: dict | None) -> dict:
    """在后台线程运行 `export_bundle`，并记录细粒度进度。"""
    import uuid as _uuid

    tid = _uuid.uuid4().hex[:12]
    is_en = str((payload or {}).get("lang") or "zh").lower().startswith("en")
    init_stage = "Preparing export…" if is_en else "准备导出任务…"
    state = {
        "ok": True,
        "task_id": tid,
        "status": "running",
        "step": 0,
        "total": 9,
        "stage": init_stage,
        "files_done": 0,
        "updated_at": time.time(),
    }
    with _EXPORT_LOCK:
        _prune_export_tasks()
        _EXPORT_TASKS[tid] = state

    def on_progress(step: int, total: int, stage: str, files_done: int) -> None:
        with _EXPORT_LOCK:
            cur = _EXPORT_TASKS.get(tid)
            if cur is not None:
                cur["step"] = int(step)
                cur["total"] = int(total)
                cur["stage"] = str(stage)
                cur["files_done"] = int(files_done)
                cur["updated_at"] = time.time()

    def worker() -> None:
        try:
            res = export_bundle(payload, outdir, base_obj, progress_cb=on_progress)
            with _EXPORT_LOCK:
                cur = _EXPORT_TASKS.get(tid)
                if cur is not None:
                    cur["status"] = "done" if res.get("ok") else "error"
                    cur["step"] = cur["total"]
                    cur["files_done"] = len(res.get("files") or [])
                    cur["stage"] = "Done" if is_en else "导出完成"
                    cur["result"] = res
                    if not res.get("ok"):
                        cur["error"] = res.get("error") or "Export failed"
                    cur["updated_at"] = time.time()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc(file=sys.stderr)
            with _EXPORT_LOCK:
                cur = _EXPORT_TASKS.get(tid)
                if cur is not None:
                    cur["status"] = "error"
                    cur["error"] = f"导出失败：{e}" if not is_en else f"Export failed: {e}"
                    cur["updated_at"] = time.time()

    threading.Thread(target=worker, daemon=True, name=f"fgd-export-{tid}").start()
    return dict(state)


def _get_export_task(task_id: str) -> dict | None:
    with _EXPORT_LOCK:
        cur = _EXPORT_TASKS.get(task_id)
        return dict(cur) if cur is not None else None


# --------------------------------------------------------------------------
# HTTP 处理
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "FGD-TileServer/0.1"
    # 启用 HTTP/1.1 Keep-Alive 复用本机连接，避免几十块瓦片并发时反复握手建连
    protocol_version = "HTTP/1.1"
    timeout = 30
    tile_server: TileServer

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        # 人类日志走 stderr（与 sidecar 的约定一致：stdout 不污染）
        sys.stderr.write("  %s\n" % (fmt % args))

    def log_error(self, fmt: str, *args) -> None:  # noqa: A003
        # Keep-Alive 空闲连接超时关闭是正常回收行为，避免无意义刷屏
        if isinstance(fmt, str) and fmt.startswith("Request timed out"):
            return
        super().log_error(fmt, *args)

    # ---- CORS ----
    def _cors(self) -> None:
        # 13.2 第 3 层：只给桌面端自身来源回显；别的网页拿不到响应
        origin = self.headers.get("Origin") or ""
        if origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", f"Content-Type, {TOKEN_HEADER}")
            # 自定义头让每个瓦片都先发一次预检；缓存 10 分钟，否则请求数翻倍（实测 12 瓦片 = 12 次预检）
            self.send_header("Access-Control-Max-Age", "600")

    def _guard(self, admin: bool = False) -> bool:
        """Host + 令牌校验。不通过时已经写好响应，调用方直接 return。"""
        if not _host_ok(self.headers.get("Host"), self.server.server_address[1]):
            self._json({"ok": False, "error": "Host 不被允许"}, 403)
            return False
        if not _token_ok(self.headers.get(TOKEN_HEADER), AUTH.token):
            self._json({"ok": False, "error": "缺少或错误的会话令牌"}, 401)
            return False
        if admin and not _token_ok(self.headers.get(ADMIN_HEADER), AUTH.admin_token):
            self._json({"ok": False, "error": "该接口只允许桌面端外壳调用"}, 403)
            return False
        return True

    def _send(
        self,
        code: int,
        body: bytes,
        ctype: str,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _json(self, obj, code: int = 200) -> None:
        self._send(
            code,
            json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    # ---- 路由 ----
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        path = urlparse(self.path).path
        if path in ("/meta", "/"):
            self._json(self.tile_server.meta())
            return
        if path == "/gaps":
            try:
                body = self.tile_server.gaps_json()
            except GapsUnreadable as e:
                self._json({"ok": False, "error": str(e)}, 422)
                return
            self._send(200, body, "application/geo+json")
            return
        if path == "/planting-points":
            qs = parse_qs(urlparse(self.path).query)
            try:
                clr = float((qs.get("clearance") or ["0.5"])[0])
            except ValueError:
                self._json({"ok": False, "error": "clearance 必须是数字"}, 400)
                return
            if not (0.0 <= clr <= 10.0):
                self._json({"ok": False, "error": "clearance 应在 0~10 m"}, 400)
                return
            try:
                min_area = float((qs.get("min_area_sqm") or ["0"])[0])
            except ValueError:
                self._json({"ok": False, "error": "min_area_sqm 必须是数字"}, 400)
                return
            if not (0.0 <= min_area <= 1_000_000.0):
                self._json({"ok": False, "error": "min_area_sqm 应在 0~1000000 m²"}, 400)
                return
            try:
                min_trees = int((qs.get("min_trees") or ["0"])[0])
            except ValueError:
                self._json({"ok": False, "error": "min_trees 必须是整数"}, 400)
                return
            if not (0 <= min_trees <= 1000):
                self._json({"ok": False, "error": "min_trees 应在 0~1000 株"}, 400)
                return
            raw_off = (qs.get("allow_off_row") or [None])[0]
            allow_off: bool | None = None
            if raw_off is not None and raw_off.strip() != "":
                allow_off = raw_off.strip().lower() in ("1", "true", "yes")
            try:
                body = self.tile_server.planting_points_json(
                    clr, min_area, min_trees, allow_off_row=allow_off,
                )
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "error": f"点位生成失败：{e}"}, 500)
                return
            self._send(200, body, "application/geo+json")
            return
        if path == "/export-status":
            qs = parse_qs(urlparse(self.path).query)
            tid = (qs.get("task_id") or [""])[0].strip()
            if not tid:
                self._json({"ok": False, "error": "缺少 task_id"}, 400)
                return
            st = _get_export_task(tid)
            if st is None:
                self._json({"ok": False, "error": f"找不到导出任务 {tid}"}, 404)
                return
            self._json(st)
            return
        if path.startswith("/tiles/"):
            parts = path.strip("/").split("/")
            # 兼容两种路由：旧版 /tiles/{z}/{x}/{y}.png 与热切换防缓存新版 /tiles/{tag}/{z}/{x}/{y}.png
            if len(parts) == 4:
                z_s, x_s, y_s = parts[1], parts[2], parts[3]
            elif len(parts) == 5:
                z_s, x_s, y_s = parts[2], parts[3], parts[4]
            else:
                self._json({"ok": False, "error": "瓦片路径应为 /tiles/{z}/{x}/{y}.png"}, 400)
                return
            try:
                z, x, y = int(z_s), int(x_s), int(y_s.split(".")[0])
            except ValueError:
                self._json({"ok": False, "error": "z/x/y 必须是整数"}, 400)
                return
            if not (0 <= z <= 22) or x < 0 or y < 0 or x >= 2 ** z or y >= 2 ** z:
                self._json({"ok": False, "error": "瓦片索引越界"}, 400)
                return
            qs = parse_qs(urlparse(self.path).query)
            req_v = (qs.get("v") or [""])[0]
            # 仅当请求带有版本号且与当前影像指纹严格匹配时才允许浏览器不可变缓存，彻底杜绝跨会话串图
            cache_hdr = (
                "private, max-age=86400, immutable"
                if len(parts) == 5 and req_v and req_v == self.tile_server.tile_version()
                else "no-store"
            )
            self._send(200, self.tile_server.tile(z, x, y), "image/png", cache_control=cache_hdr)
            return
        self._json({"ok": False, "error": f"未知路径 {path}"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not self._guard(admin=path in ("/switch-source", "/allow-root")):
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            # 13.2 第 3 层：text/plain 等"简单请求"不触发预检，必须在这里拒掉
            self._json({"ok": False, "error": "Content-Type 必须是 application/json"}, 415)
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:
            self._json({"ok": False, "error": f"JSON 解析失败：{e}"}, 400)
            return

        if path in ("/export", "/export-async"):
            gp = self.tile_server.current_gaps()
            job = job_id_for(self.tile_server.source)
            if gp is not None:
                stem = Path(gp).stem
                if stem.lower().endswith("-gaps"):
                    job = stem[: -len("-gaps")]
            outdir = export_outdir(payload.get("outdir"), job)
            if not path_allowed(outdir):
                self._json({"ok": False, "error": f"导出目录不在允许范围内：{outdir}"
                            "（请通过导出对话框重新选择目录）"}, 403)
                return
            base_obj = None
            if gp and Path(gp).exists():
                try:
                    base_obj = json.loads(Path(gp).read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    base_obj = None
            if path == "/export-async":
                self._json(_start_export_task(payload, outdir, base_obj))
                return
            try:
                self._json(export_bundle(payload, outdir, base_obj))
            except Exception as e:
                import traceback
                traceback.print_exc(file=sys.stderr)
                self._json({"ok": False, "error": f"导出失败：{e}"}, 500)
            return

        if path == "/switch-source":
            src_raw = str(payload.get("source") or "").strip()
            if not src_raw:
                self._json({"ok": False, "error": "缺少 source 参数"}, 400)
                return
            gaps_raw = payload.get("gaps")
            gaps_p = Path(str(gaps_raw).strip()) if gaps_raw else None
            if gaps_p is not None and gaps_p.suffix.lower() not in GAPS_SUFFIXES:
                self._json({"ok": False, "error": "gaps 只接受 .geojson / .json 文件"}, 400)
                return
            gaps_locked = bool(payload.get("gaps_locked", False))
            try:
                new_meta = self.tile_server.switch_source(Path(src_raw), gaps_p, gaps_locked=gaps_locked)
                self._json(new_meta)
            except FileNotFoundError as e:
                self._json({"ok": False, "error": str(e)}, 404)
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "error": f"热切换影像失败：{e}"}, 500)
            return

        if path == "/allow-root":
            # 用户在系统对话框里选过的目录，由 Rust 外壳登记进来（13.2 第 5 层）
            p = Path(str(payload.get("path") or "").strip())
            if not str(p) or not p.is_absolute() or not p.is_dir():
                self._json({"ok": False, "error": "path 必须是已存在的绝对目录"}, 400)
                return
            self._json({"ok": True, "root": AUTH.add_root(p)})
            return

        if path == "/detect":
            self._json(
                {
                    "ok": False,
                    "error": "detect 不由本服务提供",
                    "hint": (
                        "检测走 stdio NDJSON sidecar（scripts/sidecar.py），"
                        "由 Tauri 宿主 spawn 子进程调用；浏览器原型无法启动子进程。"
                        "命令行等价命令见 scripts/tile_server.py 顶部注释。"
                    ),
                },
                501,
            )
            return

        self._json({"ok": False, "error": f"未知路径 {path}"}, 404)


def main() -> int:
    ap = argparse.ArgumentParser(description="桌面端原型：本地瓦片 / 辅助服务")
    ap.add_argument("--source", default="", help="正射影像路径（默认自动探测）")
    ap.add_argument("--gaps", default="", help="检测结果 GeoJSON（默认自动探测 output/）")
    ap.add_argument(
        "--gaps-locked",
        action="store_true",
        help="信任 --gaps（宿主已算好当前区块）：不再自己扫目录、不比 mtime；"
        "文件失效时自动退回自动探测",
    )
    ap.add_argument("--host", default="127.0.0.1", help="仅监听本机（默认 127.0.0.1）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--cache", type=int, default=512, help="瓦片内存缓存条数")
    ap.add_argument(
        "--build-overviews",
        action="store_true",
        help="启动前确保影像有金字塔（默认**不修改源文件**，策略见 --ovr-mode）",
    )
    ap.add_argument(
        "--ovr-mode",
        choices=["auto", "copy", "gdal", "inplace"],
        default="auto",
        help="金字塔策略：auto=有 gdaladdo 则生成外置 .ovr，否则复制副本（都不碰源文件）；"
        "copy=总是复制副本；gdal=强制外置 .ovr（需 gdaladdo）；"
        "inplace=就地写入源文件（不可逆，需显式指定）",
    )
    ap.add_argument(
        "--overviews-only",
        action="store_true",
        help="只建金字塔后退出，不启动服务（桌面端导入影像时用；stdout 输出 JSON 事件）",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="配合 --overviews-only：只报告会怎么做，不实际写任何文件",
    )
    args = ap.parse_args()

    source = Path(args.source) if args.source else next(
        (p for p in SOURCE_CANDIDATES if p.exists()), None
    )
    if source is None or not Path(source).exists():
        print("❌ 找不到正射影像，请用 --source 指定：", file=sys.stderr)
        for p in SOURCE_CANDIDATES:
            print(f"   尝试过 {p}", file=sys.stderr)
        return 2

    source = Path(source)
    if args.overviews_only:
        return build_overviews_only(source, args.ovr_mode, args.dry_run)

    if args.build_overviews:
        try:
            source, ovr_note = ensure_overviews(
                source, data_root() / "output" / ".tile-cache", args.ovr_mode
            )
        except RuntimeError as e:
            print(f"❌ {e}", file=sys.stderr)
            return 3
        print(f"  金字塔：{ovr_note}", file=sys.stderr)
        if source != Path(args.source or source):
            print(f"  实际服务影像：{source}", file=sys.stderr)
    else:
        with rasterio.open(source) as _ds:
            if not _ds.overviews(1):
                print("  ⚠️ 影像无金字塔：低缩放级瓦片会非常慢"
                      "（z=13 约 104 s、z=15 约 35 s）。", file=sys.stderr)
                print("     加 --build-overviews 即可（默认不会修改源文件）", file=sys.stderr)

    # 结果文件：`--gaps` 显式给了就用它（但仍然会被"更新出现的文件"顶掉，
    # 见 TileServer._pick_gaps）；否则启动时先发现一次，之后每次 /gaps 再校验。
    gaps = Path(args.gaps) if args.gaps else discover_gaps(source)

    ts = TileServer(
        Path(source), gaps, cache_size=args.cache, gaps_locked=args.gaps_locked
    )
    m = ts.meta()
    print("=" * 66, file=sys.stderr)
    print("Forest Gap Detection · 本地瓦片服务", file=sys.stderr)
    print(f"  影像      : {m['source']}", file=sys.stderr)
    print(
        f"  尺寸/CRS  : {m['width']}×{m['height']} px · {m['crs']} · {m['res_m']:.3f} m/px",
        file=sys.stderr,
    )
    print(f"  金字塔    : {'有' if m['has_overviews'] else '无（已启用窗口降采样读，内存安全）'}",
          file=sys.stderr)
    if not m["has_overviews"]:
        print("              ⚠️ 无金字塔时低缩放级瓦片很慢（z=15 约 35 s、z=13 约 104 s）。", file=sys.stderr)
        print("                 建议先跑一次：--build-overviews（一次性，约 1 GB 边车文件）", file=sys.stderr)
    print(f"  检测结果  : {gaps if gaps else '（未找到，/gaps 将返回空集合）'}", file=sys.stderr)
    print("              每次 /gaps 都会重新确认是否出现了更新的结果文件"
          "（检测完不必重启服务）", file=sys.stderr)
    if args.gaps_locked:
        print("              模式：宿主锁定 —— 不再自动发现，文件失效时退回自动探测",
              file=sys.stderr)
    print(f"  监听      : http://{args.host}:{args.port}", file=sys.stderr)
    print(f"  端点      : /meta  /tiles/{{z}}/{{x}}/{{y}}.png  /gaps  "
          f"/planting-points?clearance=0.5  /export", file=sys.stderr)
    print("=" * 66, file=sys.stderr)
    sys.stderr.flush()

    env_token = os.environ.get(TOKEN_ENV, "").strip()
    tok, _adm = configure_auth(env_token or None, os.environ.get(ADMIN_TOKEN_ENV, "").strip() or None)
    if not env_token:
        # 单独用命令行启动（浏览器原型 / e2e）：自己生成并打印，前端开发模式用 VITE_FGD_TOKEN 读取。
        # 桌面端经环境变量传入令牌时**不打印**，日志与诊断包里不会出现。
        print(f"  会话令牌  : {tok}（请求头 {TOKEN_HEADER}；开发模式设 VITE_FGD_TOKEN）", file=sys.stderr)

    Handler.tile_server = ts
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止", file=sys.stderr)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    raise SystemExit(main())
