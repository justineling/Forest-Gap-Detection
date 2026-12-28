import { create } from 'zustand'
import type { SeedlingLayer } from '../lib/seedlingKml'
import type {
  EstimateResult,
  GapClass,
  GapFeature,
  GapGeometry,
  PlantingGrid,
  PolygonGeometry,
  Position,
  PriorityGroup,
  RasterMeta,
  ExcludeMode,
  Zone,
  ZoneAge,
  ZoneExcludeAs,
  ZoneKind,
  DetectParams,
  DetectProgress,
  DetectRun,
  DetectFinished,
} from '../types'
import { ALL_CLASSES, CLASS_STYLES, GROUP_META } from '../lib/classes'
import {
  estimate,
  patchEstimateForChanges,
  computePlantTreeCounts,
  DEFAULT_GRID,
  clampDensity,
  isBelowPlantThreshold,
  minAreaSqmFromTrees,
  treesFromMinAreaSqm,
  thresholdDensityOf,
  formatHa,
  loadAreaUnit,
  saveAreaUnit,
  type AreaUnit,
  type ThresholdBasis,
} from '../lib/estimate'
import { detectParamDrift, revertPatch, type ResultParams } from '../lib/paramDrift'
import { centroid, polygonAreaM2, splitGeometryByLine } from '../lib/geometry'
import {
  AGE_ZONE_META,
  EXCLUDE_ZONE_META,
  appendRoiPart,
  nextZoneId,
  removeRoiPart,
  roiParts,
} from '../lib/zones'
import { mergeManualEdits, type MergeMode, type MergeStats } from '../lib/mergeEdits'
import { CHM_PRESETS, isDefaultChm, matchPreset, type ChmPreset } from '../lib/chm'
import {
  applySimplifiedReview,
  type ReviewKind,
  type ReviewOrder,
  type SimplifiedAction,
} from '../lib/selection'
import { canConfirm, classToGt } from '../lib/validation'
import type { GtLabel, GtRecord, GtSample, ValidationSet } from '../lib/validation'
import { applyDraft, baselineSig, loadDraft, maxManualSeq, type DraftStats } from '../lib/reviewDraft'
import { loadBlockPrefs, saveBlockPrefs } from '../lib/blockPrefs'
import { loadLocale, saveLocale, type Locale } from '../lib/i18n'
import {
  diffSettings,
  formatDraftChangeLog,
  type SettingsChange,
  type SettingsDraft,
} from '../lib/settingsDraft'

export type ReviewStyle = 'simple' | 'pro'
const REVIEW_STYLE_KEY = 'fgd.reviewStyle'

function loadReviewStyle(): ReviewStyle {
  try {
    const s = localStorage.getItem(REVIEW_STYLE_KEY)
    return s === 'pro' ? 'pro' : 'simple'
  } catch {
    return 'simple'
  }
}

function saveReviewStyle(s: ReviewStyle): void {
  try {
    localStorage.setItem(REVIEW_STYLE_KEY, s)
  } catch {}
}

/** 草稿恢复在撤销栈里的那一步的名字（ReviewList 靠它判断"撤销恢复"按钮还有没有意义） */
/**
 * ⚠️ 不能写「未导出」：导出后草稿照样保留（那些修改仍是用户的成果），
 *    下次打开时恢复的可能正是已经交付过的修改 —— 说「未导出」会让人怀疑交付包。
 */
export const RESTORE_LABEL = '恢复上次的复核修改'

const MAX_LOGS = 300

// —— 检测参数持久化 ——
// 用 localStorage 而不是 settings.json：这是**界面偏好**（不是数据路径），
// 换台机器重新选一次也合理，而且不需要跨 Rust 边界。
const DETECT_PARAMS_KEY = 'fgd.detectParams'
const OUTPUT_DIR_KEY = 'fgd.outputDir'
const THRESHOLD_KEY = 'fgd.plantingThreshold'

export type ThresholdMode = 'trees' | 'ha'

interface PersistedThreshold {
  trees: number
  areaSqm: number
  mode: ThresholdMode
}

function loadPlantingThreshold(density: number): PersistedThreshold {
  if (typeof localStorage === 'undefined') return { trees: 1, areaSqm: 0, mode: 'trees' }
  try {
    const raw = localStorage.getItem(THRESHOLD_KEY)
    if (!raw) return { trees: 1, areaSqm: 0, mode: 'trees' }
    const o = JSON.parse(raw) as Partial<PersistedThreshold>
    const mode: ThresholdMode = o.mode === 'ha' ? 'ha' : 'trees'
    if (mode === 'ha') {
      const areaSqm =
        typeof o.areaSqm === 'number' && Number.isFinite(o.areaSqm) && o.areaSqm > 0
          ? Math.round(o.areaSqm * 100) / 100
          : 0
      return { trees: treesFromMinAreaSqm(areaSqm, density), areaSqm, mode: 'ha' }
    }
    const trees =
      typeof o.trees === 'number' && Number.isFinite(o.trees) && o.trees >= 2
        ? Math.round(o.trees)
        : 1
    return { trees, areaSqm: minAreaSqmFromTrees(trees, density), mode: 'trees' }
  } catch {
    return { trees: 1, areaSqm: 0, mode: 'trees' }
  }
}

const THRESHOLD_BASIS_KEY = 'fgd.thresholdBasis'

/** 起种门槛换算依据偏好：默认按检测格网（见 lib/estimate.ts 的 thresholdDensityOf） */
function loadThresholdBasis(): ThresholdBasis {
  if (typeof localStorage === 'undefined') return 'grid'
  try {
    return localStorage.getItem(THRESHOLD_BASIS_KEY) === 'design' ? 'design' : 'grid'
  } catch {
    return 'grid'
  }
}

function saveThresholdBasis(b: ThresholdBasis): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(THRESHOLD_BASIS_KEY, b)
  } catch {
    /* 隐私模式：只在本次会话有效 */
  }
}

/**
 * 换算密度变了时，按「用户最后输入的那一侧」做锚重算另一侧：
 * 按株数输入 → 株数不动、面积重算；按公顷输入 → 面积不动、株数重算。不限（0 m²）原样返回。
 */
function rebasedThreshold(
  s: { minPlantTrees: number; minPlantAreaSqm: number; thresholdMode: ThresholdMode },
  density: number,
): { trees: number; areaSqm: number } {
  if (s.minPlantAreaSqm <= 0) return { trees: s.minPlantTrees, areaSqm: s.minPlantAreaSqm }
  return s.thresholdMode === 'ha'
    ? { trees: treesFromMinAreaSqm(s.minPlantAreaSqm, density), areaSqm: s.minPlantAreaSqm }
    : { trees: s.minPlantTrees, areaSqm: minAreaSqmFromTrees(s.minPlantTrees, density) }
}

/** 日志 / 界面用的换算依据短语，例如「检测格网 157.9 株/ha」 */
export function thresholdBasisText(eff: { density: number; basis: ThresholdBasis }): string {
  return `${eff.basis === 'grid' ? '检测格网' : '目标密度'} ${eff.density} 株/ha`
}

/** 当前起种门槛的换算依据（组件用：`useAppStore(selectThresholdBasis)` 需配合浅比较，或直接取字段自算） */
export function selectThresholdBasis(
  s: Pick<AppState, 'thresholdBasis' | 'plantingGrid' | 'detectParams'>,
): ReturnType<typeof thresholdDensityOf> {
  return thresholdDensityOf(s.thresholdBasis, s.plantingGrid, s.detectParams.targetDensity)
}

function savePlantingThreshold(t: PersistedThreshold): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(THRESHOLD_KEY, JSON.stringify(t))
  } catch {
    /* 隐私模式：只在本次会话有效 */
  }
}
/**
 * 按本机核数推荐进程数 —— 用户不需要知道"几个进程合适"。
 *
 * 规则来自实测：4 核以下用 2（再多会互相抢内存），5~8 核用 4（约 2.4×），
 * 9 核以上用 6（再多收益递减，且要求 8 GB 以上内存）。
 * 读不到核数（node 测试环境 / 老 WebView）→ 退回 4。
 */
export function recommendWorkers(): number {
  try {
    const n =
      typeof navigator !== 'undefined' && navigator.hardwareConcurrency
        ? navigator.hardwareConcurrency
        : 0
    if (n <= 0) return 4
    if (n <= 4) return 2
    if (n <= 8) return 4
    return 6
  } catch {
    return 4
  }
}

export function clampWorkers(v: unknown): number {
  if (typeof v !== 'number' || !Number.isFinite(v)) return recommendWorkers()
  const w = Math.round(v)
  if (w < 1 || w > 32) return recommendWorkers()
  try {
    const n =
      typeof navigator !== 'undefined' && navigator.hardwareConcurrency
        ? navigator.hardwareConcurrency
        : 0
    // 不允许跨机持久化或旧配置把超过本机逻辑核数的进程数（例如 4 核机器跑 6 进程）强塞进来
    if (n > 0 && w > n) return recommendWorkers()
  } catch {
    /* 忽略 */
  }
  return w
}

export const DEFAULT_MIN_GAP_WIDTH_M = 1.6
export const DEFAULT_MIN_AREA_SQM = 30
export const DEFAULT_TREE_SAFETY_RADIUS_M = 0

export function clampMinGapWidthM(v: number): number {
  if (!Number.isFinite(v)) return DEFAULT_MIN_GAP_WIDTH_M
  return Math.round(Math.min(4.0, Math.max(0.4, v)) * 10) / 10
}

export function clampMinAreaSqm(v: number): number {
  if (!Number.isFinite(v)) return DEFAULT_MIN_AREA_SQM
  return Math.round(Math.min(200, Math.max(5, v)))
}

export function clampTreeSafetyRadiusM(v: number): number {
  if (!Number.isFinite(v) || v <= 0) return DEFAULT_TREE_SAFETY_RADIUS_M
  return Math.round(Math.min(8.0, Math.max(2.0, v)) * 10) / 10
}

export const DEFAULT_DETECT_PARAMS: DetectParams = {
  // 默认值随机器变 —— 固定 4 会让 4 核笔记本过载、32 核工作站浪费
  workers: recommendWorkers(),
  targetDensity: 150,
  useRoi: true,
  // 旧结构法遗留字段（保留兼容旧 tasks.json / localStorage，YOLO26 默认引擎不再展示）
  chmAuto: true,
  chmCore: 5.2,
  chmVeto: 1.2,
  chmPreset: 'mature',
  minGapWidthM: DEFAULT_MIN_GAP_WIDTH_M,
  // 底层像素去噪下限（默认 30 m²）
  minAreaSqm: DEFAULT_MIN_AREA_SQM,
  // YOLO26 默认直读同目录 dsm.tif，不再自动耗时前置生成旧版 CHM/掩膜
  autoBuildDerived: false,
  // N2 放样树行策略 2 选 1：false=严格对行(≤1.0 m)；true=允许脱离树行(≤2.2 m)
  allowOffRow: false,
  // 野生森林处理 2 选 1：exclude=森林不计入种植范围（默认）；include=森林也计入种植范围（无视 forest-mask）
  forestMode: 'exclude',
  // YOLO26 树位 / 小苗安全保护半径：0 = 自动 0.52×实测株距（约 4.4~4.8 m）
  treeSafetyRadiusM: DEFAULT_TREE_SAFETY_RADIUS_M,
}

function loadDetectParams(): DetectParams {
  // 测试跑在 node 里，没有 localStorage —— 必须兜住，否则 store 一 import 就炸
  if (typeof localStorage === 'undefined') return { ...DEFAULT_DETECT_PARAMS }
  try {
    const raw = localStorage.getItem(DETECT_PARAMS_KEY)
    if (!raw) return { ...DEFAULT_DETECT_PARAMS }
    const o = JSON.parse(raw) as Partial<DetectParams>
    const mergedCore = typeof o.chmCore === 'number' ? o.chmCore : DEFAULT_DETECT_PARAMS.chmCore
    const mergedVeto = typeof o.chmVeto === 'number' ? o.chmVeto : DEFAULT_DETECT_PARAMS.chmVeto
    const migratedChmAuto =
      typeof o.chmAuto === 'boolean' ? o.chmAuto : isDefaultChm(mergedCore, mergedVeto)
    return {
      ...DEFAULT_DETECT_PARAMS,
      ...o,
      chmAuto: migratedChmAuto,
      workers: clampWorkers(o.workers),
      autoBuildDerived: false,
      allowOffRow: typeof o.allowOffRow === 'boolean' ? o.allowOffRow : false,
      forestMode: o.forestMode === 'include' ? 'include' : 'exclude',
      minGapWidthM: clampMinGapWidthM(o.minGapWidthM ?? DEFAULT_MIN_GAP_WIDTH_M),
      minAreaSqm: clampMinAreaSqm(o.minAreaSqm ?? DEFAULT_MIN_AREA_SQM),
      treeSafetyRadiusM: clampTreeSafetyRadiusM(o.treeSafetyRadiusM ?? DEFAULT_TREE_SAFETY_RADIUS_M),
    }
  } catch {
    return { ...DEFAULT_DETECT_PARAMS }
  }
}

function loadOutputDir(): string {
  if (typeof localStorage === 'undefined') return ''
  try {
    return localStorage.getItem(OUTPUT_DIR_KEY) ?? ''
  } catch {
    return ''
  }
}

function saveOutputDir(p: string): void {
  if (typeof localStorage === 'undefined') return
  try {
    if (p) localStorage.setItem(OUTPUT_DIR_KEY, p)
    else localStorage.removeItem(OUTPUT_DIR_KEY)
  } catch {
    /* 隐私模式：只在本次会话有效 */
  }
}

// —— 验证集标注持久化 ——
//
// 为什么必须持久化：标 150 块要十几分钟。中途关软件、切换园区、
// 甚至只是刷新一下浏览器，进度就没了 —— 那用户根本不肯开始标。
// 按 scope（影像名）隔离：换园区就是另一套题，不能混。
const VALIDATION_KEY = (scope: string) => `fgd.validation.${scope || 'default'}`

/**
 * 存储键：练习集沿用旧键（已有的 150 块进度不受影响）；考试集另起一个键。
 * 两套题的标注**绝不能混**：混了以后考试集里会出现练习集的记录，"只评估不调参"就失去意义。
 */
const validationStoreKey = (scope: string, set: ValidationSet) =>
  set === 'exam' ? `${scope || 'default'}::exam` : scope

interface ValidationBlob {
  samples: GtSample[]
  records: Record<string, GtRecord>
  seed: number
  /** 考试集名（如 exam-90）；练习集不写 */
  name?: string
}

function loadValidation(scope: string): ValidationBlob | null {
  if (typeof localStorage === 'undefined') return null
  try {
    const raw = localStorage.getItem(VALIDATION_KEY(scope))
    if (!raw) return null
    const o = JSON.parse(raw) as Partial<ValidationBlob>
    if (!Array.isArray(o.samples) || typeof o.records !== 'object' || !o.records) return null
    return {
      samples: o.samples as GtSample[],
      records: o.records as Record<string, GtRecord>,
      seed: typeof o.seed === 'number' ? o.seed : 42,
      ...(typeof o.name === 'string' ? { name: o.name } : {}),
    }
  } catch {
    // 存的东西坏了：当成没有（重下一套题总比白屏好）
    return null
  }
}

function saveValidation(scope: string, blob: ValidationBlob): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(VALIDATION_KEY(scope), JSON.stringify(blob))
  } catch {
    /* 隐私模式 / 配额满：只在本次会话有效 */
  }
}

function clearValidation(scope: string): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.removeItem(VALIDATION_KEY(scope))
  } catch {
    /* 忽略 */
  }
}

function saveDetectParams(p: DetectParams): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(DETECT_PARAMS_KEY, JSON.stringify(p))
  } catch {
    /* 隐私模式 / 配额满：静默放弃，参数只在本次会话有效 */
  }
}

/**
 * 撤销/重做步数上限。
 *
 * 为什么快照很便宜：要素对象**从不可变**（所有修改都用 spread 生成新对象），
 * 所以一次快照只是 `gaps.slice()` —— 1,726 个指针约 14 KB，40 步不到 1 MB。
 * 千万不要为了"省内存"改成深拷贝，那会变成几十 MB 并且更慢。
 */
const HISTORY_LIMIT = 40

/** 一次可撤销操作的完整状态快照 */
export interface HistoryEntry {
  label: string
  gaps: GapFeature[]
  deletedFeatures: GapFeature[]
  selectedIds: string[]
  manualAdded: number
  manualDeleted: number
  manualEdited: number
  /** 这份快照对应的数据版本（撤销 / 重做时一起还原，导出新旧判定靠它） */
  rev: number
  /**
   * 这份快照所在的基线（2026-11-03 复审补）。
   *
   * ⚠️ 必须随撤销一起还原：「重跑合并」会换基线，撤销它之后 gaps 回到旧结果，
   *    基线若还停在新结果上，草稿就拿旧数据去和新基线比 —— 几乎每块都成了「改过」，
   *    草稿膨胀到 12 MB 写不进存储，还谎报「本地存储已满」。
   */
  baseGaps: GapFeature[]
  baseSig: string
  /** 「已恢复上次的修改」说明条：撤销恢复时它要一起消失，重做时一起回来 */
  draftRestored: AppState['draftRestored']
  /**
   * 这份快照对应的**算法种植网格**（R4，2026-11-10）。
   *
   * ⚠️ 必须随撤销 / 重做一起还原：重跑会用新一轮结果的 `planting_grid`
   * 覆盖它；若撤销重跑后网格还停在新值，`estimate()` 就会拿新网格 + 旧要素
   * 排坑，预览点数与交付对不上（探针 61 vs 51 点、最远差 7.9 m）。
   */
  plantingGrid: PlantingGrid | null
  /** 这份快照对应的结果检测参数（重跑时切换，撤销/重做跨重跑时一并还原） */
  resultParams: ResultParams | null
}

const IDLE_DETECT: DetectRun = {
  running: false,
  stage: 'idle',
  done: 0,
  total: 0,
  ratio: 0,
  elapsedS: 0,
  etaS: null,
  gapsFound: 0,
  gapAreaSqm: 0,
  message: null,
  startedAt: null,
  finished: null,
}

/**
 * 复核清单的筛选条件。
 *
 * 为什么放 store 而不是组件内 state：右栏切到「属性」标签时 ReviewList 会被卸载，
 * 组件内 state 直接丢失 —— 用户筛好「≥500 + 待复核」去改了一块，回来条件全没了。
 */
export interface ReviewFilter {
  kind: ReviewKind
  /** 生效中的最小面积（0 = 不限） */
  minArea: number
  /** 自定义输入框的原始文本（空串 = 用上面的预设档位） */
  customArea: string
  /** 排序方式：'area' 按面积降序（默认）| 'nearest' 就近 */
  order: ReviewOrder
}

const REVIEW_FILTER_INIT: ReviewFilter = { kind: 'all', minArea: 0, customArea: '', order: 'area' }

export interface WorkflowFlags {
  /** 载入过结果（即使随后被用户删光） */
  loaded: boolean
  /** 本次会话跑过检测（结果已刷新） */
  detected: boolean
  /** 用户点了「复核完成」（或已有人工编辑，见 lib/workflow.ts） */
  reviewed: boolean
  /** 已导出过交付包 */
  exported: boolean
}

const WORKFLOW_INIT: WorkflowFlags = {
  loaded: false,
  detected: false,
  reviewed: false,
  exported: false,
}

function initialVisibility(): Record<GapClass, boolean> {
  const out = {} as Record<GapClass, boolean>
  for (const c of ALL_CLASSES) out[c] = CLASS_STYLES[c].defaultVisible
  return out
}

/**
 * 影像瓦片是否真的画出来了（2026-10-25）。
 *
 * ## 为什么不能只看 `backendOnline`
 *
 * `backendOnline` 只证明 `/meta` 应答了 —— 它和"瓦片真的能读出来"是两件事：
 * 影像被移动/被别的进程锁住、GDAL 读失败时，`/meta` 照样 200，但每张瓦片都失败，
 * 舞台是一片纯黑。此时顶栏绿点、`SERVICE ONLINE`、状态栏「影像已就绪」三处
 * **同时在说谎**，而用户正对着这片黑判断"这块是不是空地"。
 *
 * 所以：`unknown`（还没画出第一张图）→ `ok`（至少一张瓦片成功）→ `failed`（连续失败）。
 * 四个消费者（绿点 / kicker / 状态栏 / 空舞台说明）都读它，一处修四处一致。
 */
export type TilesState = 'unknown' | 'ok' | 'failed'

/** 右面板三档平级视图：清单（改结果）/ 验证集（标真值）/ 属性（看单块） */
export type RightTab = 'review' | 'validation' | 'props'

export interface AppState {
  // —— 后端 ——
  backendOnline: boolean
  backendError: string | null
  meta: RasterMeta | null
  /** 瓦片真值（见 TilesState 的注释） */
  tilesState: TilesState

  // —— 工作流进度（UI 五步向导用）——
  /**
   * 三个"本次会话做到过"的标记。
   *
   * 为什么不用 `gaps.length > 0` 代替 `detected`：
   * 打开软件时会自动载入磁盘上的历史结果，那时用户**并没有**跑过检测，
   * 界面该说"这是上次的结果，可以直接复核"，而不是"检测已完成"。
   */
  workflow: WorkflowFlags
  /** 复核清单的筛选条件（切标签不丢） */
  reviewFilter: ReviewFilter
  /**
   * 验证集标注状态。
   *
   * `scope` 是隔离键（影像文件名）：换园区 = 另一套 150 块，不能混。
   * `samples` 只在首次进入「验证集」模式时生成（固定 seed，可复现）。
   */
  validation: {
    scope: string
    samples: GtSample[]
    records: Record<string, GtRecord>
    seed: number
    /**
     * 当前在标哪一套题（2026-12-02 C1）。`scope` 两套共用（同一园区），
     * 这样"自动抽 150 块"的 effect 只看 scope 就不会把考试集当成"还没抽样"而覆盖掉。
     */
    set: ValidationSet
    /** 考试集名（如 exam-90），练习集为空 */
    examName?: string
  }

  // —— 数据 ——
  gaps: GapFeature[]
  visibleClasses: Record<GapClass, boolean>
  /**
   * 多选（真相）。
   * `selectedId` 只是"恰好选中一个"的便捷字段 —— 多选时它为 null，
   * 因为属性面板和 Terra Draw 的几何编辑都只对**单块**有意义。
   */
  selectedIds: string[]
  selectedId: string | null
  /** 地图点选/框选/新增触发的单调信号（清单 focusGap 不递增，供右栏稳定切到「属性」页） */
  selectionNonce: number
  /**
   * 算法侧种植网格（含 `/gaps` 补算的 WGS84 锚点）。
   * 有它 → 前端估算的格点相位与 Python 侧一致（3,912 株口径）；
   * 没有 → 退回几何原点，相位任意（离线演示数据时会这样）。
   */
  plantingGrid: PlantingGrid | null
  /**
   * 被用户删掉的要素**快照**（不是 id 集合）。
   *
   * 为什么留几何：算法重跑后 gap_id 全部重编，只能靠几何判断
   * "新结果里哪一块就是用户当初删掉的那块"，才能重放删除。
   * 见 `lib/mergeEdits.ts`。
   */
  deletedFeatures: GapFeature[]
  /**
   * 本轮的**基线**：载入（或重跑合并）那一刻的算法结果，以及它的签名。
   * 复核草稿只存相对它的差异（见 `lib/reviewDraft.ts`）。空结果时 `baseSig === ''`。
   */
  baseGaps: GapFeature[]
  baseSig: string
  /**
   * 最近一次基线变化是不是撤销 / 重做造成的（App 的自动保存据此决定旧基线的草稿怎么处理）。
   *
   * 撤销「重跑合并」会把基线换回一个**磁盘上已经被新结果覆盖**的文件：留着新基线的草稿，
   * 下次启动就会把用户刚撤销掉的状态恢复回来。所以这种切换要删掉被离开那份基线的草稿；
   * 而换区块 / 重新载入换的基线，各自的草稿都还有效，不能删。
   */
  baseSwitchedByHistory: boolean
  /** 启动时从草稿恢复了多少修改（非 null 时复核清单顶部挂一条说明） */
  draftRestored: (DraftStats & { savedAt: number }) | null

  /**
   * 数据版本号：每次改动结果（含撤销 / 重做）都会变。
   *
   * 不用"改了几次"的计数：撤销回去之后数据和导出时**一模一样**，界面就不该再喊"需重导"。
   * 所以版本号随快照一起存、撤销时一起还原；新操作永远取一个从未用过的新号
   * （否则"撤销 → 改别的"可能撞回导出时的号，把不同的数据误判成没变）。
   */
  editRev: number
  /** 上次成功导出时的版本号、退让距离、起种门槛与密度；任一变了 = 磁盘上的交付包已过期 */
  exportSnap: {
    rev: number
    clearance: number
    minPlantAreaSqm?: number
    targetDensity?: number
    allowOffRow?: boolean
  } | null

  // —— ROI（需求 2）——
  /** 检测范围：一块是 Polygon，画了多块是 MultiPolygon（人工分区第 1 片） */
  roi: GapGeometry | null
  /**
   * 「整体换了一份检测范围」的次数（导入 KML、打开任务、清除）。地图只在它变时把视野
   * 跳到范围上 —— 在地图上多画 / 删一块不该把视野拉走（用户正盯着画的地方）。
   */
  roiRev: number
  /** 人工分区（第 1 片只有排除区），见 types.ts 的 Zone */
  zones: Zone[]
  /** 现场 GPS 小苗点位（Slice B3，已按当前区块范围自动裁切） */
  seedlings: SeedlingLayer | null

  // —— 估算（需求 5）——
  estimateResult: EstimateResult | null
  estimating: boolean
  /** 排坑退让距离（m）。默认 0.5 —— 依据见 lib/estimate.ts 的 DEFAULT_GRID 注释 */
  clearanceM: number

  // —— U5 最小起种门槛（即时业务门槛，0 秒生效，不改底层检测）——
  /** 最小起种株数（1 = 不限，含单株空缺） */
  minPlantTrees: number
  /** 最小起种面积（m²，0 = 不限） */
  minPlantAreaSqm: number
  /** 用户最后一次按株数还是按公顷输入（密度变更时决定哪一侧作为锚） */
  thresholdMode: ThresholdMode
  /**
   * 起种门槛「株 ↔ 面积」换算依据偏好（2026-12-02）。默认 `'grid'`：有检测格网就按格网实测密度，
   * 与株数判据同一口径；`'design'`：按用户填的设计密度。没格网时两者都退回设计密度。
   */
  thresholdBasis: ThresholdBasis
  /** 当前 minPlantTrees / minPlantAreaSqm 是按哪个密度换算出来的（与应有密度不一致时自动重算） */
  thresholdDensity: number
  /** 当前载入结果**实际**用的检测参数（结果文件 `params`），用于提示「参数改了还没重新检测」 */
  resultParams: ResultParams | null
  /** 是否在地图与复核清单中临时显示低于门槛的小块（默认 false：隐藏） */
  showBelowThreshold: boolean
  /** 达标面积候选块各自的实排可种株数（在按株数门槛 ≥K 株模式下用于判定实际是否够 K 株） */
  plantTreeCounts: Record<string, number> | null

  // —— 编辑计数（需求 4 留痕）——
  manualAdded: number
  manualDeleted: number
  manualEdited: number

  logs: string[]

  // —— 撤销 / 重做（P1）——
  past: HistoryEntry[]
  future: HistoryEntry[]

  // —— 地图聚焦（P1 复核清单）——
  /** nonce 递增：同一块连续点两次也要能再飞一次 */
  focus: { id: string; nonce: number } | null

  // —— 临时隐藏矢量图层透视底图（U1）——
  peepBase: boolean
  setPeepBase: (v: boolean) => void
  togglePeepBase: () => void

  // —— U6：空心描边模式（透出底图纹理 + 色弱友好）与带撤销轻提示 Snackbar ——
  outlineOnly: boolean
  setOutlineOnly: (v: boolean) => void
  toggleOutlineOnly: () => void
  toast: { id: number; text: string; canUndo?: boolean } | null
  showToast: (text: string, canUndo?: boolean) => void
  dismissToast: () => void

  // —— 复核模式（U4 简化 / 专业）——
  reviewStyle: ReviewStyle
  setReviewStyle: (style: ReviewStyle) => void
  applySimplifiedReviewAction: (id: string, action: SimplifiedAction) => void

  // —— 界面语言（中 / 英双语，持久化到 localStorage['fgd.locale']）——
  locale: Locale
  setLocale: (locale: Locale) => void

  // —— 全局面积单位（ha / m²，持久化到 localStorage['fgd.areaUnit.v1']）——
  areaUnit: AreaUnit
  setAreaUnit: (unit: AreaUnit) => void
  toggleAreaUnit: () => void

  // —— 右面板当前页签（由 store 统一托管，地图图层据此豁免验证集过滤）——
  rightTab: RightTab
  setRightTab: (tab: RightTab | ((prev: RightTab) => RightTab)) => void

  // —— 复核清单是否跟随左侧图层勾选（默认 true，左右面板口径一致）——
  reviewFollowLayers: boolean
  setReviewFollowLayers: (follow: boolean) => void

  // —— 检测（P0 检测面板）——
  /** 用户可调的检测参数（持久化） */
  detectParams: DetectParams
  /** 运行态：驱动进度条 / 完成提示 */
  detect: DetectRun
  /**
   * 导出目录（空 = 用后端默认 output/<区块>/export）。
   * 存 localStorage：换台机器重新选一次也合理，不必跨 Rust 边界。
   */
  outputDir: string

  // —— actions ——
  setBackend: (p: { online: boolean; meta?: RasterMeta; error?: string }) => void
  /** 更新瓦片真值（由 MapCanvas 的 map 事件驱动，其它地方不要写） */
  setTilesState: (v: TilesState) => void
  /** 标记流程进度（detected / reviewed / exported） */
  markWorkflow: (patch: Partial<WorkflowFlags>) => void
  /**
   * 导出成功：置 `workflow.exported` 并记下**发起导出那一刻**的版本号与退让。
   * 版本号要在 await 之前取 —— 导出期间若有改动，交付包里是改动前的数据。
   */
  markExported: (snap: {
    rev: number
    clearance: number
    minPlantAreaSqm?: number
    targetDensity?: number
    allowOffRow?: boolean
  }) => void
  /** 收起"已恢复上次修改"的说明条 */
  dismissDraftNotice: () => void
  /** 改复核筛选条件（一次传齐，避免中间态出现"预设和自定义同时生效"） */
  setReviewFilter: (patch: Partial<ReviewFilter>) => void
  /** 载入/生成验证集（练习集；已有本地进度则复用，不重抽） */
  initValidation: (scope: string, samples: GtSample[], seed: number) => void
  /** 载入考试集（文件里抽好的样本；同一套题的本地进度则复用） */
  initExamValidation: (scope: string, samples: GtSample[], seed: number, name: string) => void
  /** 从本地恢复上次载入过的考试集；没有则返回 false（界面再让用户选文件） */
  restoreExamValidation: (scope: string) => boolean
  /** 标一块的真值（1/2/3/4） */
  setGt: (gapId: string, gt: GtLabel) => void
  /** 认同算法当前判定（Space） */
  confirmGt: (gapId: string) => void
  /** 清空本 scope 的标注进度（重来一套） */
  resetValidation: () => void
  setGaps: (features: GapFeature[], plantingGrid?: PlantingGrid | null) => void
  toggleClass: (cls: GapClass) => void
  setGroupVisible: (group: PriorityGroup, visible: boolean) => void
  select: (id: string | null) => void
  /** Shift/Ctrl + 点击：加选 / 减选 */
  toggleSelect: (id: string) => void
  /** 框选结果整体替换选择 */
  selectMany: (ids: string[]) => void
  clearSelection: () => void
  /** 批量删除 —— **一次操作 = 一步撤销** */
  batchDeleteGaps: (ids: string[]) => void
  /** 批量改判 —— 同上 */
  batchSetClass: (ids: string[], cls: GapClass) => void
  undo: () => void
  redo: () => void
  /** 把某个类别打开显示（复核清单点进隐藏类别时用） */
  ensureVisible: (cls: GapClass) => void
  /** 请地图飞到某块（配合复核清单） */
  focusGap: (id: string) => void
  addGap: (geom: PolygonGeometry) => string
  deleteGap: (id: string) => void
  /** 用地图手绘折线切分指定多边形为 ≥2 块（支持 Ctrl+Z 一键撤销） */
  splitGap: (id: string, cutLine: Position[]) => string[] | null
  updateGapGeometry: (id: string, geom: PolygonGeometry) => void
  setGapClass: (id: string, cls: GapClass) => void
  /**
   * 复核确认：类别不变，只记「已复核」（reviewed: true）。
   * 专业模式按下与当前类别相同的数字键时用（2026-12-02：以前 setGapClass 遇到同类别直接 return，
   * 用户确认了算法判定，「已复核」却不加 1）。进撤销栈，按错了可以撤回。
   */
  confirmGapClass: (id: string) => void
  /** 整体换掉检测范围（导入 / 打开任务 / 清除）；会把视野跳过去 */
  setRoi: (geom: GapGeometry | null) => void
  /** 在地图上再画一块检测范围（不跳视野） */
  addRoiPart: (geom: PolygonGeometry) => void
  /** 删掉第 index 块检测范围 */
  removeRoiPart: (index: number) => void
  /** 画一个分区（排除区 / 已知道路水体 / 树龄分区） */
  addZone: (
    kind: ZoneKind,
    geom: PolygonGeometry,
    opts?: ZoneAge | { age?: ZoneAge; as?: ZoneExcludeAs },
  ) => void
  updateZoneAge: (id: string, age: ZoneAge) => void
  updateZoneExcludeAs: (id: string, mode: ExcludeMode) => void
  removeZone: (id: string) => void
  /** 整体换掉分区（打开任务、切区块时用） */
  setZones: (zones: Zone[]) => void
  /** 设置/清空当前区块的 GPS 小苗点位（Slice B3） */
  setSeedlings: (layer: SeedlingLayer | null) => void
  clearSeedlings: () => void
  setClearance: (m: number) => void
  /** U5：按最小株数设置起种门槛（<=1 视为不限、门槛面积 0） */
  setMinPlantTrees: (trees: number) => void
  /** U5：按最小公顷（ha）设置起种门槛（<=0 视为不限） */
  setMinPlantAreaHa: (ha: number) => void
  /** U5：切换是否显示低于起种门槛的小块 */
  setShowBelowThreshold: (show: boolean) => void
  /** 切换起种门槛换算依据（检测格网 / 设计密度），并按当前锚重算门槛 */
  setThresholdBasis: (basis: ThresholdBasis) => void
  /** 内部：应有的换算密度变了（载入新格网 / 改设计密度 / 切依据）时重算门槛；一致时什么都不做 */
  rebaseThreshold: () => void
  /**
   * 记下当前结果实际用的检测参数（载入结果时调用；清空结果时传 null）。
   *
   * 2026-12-03 起**同时把界面检测参数锁定为这些值**：任务内部「参数 = 结果用的参数」，
   * 否则目标密度 / 放样策略改了以后，口径那一半立刻生效、检测那一半还是旧的，交付会对不上。
   * 要换参数只能在参数窗里「改参数并重新检测」。
   */
  setResultParams: (p: ResultParams | null) => void
  /**
   * 把界面检测参数改回当前结果实际用的值（只回填结果里记了的项）。
   * `reason`：`'user'` 用户点了撤回；`'load'` 载入结果时自动锁定 —— 只影响日志措辞。
   */
  revertDetectParamsToResult: (reason?: 'user' | 'load') => void
  runEstimate: () => void
  /**
   * 算法重跑后合并新结果（PRD 附录 C · R-P1-8）。
   *
   * 不直接 setGaps —— 那会把用户上一轮的删除/改判全丢掉。
   * 走 `mergeManualEdits` 把人工操作重放到新结果上，返回统计供 UI 汇报。
   *
   * `plantingGrid`（R4）：新一轮结果的算法网格，同一次 commit 写入，
   * 撤销 / 重做时随 gaps 一起回退。省略则保留当前网格（兼容其它调用方）。
   */
  applyRerun: (newFeatures: GapFeature[], mode?: MergeMode,
               plantingGrid?: PlantingGrid | null,
               resultParams?: ResultParams | null) => MergeStats
  /** 改检测参数（自动持久化） */
  setDetectParam: (patch: Partial<DetectParams>) => void
  /**
   * 一次性原子提交参数弹窗草稿（2026-12-03 P1）：
   * 先按检测参数 → 换算依据 → 排坑退让与起种门槛的顺序落盘并同步刷新估算，
   * 仅追加一条日志；若无实质改动则返回空数组且不改存储。
   */
  applySettingsDraft: (draft: SettingsDraft) => SettingsChange[]
  /**
   * 恢复推荐值（一次性整体写回）。
   *
   * ⚠️ 不是逐项 `setDetectParam`：那会写 N 次 localStorage，且中间态可能违反互锁
   *    （CHM 的救援线 / 否决线是一对，中间态会短暂非法）。
   * ⚠️ `workers` **必须重新调 `recommendWorkers()`**，不能直接用
   *    `DEFAULT_DETECT_PARAMS.workers` —— 常量是模块加载时算的，
   *    而用户可能在别的机器上跑过（localStorage 跟着用户走）、
   *    或换了外接显示器导致核数 / 分辨率变化。
   */
  resetDetectParams: () => void
  /**
   * 切换林龄档位（一次性设置 core + veto + preset）。
   *
   * 单独开一个 action 而不是让 UI 连调三次 `setDetectParam`：
   * 三次调用会写三次 localStorage，且中间态可能违反互锁（veto 已改、core 还没改）。
   */
  setChmPreset: (preset: ChmPreset) => void
  detectBegin: () => void
  detectProgress: (p: DetectProgress) => void
  detectFinish: (r: DetectFinished) => void
  /** 关掉完成提示 / 清掉失败态 */
  detectReset: () => void
  setOutputDir: (dir: string) => void
  /** 当前激活区块名（用于按园区/区块隔离密度、起种门槛、排坑退让） */
  activeBlockJob: string | null
  /** 切换或初始化区块时同步该区块独立的业务参数 */
  syncBlockPrefs: (job: string | null) => void
  pushLog: (msg: string) => void
}

let manualSeq = 0
/** 数据版本号发号器：只增不减，保证每次新操作拿到的号都没出现过（见 `editRev`） */
let revSeq = 0
/** Snackbar 轻提示自增序号 */
let toastSeq = 0

/**
 * 上一次几何编辑（用于合并连续拖拽）。
 *
 * ⚠️ 为什么需要：TerraDraw 在拖拽顶点时**每移动几个像素就触发一次 change**，
 *    一次拖拽能产生几十次 `updateGapGeometry`。如果每次都压历史，
 *    拖一次顶点就把 40 步撤销栈吃光 —— 用户随后按 Ctrl+Z 只会看到
 *    "边界一点点回退"，而不是"回到拖之前"。
 *
 * 所以 1.5 秒内的同一要素连续几何更新只压**第一条**快照。
 */
let lastGeomEdit: { id: string; at: number } | null = null

/** 抓一份可撤销快照（浅拷贝数组，要素对象共享） */
function snap(s: AppState, label: string): HistoryEntry {
  return {
    label,
    gaps: s.gaps.slice(),
    deletedFeatures: s.deletedFeatures.slice(),
    selectedIds: s.selectedIds.slice(),
    manualAdded: s.manualAdded,
    manualDeleted: s.manualDeleted,
    manualEdited: s.manualEdited,
    rev: s.editRev,
    baseGaps: s.baseGaps,
    baseSig: s.baseSig,
    draftRestored: s.draftRestored,
    plantingGrid: s.plantingGrid,
    resultParams: s.resultParams,
  }
}

function diffGapIds(prevGaps: GapFeature[], nextGaps: GapFeature[]): string[] {
  const prevById = new Map<string, GapFeature>()
  for (const f of prevGaps) prevById.set(f.properties.gap_id, f)
  const ids: string[] = []
  const seen = new Set<string>()
  for (const f of nextGaps) {
    const id = f.properties.gap_id
    seen.add(id)
    if (prevById.get(id) !== f) ids.push(id)
  }
  for (const f of prevGaps) {
    const id = f.properties.gap_id
    if (!seen.has(id)) ids.push(id)
  }
  return ids
}

function activeMinTrees(s: Pick<AppState, 'thresholdMode' | 'minPlantTrees'>): number {
  return s.thresholdMode === 'trees' && s.minPlantTrees >= 2 ? s.minPlantTrees : 0
}

function resolvePlantTreeCounts(
  s: AppState,
  nextGaps: GapFeature[],
  overrides: {
    thresholdMode?: ThresholdMode
    minPlantTrees?: number
    minPlantAreaSqm?: number
    clearanceM?: number
    targetDensity?: number
    allowOffRow?: boolean
    plantingGrid?: PlantingGrid | null
    nextEstimate?: EstimateResult | null
  } = {},
): Record<string, number> | null {
  const mode = overrides.thresholdMode ?? s.thresholdMode
  const minTrees = overrides.minPlantTrees ?? s.minPlantTrees
  if (mode !== 'trees' || minTrees < 2 || nextGaps.length === 0) return null
  if (overrides.nextEstimate?.raw_tree_counts) return overrides.nextEstimate.raw_tree_counts
  return computePlantTreeCounts(nextGaps, {
    clearance_m: overrides.clearanceM ?? s.clearanceM,
    planting_grid: (overrides.plantingGrid !== undefined ? overrides.plantingGrid : s.plantingGrid) ?? undefined,
    target_density: overrides.targetDensity ?? s.detectParams.targetDensity,
    min_plant_area_sqm: overrides.minPlantAreaSqm ?? s.minPlantAreaSqm,
    allow_off_row: overrides.allowOffRow ?? s.detectParams.allowOffRow,
  })
}

function syncEstimateAfterGapChange(
  s: AppState,
  nextGaps: GapFeature[],
  changedIds?: string[],
  nextGrid?: PlantingGrid | null,
): EstimateResult | null {
  if (!s.estimateResult) return null
  const opts = {
    clearance_m: s.clearanceM,
    planting_grid: (nextGrid !== undefined ? nextGrid : s.plantingGrid) ?? undefined,
    target_density: s.detectParams.targetDensity,
    min_plant_area_sqm: s.minPlantAreaSqm,
    min_plant_trees: activeMinTrees(s),
    allow_off_row: s.detectParams.allowOffRow,
  }
  if (changedIds !== undefined) {
    return patchEstimateForChanges(s.estimateResult, nextGaps, new Set(changedIds), opts)
  }
  return estimate(nextGaps, opts)
}

function refreshEstimateWithParams(
  s: AppState,
  overrides: {
    clearanceM?: number
    targetDensity?: number
    minPlantAreaSqm?: number
    minPlantTrees?: number
    thresholdMode?: ThresholdMode
    allowOffRow?: boolean
  } = {},
): EstimateResult | null {
  if (!s.estimateResult) return null
  const mode = overrides.thresholdMode ?? s.thresholdMode
  const minTrees = overrides.minPlantTrees ?? s.minPlantTrees
  return estimate(s.gaps, {
    clearance_m: overrides.clearanceM ?? s.clearanceM,
    planting_grid: s.plantingGrid ?? undefined,
    target_density: overrides.targetDensity ?? s.detectParams.targetDensity,
    min_plant_area_sqm: overrides.minPlantAreaSqm ?? s.minPlantAreaSqm,
    min_plant_trees: mode === 'trees' && minTrees >= 2 ? minTrees : 0,
    allow_off_row: overrides.allowOffRow ?? s.detectParams.allowOffRow,
  })
}

/**
 * 把一次修改提交进历史。
 *
 * ⚠️ **所有会改 gaps 的 action 都必须走这里**，否则撤销会跳过那一步，
 *    用户按 Ctrl+Z 看到的是"跳过了刚才那次修改"，比不能撤销更困惑。
 * ⚠️ 新操作必须清空 `future` —— 否则会出现"撤销 → 改别的 → 还能重做回旧分支"
 *    这种时间线分叉。
 * ⚠️ 若此前用户已开启估算点位展示（`estimateResult !== null`），同步增量更新它，
 *    避免复核跳转到下一块时种植点位突然消失。
 */
function commit(
  s: AppState,
  label: string,
  patch: Partial<AppState>,
  changedIds?: string[],
): Partial<AppState> {
  // 任何一次独立提交都结束上一段拖拽（复审补）：否则"拖 → 别的操作 → 再拖同一块"会被合并
  lastGeomEdit = null
  const nextGaps = patch.gaps ?? s.gaps
  const nextEstimate = syncEstimateAfterGapChange(s, nextGaps, changedIds, patch.plantingGrid)
  const nextCounts =
    changedIds !== undefined && changedIds.length === 0 && s.thresholdMode === 'trees' && s.minPlantTrees >= 2
      ? s.plantTreeCounts
      : resolvePlantTreeCounts(s, nextGaps, { plantingGrid: patch.plantingGrid, nextEstimate })
  return {
    ...patch,
    past: [...s.past, snap(s, label)].slice(-HISTORY_LIMIT),
    future: [],
    estimateResult: nextEstimate,
    plantTreeCounts: nextCounts,
    editRev: ++revSeq,
  }
}

/** 选择集变化时同步便捷字段 `selectedId` */
function sel(ids: string[]): Pick<AppState, 'selectedIds' | 'selectedId'> {
  return { selectedIds: ids, selectedId: ids.length === 1 ? ids[0] : null }
}

/**
 * `setGaps` 的"换一份干净基线"部分（不含草稿恢复）。
 * 抽出来是因为恢复草稿要在它的结果上再叠一层，两条路径必须共用同一份重置清单。
 */
function setGapsFresh(
  s: AppState,
  features: GapFeature[],
  plantingGrid: PlantingGrid | null | undefined,
  sig: string,
): Partial<AppState> & { logs: string[] } {
  return {
    gaps: features,
    plantingGrid: plantingGrid ?? null,
    baseGaps: features,
    baseSig: sig,
    baseSwitchedByHistory: false,
    draftRestored: null,
    // 新基线的版本号归零；上一份数据的导出记录不适用于这一份
    editRev: 0,
    exportSnap: null,
    // 载入新一轮结果 = 换基线，上一轮的删除记录与历史都不再适用
    // （撤销到"上一份数据"没有意义，而且会和新基线混在一起）
    deletedFeatures: [],
    past: [],
    future: [],
    ...sel([]),
    estimateResult: null,
    plantTreeCounts: resolvePlantTreeCounts(s, features, { plantingGrid: plantingGrid ?? null }),
    // 人工编辑计数也要归零：换了一批数据，上一轮的"删了 5 块"不该记在新交付上
    manualAdded: 0,
    manualDeleted: 0,
    manualEdited: 0,
    // 换了基线 → 流程重新开始。只保留"载入过结果"这一位
    //（它是第 3 步算完成的依据；detected 必须留 false，
    // 否则首次载入磁盘结果时界面会谎称"刚跑完检测"）。
    workflow: { ...WORKFLOW_INIT, loaded: features.length > 0 },
    // 换数据后重置筛选：上一批设的"≥1000"可能让新结果一条都不剩，
    // 用户会以为检测没出东西
    reviewFilter: { ...REVIEW_FILTER_INIT },
    // 验证集也要清空内存里的（磁盘进度按 scope 保留，回到同一园区还能续标）
    validation: { scope: '', samples: [], records: {}, seed: 42, set: 'practice' },
    logs: appendLog(
      s.logs,
      `载入 ${features.length} 个多边形` +
        (plantingGrid?.anchor_lon != null
          ? '（已对齐算法种植网格锚点）'
          : '（无算法网格锚点，估算相位不可复现）'),
    ),
  }
}

const _initDetectParams = loadDetectParams()
const _initThreshold = loadPlantingThreshold(_initDetectParams.targetDensity)
const _initBasis = loadThresholdBasis()

export const useAppStore = create<AppState>()((set, get) => ({
  backendOnline: false,
  backendError: null,
  meta: null,
  tilesState: 'unknown',

  gaps: [],
  visibleClasses: initialVisibility(),
  selectedIds: [],
  selectedId: null,
  selectionNonce: 0,
  plantingGrid: null,
  deletedFeatures: [],
  baseGaps: [],
  baseSig: '',
  baseSwitchedByHistory: false,
  draftRestored: null,
  editRev: 0,
  exportSnap: null,

  roi: null,
  roiRev: 0,
  zones: [],
  seedlings: null,

  estimateResult: null,
  estimating: false,
  clearanceM: DEFAULT_GRID.clearance_m,

  minPlantTrees: _initThreshold.trees,
  minPlantAreaSqm: _initThreshold.areaSqm,
  thresholdMode: _initThreshold.mode,
  // 启动时还没有格网：先按设计密度；载入结果带来格网后由订阅自动重算（见文件末尾）
  thresholdBasis: _initBasis,
  thresholdDensity: clampDensity(_initDetectParams.targetDensity),
  resultParams: null,
  plantTreeCounts: null,
  showBelowThreshold: false,
  activeBlockJob: null,

  manualAdded: 0,
  manualDeleted: 0,
  manualEdited: 0,

  logs: [],

  past: [],
  future: [],
  focus: null,
  peepBase: false,
  setPeepBase: (v) => set({ peepBase: v }),
  togglePeepBase: () => set((s) => ({ peepBase: !s.peepBase })),

  outlineOnly: false,
  setOutlineOnly: (v) => set({ outlineOnly: v }),
  toggleOutlineOnly: () => set((s) => ({ outlineOnly: !s.outlineOnly })),
  toast: null,
  showToast: (text, canUndo = false) => set({ toast: { id: ++toastSeq, text, canUndo } }),
  dismissToast: () => set({ toast: null }),

  reviewStyle: loadReviewStyle(),
  setReviewStyle: (style) => {
    saveReviewStyle(style)
    set({ reviewStyle: style })
  },

  locale: loadLocale(),
  setLocale: (locale) => {
    saveLocale(locale)
    set({ locale })
  },

  areaUnit: loadAreaUnit(),
  setAreaUnit: (areaUnit) => {
    saveAreaUnit(areaUnit)
    set({ areaUnit })
  },
  toggleAreaUnit: () =>
    set((s) => {
      const next: AreaUnit = s.areaUnit === 'ha' ? 'm2' : 'ha'
      saveAreaUnit(next)
      return { areaUnit: next }
    }),

  rightTab:
    typeof window !== 'undefined' &&
    !('__TAURI_INTERNALS__' in window) &&
    new URLSearchParams(window.location.search).has('val')
      ? 'validation'
      : 'review',
  setRightTab: (tab) =>
    set((s) => ({
      rightTab: typeof tab === 'function' ? tab(s.rightTab) : tab,
    })),

  // 2026-12-02 用户决定：默认「全部类别」。随左侧勾选时，左侧默认只显示确定需补种三类，
  // 林间空隙 / 不确定进不了复核清单 —— 而 C3 考试集表明漏判正集中在这两类。
  reviewFollowLayers: false,
  setReviewFollowLayers: (reviewFollowLayers) => set({ reviewFollowLayers }),

  detectParams: _initDetectParams,
  detect: { ...IDLE_DETECT },
  outputDir: loadOutputDir(),
  workflow: { ...WORKFLOW_INIT },
  reviewFilter: { ...REVIEW_FILTER_INIT },
  validation: { scope: '', samples: [], records: {}, seed: 42, set: 'practice' },

  markWorkflow: (patch) =>
    set((s) => ({ workflow: { ...s.workflow, ...patch } })),

  markExported: (snap) =>
    set((s) => ({ workflow: { ...s.workflow, exported: true }, exportSnap: { ...snap } })),

  // 撤销栈里的快照也一起清：否则「知道了」之后再撤销一步，说明条又从快照里冒出来
  dismissDraftNotice: () =>
    set((s) => ({
      draftRestored: null,
      past: s.past.map((h) => (h.draftRestored ? { ...h, draftRestored: null } : h)),
      future: s.future.map((h) => (h.draftRestored ? { ...h, draftRestored: null } : h)),
    })),

  setReviewFilter: (patch) =>
    set((s) => ({ reviewFilter: { ...s.reviewFilter, ...patch } })),

  initValidation: (scope, samples, seed) =>
    set(() => {
      // 换 scope 时先看本地有没有进度 —— 有就复用（"上次标到第 80 块"要能接着来）
      const saved = loadValidation(scope)
      if (saved && saved.samples.length === samples.length) {
        // 长度相同也未必是同一套题（换了 seed 或换了结果文件），
        // 所以用 gap_id 集合比对；不一致就重抽，否则记录会挂在错的块上
        const a = new Set(saved.samples.map((x) => x.gap_id))
        const same = samples.every((x) => a.has(x.gap_id))
        if (same) {
          // 15.9 ①：旧版本存下的样本没有代表点 —— 从这次按同一结果新抽的样本里补上，
          // 否则导出的标注仍然只能按编号匹配。记录（records）原样保留。
          const fresh = new Map(samples.map((x) => [x.gap_id, x]))
          let filled = false
          const merged = saved.samples.map((x) => {
            const f = fresh.get(x.gap_id)
            if (x.lon == null && f?.lon != null) {
              filled = true
              return { ...x, lon: f.lon, lat: f.lat }
            }
            return x
          })
          if (filled) saveValidation(scope, { samples: merged, records: saved.records, seed: saved.seed })
          return {
            validation: { scope, samples: merged, records: saved.records, seed: saved.seed, set: 'practice' },
          }
        }
      }
      const blob: ValidationBlob = { samples, records: {}, seed }
      saveValidation(scope, blob)
      return { validation: { scope, samples, records: {}, seed, set: 'practice' } }
    }),

  initExamValidation: (scope, samples, seed, name) =>
    set(() => {
      const key = validationStoreKey(scope, 'exam')
      const saved = loadValidation(key)
      // 同一套考题（编号集合相同）→ 接着标；换了一套 → 旧进度作废（记录挂在别的块上比没有更糟）
      if (saved && saved.samples.length === samples.length) {
        const a = new Set(saved.samples.map((x) => x.gap_id))
        if (samples.every((x) => a.has(x.gap_id))) {
          saveValidation(key, { samples, records: saved.records, seed, name })
          return { validation: { scope, samples, records: saved.records, seed, set: 'exam', examName: name } }
        }
      }
      saveValidation(key, { samples, records: {}, seed, name })
      return { validation: { scope, samples, records: {}, seed, set: 'exam', examName: name } }
    }),

  restoreExamValidation: (scope) => {
    const saved = loadValidation(validationStoreKey(scope, 'exam'))
    if (!saved || saved.samples.length === 0) return false
    set(() => ({
      validation: {
        scope,
        samples: saved.samples,
        records: saved.records,
        seed: saved.seed,
        set: 'exam',
        examName: saved.name ?? `exam-${saved.samples.length}`,
      },
    }))
    return true
  },

  setGt: (gapId, gt) =>
    set((s) => {
      const v = s.validation
      if (!v.scope) return {}
      // 2026-12-02：按 1–3 与算法判定的等价类相同，就等于"认同算法"——直接记 confirmed，
      // 列表显示「✓ 认同」（以前只有按 Space 才显示认同，按数字哪怕一样也显示具体类别）。
      // 「不确定」类不能认同（canConfirm），按 4（存疑）也不算认同。
      const sample = v.samples.find((x) => x.gap_id === gapId)
      const agrees = !!sample && canConfirm(sample.algo_class) && classToGt(sample.algo_class) === gt
      const records = {
        ...v.records,
        [gapId]: { gap_id: gapId, gt, confirmed: agrees, updated_at: Date.now() },
      }
      saveValidation(validationStoreKey(v.scope, v.set), {
        samples: v.samples,
        records,
        seed: v.seed,
        ...(v.examName ? { name: v.examName } : {}),
      })
      return { validation: { ...v, records } }
    }),

  confirmGt: (gapId) =>
    set((s) => {
      const v = s.validation
      if (!v.scope) return {}
      const records = {
        ...v.records,
        [gapId]: { gap_id: gapId, gt: null, confirmed: true, updated_at: Date.now() },
      }
      saveValidation(validationStoreKey(v.scope, v.set), {
        samples: v.samples,
        records,
        seed: v.seed,
        ...(v.examName ? { name: v.examName } : {}),
      })
      return { validation: { ...v, records } }
    }),

  resetValidation: () =>
    set((s) => {
      const v = s.validation
      if (!v.scope) return { validation: { ...v, records: {} } }
      if (v.set === 'exam') {
        // 考试集：只清标注，保留抽好的样本（样本来自文件，清掉就得重新选文件）
        saveValidation(validationStoreKey(v.scope, 'exam'), {
          samples: v.samples,
          records: {},
          seed: v.seed,
          ...(v.examName ? { name: v.examName } : {}),
        })
      } else {
        clearValidation(v.scope)
      }
      return { validation: { ...v, records: {} } }
    }),

  /**
   * 每次 setBackend 都把瓦片真值打回 `unknown`：
   * 换了影像 / 换了区块 / 服务重启之后，"上一张图的瓦片成功"不能当作新影像的证据。
   */
  setBackend: ({ online, meta, error }) =>
    set((s) => ({
      backendOnline: online,
      meta: meta ?? s.meta,
      backendError: error ?? null,
      tilesState: 'unknown',
    })),

  setTilesState: (v) => set({ tilesState: v }),

  setGaps: (features, plantingGrid) => {
    // 换基线时重置拖拽合并窗口，否则紧接着的第一次编辑会被误判成"上一次拖拽的后续"
    lastGeomEdit = null
    const sig = baselineSig(features)
    // 基线自己可能带 M 编号（重新打开的交付包）：续号必须跳过它们，否则新补画撞号
    manualSeq = Math.max(manualSeq, maxManualSeq(features))
    // 同一份基线上次的复核修改（关窗 / 断电前自动存的）—— 有就贴回来
    const draft = loadDraft(sig)
    set((s) => {
      const fresh = setGapsFresh(s, features, plantingGrid, sig)
      if (!draft) return fresh
      const r = applyDraft(features, draft)
      manualSeq = Math.max(manualSeq, maxManualSeq(draft))
      // 恢复本身是**一步可撤销的操作**：撤销栈底压一份"干净基线"，
      // 用户不想要这些修改时 Ctrl+Z 一下就回到纯算法结果（草稿随后被自动删掉）
      const pristine: HistoryEntry = {
        label: RESTORE_LABEL,
        gaps: features.slice(),
        deletedFeatures: [],
        selectedIds: [],
        manualAdded: 0,
        manualDeleted: 0,
        manualEdited: 0,
        rev: 0,
        baseGaps: features,
        baseSig: sig,
        draftRestored: null,
        plantingGrid: plantingGrid ?? null,
        resultParams: s.resultParams,
      }
      const when = new Date(draft.savedAt).toLocaleString('zh-CN', { hour12: false })
      return {
        ...fresh,
        gaps: r.features,
        deletedFeatures: r.deleted,
        manualAdded: draft.counters.manualAdded,
        manualDeleted: draft.counters.manualDeleted,
        manualEdited: draft.counters.manualEdited,
        past: [pristine],
        editRev: ++revSeq,
        draftRestored: { ...r.stats, savedAt: draft.savedAt },
        logs: appendLog(
          fresh.logs,
          `已恢复上次的复核修改（保存于 ${when}）：删除 ${r.stats.deleted} · ` +
            `改判/改边界 ${r.stats.edited} · 补画 ${r.stats.manual}` +
            (r.stats.missing ? ` · ${r.stats.missing} 条对不上已忽略` : '') +
            '。不要的话按 Ctrl+Z 撤销整次恢复',
        ),
      }
    })
  },

  toggleClass: (cls) =>
    set((s) => ({ visibleClasses: { ...s.visibleClasses, [cls]: !s.visibleClasses[cls] } })),

  setGroupVisible: (group, visible) =>
    set((s) => {
      const next = { ...s.visibleClasses }
      for (const c of ALL_CLASSES) {
        if (CLASS_STYLES[c].group === group) next[c] = visible
      }
      return { visibleClasses: next }
    }),

  select: (id) =>
    set((s) => ({
      ...sel(id ? [id] : []),
      ...(id ? { selectionNonce: s.selectionNonce + 1 } : {}),
    })),

  toggleSelect: (id) =>
    set((s) => {
      const has = s.selectedIds.includes(id)
      const next = has ? s.selectedIds.filter((x) => x !== id) : [...s.selectedIds, id]
      return {
        ...sel(next),
        ...(next.length > 0 ? { selectionNonce: s.selectionNonce + 1 } : {}),
      }
    }),

  selectMany: (ids) =>
    set((s) => ({
      ...sel(ids),
      ...(ids.length > 0 ? { selectionNonce: s.selectionNonce + 1 } : {}),
    })),

  clearSelection: () => set(sel([])),

  ensureVisible: (cls) =>
    set((s) => (s.visibleClasses[cls] ? {} : { visibleClasses: { ...s.visibleClasses, [cls]: true } })),

  focusGap: (id) =>
    set((s) => ({
      ...sel([id]),
      focus: { id, nonce: (s.focus?.nonce ?? 0) + 1 },
    })),

  // ⚠️ 推进对侧栈的快照必须沿用**被撤销 / 被重做那一步的名字**（2026-11-03 修）：
  //    以前写死 '当前状态'，于是撤销后再重做，日志是「↷ 重做：当前状态」，
  //    再撤销一次又是「↶ 撤销：当前状态」—— 用户不知道这一下撤的是什么，就不敢按。
  undo: () => {
    const prevResultParams = get().resultParams
    let changed = false
    set((s) => {
      const prev = s.past[s.past.length - 1]
      if (!prev) return {}
      changed = true
      lastGeomEdit = null
      const cur = snap(s, prev.label)
      const restoredFocusId = prev.selectedIds.length === 1 ? prev.selectedIds[0] : null
      const fullReset = prev.baseSig !== s.baseSig || prev.plantingGrid !== s.plantingGrid
      const nextEstimate = fullReset
        ? syncEstimateAfterGapChange(s, prev.gaps, undefined, prev.plantingGrid)
        : syncEstimateAfterGapChange(s, prev.gaps, diffGapIds(s.gaps, prev.gaps), prev.plantingGrid)
      return {
        gaps: prev.gaps,
        deletedFeatures: prev.deletedFeatures,
        ...sel(prev.selectedIds),
        focus: restoredFocusId ? { id: restoredFocusId, nonce: (s.focus?.nonce ?? 0) + 1 } : s.focus,
        manualAdded: prev.manualAdded,
        manualDeleted: prev.manualDeleted,
        manualEdited: prev.manualEdited,
        editRev: prev.rev,
        baseGaps: prev.baseGaps,
        baseSig: prev.baseSig,
        draftRestored: prev.draftRestored,
        plantingGrid: prev.plantingGrid,
        resultParams: prev.resultParams,
        past: s.past.slice(0, -1),
        future: [cur, ...s.future].slice(0, HISTORY_LIMIT),
        estimateResult: nextEstimate,
        plantTreeCounts: resolvePlantTreeCounts(s, prev.gaps, {
          plantingGrid: prev.plantingGrid,
          nextEstimate,
        }),
        toast: null,
        baseSwitchedByHistory: prev.baseSig !== s.baseSig,
        logs: appendLog(
          s.logs,
          `↶ 撤销：${prev.label}` +
            (prev.baseSig !== s.baseSig && prev.label === '重跑合并'
              ? '。⚠️ 磁盘上的结果文件已经是新一轮的 —— 撤销回来的这份只在本次会话里有效，要留下请在关闭前导出'
              : ''),
        ),
      }
    })
    if (!changed) return
    const restored = get().resultParams
    if (restored !== prevResultParams && restored != null) {
      get().revertDetectParamsToResult('load')
    }
  },

  redo: () => {
    const prevResultParams = get().resultParams
    let changed = false
    set((s) => {
      const next = s.future[0]
      if (!next) return {}
      changed = true
      lastGeomEdit = null
      const cur = snap(s, next.label)
      const restoredFocusId = next.selectedIds.length === 1 ? next.selectedIds[0] : null
      const fullReset = next.baseSig !== s.baseSig || next.plantingGrid !== s.plantingGrid
      const nextEstimate = fullReset
        ? syncEstimateAfterGapChange(s, next.gaps, undefined, next.plantingGrid)
        : syncEstimateAfterGapChange(s, next.gaps, diffGapIds(s.gaps, next.gaps), next.plantingGrid)
      return {
        gaps: next.gaps,
        deletedFeatures: next.deletedFeatures,
        ...sel(next.selectedIds),
        focus: restoredFocusId ? { id: restoredFocusId, nonce: (s.focus?.nonce ?? 0) + 1 } : s.focus,
        manualAdded: next.manualAdded,
        manualDeleted: next.manualDeleted,
        manualEdited: next.manualEdited,
        editRev: next.rev,
        baseGaps: next.baseGaps,
        baseSig: next.baseSig,
        draftRestored: next.draftRestored,
        plantingGrid: next.plantingGrid,
        resultParams: next.resultParams,
        past: [...s.past, cur].slice(-HISTORY_LIMIT),
        future: s.future.slice(1),
        estimateResult: nextEstimate,
        plantTreeCounts: resolvePlantTreeCounts(s, next.gaps, {
          plantingGrid: next.plantingGrid,
          nextEstimate,
        }),
        baseSwitchedByHistory: next.baseSig !== s.baseSig,
        logs: appendLog(s.logs, `↷ 重做：${next.label}`),
      }
    })
    if (!changed) return
    const restored = get().resultParams
    if (restored !== prevResultParams && restored != null) {
      get().revertDetectParamsToResult('load')
    }
  },

  batchDeleteGaps: (ids) =>
    set((s) => {
      const pick = new Set(ids)
      const removed = s.gaps.filter((f) => pick.has(f.properties.gap_id))
      if (removed.length === 0) return {}
      const area = removed.reduce((a, f) => a + (f.properties.area_sqm ?? 0), 0)
      return commit(
        s,
        `批量删除 ${removed.length} 块`,
        {
          gaps: s.gaps.filter((f) => !pick.has(f.properties.gap_id)),
          // 留几何快照：重跑时要靠它把"用户删掉的那些"认回来
          deletedFeatures: [...s.deletedFeatures, ...removed],
          ...sel([]),
          manualDeleted: s.manualDeleted + removed.length,
          toast: {
            id: ++toastSeq,
            text: `已删除 ${removed.length} 块（${formatHa(area)}）`,
            canUndo: true,
          },
          logs: appendLog(
            s.logs,
            `批量删除 ${removed.length} 块（合计 ${formatHa(area)} / ${Math.round(area).toLocaleString()} m²）`,
          ),
        },
        removed.map((f) => f.properties.gap_id),
      )
    }),

  batchSetClass: (ids, cls) =>
    set((s) => {
      const pick = new Set(ids)
      const changedIds: string[] = []
      const gaps = s.gaps.map((f) => {
        if (!pick.has(f.properties.gap_id)) return f
        if (f.properties.class === cls) return f
        changedIds.push(f.properties.gap_id)
        return {
          ...f,
          properties: {
            ...f.properties,
            original_class: f.properties.original_class ?? f.properties.class,
            class: cls,
            class_label: CLASS_STYLES[cls].label,
            class_reason: '用户批量改判',
            edited: true,
            edited_by: 'user',
          },
        }
      })
      const n = changedIds.length
      if (n === 0) return {}
      return commit(
        s,
        `批量改判 ${n} 块为${CLASS_STYLES[cls].label}`,
        {
          gaps,
          manualEdited: s.manualEdited + n,
          toast: {
            id: ++toastSeq,
            text: `已将 ${n} 块改为「${CLASS_STYLES[cls].label}」`,
            canUndo: true,
          },
          logs: appendLog(s.logs, `批量改判 ${n} 块为 ${CLASS_STYLES[cls].label}`),
        },
        changedIds,
      )
    }),

  addGap: (geom) => {
    manualSeq += 1
    const id = `M${String(manualSeq).padStart(4, '0')}`
    const area = polygonAreaM2(geom)
    const c = centroid(geom)
    const feat: GapFeature = {
      type: 'Feature',
      geometry: geom,
      properties: {
        gap_id: id,
        class: 'manual_add',
        class_label: CLASS_STYLES.manual_add.label,
        area_sqm: Math.round(area * 10) / 10,
        source: 'manual',
        edited: true,
        edited_by: 'user',
        class_reason: '用户手工新增',
        // 记下与最近格点的距离，供属性面板提示是否与种植网格矛盾
        node_distance_m: null,
        centroid_utm: [c[0], c[1]],
      },
    }
    set((s) => {
      const belowNote =
        s.minPlantAreaSqm > 0 && feat.properties.area_sqm < s.minPlantAreaSqm
          ? `（小于当前起种门槛 ${formatHa(s.minPlantAreaSqm)}，人工新增已保留）`
          : ''
      return commit(
        s,
        `新增 ${id}`,
        {
          gaps: [feat, ...s.gaps],
          manualAdded: s.manualAdded + 1,
          ...sel([id]),
          selectionNonce: s.selectionNonce + 1,
          logs: appendLog(
            s.logs,
            `人工新增 ${id}（${formatHa(feat.properties.area_sqm)} / ${feat.properties.area_sqm} m²）${belowNote}`,
          ),
        },
        [id],
      )
    })
    return id
  },

  deleteGap: (id) =>
    set((s) => {
      const feat = s.gaps.find((f) => f.properties.gap_id === id)
      if (!feat) return s
      return commit(
        s,
        `删除 ${id}`,
        {
          gaps: s.gaps.filter((f) => f.properties.gap_id !== id),
          // 留快照：重跑时要靠几何把"用户删掉的那块"从新结果里认出来
          deletedFeatures: [...s.deletedFeatures, feat],
          ...sel(s.selectedIds.filter((x) => x !== id)),
          manualDeleted: s.manualDeleted + 1,
          toast: {
            id: ++toastSeq,
            text: `已删除 ${id.split('-').pop() ?? id}（${formatHa(feat.properties.area_sqm ?? 0)}）`,
            canUndo: true,
          },
          logs: appendLog(
            s.logs,
            `删除 ${id}（原类别 ${feat.properties.class_label ?? feat.properties.class}，` +
              `${feat.properties.area_sqm} m²）`,
          ),
        },
        [id],
      )
    }),

  splitGap: (id, cutLine) => {
    let createdIds: string[] | null = null
    set((s) => {
      const idx = s.gaps.findIndex((f) => f.properties.gap_id === id)
      if (idx < 0) return {}
      const feat = s.gaps[idx]
      const pieces = splitGeometryByLine(feat.geometry, cutLine)
      if (!pieces || pieces.length < 2) {
        return {
          toast: {
            id: ++toastSeq,
            text: '未能切分：请画一条完全穿过多边形边界的折线',
            canUndo: false,
          },
        }
      }
      const existing = new Set(s.gaps.map((g) => g.properties.gap_id))
      const newFeats: GapFeature[] = []
      const newIds: string[] = []
      let seq = 1
      for (const geom of pieces) {
        let nid = `${id}-S${seq}`
        while (existing.has(nid)) {
          seq += 1
          nid = `${id}-S${seq}`
        }
        existing.add(nid)
        seq += 1
        newIds.push(nid)
        const area = Math.round(polygonAreaM2(geom) * 10) / 10
        const c = centroid(geom)
        newFeats.push({
          type: 'Feature',
          geometry: geom,
          properties: {
            ...feat.properties,
            gap_id: nid,
            area_sqm: area,
            centroid_utm: [c[0], c[1]],
            original_class: feat.properties.original_class ?? feat.properties.class,
            class_reason: '用户画线切分',
            edited: true,
            edited_by: 'user',
          },
        })
      }
      createdIds = newIds
      const nextGaps = [...s.gaps.slice(0, idx), ...newFeats, ...s.gaps.slice(idx + 1)]
      const sizes = newFeats.map((f) => formatHa(f.properties.area_sqm)).join(' / ')
      return commit(
        s,
        `切分 ${id} 为 ${newFeats.length} 块`,
        {
          gaps: nextGaps,
          deletedFeatures: [...s.deletedFeatures, feat],
          ...sel([]),
          manualEdited: s.manualEdited + 1,
          toast: {
            id: ++toastSeq,
            text: `已切分为 ${newFeats.length} 块（${sizes}）· 点选不需要的那块即可删除`,
            canUndo: true,
          },
          logs: appendLog(
            s.logs,
            `切分 ${id}（原 ${formatHa(feat.properties.area_sqm ?? 0)}）→ ${newFeats.length} 块（${sizes}）`,
          ),
        },
        [id, ...newIds],
      )
    })
    return createdIds
  },

  updateGapGeometry: (id, geom) =>
    set((s) => {
      const gaps = s.gaps.map((f) => {
        if (f.properties.gap_id !== id) return f
        const area = polygonAreaM2(geom)
        return {
          ...f,
          geometry: geom,
          properties: {
            ...f.properties,
            area_sqm: Math.round(area * 10) / 10,
            edited: true,
            edited_by: 'user',
            original_class: f.properties.original_class ?? f.properties.class,
          },
        }
      })
      const now = Date.now()
      const coalesce =
        lastGeomEdit !== null && lastGeomEdit.id === id && now - lastGeomEdit.at < 1500

      if (coalesce) {
        lastGeomEdit = { id, at: now }
        // 同一次拖拽的后续帧：只更新几何，不再压历史、不再刷日志
        // 版本号照样换：数据确实变了（导出若恰好夹在两帧之间，也要能判出"已过期"）
        const nextEst = syncEstimateAfterGapChange(s, gaps, [id])
        return {
          gaps,
          manualEdited: s.manualEdited + 1,
          estimateResult: nextEst,
          plantTreeCounts: nextEst?.raw_tree_counts ?? s.plantTreeCounts,
          editRev: ++revSeq,
        }
      }
      const patch = commit(
        s,
        `修改 ${id} 的边界`,
        {
          gaps,
          manualEdited: s.manualEdited + 1,
          logs: appendLog(s.logs, `修改 ${id} 的边界`),
        },
        [id],
      )
      // ⚠️ 必须在 commit 之后记：commit 会把合并窗口清零
      lastGeomEdit = { id, at: now }
      return patch
    }),

  setGapClass: (id, cls) =>
    set((s) => {
      const cur = s.gaps.find((f) => f.properties.gap_id === id)
      if (!cur || cur.properties.class === cls) return {}
      return commit(
        s,
        `改判 ${id} 为${CLASS_STYLES[cls].label}`,
        {
          gaps: s.gaps.map((f) =>
            f.properties.gap_id === id
              ? {
                  ...f,
                  properties: {
                    ...f.properties,
                    // ⚠️ original_class 必须在覆盖 class 之前取旧值
                    original_class: f.properties.original_class ?? f.properties.class,
                    class: cls,
                    class_label: CLASS_STYLES[cls].label,
                    class_reason: '用户手工改判',
                    edited: true,
                    edited_by: 'user',
                    reviewed: true,
                  },
                }
              : f,
          ),
          manualEdited: s.manualEdited + 1,
          logs: appendLog(s.logs, `改判 ${id} 类别为 ${CLASS_STYLES[cls].label}`),
        },
        [id],
      )
    }),

  confirmGapClass: (id) =>
    set((s) => {
      const cur = s.gaps.find((f) => f.properties.gap_id === id)
      if (!cur || cur.properties.reviewed === true) return {}
      const label = `复核确认 ${id}：保持「${CLASS_STYLES[cur.properties.class].label}」`
      return commit(
        s,
        label,
        {
          gaps: s.gaps.map((f) =>
            f.properties.gap_id === id ? { ...f, properties: { ...f.properties, reviewed: true } } : f,
          ),
          logs: appendLog(s.logs, label),
        },
        // 类别与几何都没变：不需要重算估算与放样点
        [],
      )
    }),

  applySimplifiedReviewAction: (id, action) =>
    set((s) => {
      const cur = s.gaps.find((f) => f.properties.gap_id === id)
      if (!cur) return {}
      const res = applySimplifiedReview(cur, action)
      const isClassChanged = res.nextClass !== cur.properties.class
      const actionLabel = action === 1 ? '可种' : action === 2 ? '不可种' : '不确定'
      const label = isClassChanged
        ? `简化复核 ${id}：${actionLabel}（${CLASS_STYLES[res.nextClass].label}）`
        : `简化复核确认 ${id}：${actionLabel}`
      return commit(
        s,
        label,
        {
          gaps: s.gaps.map((f) =>
            f.properties.gap_id === id
              ? {
                  ...f,
                  properties: {
                    ...f.properties,
                    original_class: isClassChanged
                      ? f.properties.original_class ?? f.properties.class
                      : f.properties.original_class,
                    class: res.nextClass,
                    class_label: CLASS_STYLES[res.nextClass].label,
                    class_reason: res.classReason ?? f.properties.class_reason,
                    edited: res.edited,
                    edited_by: res.edited ? 'user' : f.properties.edited_by,
                    reviewed: true,
                  },
                }
              : f,
          ),
          manualEdited: isClassChanged ? s.manualEdited + 1 : s.manualEdited,
          logs: appendLog(s.logs, label),
        },
        // 确认原类别时类别与几何均未变，传入 [] 直接零成本保留现有估算与种植点位
        isClassChanged ? [id] : [],
      )
    }),

  setRoi: (geom) =>
    set((s) => ({
      roi: geom,
      roiRev: s.roiRev + 1,
      logs: appendLog(
        s.logs,
        geom
          ? `已圈选 Target Block（${Math.round(polygonAreaM2(geom)).toLocaleString()} m²）—— 检测将只处理圈内`
          : '已清除 Target Block 圈选',
      ),
    })),

  addRoiPart: (geom) =>
    set((s) => {
      const roi = appendRoiPart(s.roi, geom)
      const n = roiParts(roi).length
      return {
        roi,
        logs: appendLog(
          s.logs,
          `已画检测范围 ${n}（${Math.round(polygonAreaM2(geom)).toLocaleString()} m²）` +
            (n > 1 ? `，共 ${n} 块 —— 检测只处理这些范围内` : ' —— 检测将只处理圈内'),
        ),
      }
    }),

  removeRoiPart: (index) =>
    set((s) => {
      const roi = removeRoiPart(s.roi, index)
      if (roi === s.roi) return {}
      return {
        roi,
        logs: appendLog(
          s.logs,
          roi ? `已删除检测范围 ${index + 1}` : '已删除最后一块检测范围 —— 将处理整幅影像',
        ),
      }
    }),

  addZone: (kind, geom, opts) =>
    set((s) => {
      const id = nextZoneId(s.zones, kind)
      const optAge = typeof opts === 'string' ? opts : opts?.age
      const optAs = typeof opts === 'object' && opts ? opts.as : undefined
      let zone: Zone
      if (kind === 'age') {
        zone = { id, kind, age: optAge ?? 'mature', geometry: geom }
      } else {
        zone = optAs ? { id, kind, as: optAs, geometry: geom } : { id, kind, geometry: geom }
      }
      const areaTxt = `${Math.round(polygonAreaM2(geom)).toLocaleString()} m²`
      const mode: ExcludeMode = zone.as ?? 'undeveloped'
      const msg =
        zone.kind === 'age' && zone.age
          ? `已标注「${AGE_ZONE_META[zone.age].label}」${id}（${areaTxt}）—— ${AGE_ZONE_META[zone.age].desc}`
          : `已画「${EXCLUDE_ZONE_META[mode].label}」${id}（${areaTxt}）—— ${EXCLUDE_ZONE_META[mode].desc}`
      return {
        zones: [...s.zones, zone],
        logs: appendLog(s.logs, msg),
      }
    }),

  updateZoneAge: (id, age) =>
    set((s) => {
      const target = s.zones.find((z) => z.id === id && z.kind === 'age')
      if (!target || target.age === age) return {}
      return {
        zones: s.zones.map((z) => (z.id === id ? { ...z, age } : z)),
        logs: appendLog(s.logs, `已将树龄分区 ${id} 改为「${AGE_ZONE_META[age].label}」`),
      }
    }),

  updateZoneExcludeAs: (id, mode) =>
    set((s) => {
      const target = s.zones.find((z) => z.id === id && z.kind === 'exclude')
      const nextAs: ZoneExcludeAs | undefined = mode === 'undeveloped' ? undefined : mode
      if (!target || target.as === nextAs) return {}
      return {
        zones: s.zones.map((z) => {
          if (z.id !== id) return z
          const { as: _prev, ...rest } = z
          return nextAs ? { ...rest, as: nextAs } : rest
        }),
        logs: appendLog(s.logs, `已将排除区 ${id} 改为「${EXCLUDE_ZONE_META[mode].label}」`),
      }
    }),

  removeZone: (id) =>
    set((s) => {
      const target = s.zones.find((z) => z.id === id)
      if (!target) return {}
      const label =
        target.kind === 'age'
          ? `树龄分区 ${id}`
          : `${EXCLUDE_ZONE_META[target.as ?? 'undeveloped'].short} ${id}`
      return {
        zones: s.zones.filter((z) => z.id !== id),
        logs: appendLog(s.logs, `已删除${label}`),
      }
    }),

  setZones: (zones) => set({ zones }),
  setSeedlings: (seedlings) => set({ seedlings }),
  clearSeedlings: () =>
    set((s) => ({
      seedlings: null,
      logs: appendLog(s.logs, '已清除当前区块的小苗 GPS 点位'),
    })),

  setClearance: (m) =>
    set((s) => {
      if (s.activeBlockJob) {
        saveBlockPrefs(s.activeBlockJob, {
          clearanceM: m,
          minPlantTrees: s.minPlantTrees,
          minPlantAreaSqm: s.minPlantAreaSqm,
          thresholdMode: s.thresholdMode,
          targetDensity: s.detectParams.targetDensity,
        })
      }
      const nextEst = refreshEstimateWithParams(s, { clearanceM: m })
      return {
        clearanceM: m,
        estimateResult: nextEst,
        plantTreeCounts: resolvePlantTreeCounts(s, s.gaps, { clearanceM: m, nextEstimate: nextEst }),
        logs: appendLog(s.logs, `排坑退让距离改为 ${m} m`),
      }
    }),

  setMinPlantTrees: (rawTrees) =>
    set((s) => {
      const eff = selectThresholdBasis(s)
      const density = eff.density
      const trees = Number.isFinite(rawTrees) && rawTrees >= 2 ? Math.round(rawTrees) : 1
      const areaSqm = minAreaSqmFromTrees(trees, density)
      savePlantingThreshold({ trees, areaSqm, mode: 'trees' })
      if (s.activeBlockJob) {
        saveBlockPrefs(s.activeBlockJob, {
          clearanceM: s.clearanceM,
          minPlantTrees: trees,
          minPlantAreaSqm: areaSqm,
          thresholdMode: 'trees',
          targetDensity: s.detectParams.targetDensity,
        })
      }
      const nextEst = refreshEstimateWithParams(s, {
        minPlantAreaSqm: areaSqm,
        minPlantTrees: trees,
        thresholdMode: 'trees',
      })
      return {
        minPlantTrees: trees,
        minPlantAreaSqm: areaSqm,
        thresholdMode: 'trees' as ThresholdMode,
        thresholdDensity: density,
        estimateResult: nextEst,
        plantTreeCounts: resolvePlantTreeCounts(s, s.gaps, {
          thresholdMode: 'trees',
          minPlantTrees: trees,
          minPlantAreaSqm: areaSqm,
          nextEstimate: nextEst,
        }),
        logs: appendLog(
          s.logs,
          trees <= 1
            ? '最小起种门槛设为：不限（含单株空缺）'
            : `最小起种门槛设为：≥ ${trees} 株（${formatHa(areaSqm)} / ${Math.round(areaSqm)} m²，按${thresholdBasisText(eff)} 换算）`,
        ),
      }
    }),

  setMinPlantAreaHa: (rawHa) =>
    set((s) => {
      const eff = selectThresholdBasis(s)
      const density = eff.density
      if (!Number.isFinite(rawHa) || rawHa <= 0) {
        savePlantingThreshold({ trees: 1, areaSqm: 0, mode: 'ha' })
        if (s.activeBlockJob) {
          saveBlockPrefs(s.activeBlockJob, {
            clearanceM: s.clearanceM,
            minPlantTrees: 1,
            minPlantAreaSqm: 0,
            thresholdMode: 'ha',
            targetDensity: s.detectParams.targetDensity,
          })
        }
        return {
          minPlantTrees: 1,
          minPlantAreaSqm: 0,
          thresholdMode: 'ha' as ThresholdMode,
          thresholdDensity: density,
          estimateResult: refreshEstimateWithParams(s, {
            minPlantAreaSqm: 0,
            minPlantTrees: 1,
            thresholdMode: 'ha',
          }),
          plantTreeCounts: null,
          logs: appendLog(s.logs, '最小起种门槛设为：不限（0 ha）'),
        }
      }
      const areaSqm = Math.round(rawHa * 10000 * 100) / 100
      const trees = treesFromMinAreaSqm(areaSqm, density)
      savePlantingThreshold({ trees, areaSqm, mode: 'ha' })
      if (s.activeBlockJob) {
        saveBlockPrefs(s.activeBlockJob, {
          clearanceM: s.clearanceM,
          minPlantTrees: trees,
          minPlantAreaSqm: areaSqm,
          thresholdMode: 'ha',
          targetDensity: s.detectParams.targetDensity,
        })
      }
      return {
        minPlantTrees: trees,
        minPlantAreaSqm: areaSqm,
        thresholdMode: 'ha' as ThresholdMode,
        thresholdDensity: density,
        estimateResult: refreshEstimateWithParams(s, {
          minPlantAreaSqm: areaSqm,
          minPlantTrees: trees,
          thresholdMode: 'ha',
        }),
        plantTreeCounts: null,
        logs: appendLog(
          s.logs,
          `最小起种门槛设为：≥ ${formatHa(areaSqm)}（约 ${trees} 株 / ${Math.round(areaSqm)} m²，按${thresholdBasisText(eff)} 换算）`,
        ),
      }
    }),

  setShowBelowThreshold: (show) => set({ showBelowThreshold: show }),

  setThresholdBasis: (basis) => {
    saveThresholdBasis(basis)
    set({ thresholdBasis: basis })
    get().rebaseThreshold()
  },

  rebaseThreshold: () =>
    set((s) => {
      const eff = selectThresholdBasis(s)
      if (Math.abs(eff.density - s.thresholdDensity) < 1e-9) return {}
      if (s.minPlantAreaSqm <= 0) return { thresholdDensity: eff.density }
      const r = rebasedThreshold(s, eff.density)
      savePlantingThreshold({ trees: r.trees, areaSqm: r.areaSqm, mode: s.thresholdMode })
      if (s.activeBlockJob) {
        saveBlockPrefs(s.activeBlockJob, {
          clearanceM: s.clearanceM,
          minPlantTrees: r.trees,
          minPlantAreaSqm: r.areaSqm,
          thresholdMode: s.thresholdMode,
          targetDensity: s.detectParams.targetDensity,
          allowOffRow: s.detectParams.allowOffRow,
        })
      }
      const nextEst = refreshEstimateWithParams(s, {
        minPlantAreaSqm: r.areaSqm,
        minPlantTrees: r.trees,
      })
      return {
        thresholdDensity: eff.density,
        minPlantTrees: r.trees,
        minPlantAreaSqm: r.areaSqm,
        estimateResult: nextEst,
        plantTreeCounts: resolvePlantTreeCounts(s, s.gaps, {
          minPlantTrees: r.trees,
          minPlantAreaSqm: r.areaSqm,
          nextEstimate: nextEst,
        }),
        logs: appendLog(
          s.logs,
          `起种门槛改按${thresholdBasisText(eff)} 换算：≥ ${r.trees} 株 ≈ ${Math.round(r.areaSqm)} m²`,
        ),
      }
    }),

  setResultParams: (p) => {
    set({ resultParams: p })
    if (p) get().revertDetectParamsToResult('load')
  },

  revertDetectParamsToResult: (reason = 'user') => {
    const s = get()
    const drift = detectParamDrift(s.resultParams, s.detectParams)
    if (drift.length === 0) return
    const patch: Partial<DetectParams> = { ...revertPatch(s.resultParams) }
    if (patch.chmCore !== undefined && patch.chmVeto !== undefined) {
      patch.chmPreset = matchPreset(patch.chmCore, patch.chmVeto)
    }
    s.setDetectParam(patch)
    const what = drift.map((d) => `${d.label} ${d.current} → ${d.result}`).join('；')
    s.pushLog(
      reason === 'load'
        ? `检测参数已按当前结果锁定（${what}）。要换参数请在「检测参数」里点「改参数并重新检测」`
        : `检测参数已撤回为当前结果所用的值（${what}）`,
    )
  },

  runEstimate: () => {
    const {
      gaps,
      clearanceM,
      plantingGrid,
      detectParams,
      minPlantAreaSqm,
      minPlantTrees,
      thresholdMode,
    } = get()
    set({ estimating: true })
    // 同步计算（前端原型）：1,726 个多边形、几千个候选点，实测 < 1.8 s
    const t0 = performance.now()
    const res = estimate(gaps, {
      clearance_m: clearanceM,
      planting_grid: plantingGrid ?? undefined,
      target_density: detectParams.targetDensity,
      min_plant_area_sqm: minPlantAreaSqm,
      min_plant_trees: thresholdMode === 'trees' && minPlantTrees >= 2 ? minPlantTrees : 0,
      allow_off_row: detectParams.allowOffRow,
    })
    const ms = Math.round(performance.now() - t0)
    set((s) => ({
      estimateResult: res,
      plantTreeCounts:
        s.thresholdMode === 'trees' && s.minPlantTrees >= 2
          ? (res.raw_tree_counts ?? s.plantTreeCounts)
          : null,
      estimating: false,
      logs: appendLog(
        s.logs,
        `估算完成（${ms} ms，原点=${res.origin_source}）：面积口径 ` +
          `${res.by_area.toLocaleString()} 株 / ` +
          `排坑口径 ${res.by_grid.toLocaleString()} 株，差异 ${res.divergence_pct}%`,
      ),
    }))
  },

  applyRerun: (newFeatures, mode = 'keep_manual', plantingGrid, resultParams) => {
    const s = get()
    const r = mergeManualEdits({
      prevFeatures: s.gaps,
      deletedFeatures: s.deletedFeatures,
      newFeatures,
      mode,
    })
    const outIds = new Set(r.features.map((f) => f.properties.gap_id))
    const dropped = newFeatures.filter((f) => !outIds.has(f.properties.gap_id))
    set((cur) =>
      commit(cur, '重跑合并', {
      gaps: r.features,
      // R4：新一轮结果的算法网格必须与 gaps 在**同一次 commit** 里写入，
      //     否则撤销重跑时 gaps 回到旧结果、网格却还是新的 —— 预览拿新网格
      //     排旧要素的点（探针 61 vs 51 点、最远差 7.9 m），导出又走磁盘上的新网格。
      //     省略第三参数则保持现状（其它调用方不用改）。
      ...(plantingGrid !== undefined ? { plantingGrid: plantingGrid ?? null } : {}),
      // P4 (b)：新一轮结果的参数指纹也必须随同一次 commit 切换，
      //         跨重跑撤销 / 重做时与 gaps / plantingGrid 一起准确回退。
      ...(resultParams !== undefined ? { resultParams: resultParams ?? null } : {}),
      // 合并完就换基线：删除记录换成**新基线里被合并丢掉的那些块**（2026-11-03 复审修）。
      // ⚠️ 以前直接清空 —— 同一会话第二次重跑时，第一次之前删掉的误报全部复活；
      //    而中途重启过的话，草稿恢复（applyDraft）会从基线重建删除记录，不会复活。
      //    同一份数据合并出两种结果。现在两条路径同一口径。
      deletedFeatures: dropped,
      // 草稿的基线也换成这次的算法结果：重放出来的删除 / 改判 / 补画
      // 相对它都是"修改"，关窗后还能原样恢复
      baseGaps: newFeatures,
      baseSig: baselineSig(newFeatures),
      baseSwitchedByHistory: false,
      draftRestored: null,
      ...sel([]),
      logs: appendLog(
        s.logs,
        `重跑合并（${mode === 'keep_manual' ? '保留人工' : '完全覆盖'}）：` +
          `人工新增 ${r.stats.kept_manual}` +
          (mode === 'keep_manual'
            ? ` · 重放删除 ${r.stats.replayed_deletes} · 重放改判 ${r.stats.replayed_edits}`
            : ` · 丢弃 ${r.stats.dropped_manual}`) +
          ` · 算法要素 ${r.stats.passthrough} · 合计 ${r.stats.total}`,
      ),
      }),
    )
    if (resultParams != null) {
      get().revertDetectParamsToResult('load')
    }
    for (const w of r.warnings) {
      set((cur) => ({ logs: appendLog(cur.logs, `⚠️ ${w}`) }))
    }
    return r.stats
  },

  setDetectParam: (patch) =>
    set((s) => {
      const normalizedPatch: Partial<DetectParams> = {
        ...patch,
        ...(typeof patch.workers === 'number' && Number.isFinite(patch.workers)
          ? { workers: Math.min(32, Math.max(1, Math.round(patch.workers))) }
          : {}),
        ...(patch.targetDensity !== undefined
          ? { targetDensity: clampDensity(patch.targetDensity) }
          : {}),
        ...(patch.minGapWidthM !== undefined
          ? { minGapWidthM: clampMinGapWidthM(patch.minGapWidthM) }
          : {}),
        ...(patch.minAreaSqm !== undefined
          ? { minAreaSqm: clampMinAreaSqm(patch.minAreaSqm) }
          : {}),
      }
      const next = { ...s.detectParams, ...normalizedPatch }
      saveDetectParams(next)
      const densityChanged =
        normalizedPatch.targetDensity !== undefined &&
        Math.abs(next.targetDensity - s.detectParams.targetDensity) > 1e-9
      const snapChanged =
        normalizedPatch.allowOffRow !== undefined &&
        next.allowOffRow !== s.detectParams.allowOffRow
      if (!densityChanged && !snapChanged) return { detectParams: next }

      // 密度或树行策略变了：联动起种门槛，并刷新估算与单块株数。
      // ⚠️ 门槛按「应有的换算密度」重算（2026-12-02）：按检测格网换算时改设计密度不动门槛，
      //    只有没格网 / 用户选了按设计密度时才跟着设计密度走。
      const want = thresholdDensityOf(s.thresholdBasis, s.plantingGrid, next.targetDensity).density
      let nextTrees = s.minPlantTrees
      let nextArea = s.minPlantAreaSqm
      if (Math.abs(want - s.thresholdDensity) > 1e-9 && s.minPlantAreaSqm > 0) {
        const r = rebasedThreshold(s, want)
        nextTrees = r.trees
        nextArea = r.areaSqm
        savePlantingThreshold({ trees: nextTrees, areaSqm: nextArea, mode: s.thresholdMode })
      }
      if (s.activeBlockJob) {
        saveBlockPrefs(s.activeBlockJob, {
          clearanceM: s.clearanceM,
          minPlantTrees: nextTrees,
          minPlantAreaSqm: nextArea,
          thresholdMode: s.thresholdMode,
          targetDensity: next.targetDensity,
          allowOffRow: next.allowOffRow,
        })
      }
      const nextEst = refreshEstimateWithParams(s, {
        targetDensity: next.targetDensity,
        minPlantAreaSqm: nextArea,
        allowOffRow: next.allowOffRow,
      })
      return {
        detectParams: next,
        minPlantTrees: nextTrees,
        minPlantAreaSqm: nextArea,
        thresholdDensity: want,
        estimateResult: nextEst,
        plantTreeCounts: resolvePlantTreeCounts(s, s.gaps, {
          targetDensity: next.targetDensity,
          minPlantAreaSqm: nextArea,
          allowOffRow: next.allowOffRow,
          nextEstimate: nextEst,
        }),
      }
    }),

  syncBlockPrefs: (job) =>
    set((s) => {
      const nextJob = typeof job === 'string' && job.trim() ? job.trim() : null
      if (nextJob === s.activeBlockJob) return {}
      // 离开前先保存上一个区块的参数
      if (s.activeBlockJob) {
        saveBlockPrefs(s.activeBlockJob, {
          clearanceM: s.clearanceM,
          minPlantTrees: s.minPlantTrees,
          minPlantAreaSqm: s.minPlantAreaSqm,
          thresholdMode: s.thresholdMode,
          targetDensity: s.detectParams.targetDensity,
        })
      }
      if (!nextJob) return { activeBlockJob: null }
      const saved = loadBlockPrefs(nextJob)
      if (!saved) {
        saveBlockPrefs(nextJob, {
          clearanceM: s.clearanceM,
          minPlantTrees: s.minPlantTrees,
          minPlantAreaSqm: s.minPlantAreaSqm,
          thresholdMode: s.thresholdMode,
          targetDensity: s.detectParams.targetDensity,
        })
        return { activeBlockJob: nextJob }
      }
      const nextDetect: DetectParams = {
        ...s.detectParams,
        targetDensity: clampDensity(saved.targetDensity),
        ...(typeof saved.allowOffRow === 'boolean' ? { allowOffRow: saved.allowOffRow } : {}),
      }
      saveDetectParams(nextDetect)
      // 存下来的面积是当时按某个密度换算的；按现在应有的换算密度重算一遍，锚仍是用户最后输入的那一侧
      const want = thresholdDensityOf(s.thresholdBasis, s.plantingGrid, nextDetect.targetDensity).density
      const r = rebasedThreshold(
        {
          minPlantTrees: saved.minPlantTrees,
          minPlantAreaSqm: saved.minPlantAreaSqm,
          thresholdMode: saved.thresholdMode,
        },
        want,
      )
      savePlantingThreshold({ trees: r.trees, areaSqm: r.areaSqm, mode: saved.thresholdMode })
      return {
        activeBlockJob: nextJob,
        clearanceM: saved.clearanceM,
        minPlantTrees: r.trees,
        minPlantAreaSqm: r.areaSqm,
        thresholdMode: saved.thresholdMode,
        thresholdDensity: want,
        detectParams: nextDetect,
        estimateResult: null,
        plantTreeCounts: resolvePlantTreeCounts(s, s.gaps, {
          clearanceM: saved.clearanceM,
          minPlantTrees: r.trees,
          minPlantAreaSqm: r.areaSqm,
          thresholdMode: saved.thresholdMode,
          targetDensity: nextDetect.targetDensity,
        }),
        logs: appendLog(
          s.logs,
          `已载入区块 ${nextJob} 独立参数（密度 ${nextDetect.targetDensity} 株/ha · 退让 ${saved.clearanceM} m）`,
        ),
      }
    }),

  resetDetectParams: () =>
    set((s) => {
      // workers 重新算：常量是模块加载时算的，换机器 / 换分辨率后就不准了
      const next: DetectParams = { ...DEFAULT_DETECT_PARAMS, workers: recommendWorkers() }
      saveDetectParams(next)
      savePlantingThreshold({ trees: 1, areaSqm: 0, mode: 'trees' })
      return {
        detectParams: next,
        minPlantTrees: 1,
        minPlantAreaSqm: 0,
        thresholdMode: 'trees' as ThresholdMode,
        thresholdDensity: thresholdDensityOf(s.thresholdBasis, s.plantingGrid, next.targetDensity).density,
        estimateResult: refreshEstimateWithParams(s, {
          targetDensity: next.targetDensity,
          minPlantAreaSqm: 0,
          minPlantTrees: 1,
          thresholdMode: 'trees',
        }),
        plantTreeCounts: null,
      }
    }),

  setChmPreset: (preset) =>
    set((s) => {
      const spec = CHM_PRESETS.find((p) => p.key === preset)
      if (!spec) return {}
      const next: DetectParams = {
        ...s.detectParams,
        chmAuto: false,
        chmCore: spec.core,
        chmVeto: spec.veto,
        chmPreset: preset,
      }
      saveDetectParams(next)
      return { detectParams: next }
    }),

  applySettingsDraft: (draft) => {
    const s = get()
    const dp = draft.detectParams
    const normalizedDetect: DetectParams = {
      ...dp,
      workers:
        typeof dp.workers === 'number' && Number.isFinite(dp.workers)
          ? Math.min(32, Math.max(1, Math.round(dp.workers)))
          : s.detectParams.workers,
      chmAuto: dp.chmAuto !== false,
      targetDensity: clampDensity(dp.targetDensity),
      minGapWidthM: clampMinGapWidthM(dp.minGapWidthM),
      minAreaSqm: clampMinAreaSqm(dp.minAreaSqm),
      chmPreset: matchPreset(dp.chmCore, dp.chmVeto),
    }
    const eff = thresholdDensityOf(
      draft.thresholdBasis,
      s.plantingGrid,
      normalizedDetect.targetDensity,
    )
    const nextMode: ThresholdMode = draft.thresholdMode === 'ha' ? 'ha' : 'trees'
    let nextTrees = 1
    let nextArea = 0
    if (draft.minPlantAreaSqm > 0) {
      if (nextMode === 'ha') {
        nextArea = Math.round(draft.minPlantAreaSqm * 100) / 100
        nextTrees = treesFromMinAreaSqm(nextArea, eff.density)
      } else {
        nextTrees =
          Number.isFinite(draft.minPlantTrees) && draft.minPlantTrees >= 2
            ? Math.round(draft.minPlantTrees)
            : 1
        nextArea = minAreaSqmFromTrees(nextTrees, eff.density)
      }
    }
    const nextClearance =
      Number.isFinite(draft.clearanceM) && draft.clearanceM > 0 ? draft.clearanceM : s.clearanceM

    const currentSnap: SettingsDraft = {
      detectParams: s.detectParams,
      clearanceM: s.clearanceM,
      minPlantTrees: s.minPlantTrees,
      minPlantAreaSqm: s.minPlantAreaSqm,
      thresholdMode: s.thresholdMode,
      thresholdBasis: s.thresholdBasis,
    }
    const nextSnap: SettingsDraft = {
      detectParams: normalizedDetect,
      clearanceM: nextClearance,
      minPlantTrees: nextTrees,
      minPlantAreaSqm: nextArea,
      thresholdMode: nextMode,
      thresholdBasis: draft.thresholdBasis,
    }
    const changes = diffSettings(currentSnap, nextSnap, s.plantingGrid)
    if (changes.length === 0) return []

    saveDetectParams(normalizedDetect)
    saveThresholdBasis(draft.thresholdBasis)
    savePlantingThreshold({ trees: nextTrees, areaSqm: nextArea, mode: nextMode })
    if (s.activeBlockJob) {
      saveBlockPrefs(s.activeBlockJob, {
        clearanceM: nextClearance,
        minPlantTrees: nextTrees,
        minPlantAreaSqm: nextArea,
        thresholdMode: nextMode,
        targetDensity: normalizedDetect.targetDensity,
        allowOffRow: normalizedDetect.allowOffRow,
      })
    }

    const needEstimateRefresh =
      Math.abs(normalizedDetect.targetDensity - s.detectParams.targetDensity) > 1e-9 ||
      normalizedDetect.allowOffRow !== s.detectParams.allowOffRow ||
      Math.abs(nextClearance - s.clearanceM) > 1e-9 ||
      Math.abs(nextArea - s.minPlantAreaSqm) > 1e-9 ||
      nextTrees !== s.minPlantTrees ||
      Math.abs(eff.density - s.thresholdDensity) > 1e-9

    const nextEst = needEstimateRefresh
      ? refreshEstimateWithParams(s, {
          clearanceM: nextClearance,
          targetDensity: normalizedDetect.targetDensity,
          allowOffRow: normalizedDetect.allowOffRow,
          minPlantAreaSqm: nextArea,
          minPlantTrees: nextTrees,
          thresholdMode: nextMode,
        })
      : s.estimateResult

    const nextCounts = needEstimateRefresh
      ? resolvePlantTreeCounts(s, s.gaps, {
          clearanceM: nextClearance,
          targetDensity: normalizedDetect.targetDensity,
          allowOffRow: normalizedDetect.allowOffRow,
          minPlantAreaSqm: nextArea,
          minPlantTrees: nextTrees,
          thresholdMode: nextMode,
          nextEstimate: nextEst,
        })
      : s.plantTreeCounts

    set({
      detectParams: normalizedDetect,
      clearanceM: nextClearance,
      minPlantTrees: nextTrees,
      minPlantAreaSqm: nextArea,
      thresholdMode: nextMode,
      thresholdBasis: draft.thresholdBasis,
      thresholdDensity: eff.density,
      estimateResult: nextEst,
      plantTreeCounts: nextCounts,
      logs: appendLog(s.logs, formatDraftChangeLog(changes)),
    })
    return changes
  },

  detectBegin: () =>
    set({
      detect: {
        ...IDLE_DETECT,
        running: true,
        stage: 'starting',
        startedAt: Date.now(),
      },
    }),

  detectProgress: (p) =>
    set((s) => ({
      detect: {
        ...s.detect,
        running: true,
        stage: p.stage ?? s.detect.stage,
        // ⚠️ 用 ?? 而不是 ||：done=0 是合法值（第一块还没完成）
        done: p.done ?? s.detect.done,
        total: p.total ?? s.detect.total,
        ratio: p.ratio ?? s.detect.ratio,
        elapsedS: p.elapsed_s ?? s.detect.elapsedS,
        // 显式传入 eta_s: null 时必须清空旧 ETA（不能用 ?? 保留上一步的 0 秒）
        etaS: 'eta_s' in p ? (p.eta_s ?? null) : s.detect.etaS,
        gapsFound: p.gaps_found ?? s.detect.gapsFound,
        gapAreaSqm: p.gap_area_sqm ?? s.detect.gapAreaSqm,
        message: 'message' in p ? (p.message || null) : s.detect.message,
      },
    })),

  detectFinish: (r) =>
    set((s) => ({
      detect: { ...s.detect, running: false, stage: r.ok ? 'done' : 'failed', finished: r },
    })),

  detectReset: () => set({ detect: { ...IDLE_DETECT } }),

  setOutputDir: (dir) =>
    set(() => {
      saveOutputDir(dir)
      return { outputDir: dir }
    }),

  pushLog: (msg) => set((s) => ({ logs: appendLog(s.logs, msg) })),
}))

/**
 * 起种门槛换算密度的守门订阅（2026-12-02）。
 *
 * 格网会从好几条路径换掉：载入结果（setGaps）、重跑合并（applyRerun）、撤销 / 重做跨过重跑……
 * 逐个 action 里补重算容易漏，于是统一在这里看：格网 / 依据 / 设计密度任一变了，
 * 且应有的换算密度和 `thresholdDensity` 对不上，就调 `rebaseThreshold` 重算一次。
 * `rebaseThreshold` 自己写回 `thresholdDensity`，第二次进来就一致了，不会循环。
 */
useAppStore.subscribe((s, prev) => {
  if (
    s.plantingGrid === prev.plantingGrid &&
    s.thresholdBasis === prev.thresholdBasis &&
    s.detectParams.targetDensity === prev.detectParams.targetDensity
  ) {
    return
  }
  const want = selectThresholdBasis(s).density
  if (Math.abs(want - s.thresholdDensity) > 1e-9) s.rebaseThreshold()
})

function appendLog(logs: string[], msg: string): string[] {
  const stamp = new Date().toLocaleTimeString('zh-CN', { hour12: false })
  const next = [...logs, `[${stamp}] ${msg}`]
  return next.length > MAX_LOGS ? next.slice(next.length - MAX_LOGS) : next
}

/** 当前可见（地图上会渲染）的要素 */
export function selectVisibleGaps(
  s: Pick<AppState, 'gaps' | 'visibleClasses'> & {
    minPlantAreaSqm?: number
    minPlantTrees?: number
    thresholdMode?: ThresholdMode
    plantTreeCounts?: Record<string, number> | null
    showBelowThreshold?: boolean
    validationMode?: boolean
  },
): GapFeature[] {
  // 验证集模式下全量显示所有空地（豁免最小起种门槛与左栏类别隐藏，避免"右侧有块、地图上隐身"）
  if (s.validationMode) return s.gaps
  const minArea = s.minPlantAreaSqm ?? 0
  const showBelow = s.showBelowThreshold ?? false
  const treeFilter =
    s.thresholdMode === 'trees' && (s.minPlantTrees ?? 0) >= 2
      ? { minTrees: s.minPlantTrees ?? 0, countsByGapId: s.plantTreeCounts }
      : null
  return s.gaps.filter((f) => {
    if (!s.visibleClasses[f.properties.class]) return false
    if (!showBelow && minArea > 0 && isBelowPlantThreshold(f, minArea, treeFilter)) return false
    return true
  })
}

export { GROUP_META }
