/**
 * 检测参数漂移 + 起种门槛换算依据的纯函数测试（Node 直跑，2026-12-02）。
 *
 * 重点：
 * 1. 结果文件 `params` 的字段名映射（elevation_core_chm → chmCore …）不能写错 ——
 *    写错了漂移永远是 0，「参数改了没重跑」就悄悄看不见了；
 * 2. 旧结果缺字段时不误报；
 * 3. 换算依据：有格网按格网、格网不可用或用户选设计密度时按设计密度。
 */
import { gridDensityOf, thresholdDensityOf } from '../src/lib/estimate'
import {
  detectParamDrift,
  driftSignature,
  parseResultParams,
  revertPatch,
} from '../src/lib/paramDrift'
import { normalizeCollection } from '../src/api/backend'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

const CUR = {
  chmCore: 5.2,
  chmVeto: 1.2,
  minGapWidthM: 1.6,
  minAreaSqm: 30,
  targetDensity: 148,
  allowOffRow: false,
}

// 与 output/wgr17/wgr17-gaps.geojson 顶层 params 同形（只摘相关字段 + 几个无关字段）
const RAW_PARAMS = {
  method: 'structural',
  min_area_sqm: 30.0,
  min_gap_width_m: 1.6,
  target_density_per_ha: 148.0,
  elevation_core_chm: 5.2,
  elevation_veto_chm: 1.2,
  allow_off_row: false,
  chm_path: 'output/wgr17/wgr17-chm.tif',
}

console.log('\nA. 结果参数解析')
{
  const rp = parseResultParams(RAW_PARAMS)
  check(
    rp?.chmCore === 5.2 && rp.chmVeto === 1.2 && rp.minGapWidthM === 1.6 && rp.minAreaSqm === 30 &&
      rp.targetDensity === 148 && rp.allowOffRow === false,
    '★ 字段名映射正确（elevation_core_chm → chmCore 等 6 项）',
  )
  check(parseResultParams(null) === null && parseResultParams({ method: 'x' }) === null, '没有可比字段 → null')
  check(detectParamDrift(rp, CUR).length === 0, '与当前参数一致 → 无漂移')
  const fc = normalizeCollection({ blocks: [], params: RAW_PARAMS })
  check(fc.result_params?.chmCore === 5.2, '★ normalizeCollection 把 params 透传为 result_params')
}

console.log('\nB. 漂移判定')
{
  const rp = parseResultParams(RAW_PARAMS)
  const d = detectParamDrift(rp, { ...CUR, chmCore: 4.0, chmVeto: 1.0, targetDensity: 150, allowOffRow: true })
  check(
    d.map((x) => x.key).join(',') === 'chm,targetDensity,allowOffRow',
    '改 CHM / 密度 / 策略 → 3 项，顺序固定',
    d.map((x) => x.key).join(','),
  )
  check(d[0].effect === 'rerun' && d[1].effect === 'partial' && d[2].effect === 'partial', '密度与策略标为「两边都用」')
  check(d[0].result === '5.2 / 1.2 m' && d[0].current === '4.0 / 1.0 m', 'CHM 格式化为「核心 / 否决 m」')
  check(
    detectParamDrift(rp, { ...CUR, chmCore: 5.2 + 1e-9, minAreaSqm: 30.2 }).length === 0,
    '浮点误差与半步以内不误报',
  )
  check(detectParamDrift({ chmCore: 5.2 }, { ...CUR, chmCore: 3 }).length === 0, '旧结果只记一半 CHM → 不比较')
  check(detectParamDrift(null, { ...CUR, chmCore: 3 }).length === 0, '没有结果参数 → 不提示')
  const sigA = driftSignature(detectParamDrift(rp, { ...CUR, minGapWidthM: 2.0 }))
  const sigB = driftSignature(detectParamDrift(rp, { ...CUR, minGapWidthM: 2.4 }))
  check(sigA !== sigB && sigA !== '', '签名随当前值变化（关窗提示据此判断「这次又改了」）')
  const patch = revertPatch(rp)
  check(patch.chmCore === 5.2 && patch.targetDensity === 148 && patch.allowOffRow === false, 'revertPatch 回填结果值')
  // Layer 0 自动模式测试（2026-12-04）
  const rpAuto = parseResultParams({ ...RAW_PARAMS, elevation_auto_chm: true })
  check(rpAuto?.chmAuto === true, 'parseResultParams 正确解析 elevation_auto_chm')
  check(
    detectParamDrift(rpAuto, { ...CUR, chmAuto: true, chmCore: 2.0, chmVeto: 0.5 }).length === 0,
    '★ 自动模式下相同，不因隐藏的 chmCore/Veto 误报漂移',
  )
  const driftAutoVsManual = detectParamDrift(rpAuto, { ...CUR, chmAuto: false })
  check(
    driftAutoVsManual.length === 1 &&
      driftAutoVsManual[0].key === 'chm' &&
      driftAutoVsManual[0].result === '自动混龄适配',
    '★ 自动结果 vs 手动界面 → 准确提示 CHM 漂移',
  )
  const revertAuto = revertPatch(rpAuto)
  check(revertAuto.chmAuto === true, 'revertPatch 对自动结果回填 chmAuto=true')
  const revertLegacy = revertPatch(parseResultParams(RAW_PARAMS))
  check(revertLegacy.chmAuto === false && revertLegacy.chmCore === 5.2, '旧结果缺 elevation_auto_chm 时回填 chmAuto=false 锁定历史参数')

  // YOLO26 引擎结果不触发旧 CHM / 断颈宽度漂移，准确追踪 treeSafetyRadiusM 与 forestMode（Slice B4）
  const rpYolo = parseResultParams({
    method: 'yolo26',
    min_area_sqm: 30.0,
    min_gap_width_m: 1.6,
    elevation_core_chm: 5.2,
    elevation_veto_chm: 1.2,
    target_density_per_ha: 148.0,
    allow_off_row: false,
    forest_mode: 'exclude',
    tree_safety_radius_m: 0.0,
  })
  check(
    rpYolo?.chmCore === undefined && rpYolo?.minGapWidthM === undefined && rpYolo?.treeSafetyRadiusM === 0,
    '★ YOLO26 结果不带旧 CHM / 断颈漂移，解析 tree_safety_radius_m',
  )
  const yoloDrift = detectParamDrift(rpYolo, { ...CUR, chmCore: 2.0, minGapWidthM: 3.0, treeSafetyRadiusM: 4.5 })
  check(
    yoloDrift.length === 1 && yoloDrift[0].key === 'treeSafetyRadiusM',
    '★ YOLO26 下改旧 CHM/断颈不误报漂移，仅报安全半径漂移',
    yoloDrift.map((x) => x.key).join(','),
  )
}

console.log('\nC. 起种门槛换算依据')
{
  const grid = { density_per_ha: 157.87865785 }
  check(gridDensityOf(grid) === 157.9, '格网密度取 1 位小数')
  check(gridDensityOf({ density_per_ha: 20 }) === null && gridDensityOf(null) === null, '缺失 / 不合理 → null')
  const g = thresholdDensityOf('grid', grid, 148)
  check(g.basis === 'grid' && g.density === 157.9 && g.gridDensity === 157.9, '★ 默认按格网 157.9')
  const d = thresholdDensityOf('design', grid, 148)
  check(d.basis === 'design' && d.density === 148 && d.gridDensity === 157.9, '选目标密度 → 148（仍报告格网值供对比）')
  const n = thresholdDensityOf('grid', null, 148)
  check(n.basis === 'design' && n.density === 148, '★ 选了格网但没格网 → 实际按目标密度，basis 如实写 design')
}

console.log(`\n${failures === 0 ? '✅ 全部通过' : `❌ ${failures} 项失败`}`)
process.exit(failures === 0 ? 0 : 1)
