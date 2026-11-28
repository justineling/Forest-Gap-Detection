import { useEffect } from 'react'
import { onSidecarEvent, onSidecarLog } from '../api/backend'
import { useAppStore } from '../store/useAppStore'
import type { DetectProgress } from '../types'

/**
 * 订阅 Tauri 宿主的 sidecar NDJSON 事件流与日志流，驱动检测进度条、告警日志和结果重载。
 * 浏览器模式下 `onSidecarEvent` 返回空退订函数，不会触碰 Tauri IPC。
 */
export function useSidecarEvents(
  onReloadRerun: () => Promise<void> | void,
  activeJob?: string | null,
): void {
  const pushLog = useAppStore((s) => s.pushLog)
  const detectBegin = useAppStore((s) => s.detectBegin)
  const detectProgress = useAppStore((s) => s.detectProgress)
  const detectFinish = useAppStore((s) => s.detectFinish)
  const markWorkflow = useAppStore((s) => s.markWorkflow)

  useEffect(() => {
    let alive = true
    let unEvent: (() => void) | undefined
    let unLog: (() => void) | undefined

    void onSidecarEvent((ev) => {
      // 边跑队列边复核：如果这条 sidecar 事件来自后台队列里的**其它区块**，
      // 不要污染当前工作区的进度条，也不要重载当前区块的结果。
      const evJob = typeof ev._job === 'string' && ev._job ? ev._job : null
      if (evJob && activeJob && evJob !== activeJob) {
        return
      }

      const t = String(ev.event ?? '')
      if (t === 'started') {
        detectBegin()
      } else if (t === 'progress') {
        detectProgress(ev as DetectProgress)
        const m = String(ev.message ?? '')
        if (m) pushLog(m)
      } else if (t === 'result') {
        const summary = (ev.summary ?? {}) as Record<string, unknown>
        const n = Number(summary.total_gap_count ?? 0)
        const area = Number(
          summary.plantable_area_definite_sqm ?? summary.plantable_area_sqm ?? 0,
        )
        const el = Number(ev.elapsed_s ?? 0)
        const fmt = (v: number) => v.toLocaleString()
        detectFinish({
          ok: true,
          elapsedS: el,
          gaps: n,
          areaSqm: area,
          message:
            `${fmt(n)} 块空地 · ${fmt(Math.round(area))} m² · 用时 ` +
            `${Math.floor(el / 60)} 分 ${Math.round(el % 60)} 秒 · 结果已载入`,
        })
        markWorkflow({ detected: true })
        pushLog('检测完成，正在重新载入结果（合并人工编辑）…')
        void onReloadRerun()
      } else if (t === 'error') {
        const code = String(ev.code ?? '-')
        const msg = String(ev.message ?? '')
        detectFinish({
          ok: false,
          elapsedS: 0,
          gaps: 0,
          areaSqm: 0,
          message: `[${code}] ${msg}`,
        })
        pushLog(`检测失败 [${code}] ${msg}`)
      } else if (t === 'warn') {
        pushLog(`⚠️ [${String(ev.code ?? '-')}] ${String(ev.message ?? '')}`)
      } else if (t === 'log') {
        const m = String(ev.message ?? '')
        if (m) pushLog(m)
      } else if (t === 'raw') {
        pushLog(`[sidecar] ${String(ev.line ?? '')}`)
      }
    }).then((u) => {
      if (alive) unEvent = u
      else u()
    })

    void onSidecarLog((line) => pushLog(`[py] ${line}`)).then((u) => {
      if (alive) unLog = u
      else u()
    })

    return () => {
      alive = false
      unEvent?.()
      unLog?.()
    }
  }, [onReloadRerun, activeJob, pushLog, detectBegin, detectProgress, detectFinish, markWorkflow])
}
