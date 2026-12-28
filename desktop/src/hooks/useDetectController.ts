import { useCallback, useEffect, useState } from 'react'
import { isTauri, preflightDetect, runDetect } from '../api/backend'
import type { SettingsTab } from '../components/DetectSettings'
import { useAppStore } from '../store/useAppStore'
import { zonesToFeatureCollection } from '../lib/zones'
import { seedlingsToFeatureCollection } from '../lib/seedlingKml'
import type { PreflightResult } from '../types'

/**
 * 检测流程控制器：管理参数窗开关/意图、预检弹窗、检测参数组装与 sidecar 启动。
 */
export function useDetectController(job: string | null) {
  /** 非 null 时显示预检结果对话框 */
  const [preflight, setPreflight] = useState<PreflightResult | null>(null)
  /** 正在预检 / 启动（按钮显示"检查中…"） */
  const [starting, setStarting] = useState(false)
  const [showSettings, setShowSettings] = useState(false)
  /**
   * 检测参数窗是"从哪进来的"：
   *  - edit   = 「⋯ 更多 → 检测参数」（只编辑，底部无「开始检测」）
   *  - detect = 点「开始检测」进来的（底部有「开始检测」，确认后才真跑）
   */
  const [settingsIntent, setSettingsIntent] = useState<'edit' | 'detect'>('edit')
  const [settingsTab, setSettingsTab] = useState<SettingsTab>('basic')

  const meta = useAppStore((s) => s.meta)
  const roi = useAppStore((s) => s.roi)
  const detect = useAppStore((s) => s.detect)
  const pushLog = useAppStore((s) => s.pushLog)
  const detectBegin = useAppStore((s) => s.detectBegin)
  const detectFinish = useAppStore((s) => s.detectFinish)

  // 浏览器模式预览开关（?pf=1 / ?settings=1，仅用于截图与回归测试，不进打包逻辑）
  useEffect(() => {
    if (isTauri()) return
    const qs = new URLSearchParams(window.location.search)
    if (qs.has('pf')) {
      setPreflight({
        ok: false,
        items: [
          { key: 'image', label: '正射影像', path: '', status: 'error', detail: '还没有选择影像' },
          {
            key: 'chm_path',
            label: '冠层高度模型（CHM）',
            path: 'D:/project/output/wgr17-002-chm.tif',
            status: 'warn',
            detail: '文件不存在 —— 缺了会退化成纯 RGB 判据，水体与低矮植被会大量误判',
          },
          {
            key: 'segment_path',
            label: '语义分割结果',
            path: 'D:/project/drone data/segment.tif',
            status: 'ok',
            detail: '412 MB',
          },
          {
            key: 'forest_mask',
            label: '森林掩膜',
            path: 'D:/project/output/forest-mask-50m-exg60.geojson',
            status: 'ok',
            detail: '已自动启用（剔除未开发林）',
          },
          {
            key: 'work_dir',
            label: '输出目录',
            path: 'D:/project/output/caches',
            status: 'ok',
            detail: '可写',
          },
        ],
        resolved: {},
      })
      return
    }
    if (qs.has('settings') && !qs.has('wizard')) {
      setShowSettings(true)
    }
  }, [])

  /**
   * 拼检测参数。
   * 区块名（job）与高度图（chm_path）由 Rust 按影像名算，这里只报当前区块名和检测超参。
   */
  const buildDetectParams = useCallback((): Record<string, unknown> => {
    const dp = useAppStore.getState().detectParams
    const seedlings = useAppStore.getState().seedlings
    return {
      input: meta?.source ?? 'drone data/WGR17-002.tif',
      ...(job ? { job } : {}),
      method: 'yolo26',
      workers: dp.workers,
      target_density_per_ha: dp.targetDensity,
      min_area: dp.minAreaSqm,
      tree_safety_radius_m: dp.treeSafetyRadiusM ?? 0,
      allow_off_row: dp.allowOffRow,
      forest_mode: dp.forestMode ?? 'exclude',
      ...(seedlings && seedlings.inBlockCount > 0
        ? { seedlings_geojson: seedlingsToFeatureCollection(seedlings) }
        : {}),
    }
  }, [meta, job])

  /** 真正启动 sidecar */
  const startDetect = useCallback(
    async (params: Record<string, unknown>, withRoi: boolean) => {
      setStarting(true)
      try {
        const dp = useAppStore.getState().detectParams
        const launchParams = {
          ...params,
          method: 'yolo26',
          tree_safety_radius_m: dp.treeSafetyRadiusM ?? 0,
          allow_off_row: dp.allowOffRow,
          forest_mode: dp.forestMode ?? 'exclude',
        }
        // 分区不受 useRoi 开关管：「这里不种」不随「只跑圈内」变化
        const zones = useAppStore.getState().zones
        const seedlings = useAppStore.getState().seedlings
        const r = await runDetect({
          params: launchParams,
          roi: withRoi && roi ? roi : undefined,
          zones: zonesToFeatureCollection(zones),
          seedlings: seedlingsToFeatureCollection(seedlings),
        })
        if (!r.ok) {
          pushLog(r.message)
          detectFinish({ ok: false, elapsedS: 0, gaps: 0, areaSqm: 0, message: r.message })
          return
        }
        detectBegin()
        const radiusLabel =
          (dp.treeSafetyRadiusM ?? 0) > 0
            ? `安全半径 ${(dp.treeSafetyRadiusM ?? 0).toFixed(1)} m`
            : '自动安全半径'
        const areaSuffix =
          Math.abs(dp.minAreaSqm - 30) > 1e-6 ? ` · 底层去噪 ${dp.minAreaSqm} m²` : ''
        const rowModeLabel = dp.allowOffRow ? '允许离行(≤2.2m)' : '严格对行'
        const forestLabel = dp.forestMode === 'include' ? '森林计入种植' : '自动剔除野生林'
        const seedlingSuffix =
          seedlings && seedlings.inBlockCount > 0 ? ` · 小苗 GPS ${seedlings.inBlockCount} 株` : ''
        pushLog(
          `YOLO26 视觉引擎已启动（${dp.workers} 线程 · 目标密度 ${dp.targetDensity}` +
            ` · ${forestLabel} · ${radiusLabel}` +
            ` · ${rowModeLabel}${areaSuffix}${seedlingSuffix}` +
            ` · ${withRoi && roi ? '只跑圈选范围' : '整幅影像'}` +
            `${zones.length ? ` · 排除区 ${zones.length} 个` : ''}）`,
        )
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e)
        pushLog(`启动检测失败：${msg}`)
        detectFinish({ ok: false, elapsedS: 0, gaps: 0, areaSqm: 0, message: msg })
      } finally {
        setStarting(false)
        setPreflight(null)
      }
    },
    [roi, pushLog, detectBegin, detectFinish],
  )

  /** 点「开始检测」：先预检，全绿直接跑；有 warn / error 弹对话框确认。 */
  const doDetect = useCallback(async () => {
    if (starting || detect.running) return
    const dp = useAppStore.getState().detectParams
    const withRoi = dp.useRoi && !!roi
    const params = buildDetectParams()
    setStarting(true)
    try {
      const zonesFc = zonesToFeatureCollection(useAppStore.getState().zones)
      const pf = await preflightDetect({
        ...params,
        ...(withRoi && roi ? { roi_geojson: roi } : {}),
        ...(zonesFc ? { zones_geojson: zonesFc } : {}),
      })
      const hasWarn = pf.items.some((i) => i.status === 'warn')
      if (!pf.ok || hasWarn) {
        setPreflight(pf)
        setStarting(false)
        return
      }
      await startDetect(pf.resolved, withRoi)
    } catch (e) {
      setStarting(false)
      const msg = e instanceof Error ? e.message : String(e)
      pushLog(`预检失败：${msg}`)
      await startDetect(params, withRoi)
    }
  }, [starting, detect.running, roi, buildDetectParams, startDetect, pushLog])

  const openSettings = useCallback((intent: 'edit' | 'detect', tab: SettingsTab = 'basic') => {
    setSettingsIntent(intent)
    setSettingsTab(tab)
    setShowSettings(true)
  }, [])

  const closeSettings = useCallback(() => {
    setShowSettings(false)
    setSettingsIntent('edit')
    setSettingsTab('basic')
  }, [])

  const onDetect = useCallback(() => {
    if (starting || detect.running) return
    openSettings('detect')
  }, [starting, detect.running, openSettings])

  return {
    preflight,
    setPreflight,
    starting,
    showSettings,
    settingsIntent,
    settingsTab,
    openSettings,
    closeSettings,
    startDetect,
    doDetect,
    onDetect,
  }
}
