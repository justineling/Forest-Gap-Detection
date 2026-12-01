import { useCallback, useEffect, useState } from 'react'
import { isTauri, preflightDetect, runDetect } from '../api/backend'
import { useAppStore } from '../store/useAppStore'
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

  const meta = useAppStore((s) => s.meta)
  const roi = useAppStore((s) => s.roi)
  const detectParams = useAppStore((s) => s.detectParams)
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
  const buildDetectParams = useCallback(
    (): Record<string, unknown> => ({
      input: meta?.source ?? 'drone data/WGR17-002.tif',
      ...(job ? { job } : {}),
      workers: detectParams.workers,
      target_density_per_ha: detectParams.targetDensity,
      elevation_core_chm: detectParams.chmCore,
      elevation_veto_chm: detectParams.chmVeto,
      min_gap_width_m: detectParams.minGapWidthM,
      min_area: detectParams.minAreaSqm,
      auto_build_derived: detectParams.autoBuildDerived,
      allow_off_row: detectParams.allowOffRow,
    }),
    [meta, detectParams, job],
  )

  /** 真正启动 sidecar */
  const startDetect = useCallback(
    async (params: Record<string, unknown>, withRoi: boolean) => {
      setStarting(true)
      try {
        const launchParams = {
          ...params,
          auto_build_derived: detectParams.autoBuildDerived,
          allow_off_row: detectParams.allowOffRow,
        }
        const r = await runDetect({ params: launchParams, roi: withRoi && roi ? roi : undefined })
        if (!r.ok) {
          pushLog(r.message)
          detectFinish({ ok: false, elapsedS: 0, gaps: 0, areaSqm: 0, message: r.message })
          return
        }
        detectBegin()
        const presetLabel =
          detectParams.chmPreset === 'custom'
            ? '自定义'
            : ({ mature: '成熟林', mid: '中龄林', young: '幼龄林' } as const)[
                detectParams.chmPreset as 'mature' | 'mid' | 'young'
              ]
        const geomSuffix =
          Math.abs(detectParams.minGapWidthM - 1.6) > 1e-6 ||
          Math.abs(detectParams.minAreaSqm - 30) > 1e-6
            ? ` · 断颈 ${detectParams.minGapWidthM.toFixed(1)}m / 底层去噪 ${detectParams.minAreaSqm}m²`
            : ''
        const rowModeLabel = detectParams.allowOffRow ? '允许离行(≤2.2m)' : '严格对行'
        pushLog(
          `检测已启动（${detectParams.workers} 进程 · 目标密度 ${detectParams.targetDensity}` +
            ` · CHM ${presetLabel} ${detectParams.chmCore.toFixed(1)}/${detectParams.chmVeto.toFixed(1)} m` +
            ` · ${rowModeLabel}` +
            `${geomSuffix}` +
            ` · ${withRoi && roi ? '只跑圈选范围' : '整幅影像'}）`,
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
    [roi, pushLog, detectBegin, detectFinish, detectParams],
  )

  /** 点「开始检测」：先预检，全绿直接跑；有 warn / error 弹对话框确认。 */
  const doDetect = useCallback(async () => {
    if (starting || detect.running) return
    const withRoi = detectParams.useRoi && !!roi
    const params = buildDetectParams()
    setStarting(true)
    try {
      const pf = await preflightDetect({
        ...params,
        ...(withRoi && roi ? { roi_geojson: roi } : {}),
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
  }, [starting, detect.running, detectParams, roi, buildDetectParams, startDetect, pushLog])

  const openSettings = useCallback((intent: 'edit' | 'detect') => {
    setSettingsIntent(intent)
    setShowSettings(true)
  }, [])

  const closeSettings = useCallback(() => {
    setShowSettings(false)
    setSettingsIntent('edit')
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
    openSettings,
    closeSettings,
    startDetect,
    doDetect,
    onDetect,
  }
}
