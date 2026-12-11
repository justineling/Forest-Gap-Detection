import type { PlantingGrid } from '../src/types'
import {
  buildDefaultSettingsDraft,
  cloneSettingsDraft,
  diffSettings,
  formatDraftChangeLog,
  getSettingsTabSummary,
  hasResultAffectingChanges,
  rebaseDraftThreshold,
  setDraftMinAreaHa,
  setDraftMinTrees,
} from '../src/lib/settingsDraft'
import { DEFAULT_DETECT_PARAMS } from '../src/store/useAppStore'

let failures = 0
function check(ok: boolean, label: string, detail = ''): void {
  console.log(`  [${ok ? 'OK  ' : 'FAIL'}] ${label}${detail ? '  ·  ' + detail : ''}`)
  if (!ok) failures++
}

const SAMPLE_GRID: PlantingGrid = {
  plant_pitch_m: 8.552,
  row_pitch_m: 7.406,
  row_azimuth_deg: 58.975,
  origin_x_m: 0,
  origin_y_m: 0,
  density_per_ha: 157.87865785,
}

console.log('settingsDraft.ts 单元测试\n')

console.log('A. diffSettings 全字段与容差校验')
{
  const base = buildDefaultSettingsDraft(DEFAULT_DETECT_PARAMS, 4)
  const copy = cloneSettingsDraft(base)
  check(diffSettings(base, copy, SAMPLE_GRID).length === 0, '未修改时 diff 为空')

  // 自动模式下未关闭 chmAuto 时，未生效的 chmCore 微调不报；开启手动后全 11 项触发
  copy.detectParams.chmCore += 0.02
  copy.detectParams.minGapWidthM += 0.02
  copy.detectParams.minAreaSqm += 0.3
  copy.clearanceM += 0.004
  check(diffSettings(base, copy, SAMPLE_GRID).length === 0, '浮点微调（容差内）不误报改动')

  // 全 11 项逐一触发（含关闭 chmAuto 切入手动覆写）
  const edited = cloneSettingsDraft(base)
  edited.detectParams = {
    workers: 6,
    targetDensity: 148,
    useRoi: false,
    chmAuto: false,
    chmCore: 3.5,
    chmVeto: 0.8,
    chmPreset: 'mid',
    minGapWidthM: 2.0,
    minAreaSqm: 45,
    autoBuildDerived: false,
    allowOffRow: true,
    forestMode: 'include',
  }
  edited.clearanceM = 1.0
  edited.thresholdBasis = 'design'
  const withThr = setDraftMinTrees(edited, 5, SAMPLE_GRID)
  const changes = diffSettings(base, withThr, SAMPLE_GRID)
  check(changes.length === 12, '全部 12 项均修改时 diff 报告 12 项', `实际 ${changes.length}`)
  check(hasResultAffectingChanges(changes), '包含 01/02 组项时 hasResultAffectingChanges 为 true')

  const only03 = cloneSettingsDraft(base)
  only03.clearanceM = 2.0
  only03.detectParams.workers = 2
  const changes03 = diffSettings(base, setDraftMinTrees(only03, 3, SAMPLE_GRID), SAMPLE_GRID)
  check(
    changes03.length === 3 && !hasResultAffectingChanges(changes03),
    '仅改进程数与 03 组口径时 affectsResult 全为 false',
    changes03.map((c) => c.key).join(','),
  )

  const log = formatDraftChangeLog(changes03)
  check(log.includes('已确认参数修改（3 项）') && log.includes('排坑退让距离'), '单条日志格式清晰', log)
}

console.log('\nB. 草稿内起种门槛换算与不限边界')
{
  const base = buildDefaultSettingsDraft(DEFAULT_DETECT_PARAMS, 4)
  let d = setDraftMinTrees(base, 5, SAMPLE_GRID)
  check(
    d.minPlantTrees === 5 && Math.abs(d.minPlantAreaSqm - 316.66) < 0.05 && d.thresholdMode === 'trees',
    '按格网 157.9 换算 5 株 = 316.66 m²',
    `${d.minPlantAreaSqm} m²`,
  )

  // 在「按株数」锚模式下切换为目标密度 148 → 株数保持 5、面积重算 337.84
  d = rebaseDraftThreshold(
    {
      ...d,
      detectParams: { ...d.detectParams, targetDensity: 148 },
      thresholdBasis: 'design',
    },
    SAMPLE_GRID,
  )
  check(
    d.minPlantTrees === 5 && Math.abs(d.minPlantAreaSqm - 337.84) < 0.05,
    '草稿内切回目标密度 148：5 株 = 337.84 m²',
    `${d.minPlantAreaSqm} m²`,
  )

  // 在「按公顷」锚模式下切回格网 → 面积保持 300 m²，株数从 4 重算为 5
  const byHa = setDraftMinAreaHa(d, 0.03, SAMPLE_GRID)
  check(byHa.minPlantTrees === 4 && byHa.minPlantAreaSqm === 300, '0.03 ha @ 148 → 4 株')
  const rebasedBack = rebaseDraftThreshold({ ...byHa, thresholdBasis: 'grid' }, SAMPLE_GRID)
  check(
    rebasedBack.minPlantTrees === 5 && rebasedBack.minPlantAreaSqm === 300,
    '公顷锚切回格网 157.9：300 m² → 5 株',
  )

  // 双方均不限（即使 thresholdMode 不同）不报 minThreshold 变更
  const unlimTrees = setDraftMinTrees(base, 0, SAMPLE_GRID)
  const unlimHa = setDraftMinAreaHa(base, 0, SAMPLE_GRID)
  check(diffSettings(unlimTrees, unlimHa, SAMPLE_GRID).length === 0, '双方均不限视为相同')
}

console.log('\nC. 三标签页脏状态与高级偏离默认计数')
{
  const base = buildDefaultSettingsDraft(DEFAULT_DETECT_PARAMS, 4)
  const s0 = getSettingsTabSummary([], base.detectParams, {
    recommendedWorkers: 4,
    defaultMinGapWidthM: 1.6,
    defaultMinAreaSqm: 30,
  })
  check(
    !s0.basicDirty && !s0.rulesDirty && !s0.advancedDirty && s0.advancedNonDefaultCount === 0,
    '默认无修改时三标签均干净且高级计数为 0',
  )

  const edited = cloneSettingsDraft(base)
  edited.detectParams = {
    ...edited.detectParams,
    chmAuto: false,
    chmCore: 5.2,
    chmVeto: 1.2,
    workers: 2,
    targetDensity: 148,
  }
  edited.clearanceM = 1.0
  const ch = diffSettings(base, edited, SAMPLE_GRID)
  const s1 = getSettingsTabSummary(ch, edited.detectParams, {
    recommendedWorkers: 4,
    defaultMinGapWidthM: 1.6,
    defaultMinAreaSqm: 30,
  })
  check(
    s1.basicDirty && s1.rulesDirty && s1.advancedDirty && s1.advancedNonDefaultCount === 2,
    '手动覆写 CHM + 改进程 + 改密度 + 改退让 → 三页均标脏且高级计数为 2',
    `count=${s1.advancedNonDefaultCount}`,
  )
}

if (failures > 0) {
  console.error(`\n❌ settingsDraft.test.ts: ${failures} 项失败`)
  process.exit(1)
}
console.log('\n✅ settingsDraft.test.ts: 全部通过')
