# -*- coding: utf-8 -*-
"""交付基线与验证集样本的一致性检查（执行单 15.9 ②，2026-12-02）。

为什么需要
----------
`output/` 不进版本库（只有 `output/_baseline/validation-sample-150.json` 受版本控制），
所以每台电脑上的 `output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson` 可以是**不同的文件**。
2026-12-01 实际发生过：MSI 上是 11-15 交付版（1,258 块），54BJ862 上是另一份（1,655 块），
两边都叫"基线"，写进文档的数字因此对不上。若在不一致的那台机器上做 D2 标注，
150 块真值会挂到错的地块上，而且不报错。

做法
----
样本文件记录它抽自哪份基线（`baseline`：文件名、块数、SHA-256）。本脚本检查：

1. 本机基线的 SHA-256 / 块数与样本记录一致；
2. 150 块样本的编号都在基线里，类别与抽样时一致；
3. 样本有代表点（`lon` / `lat`）时，代表点落在对应地块内。

本机没有基线文件时只提示并跳过（新机器、只跑代码测试的场景），不判失败。

用法
----
    .venv/Scripts/python.exe scripts/check_baseline.py            # 检查（进 check_all）
    .venv/Scripts/python.exe scripts/check_baseline.py --update   # 有意升级基线后，重写样本里的基线指纹

`--update` 只在按 `docs/数据与交付/输出目录结构.md` 第 5 节流程**正式升级基线并重新抽样之后**使用。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_DIR = ROOT / "output" / "_baseline"
BASELINE_FILENAME = "FROZEN-BASELINE-wgr17-gaps.geojson"
LEGACY_BASELINE_FILENAME = "wgr17-final-gaps.geojson"
BASELINE = BASE_DIR / BASELINE_FILENAME
SAMPLE = BASE_DIR / "validation-sample-150.json"


def resolve_baseline_gaps(root: Path | None = None, *, warn: bool = False) -> Path | None:
    """定位冻结交付基线 GeoJSON；若新名字不存在则按兼容优先级回退到旧名。"""
    base = root or ROOT
    primary = base / "output" / "_baseline" / BASELINE_FILENAME
    if primary.exists():
        return primary
    for legacy in (
        base / "output" / "_baseline" / LEGACY_BASELINE_FILENAME,
        base / "output" / LEGACY_BASELINE_FILENAME,
    ):
        if legacy.exists():
            if warn:
                print(
                    f"[提示] 当前使用旧版基线路径 {legacy}，建议改名为 output/_baseline/{BASELINE_FILENAME}",
                    file=sys.stderr,
                )
            return legacy
    return None


def _rel(p: Path) -> str:
    try:
        return str(p.relative_to(ROOT))
    except ValueError:
        return str(p)


def sha256_of(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_baseline(p: Path) -> tuple[dict, dict]:
    """返回 ({gap_id: properties}, {gap_id: geometry dict})。"""
    obj = json.loads(p.read_text(encoding="utf-8"))
    feats = obj.get("features") or [g for b in obj.get("blocks", []) for g in b.get("gaps", [])]
    props, geoms = {}, {}
    for f in feats:
        pr = f.get("properties") or {}
        gid = pr.get("gap_id")
        if gid:
            props[gid] = pr
            geoms[gid] = f.get("geometry")
    return props, geoms


def fingerprint(p: Path, n: int) -> dict:
    return {"file": p.name, "gap_count": n, "sha256": sha256_of(p)}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="交付基线与验证集样本一致性检查")
    ap.add_argument("--update", action="store_true", help="把本机基线指纹写进样本文件（正式升级基线后用）")
    a = ap.parse_args()

    if not SAMPLE.exists():
        print(f"[FAIL] 找不到样本文件 {_rel(SAMPLE)}（它受版本控制，不应缺失）")
        return 1
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))

    baseline_path = resolve_baseline_gaps(warn=True)
    if baseline_path is None:
        print(f"[跳过] 本机没有交付基线 {_rel(BASELINE)}（output/ 不进版本库）。"
              "要做 D2 标注或真值评估的机器必须先放好它。")
        return 0

    props, geoms = load_baseline(baseline_path)
    fp = fingerprint(baseline_path, len(props))

    if a.update:
        sample["baseline"] = fp
        if sample.get("scope") in (None, "", LEGACY_BASELINE_FILENAME, BASELINE_FILENAME):
            sample["scope"] = baseline_path.name
        SAMPLE.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已写入基线指纹：{fp['gap_count']} 块 · sha256 {fp['sha256'][:12]}…")
        return 0

    bad = 0

    def ck(ok: bool, label: str, detail: str = "") -> None:
        nonlocal bad
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}" + (f"  ·  {detail}" if detail else ""))
        if not ok:
            bad += 1

    rec = sample.get("baseline") or {}
    if not rec:
        ck(False, "样本文件记录了它抽自哪份基线", "缺少 baseline 字段；确认基线无误后运行 --update")
    else:
        ck(rec.get("sha256") == fp["sha256"] and rec.get("gap_count") == fp["gap_count"],
           "本机基线就是样本抽取时的那一份",
           f"本机 {fp['gap_count']} 块 · {fp['sha256'][:12]}… / 记录 {rec.get('gap_count')} 块 · "
           f"{str(rec.get('sha256', ''))[:12]}…")

    samples = sample.get("samples") or []
    missing = [s["gap_id"] for s in samples if s["gap_id"] not in props]
    ck(not missing, "样本编号都在基线里", f"缺 {len(missing)} 块" + (f"，如 {missing[0]}" if missing else ""))
    changed = [s["gap_id"] for s in samples
               if s["gap_id"] in props and props[s["gap_id"]].get("class") != s.get("algo_class")]
    ck(not changed, "样本类别与抽样时一致", f"变了 {len(changed)} 块" + (f"，如 {changed[0]}" if changed else ""))

    with_pt = [s for s in samples if s.get("lon") is not None and s.get("lat") is not None]
    if with_pt:
        from shapely.geometry import Point, shape
        outside = [s["gap_id"] for s in with_pt
                   if s["gap_id"] in geoms and geoms[s["gap_id"]]
                   and not shape(geoms[s["gap_id"]]).covers(Point(s["lon"], s["lat"]))]
        ck(not outside, "样本代表点落在对应地块内", f"{len(with_pt) - len(outside)} / {len(with_pt)}")

    print()
    if bad:
        print(f"  ❌ {bad} 项不一致（原因见上）。修好之前，不要在这台机器上做 D2 标注或真值评估；"
              "基线不对就换回样本对应的那份文件，确认是有意升级基线则按输出目录结构.md 第 5 节重新抽样后运行 --update。")
        return 1
    print("  ✅ 基线与验证集样本一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
