#!/usr/bin/env python3
"""用人工验证集给检测结果打分。

## 用法

    # 单份结果
    python scripts/eval_validation.py validation-gt-150.json output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson

    # 两份结果同台对比（702 版 vs 727 版 —— 决定该用哪套网格）
    python scripts/eval_validation.py validation-gt-150.json \
        output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson output/_tests/repro-b-gaps.geojson

## 三种准确率回答三个不同的问题

| 指标 | 回答什么 | 为什么不能只看这个 |
|---|---|---|
| **样本准确率** | 我标的这 150 块里对了多少 | 有偏 —— L1 必抽、L2 只抽 13%，简单平均不代表全园 |
| **加权准确率** | 全园 1,726 块大概对了多少 | Horvitz-Thompson 无偏估计。**对外报数用这个** |
| **面积准确率** | 需补种的总面积误差多大 | 业务真正付钱的那个数（大斑块判错代价远大于小碎斑） |

## 为什么权重必须由抽样端写入

每块被抽中的概率不同（L1 = 100%，L2 = 60/465 ≈ 13%）。
直接在评估端"猜"权重会错 —— 它不知道抽样时的分层配额。
所以 `validation-gt-*.json` 里每块都带 `stratum` / `weight` / `stratum_total`。

## `--merge-not-plant`：标注口径错位时的补救

真实标注里「无需补种」(2) 与「不可种植」(3) 的分界，普通人分不清 ——
前者是"树冠下、暂时空着"，后者是"路/水/房子，压根不能种"，
两者在正射影像上都是"没树的空地"。第一份真实标注就是 88 个 1 + 62 个 3、零个 2，
于是算法判 `alley_gap`（等价 2）的 15 块里有 13 块被标成 3，全部算错。

这**不是算法错，是标注口径与算法口径没对齐**。加这个开关后：
真值 2/3 合并成「不补」、预测 `not_needed`/`unplantable` 也合并成「不补」，
评估的就变成"这块该不该补"这个业务判断，而不是四分类。
`uncertain` 预测（算法说"要人看"）两边都不算 —— 它不是一个判断，不该记对也不该记错。

⚠️ 不加该参数时输出必须与加之前**逐字节一致**，所以合并口径走独立的
   `evaluate_merged()` / `print_merged()`，不碰 `evaluate()` 的任何计数。

## 退出码

0 = 打分成功；非 0 = 输入有问题（文件缺失 / 标注为空 / 结果文件读不到）。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

# 真值 4 类的名字（与前端 lib/validation.ts 的 GT_LABEL_META 保持一致）
GT_LABEL = {1: "真需补种", 2: "无需补种", 3: "不可种植", 4: "存疑"}

# 算法类别 → 真值等价类。
# ⚠️ 必须与前端 classToGt() 一字不差，否则两边打分不同 —— 那比不打分更糟。
CLASS_GROUP = {
    "open_patch": "definite_plant",
    "vacant_slot": "definite_plant",
    "manual_add": "definite_plant",
    "alley_gap": "not_needed",
    "manual_exclude": "not_needed",
    "road": "unplantable",
    "water": "unplantable",
    "office": "unplantable",
    "undeveloped": "unplantable",
    "uncertain": "review",
}
GROUP_TO_GT = {
    "definite_plant": 1,
    "not_needed": 2,
    "unplantable": 3,
    "review": 4,
}

STRATUM_LABEL = {
    "L1_top_area": "L1 最大连片空地",
    "L2_uncertain": "L2 待复核",
    "L3_plantable": "L3 其余可补种",
    "L3_alley": "L3 林间空隙",
    "L3_unplantable": "L3 不可种植",
    # 考试集（build_exam_sample.py，2026-12-02 C1）
    "X_open_vacancy": "X 开阔真空位",
    "X_alley": "X 其余林间空隙",
    "X_vacant": "X 株位空缺",
    "X_open": "X 连片空地",
    "X_uncertain": "X 不确定",
    "X_unplantable": "X 不可种植",
}
PRACTICE_PREFIX = "P·"   # 合并估计里练习集样本的层名前缀（见 combine_blobs）


def stratum_label(k: str) -> str:
    if k.startswith(PRACTICE_PREFIX):
        base = k[len(PRACTICE_PREFIX):]
        return "练习·" + STRATUM_LABEL.get(base, base)
    return STRATUM_LABEL.get(k, k)


def combine_blobs(practice: dict, exam: dict) -> dict:
    """练习集 + 考试集 → 一份可以直接交给 evaluate() 的真值（合并估计全园）。

    考试集是从"去掉练习集之后剩下的块"里分层抽的，它的权重加起来正好等于剩下的块数；
    练习集那些块本身已经全部标过，等于"已知"，所以每块权重按 1 计。
    两部分合起来，权重之和 = 全园块数，Horvitz-Thompson 估计仍然无偏。
    练习集的层名加 `P·` 前缀，避免和考试集同名的层混在一起统计。
    两份样本有同一块 → 抛 ValueError（考试集没排除干净，合并会重复计数）。
    """
    p_samples = practice.get("samples") or []
    e_samples = exam.get("samples") or []
    dup = {s["gap_id"] for s in p_samples} & {s["gap_id"] for s in e_samples}
    if dup:
        raise ValueError(f"练习集与考试集有 {len(dup)} 块重复（如 {min(dup)}），不能合并")
    samples = [{**s, "weight": 1.0, "stratum": PRACTICE_PREFIX + str(s.get("stratum", "?"))}
               for s in p_samples] + [dict(s) for s in e_samples]
    records = {**(practice.get("records") or {}), **(exam.get("records") or {})}
    return {"samples": samples, "records": records}

# ---- 合并口径（--merge-not-plant）用的标签 ----
# 只有两个真类别 + 一个"不参与计分"的桶。用中文串而不是 int，
# 是为了让混淆矩阵打印出来时直接可读（数字容易和真值 1/2/3 混淆）。
MERGE_PLANT = "补"
MERGE_NOT_PLANT = "不补"
MERGE_REVIEW = "待复核"


def class_to_gt(cls: str) -> int:
    return GROUP_TO_GT.get(CLASS_GROUP.get(cls, ""), 4)


def gt_to_merged(gt: int) -> str | None:
    """真值 → 合并口径标签。gt=4（存疑）返回 None，表示整块排除。

    ⚠️ 2 和 3 都归「不补」，但 4 不能归进来 —— 「存疑」是"人也没看清"，
       不是"不该补"，把它塞进任一边都会凭空制造对/错。
    """
    if gt == 1:
        return MERGE_PLANT
    if gt in (2, 3):
        return MERGE_NOT_PLANT
    return None


def class_to_merged(cls: str) -> str:
    """算法类别 → 合并口径标签。

    `uncertain` 落到 MERGE_REVIEW：算法自己说"要人看"，
    这既不是"补"也不是"不补"，所以既不进分子也不进分母。
    """
    group = CLASS_GROUP.get(cls, "")
    if group == "definite_plant":
        return MERGE_PLANT
    if group in ("not_needed", "unplantable"):
        return MERGE_NOT_PLANT
    return MERGE_REVIEW


def resolve_gt(sample: dict, records: dict) -> int | None:
    """取一块样本的人工真值；没标过（或只点了"跳过"）返回 None。

    「认同算法」这一支（`confirmed` 但没给 gt）把真值取成算法判定的等价类 ——
    用户点了"算法是对的"，等价于把算法类别当成真值。
    """
    rec = records.get(sample["gap_id"])
    if rec and rec.get("gt") is not None:
        return int(rec["gt"])
    if rec and rec.get("confirmed"):
        return class_to_gt(sample.get("algo_class", ""))
    return None


class ResultIndex(dict):
    """检测结果：`{gap_id: properties}`，另带几何，用于按位置核对与兜底匹配。

    是 `dict` 的子类，所以只认编号的旧调用方式（`features.get(gid)`）不受影响。

    为什么要按位置核对（2026-12-02，执行单 15.9 ①）：`gap_id` 由瓦片位置加瓦片内序号组成
    （如 `r014336_c008192-S0001`），重新检测后瓦片内序号会随多边形变化而移位，**同一编号可能指向别的地块**。
    只按编号对，会把 A 地块的人工真值记到 B 地块头上，而且不会报错。
    样本带了代表点（`lon` / `lat`，前端 `interiorPoint`）时，先看同编号地块是否包含该点，
    不包含就改按位置找；样本没有代表点时，行为与原来完全一样（只按编号）。
    """

    def __init__(self, props: dict, geoms: dict) -> None:
        super().__init__(props)
        self._geoms = geoms          # {gap_id: shapely 几何}
        self._ids: list[str] = []
        self._tree = None

    def _ensure_tree(self) -> None:
        if self._tree is None:
            from shapely.strtree import STRtree
            self._ids = list(self._geoms)
            self._tree = STRtree([self._geoms[i] for i in self._ids])

    def covers(self, gid: str, lon: float, lat: float) -> bool:
        from shapely.geometry import Point
        g = self._geoms.get(gid)
        return bool(g is not None and g.covers(Point(lon, lat)))

    def at(self, lon: float, lat: float) -> str | None:
        """包含该点的地块；有多块时取面积最小的（更具体的那块）。"""
        from shapely.geometry import Point
        if not self._geoms:
            return None
        self._ensure_tree()
        hits = self._tree.query(Point(lon, lat), predicate="covered_by")
        if len(hits) == 0:
            return None
        return min((self._ids[int(i)] for i in hits), key=lambda g: self._geoms[g].area)


def match_feature(features: dict, sample: dict) -> tuple[dict | None, str]:
    """为一块样本找结果里的对应地块。返回 `(properties 或 None, 方式)`。

    方式：`id`（编号命中且位置吻合，或样本无位置）· `relocated`（编号被别的地块复用，按位置找到）·
    `located`（编号不存在，按位置找到）· `id_mismatch`（编号存在但不在该位置，按位置也没找到）· `missing`。
    """
    gid = sample["gap_id"]
    feat = features.get(gid)
    lon, lat = sample.get("lon"), sample.get("lat")
    if lon is None or lat is None or not isinstance(features, ResultIndex):
        return feat, ("id" if feat is not None else "missing")
    if feat is not None and features.covers(gid, float(lon), float(lat)):
        return feat, "id"
    hit = features.at(float(lon), float(lat))
    if hit is not None:
        return features[hit], ("relocated" if feat is not None else "located")
    return None, ("id_mismatch" if feat is not None else "missing")


def load_features(path: Path) -> dict[str, dict]:
    """读检测结果，返回 {gap_id: properties}。

    ⚠️ 顶层 features 可能是空的 —— 整幅结果把要素放在 blocks[*].gaps 下。
       只读顶层会得到 0 块（这个坑在桌面端踩过）。
    """
    obj = json.loads(path.read_text(encoding="utf-8"))
    feats = obj.get("features") or []
    if not feats:
        for b in obj.get("blocks", []):
            feats.extend(b.get("gaps", []))
    out: dict[str, dict] = {}
    geoms: dict = {}
    from shapely.geometry import shape
    for f in feats:
        p = f.get("properties") or {}
        gid = p.get("gap_id")
        if gid:
            out[gid] = p
            try:
                if f.get("geometry"):
                    geoms[gid] = shape(f["geometry"])
            except Exception:  # noqa: BLE001 —— 几何坏了只是不能按位置核对，不影响按编号
                pass
    return ResultIndex(out, geoms)


def evaluate(gt_blob: dict, features: dict[str, dict], name: str) -> dict:
    samples = gt_blob.get("samples") or []
    records = gt_blob.get("records") or {}

    labeled = 0
    unsure = 0
    correct = 0
    w_sum = 0.0
    w_correct = 0.0
    a_sum = 0.0
    a_correct = 0.0
    confusion: Counter = Counter()
    by_stratum: dict[str, dict] = defaultdict(
        lambda: {"sampled": 0, "labeled": 0, "correct": 0, "missing": 0}
    )
    # 需补种口径（gt=1 为正类）
    tp = fp = fn = 0
    # 结果文件里找不到的样本（换了一批数据或该位置已不再是空地）
    missing = 0
    missing_gt1 = 0
    missing_correct = 0
    wm_w_sum = 0.0
    wm_w_correct = 0.0
    wm_a_sum = 0.0
    wm_a_correct = 0.0
    wm_gt1_w_sum = 0.0
    wm_gt1_w_tp = 0.0
    # 15.9 ①：按位置找到的（编号不存在 / 编号被别的地块复用）
    by_location = 0
    id_reused = 0

    for s in samples:
        gid = s["gap_id"]
        stratum = s.get("stratum", "?")
        st = by_stratum[stratum]
        st["sampled"] += 1

        # 「认同算法」→ 真值 = 算法判定的等价类（解析逻辑见 resolve_gt）
        gt = resolve_gt(s, records)
        if gt is None:
            continue

        if gt == 4:
            unsure += 1
            continue

        weight = float(s.get("weight") or 1.0)
        area = float(s.get("area_sqm") or 0.0)
        wm_w_sum += weight
        wm_a_sum += area
        if gt == 1:
            wm_gt1_w_sum += weight

        feat, how = match_feature(features, s)
        if how in ("relocated", "id_mismatch"):
            id_reused += 1
        if feat is None:
            missing += 1
            st["missing"] += 1
            # 位置上没有任何多边形覆盖 = 算法认为此处是树冠/非空地（等价 pred=2「无需补种」）
            if gt == 1:
                missing_gt1 += 1
            elif gt == 2:
                missing_correct += 1
                wm_w_correct += weight
                wm_a_correct += area
            continue
        if how in ("relocated", "located"):
            by_location += 1

        pred = class_to_gt(feat.get("class", ""))

        labeled += 1
        st["labeled"] += 1
        ok = pred == gt
        if ok:
            correct += 1
            st["correct"] += 1
            wm_w_correct += weight
            wm_a_correct += area

        w_sum += weight
        if ok:
            w_correct += weight
        a_sum += area
        if ok:
            a_correct += area

        confusion[(pred, gt)] += 1

        if gt == 1 and pred == 1:
            tp += 1
            wm_gt1_w_tp += weight
        elif gt != 1 and pred == 1:
            fp += 1
        elif gt == 1 and pred != 1:
            fn += 1

    total_eval = labeled + missing
    wm_fn = fn + missing_gt1
    return {
        "name": name,
        "total": len(samples),
        "labeled": labeled,
        "unsure": unsure,
        "pending": len(samples) - labeled - unsure - missing,
        "missing_in_result": missing,
        "missing_gt1": missing_gt1,
        "matched_by_location": by_location,
        "id_reused_elsewhere": id_reused,
        "sample_acc": correct / labeled if labeled else 0.0,
        "weighted_acc": w_correct / w_sum if w_sum else 0.0,
        "area_acc": a_correct / a_sum if a_sum else 0.0,
        "with_missing": {
            "total_evaluable": total_eval,
            "match_rate": labeled / total_eval if total_eval else 0.0,
            "sample_acc": (correct + missing_correct) / total_eval if total_eval else 0.0,
            "weighted_acc": wm_w_correct / wm_w_sum if wm_w_sum else 0.0,
            "area_acc": wm_a_correct / wm_a_sum if wm_a_sum else 0.0,
            "plantable_tp": tp,
            "plantable_fp": fp,
            "plantable_fn": wm_fn,
            "plantable_precision": tp / (tp + fp) if (tp + fp) else 0.0,
            "plantable_recall": tp / (tp + wm_fn) if (tp + wm_fn) else 0.0,
            "plantable_weighted_recall": wm_gt1_w_tp / wm_gt1_w_sum if wm_gt1_w_sum else 0.0,
        },
        "confusion": confusion,
        "by_stratum": dict(by_stratum),
        "plantable": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": tp / (tp + fp) if tp + fp else 0.0,
            "recall": tp / (tp + fn) if tp + fn else 0.0,
        },
    }


def pct(v: float) -> str:
    return f"{v * 100:5.1f}%"


def evaluate_merged(gt_blob: dict, features: dict[str, dict], name: str) -> dict:
    """合并口径打分：只回答"这块该不该补"，不区分 2 与 3。

    与 `evaluate()` 分开写而不是加一堆 if：严格口径的每个数字（含混淆矩阵的
    行和列）都要保持原样，混在一处最容易"改一个口径顺手把另一个算错"。
    代价是多遍历一遍 samples —— 150 块，无所谓。

    分母 = 真值非 4 且预测不是 `uncertain` 的块。
    `uncertain` 单列（块数 + 权重），既不记对也不记错。
    """
    samples = gt_blob.get("samples") or []
    records = gt_blob.get("records") or {}

    labeled = 0
    unsure = 0
    correct = 0
    w_sum = 0.0
    w_correct = 0.0
    review_n = 0
    review_w = 0.0
    missing = 0
    confusion: Counter = Counter()

    for s in samples:
        gt = resolve_gt(s, records)
        if gt is None:
            continue
        truth = gt_to_merged(gt)
        if truth is None:  # gt=4 存疑
            unsure += 1
            continue

        feat, _how = match_feature(features, s)
        if feat is None:
            missing += 1
            continue

        pred = class_to_merged(feat.get("class", ""))
        weight = float(s.get("weight") or 1.0)

        if pred == MERGE_REVIEW:
            review_n += 1
            review_w += weight
            continue

        labeled += 1
        ok = pred == truth
        if ok:
            correct += 1
        w_sum += weight
        if ok:
            w_correct += weight
        confusion[(pred, truth)] += 1

    return {
        "name": name,
        "total": len(samples),
        "labeled": labeled,
        "unsure": unsure,
        "pending": len(samples) - labeled - unsure - review_n,
        "missing_in_result": missing,
        "correct": correct,
        "weight_sum": w_sum,
        "review_n": review_n,
        "review_w": review_w,
        # 两个口径加起来必须等于"全部可评估样本"的权重 —— 自检里钉死这一点，
        # 防止某天有人把 `continue` 写漏导致权重凭空消失
        "weight_all": w_sum + review_w,
        "sample_acc": correct / labeled if labeled else 0.0,
        "weighted_acc": w_correct / w_sum if w_sum else 0.0,
        "confusion": confusion,
    }


def print_merged(r: dict) -> None:
    """打印合并口径的两行（待复核单列 + 结果行）。"""
    print()
    if r["review_n"]:
        print(
            f"  待复核 {r['review_n']} 块 / 权重 {r['review_w']:.0f}（不计分 —— "
            f"算法说\"要人看\"，不是一个判断）"
        )
    if r["labeled"] == 0:
        print("  合并口径：没有可计分的块")
        return
    print(
        f"  合并口径（2+3=不补，待复核不计分）  样本 {pct(r['sample_acc'])}"
        f"  加权 {pct(r['weighted_acc'])}  "
        f"（{r['labeled']} 块 / 权重 {r['weight_sum']:.0f}）"
    )


def print_report(r: dict, merged: dict | None = None) -> None:
    print("=" * 70)
    print(f"  {r['name']}")
    print("=" * 70)
    print(f"  抽样 {r['total']} 块 · 已标 {r['labeled']} · 存疑 {r['unsure']} · 未标 {r['pending']}")
    if r["missing_in_result"]:
        print(f"  ⚠️ 有 {r['missing_in_result']} 块在结果文件里找不到（换了一批数据？）")
    if r.get("id_reused_elsewhere"):
        print(f"  ⚠️ 有 {r['id_reused_elsewhere']} 块的编号在这份结果里指向了别的地块（重新检测后编号被复用），已改按位置匹配")
    if r.get("matched_by_location"):
        print(f"  ℹ️ 共 {r['matched_by_location']} 块按样本代表点的位置匹配")
    if r["labeled"] == 0:
        print("  ❌ 没有可用标注，无法打分")
        if merged is not None:
            print_merged(merged)
        return

    print()
    print(f"  样本准确率        {pct(r['sample_acc'])}   （这 {r['labeled']} 块里对了多少）")
    print(f"  ★ 全园无偏准确率  {pct(r['weighted_acc'])}   （Horvitz-Thompson 加权，对外报数用这个）")
    print(f"  面积加权准确率    {pct(r['area_acc'])}   （需补种总面积的误差口径）")

    p = r["plantable"]
    print()
    print(
        f"  「确定需补种」口径：精确率 {pct(p['precision'])} · 召回率 {pct(p['recall'])}"
        f"   （tp={p['tp']} fp={p['fp']} fn={p['fn']}）"
    )
    if p["fp"] > p["tp"] * 0.2:
        print("    ⚠️ 精确率偏低：算法报了很多「实际不用补」的块 → 多数为误报")
    if p["fn"] > p["tp"] * 0.2:
        print("    ⚠️ 召回率偏低：漏掉了很多「实际需要补」的块 → 现场会漏挖")

    wm = r.get("with_missing")
    if wm and r["missing_in_result"] > 0:
        print()
        print("  ★ 全口径（含失配样本，未命中按「非空地/不补」计 —— 防只算匹配虚高）：")
        print(
            f"    样本匹配率        {pct(wm['match_rate'])}   "
            f"（命中 {r['labeled']} / {wm['total_evaluable']} 块，真需补种漏失 {r.get('missing_gt1', 0)} 块）"
        )
        print(f"    全口径加权准确率  {pct(wm['weighted_acc'])}   （HT 加权，含失配）")
        print(
            f"    ★ 真需补种全口径召回 {pct(wm['plantable_recall'])}   "
            f"（tp={wm['plantable_tp']} / gt1={wm['plantable_tp'] + wm['plantable_fn']}，"
            f"加权召回 {pct(wm['plantable_weighted_recall'])}）"
        )
        if wm["match_rate"] < 0.85:
            print("    🚨 严重失配：超过 15% 的标注样本在新结果中消失，上方“只算匹配”准确率不可单独采信！")

    print()
    print("  各层明细：")
    for k in sorted(r["by_stratum"]):
        s = r["by_stratum"][k]
        acc = s["correct"] / s["labeled"] if s["labeled"] else 0.0
        miss_tag = f" · 失配 {s['missing']:>2}" if s.get("missing") else ""
        print(
            f"    {stratum_label(k):<16} 抽 {s['sampled']:>3} · "
            f"标 {s['labeled']:>3} · 对 {s['correct']:>3} · {pct(acc)}{miss_tag}"
        )

    print()
    print("  混淆矩阵（行=算法判定，列=人工真值）：")
    preds = sorted({p_ for p_, _ in r["confusion"]})
    actuals = sorted({a for _, a in r["confusion"]})
    head = "        " + "".join(f"{GT_LABEL[a]:>10}" for a in actuals)
    print(head)
    for pr in preds:
        row = f"  {GT_LABEL[pr]:<6}"
        for ac in actuals:
            n = r["confusion"].get((pr, ac), 0)
            row += f"{n if n else '·':>10}"
        print(row)

    # 合并口径单独成段，并把它自己的混淆矩阵一并打印 ——
    # 只给一个百分数而不给矩阵，用户无法判断"哪些块被合并救了回来"，
    # 也就无法判断这个数是可信还是被合并硬凑出来的。
    if merged is not None:
        print()
        print("  ── 合并口径（--merge-not-plant）──")
        print_merged(merged)
        if merged["labeled"]:
            mp = sorted({p_ for p_, _ in merged["confusion"]})
            ma = sorted({a for _, a in merged["confusion"]})
            print("  合并混淆矩阵（行=算法判定，列=人工真值）：")
            print("        " + "".join(f"{a:>10}" for a in ma))
            for pr in mp:
                row = f"  {pr:<6}"
                for ac in ma:
                    n = merged["confusion"].get((pr, ac), 0)
                    row += f"{n if n else '·':>10}"
                print(row)
    print()


def selftest() -> int:
    """用内置 fixture 跑一遍，确认权重与准确率算法正确。

    为什么值得有：这套打分逻辑的价值全在"数字对"。
    如果权重算错，输出依然是**一个看起来正常的百分数** —— 不会报错，只会误导决策。
    所以用能手算的小例子钉死它。
    """
    bad = 0

    def ck(ok: bool, label: str, detail: str = "") -> None:
        nonlocal bad
        print(f"  [{'OK  ' if ok else 'FAIL'}] {label}" + (f"  ·  {detail}" if detail else ""))
        if not ok:
            bad += 1

    # 4 块，权重 1 / 7 / 16 / 30；3 对 1 错
    blob = {
        "samples": [
            {"gap_id": "a", "stratum": "L1_top_area", "weight": 1, "algo_class": "open_patch", "area_sqm": 100},
            {"gap_id": "b", "stratum": "L2_uncertain", "weight": 7, "algo_class": "uncertain", "area_sqm": 50},
            {"gap_id": "c", "stratum": "L3_alley", "weight": 16, "algo_class": "alley_gap", "area_sqm": 20},
            {"gap_id": "d", "stratum": "L3_unplantable", "weight": 30, "algo_class": "road", "area_sqm": 300},
        ],
        "records": {
            "a": {"gt": 1, "confirmed": False},
            "b": {"gt": 1, "confirmed": False},   # 算法判 uncertain → 漏判
            "c": {"gt": 2, "confirmed": False},
            "d": {"gt": 3, "confirmed": False},
        },
    }
    feats = {
        "a": {"class": "open_patch"},
        "b": {"class": "uncertain"},
        "c": {"class": "alley_gap"},
        "d": {"class": "road"},
    }
    r = evaluate(blob, feats, "fixture")

    ck(r["labeled"] == 4, "标注数 4", str(r["labeled"]))
    ck(abs(r["sample_acc"] - 0.75) < 1e-9, "样本准确率 3/4", f"{r['sample_acc']:.4f}")
    ck(
        abs(r["weighted_acc"] - 47 / 54) < 1e-9,
        "★ 加权准确率 47/54（必须 ≠ 3/4，否则权重没生效）",
        f"{r['weighted_acc']:.4f}",
    )
    ck(
        abs(r["area_acc"] - 420 / 470) < 1e-9,
        "面积加权 420/470",
        f"{r['area_acc']:.4f}",
    )
    ck(
        r["weighted_acc"] != r["sample_acc"],
        "★ 加权与样本准确率不相同",
    )
    ck(r["plantable"]["tp"] == 1 and r["plantable"]["fp"] == 0 and r["plantable"]["fn"] == 1,
       "需补种口径 tp/fp/fn = 1/0/1",
       f"{r['plantable']['tp']}/{r['plantable']['fp']}/{r['plantable']['fn']}")
    ck(abs(r["plantable"]["recall"] - 0.5) < 1e-9, "召回率 0.5")
    ck(abs(r["plantable"]["precision"] - 1.0) < 1e-9, "精确率 1.0")

    # 认同算法 → 真值 = 算法等价类
    blob2 = {
        "samples": [{"gap_id": "x", "stratum": "L1_top_area", "weight": 1,
                     "algo_class": "open_patch", "area_sqm": 10}],
        "records": {"x": {"gt": None, "confirmed": True}},
    }
    r2 = evaluate(blob2, {"x": {"class": "open_patch"}}, "confirm")
    ck(r2["labeled"] == 1 and abs(r2["sample_acc"] - 1.0) < 1e-9, "认同算法 → 判对")

    # 存疑单列
    blob3 = {
        "samples": [{"gap_id": "y", "stratum": "L1_top_area", "weight": 1,
                     "algo_class": "open_patch", "area_sqm": 10}],
        "records": {"y": {"gt": 4, "confirmed": False}},
    }
    r3 = evaluate(blob3, {"y": {"class": "open_patch"}}, "unsure")
    ck(r3["unsure"] == 1 and r3["labeled"] == 0, "存疑单列、不计入分母")

    # 结果文件里找不到该块
    blob4 = {
        "samples": [{"gap_id": "z", "stratum": "L1_top_area", "weight": 1,
                     "algo_class": "open_patch", "area_sqm": 10}],
        "records": {"z": {"gt": 1, "confirmed": False}},
    }
    r4 = evaluate(blob4, {}, "missing")
    ck(r4["missing_in_result"] == 1, "结果里缺该块 → 记 missing 而不是崩")

    # 类别映射必须与前端一致
    ck(class_to_gt("open_patch") == 1 and class_to_gt("uncertain") == 4,
       "class_to_gt 与前端 classToGt 一致")
    ck(class_to_gt("undeveloped") == 3, "undeveloped → 不可种植")

    # ---- 合并口径（--merge-not-plant）三项 ----
    # ① 同一块：算法判 alley_gap（等价 gt=2），人工标 3。
    #    严格口径算错，合并口径算对 —— 这正是第一份真实标注里
    #    L3_alley 层 15 块里 13 块被判错的原因（不是算法错，是口径错位）。
    blob5 = {
        "samples": [{"gap_id": "m1", "stratum": "L3_alley", "weight": 16,
                     "algo_class": "alley_gap", "area_sqm": 40}],
        "records": {"m1": {"gt": 3, "confirmed": False}},
    }
    f5 = {"m1": {"class": "alley_gap"}}
    s5 = evaluate(blob5, f5, "strict")
    m5 = evaluate_merged(blob5, f5, "merged")
    ck(s5["sample_acc"] == 0.0 and m5["sample_acc"] == 1.0,
       "合并口径：alley_gap 预测 + gt=3 算对（严格口径算错）",
       f"严格 {s5['sample_acc']:.2f} / 合并 {m5['sample_acc']:.2f}")

    # ② `uncertain` 预测不进分母：算法说"要人看"不是一个判断，
    #    记它对会把待复核桶虚报成准确，记它错会把算法冤枉成很差。
    blob6 = {
        "samples": [
            {"gap_id": "u1", "stratum": "L2_uncertain", "weight": 7,
             "algo_class": "uncertain", "area_sqm": 50},
            {"gap_id": "u2", "stratum": "L2_uncertain", "weight": 7,
             "algo_class": "uncertain", "area_sqm": 50},
            {"gap_id": "u3", "stratum": "L1_top_area", "weight": 1,
             "algo_class": "open_patch", "area_sqm": 100},
        ],
        "records": {"u1": {"gt": 1}, "u2": {"gt": 3}, "u3": {"gt": 1}},
    }
    f6 = {"u1": {"class": "uncertain"}, "u2": {"class": "uncertain"},
          "u3": {"class": "open_patch"}}
    m6 = evaluate_merged(blob6, f6, "merged")
    ck(m6["labeled"] == 1 and m6["review_n"] == 2 and abs(m6["sample_acc"] - 1.0) < 1e-9,
       "合并口径：uncertain 预测不进分母",
       f"计分 {m6['labeled']} / 待复核 {m6['review_n']}")

    # ③ 权重守恒：计分的那部分 + 待复核那部分必须等于全部可评估权重。
    #    这条是防"某天有人把 continue 写漏 / 逻辑改写后某桶权重凭空消失"——
    #    权重丢一半时，准确率照样是个漂亮的百分数，没人看得出来。
    ck(abs(m6["weight_all"] - 15.0) < 1e-9,
       "合并口径：计分权重 + 待复核权重 = 总权重（没有凭空消失）",
       f"{m6['weight_sum']:.0f} + {m6['review_w']:.0f} = {m6['weight_all']:.0f}")

    # ④ 15.9 ①：编号被复用时按位置匹配（重新检测后 S0001 指向了另一块地）
    from shapely.geometry import box
    gt_loc = {
        "samples": [
            {"gap_id": "S1", "stratum": "L1_top_area", "weight": 1, "algo_class": "open_patch",
             "area_sqm": 100, "lon": 0.5, "lat": 0.5},
            {"gap_id": "S9", "stratum": "L1_top_area", "weight": 1, "algo_class": "open_patch",
             "area_sqm": 100, "lon": 5.5, "lat": 5.5},
            {"gap_id": "S2", "stratum": "L1_top_area", "weight": 1, "algo_class": "open_patch",
             "area_sqm": 100},
        ],
        "records": {"S1": {"gt": 1}, "S9": {"gt": 3}, "S2": {"gt": 1}},
    }
    # 新结果：S1 被复用到 (5,5) 那块（道路），原 (0,0) 那块现在叫 S7（连片空地）；S9 不存在
    idx = ResultIndex(
        {"S1": {"class": "road"}, "S7": {"class": "open_patch"}, "S2": {"class": "open_patch"}},
        {"S1": box(5, 5, 6, 6), "S7": box(0, 0, 1, 1), "S2": box(10, 10, 11, 11)},
    )
    f_s1, how_s1 = match_feature(idx, gt_loc["samples"][0])
    ck(how_s1 == "relocated" and f_s1["class"] == "open_patch",
       "编号被复用：S1 改按位置匹配到原地块（现名 S7）", how_s1)
    f_s9, how_s9 = match_feature(idx, gt_loc["samples"][1])
    ck(how_s9 == "located" and f_s9["class"] == "road", "编号不存在：S9 按位置找到", how_s9)
    f_s2, how_s2 = match_feature(idx, gt_loc["samples"][2])
    ck(how_s2 == "id" and f_s2["class"] == "open_patch", "样本无代表点：仍只按编号（旧行为）", how_s2)
    r_loc = evaluate(gt_loc, idx, "loc")
    ck(r_loc["labeled"] == 3 and r_loc["correct" if "correct" in r_loc else "sample_acc"] == 1.0
       and r_loc["matched_by_location"] == 2 and r_loc["id_reused_elsewhere"] == 1,
       "按位置匹配后三块全对、计数正确",
       f"按位置 {r_loc['matched_by_location']} · 编号复用 {r_loc['id_reused_elsewhere']}")
    # 不按位置核对时（普通 dict），S1 会被错误地记到道路上 —— 这正是要防的错
    r_old = evaluate(gt_loc, {"S1": {"class": "road"}, "S2": {"class": "open_patch"}}, "old")
    ck(r_old["sample_acc"] < 1.0, "反例：只按编号时 S1 被记到道路上、准确率被拉低",
       f"{r_old['sample_acc'] * 100:.0f}%")

    # ⑤ C1：练习集 + 考试集合并估计（练习集按已知、权重 1；考试集按自己的权重推到其余块）
    prac = {"samples": [{"gap_id": "p1", "stratum": "L2_uncertain", "weight": 7, "algo_class": "uncertain",
                         "area_sqm": 10},
                        {"gap_id": "p2", "stratum": "L3_alley", "weight": 16, "algo_class": "alley_gap",
                         "area_sqm": 10}],
            "records": {"p1": {"gt": 4}, "p2": {"gt": 2}}}
    exam = {"samples": [{"gap_id": "e1", "stratum": "X_alley", "weight": 10, "algo_class": "alley_gap",
                         "area_sqm": 10},
                        {"gap_id": "e2", "stratum": "X_vacant", "weight": 5, "algo_class": "vacant_slot",
                         "area_sqm": 10}],
            "records": {"e1": {"gt": 1}, "e2": {"gt": 1}}}
    feats_c = {"p1": {"class": "uncertain"}, "p2": {"class": "alley_gap"},
               "e1": {"class": "alley_gap"}, "e2": {"class": "vacant_slot"}}
    comb = combine_blobs(prac, exam)
    ck([s["weight"] for s in comb["samples"]] == [1.0, 1.0, 10, 5],
       "合并：练习集权重一律按 1，考试集保留自己的权重")
    ck({s["stratum"] for s in comb["samples"]} == {"P·L2_uncertain", "P·L3_alley", "X_alley", "X_vacant"},
       "合并：练习集层名加 P· 前缀，不与考试集混层")
    rc = evaluate(comb, feats_c, "comb")
    # 计分：p1 存疑不计；p2 对（w1）；e1 错（w10）；e2 对（w5）→ (1 + 5) / (1 + 10 + 5)
    ck(abs(rc["weighted_acc"] - 6 / 16) < 1e-12, "合并估计 = Σ 权重·正确 / Σ 权重（手算 6/16）",
       f"{rc['weighted_acc'] * 100:.2f}%")
    try:
        combine_blobs(prac, {"samples": [dict(prac["samples"][0])], "records": {}})
        ck(False, "两份样本有重复块 → 必须报错")
    except ValueError:
        ck(True, "两份样本有重复块 → 报错（考试集没排除干净，合并会重复计数）")

    # ⑥ 2026-12-07 失配样本全口径（防"丢一半样本还报高准确率"的评估盲区）
    blob_miss = {
        "samples": [
            {"gap_id": "g1", "stratum": "L1_top_area", "weight": 1, "algo_class": "open_patch", "area_sqm": 100},
            {"gap_id": "g2", "stratum": "L1_top_area", "weight": 1, "algo_class": "open_patch", "area_sqm": 100},
            {"gap_id": "g3", "stratum": "L3_alley", "weight": 10, "algo_class": "alley_gap", "area_sqm": 20},
        ],
        "records": {"g1": {"gt": 1}, "g2": {"gt": 1}, "g3": {"gt": 2}},
    }
    # g2 消失（漏检）、g3 消失（算法也认为无需补种）
    r_miss = evaluate(blob_miss, {"g1": {"class": "open_patch"}}, "miss_case")
    wm_m = r_miss["with_missing"]
    ck(r_miss["missing_in_result"] == 2 and r_miss["missing_gt1"] == 1,
       "失配统计：总失配 2、其中真需补种漏失 1",
       f"missing={r_miss['missing_in_result']}, gt1={r_miss['missing_gt1']}")
    ck(abs(r_miss["plantable"]["recall"] - 1.0) < 1e-9 and abs(wm_m["plantable_recall"] - 0.5) < 1e-9,
       "★ 含失配真需补种召回 = 0.50（只算匹配曾虚报 1.00）",
       f"matched={r_miss['plantable']['recall']:.2f}, with_missing={wm_m['plantable_recall']:.2f}")
    ck(abs(wm_m["weighted_acc"] - 11.0 / 12.0) < 1e-9,
       "含失配加权准确率（g1对+w1, g2漏+w1错, g3非空地+w10对 → 11/12）",
       f"{wm_m['weighted_acc']:.4f}")

    print()
    if bad == 0:
        print("  ✅ 全部通过")
        return 0
    print(f"  ❌ {bad} 项失败")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="用人工验证集给检测结果打分")
    ap.add_argument("gt", nargs="?", help="validation-gt-*.json（桌面端「导出标注 JSON」产出的）")
    ap.add_argument("results", nargs="*", help="一个或多个检测结果 geojson（同台对比）")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出（给脚本用）")
    ap.add_argument("--selftest", action="store_true", help="用内置 fixture 自检（不需要真实数据）")
    ap.add_argument(
        "--merge-not-plant",
        action="store_true",
        help="把真值 2/3 与预测 not_needed/unplantable 合并成「不补」，"
        "uncertain 预测不计分（标注分不清 2 与 3 时用）",
    )
    ap.add_argument(
        "--combine",
        default=None,
        metavar="PRACTICE_GT",
        help="gt 是考试集时，再把练习集（如 validation-gt-150.json）当作已知部分（每块权重 1）"
        "合并估计全园；考试集必须是从同一份结果里排除练习集后抽的（build_exam_sample.py）",
    )
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if not args.gt or not args.results:
        ap.error("需要 gt 与至少一个 results（或用 --selftest）")

    gt_path = Path(args.gt)
    if not gt_path.exists():
        print(f"❌ 找不到标注文件：{gt_path}", file=sys.stderr)
        return 2
    blob = json.loads(gt_path.read_text(encoding="utf-8"))
    if not blob.get("samples"):
        print("❌ 标注文件里没有 samples（是不是导错了文件？）", file=sys.stderr)
        return 2

    if not blob.get("records"):
        print("⚠️ 标注文件里没有 records —— 一块都还没标", file=sys.stderr)

    combined_blob = None
    if args.combine:
        cp = Path(args.combine)
        if not cp.exists():
            print(f"❌ 找不到练习集标注文件：{cp}", file=sys.stderr)
            return 2
        try:
            combined_blob = combine_blobs(json.loads(cp.read_text(encoding="utf-8")), blob)
        except ValueError as e:
            print(f"❌ {e}", file=sys.stderr)
            return 2

    reports = []
    merged_reports = []
    combined_reports = []
    for rp in args.results:
        p = Path(rp)
        if not p.exists():
            print(f"❌ 找不到结果文件：{p}", file=sys.stderr)
            return 2
        feats = load_features(p)
        reports.append(evaluate(blob, feats, p.name))
        if args.merge_not_plant:
            merged_reports.append(evaluate_merged(blob, feats, p.name))
        if combined_blob is not None:
            combined_reports.append(evaluate(combined_blob, feats, f"{p.name}（练习集 + 考试集 合并估计全园）"))

    if args.json:
        out = []
        for i, r in enumerate(reports):
            d = {
                k: v
                for k, v in r.items()
                if k not in ("confusion", "by_stratum")
            } | {
                "confusion": [
                    {"pred": k[0], "actual": k[1], "count": v}
                    for k, v in r["confusion"].items()
                ],
                "by_stratum": r["by_stratum"],
            }
            if args.merge_not_plant:
                m = merged_reports[i]
                d["merged"] = {
                    k: v
                    for k, v in m.items()
                    if k != "confusion"
                } | {
                    "confusion": [
                        {"pred": k[0], "actual": k[1], "count": v}
                        for k, v in m["confusion"].items()
                    ]
                }
            if combined_reports:
                c = combined_reports[i]
                d["combined"] = {k: v for k, v in c.items() if k != "confusion"} | {
                    "confusion": [
                        {"pred": k[0], "actual": k[1], "count": v}
                        for k, v in c["confusion"].items()
                    ]
                }
            out.append(d)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    for i, r in enumerate(reports):
        print_report(r, merged_reports[i] if args.merge_not_plant else None)
        if combined_reports:
            print_report(combined_reports[i])

    # 多份结果时给一句结论，省得用户自己比（任意结果有失配时按含失配全口径排序，防虚高胜出）
    if len(reports) > 1:
        any_miss = any(r["missing_in_result"] > 0 for r in reports)
        score_of = (lambda x: x["with_missing"]["weighted_acc"]) if any_miss else (lambda x: x["weighted_acc"])
        print("=" * 70)
        print("  对比结论（按全园无偏准确率" + (" · 含失配全口径" if any_miss else "") + "）")
        print("=" * 70)
        best = max(reports, key=score_of)
        for r in sorted(reports, key=lambda x: -score_of(x)):
            mark = " ★ 更优" if r is best else ""
            if any_miss:
                wm = r["with_missing"]
                print(
                    f"    {r['name']:<36} 全口径 {pct(wm['weighted_acc'])} "
                    f"(召回 {pct(wm['plantable_recall'])} · 匹配 {pct(wm['match_rate'])}){mark}"
                )
            else:
                print(f"    {r['name']:<40} {pct(r['weighted_acc'])}{mark}")
        if len(reports) == 2 and abs(score_of(reports[0]) - score_of(reports[1])) < 0.02:
            print()
            print("    ⚠️ 两者差距 < 2 个百分点 —— **在当前标注量下不可区分**。")
            print("       要么加标更多块，要么认为二者等价（那就保持交付基线不动）。")
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
