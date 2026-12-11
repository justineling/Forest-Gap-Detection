/**
 * 后端客户端。
 *
 * 按 `docs/01-需求与架构/桌面端交互需求与实现映射.md` §0.2 的裁定：
 * **算法主链路走 stdio NDJSON sidecar，只有瓦片走 HTTP**。
 * 因此本文件只封装「瓦片 + 元数据 + 结果读取 + 估算/导出」这几个
 * 必须走 HTTP 的端点；真正的检测（`detect`）在 Tauri 里由 Rust 通过
 * `scripts/sidecar.py` 的 NDJSON 契约调用，不走 HTTP。
 */
import type { OverviewPlan } from '../lib/overview'
import type { SeedlingFeatureCollection } from '../lib/seedlingKml'
import { parseResultParams } from '../lib/paramDrift'
import type {
  DetectParams,
  GapCollection,
  GapGeometry,
  PreflightResult,
  RasterMeta,
  ZoneFeatureCollection,
} from '../types'

/**
 * 本地瓦片/辅助服务地址。
 *
 * ⚠️ **不要硬编码 8765**：8765 被别的程序占住时，Rust 外壳会自动往后挪
 * （8766/8767…，见 `lib.rs` 的 `pick_backend_port`），真实端口由 `backend_url`
 * 命令给出。这里在首次请求前取一次并缓存，之后所有请求都跟随它。
 */
const DEFAULT_PORT = 8765
let backendPort = DEFAULT_PORT
let portReady: Promise<void> | null = null

/**
 * 会话令牌（执行单 13.2 · P0-2）：瓦片服务对每个请求校验 `X-FGD-Token`，不符 401。
 * 桌面端由 Rust 外壳每次启动生成，经 `backend_token` 命令取得；浏览器开发模式读
 * `VITE_FGD_TOKEN`（单独启动 tile_server.py 时它会打印一个）。
 * ⚠️ 令牌只放请求头，**不要**拼进 URL —— URL 会进访问日志与诊断包。
 */
export const TOKEN_HEADER = 'X-FGD-Token'
let backendTokenValue: string =
  (import.meta as unknown as { env?: Record<string, string | undefined> }).env?.VITE_FGD_TOKEN ?? ''

async function ensurePort(): Promise<void> {
  if (portReady) return portReady
  portReady = (async () => {
    try {
      const { invoke } = await import('@tauri-apps/api/core')
      const url = await invoke<string>('backend_url')
      const m = /:(\d+)\s*$/.exec(url)
      if (m) backendPort = Number(m[1])
      backendTokenValue = await invoke<string>('backend_token')
    } catch {
      // 浏览器 / 单测环境没有 Tauri：保持默认端口与 VITE_FGD_TOKEN（测试里 stub 了 fetch）
    }
  })()
  return portReady
}

/** 当前会话令牌（MapLibre 的 transformRequest 在每个瓦片请求时读它） */
export function backendToken(): string {
  return backendTokenValue
}

/** 仅供测试：指定令牌 */
export function setBackendToken(token: string): void {
  backendTokenValue = token
}

/** 访问瓦片服务要带的请求头 */
export function backendHeaders(extra: Record<string, string> = {}): Record<string, string> {
  return backendTokenValue ? { ...extra, [TOKEN_HEADER]: backendTokenValue } : { ...extra }
}

/**
 * MapLibre 的 `transformRequest`：只给发往本机瓦片服务的请求加令牌头，
 * 其它地址（理论上没有，底图是离线空白）原样放行，避免把令牌发给别人。
 */
export function mapTransformRequest(url: string): { url: string; headers?: Record<string, string> } {
  if (url.startsWith(backendBase() + '/')) return { url, headers: backendHeaders() }
  return { url }
}

/**
 * 导出前把用户选的目录登记给瓦片服务（执行单 13.2 第 5 层：导出目录必须在允许根内）。
 * 只有 Rust 外壳持有登记用的管理令牌，所以这里走 Tauri 命令；浏览器环境没有外壳，忽略。
 */
async function allowExportDir(dir: string | undefined): Promise<void> {
  if (!dir) return
  try {
    const { invoke } = await import('@tauri-apps/api/core')
    await invoke('allow_export_dir', { path: dir })
  } catch {
    // 浏览器 / 单测：没有外壳。目录不在允许根内时，服务会返回 403 并说明原因
  }
}

/** 当前后端地址（端口可能不是 8765 —— 8765 被占时外壳会自动换） */
export function backendBase(): string {
  return `http://127.0.0.1:${backendPort}`
}

/** 仅供测试 / 排障：强制指定端口（让 `ensurePort` 立即返回） */
export function setBackendPort(port: number): void {
  backendPort = port
  portReady = Promise.resolve()
}

/** MapLibre 的 raster 图层地址模板（端口动态；优先采用 /meta 返回的带代际号 tile_url + 指纹防浏览器旧瓦片串图） */
export function tileUrlTemplate(tileUrlPath?: string | null, tileVersion?: string | null): string {
  const rel = tileUrlPath && tileUrlPath.startsWith('/') ? tileUrlPath : '/tiles/{z}/{x}/{y}.png'
  const sep = rel.includes('?') ? '&' : '?'
  const qs = tileVersion ? `${sep}v=${encodeURIComponent(tileVersion)}` : ''
  return `${backendBase()}${rel}${qs}`
}

async function getJson<T>(path: string, timeoutMs = 8000): Promise<T> {
  await ensurePort()
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), timeoutMs)
  try {
    const res = await fetch(`${backendBase()}${path}`, { signal: ctrl.signal, headers: backendHeaders() })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return (await res.json()) as T
  } finally {
    clearTimeout(timer)
  }
}

async function postJson<T>(path: string, body: unknown, timeoutMs = 120000): Promise<T> {
  await ensurePort()
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), timeoutMs)
  try {
    const res = await fetch(`${backendBase()}${path}`, {
      method: 'POST',
      headers: backendHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
      signal: ctrl.signal,
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    return (await res.json()) as T
  } finally {
    clearTimeout(timer)
  }
}

export interface BackendStatus {
  online: boolean
  meta?: RasterMeta
  error?: string
  /** `/meta` 应答来自别的程序（端口被占用），不是本应用的瓦片服务 */
  foreign?: boolean
}

/** 本应用瓦片服务的身份标记，与 `scripts/tile_server.py` 的 `meta["app"]` 一致 */
export const TILE_APP_ID = 'fgd-tile-server'

/** 探测后端是否在线（并顺手取回影像元数据） */
export async function probeBackend(): Promise<BackendStatus> {
  try {
    const meta = await getJson<RasterMeta>('/meta')
    // ⚠️ 只判 `ok` 是不够的：8765 上可能是**别人的程序**，对方也可能返回 ok:true。
    //    身份不认识就不算就绪，否则前端会把别人的页面/数据当成自己的。
    if (meta?.app !== undefined) {
      if (meta.app !== TILE_APP_ID) {
        return {
          online: false,
          foreign: true,
          error: `端口被其它程序占用（应答方 app=${meta.app}）`,
        }
      }
      return meta.ok ? { online: true, meta } : { online: false, error: '后端返回 ok=false' }
    }
    // 兼容本次改动之前构建的后端（没有 app 字段）：靠 source + tile_url 认亲，
    // 否则用户升级外壳后，自己上一版残留的服务进程会被误判成"外人"。
    if (!meta?.ok) return { online: false, error: '后端返回 ok=false' }
    if (typeof meta.source === 'string' && !!meta.tile_url) return { online: true, meta }
    return { online: false, error: '后端应答缺少必要字段' }
  } catch (e) {
    return { online: false, error: e instanceof Error ? e.message : String(e) }
  }
}

/** `/gaps` 的原始结构（算法输出的正式 schema 是 `blocks[].gaps`，不是扁平 features） */
interface RawResult {
  type?: string
  features?: GapCollection['features']
  blocks?: Array<{ block_id?: string; block_name?: string; gaps?: GapCollection['features'] }>
  /** 算法输出的格式版本（`process_image.SCHEMA_VERSION`）。0.4 起 to_dict 精度 8 dp */
  schema_version?: string
  planting_grid?: GapCollection['planting_grid']
  /** 本次结果实际用的检测参数（`process_image` 写入；只取界面能对应上的几项） */
  params?: Record<string, unknown>
  summary?: Record<string, unknown>
  /** 后端读不到结果文件时给的人类说明（`features` 为空时才有意义） */
  error?: string
  /** 「结果按旧输入算的」提示（后端比对 inputs_snapshot 得出） */
  stale_warnings?: string[]
}

/**
 * 把算法输出规整成前端的扁平 `FeatureCollection`。
 *
 * ⚠️ **这是踩过的坑**：`output/*.geojson` 的正式结构是
 * `{ blocks: [{ block_id, gaps: [...] }], planting_grid, summary }`，
 * **没有顶层 `features`**。若直接 `fc.features ?? []` 会拿到空数组 ——
 * 界面看起来"后端连上了、地图也有影像"，但一个多边形都不显示，
 * 也不会报错。内置样例 `public/sample-gaps.geojson` 是扁平结构，
 * 所以离线演示时反而正常，更容易掩盖这个 bug。
 *
 * ⚠️ **第二个坑（本函数存在的第二个理由）**：`/gaps` 读不到文件时返回的是
 * `{features: [], error: "未找到检测结果文件…"}`。如果这里只取 features，
 * "没找到文件"就退化成了"检测结果是 0 块" —— 用户看到"没有空地"，
 * 完全不知道检测其实成功了、只是文件在别处。所以 `error` 必须原样透传。
 */
/** 当前程序期望的结果文件格式版本（与 `scripts/process_image.SCHEMA_VERSION` 对齐） */
export const EXPECTED_SCHEMA = '0.4'

export function normalizeCollection(raw: RawResult | null | undefined): GapCollection {
  const grid = raw?.planting_grid
  const error = typeof raw?.error === 'string' && raw.error ? raw.error : undefined
  // 过期提示也要原样带出去 —— 它和 error 一样属于"数字可能不对"的信号，
  // 丢了用户就完全看不到（这正是 error 曾经被丢掉的同一类问题）
  const staleList: string[] =
    Array.isArray(raw?.stale_warnings) && raw.stale_warnings.length > 0
      ? [...(raw.stale_warnings as string[])]
      : []

  // ⚠️ 格式版本不匹配：**警告但不崩溃**（2026-10-29）
  //
  // 为什么需要：`SCHEMA_VERSION` 从 0.3 升到 0.4 时，`GridModel.to_dict()` 的精度
  // 从 4 dp 变成 8 dp —— 旧文件里的 `planting_grid` 带 0.306 m 的格点偏差。
  // 若程序静默读旧文件，界面上的"到格点距离 / 株位判定"全部偏 0.3 m 而不报错。
  // 走 `stale_warnings` 这条已有通道：它会显示在界面上（与"结果过期"同一类提示），
  // 但不会阻断用户 —— 旧文件仍可看，只是数字不能当准。
  const ver = typeof raw?.schema_version === 'string' ? raw.schema_version : null
  if (ver && ver !== EXPECTED_SCHEMA) {
    staleList.push(
      `结果文件格式版本是 ${ver}，当前程序期望 ${EXPECTED_SCHEMA} —— ` +
        '格点精度可能不同，株位判定与面积请以重跑结果为准',
    )
  }
  const stale = staleList.length > 0 ? staleList : undefined
  // 结果实际用的检测参数：和 error / stale_warnings 一样必须透传，否则「改了参数没重跑」看不出来
  const resultParams = parseResultParams(raw?.params) ?? undefined
  if (raw?.features?.length) {
    return {
      type: 'FeatureCollection', features: raw.features, planting_grid: grid, error,
      stale_warnings: stale, result_params: resultParams,
    }
  }
  const features: GapCollection['features'] = []
  for (const b of raw?.blocks ?? []) {
    for (const g of b.gaps ?? []) features.push(g)
  }
  return {
    type: 'FeatureCollection', features, planting_grid: grid, error,
    stale_warnings: stale, result_params: resultParams,
  }
}

/** 读取最近一次检测结果（真实数据，来自 output/*.geojson） */
export async function fetchGaps(): Promise<GapCollection> {
  return normalizeCollection(await getJson<RawResult>('/gaps', 30000))
}

/**
 * 补种点位（**Python/UTM 权威结算**，不是前端自算）。
 *
 * 为什么不用前端 `lib/estimate.ts` 的结果直接放样：前端用局部等距圆柱近似，
 * 0.5 m 档实测与 Python 完全一致（3,691 vs 3,691），但 1.0/2.0 m 档差
 * 0.6~0.9%（GEOS `buffer(-d)` 与逐点距离的数值精度）。**对外交付用这个**，
 * 前端自算只用于拖动时的即时反馈。
 */
export interface PlantingPointsResult {
  type: 'FeatureCollection'
  features: Array<{
    type: 'Feature'
    geometry: { type: 'Point'; coordinates: [number, number] }
    properties: {
      point_id: string
      gap_id: string
      class: string
      source: string
      utm_x: number
      utm_y: number
      clearance_m: number
    }
  }>
  meta?: {
    total: number
    by_class: Record<string, number>
    by_source: Record<string, number>
    clearance_m: number
    min_area_sqm?: number
    min_trees?: number
    allow_off_row?: boolean
    crs: string
    authority: string
  }
  error?: string
}

export async function fetchPlantingPoints(
  clearanceM: number,
  minAreaSqm = 0,
  minTrees = 0,
  allowOffRow = false,
): Promise<PlantingPointsResult> {
  const qArea = minAreaSqm > 0 ? `&min_area_sqm=${encodeURIComponent(minAreaSqm.toFixed(2))}` : ''
  const qTrees = minTrees >= 2 ? `&min_trees=${Math.round(minTrees)}` : ''
  const qOff = `&allow_off_row=${allowOffRow ? 1 : 0}`
  return getJson<PlantingPointsResult>(`/planting-points?clearance=${clearanceM}${qArea}${qTrees}${qOff}`, 180000)
}

// ============================================================================
//  Tauri 宿主桥接（检测走 stdio NDJSON sidecar）
//  ---------------------------------------------------------------------------
//  ⚠️ 护栏 4：**必须保留纯浏览器模式可用**。
//    Headless Chrome（localhost:5173）里没有 `window.__TAURI_INTERNALS__`，
//    直接 `invoke()` 会抛错 → React 卸载整棵树 → 白屏。
//    所以这里一律先判断环境，浏览器下走"优雅降级"而不是硬调 Tauri API。
//    另外用**动态 import**：只在真的要在 Tauri 里跑时才加载 @tauri-apps/api，
//    浏览器打包产物不会因为这条路径多出运行时依赖。
// ============================================================================

/**
 * 选择 KML / GeoJSON 范围文件。
 *
 * 只返回**路径**，内容由 `readTextFile` 读 —— 解析放在前端纯函数里
 * （`lib/roiImport.ts`），这样"三维坐标有没有剥干净"能被 npm test 测住。
 */
export async function pickRoiFile(): Promise<string | null> {
  if (!isTauri()) return null
  const { open } = await import('@tauri-apps/plugin-dialog')
  const picked = await open({
    multiple: false,
    directory: false,
    filters: [
      { name: '范围文件 (KML / GeoJSON)', extensions: ['kml', 'geojson', 'json'] },
      { name: '全部文件', extensions: ['*'] },
    ],
  })
  if (typeof picked === 'string') return picked
  if (Array.isArray(picked) && typeof picked[0] === 'string') return picked[0]
  return null
}

/** 读取文本文件（KML / GeoJSON）。大小上限由 Rust 侧把关。 */
export async function readTextFile(path: string): Promise<string> {
  if (!isTauri()) throw new Error('浏览器模式不能读取本地文件')
  return tauriInvoke<string>('read_text_file', { path })
}

/**
 * 选择导出目录。
 *
 * 浏览器模式返回 null —— 调用方应该退化成"手动填路径"的输入框，
 * 而不是直接失败（Headless Chrome 里没有原生对话框）。
 */
export async function pickOutputDir(): Promise<string | null> {
  if (!isTauri()) return null
  const { open } = await import('@tauri-apps/plugin-dialog')
  const picked = await open({ multiple: false, directory: true })
  if (typeof picked === 'string') return picked
  if (Array.isArray(picked) && typeof picked[0] === 'string') return picked[0]
  return null
}

/** 在资源管理器里打开目录（导出完成后的一步操作） */
export async function openPath(path: string): Promise<void> {
  if (!isTauri()) return
  await tauriInvoke<string>('open_path', { path })
}

/** 打开输出目录：优先本次导出目录，否则回落 <data_root>/output（不再打开工作目录 '.'） */
export async function openOutputDir(preferred?: string): Promise<string | null> {
  if (!isTauri()) return null
  return tauriInvoke<string>('open_output_dir', { preferred: preferred || null })
}

/**
 * 数据根下的 `output/_baseline/`（冻结基线、验证集样本与真值都放这里）。
 *
 * 2026-12-02：导出考试集真值时保存框默认落在影像所在的 `drone data/`（Windows 记住的"上次目录"），
 * 用户照着存了、再手动挪，容易放错。给保存 / 打开框一个起始目录就不会了。
 * 数据根可能带 `\\?\` 长路径前缀（Rust canonicalize 的产物），资源管理器式对话框不认，先去掉。
 */
export function baselineDirOf(dataRoot: string | null | undefined): string | undefined {
  const root = (dataRoot ?? '').trim().replace(/^\\\\\?\\/, '').replace(/[\\/]+$/, '')
  if (!root || root.startsWith('（')) return undefined // 浏览器模式的占位文字
  return `${root}\\output\\_baseline`
}

/** 将验证集标注 JSON 等文本保存到用户选定路径（Tauri 走原生保存框 + write_text_file） */
export async function saveTextFile(
  defaultName: string,
  content: string,
  filterName = 'JSON',
  ext = 'json',
  /** 保存框的起始目录（不给则由系统决定，通常是上次用过的目录） */
  defaultDir?: string,
): Promise<string | null> {
  if (isTauri()) {
    const { save } = await import('@tauri-apps/plugin-dialog')
    const picked = await save({
      defaultPath: defaultDir ? `${defaultDir}\\${defaultName}` : defaultName,
      filters: [{ name: filterName, extensions: [ext] }],
    })
    if (!picked) return null
    await tauriInvoke<string>('write_text_file', { path: picked, content })
    return picked
  }
  const url = URL.createObjectURL(new Blob([content], { type: 'application/json' }))
  const a = document.createElement('a')
  a.href = url
  a.download = defaultName
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  return defaultName
}

export function isTauri(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window
}

async function tauriInvoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<T>(cmd, args)
}

export type DetectStartResult =
  | { ok: true; mode: 'tauri'; message: string }
  | { ok: false; mode: 'browser'; message: string }

/**
 * 启动一次检测。
 *
 * `params` 直接对应 sidecar 的参数表（见交接简报 §3），例如：
 * `{ input, job, chm, segment, workers: 4, target_density: 150 }`
 *
 * 若传了 `roi`（前端画的 Target Block，经纬度 GeoJSON），会一起带过去 ——
 * Rust 侧把它写成临时 `.geojson` 再作为 `roi` 路径传给 sidecar
 * （sidecar 的 `roi` 参数是**文件路径**，不接受内联几何）。
 * `zones`（人工分区 FeatureCollection）同理，Rust 写成临时文件后作为 `zones` 路径传入。
 */
/**
 * 检测前预检：文件在不在、输出目录写不写得进、森林掩膜有没有。
 *
 * 为什么要有它：`run_detect` 里 chm / segment 缺了**不会报错** ——
 * sidecar 只回一条 W1004 就照常跑完，结果退化成"纯 RGB"。
 * 用户在 350 秒后拿到一份看着正常、语义完全不同的结果，是最坏的一种失败。
 *
 * 浏览器模式返回一个"无法预检"的 info（不抛错），保证界面仍可用。
 */
export async function preflightDetect(
  params: Record<string, unknown>,
): Promise<PreflightResult> {
  if (!isTauri()) {
    return {
      ok: true,
      items: [
        {
          key: 'browser',
          label: '浏览器模式',
          path: '',
          status: 'info',
          detail: '浏览器里不能预检本地文件；桌面应用会逐项检查',
        },
      ],
      resolved: params,
    }
  }
  return tauriInvoke<PreflightResult>('preflight_detect', { params })
}

export async function runDetect(opts: {
  params: Record<string, unknown>
  roi?: unknown
  zones?: ZoneFeatureCollection | null
  seedlings?: SeedlingFeatureCollection | null
}): Promise<DetectStartResult> {
  if (!isTauri()) {
    return {
      ok: false,
      mode: 'browser',
      message:
        '浏览器模式无法启动检测（需要拉起 Python 子进程）。' +
        '请用「启动桌面端.bat」打开桌面应用；当前界面仍可查看/编辑/估算/导出。',
    }
  }
  const payload: Record<string, unknown> = { ...opts.params }
  if (opts.roi) payload.roi_geojson = opts.roi
  if (opts.zones && opts.zones.features.length > 0) payload.zones_geojson = opts.zones
  if (opts.seedlings && opts.seedlings.features.length > 0) payload.seedlings_geojson = opts.seedlings
  const msg = await tauriInvoke<string>('run_detect', { params: payload })
  return { ok: true, mode: 'tauri', message: msg }
}

/** 中途取消（全量 350 秒、ROI 195 秒，用户很可能画错框想中止） */
export async function cancelDetect(): Promise<string> {
  if (!isTauri()) return '浏览器模式没有可取消的检测'
  return tauriInvoke<string>('cancel_detect')
}

/** 问一句"现在有没有检测在跑"（HMR 重载后恢复 UI 状态用） */
export async function detectRunning(): Promise<boolean> {
  if (!isTauri()) return false
  try {
    return await tauriInvoke<boolean>('detect_status')
  } catch {
    return false
  }
}

/** 订阅 sidecar 的 NDJSON 事件（started / progress / log / result / error） */
export async function onSidecarEvent(
  cb: (ev: Record<string, unknown>) => void,
): Promise<() => void> {
  if (!isTauri()) return () => {}
  const { listen } = await import('@tauri-apps/api/event')
  const un = await listen<Record<string, unknown>>('sidecar-event', (e) => cb(e.payload))
  return un
}

/** 订阅 sidecar 的 stderr 人类日志 */
export async function onSidecarLog(cb: (line: string) => void): Promise<() => void> {
  if (!isTauri()) return () => {}
  const { listen } = await import('@tauri-apps/api/event')
  const un = await listen<string>('sidecar-log', (e) => cb(e.payload))
  return un
}

// ============================================================================
//  「生成高度图 / 林地边界」（等价于命令行跑 build_chm.py + build_forest_mask.py）
// ---------------------------------------------------------------------------
//  为什么放进界面：换园区时这两个文件必须重算。命令行对现场用户不可用
//  （不知道 .venv、不知道 --dsm 该指哪），结果就是"换个园区只能出降级结果，
//  而且界面不报错" —— 这是最坏的一种失败。
// ============================================================================

/** 生成派生数据需要的输入（路径可相对，Rust 侧会补成绝对） */
export interface DerivedParams {
  input: string
  dsm?: string
  segment?: string
  tree_info?: string
  out_chm?: string
  out_mask?: string
}

/** 与 preflightDetect 同构：items 里有 error 就不能开始 */
export async function preflightDerived(
  params: DerivedParams,
): Promise<PreflightResult> {
  if (!isTauri()) {
    return {
      ok: true,
      items: [
        {
          key: 'browser',
          label: '浏览器模式',
          path: '',
          status: 'info',
          detail: '浏览器里不能检查本地文件；桌面应用会逐项检查',
        },
      ],
      resolved: params as unknown as Record<string, unknown>,
    }
  }
  return tauriInvoke<PreflightResult>('preflight_derived', { params })
}

/** 启动生成。返回 "started"，进度靠 onDerivedEvent 收 */
export async function runBuildDerived(
  params: DerivedParams,
): Promise<{ ok: boolean; message: string }> {
  if (!isTauri()) {
    return { ok: false, message: '浏览器模式不能生成 —— 请用「启动桌面端.bat」打开桌面应用' }
  }
  try {
    const r = await tauriInvoke<string>('run_build_derived', { params })
    return { ok: r === 'started', message: r }
  } catch (e) {
    return { ok: false, message: e instanceof Error ? e.message : String(e) }
  }
}

/**
 * 订阅生成事件。
 *
 * ⚠️ 与检测**分开两个通道**（`derived-event` vs `sidecar-event`）：
 *    两个进度条语义不同，混在一个通道里会出现"检测进度条在跳，但你在做别的事"。
 */
export async function onDerivedEvent(
  cb: (ev: Record<string, unknown>) => void,
): Promise<() => void> {
  if (!isTauri()) return () => {}
  const { listen } = await import('@tauri-apps/api/event')
  const un = await listen<Record<string, unknown>>('derived-event', (e) => cb(e.payload))
  return un
}

export async function onDerivedLog(cb: (line: string) => void): Promise<() => void> {
  if (!isTauri()) return () => {}
  const { listen } = await import('@tauri-apps/api/event')
  const un = await listen<string>('derived-log', (e) => cb(e.payload))
  return un
}

// ============================================================================
//  首次使用引导：选影像 / 选结果
//  ---------------------------------------------------------------------------
//  为什么需要这一层：打包版没有"仓库根"，用户不可能知道要把 3.5 GB 的影像
//  放到 `%LOCALAPPDATA%\fgd\data` 这种地方。让他在界面里选一次，路径记住，
//  下次直接可用 —— 这是"小白能用"的最低门槛。
// ============================================================================

export interface AppStatus {
  /** 后端执行方式（打包运行时 / 开发态解释器），排障用 */
  backend: string | null
  tile_running: boolean
  image: string | null
  gaps: string | null
  /**
   * 当前区块名（由影像文件名算出，同时是结果文件前缀与缓存目录名）。
   *
   * 为什么由后端给：区块名必须与磁盘上的文件名**逐字一致**（`<区块名>-gaps.geojson`）。
   * 前端自己算一份就会有两套规则，早晚对不上 —— 以前写死 `'wgr17-desktop'` 时，
   * 检测 block B 直接覆盖了 block A 的结果文件。
   *
   * 老版本 Rust 没有这个字段 → `null`（检测时后端会按影像名自己算，不依赖它）。
   */
  job?: string | null
  /** 数据根目录（提示"文件该放哪"时显示） */
  data_root: string
  /** true = 还没有可用影像，应显示「选择影像」引导 */
  needs_setup: boolean
  /**
   * 启动阶段"用户该知道的事"（迁移结果 / 配置损坏 / 缓存合并 / 归属异常）。
   *
   * 为什么由后端给：这些事发生在窗口建好之前，前端那时还没起来，
   * 事件会丢。后端攒着，`get_status` 时取走一份（一次性）。
   * 老版本 Rust 没有这个字段 → `undefined`，前端按空数组处理。
   */
  notices?: string[]
}

const BROWSER_STATUS: AppStatus = {
  backend: null,
  tile_running: false,
  image: null,
  gaps: null,
  job: null,
  data_root: '（浏览器模式）',
  needs_setup: false,
}

export async function getStatus(): Promise<AppStatus> {
  if (!isTauri()) return BROWSER_STATUS
  try {
    return await tauriInvoke<AppStatus>('get_status')
  } catch {
    return BROWSER_STATUS
  }
}

/** 保存用户选择并重启瓦片服务（返回新状态） */
export async function setDataPaths(opts: {
  image?: string | null
  gaps?: string | null
}): Promise<AppStatus> {
  return tauriInvoke<AppStatus>('set_data_paths', {
    image: opts.image ?? null,
    gaps: opts.gaps ?? null,
  })
}

/**
 * 一个区块在磁盘上的样子（`list_blocks` 的返回项，与 Rust 的 `BlockInfo` 对齐）。
 *
 * 字段全部来自**磁盘**，不来自 settings.json：清单要回答的是"跑过哪几块"，
 * 而配置里只有一个"当前" —— 两者不一致正是需要显示出来的信息。
 */
export interface BlockInfo {
  /** 区块名（= 结果文件名前缀 = 缓存目录名） */
  job: string
  /** 结果文件里记的影像路径（可能已失效：用户挪过目录） */
  image: string | null
  /** 那个影像现在还在不在 */
  image_exists: boolean
  /** 结果文件绝对路径 */
  gaps: string
  /** 高度图绝对路径（没有则 null） */
  chm: string | null
  /** 结果文件修改时间（unix 秒；0 = 读不到） */
  modified: number
  /** 结果文件大小（MB，1 位小数） */
  size_mb: number
  /** 是不是界面当前正在用的那一块 */
  current: boolean
}

/** 列出磁盘上所有区块（按修改时间倒序）。浏览器模式返回空数组。 */
export async function listBlocks(): Promise<BlockInfo[]> {
  if (!isTauri()) return []
  try {
    return await tauriInvoke<BlockInfo[]>('list_blocks')
  } catch {
    return []
  }
}

/**
 * 切到某个区块：后端会把它的影像 / 结果 / 高度图一起挂上并重启瓦片服务。
 *
 * 与 `setDataPaths` 的区别：这条路上**不需要**用户再去文件对话框里找 tif ——
 * 影像路径从结果文件里记的快照读出来。失败会**抛出带人话的错误**（例如
 * "区块的影像找不到了，请重新选择"），调用方要把这句话显示给用户。
 */
export async function switchBlock(job: string): Promise<AppStatus> {
  // 浏览器模式没有后端：给一句人话，而不是让 `invoke` 抛
  // "Cannot read properties of undefined (reading 'invoke')" —— 那句话
  // 会原样显示在提示条里，用户完全看不懂。
  if (!isTauri()) throw new Error('切换区块需要在桌面应用里操作')
  return tauriInvoke<AppStatus>('switch_block', { job })
}

export type PickKind = 'image' | 'gaps' | 'checkin' | 'validation'

/**
 * 打开系统文件选择框。
 * 浏览器模式返回 null（前端会提示"请在桌面应用里操作"）。
 */
export async function pickFile(
  kind: PickKind,
  opts?: {
    /**
     * 对话框的起始目录。
     *
     * 为什么需要：用户选「检测结果」时，结果文件**一定**在数据根的 `output/` 下
     * （检测程序就写在那儿）。默认从"上次用过的目录"打开的话，用户经常落在
     * 影像所在的 `drone data/`，还得手动往上翻两级再进 output —— 纯属添堵。
     */
    defaultPath?: string
  },
): Promise<string | null> {
  if (!isTauri()) return null
  const { open } = await import('@tauri-apps/plugin-dialog')
  const filters =
    kind === 'image'
      ? [{ name: '正射影像 (GeoTIFF)', extensions: ['tif', 'tiff'] }]
      : kind === 'checkin'
        ? [{ name: '外业补种验收包 (JSON)', extensions: ['json'] }]
        : kind === 'validation'
          ? [{ name: '考试集样本 (validation-sample-exam-*.json)', extensions: ['json'] }]
          : [{ name: '检测结果 (GeoJSON)', extensions: ['geojson', 'json'] }]
  const picked = await open({
    multiple: false,
    directory: false,
    filters,
    ...(opts?.defaultPath ? { defaultPath: opts.defaultPath } : {}),
  })
  if (typeof picked === 'string') return picked
  // 某些平台返回数组
  if (Array.isArray(picked) && typeof picked[0] === 'string') return picked[0]
  return null
}

/**
 * 轮询等后端就绪（服务重启 + 建金字塔可能要几秒到几十秒）。
 * 返回 true 表示 `/meta` 已经能应答。
 */
export async function waitBackend(timeoutMs = 90_000): Promise<boolean> {
  const t0 = Date.now()
  while (Date.now() - t0 < timeoutMs) {
    const st = await probeBackend()
    if (st.online) return true
    await new Promise((r) => setTimeout(r, 800))
  }
  return false
}

/**
 * 瓦片服务排障快照（外壳 Rust 侧采集）。
 *
 * 字段与 `desktop/src-tauri/src/lib.rs` 的 `TileDiag` 一一对应 —— 改一处必须改另一处。
 */
export interface TileDiag {
  port: number
  /** 端口上有没有人在听（**只能证明"有人在听"**，不能证明是我们的服务） */
  port_open: boolean
  /** 应答 `/meta` 的是不是本应用的服务 */
  ours: boolean
  /** 是自己人且支持会话令牌；ours=true 而它为 false → 运行时版本过旧（执行单 13.2） */
  auth_ok?: boolean
  /** `/meta` 应答前 300 字 —— 不是自己人时，这就是"别人长什么样" */
  meta_head: string
  probe_error: string
  /** 我们拉起的子进程是否还活着 */
  child_alive: boolean
  /** 退出码（自己退出的才有；0xC0000135 = DLL 找不到，0xC0000142 = DLL 初始化失败） */
  exit_code: number | null
  /** 上次启动被拒的原因（端口被占等） */
  start_error: string
  /** 子进程 stderr 最近 60 行 —— traceback 就在这里 */
  log_tail: string[]
  backend: string | null
}

/**
 * 取一次排障快照。浏览器模式返回 null（没有外壳可问）。
 *
 * 为什么要它：界面上原来那句「影像服务没能启动，请确认①文件占用②标准GeoTIFF
 * ③磁盘空间」是**纯猜测**——它只知道"120 秒内 /meta 没应答"。真因（端口被别人占、
 * 杀软拦截导致进程秒退、GDAL 打不开文件）只有外壳知道。
 */
export async function tileDiagnose(): Promise<TileDiag | null> {
  if (!isTauri()) return null
  try {
    return await tauriInvoke<TileDiag>('tile_diagnose')
  } catch {
    return null
  }
}

/** 等待就绪的结果，失败时带证据回来 */
export interface WaitOutcome {
  ok: boolean
  /** 失败证据（浏览器模式为 null） */
  diag: TileDiag | null
  /** 服务是"别人的"（端口被占） */
  foreign: boolean
  /** 最后一次探活错误 */
  error?: string
}

/**
 * 等后端就绪，**失败要快、理由要真**。
 *
 * 比 `waitBackend` 多两件事：
 *  1. 每 4 秒问一次外壳"子进程是不是已经死了 / 启动是否被拒"——杀软拦截的
 *     典型表现是"spawn 成功但秒退"，此时端口永远不开，傻等 120 秒纯属折磨。
 *  2. 端口上应答的不是自己人（`foreign`）立刻结束，不再等。
 */
export async function waitBackendDetailed(timeoutMs = 120_000): Promise<WaitOutcome> {
  const t0 = Date.now()
  let diag: TileDiag | null = null
  let round = 0
  while (Date.now() - t0 < timeoutMs) {
    const st = await probeBackend()
    if (st.online) return { ok: true, diag: null, foreign: false }

    if (++round % 5 === 0) {
      diag = await tileDiagnose()
      if (diag) {
        if (diag.start_error) return { ok: false, diag, foreign: false, error: diag.start_error }
        if (diag.exit_code !== null && diag.exit_code !== 0) {
          return { ok: false, diag, foreign: false, error: `服务进程已退出（退出码 ${diag.exit_code}）` }
        }
        if (diag.port_open && !diag.ours) {
          return { ok: false, diag, foreign: true, error: diag.probe_error || '端口被其它程序占用' }
        }
      }
    }
    if (st.foreign) {
      diag = diag ?? (await tileDiagnose())
      return { ok: false, diag, foreign: true, error: st.error }
    }
    await new Promise((r) => setTimeout(r, 800))
  }
  diag = diag ?? (await tileDiagnose())
  return { ok: false, diag, foreign: false, error: '等待超时（120 秒内 /meta 没有应答）' }
}

export interface ExportRequest {
  /** 编辑后的要素集合 */
  gaps: GapCollection
  /** 导出目录（Tauri 里由文件夹对话框给出；浏览器里可手填） */
  outdir?: string
  /**
   * 排坑退让距离（m）。放样点位按它结算，**必须与界面上的档位一致** ——
   * 否则报告里的株数和用户看到的估算对不上。
   */
  clearance_m?: number
  /** U5：最小起种门槛面积（m²，默认 0 不筛小块），作用于 02-仅可补种区 与 03-补种放样点 */
  min_plant_area_sqm?: number
  /** U5：按株数门槛时要求的最小可种株数（≥2 时剔除实排不足该株数的地块） */
  min_plant_trees?: number
  threshold_mode?: 'trees' | 'ha'
  /** U5：目标种植密度（株/公顷，默认 150），联动报告面积折算口径 */
  target_density?: number
  /**
   * 起种门槛「株 ↔ 面积」实际换算用的密度（2026-12-02）。默认按检测格网实测密度，
   * 与 `target_density`（设计密度）可能不同；README / 报告据此写「≥ N 株 ≈ X m²」，不再用设计密度反推株数。
   */
  threshold_density?: number
  /** 上面那个密度的来源：`grid` = 检测格网实测，`design` = 设计密度 */
  threshold_basis?: 'grid' | 'design'
  /** N2：放样树行策略（false=严格对行 ≤1.0 m，true=允许脱离树行 ≤2.2 m） */
  allow_off_row?: boolean
  /**
   * 算法种植网格。后端会优先用磁盘上结果文件里的完整网格
   * （含 UTM 原点 origin_x_m/origin_y_m）；这里只是兜底。
   */
  planting_grid?: unknown
  /** 人工复核留痕（新增 / 改判 / 剔除），进报告第四章 */
  audit?: { added: number; edited: number; deleted: number }
  /** 影像元信息，进报告第一章的参数卡片 */
  image?: { name: string; width: number; height: number; res_m: number; crs: string }
  /** 圈选范围（报告里区分"整幅"与"圈内"） */
  roi?: { has_roi: boolean; area_sqm: number }
  /** 交付包与一页报告语言（默认 zh；切换英文界面时传 en） */
  lang?: 'zh' | 'en'
}

export interface ExportResponse {
  ok: boolean
  outdir: string
  files: string[]
  error?: string
  /** 后端附带的提醒（某类交付物生成失败时不影响其余） */
  notes?: string[]
  counts?: { features: number; plantable_features?: number; planting_points: number }
  /** 一页汇总报告路径 */
  report?: string | null
  /** 手机离线外业补种导航 HTML 路径 */
  field_app?: string | null
  /** 实际使用的 UTM 投影信息（动态按坐标分带） */
  utm?: { epsg: string; wkid: number; label: string }
  lang?: 'zh' | 'en'
}

export interface ExportProgress {
  ok: boolean
  task_id: string
  status: 'running' | 'done' | 'error'
  step: number
  total: number
  stage: string
  files_done: number
  result?: ExportResponse
  error?: string
}

export async function exportBundle(req: ExportRequest): Promise<ExportResponse> {
  await allowExportDir(req.outdir)
  return postJson<ExportResponse>('/export', req)
}

/**
 * 带细粒度进度的异步导出（POST /export-async + 轮询 GET /export-status）。
 *
 * 若遇到老版后端（/export-async 返回 HTTP 404），自动降级回同步 POST /export，
 * 保证前后端独立升级时不中断导出。
 */
export async function exportBundleWithProgress(
  req: ExportRequest,
  onProgress?: (p: ExportProgress) => void,
): Promise<ExportResponse> {
  let started: ExportProgress
  await allowExportDir(req.outdir)
  try {
    started = await postJson<ExportProgress>('/export-async', req, 30000)
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e)
    if (msg.includes('HTTP 404')) {
      return exportBundle(req)
    }
    throw e
  }
  if (!started?.ok || !started.task_id) {
    throw new Error(started?.error || '启动异步导出失败')
  }
  onProgress?.(started)

  const deadline = Date.now() + 300_000
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 250))
    const st = await getJson<ExportProgress>(
      `/export-status?task_id=${encodeURIComponent(started.task_id)}`,
      15000,
    )
    onProgress?.(st)
    if (st.status === 'done' && st.result) return st.result
    if (st.status === 'error') {
      if (st.result) return st.result
      throw new Error(st.error || '导出失败')
    }
  }
  throw new Error('导出超时（超过 5 分钟未完成）')
}

// ---------------------------------------------------------------------------
// 加速结构（金字塔）：体检 + 建立
// ---------------------------------------------------------------------------
// 为什么要单独体检一次再建：建一次 2~3 分钟、可能占一倍磁盘，用户有权先知道
// "动不动我的原图、要多少盘"。`overview_plan` 是干跑（不写盘、不改配置）。

/** 体检结果：字段与 `scripts/tile_server.py::overview_plan()` 逐字一致 */
export async function overviewPlan(): Promise<OverviewPlan> {
  // 浏览器预览里没有 Tauri IPC，直接给一句人话（而不是 undefined is not a function）
  if (!isTauri()) throw new Error('浏览器预览模式不能检查影像 —— 请用桌面应用打开')
  return tauriInvoke<OverviewPlan>('overview_plan')
}

export interface OverviewBuildResult {
  ok: boolean
  /** 人类可读说明（已建好 / 复用副本 / 原本就有） */
  note: string
  /** 瓦片服务最终该用的影像（产生副本时与 `/meta` 的 source 不同） */
  served: string
  /** 后端实测耗时（秒） */
  elapsed_s: number
}

/**
 * 建立加速结构。**会阻塞 2~3 分钟**（Rust 侧已放到阻塞线程，不卡界面）。
 *
 * 成功返回后瓦片服务已经被重启、并切到新影像 —— 调用方只需重新拉一次 `/meta`。
 */
export async function buildOverviews(
  mode: 'auto' | 'copy' | 'gdal' | 'inplace' = 'auto',
): Promise<OverviewBuildResult> {
  return tauriInvoke<OverviewBuildResult>('build_overviews', { mode })
}

// ============================================================================
//  任务中心（Home Page）与后台多任务检测队列
// ============================================================================

export interface TaskView {
  id: string
  name: string
  job: string
  image: string
  gaps: string | null
  chm: string | null
  notes: string | null
  status: 'idle' | 'queued' | 'running' | 'done' | 'error' | 'canceled' | string
  last_error: string | null
  gap_count: number | null
  total_area_sqm: number | null
  reviewed_count: number
  review_total: number
  exported_at: number
  created_at: number
  updated_at: number
  image_exists: boolean
  gaps_exists: boolean
  chm_exists: boolean
  /** 影像旁存在 dsm.tif（缺 CHM 时批量队列自动前置生成） */
  has_dsm: boolean
  current: boolean
  queue_position: number | null
  progress_pct: number | null
  progress_stage: string | null
  /** 单任务独立保存的检测参数（林龄档位 / 密度 / CHM 阈值等） */
  detect_params: Partial<DetectParams> | null
  /** 单任务独立保存的检测范围（一块是 Polygon，多块是 MultiPolygon） */
  roi_geojson: GapGeometry | null
  /** 单任务的人工分区（第 1 片只有排除区）；旧任务没有这个字段 */
  zones_geojson?: ZoneFeatureCollection | null
  /** 外业补种回传验收统计（已补种数 / 总坑位数 / 落盘文件路径） */
  field_planted_count?: number
  field_total_count?: number
  field_checkin_path?: string | null
}

export interface QueueItemStatus {
  task_id: string
  job: string
  name: string
  state: 'running' | 'queued' | string
  pct: number
  stage: string
}

export interface QueueStatus {
  running: boolean
  active: QueueItemStatus | null
  pending: QueueItemStatus[]
  total_batch: number
  completed_batch: number
}

const EMPTY_QUEUE: QueueStatus = {
  running: false,
  active: null,
  pending: [],
  total_batch: 0,
  completed_batch: 0,
}

/** 浏览器预览用的示例任务列表（仅非 Tauri 预览时生效） */
function browserPreviewTasks(): TaskView[] {
  const now = Math.floor(Date.now() / 1000)
  return [
    {
      id: 'wgr17-002',
      name: 'WGR17-002（主园东区）',
      job: 'wgr17-002',
      image: 'D:/data/drone data/WGR17-002.tif',
      gaps: 'D:/data/output/wgr17-002-gaps.geojson',
      chm: 'D:/data/output/wgr17-002-chm.tif',
      notes: '成熟林标准区块',
      status: 'done',
      last_error: null,
      gap_count: 602,
      total_area_sqm: 269279,
      reviewed_count: 148,
      review_total: 602,
      exported_at: 0,
      created_at: now - 7200,
      updated_at: now - 180,
      image_exists: true,
      gaps_exists: true,
      chm_exists: true,
      has_dsm: true,
      current: true,
      queue_position: null,
      progress_pct: null,
      progress_stage: null,
      detect_params: null,
      roi_geojson: null,
    },
    {
      id: 'wgr17-003',
      name: 'WGR17-003（北坡区块）',
      job: 'wgr17-003',
      image: 'D:/data/drone data/WGR17-003.tif',
      gaps: null,
      chm: null,
      notes: '待批量运行检测',
      status: 'idle',
      last_error: null,
      gap_count: null,
      total_area_sqm: null,
      reviewed_count: 0,
      review_total: 0,
      exported_at: 0,
      created_at: now - 3600,
      updated_at: now - 3600,
      image_exists: true,
      gaps_exists: false,
      chm_exists: false,
      has_dsm: true,
      current: false,
      queue_position: null,
      progress_pct: null,
      progress_stage: null,
      detect_params: { chmPreset: 'young', chmCore: 3.0, chmVeto: 0.8, targetDensity: 136 },
      roi_geojson: null,
    },
    {
      id: 'wgr17-004',
      name: 'WGR17-004（已交付示范块）',
      job: 'wgr17-004',
      image: 'D:/data/drone data/WGR17-004.tif',
      gaps: 'D:/data/output/wgr17-004-gaps.geojson',
      chm: 'D:/data/output/wgr17-004-chm.tif',
      notes: null,
      status: 'done',
      last_error: null,
      gap_count: 418,
      total_area_sqm: 184520,
      reviewed_count: 418,
      review_total: 418,
      exported_at: now - 86400,
      created_at: now - 172800,
      updated_at: now - 86400,
      image_exists: true,
      gaps_exists: true,
      chm_exists: true,
      has_dsm: false,
      current: false,
      queue_position: null,
      progress_pct: null,
      progress_stage: null,
      detect_params: null,
      roi_geojson: null,
    },
  ]
}

export async function listTasks(): Promise<TaskView[]> {
  if (!isTauri()) return browserPreviewTasks()
  try {
    return await tauriInvoke<TaskView[]>('list_tasks')
  } catch {
    return []
  }
}

export async function createTask(input: {
  image: string
  name?: string
  gaps?: string
  notes?: string
}): Promise<TaskView> {
  if (!isTauri()) throw new Error('浏览器预览模式无法创建本地任务 —— 请使用桌面应用')
  return tauriInvoke<TaskView>('create_task', {
    image: input.image,
    name: input.name ?? null,
    gaps: input.gaps ?? null,
    notes: input.notes ?? null,
  })
}

export async function updateTask(input: {
  task_id: string
  name?: string
  notes?: string
  reviewed_count?: number
  review_total?: number
  exported_at?: number
  gap_count?: number
  total_area_sqm?: number
  detect_params?: Partial<DetectParams> | null
  clear_detect_params?: boolean
  roi_geojson?: GapGeometry | null
  clear_roi?: boolean
  zones_geojson?: ZoneFeatureCollection | null
  clear_zones?: boolean
}): Promise<TaskView | null> {
  if (!isTauri()) return null
  try {
    return await tauriInvoke<TaskView>('update_task', {
      taskId: input.task_id,
      name: input.name ?? null,
      notes: input.notes ?? null,
      reviewedCount: input.reviewed_count ?? null,
      reviewTotal: input.review_total ?? null,
      exportedAt: input.exported_at ?? null,
      gapCount: input.gap_count ?? null,
      totalAreaSqm: input.total_area_sqm ?? null,
      detectParams: input.detect_params === undefined ? null : input.detect_params,
      clearDetectParams: input.clear_detect_params ?? null,
      roiGeojson: input.roi_geojson === undefined ? null : input.roi_geojson,
      clearRoi: input.clear_roi ?? null,
      zonesGeojson: input.zones_geojson === undefined ? null : input.zones_geojson,
      clearZones: input.clear_zones ?? null,
    })
  } catch {
    return null
  }
}

export async function deleteTask(taskId: string, deleteOutputs = false): Promise<boolean> {
  if (!isTauri()) return false
  return tauriInvoke<boolean>('delete_task', { taskId, deleteOutputs })
}

export async function openTask(taskId: string): Promise<AppStatus> {
  if (!isTauri()) {
    return {
      backend: 'browser',
      tile_running: true,
      image: null,
      gaps: null,
      job: taskId,
      data_root: '',
      needs_setup: false,
    }
  }
  return tauriInvoke<AppStatus>('open_task', { taskId })
}

export async function enqueueDetectTasks(
  taskIds: string[],
  paramsOverrides?: Record<string, unknown>,
): Promise<QueueStatus> {
  if (!isTauri()) {
    throw new Error('浏览器预览模式无法启动后台检测队列 —— 请使用桌面应用')
  }
  return tauriInvoke<QueueStatus>('enqueue_detect_tasks', {
    taskIds,
    paramsOverrides: paramsOverrides ?? null,
  })
}

export async function cancelQueueTask(taskId?: string | null): Promise<QueueStatus> {
  if (!isTauri()) return EMPTY_QUEUE
  return tauriInvoke<QueueStatus>('cancel_queue_task', { taskId: taskId ?? null })
}

export async function getQueueStatus(): Promise<QueueStatus> {
  if (!isTauri()) return EMPTY_QUEUE
  try {
    return await tauriInvoke<QueueStatus>('get_queue_status')
  } catch {
    return EMPTY_QUEUE
  }
}

export async function onTaskQueueUpdate(
  cb: (status: QueueStatus) => void,
): Promise<() => void> {
  if (!isTauri()) return () => {}
  const { listen } = await import('@tauri-apps/api/event')
  return listen<QueueStatus>('task-queue-update', (e) => cb(e.payload))
}

/** 批量选择多张正射影像（用于任务中心一键创建多个任务） */
export async function pickImageFiles(): Promise<string[]> {
  if (!isTauri()) return []
  const { open } = await import('@tauri-apps/plugin-dialog')
  const picked = await open({
    multiple: true,
    directory: false,
    filters: [
      { name: '正射影像 (GeoTIFF)', extensions: ['tif', 'tiff'] },
      { name: '全部文件', extensions: ['*'] },
    ],
  })
  if (typeof picked === 'string') return [picked]
  if (Array.isArray(picked)) return picked.filter((x): x is string => typeof x === 'string')
  return []
}

export interface DiagnosticBundleResult {
  ok: boolean
  zip: string
  size_kb: number
  entries: string[]
}

/** 一键导出排障诊断包（.zip，不含任何影像文件） */
export async function exportDiagnosticBundle(): Promise<DiagnosticBundleResult> {
  if (!isTauri()) {
    throw new Error('浏览器预览模式不支持导出本地诊断包 —— 请使用桌面应用')
  }
  return tauriInvoke<DiagnosticBundleResult>('export_diagnostic_bundle')
}

/** 保存外业补种验收 JSON 到指定任务并同步任务卡片进度 */
export async function saveTaskCheckin(input: {
  task_id: string
  checkin_json: string
  planted_count: number
  total_count: number
}): Promise<TaskView | null> {
  if (!isTauri()) return null
  return tauriInvoke<TaskView>('save_task_checkin', {
    taskId: input.task_id,
    checkinJson: input.checkin_json,
    plantedCount: input.planted_count,
    totalCount: input.total_count,
  })
}

/** 读取指定任务已导入的外业补种验收 JSON 文本 */
export async function loadTaskCheckin(taskId: string): Promise<string | null> {
  if (!isTauri()) return null
  try {
    return await tauriInvoke<string | null>('load_task_checkin', { taskId })
  } catch {
    return null
  }
}

export interface ChangeDetectResult {
  ok: boolean
  generated_at: string
  baseline_label: string
  followup_label: string
  utm_epsg: string
  counts: {
    t1_total: number
    t2_total: number
    recovered: number
    persisted: number
    new_gap: number
  }
  area_sqm: {
    t1_total: number
    t2_total: number
    recovered: number
    persisted_t1: number
    persisted_t2: number
    new_gap: number
    net_change: number
  }
  canopy_recovery_pct: number
  survival: {
    source: 'field_checkin' | 'planting_points' | 'none' | string
    evaluated_points: number
    survived_points: number
    failed_points: number
    survival_rate_pct: number | null
  }
  top_new_gaps: Array<{ gap_id: string; area_sqm: number; lon: number; lat: number }>
  outdir: string
  geojson: string
  report: string
  summary_json: string
}

/** 多期航拍变化监测：对比两期检测结果并计算补种成活率与新发缺株 */
export async function runChangeDetect(input: {
  baseline_gaps: string
  followup_gaps: string
  baseline_label?: string
  followup_label?: string
  checkin_path?: string | null
  planting_points_path?: string | null
  lang?: 'zh' | 'en'
}): Promise<ChangeDetectResult> {
  if (!isTauri()) {
    // 浏览器预览模式返回模拟演示结果，便于界面验证
    return {
      ok: true,
      generated_at: new Date().toISOString().slice(0, 16).replace('T', ' '),
      baseline_label: input.baseline_label || 'T1 Baseline',
      followup_label: input.followup_label || 'T2 Follow-up',
      utm_epsg: 'EPSG:32649',
      counts: { t1_total: 602, t2_total: 245, recovered: 418, persisted: 184, new_gap: 61 },
      area_sqm: {
        t1_total: 269279,
        t2_total: 108420,
        recovered: 185210,
        persisted_t1: 84069,
        persisted_t2: 80120,
        new_gap: 28300,
        net_change: -160859,
      },
      canopy_recovery_pct: 68.8,
      survival: {
        source: input.checkin_path ? 'field_checkin' : 'none',
        evaluated_points: input.checkin_path ? 320 : 0,
        survived_points: input.checkin_path ? 276 : 0,
        failed_points: input.checkin_path ? 44 : 0,
        survival_rate_pct: input.checkin_path ? 86.3 : null,
      },
      top_new_gaps: [
        { gap_id: 'G0112', area_sqm: 1842.5, lon: 111.2031, lat: 1.1842 },
        { gap_id: 'G0209', area_sqm: 1210.0, lon: 111.2054, lat: 1.1819 },
      ],
      outdir: 'output/change-compare/preview',
      geojson: 'output/change-compare/preview/change-detection.geojson',
      report: 'output/change-compare/preview/change-report.html',
      summary_json: 'output/change-compare/preview/change-summary.json',
    }
  }
  return tauriInvoke<ChangeDetectResult>('run_change_detect', {
    baselineGaps: input.baseline_gaps,
    followupGaps: input.followup_gaps,
    baselineLabel: input.baseline_label ?? null,
    followupLabel: input.followup_label ?? null,
    checkinPath: input.checkin_path ?? null,
    plantingPointsPath: input.planting_points_path ?? null,
    lang: input.lang ?? 'zh',
  })
}
