/**
 * 估算模块验证 / 回归测试（Node 直跑，不经浏览器）。
 *
 * 覆盖：
 *  A. 面积计算 vs Python/UTM 的一致性
 *  B. 双口径估算在真实结果上的表现
 *  C. 点位自检（落在多边形内、退让满足、株位标记豁免）
 *  D. 退让距离敏感度（业务拍板依据）
 *  E. 分类别拆分（验证"按类别分口径"规则）
 *
 * 跑法：npm test（见 package.json）
 *
 * 数据：默认读 output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson（冻结测试基线；兼容未改名/未迁移的旧路径）。
 * 该文件不入库（output/ 走 Google Drive），缺失时自动跳过并说明。
 */import { existsSync, readFileSync } from 'node:fs'
import {
  estimate,
  dedupRadius,
  SINGLE_TREE_AREA_M2,
  DEFAULT_GRID,
  estimateByArea,
  singleTreeAreaSqm,
  minAreaSqmFromTrees,
  treesFromMinAreaSqm,
  formatHa,
  formatM2,
  formatArea,
  formatAreaBoth,
  formatAreaWithAlt,
  isBelowPlantThreshold,
} from '../src/lib/estimate'
import { pointInGeometry, polygonAreaM2, metersPerDeg } from '../src/lib/geometry'
import type { GapFeature, PlantingGrid } from '../src/types'

/** 结果文件在仓库根，而 npm script 的 cwd 是 desktop/ —— 两个位置都试 */
const GAPS_CANDIDATES = [
  'output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson',
  '../output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson',
  'output/_baseline/wgr17-final-gaps.geojson',
  '../output/_baseline/wgr17-final-gaps.geojson',
  'output/wgr17-final-gaps.geojson',
  '../output/wgr17-final-gaps.geojson',
]
const GAPS_FILE = GAPS_CANDIDATES.find((p) => existsSync(p))
if (GAPS_FILE && GAPS_FILE.endsWith('wgr17-final-gaps.geojson')) {
  console.warn(
    `[提示] 当前使用旧版基线路径 ${GAPS_FILE}，建议改名为 output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson`,
  )
}

/**
 * 种植网格锚点文件（由 `scripts/planting_points.py --emit-grid` 生成）。
 *
 * 为什么需要它：前端若用「所有要素第一个顶点的均值」当原点，相位是**任意**的，
 * 实测与 Python 差 +8.8%（3,594 vs 3,912 株）。带 anchor 才能逐株对账。
 */
const GRID_CANDIDATES = [
  'output/_baseline/planting-grid.json',
  '../output/_baseline/planting-grid.json',
  'output/planting-grid.json',
  '../output/planting-grid.json',
]
const GRID_FILE = GRID_CANDIDATES.find((p) => existsSync(p))
const plantingGrid: PlantingGrid | undefined = GRID_FILE
  ? (JSON.parse(readFileSync(GRID_FILE, 'utf8')) as PlantingGrid & {
      reference_totals?: Record<string, number>
    })
  : undefined

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

// ---------- 0. U5 纯函数单测（不依赖外部 output 文件，始终执行） ----------
console.log('\n0. U5 密度 / 公顷 / 最小起种门槛纯函数')
{
  check(
    Math.abs(singleTreeAreaSqm(150) - 66.6667) < 0.01,
    '150 株/ha → 单株占地 66.67 m²',
    singleTreeAreaSqm(150).toFixed(2),
  )
  check(
    Math.abs(singleTreeAreaSqm(136) - 73.5294) < 0.01,
    '136 株/ha → 单株占地 73.53 m²',
    singleTreeAreaSqm(136).toFixed(2),
  )
  check(
    Math.abs(minAreaSqmFromTrees(5, 150) - 333.33) < 0.01,
    '150 株/ha + 5 株 → 333.33 m²（0.0333 ha）',
    String(minAreaSqmFromTrees(5, 150)),
  )
  check(
    treesFromMinAreaSqm(300, 150) === 5,
    '反向 0.03 ha (300 m²) @ 150 株/ha → 5 株',
    String(treesFromMinAreaSqm(300, 150)),
  )
  check(
    minAreaSqmFromTrees(1, 150) === 0 && minAreaSqmFromTrees(0, 150) === 0,
    '★ minTrees <= 1 时门槛面积为 0（不误杀单株空缺 vacant_slot）',
    `1→${minAreaSqmFromTrees(1, 150)}, 0→${minAreaSqmFromTrees(0, 150)}`,
  )
  check(
    estimateByArea(1000, 100) === 10 && estimateByArea(1000, 200) === 20,
    'estimateByArea 支持自定义目标密度',
    `100→${estimateByArea(1000, 100)}, 200→${estimateByArea(1000, 200)}`,
  )
  check(
    formatHa(80) === '0.008 ha' && formatHa(260200) === '26.02 ha',
    'formatHa 小块 3 位小数、大块 2 位小数',
    `${formatHa(80)} / ${formatHa(260200)}`,
  )
  check(
    formatAreaBoth(333).includes('0.033 ha') && formatAreaBoth(333).includes('333 m²'),
    'formatAreaBoth 同时含 ha 与 m²',
    formatAreaBoth(333),
  )
  check(formatArea(333, 'ha') === '0.033 ha' && formatArea(333, 'm2') === '333 m²', 'formatArea 按 ha/m² 切换')
  check(formatM2(181732) === '181,732 m²', 'formatM2 千分位格式化', formatM2(181732))
  check(
    formatAreaWithAlt(181732, 'm2').startsWith('181,732 m²') &&
      formatAreaWithAlt(181732, 'ha').startsWith('18.17 ha'),
    'formatAreaWithAlt 主副单位随全局设置切换',
  )

  const mkFeat = (id: string, cls: GapFeature['properties']['class'], area: number): GapFeature => ({
    type: 'Feature',
    geometry: {
      type: 'Polygon',
      coordinates: [[[111.2, 1.18], [111.201, 1.18], [111.201, 1.181], [111.2, 1.181], [111.2, 1.18]]],
    },
    properties: { gap_id: id, class: cls, area_sqm: area },
  })
  const smallSlot = mkFeat('G-slot', 'vacant_slot', 45)
  const smallManual = mkFeat('M-1', 'manual_add', 45)
  const smallRoad = mkFeat('G-road', 'road', 45)
  const bigPatch = mkFeat('G-big', 'open_patch', 600)

  check(!isBelowPlantThreshold(smallSlot, 0), '门槛=0 时单株空缺不被过滤')
  check(isBelowPlantThreshold(smallSlot, 333.33), '门槛=333.33 时 45 m² 株位空缺被判为低于门槛')
  check(!isBelowPlantThreshold(smallManual, 333.33), '★ 人工新增 manual_add 默认豁免起种门槛')
  check(!isBelowPlantThreshold(smallRoad, 333.33), '非补种类别（道路）不归入起种门槛过滤')
  check(!isBelowPlantThreshold(bigPatch, 333.33), '600 m² 连片空地满足门槛')
  check(
    isBelowPlantThreshold(bigPatch, 333.33, { minTrees: 5, countsByGapId: { 'G-big': 2 } }),
    '★ 按 ≥5 株门槛：面积虽 ≥333.33 m²，但实排只有 2 株时仍归为低于门槛过滤',
  )
  check(
    !isBelowPlantThreshold(bigPatch, 333.33, { minTrees: 5, countsByGapId: { 'G-big': 5 } }),
    '按 ≥5 株门槛：实排达 5 株时正常保留',
  )
  const est5 = estimate([bigPatch, smallManual], { min_plant_area_sqm: 333.33, min_plant_trees: 5 })
  const skinnyBox = mkFeat('G-skinny', 'open_patch', 380)
  // 用 10×10m 主区 + 2.2×125m 狭长尾带（总面积 ~375 m² ≥ 333 m²，但最多只放得下 1~2 株）
  skinnyBox.geometry = {
    type: 'Polygon',
    coordinates: [
      [
        [111.2, 1.18],
        [111.20009, 1.18],
        [111.20009, 1.18009],
        [111.20002, 1.18009],
        [111.20002, 1.1812],
        [111.2, 1.1812],
        [111.2, 1.18],
      ],
    ],
  }
  const estSkinnyRaw = estimate([skinnyBox], { min_plant_area_sqm: 333.33, min_plant_trees: 0 })
  const estSkinny = estimate([skinnyBox], { min_plant_area_sqm: 333.33, min_plant_trees: 5 })
  check(
    estSkinnyRaw.by_grid > 0 &&
      estSkinnyRaw.by_grid < 5 &&
      estSkinny.by_grid === 0 &&
      estSkinny.by_area === 0 &&
      estSkinny.below_tree_ids?.includes('G-skinny') === true,
    '★ estimate(min_plant_trees=5)：面积达标但实排 <5 株时不产出点位且计入 below_tree_ids',
    `est5=${est5.by_grid}, raw=${estSkinnyRaw.by_grid}, filtered=${estSkinny.by_grid}`,
  )
}

if (!GAPS_FILE) {
  console.log(`⚠️  跳过真图部分：找不到检测结果（试过 ${GAPS_CANDIDATES.join(' / ')}）`)
  console.log('   （output/ 不入库，需先跑 scripts/process_image.py 生成结果）')
  process.exit(failures === 0 ? 0 : 1)
}

const raw = JSON.parse(readFileSync(GAPS_FILE, 'utf8')) as {
  blocks?: Array<{ gaps: GapFeature[] }>
  summary?: Record<string, number>
}
const features: GapFeature[] = []
for (const b of raw.blocks ?? []) features.push(...b.gaps)
console.log(`\n载入要素 ${features.length} 个（${GAPS_FILE}）\n`)

// ---------- A. 面积一致性 ----------
console.log('A. 面积计算 vs Python/UTM')
let maxRelErr = 0
let sumTs = 0
let sumPy = 0
for (const f of features) {
  const ts = polygonAreaM2(f.geometry)
  const py = f.properties.area_sqm ?? 0
  sumTs += ts
  sumPy += py
  if (py > 50) maxRelErr = Math.max(maxRelErr, Math.abs(ts - py) / py)
}
check(
  maxRelErr < 0.02,
  '单块面积最大相对误差 < 2%',
  `实测 ${(maxRelErr * 100).toFixed(2)}%（TS 合计 ${Math.round(sumTs).toLocaleString()} vs Python ${Math.round(sumPy).toLocaleString()} m²）`,
)

// ---------- B. 双口径估算 ----------
console.log(`\nB. 双口径估算（默认退让 ${DEFAULT_GRID.clearance_m} m）`)
const t0 = Date.now()
const res = estimate(features, plantingGrid ? { planting_grid: plantingGrid } : {})
const ms = Date.now() - t0
console.log(`        网格原点来源: ${res.origin_source}（${GRID_FILE ?? '无锚点文件'}）`)
check(res.by_grid > 0, '排坑口径 > 0', `${res.by_grid} 株`)
check(res.by_area > 0, '面积口径 > 0', `${res.by_area} 株`)
check(
  res.points.length === res.by_grid,
  '点位数量等于排坑计数',
  `${res.points.length} 个`,
)
// 排坑口径必须 <= 面积口径（几何约束比面积约束更严）
check(
  res.by_grid <= res.by_area,
  '排坑口径 <= 面积口径（几何更严）',
  `${res.by_grid} <= ${res.by_area}`,
)
check(ms < 5000, '单次估算 < 5 s', `${ms} ms`)
console.log(
  `        参与面积 ${res.area_sqm.toLocaleString()} m² · ` +
    `面积口径 ${res.by_area} · 排坑口径 ${res.by_grid} · 差异 ${res.divergence_pct}%`,
)

// 参与面积应与 summary 的"确定需补种"一致
const definite = raw.summary?.plantable_area_definite_sqm
if (definite) {
  const rel = Math.abs(res.area_sqm - definite) / definite
  check(
    rel < 0.02,
    '参与面积与 summary.plantable_area_definite_sqm 一致',
    `TS ${res.area_sqm.toLocaleString()} vs summary ${definite.toLocaleString()}（差 ${(rel * 100).toFixed(2)}%）`,
  )
}

// ---------- C. 点位自检 ----------
console.log('\nC. 点位自检')
let outside = 0
let tooClose = 0
let slotPts = 0
let slotOutside = 0
for (const p of res.points) {
  const f = features.find((x) => x.properties.gap_id === p.gap_id)
  if (!f) {
    outside++
    continue
  }
  // vacant_slot 的点位是"株位标记"（规则＝每块 1 株），不适用退让检查 ——
  // 但**必须落在自己的多边形里**：这是放样点，落在洞外 = 让人把苗种在老树冠下。
  // （2026-11-03 补：以前这里整条豁免，于是 24 块凹形/带洞株位的质心落在外面没人发现）
  if (f.properties.class === 'vacant_slot') {
    slotPts++
    if (!pointInGeometry([p.lon, p.lat], f.geometry)) slotOutside++
    continue
  }
  if (p.edge_dist_m < res.grid.clearance_m - 1e-6) tooClose++
}
check(outside === 0, '所有点位都能找到所属多边形', `越界 ${outside}`)
check(tooClose === 0, '网格点位满足退让距离', `不足 ${tooClose}`)
check(slotOutside === 0, '★ 株位标记全部落在自己的多边形内', `落在外面 ${slotOutside} / ${slotPts}`)
console.log(`        （其中株位标记 ${slotPts} 个，不适用退让）`)

// R3a：跨要素按「1.05 × 格网覆盖半径」邻近去重后，任意两点间距不得小于该阈值。
// 这是 R3 的空间不变量，直接量一次，不只是靠"点数变少了"间接推断。
{
  // `origin` 在类型上是可选的（旧调用方可能不传），实测 estimate() 总会给；
  // 这里退到第一个点的纬度，保证类型安全又不改变尺度。
  const lat0 = res.origin?.[1] ?? res.points[0]?.lat ?? 0
  const { x: mx, y: my } = metersPerDeg(lat0)
  const thr = dedupRadius(res.grid.plant_pitch_m, res.grid.row_pitch_m,
                          res.grid.skew_m ?? res.grid.plant_pitch_m / 2)
  let minGap = Infinity
  const ps = res.points
  for (let i = 0; i < ps.length; i++) {
    for (let j = i + 1; j < ps.length; j++) {
      const d = Math.hypot((ps[i].lon - ps[j].lon) * mx, (ps[i].lat - ps[j].lat) * my)
      if (d < minGap) minGap = d
    }
  }
  check(minGap >= thr - 0.01, 'R3a 任意两点间距 >= 1.05 × 覆盖半径',
    `最小 ${minGap.toFixed(3)} m / 门槛 ${thr.toFixed(3)} m / ${ps.length} 点`)
}

// ---------- D. 退让敏感度 ----------
console.log('\nD. 退让距离敏感度（业务拍板依据）')
const sens: Array<[number, number]> = []
for (const clr of [0.5, 1.0, 1.5, 2.0, 2.5, 3.0]) {
  const r = estimate(features, { clearance_m: clr })
  sens.push([clr, r.by_grid])
  console.log(`        退让 ${clr.toFixed(1)} m → ${String(r.by_grid).padStart(5)} 株`)
}
// 单调性：退让越大，能放的株数不应增加
let monotonic = true
for (let i = 1; i < sens.length; i++) {
  if (sens[i][1] > sens[i - 1][1]) monotonic = false
}
check(monotonic, '株数随退让单调不增', '')

// ---------- E. 分类别拆分 ----------
console.log('\nE. 分类别（验证"按类别分口径"规则）')
const byCls = new Map<string, { n: number; area: number; a: number; b: number }>()
for (const r of res.per_gap) {
  const cur = byCls.get(r.class) ?? { n: 0, area: 0, a: 0, b: 0 }
  cur.n += 1
  cur.area += r.area_sqm
  cur.a += r.by_area
  cur.b += r.by_grid
  byCls.set(r.class, cur)
}
for (const [cls, v] of byCls) {
  const d = v.a > 0 ? (((v.b - v.a) / v.a) * 100).toFixed(1) : '—'
  console.log(
    `        ${cls.padEnd(14)} 块数 ${String(v.n).padStart(4)}  ` +
      `面积 ${Math.round(v.area).toLocaleString().padStart(10)} m²  ` +
      `面积口径 ${String(v.a).padStart(5)}  排坑 ${String(v.b).padStart(5)}  ${d}%`,
  )
}
const slot = byCls.get('vacant_slot')
if (slot) {
  // R3 之前：每块 vacant_slot 固定 1 株，两个口径都等于块数。
  // R3a 起：跨要素按 1.05 × 覆盖半径 邻近去重 —— 两块相距不足该阈值的株位
  // 在物理上就是同一个位置，只保留一个。**面积口径（语义 = 缺株块数）不变**，
  // 排坑口径允许少几株；C 节已直接量过"任意两点间距 >= 半个株距"。
  check(
    slot.a === slot.n,
    'vacant_slot：面积口径等于块数（每块 1 株）',
    `块数 ${slot.n} · 面积口径 ${slot.a}`,
  )
  check(
    slot.b <= slot.n && slot.b >= slot.n - Math.max(20, Math.ceil(slot.n * 0.1)),
    'vacant_slot：排坑 = 块数 − 邻近合并数（不能少得离谱）',
    `块数 ${slot.n} · 排坑 ${slot.b} · 合并 ${slot.n - slot.b}`,
  )
}

// ---------- F. 与 Python 侧逐株对账（网格原点对齐）----------
console.log('\nF. 与 Python 侧对账（网格原点对齐）')
if (!plantingGrid) {
  console.log(`        ⚠️ 跳过：找不到 ${GRID_CANDIDATES.join(' / ')}`)
  console.log('           生成方式：scripts/planting_points.py --emit-grid output/_baseline/planting-grid.json')
} else {
  check(
    res.origin_source === 'planting_grid',
    '原点来源 = planting_grid（算法锚点）',
    `实际 ${res.origin_source}`,
  )
  check(
    typeof plantingGrid.anchor_lon === 'number' && typeof plantingGrid.anchor_lat === 'number',
    '锚点经纬度存在',
    `(${plantingGrid.anchor_lon}, ${plantingGrid.anchor_lat})`,
  )

  // 不带锚点（几何原点）—— 记录差多少，作为"为什么必须对齐"的活证据
  const resGeo = estimate(features)
  console.log(
    `        几何原点（任意相位）: ${resGeo.by_grid} 株  ·  ` +
      `算法锚点: ${res.by_grid} 株  ·  差 ${(((res.by_grid - resGeo.by_grid) / resGeo.by_grid) * 100).toFixed(1)}%`,
  )
  check(resGeo.origin_source === 'geometry', '不传锚点时应退回几何原点', resGeo.origin_source)

  const refs = (plantingGrid as PlantingGrid & { reference_totals?: Record<string, number> })
    .reference_totals
  if (refs) {
    console.log('\n        三档对账（Python 权威 vs 前端）：')
    let worst = 0
    for (const clr of [0.5, 1.0, 2.0]) {
      const py = refs[clr.toFixed(1)]
      if (typeof py !== 'number') continue
      const ts = estimate(features, { clearance_m: clr, planting_grid: plantingGrid }).by_grid
      const pct = py > 0 ? ((ts - py) / py) * 100 : 0
      worst = Math.max(worst, Math.abs(pct))
      console.log(
        `          退让 ${clr.toFixed(1)} m → Python ${String(py).padStart(5)}  ` +
          `前端 ${String(ts).padStart(5)}  差 ${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`,
      )
    }
    // 残余差异只来自 GEOS `buffer(-d)` 与应用侧「逐点算到边界距离」的数值精度
    // （退让越大越明显：实测 0.5 m 完全一致、2.0 m 差 0.9%）
    check(worst < 1.5, '三档株数差异均 < 1.5%（对齐锚点后）', `最大 ${worst.toFixed(2)}%`)
  } else {
    check(false, 'planting-grid.json 应含 reference_totals（重新跑 --emit-grid 生成）', '')
  }
}

// ---------- 汇总 ----------
console.log(`\n${failures === 0 ? '✅ 全部通过' : `❌ ${failures} 项失败`}`)
if (failures === 0) {
  console.log(
    `\n参考值（供人工核对）：面积折算 ${res.by_area} 株 ≈ ` +
      `${Math.floor((definite ?? 0) / SINGLE_TREE_AREA_M2)} 株（summary 口径）`,
  )
}
process.exit(failures === 0 ? 0 : 1)
