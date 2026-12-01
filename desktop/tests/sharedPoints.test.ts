/**
 * R1 共用夹具对账：前端 `estimate()` vs Python `planting_points`（执行单 R1 验收 2）。
 *
 * 夹具 `tests/fixtures/points-shared.json` 由
 * `scripts/test_shared_points.py` 生成并入库，里面同时有：
 *   · 同一组 GeoJSON（凸形株位 / 凹形株位 / 改判来的株位 / 带洞多边形 / 无局部相位）
 *   · Python 权威点位（UTM + 经纬度）
 *
 * 这里逐块调用 estimate()，要求**点数相等、逐点距离 < 1 cm**。
 * 注意别用"整组一起跑"来比较：跨要素去重是 R3 的范围，整组比较时
 * 两块互相去重会掩盖各自多算 / 少算，逐块才是严格对账。
 *
 * 跑法：npm test（见 package.json）
 */
import { existsSync, readFileSync } from 'node:fs'
import { estimate, dedupRadius } from '../src/lib/estimate'
import { metersPerDeg } from '../src/lib/geometry'
import type { GapFeature } from '../src/types'

/** npm script 的 cwd 是 desktop/；CI 里若从别的目录跑，再退一步 */
const FIXTURE_CANDIDATES = [
  'tests/fixtures/points-shared.json',
  '../desktop/tests/fixtures/points-shared.json',
]
const FIXTURE_FILE = FIXTURE_CANDIDATES.find((p) => existsSync(p))

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

interface FixturePoint {
  gap_id: string
  source?: 'grid' | 'snap' | 'slot'
  lon: number
  lat: number
  utm_x: number
  utm_y: number
}

interface SharedFixture {
  schema: string
  grid: Record<string, number>
  clearance_m: number
  features: GapFeature[]
  python_points: FixturePoint[]
  /** R3：两套相位的重叠空地（整组一起跑才会走跨要素去重） */
  overlap: {
    features: GapFeature[]
    python_points: FixturePoint[]
  }
  /** N2：2 选 1 树行策略对照（严格对行 ≤1.0 m vs 允许脱离树行 ≤2.2 m） */
  off_row?: {
    feature: GapFeature
    strict_total: number
    flex_points: FixturePoint[]
  }
}

console.log('\nA. R1 共用夹具：Python / TS 逐点对账')
if (!FIXTURE_FILE) {
  check(false, '夹具文件存在', FIXTURE_CANDIDATES.join(' | '))
} else {
  const fx = JSON.parse(readFileSync(FIXTURE_FILE, 'utf8')) as SharedFixture
  check(fx.schema === 'fgd-points-fixture/1', '夹具 schema 正确', fx.schema)
  check(fx.features.length >= 4, '夹具含至少 4 类空地', `${fx.features.length} 个要素`)

  // 用夹具锚点纬度把经纬度差换成米（两端都在这个尺度上比较）
  const { x: mx, y: my } = metersPerDeg(fx.grid.anchor_lat)
  let grandWorst = 0

  for (const f of fx.features) {
    const gid = f.properties.gap_id as string
    const want = fx.python_points.filter((p) => p.gap_id === gid)
    const res = estimate([f], {
      planting_grid: fx.grid as never,
      clearance_m: fx.clearance_m,
    })
    const got = res.points
    if (got.length !== want.length) {
      check(false, `${gid}：点数相等`, `TS ${got.length} / Python ${want.length}`)
      continue
    }
    // 两端都按 (j, i) 升序枚举格点，顺序本身也应该一致；
    // 仍用逐位配对（比"最近的邻居"更严：多一个点、少一个点都会露馅）
    let worst = 0
    let srcMismatch = 0
    for (let k = 0; k < want.length; k++) {
      const d = Math.hypot(
        (got[k].lon - want[k].lon) * mx,
        (got[k].lat - want[k].lat) * my,
      )
      worst = Math.max(worst, d)
      if (want[k].source && got[k].source !== want[k].source) srcMismatch++
    }
    if (want.some((p) => !!p.source)) {
      check(srcMismatch === 0, `${gid}：点位 source 标签与 Python 一致`, `mismatch=${srcMismatch}`)
    }
    grandWorst = Math.max(grandWorst, worst)
    // R13 的单元是 80 m，点离该单元相位原点最远约 60 m；TS 用局部等距近似、
    // Python 用 UTM（k0=0.9996），偏差随距离线性增长（R1 夹具里实测
    // 0.032 cm/m）。32 m 的要素是 0.884 cm，80 m 单元实测 1.897 cm ——
    // 这是投影近似的固有差异，不是两套格点算错了，故单独给 2.5 cm 线。
    // 点数 / 顺序仍逐位严格对账（见上面的 length 检查）。
    // 执行单 14.6 之后 grid 带 preview_frame（UTM 比例因子 + 收敛角已折算），
    // 两端只剩局部等距的二阶误差，所有用例（含离锚点 1.4 km 的 S7）都卡 1 cm。
    const limit = 0.01
    check(worst < limit, `${gid}：逐点距离 < ${(limit * 100).toFixed(1)} cm`,
      `${want.length} 点 · 最大 ${(worst * 100).toFixed(3)} cm`)

    // 块内去重校验：多单元交界或弹性吸附候选均不得在同一块内出现间距小于去重半径的重影点
    if (got.length >= 2) {
      const intraThr = dedupRadius(
        fx.grid.plant_pitch_m,
        fx.grid.row_pitch_m,
        fx.grid.skew_offset_m ?? fx.grid.plant_pitch_m / 2,
      )
      let minIntra = Infinity
      for (let i = 0; i < got.length; i++) {
        for (let j = i + 1; j < got.length; j++) {
          minIntra = Math.min(
            minIntra,
            Math.hypot((got[i].lon - got[j].lon) * mx, (got[i].lat - got[j].lat) * my),
          )
        }
      }
      check(
        minIntra >= intraThr - 0.01,
        `${gid}：块内任意两点间距 >= 1.05 × 覆盖半径`,
        `最小 ${minIntra.toFixed(3)} m / 门槛 ${intraThr.toFixed(3)} m`,
      )
    }
  }
  console.log(`  · 全夹具最大偏差 ${(grandWorst * 100).toFixed(3)} cm`)

  // 反例：去掉 preview_frame，远处手画空地应明显对不上 —— 证明上面的 1 cm 靠的是它
  {
    const far = fx.features.find((f) => f.properties.gap_id === 'S7-far-manual')
    const want = fx.python_points.filter((p) => p.gap_id === 'S7-far-manual')
    const { preview_frame: _pf, ...bare } = fx.grid as Record<string, unknown>
    void _pf
    const got = far ? estimate([far], { planting_grid: bare as never, clearance_m: fx.clearance_m }).points : []
    let worstBare = 0
    for (let k = 0; k < Math.min(got.length, want.length); k++) {
      worstBare = Math.max(worstBare, Math.hypot(
        (got[k].lon - want[k].lon) * mx, (got[k].lat - want[k].lat) * my))
    }
    check(!!far && got.length > 0 && worstBare > 0.2,
      '反例：无 preview_frame 时 1.4 km 外的手画空地偏差 > 20 cm',
      `最大 ${(worstBare * 100).toFixed(1)} cm`)
  }

  // ---- B. R3：两套相位的重叠空地，两端必须给同一批点 ----
  console.log('\nB. R3 重叠用例：空间邻近去重 / 优先级 / 点数对账')
  const opts = { planting_grid: fx.grid as never, clearance_m: fx.clearance_m }
  const ovFeatures = fx.overlap?.features ?? []
  const group = estimate(ovFeatures, opts)
  const wantGroup = fx.overlap?.python_points ?? []
  check(group.points.length === wantGroup.length, 'R3 整组点数与 Python 相等',
    `TS ${group.points.length} / Python ${wantGroup.length}`)

  // 未去重的两套点相加必须更多 —— 否则"点数相等"只是两边都没去重
  const separate = ovFeatures.reduce((n, f) => n + estimate([f], opts).points.length, 0)
  check(group.points.length < separate, 'R3 重叠区确实发生了去重',
    `整组 ${group.points.length} < 各自相加 ${separate}`)

  const thr = dedupRadius(fx.grid.plant_pitch_m, fx.grid.row_pitch_m,
                          fx.grid.skew_offset_m ?? fx.grid.plant_pitch_m / 2)
  let minD = Infinity
  for (let i = 0; i < group.points.length; i++) {
    for (let j = i + 1; j < group.points.length; j++) {
      const a = group.points[i], b = group.points[j]
      minD = Math.min(minD, Math.hypot((a.lon - b.lon) * mx, (a.lat - b.lat) * my))
    }
  }
  check(minD >= thr - 0.01, 'R3a 任意两点间距 >= 1.05 × 覆盖半径',
    `最小 ${minD.toFixed(3)} m / 门槛 ${thr.toFixed(3)} m`)

  // ---- C. N2 树行策略 2 选 1 对账 ----
  console.log('\nC. N2 树行策略 2 选 1（严格对行 0 m vs 允许脱离树行 ≤2.2 m）')
  if (!fx.off_row) {
    check(false, '夹具含 N2 树行策略对照用例')
  } else {
    const f10 = fx.off_row.feature
    const rStrict = estimate([f10], { planting_grid: fx.grid as never, clearance_m: fx.clearance_m, allow_off_row: false })
    const rFlex = estimate([f10], { planting_grid: fx.grid as never, clearance_m: fx.clearance_m, allow_off_row: true })
    check(
      rStrict.points.length === fx.off_row.strict_total && rStrict.points.length === 0,
      '严格对行（0 m）不偏离树行、不吸附偏位空腔',
      `TS=${rStrict.points.length} / Python=${fx.off_row.strict_total}`,
    )
    const wantFlex = fx.off_row.flex_points
    let worstFlex = 0
    for (let k = 0; k < Math.min(rFlex.points.length, wantFlex.length); k++) {
      worstFlex = Math.max(
        worstFlex,
        Math.hypot((rFlex.points[k].lon - wantFlex[k].lon) * mx, (rFlex.points[k].lat - wantFlex[k].lat) * my),
      )
    }
    check(
      rFlex.points.length === wantFlex.length &&
        wantFlex.length >= 1 &&
        worstFlex < 0.01 &&
        rFlex.points.every((p) => p.source === 'snap'),
      '允许脱离树行（≤2.2 m）TS/Python < 1 cm 且标为 source=snap',
      `${rFlex.points.length} 点 · 最大 ${(worstFlex * 100).toFixed(3)} cm`,
    )
  }
  check(group.points.every((p) => ovFeatures.some((f) => f.properties.gap_id === p.gap_id)),
    'R3 保留下来的点仍归属夹具里的要素')

  // 优先级：局部相位（OV-local）必须排在手画（OV-manual）之前被处理，
  // 因此重叠区保留下来的点里应该有 OV-local 的点。
  check(group.points.some((p) => p.gap_id === 'OV-local'),
    'R3 优先级：局部相位的检测空地点被保留')
}

console.log()
if (failures === 0) {
  console.log('✅ 全部通过')
} else {
  console.log(`❌ ${failures} 项失败`)
  process.exitCode = 1
}
