"""交付基线与验证集样本的一致性检查（执行单 15.9 ②，2026-12-02）。

为什么需要
----------
`output/` 不进版本库（只有 `output/_baseline/validation-sample-150.json` 受版本控制），
所以每台电脑上的 `output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson` 可以是**不同的文件**。
2026-12-01 实际发生过：MSI 上是 11-15 交付版（1,258 块），54BJ862 上是另一份（1,655 块），
两边都叫"基线"，写进文档的数字因此对不上。若在不一致的那台机器上做 D2 标注，
150 块真值会挂到错的地块上，而且不报错。

做法（2026-12-02 晚第二版：基线升格为 v2 之后）
----
1. **当前基线是哪一份**记在受 git 跟踪的 `output/_baseline/baseline-fingerprint.json`
   （文件名、块数、SHA-256、几何指纹、升格日期 / 机器 / 来源）。本机基线的 SHA-256 / 块数与它一致即通过；
   不一致时再比几何指纹（`check_cross_machine.geometry_fingerprint`）——另一台电脑用同一份影像 + 同一代码
   重跑出来的结果内容相同、文件字节不同，也算同一份基线。这样另一台电脑拉代码后，如果还没换上新基线，会立刻报出来。
2. **每份样本对照它自己抽自的那份基线**（`validation-sample-*.json`）：
   - 抽自当前基线的（例如考试集 `validation-sample-exam-90.json`）：编号都在、类别与抽样时一致、代表点落在地块内；
   - 抽自更早基线的历史样本（例如练习集 `validation-sample-150.json`，抽自 v1）：只要求编号都在、代表点仍落在
     同编号地块内——这是 `eval_validation.py` 按位置把旧真值对到新基线上的前提；类别因规则改动而变是预期的，只提示。
3. 没有 `baseline-fingerprint.json` 时退回旧行为：以 `validation-sample-150.json` 记录的 `baseline` 为准。

本机没有基线文件时只提示并跳过（新机器、只跑代码测试的场景），不判失败。

用法
----
    .venv/Scripts/python.exe scripts/check_baseline.py            # 检查（进 check_all）
    .venv/Scripts/python.exe scripts/check_baseline.py --update   # 有意升格基线后，把本机基线写成"当前基线"

`--update` 只在按 `docs/数据与交付/输出目录结构.md` 第 5 节流程**正式升格基线之后**使用；
它只写 `baseline-fingerprint.json`，**不改样本文件**（样本记录的是它当时抽自哪份基线，改了就是篡改历史）。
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
FINGERPRINT = BASE_DIR / "baseline-fingerprint.json"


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


def _sample_source_sha(sample: dict) -> str:
    """样本记录的"抽自哪份基线"的 SHA-256（练习集写在 baseline，考试集写在 source；后者只存了前 12 位）。"""
    rec = sample.get("baseline") or sample.get("source") or {}
    return str(rec.get("sha256") or "")


def _same_sha(a: str, b: str) -> bool:
    """完整哈希与 12 位前缀都能比（考试集样本只存了前缀）。"""
    n = min(len(a), len(b))
    return n >= 12 and a[:n] == b[:n]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="交付基线与验证集样本一致性检查")
    ap.add_argument("--update", action="store_true",
                    help="把本机基线写成当前基线（baseline-fingerprint.json；正式升格基线后用）")
    ap.add_argument("--note", default="", help="与 --update 一起用：升格说明（机器、来源等），写进指纹文件")
    a = ap.parse_args()

    baseline_path = resolve_baseline_gaps(warn=True)
    if baseline_path is None:
        print(f"[跳过] 本机没有交付基线 {_rel(BASELINE)}（output/ 不进版本库）。"
              "要做标注或真值评估的机器必须先放好它。")
        return 0

    props, geoms = load_baseline(baseline_path)
    fp = fingerprint(baseline_path, len(props))

    if a.update:
        from check_cross_machine import geometry_fingerprint

        obj = json.loads(baseline_path.read_text(encoding="utf-8"))
        feats = obj.get("features") or [g for b in obj.get("blocks", []) for g in b.get("gaps", [])]
        prev = json.loads(FINGERPRINT.read_text(encoding="utf-8")) if FINGERPRINT.exists() else None
        rec = {**fp, "geometry_fp": geometry_fingerprint(feats),
               "generated_at": obj.get("generated_at"), "note": a.note,
               "previous": ({k: prev.get(k) for k in ("gap_count", "sha256", "geometry_fp", "note")}
                            if prev else None)}
        FINGERPRINT.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已写入当前基线指纹：{fp['gap_count']} 块 · sha256 {fp['sha256'][:12]}… · 几何 {rec['geometry_fp']}"
              f" → {_rel(FINGERPRINT)}（记得提交到 git）")
        return 0

    bad = 0

    def ck(ok: bool, label: str, detail: str = "") -> None:
        nonlocal bad
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}" + (f"  ·  {detail}" if detail else ""))
        if not ok:
            bad += 1

    # ① 本机基线是不是"当前基线"
    declared_sha = fp["sha256"]
    if FINGERPRINT.exists():
        cur = json.loads(FINGERPRINT.read_text(encoding="utf-8"))
        declared_sha = str(cur.get("sha256") or "")
        same_file = cur.get("sha256") == fp["sha256"] and cur.get("gap_count") == fp["gap_count"]
        if same_file:
            ck(True, "本机基线就是当前基线（baseline-fingerprint.json）",
               f"{fp['gap_count']} 块 · {fp['sha256'][:12]}…")
        else:
            # 文件字节不同时再比几何指纹：另一台电脑用同一份影像 + 同一代码重跑出来的结果，
            # 内容相同但 generated_at / 本机路径不同，文件哈希必然不同——内容一致就算同一份基线
            from check_cross_machine import geometry_fingerprint

            obj = json.loads(baseline_path.read_text(encoding="utf-8"))
            feats = obj.get("features") or [g for b in obj.get("blocks", []) for g in b.get("gaps", [])]
            geo = geometry_fingerprint(feats)
            ck(bool(cur.get("geometry_fp")) and geo == cur.get("geometry_fp"),
               "本机基线就是当前基线（文件字节不同，比几何指纹）",
               f"本机 {fp['gap_count']} 块 · {fp['sha256'][:12]}… · 几何 {geo} / 应为 {cur.get('gap_count')} 块 · "
               f"{str(cur.get('sha256', ''))[:12]}… · 几何 {cur.get('geometry_fp')}")
    else:
        rec = (json.loads(SAMPLE.read_text(encoding="utf-8")).get("baseline") or {}) if SAMPLE.exists() else {}
        ck(bool(rec) and rec.get("sha256") == fp["sha256"] and rec.get("gap_count") == fp["gap_count"],
           "本机基线就是样本抽取时的那一份（旧规则：无 baseline-fingerprint.json）",
           f"本机 {fp['gap_count']} 块 · {fp['sha256'][:12]}… / 记录 {rec.get('gap_count')} 块 · "
           f"{str(rec.get('sha256', ''))[:12]}…")

    # ② 每份样本对照它自己抽自的那份基线
    sample_files = sorted(BASE_DIR.glob("validation-sample-*.json"))
    if not sample_files:
        ck(False, "至少有一份验证集样本", f"{_rel(BASE_DIR)} 下没有 validation-sample-*.json（它们受版本控制，不应缺失）")
    for sp in sample_files:
        sample = json.loads(sp.read_text(encoding="utf-8"))
        samples = sample.get("samples") or []
        # 按"声明的当前基线"判断：本机文件可能是内容相同、字节不同的重跑结果（见 ①）
        current = _same_sha(_sample_source_sha(sample), declared_sha)
        kind = "抽自当前基线" if current else f"历史样本，抽自 {_sample_source_sha(sample)[:12] or '未记录'}…"
        print(f"  — {sp.name}（{len(samples)} 块，{kind}）")
        missing = [s["gap_id"] for s in samples if s["gap_id"] not in props]
        ck(not missing, "    编号都在当前基线里",
           f"缺 {len(missing)} 块" + (f"，如 {missing[0]}" if missing else ""))
        changed = [s["gap_id"] for s in samples
                   if s["gap_id"] in props and props[s["gap_id"]].get("class") != s.get("algo_class")]
        if current:
            ck(not changed, "    类别与抽样时一致",
               f"变了 {len(changed)} 块" + (f"，如 {changed[0]}" if changed else ""))
        elif changed:
            print(f"  [提示] 类别与抽样时不同 {len(changed)} 块（基线升格后规则变了，属预期；评估按位置对到当前结果）")
        with_pt = [s for s in samples if s.get("lon") is not None and s.get("lat") is not None]
        if with_pt:
            from shapely.geometry import Point, shape
            outside = [s["gap_id"] for s in with_pt
                       if s["gap_id"] in geoms and geoms[s["gap_id"]]
                       and not shape(geoms[s["gap_id"]]).covers(Point(s["lon"], s["lat"]))]
            ck(not outside, "    代表点落在同编号地块内", f"{len(with_pt) - len(outside)} / {len(with_pt)}")

    print()
    if bad:
        print(f"  ❌ {bad} 项不一致（原因见上）。修好之前，不要在这台机器上做标注或真值评估；"
              "本机基线不是当前基线时，按执行单 15.13 的说明换上当前基线（Google Drive 或重跑后核对指纹）。")
        return 1
    print("  ✅ 基线与验证集样本一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
