/**
 * 「参数改了，但结果还是旧参数算的」—— 检测参数漂移（2026-12-02）。
 *
 * 结果文件（`*-gaps.geojson`）顶层 `params` 记着这份结果**实际**用的检测参数；
 * 界面上的检测参数随时能改、改了立刻存。两者不一致时，地图上的结果并不代表界面上的参数。
 *
 * 为什么不在检测后锁死参数、也不强制立即重跑：
 *   - 参数窗同时也是「任务中心按此参数加入队列」的入口 —— 锁死就没法给下一个任务备参数；
 *   - 整幅检测要几分钟，用户常常要连改几项再跑一次，每改一项就重跑太重；
 *   - 冻结基线 / 验证集样本按结果编号抽取（AGENTS.md 第 2 条），强制重跑会让样本失效。
 * 所以做成「看得见 + 一键撤回 + 一键重跑」：参数窗逐项标「本次结果用的值」，
 * 关窗时有漂移就问一次，状态栏常驻提醒，导出窗再提醒一次（README 写的是结果文件里的实际参数）。
 */

/** 结果文件里与界面参数一一对应的那几项（缺的项 = 旧结果没记，不参与比较） */
export interface ResultParams {
  method?: string
  chmAuto?: boolean
  chmCore?: number
  chmVeto?: number
  minGapWidthM?: number
  minAreaSqm?: number
  targetDensity?: number
  allowOffRow?: boolean
  forestMode?: 'exclude' | 'include'
  treeSafetyRadiusM?: number
}

/** 参与比较的界面参数（`DetectParams` 的子集，避免反向依赖 store） */
export interface DriftInput {
  chmAuto?: boolean
  chmCore: number
  chmVeto: number
  minGapWidthM: number
  minAreaSqm: number
  targetDensity: number
  allowOffRow: boolean
  forestMode?: 'exclude' | 'include'
  treeSafetyRadiusM?: number
}

export type DriftKey =
  | 'chm'
  | 'minGapWidthM'
  | 'minAreaSqm'
  | 'targetDensity'
  | 'allowOffRow'
  | 'forestMode'
  | 'treeSafetyRadiusM'

export interface ParamDrift {
  key: DriftKey
  label: string
  /** 结果文件里的值（已格式化） */
  result: string
  /** 界面当前值（已格式化） */
  current: string
  /**
   * `rerun`：只影响检测，重新检测才生效；
   * `partial`：两边都用 —— 口径那一半已即时生效，检测那一半要重跑
   */
  effect: 'rerun' | 'partial'
}

function num(v: unknown): number | undefined {
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined
}

/** 从 `/gaps` 原始结果的 `params` 取出可比较的几项；拿不到任何一项就返回 `null` */
export function parseResultParams(raw: unknown): ResultParams | null {
  if (!raw || typeof raw !== 'object') return null
  const p = raw as Record<string, unknown>
  const out: ResultParams = {}
  const method = typeof p.method === 'string' ? p.method.trim().toLowerCase() : ''
  const isYolo = method === 'yolo26'
  if (!isYolo) {
    if (typeof p.elevation_auto_chm === 'boolean') out.chmAuto = p.elevation_auto_chm
    const core = num(p.elevation_core_chm)
    const veto = num(p.elevation_veto_chm)
    const width = num(p.min_gap_width_m)
    if (core !== undefined) out.chmCore = core
    if (veto !== undefined) out.chmVeto = veto
    if (width !== undefined) out.minGapWidthM = width
  }
  const area = num(p.min_area_sqm)
  const density = num(p.target_density_per_ha)
  const sr = num(p.tree_safety_radius_m)
  if (area !== undefined) out.minAreaSqm = area
  if (density !== undefined) out.targetDensity = density
  if (typeof p.allow_off_row === 'boolean') out.allowOffRow = p.allow_off_row
  if (p.forest_mode === 'exclude' || p.forest_mode === 'include') out.forestMode = p.forest_mode
  if (sr !== undefined && sr >= 0) out.treeSafetyRadiusM = sr
  if (Object.keys(out).length === 0) return null
  if (method) out.method = method
  return out
}

const near = (a: number, b: number, tol: number): boolean => Math.abs(a - b) <= tol

/**
 * 逐项比较结果参数与界面参数，返回不一致的项（顺序固定，便于展示与测试）。
 *
 * 容差取界面步进的一半：CHM / 断颈宽度步进 0.1 m → 0.05；面积步进 5 m² → 0.5（足够宽，
 * 不会因浮点误差误报）；密度精确到 0.1 株/ha → 0.05。
 */
export function detectParamDrift(result: ResultParams | null, cur: DriftInput): ParamDrift[] {
  if (!result) return []
  const out: ParamDrift[] = []
  const curAuto = cur.chmAuto ?? false
  const fmtChmVal = (core: number, veto: number) => `${core.toFixed(1)} / ${veto.toFixed(1)} m`
  if (result.chmAuto === true) {
    if (!curAuto) {
      out.push({
        key: 'chm',
        label: 'CHM 高度阈值',
        result: '自动混龄适配',
        current: `手动 ${fmtChmVal(cur.chmCore, cur.chmVeto)}`,
        effect: 'rerun',
      })
    }
  } else if (result.chmCore !== undefined && result.chmVeto !== undefined) {
    if (curAuto) {
      out.push({
        key: 'chm',
        label: 'CHM 高度阈值',
        result: `手动 ${fmtChmVal(result.chmCore, result.chmVeto)}`,
        current: '自动混龄适配',
        effect: 'rerun',
      })
    } else if (!near(result.chmCore, cur.chmCore, 0.05) || !near(result.chmVeto, cur.chmVeto, 0.05)) {
      out.push({
        key: 'chm',
        label: 'CHM 高度阈值',
        result: fmtChmVal(result.chmCore, result.chmVeto),
        current: fmtChmVal(cur.chmCore, cur.chmVeto),
        effect: 'rerun',
      })
    }
  }
  if (result.minGapWidthM !== undefined && !near(result.minGapWidthM, cur.minGapWidthM, 0.05)) {
    out.push({
      key: 'minGapWidthM',
      label: '细缝断颈宽度',
      result: `${result.minGapWidthM.toFixed(1)} m`,
      current: `${cur.minGapWidthM.toFixed(1)} m`,
      effect: 'rerun',
    })
  }
  if (result.minAreaSqm !== undefined && !near(result.minAreaSqm, cur.minAreaSqm, 0.5)) {
    out.push({
      key: 'minAreaSqm',
      label: '底层去噪最小面积',
      result: `${Math.round(result.minAreaSqm)} m²`,
      current: `${Math.round(cur.minAreaSqm)} m²`,
      effect: 'rerun',
    })
  }
  if (result.targetDensity !== undefined && !near(result.targetDensity, cur.targetDensity, 0.05)) {
    out.push({
      key: 'targetDensity',
      label: '目标密度',
      result: `${result.targetDensity} 株/ha`,
      current: `${cur.targetDensity} 株/ha`,
      effect: 'partial',
    })
  }
  if (result.allowOffRow !== undefined && result.allowOffRow !== cur.allowOffRow) {
    const fmt = (v: boolean): string => (v ? '允许离行' : '严格对行')
    out.push({
      key: 'allowOffRow',
      label: '放样策略',
      result: fmt(result.allowOffRow),
      current: fmt(cur.allowOffRow),
      effect: 'partial',
    })
  }
  const curForest = cur.forestMode ?? 'exclude'
  if (result.forestMode !== undefined && result.forestMode !== curForest) {
    const fmtF = (v: 'exclude' | 'include'): string => (v === 'include' ? '森林计入种植' : '剔除野生森林')
    out.push({
      key: 'forestMode',
      label: '野生森林处理',
      result: fmtF(result.forestMode),
      current: fmtF(curForest),
      effect: 'rerun',
    })
  }
  const curRadius = cur.treeSafetyRadiusM ?? 0
  if (result.treeSafetyRadiusM !== undefined && !near(result.treeSafetyRadiusM, curRadius, 0.05)) {
    const fmtR = (v: number): string => (v <= 0 ? '自动 (0.52×株距)' : `${v.toFixed(1)} m`)
    out.push({
      key: 'treeSafetyRadiusM',
      label: '树位安全半径',
      result: fmtR(result.treeSafetyRadiusM),
      current: fmtR(curRadius),
      effect: 'rerun',
    })
  }
  return out
}

/** 漂移项的稳定签名（参数窗用它判断「这次打开窗口后有没有改动」） */
export function driftSignature(drift: ParamDrift[]): string {
  return drift.map((d) => `${d.key}=${d.current}`).join('|')
}

/**
 * 「撤回改动」：把界面检测参数改回结果文件里的值。只回填结果里记了的项。
 * 返回的是 `setDetectParam` 的补丁（CHM 档位由调用方按 core/veto 重新匹配）。
 */
export function revertPatch(result: ResultParams | null): Partial<DriftInput> {
  if (!result) return {}
  const patch: Partial<DriftInput> = {}
  if (result.chmAuto !== undefined) {
    patch.chmAuto = result.chmAuto
  } else if (result.chmCore !== undefined && result.chmVeto !== undefined) {
    // 历史结果未写 elevation_auto_chm，均由固定阈值算出
    patch.chmAuto = false
  }
  if (result.chmCore !== undefined && result.chmVeto !== undefined) {
    patch.chmCore = result.chmCore
    patch.chmVeto = result.chmVeto
  }
  if (result.minGapWidthM !== undefined) patch.minGapWidthM = result.minGapWidthM
  if (result.minAreaSqm !== undefined) patch.minAreaSqm = result.minAreaSqm
  if (result.targetDensity !== undefined) patch.targetDensity = result.targetDensity
  if (result.allowOffRow !== undefined) patch.allowOffRow = result.allowOffRow
  if (result.forestMode !== undefined) patch.forestMode = result.forestMode
  if (result.treeSafetyRadiusM !== undefined) patch.treeSafetyRadiusM = result.treeSafetyRadiusM
  return patch
}
