import { useCallback, useEffect, useRef, useState } from 'react'
import {
  exportDiagnosticBundle,
  getQueueStatus,
  isTauri,
  listTasks,
  onTaskQueueUpdate,
  openPath,
  openTask as apiOpenTask,
  updateTask as apiUpdateTask,
  waitBackend,
  type AppStatus,
  type QueueStatus,
  type TaskView,
} from '../api/backend'
import { isUnreviewed } from '../lib/selection'
import { zonesFromFeatureCollection, zonesToFeatureCollection } from '../lib/zones'
import { useAppStore } from '../store/useAppStore'

interface UseTaskCenterOptions {
  job: string | null
  absorbStatus: (st: AppStatus) => void
  pushNotice: (msg: string) => void
  probeAndLoad: (opts?: { fromWizard?: boolean }) => Promise<void>
  setSwitchingBlock: (busy: boolean) => void
  resetForTaskSwitch: () => void
}

/**
 * 任务中心（Home Page）状态与双向同步 Hook：
 * - 顶层视图切换（home / workspace）
 * - 任务列表 + 后台串行队列实时订阅
 * - 从任务中心进入工作区（恢复单任务独立参数与 ROI）
 * - 工作区 ROI / 检测参数 / 复核进度 / 导出状态自动回写 tasks.json
 * - 一键导出排障诊断包
 */
export function useTaskCenter({
  job,
  absorbStatus,
  pushNotice,
  probeAndLoad,
  setSwitchingBlock,
  resetForTaskSwitch,
}: UseTaskCenterOptions) {
  const [view, setView] = useState<'home' | 'workspace'>(() => {
    if (typeof window === 'undefined') return 'workspace'
    const qs = new URLSearchParams(window.location.search)
    if (qs.has('home')) return 'home'
    if (isTauri()) return 'home'
    const wsFlags = [
      'mock',
      'detect',
      'settings',
      'roi',
      'zones',
      'wizard',
      'pf',
      'val',
      'blocks',
      'help',
      'resume',
      'derived',
      'gapsError',
      'p1',
      'p2',
    ]
    if (wsFlags.some((k) => qs.has(k))) return 'workspace'
    return 'home'
  })

  const [tasks, setTasks] = useState<TaskView[]>([])
  const [tasksLoading, setTasksLoading] = useState(false)
  const [queueStatus, setQueueStatus] = useState<QueueStatus>({
    running: false,
    active: null,
    pending: [],
    total_batch: 0,
    completed_batch: 0,
  })

  const hydratedTaskJob = useRef<string | null>(null)
  const lastSyncedRoi = useRef<typeof roi>(null)
  const lastSyncedZones = useRef<typeof zones | null>(null)
  const lastSyncedDetectParams = useRef<typeof detectParams | null>(null)

  const pushLog = useAppStore((s) => s.pushLog)
  const setRoi = useAppStore((s) => s.setRoi)
  const roi = useAppStore((s) => s.roi)
  const setZones = useAppStore((s) => s.setZones)
  const zones = useAppStore((s) => s.zones)
  const detectParams = useAppStore((s) => s.detectParams)
  const gaps = useAppStore((s) => s.gaps)
  const editRev = useAppStore((s) => s.editRev)
  const exportSnap = useAppStore((s) => s.exportSnap)

  const refreshTasks = useCallback(async () => {
    setTasksLoading(true)
    try {
      const [list, q] = await Promise.all([listTasks(), getQueueStatus()])
      setTasks(list)
      setQueueStatus(q)
    } finally {
      setTasksLoading(false)
    }
  }, [])

  // 启动时加载任务列表并订阅后台队列实时更新（支持“边跑队列边复核”）
  useEffect(() => {
    void refreshTasks()
    let alive = true
    let unsub: (() => void) | undefined
    void onTaskQueueUpdate((q) => {
      if (!alive) return
      setQueueStatus(q)
      void listTasks().then((list) => {
        if (alive) setTasks(list)
      })
    }).then((u) => {
      if (alive) unsub = u
      else u()
    })
    return () => {
      alive = false
      unsub?.()
    }
  }, [refreshTasks])

  // 单任务检测（不走队列）在跑时轮询刷新（2026-12-02）：队列有 task-queue-update 事件推送，
  // 单任务检测没有 —— 用户在任务中心等着时，卡片会一直停在「检测中」，直到手动刷新。
  // 只在"有任务是 running、但队列不在跑"时才轮询，检测一结束（状态变 done / error）自动停。
  const singleRunActive = tasks.some((t) => t.status === 'running') && !queueStatus?.running
  useEffect(() => {
    if (!singleRunActive) return
    const timer = window.setInterval(() => {
      void listTasks().then(setTasks)
    }, 3000)
    return () => window.clearInterval(timer)
  }, [singleRunActive])

  /** 从任务中心打开指定任务进入工作区（恢复该任务独立的 ROI 与检测参数） */
  const onOpenTaskFromHome = useCallback(
    async (taskId: string) => {
      setSwitchingBlock(true)
      hydratedTaskJob.current = null
      lastSyncedRoi.current = null
      lastSyncedZones.current = null
      lastSyncedDetectParams.current = null
      try {
        const pickedTask = tasks.find((t) => t.id === taskId || t.job === taskId) ?? null
        const st = await apiOpenTask(taskId)
        absorbStatus(st)
        resetForTaskSwitch()
        if (pickedTask?.detect_params) {
          // workers 属于当前机器硬件设置，不让旧任务记录里的跨机核数覆盖本机设置
          const { workers: _ignoredWorkers, ...taskOnlyParams } = pickedTask.detect_params
          useAppStore.getState().setDetectParam(taskOnlyParams)
        }
        setRoi(pickedTask?.roi_geojson ?? null)
        setZones(zonesFromFeatureCollection(pickedTask?.zones_geojson))
        setView('workspace')
        if (isTauri()) {
          const ok = await waitBackend(60_000)
          if (!ok) {
            pushNotice(
              '打开任务后影像服务 60 秒内没有应答。请点右上角状态灯重试，或查看 app.log。',
            )
          }
        }
        await probeAndLoad({ fromWizard: true })
        hydratedTaskJob.current = st.job ?? pickedTask?.job ?? null
        const curState = useAppStore.getState()
        lastSyncedRoi.current = curState.roi
        lastSyncedZones.current = curState.zones
        lastSyncedDetectParams.current = curState.detectParams
        void refreshTasks()
      } finally {
        setSwitchingBlock(false)
      }
    },
    [absorbStatus, probeAndLoad, pushNotice, refreshTasks, resetForTaskSwitch, setRoi, setZones, setSwitchingBlock, tasks],
  )

  // 工作区内编辑 ROI 时，只回写 ROI（避免把未运行的全局/工作区参数覆盖到单任务专属预设上）
  useEffect(() => {
    if (!isTauri() || !job || view !== 'workspace') return
    if (hydratedTaskJob.current !== job) return
    if (roi === lastSyncedRoi.current) return
    const timer = window.setTimeout(() => {
      lastSyncedRoi.current = roi
      void apiUpdateTask({
        task_id: job,
        roi_geojson: roi ?? undefined,
        clear_roi: roi == null,
      })
    }, 500)
    return () => window.clearTimeout(timer)
  }, [job, view, roi])

  // 工作区内画 / 删分区时，只回写分区（与 ROI 分开存：ROI 受 useRoi 开关管，分区不受）
  useEffect(() => {
    if (!isTauri() || !job || view !== 'workspace') return
    if (hydratedTaskJob.current !== job) return
    if (zones === lastSyncedZones.current) return
    const timer = window.setTimeout(() => {
      lastSyncedZones.current = zones
      const fc = zonesToFeatureCollection(zones)
      void apiUpdateTask({
        task_id: job,
        zones_geojson: fc ?? undefined,
        clear_zones: fc == null,
      })
    }, 500)
    return () => window.clearTimeout(timer)
  }, [job, view, zones])

  // 工作区内调整检测参数时，只回写 detect_params（避免把旧 ROI 状态带回写）
  useEffect(() => {
    if (!isTauri() || !job || view !== 'workspace') return
    if (hydratedTaskJob.current !== job) return
    if (detectParams === lastSyncedDetectParams.current) return
    const timer = window.setTimeout(() => {
      lastSyncedDetectParams.current = detectParams
      void apiUpdateTask({
        task_id: job,
        detect_params: detectParams,
      })
    }, 500)
    return () => window.clearTimeout(timer)
  }, [job, view, detectParams])

  // 把当前工作区的复核进度 / 导出状态轻量回写到 tasks.json，确保返回任务中心时进度准确
  useEffect(() => {
    if (!isTauri() || !job || view !== 'workspace' || gaps.length === 0) return
    const timer = window.setTimeout(() => {
      let reviewed = 0
      let totalArea = 0
      for (const f of gaps) {
        if (!isUnreviewed(f)) reviewed++
        totalArea += f.properties.area_sqm ?? 0
      }
      void apiUpdateTask({
        task_id: job,
        gap_count: gaps.length,
        total_area_sqm: Math.round(totalArea * 100) / 100,
        reviewed_count: reviewed,
        review_total: gaps.length,
        exported_at: exportSnap ? Math.floor(Date.now() / 1000) : undefined,
      })
    }, 800)
    return () => window.clearTimeout(timer)
  }, [job, view, gaps, editRev, exportSnap])

  /** 一键导出排障诊断包（.zip）并打开所在目录 */
  const onExportDiag = useCallback(async () => {
    try {
      pushLog('正在打包排障诊断包…')
      const res = await exportDiagnosticBundle()
      const msg = `排障诊断包已生成：${res.zip}（${res.size_kb} KB，含 ${res.entries.length} 项）`
      pushLog(msg)
      pushNotice(msg)
      const folder = res.zip.replace(/[\\/][^\\/]+$/, '')
      if (folder) void openPath(folder).catch(() => {})
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      pushLog(`导出诊断包失败：${msg}`)
      pushNotice(`导出诊断包失败：${msg}`)
    }
  }, [pushLog, pushNotice])

  return {
    view,
    setView,
    tasks,
    tasksLoading,
    queueStatus,
    refreshTasks,
    onOpenTaskFromHome,
    onExportDiag,
  }
}
