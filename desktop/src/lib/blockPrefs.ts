/**
 * 按「区块 / 园区（job）」隔离保存业务参数（密度、最小起种门槛、排坑退让）。
 *
 * 为什么需要：
 *   不同油棕园区块的种植密度（136 vs 150 vs 160 株/ha）、最小起种门槛和退让距离
 *   可能完全不同。此前这些参数存在全局 localStorage，通过 BlockSwitcher 切换区块时
 *   会相互污染。现在以 `job` 为键分别存储，切换区块时自动切回该区块上次的配置。
 */

export const BLOCK_PREFS_KEY = 'fgd.blockPrefs.v1'
const MAX_BLOCKS = 50

export interface BlockPrefs {
  clearanceM: number
  minPlantTrees: number
  minPlantAreaSqm: number
  thresholdMode: 'trees' | 'ha'
  targetDensity: number
  allowOffRow?: boolean
  updatedAt?: number
}

type PrefsMap = Record<string, BlockPrefs>

function readMap(): PrefsMap {
  if (typeof localStorage === 'undefined') return {}
  try {
    const raw = localStorage.getItem(BLOCK_PREFS_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as unknown
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    return parsed as PrefsMap
  } catch {
    return {}
  }
}

function writeMap(map: PrefsMap): void {
  if (typeof localStorage === 'undefined') return
  try {
    const keys = Object.keys(map)
    if (keys.length > MAX_BLOCKS) {
      keys.sort((a, b) => (map[a]?.updatedAt ?? 0) - (map[b]?.updatedAt ?? 0))
      for (const k of keys.slice(0, keys.length - MAX_BLOCKS)) {
        delete map[k]
      }
    }
    localStorage.setItem(BLOCK_PREFS_KEY, JSON.stringify(map))
  } catch {
    /* 隐私模式或配额满：静默忽略，仅当前会话有效 */
  }
}

function normJob(job: string | null | undefined): string {
  return typeof job === 'string' ? job.trim().toLowerCase() : ''
}

export function loadBlockPrefs(job: string | null | undefined): BlockPrefs | null {
  const key = normJob(job)
  if (!key) return null
  const rec = readMap()[key]
  if (!rec || typeof rec !== 'object') return null
  if (
    !Number.isFinite(rec.clearanceM) ||
    !Number.isFinite(rec.minPlantTrees) ||
    !Number.isFinite(rec.minPlantAreaSqm) ||
    !Number.isFinite(rec.targetDensity)
  ) {
    return null
  }
  return {
    clearanceM: rec.clearanceM,
    minPlantTrees: Math.max(1, Math.round(rec.minPlantTrees)),
    minPlantAreaSqm: Math.max(0, rec.minPlantAreaSqm),
    thresholdMode: rec.thresholdMode === 'ha' ? 'ha' : 'trees',
    targetDensity: Math.max(50, Math.min(300, Math.round(rec.targetDensity))),
    ...(typeof rec.allowOffRow === 'boolean' ? { allowOffRow: rec.allowOffRow } : {}),
    updatedAt: rec.updatedAt,
  }
}

export function saveBlockPrefs(job: string | null | undefined, prefs: BlockPrefs): void {
  const key = normJob(job)
  if (!key) return
  const map = readMap()
  map[key] = {
    clearanceM: prefs.clearanceM,
    minPlantTrees: Math.max(1, Math.round(prefs.minPlantTrees)),
    minPlantAreaSqm: Math.max(0, prefs.minPlantAreaSqm),
    thresholdMode: prefs.thresholdMode === 'ha' ? 'ha' : 'trees',
    targetDensity: Math.max(50, Math.min(300, Math.round(prefs.targetDensity))),
    ...(typeof prefs.allowOffRow === 'boolean' ? { allowOffRow: prefs.allowOffRow } : {}),
    updatedAt: Date.now(),
  }
  writeMap(map)
}

export function clearBlockPrefs(job?: string | null): void {
  if (typeof localStorage === 'undefined') return
  try {
    if (!job) {
      localStorage.removeItem(BLOCK_PREFS_KEY)
      return
    }
    const key = normJob(job)
    if (!key) return
    const map = readMap()
    if (key in map) {
      delete map[key]
      writeMap(map)
    }
  } catch {
    /* 忽略 */
  }
}
