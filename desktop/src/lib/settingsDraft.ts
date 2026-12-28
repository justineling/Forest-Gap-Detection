import type { DetectParams, PlantingGrid } from '../types'
import {
  clampDensity,
  formatHa,
  minAreaSqmFromTrees,
  thresholdDensityOf,
  treesFromMinAreaSqm,
  type ThresholdBasis,
} from './estimate'
import type { ThresholdMode } from '../store/useAppStore'

/** 参数弹窗内完整的草稿快照（仅按「确认」时一次性落盘，支持随时取消） */
export interface SettingsDraft {
  detectParams: DetectParams
  clearanceM: number
  minPlantTrees: number
  minPlantAreaSqm: number
  thresholdMode: ThresholdMode
  thresholdBasis: ThresholdBasis
}

export type SettingsChangeKey =
  | 'chm'
  | 'useRoi'
  | 'minGapWidthM'
  | 'minAreaSqm'
  | 'workers'
  | 'autoBuildDerived'
  | 'targetDensity'
  | 'allowOffRow'
  | 'forestMode'
  | 'treeSafetyRadiusM'
  | 'clearanceM'
  | 'thresholdBasis'
  | 'minThreshold'

export interface SettingsChange {
  key: SettingsChangeKey
  label: string
  from: string
  to: string
  /** 是否属于「修改后必须重跑检测才能让当前结果与参数一致」的项（01/02 组） */
  affectsResult: boolean
}

export function cloneSettingsDraft(src: SettingsDraft): SettingsDraft {
  return {
    detectParams: { ...src.detectParams },
    clearanceM: src.clearanceM,
    minPlantTrees: src.minPlantTrees,
    minPlantAreaSqm: src.minPlantAreaSqm,
    thresholdMode: src.thresholdMode,
    thresholdBasis: src.thresholdBasis,
  }
}

export function buildDefaultSettingsDraft(
  defaultDetect: DetectParams,
  recommendedWorkers: number,
): SettingsDraft {
  return {
    detectParams: {
      ...defaultDetect,
      workers: recommendedWorkers,
    },
    clearanceM: 0.5,
    minPlantTrees: 1,
    minPlantAreaSqm: 0,
    thresholdMode: 'trees',
    thresholdBasis: 'grid',
  }
}

/**
 * 草稿内换算密度变化时，按「用户最后输入的那一侧（株数 / 公顷）」重算另一侧，
 * 与 store 内 `rebasedThreshold` 保持完全一致。
 */
export function rebaseDraftThreshold(
  draft: SettingsDraft,
  plantingGrid: PlantingGrid | null,
): SettingsDraft {
  if (draft.minPlantAreaSqm <= 0) return draft
  const eff = thresholdDensityOf(
    draft.thresholdBasis,
    plantingGrid,
    draft.detectParams.targetDensity,
  )
  const next =
    draft.thresholdMode === 'ha'
      ? {
          trees: treesFromMinAreaSqm(draft.minPlantAreaSqm, eff.density),
          areaSqm: draft.minPlantAreaSqm,
        }
      : {
          trees: draft.minPlantTrees,
          areaSqm: minAreaSqmFromTrees(draft.minPlantTrees, eff.density),
        }
  return {
    ...draft,
    minPlantTrees: next.trees,
    minPlantAreaSqm: next.areaSqm,
  }
}

export function setDraftMinTrees(
  draft: SettingsDraft,
  rawTrees: number,
  plantingGrid: PlantingGrid | null,
): SettingsDraft {
  const eff = thresholdDensityOf(
    draft.thresholdBasis,
    plantingGrid,
    draft.detectParams.targetDensity,
  )
  const trees = Number.isFinite(rawTrees) && rawTrees >= 2 ? Math.round(rawTrees) : 1
  const areaSqm = minAreaSqmFromTrees(trees, eff.density)
  return {
    ...draft,
    minPlantTrees: trees,
    minPlantAreaSqm: areaSqm,
    thresholdMode: 'trees',
  }
}

export function setDraftMinAreaHa(
  draft: SettingsDraft,
  rawHa: number,
  plantingGrid: PlantingGrid | null,
): SettingsDraft {
  if (!Number.isFinite(rawHa) || rawHa <= 0) {
    return {
      ...draft,
      minPlantTrees: 1,
      minPlantAreaSqm: 0,
      thresholdMode: 'ha',
    }
  }
  const eff = thresholdDensityOf(
    draft.thresholdBasis,
    plantingGrid,
    draft.detectParams.targetDensity,
  )
  const areaSqm = Math.round(rawHa * 10000 * 100) / 100
  const trees = treesFromMinAreaSqm(areaSqm, eff.density)
  return {
    ...draft,
    minPlantTrees: trees,
    minPlantAreaSqm: areaSqm,
    thresholdMode: 'ha',
  }
}

const near = (a: number, b: number, tol: number): boolean => Math.abs(a - b) <= tol

function fmtThreshold(d: SettingsDraft): string {
  if (d.minPlantAreaSqm <= 0) return '不限'
  if (d.thresholdMode === 'ha') {
    return `≥${formatHa(d.minPlantAreaSqm)} (${d.minPlantTrees}株)`
  }
  return `≥${d.minPlantTrees} 株 (${formatHa(d.minPlantAreaSqm)})`
}

function fmtBasis(d: SettingsDraft, plantingGrid: PlantingGrid | null): string {
  const eff = thresholdDensityOf(d.thresholdBasis, plantingGrid, d.detectParams.targetDensity)
  const tag = d.thresholdBasis === 'grid' ? '检测格网' : '目标密度'
  return `${tag} (${eff.density} 株/ha)`
}

/**
 * 逐项比较打开弹窗时的快照（`current`）与当前草稿（`draft`），返回改动明细。
 */
export function diffSettings(
  current: SettingsDraft,
  draft: SettingsDraft,
  plantingGrid: PlantingGrid | null,
): SettingsChange[] {
  const out: SettingsChange[] = []
  const cp = current.detectParams
  const dp = draft.detectParams

  const cpAuto = cp.chmAuto === true
  const dpAuto = dp.chmAuto === true
  const fmtChm = (p: typeof cp) =>
    p.chmAuto ? '自动混龄适配' : `手动 ${p.chmCore.toFixed(1)}/${p.chmVeto.toFixed(1)} m`
  if (cpAuto !== dpAuto || (!dpAuto && (!near(cp.chmCore, dp.chmCore, 0.05) || !near(cp.chmVeto, dp.chmVeto, 0.05)))) {
    out.push({
      key: 'chm',
      label: 'CHM 高度阈值',
      from: fmtChm(cp),
      to: fmtChm(dp),
      affectsResult: true,
    })
  }
  if (cp.useRoi !== dp.useRoi) {
    out.push({
      key: 'useRoi',
      label: '只检测圈选范围',
      from: cp.useRoi ? '开启' : '关闭',
      to: dp.useRoi ? '开启' : '关闭',
      affectsResult: false,
    })
  }
  if (!near(cp.minGapWidthM, dp.minGapWidthM, 0.05)) {
    out.push({
      key: 'minGapWidthM',
      label: '细缝断颈宽度',
      from: `${cp.minGapWidthM.toFixed(1)} m`,
      to: `${dp.minGapWidthM.toFixed(1)} m`,
      affectsResult: true,
    })
  }
  if (!near(cp.minAreaSqm, dp.minAreaSqm, 0.5)) {
    out.push({
      key: 'minAreaSqm',
      label: '底层去噪最小面积',
      from: `${Math.round(cp.minAreaSqm)} m²`,
      to: `${Math.round(dp.minAreaSqm)} m²`,
      affectsResult: true,
    })
  }
  if (cp.workers !== dp.workers) {
    out.push({
      key: 'workers',
      label: '并行进程数',
      from: `${cp.workers} 进程`,
      to: `${dp.workers} 进程`,
      affectsResult: false,
    })
  }
  if (cp.autoBuildDerived !== dp.autoBuildDerived) {
    out.push({
      key: 'autoBuildDerived',
      label: '自动前置生成 CHM/掩膜',
      from: cp.autoBuildDerived ? '开启' : '关闭',
      to: dp.autoBuildDerived ? '开启' : '关闭',
      affectsResult: false,
    })
  }
  const cd = clampDensity(cp.targetDensity)
  const dd = clampDensity(dp.targetDensity)
  if (!near(cd, dd, 0.05)) {
    out.push({
      key: 'targetDensity',
      label: '目标密度',
      from: `${cd} 株/ha`,
      to: `${dd} 株/ha`,
      affectsResult: true,
    })
  }
  if (cp.allowOffRow !== dp.allowOffRow) {
    const fmt = (v: boolean): string => (v ? '允许离行 ≤2.2m' : '严格对行')
    out.push({
      key: 'allowOffRow',
      label: '放样树行策略',
      from: fmt(cp.allowOffRow),
      to: fmt(dp.allowOffRow),
      affectsResult: true,
    })
  }
  if ((cp.forestMode ?? 'exclude') !== (dp.forestMode ?? 'exclude')) {
    const fmtF = (v: string | undefined): string => (v === 'include' ? '计入种植范围（无视森林掩膜）' : '不计入种植范围（剔除森林）')
    out.push({
      key: 'forestMode',
      label: '野生森林处理',
      from: fmtF(cp.forestMode),
      to: fmtF(dp.forestMode),
      affectsResult: true,
    })
  }
  const cpRadius = cp.treeSafetyRadiusM ?? 0
  const dpRadius = dp.treeSafetyRadiusM ?? 0
  if (!near(cpRadius, dpRadius, 0.05)) {
    const fmtR = (v: number): string => (v <= 0 ? '自动 (0.52×株距)' : `${v.toFixed(1)} m`)
    out.push({
      key: 'treeSafetyRadiusM',
      label: '树位安全半径',
      from: fmtR(cpRadius),
      to: fmtR(dpRadius),
      affectsResult: true,
    })
  }
  if (!near(current.clearanceM, draft.clearanceM, 0.01)) {
    out.push({
      key: 'clearanceM',
      label: '排坑退让距离',
      from: `${current.clearanceM.toFixed(1)} m`,
      to: `${draft.clearanceM.toFixed(1)} m`,
      affectsResult: false,
    })
  }
  if (current.thresholdBasis !== draft.thresholdBasis) {
    out.push({
      key: 'thresholdBasis',
      label: '起种门槛换算依据',
      from: fmtBasis(current, plantingGrid),
      to: fmtBasis(draft, plantingGrid),
      affectsResult: false,
    })
  }

  const curUnlim = current.minPlantAreaSqm <= 0
  const drfUnlim = draft.minPlantAreaSqm <= 0
  const thrDiff =
    curUnlim !== drfUnlim ||
    (!curUnlim &&
      !drfUnlim &&
      (draft.thresholdMode === 'ha'
        ? Math.abs(draft.minPlantAreaSqm - current.minPlantAreaSqm) > 1
        : draft.minPlantTrees !== current.minPlantTrees))
  if (thrDiff) {
    out.push({
      key: 'minThreshold',
      label: '最小起种门槛',
      from: fmtThreshold(current),
      to: fmtThreshold(draft),
      affectsResult: false,
    })
  }

  return out
}

export function hasResultAffectingChanges(changes: SettingsChange[]): boolean {
  return changes.some((c) => c.affectsResult)
}

export type SettingsTab = 'basic' | 'rules' | 'advanced'

export interface SettingsTabSummary {
  basicDirty: boolean
  rulesDirty: boolean
  advancedDirty: boolean
  advancedNonDefaultCount: number
}

/** 根据草稿改动与当前检测参数计算各标签页的脏标与高级项偏离默认计数。 */
export function getSettingsTabSummary(
  changes: SettingsChange[],
  detectParams: DetectParams,
  defaults: {
    recommendedWorkers: number
    defaultMinGapWidthM?: number
    defaultMinAreaSqm: number
  },
): SettingsTabSummary {
  const has = (k: SettingsChangeKey): boolean => changes.some((c) => c.key === k)
  const nonDefaultRadius = (detectParams.treeSafetyRadiusM ?? 0) > 0
  const nonDefaultArea = Math.abs(detectParams.minAreaSqm - defaults.defaultMinAreaSqm) > 1e-6
  const nonDefaultWorkers = detectParams.workers !== defaults.recommendedWorkers
  const advancedNonDefaultCount =
    Number(nonDefaultRadius) + Number(nonDefaultArea) + Number(nonDefaultWorkers)

  return {
    basicDirty: has('targetDensity') || has('allowOffRow') || has('forestMode') || has('useRoi'),
    rulesDirty: has('clearanceM') || has('minThreshold') || has('thresholdBasis'),
    advancedDirty: has('treeSafetyRadiusM') || has('minAreaSqm') || has('workers'),
    advancedNonDefaultCount,
  }
}

export function formatDraftChangeLog(changes: SettingsChange[]): string {
  const detail = changes.map((c) => `${c.label} ${c.from} → ${c.to}`).join('；')
  return `已确认参数修改（${changes.length} 项）：${detail}`
}
