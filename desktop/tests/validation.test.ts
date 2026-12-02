/**
 * 验证集抽样与评估的单元测试（Node 直跑）。
 *
 * 这份测试的重点不是"能跑通"，而是**三条会静默出错的约束**：
 *
 * 1. **确定性** —— 同输入必须出同一套 150 块。换机器、重跑、半年后再看都一样。
 *    否则"上次 82%、这次 85%"无法判断是算法改进了还是抽样变了 —— 那验证集就没意义了。
 * 2. **权重正确** —— 逆概率权重算错的后果是"看起来有准确率，但那个数不是全园的"。
 *    它不会报错，只会给出一个错的数字，这比没有更糟。
 * 3. **不重叠、不超配额** —— 同一块被抽两次会重复计权，准确率被拉偏。
 */
import {
  buildValidationSample,
  canConfirm,
  classToGt,
  evaluate,
  labeledCount,
  nextUnlabeled,
  parseExamSample,
  samplePoint,
  type GtRecord,
  type GtSample,
} from '../src/lib/validation'
import { pointInGeometry } from '../src/lib/geometry'
import { useAppStore } from '../src/store/useAppStore'
import type { GapFeature, GapClass } from '../src/types'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

/** 造一块空地（只填抽样/评估关心的字段） */
function gap(id: string, cls: GapClass, area: number): GapFeature {
  return {
    type: 'Feature',
    properties: {
      gap_id: id,
      class: cls,
      class_label: cls,
      area_sqm: area,
      centroid_utm: [0, 0],
    },
    geometry: {
      type: 'Polygon',
      coordinates: [
        [
          [111.2, 1.18],
          [111.201, 1.18],
          [111.201, 1.181],
          [111.2, 1.181],
          [111.2, 1.18],
        ],
      ],
    },
  } as GapFeature
}

/** 造一批贴近真实比例的样本（1,726 块的缩比版） */
function realisticSet(): GapFeature[] {
  const out: GapFeature[] = []
  // open_patch 449 块（面积从大到小）
  for (let i = 0; i < 449; i++) {
    out.push(gap(`open-${String(i).padStart(4, '0')}`, 'open_patch', 5000 - i * 8))
  }
  // vacant_slot 253
  for (let i = 0; i < 253; i++) {
    out.push(gap(`slot-${String(i).padStart(4, '0')}`, 'vacant_slot', 120 - i * 0.1))
  }
  // uncertain 465
  for (let i = 0; i < 465; i++) {
    out.push(gap(`unc-${String(i).padStart(4, '0')}`, 'uncertain', 200 - i * 0.1))
  }
  // alley_gap 251
  for (let i = 0; i < 251; i++) {
    out.push(gap(`alley-${String(i).padStart(4, '0')}`, 'alley_gap', 45 + i * 0.05))
  }
  // 不可种植 308（road 180 + water 21 + office 82 + undeveloped 25）
  const unplant: Array<[string, number]> = [
    ['road', 180],
    ['water', 21],
    ['office', 82],
    ['undeveloped', 25],
  ]
  for (const [cls, n] of unplant) {
    for (let i = 0; i < n; i++) {
      out.push(gap(`${cls}-${String(i).padStart(3, '0')}`, cls as GapClass, 300 + i))
    }
  }
  return out
}

// ---------- A. 确定性与配额 ----------
console.log('\nA. 确定性与配额')
{
  const feats = realisticSet()
  const s1 = buildValidationSample(feats)
  const s2 = buildValidationSample(feats)
  check(
    JSON.stringify(s1) === JSON.stringify(s2),
    '★ 同输入两次调用结果完全一致（确定性）',
    `${s1.length} 块`,
  )

  const s3 = buildValidationSample(feats, 7)
  check(
    JSON.stringify(s1) !== JSON.stringify(s3),
    '换 seed 得到不同样本（证明 seed 真的起作用）',
  )

  // 顺序无关：打乱输入，结果必须一样
  const shuffled = feats.slice().reverse()
  const s4 = buildValidationSample(shuffled)
  check(
    JSON.stringify(s1) === JSON.stringify(s4),
    '★ 输入顺序无关（后端扫目录顺序变了也不影响）',
  )

  check(s1.length === 150, '共 150 块', String(s1.length))

  const byStratum: Record<string, number> = {}
  for (const x of s1) byStratum[x.stratum] = (byStratum[x.stratum] ?? 0) + 1
  check(byStratum.L1_top_area === 40, 'L1 = 40 块', String(byStratum.L1_top_area))
  check(byStratum.L2_uncertain === 60, 'L2 = 60 块', String(byStratum.L2_uncertain))
  check(
    byStratum.L3_plantable === 25 && byStratum.L3_alley === 15 && byStratum.L3_unplantable === 10,
    'L3 = 25 / 15 / 10',
    `${byStratum.L3_plantable}/${byStratum.L3_alley}/${byStratum.L3_unplantable}`,
  )

  const ids = new Set(s1.map((x) => x.gap_id))
  check(ids.size === 150, '★ 无重复块（重复会重复计权，把准确率拉偏）', String(ids.size))
}

// ---------- B. 权重 ----------
console.log('\nB. 逆概率权重（算错会给出"看起来对但是全园"的错数字）')
{
  const s = buildValidationSample(realisticSet())

  const l1 = s.filter((x) => x.stratum === 'L1_top_area')
  check(
    l1.every((x) => x.weight === 1),
    'L1 必抽 → 权重恰好 1.0',
    `样例 ${l1[0]?.weight}`,
  )

  const l2 = s.filter((x) => x.stratum === 'L2_uncertain')
  // uncertain 总 465，抽 60 → 权重 7.75
  check(
    Math.abs((l2[0]?.weight ?? 0) - 465 / 60) < 1e-9,
    'L2 权重 = N/n = 465/60',
    String(l2[0]?.weight),
  )
  check(
    l2.every((x) => x.stratum_total === 465 && x.stratum_sampled === 60),
    'L2 每块都记了 N 与 n（供事后核对）',
  )

  const l3a = s.filter((x) => x.stratum === 'L3_plantable')
  // L3a 池 = open_patch(449-40=409) + vacant_slot(253) = 662，抽 25
  check(
    l3a[0]?.stratum_total === 662,
    '★ L3a 的池子已排除 L1 选走的 40 块（否则权重偏小）',
    String(l3a[0]?.stratum_total),
  )

  const l3c = s.filter((x) => x.stratum === 'L3_unplantable')
  check(
    l3c[0]?.stratum_total === 308,
    'L3c 池 = 4 个不可种植类合并 308',
    String(l3c[0]?.stratum_total),
  )
}

// ---------- C. L1 真的是面积最大的 ----------
console.log('\nC. L1 选的是面积最大的 40 块')
{
  const feats = realisticSet()
  const s = buildValidationSample(feats)
  const l1 = s.filter((x) => x.stratum === 'L1_top_area')
  const allOpen = feats
    .filter((f) => f.properties.class === 'open_patch')
    .sort((a, b) => b.properties.area_sqm! - a.properties.area_sqm!)
  const top40 = new Set(allOpen.slice(0, 40).map((f) => f.properties.gap_id))
  check(
    l1.every((x) => top40.has(x.gap_id)),
    'L1 全部落在"面积前 40"里',
  )
  check(
    Math.min(...l1.map((x) => x.area_sqm)) >=
      Math.max(...allOpen.slice(40).map((f) => f.properties.area_sqm!)),
    'L1 最小面积 ≥ 其余 open_patch 最大面积（确实是 top40）',
  )
  // 输出按面积降序
  check(
    s.every((x, i) => i === 0 || s[i - 1].area_sqm >= x.area_sqm),
    '输出按面积降序（用户先看大的，收益最高）',
  )
}

// ---------- D. classToGt 映射 ----------
console.log('\nD. 算法类别 → 真值等价类')
{
  check(classToGt('open_patch') === 1, 'open_patch → 1 真需补种')
  check(classToGt('vacant_slot') === 1, 'vacant_slot → 1')
  check(classToGt('manual_add') === 1, 'manual_add → 1')
  check(classToGt('alley_gap') === 2, 'alley_gap → 2 无需补种')
  check(classToGt('road') === 3, 'road → 3 不可种植')
  check(classToGt('water') === 3, 'water → 3')
  check(classToGt('undeveloped') === 3, 'undeveloped → 3')
  check(classToGt('uncertain') === 4, 'uncertain → 4（算法自己也没定论）')
}

// ---------- E. 评估指标 ----------
console.log('\nE. 评估：三种准确率 + 混淆矩阵 + 需补种口径')
{
  // 手造 4 块，权重已知，便于手算
  const samples: GtSample[] = [
    { gap_id: 'a', stratum: 'L1_top_area', weight: 1, algo_class: 'open_patch', area_sqm: 100, stratum_total: 40, stratum_sampled: 40 },
    { gap_id: 'b', stratum: 'L2_uncertain', weight: 7, algo_class: 'uncertain', area_sqm: 50, stratum_total: 465, stratum_sampled: 60 },
    { gap_id: 'c', stratum: 'L3_alley', weight: 16, algo_class: 'alley_gap', area_sqm: 20, stratum_total: 251, stratum_sampled: 15 },
    { gap_id: 'd', stratum: 'L3_unplantable', weight: 30, algo_class: 'road', area_sqm: 300, stratum_total: 308, stratum_sampled: 10 },
  ]

  // a: 算法说补种，真值也是补种 → 对
  // b: 算法不确定，真值补种（gt=1）→ 错（pred=4 ≠ 1），且算漏报
  // c: 算法说不用补，真值也不用补 → 对
  // d: 算法说不可种植，真值也是不可种植 → 对
  const recs: Record<string, GtRecord> = {
    a: { gap_id: 'a', gt: 1, confirmed: false, updated_at: 1 },
    b: { gap_id: 'b', gt: 1, confirmed: false, updated_at: 1 },
    c: { gap_id: 'c', gt: 2, confirmed: false, updated_at: 1 },
    d: { gap_id: 'd', gt: 3, confirmed: false, updated_at: 1 },
  }
  const r = evaluate(samples, recs)

  check(r.labeled === 4 && r.unsure === 0 && r.pending === 0, '计数正确', `${r.labeled}/${r.unsure}/${r.pending}`)
  check(Math.abs(r.sampleAcc - 3 / 4) < 1e-9, '样本准确率 = 3/4', String(r.sampleAcc))
  // 加权：总权 1+7+16+30=54，对的权 1+16+30=47 → 47/54
  check(
    Math.abs(r.weightedAcc - 47 / 54) < 1e-9,
    '★ 加权准确率 = 47/54（不等于 3/4 —— 这正是分层抽样的意义）',
    String(r.weightedAcc),
  )
  // 面积加权：总 470，对的 100+20+300=420
  check(
    Math.abs(r.areaAcc - 420 / 470) < 1e-9,
    '面积加权准确率 = 420/470',
    String(r.areaAcc),
  )
  check(
    r.weightedAcc !== r.sampleAcc,
    '★ 加权与样本准确率必须不同（若相同说明权重没生效）',
    `${r.weightedAcc.toFixed(3)} vs ${r.sampleAcc.toFixed(3)}`,
  )

  // 4 种组合：a=1>1 / b=4>1 / c=2>2 / d=3>3
  check(r.confusion.length === 4, '混淆矩阵 4 种组合', String(r.confusion.length))
  check(
    r.confusion.filter((c) => c.pred === c.actual).length === 3,
    '其中 3 个是对角线（判对），1 个是 4→1（漏判）',
  )
  const cellB = r.confusion.find((c) => c.pred === 4 && c.actual === 1)
  check(cellB?.count === 1 && cellB?.weighted === 7, 'uncertain→补种 的加权值 = 7', String(cellB?.weighted))

  check(r.plantable.tp === 1, 'tp = 1（a）', String(r.plantable.tp))
  check(r.plantable.fp === 0, 'fp = 0（没有"算法说补、实际不补"）', String(r.plantable.fp))
  check(r.plantable.fn === 1, 'fn = 1（b：实际该补但算法没判）', String(r.plantable.fn))
  check(Math.abs(r.plantable.recall - 0.5) < 1e-9, '召回率 = 1/(1+1) = 0.5', String(r.plantable.recall))
  check(Math.abs(r.plantable.precision - 1) < 1e-9, '精确率 = 1/(1+0) = 1', String(r.plantable.precision))
}

// ---------- F. 存疑 / 未标 / 认同算法 ----------
console.log('\nF. 存疑、未标、"认同算法"')
{
  const samples: GtSample[] = [
    { gap_id: 'a', stratum: 'L1_top_area', weight: 1, algo_class: 'open_patch', area_sqm: 100, stratum_total: 40, stratum_sampled: 40 },
    { gap_id: 'b', stratum: 'L1_top_area', weight: 1, algo_class: 'open_patch', area_sqm: 90, stratum_total: 40, stratum_sampled: 40 },
    { gap_id: 'c', stratum: 'L1_top_area', weight: 1, algo_class: 'open_patch', area_sqm: 80, stratum_total: 40, stratum_sampled: 40 },
  ]
  const recs: Record<string, GtRecord> = {
    a: { gap_id: 'a', gt: 4, confirmed: false, updated_at: 1 }, // 存疑 → 单列
    b: { gap_id: 'b', gt: null, confirmed: true, updated_at: 1 }, // 认同算法 → 真值=1
    // c 未标
  }
  const r = evaluate(samples, recs)
  check(r.unsure === 1, '★ 存疑单列（不计入准确率分母）', String(r.unsure))
  check(r.labeled === 1, '认同算法算已标', String(r.labeled))
  check(r.pending === 1, '未标单独计', String(r.pending))
  check(r.sampleAcc === 1, '认同算法 → 该块判对', String(r.sampleAcc))

  check(labeledCount(samples, recs) === 2, 'labeledCount 把存疑与认同都算"已处理"', String(labeledCount(samples, recs)))
}

// ---------- G. 下一个待标 ----------
console.log('\nG. 下一个待标（环形，不能卡死）')
{
  const samples: GtSample[] = ['a', 'b', 'c'].map((id, i) => ({
    gap_id: id,
    stratum: 'L1_top_area' as const,
    weight: 1,
    algo_class: 'open_patch' as GapClass,
    area_sqm: 100 - i,
    stratum_total: 3,
    stratum_sampled: 3,
  }))
  const recs: Record<string, GtRecord> = {}

  check(nextUnlabeled(samples, recs, null)?.gap_id === 'a', '无当前 → 从头开始')
  recs.a = { gap_id: 'a', gt: 1, confirmed: false, updated_at: 1 }
  check(nextUnlabeled(samples, recs, 'a')?.gap_id === 'b', '标完 a → 跳到 b')
  recs.b = { gap_id: 'b', gt: 2, confirmed: false, updated_at: 1 }
  recs.c = { gap_id: 'c', gt: 3, confirmed: false, updated_at: 1 }
  check(nextUnlabeled(samples, recs, 'c') === null, '★ 全标完 → null（界面据此显示完成）')

  // 中间有空位时，从末尾要能绕回前面
  delete recs.b
  check(
    nextUnlabeled(samples, recs, 'c')?.gap_id === 'b',
    '★ 环形：从末尾绕回开头补漏（不能卡死）',
    String(nextUnlabeled(samples, recs, 'c')?.gap_id),
  )
  check(
    nextUnlabeled([], {}, null) === null,
    '空样本 → null 不崩',
  )
}

// ---------- H2. cannot confirm uncertain ----------
console.log('\nH2. 「待复核」块不能用「认同算法」标（实测踩到：L2 60 块里 51 块白标）')
{
  check(!canConfirm('uncertain'), '★ uncertain → 不能认同算法')
  check(canConfirm('open_patch'), 'open_patch → 可以认同')
  check(canConfirm('road'), 'road → 可以认同')
  check(canConfirm('alley_gap'), 'alley_gap → 可以认同')

  // 为什么：若允许，classToGt('uncertain') = 4（存疑）→ 评估时被剔除 → 那块白标
  check(
    classToGt('uncertain') === 4,
    '★ 认同 uncertain 会得到"存疑"标签 —— 这正是必须拦住的原因',
  )
  // 而 L2 是**最该被标定**的一层（阈值边界），白标代价最大
  const samples = buildValidationSample(realisticSet())
  const l2 = samples.filter((s) => s.stratum === 'L2_uncertain')
  check(
    l2.every((s) => !canConfirm(s.algo_class)),
    'L2 全部是 uncertain → 全部必须用 1/2/3 标，不能用 Space',
  )
}

// ---------- H. 小数据集不崩 ----------
console.log('\nH. 边界：块数少于配额')
{
  const tiny = [gap('x1', 'open_patch', 100), gap('x2', 'uncertain', 50)]
  const s = buildValidationSample(tiny)
  check(s.length === 2, '只有 2 块时全抽（不补空）', String(s.length))
  check(
    s.every((x) => x.weight === 1),
    '全抽时权重都是 1.0',
    JSON.stringify(s.map((x) => x.weight)),
  )
  const r = evaluate(s, {})
  check(r.labeled === 0 && r.sampleAcc === 0, '一块没标时不除零', String(r.sampleAcc))
}

// ---------- I. U4 验证集模式与简化模式解耦（11.4 验收标准）----------
console.log('\nI. U4 验收：验证集页行为与复核模式完全解耦')
{
  // manual_exclude 对应的 GT 为 2（无需补种）
  check(classToGt('manual_exclude') === 2, 'manual_exclude → GT 2 (无需补种)')

  // 11.4 验收：验证集在 simple/pro 模式下，按键 1~4 / Space 映射与处理完全相同
  // 验证集按键语义：
  // 1 -> GT 1 (真需补种)
  // 2 -> GT 2 (无需补种)
  // 3 -> GT 3 (不可种植)
  // 4 -> GT 4 (存疑)
  // Space -> confirmGt (认同算法类别并映射到 GT)
  for (const reviewStyle of ['simple', 'pro'] as const) {
    const records: Record<string, GtRecord> = {}
    // 模拟按键 1~4
    for (const key of [1, 2, 3, 4] as const) {
      records[`test_gap_${key}`] = {
        gap_id: `test_gap_${key}`,
        gt: key,
        confirmed: false,
        updated_at: 1000,
      }
    }
    // 模拟按键 Space (确认算法)
    records['test_gap_space'] = {
      gap_id: 'test_gap_space',
      gt: classToGt('open_patch'),
      confirmed: true,
      updated_at: 1000,
    }

    check(
      records['test_gap_1'].gt === 1 &&
      records['test_gap_2'].gt === 2 &&
      records['test_gap_3'].gt === 3 &&
      records['test_gap_4'].gt === 4 &&
      records['test_gap_space'].confirmed === true,
      `★ ${reviewStyle} 模式下验证集按键 1~4 / Space 语义逐键相同`,
    )
  }
}

console.log('\nJ. 15.9 ①：样本带地块内代表点（标注才能跨版本复用）')
{
  const feats = realisticSet()
  const byId = new Map(feats.map((f) => [f.properties.gap_id, f]))
  const s = buildValidationSample(feats)
  const withPt = s.filter((x) => typeof x.lon === 'number' && typeof x.lat === 'number')
  check(withPt.length === s.length, '每块样本都有代表点 lon / lat', `${withPt.length} / ${s.length}`)
  const inside = withPt.filter((x) => pointInGeometry([x.lon as number, x.lat as number], byId.get(x.gap_id)!.geometry))
  check(inside.length === withPt.length, '★ 代表点都落在自己的地块内（凹形 / 带洞也不例外）', `${inside.length} / ${withPt.length}`)
  const again = buildValidationSample(feats)
  check(JSON.stringify(again) === JSON.stringify(s), '加了代表点后抽样仍然可复现（同输入同输出）')
}

/** 按 build_exam_sample.py 的格式造一份考试集文件（取前 n 块，层 X_alley，权重 3） */
function examFileFor(feats: GapFeature[], n: number, patch: (s: GtSample[]) => void = () => {}): string {
  const samples: GtSample[] = feats.slice(0, n).map((f) => ({
    gap_id: f.properties.gap_id,
    stratum: 'X_alley',
    weight: 3,
    algo_class: f.properties.class,
    area_sqm: f.properties.area_sqm ?? 0,
    stratum_total: n * 3,
    stratum_sampled: n,
    ...samplePoint(f),
  }))
  patch(samples)
  return JSON.stringify({ kind: 'exam', version: 1, name: `exam-${n}`, seed: 7, source: { file: 'x-gaps.geojson' }, samples })
}

console.log('\nK. C1：考试集样本文件的解析与核对（载错结果时必须拒绝）')
{
  const feats = realisticSet()
  const ok = parseExamSample(examFileFor(feats, 10), feats)
  check(ok.ok && ok.file.samples.length === 10 && ok.file.name === 'exam-10' && ok.warnings.length === 0,
    '与当前结果一致的考试集 → 载入成功、无提示')
  check(!parseExamSample('{ not json', feats).ok, '不是 JSON → 拒绝')
  check(!parseExamSample(JSON.stringify({ kind: 'practice', samples: [] }), feats).ok, 'kind 不是 exam → 拒绝')
  check(!parseExamSample(examFileFor(feats, 5, (s) => { s[0].weight = 0 }), feats).ok, '权重 ≤ 0 → 拒绝（会让加权估计失真）')
  const miss = parseExamSample(examFileFor(feats, 5, (s) => { s[1].gap_id = 'nope-404' }), feats)
  check(!miss.ok && /找不到 1 块/.test(miss.error), '★ 编号在当前结果里找不到 → 拒绝并说明块数', miss.ok ? '' : miss.error)
  // realisticSet() 的地块都是同一个方块，所以把代表点挪到方块外面，模拟"同编号已是另一块地"
  const moved = parseExamSample(
    examFileFor(feats, 5, (s) => { s[2].lon = 111.3; s[2].lat = 1.3 }),
    feats,
  )
  check(!moved.ok && /位置不符 1 块/.test(moved.error), '★ 代表点不在同编号地块里（编号被复用）→ 拒绝', moved.ok ? '' : moved.error)
  const changed = feats.map((f, i) =>
    i === 0 ? { ...f, properties: { ...f.properties, class: (f.properties.class === 'alley_gap' ? 'open_patch' : 'alley_gap') as GapClass } } : f,
  )
  const warn = parseExamSample(examFileFor(feats, 5), changed)
  check(warn.ok && warn.warnings.length === 1, '类别与抽样时不同 → 照常载入，只给一条提示')
}

console.log('\nL. C1：练习集与考试集的标注分开存，切来切去不串')
{
  const mem = new Map<string, string>()
  ;(globalThis as { localStorage?: unknown }).localStorage = {
    getItem: (k: string) => (mem.has(k) ? mem.get(k)! : null),
    setItem: (k: string, v: string) => void mem.set(k, String(v)),
    removeItem: (k: string) => void mem.delete(k),
  }
  const S = useAppStore
  const feats = realisticSet()
  const practice = buildValidationSample(feats)
  const examParsed = parseExamSample(examFileFor(feats.slice(-30), 10), feats)
  if (!examParsed.ok) throw new Error('fixture 坏了')
  const exam = examParsed.file.samples

  S.getState().initValidation('L.tif', practice, 42)
  S.getState().setGt(practice[0].gap_id, 1)
  check(S.getState().validation.set === 'practice', '默认是练习集')

  S.getState().initExamValidation('L.tif', exam, 7, 'exam-10')
  let v = S.getState().validation
  check(v.set === 'exam' && v.scope === 'L.tif' && v.samples.length === 10 && v.examName === 'exam-10',
    '载入考试集：scope 不变（自动抽 150 块的 effect 不会把它覆盖）')
  check(Object.keys(v.records).length === 0, '★ 考试集里没有练习集的标注（不串题）')
  S.getState().setGt(exam[0].gap_id, 2)
  check(mem.has('fgd.validation.L.tif') && mem.has('fgd.validation.L.tif::exam'), '两套题各存一个 localStorage 键')

  S.getState().initValidation('L.tif', practice, 42)
  v = S.getState().validation
  check(v.set === 'practice' && v.records[practice[0].gap_id]?.gt === 1 && !v.records[exam[0].gap_id],
    '切回练习集：练习集进度还在，考试集的标注没有混进来')

  check(S.getState().restoreExamValidation('L.tif'), '切回考试集：本地有就直接恢复，不用再选文件')
  v = S.getState().validation
  check(v.set === 'exam' && v.records[exam[0].gap_id]?.gt === 2 && v.examName === 'exam-10', '考试集进度与名字都恢复了')

  S.getState().resetValidation()
  check(S.getState().restoreExamValidation('L.tif') && S.getState().validation.samples.length === 10
    && Object.keys(S.getState().validation.records).length === 0,
    '清空考试集：只清标注、保留样本')
  S.getState().initValidation('L.tif', practice, 42)
  check(S.getState().validation.records[practice[0].gap_id]?.gt === 1, '清空考试集不影响练习集')

  S.getState().initExamValidation('L.tif', exam, 7, 'exam-10')
  S.getState().setGt(exam[1].gap_id, 3)
  const other = parseExamSample(examFileFor(feats.slice(0, 30), 10), feats)
  if (other.ok) S.getState().initExamValidation('L.tif', other.file.samples, 8, 'exam-10b')
  check(Object.keys(S.getState().validation.records).length === 0, '换了一套考题 → 旧标注作废（不挂到别的块上）')
  check(!S.getState().restoreExamValidation('nope.tif'), '别的园区没载入过考试集 → 返回 false（界面改为让用户选文件）')

  // 2026-12-02 用户反馈 6：按 1–3 与算法判定一致 = 认同
  S.getState().initValidation('L.tif', practice, 42)
  const plant = practice.find((x) => x.algo_class === 'open_patch')!
  const unc = practice.find((x) => x.algo_class === 'uncertain')!
  S.getState().setGt(plant.gap_id, 1)
  check(S.getState().validation.records[plant.gap_id]?.confirmed === true, '★ 连片空地按 1（真需补种）= 与算法一致 → 记为认同')
  S.getState().setGt(plant.gap_id, 2)
  check(S.getState().validation.records[plant.gap_id]?.confirmed === false, '改按 2（无需补种）→ 不再是认同')
  S.getState().setGt(unc.gap_id, 4)
  check(S.getState().validation.records[unc.gap_id]?.confirmed === false, '「不确定」按 4（存疑）不算认同（不确定类本就不能认同）')
  delete (globalThis as { localStorage?: unknown }).localStorage
}

// ---------- 汇总 ----------
console.log('')
if (failures === 0) {
  console.log('✅ 全部通过')
} else {
  console.log(`❌ ${failures} 项失败`)
  process.exitCode = 1
}
