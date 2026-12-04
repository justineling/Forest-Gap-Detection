"""原始航测数据（正射影像 / DSM / 语义分割 / 树心表）的位置发现。

为什么需要它
------------
原始数据不进 git，每台电脑放的位置不同，而且 2026-12-04 起仓库里改成**按区块分子文件夹**：

    drone data/
    ├── WGR15/   WGR15.tif  dsm.tif  segment.tif  tree_info.json
    └── WGR17/   WGR17.tif  dsm.tif  segment.tif  tree_info.json

以前是平铺在 `drone data/` 下（只有 WGR17 一套）。测试探针、工具脚本各自写死
`drone data/WGR17.tif`，目录一改就全部找不到，而实景探针找不到文件时会 `[SKIP]`、
整体照样报"通过"—— 漏测没人发现。所以统一从这里找，新旧两种放法都认。

查找顺序（先命中先用）
----------------------
1. 环境变量 `FGD_<区块>_DIR`（区块目录）或 `FGD_<区块>_TIF`（影像文件，取它所在目录），
   例如 `FGD_WGR15_TIF`（`test_phase1_layer0_3.py` 早就认这个名字）；
2. 仓库 `drone data/<区块>/`（当前约定）；
3. 仓库 `drone data/`（旧的平铺放法，只在里面确有该区块影像时算命中）；
4. 仓库根 `tasks.json` 里 job 以该区块名开头的任务，取它影像所在目录（桌面端建过任务的机器）。

不写死任何一台电脑的绝对盘符（AGENTS.md / 执行单 15.16 第 4 条）。

用法
----
    from data_paths import find_block_inputs
    inp = find_block_inputs("WGR17")
    inp.tif, inp.dsm, inp.segment, inp.tree_info   # 找不到的是 None

    .venv/Scripts/python.exe scripts/data_paths.py            # 列出本机找到的区块数据
    .venv/Scripts/python.exe scripts/data_paths.py --selftest
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DRONE_DIR = ROOT / "drone data"

#: 已知区块（`main()` 列表用；`find_block_inputs` 接受任意区块名）
KNOWN_BLOCKS = ("WGR15", "WGR17")

#: 正射影像的候选文件名（WGR17 在 12-01 前叫 WGR17-002.tif，两个都认）
def _ortho_names(block: str) -> tuple[str, ...]:
    return (f"{block}.tif", f"{block}-002.tif")


@dataclass(frozen=True)
class BlockInputs:
    """一个区块的原始数据位置；找不到的项为 None。"""

    block: str
    dir: Path | None
    tif: Path | None
    dsm: Path | None
    segment: Path | None
    tree_info: Path | None

    @property
    def found(self) -> bool:
        return self.tif is not None


def _first_existing(d: Path, names: tuple[str, ...]) -> Path | None:
    for n in names:
        p = d / n
        if p.is_file():
            return p
    return None


def _tasks_dirs(block: str, root: Path) -> list[Path]:
    """仓库根 tasks.json 里属于该区块的任务影像所在目录（读不到就返回空）。"""
    f = root / "tasks.json"
    if not f.is_file():
        return []
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — tasks.json 坏了不该让找数据跟着崩
        return []
    items = raw.get("tasks", raw) if isinstance(raw, dict) else raw
    out: list[Path] = []
    if isinstance(items, list):
        for it in items:
            if not isinstance(it, dict):
                continue
            if not str(it.get("job", "")).lower().startswith(block.lower()):
                continue
            img = it.get("image") or it.get("tif_path") or it.get("ortho")
            if img:
                s = str(img)
                if s.startswith("\\\\?\\"):
                    s = s[4:]
                out.append(Path(s).parent)
    return out


def block_dir_candidates(block: str, root: Path | None = None,
                         env: dict[str, str] | None = None) -> list[Path]:
    """按优先级列出可能放着该区块数据的目录（不检查是否存在）。"""
    root = root or ROOT
    env = os.environ if env is None else env
    key = block.upper().replace(" ", "")
    cands: list[Path] = []
    if env.get(f"FGD_{key}_DIR"):
        cands.append(Path(env[f"FGD_{key}_DIR"]))
    if env.get(f"FGD_{key}_TIF"):
        cands.append(Path(env[f"FGD_{key}_TIF"]).parent)
    drone = root / "drone data"
    cands.append(drone / block)
    cands.append(drone)
    cands.extend(_tasks_dirs(block, root))
    seen: set[str] = set()
    uniq: list[Path] = []
    for c in cands:
        k = str(c).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq


def find_block_inputs(block: str, root: Path | None = None,
                      env: dict[str, str] | None = None) -> BlockInputs:
    """找一个区块的原始数据。以**找到正射影像的那个目录**为准，其余三项都在同目录里找。

    只按影像定目录：同一目录里若没有 dsm / segment / tree_info，对应项为 None，
    不会跑去别的目录拼凑——拼出来的可能是另一个区块的文件。
    `FGD_<区块>_TIF` 指向的影像文件名不必是 `<区块>.tif`，直接采用。
    """
    root = root or ROOT
    env = os.environ if env is None else env
    key = block.upper().replace(" ", "")
    explicit = env.get(f"FGD_{key}_TIF")
    if explicit and Path(explicit).is_file():
        tif: Path | None = Path(explicit)
        d: Path | None = tif.parent
    else:
        tif, d = None, None
        for c in block_dir_candidates(block, root, env):
            hit = _first_existing(c, _ortho_names(block))
            if hit is not None:
                tif, d = hit, c
                break
    if d is None:
        return BlockInputs(block, None, None, None, None, None)
    return BlockInputs(
        block=block,
        dir=d,
        tif=tif,
        dsm=_first_existing(d, ("dsm.tif",)),
        segment=_first_existing(d, ("segment.tif",)),
        tree_info=_first_existing(d, ("tree_info.json",)),
    )


def default_tree_info(block: str = "WGR17") -> Path:
    """给 argparse 当默认值：找到就用找到的，找不到返回新约定位置（报错时路径可读）。"""
    inp = find_block_inputs(block)
    return inp.tree_info or (DRONE_DIR / block / "tree_info.json")


def default_ortho(block: str = "WGR17") -> Path:
    """同上，正射影像。"""
    inp = find_block_inputs(block)
    return inp.tif or (DRONE_DIR / block / f"{block}.tif")


# --------------------------------------------------------------------------
# 自测（临时目录，不碰真实数据）
# --------------------------------------------------------------------------
def _selftest() -> int:
    import tempfile

    bad = 0

    def check(ok: bool, label: str, detail: str = "") -> None:
        nonlocal bad
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}{'  ·  ' + detail if detail else ''}")
        if not ok:
            bad += 1

    def touch(p: Path) -> Path:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return p

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        drone = root / "drone data"

        # 1) 新约定：按区块子文件夹
        touch(drone / "WGR17" / "WGR17.tif")
        touch(drone / "WGR17" / "segment.tif")
        touch(drone / "WGR17" / "tree_info.json")
        a = find_block_inputs("WGR17", root, env={})
        check(a.tif == drone / "WGR17" / "WGR17.tif" and a.segment is not None and a.dsm is None,
              "子文件夹：影像 / 语义图命中，缺 dsm 时为 None", str(a.dir))

        # 2) 旧平铺放法：只有平铺时也能找到（旧名 WGR17-002.tif 也认）
        root2 = root / "legacy"
        touch(root2 / "drone data" / "WGR17-002.tif")
        touch(root2 / "drone data" / "tree_info.json")
        b = find_block_inputs("WGR17", root2, env={})
        check(b.tif is not None and b.tif.name == "WGR17-002.tif" and b.tree_info is not None,
              "旧平铺放法 + 旧文件名仍能找到")

        # 3) 子文件夹优先于平铺；且不会把平铺目录里另一区块的文件拼进来
        touch(root2 / "drone data" / "WGR17" / "WGR17.tif")
        c = find_block_inputs("WGR17", root2, env={})
        check(c.dir == root2 / "drone data" / "WGR17" and c.tree_info is None,
              "子文件夹优先；同目录没有的项不去别处拼凑")

        # 4) 平铺目录里只有别的区块 → 不误认
        d = find_block_inputs("WGR15", root2, env={})
        check(not d.found, "平铺目录里没有 WGR15 影像 → 找不到，不误认 WGR17")

        # 5) 环境变量优先
        ext = touch(root / "elsewhere" / "anything.tif")
        e = find_block_inputs("WGR15", root, env={"FGD_WGR15_TIF": str(ext)})
        check(e.tif == ext, "FGD_<区块>_TIF 优先，且不要求文件名是 <区块>.tif")
        touch(root / "elsewhere2" / "WGR15" / "WGR15.tif")
        f = find_block_inputs("WGR15", root, env={"FGD_WGR15_DIR": str(root / "elsewhere2" / "WGR15")})
        check(f.tif is not None and f.dir == root / "elsewhere2" / "WGR15", "FGD_<区块>_DIR 优先")

        # 6) tasks.json 兜底（带 \\?\ 前缀的 Windows 长路径）
        root3 = root / "tasks"
        img = touch(root / "far" / "WGR15.tif")
        (root3).mkdir()
        (root3 / "tasks.json").write_text(
            json.dumps({"tasks": [{"job": "wgr15-north", "image": "\\\\?\\" + str(img)}]}),
            encoding="utf-8",
        )
        g = find_block_inputs("WGR15", root3, env={})
        check(g.tif == img, "tasks.json 里 job 以区块名开头的任务影像可兜底")

        # 7) 都没有
        h = find_block_inputs("WGR99", root, env={})
        check(not h.found and h.dir is None, "完全找不到 → 全部 None")

    print(f"\n{'✅ 全部通过' if bad == 0 else f'❌ {bad} 项失败'}")
    return 0 if bad == 0 else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        return _selftest()
    for b in KNOWN_BLOCKS:
        inp = find_block_inputs(b)
        print(f"{b}: {'找到' if inp.found else '没找到'}  目录={inp.dir}")
        for k in ("tif", "dsm", "segment", "tree_info"):
            print(f"    {k:<10} {getattr(inp, k)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
