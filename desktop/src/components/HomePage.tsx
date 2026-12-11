import { useEffect, useMemo, useState } from 'react'
import {
  cancelQueueTask,
  createTask,
  deleteTask,
  enqueueDetectTasks,
  getStatus,
  isTauri,
  openOutputDir,
  pickFile,
  pickImageFiles,
  updateTask,
  type QueueStatus,
  type TaskView,
} from '../api/backend'
import {
  basenameOf,
  canBatchDetect,
  filterTasks,
  formatRelativeTime,
  jobDiffersFromName,
  parentDirName,
  sameImageSiblings,
  summarizeTaskStats,
  taskPhaseMeta,
  type ImageSibling,
  type TaskFilterTab,
} from '../lib/tasks'
import { formatArea } from '../lib/estimate'
import { CHM_PRESETS, matchPreset, presetByKey, type ChmPreset } from '../lib/chm'
import { useI18n } from '../lib/useI18n'
import {
  clampMinAreaSqm,
  clampMinGapWidthM,
  DEFAULT_MIN_AREA_SQM,
  DEFAULT_MIN_GAP_WIDTH_M,
  useAppStore,
} from '../store/useAppStore'
import DetectSettings from './DetectSettings'
import FieldCheckinDialog from './FieldCheckinDialog'
import ChangeCompareDialog from './ChangeCompareDialog'

interface Props {
  tasks: TaskView[]
  loading: boolean
  queue: QueueStatus
  onRefresh: () => Promise<void> | void
  onOpenTask: (taskId: string) => Promise<void> | void
  onOpenSettings: () => void
  onExportDiag?: () => Promise<void> | void
}

/**
 * 任务中心（Home Page）。
 *
 * 1 个 Task = 1 张正射影像 + 对应的检测结果 / 复核进度 / 导出状态。
 * 解决两个核心痛点：
 *   1. 打开软件不再直接面对几十个 GIS 控件，先清晰管理要作业的地块；
 *   2. 支持勾选多个任务加入后台串行检测队列，且队列运行时仍可点开已完成任务进行复核（边跑边审）。
 */
export default function HomePage({
  tasks,
  loading,
  queue,
  onRefresh,
  onOpenTask,
  onOpenSettings,
  onExportDiag,
}: Props) {
  const { locale, toggleLocale } = useI18n()
  const isEn = locale === 'en'
  const detectParams = useAppStore((s) => s.detectParams)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const toggleAreaUnit = useAppStore((s) => s.toggleAreaUnit)

  const [tab, setTab] = useState<TaskFilterTab>('all')
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [busyMsg, setBusyMsg] = useState<string | null>(null)
  const [errMsg, setErrMsg] = useState<string | null>(null)
  const [openingId, setOpeningId] = useState<string | null>(null)

  // 新建任务弹窗
  const [showCreate, setShowCreate] = useState(false)
  const [newImage, setNewImage] = useState('')
  const [newGaps, setNewGaps] = useState('')
  const [newName, setNewName] = useState('')
  const [newNotes, setNewNotes] = useState('')
  const [creating, setCreating] = useState(false)

  // 重命名弹窗（行内轻量态）
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [renameVal, setRenameVal] = useState('')

  // 单任务独立参数弹窗（支持混跑幼龄林/成熟林及控制是否启用该任务已存 ROI）
  const [cfgTask, setCfgTask] = useState<TaskView | null>(null)
  const [cfgChmAuto, setCfgChmAuto] = useState(true)
  const [cfgPreset, setCfgPreset] = useState<ChmPreset>('mature')
  const [cfgDensity, setCfgDensity] = useState('150')
  const [cfgUseRoi, setCfgUseRoi] = useState(true)
  /** 任务专属放样策略（检测时也用：决定零点连片降为林间空隙），每个任务可以不同 */
  const [cfgOffRow, setCfgOffRow] = useState(false)
  const [cfgMinGapWidth, setCfgMinGapWidth] = useState(String(DEFAULT_MIN_GAP_WIDTH_M))
  const [cfgMinArea, setCfgMinArea] = useState(String(DEFAULT_MIN_AREA_SQM))
  const [cfgSaving, setCfgSaving] = useState(false)

  // 外业回传验收弹窗 & 多期航拍变化对比弹窗
  const [checkinTaskId, setCheckinTaskId] = useState<string | null | undefined>(undefined)
  const [showCompare, setShowCompare] = useState(false)
  /** 待确认参数后入队检测的任务 ID 列表（防误触：任务中心运行/批量检测前先弹参数确认窗） */
  const [pendingQueueIds, setPendingQueueIds] = useState<string[] | null>(null)
  /** 移除任务弹窗（可选是否同步清理磁盘上的 output/<job>/ 输出目录） */
  const [delTask, setDelTask] = useState<TaskView | null>(null)
  const [delOutputs, setDelOutputs] = useState(false)
  const [delBusy, setDelBusy] = useState(false)

  useEffect(() => {
    if (!delTask) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !delBusy) setDelTask(null)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [delTask, delBusy])

  const openTaskConfig = (t: TaskView) => {
    const dp = t.detect_params
    const core = dp?.chmCore ?? detectParams.chmCore
    const veto = dp?.chmVeto ?? detectParams.chmVeto
    setCfgChmAuto(dp?.chmAuto ?? detectParams.chmAuto)
    setCfgPreset(dp?.chmPreset ?? matchPreset(core, veto))
    setCfgDensity(String(dp?.targetDensity ?? detectParams.targetDensity))
    setCfgUseRoi(dp?.useRoi ?? true)
    setCfgOffRow(dp?.allowOffRow ?? detectParams.allowOffRow)
    setCfgMinGapWidth(String(dp?.minGapWidthM ?? detectParams.minGapWidthM))
    setCfgMinArea(String(dp?.minAreaSqm ?? detectParams.minAreaSqm))
    setCfgTask(t)
  }

  const saveTaskConfig = async (resetToGlobal: boolean) => {
    if (!cfgTask) return
    setCfgSaving(true)
    try {
      if (resetToGlobal) {
        await updateTask({ task_id: cfgTask.id, clear_detect_params: true })
      } else {
        const spec = presetByKey(cfgPreset)
        const parsedDensity = Number(cfgDensity)
        const density =
          Number.isFinite(parsedDensity) && parsedDensity >= 50 && parsedDensity <= 300
            ? parsedDensity
            : detectParams.targetDensity
        const parsedGapWidth = Number(cfgMinGapWidth)
        const minGapWidthM =
          cfgMinGapWidth.trim() !== '' && Number.isFinite(parsedGapWidth)
            ? clampMinGapWidthM(parsedGapWidth)
            : detectParams.minGapWidthM
        const parsedMinArea = Number(cfgMinArea)
        const minAreaSqm =
          cfgMinArea.trim() !== '' && Number.isFinite(parsedMinArea)
            ? clampMinAreaSqm(parsedMinArea)
            : detectParams.minAreaSqm
        await updateTask({
          task_id: cfgTask.id,
          detect_params: {
            ...(cfgTask.detect_params ?? {}),
            chmAuto: cfgChmAuto,
            chmPreset: cfgPreset,
            chmCore: spec ? spec.core : (cfgTask.detect_params?.chmCore ?? detectParams.chmCore),
            chmVeto: spec ? spec.veto : (cfgTask.detect_params?.chmVeto ?? detectParams.chmVeto),
            targetDensity: density,
            allowOffRow: cfgOffRow,
            minGapWidthM,
            minAreaSqm,
            useRoi: cfgUseRoi,
          },
        })
      }
      setCfgTask(null)
      await onRefresh()
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    } finally {
      setCfgSaving(false)
    }
  }

  const stats = useMemo(() => summarizeTaskStats(tasks), [tasks])
  const visible = useMemo(() => filterTasks(tasks, tab, query), [tasks, tab, query])
  // 同一张影像的其他任务：按**全部**任务算（筛选后也要能看出"这张图还有别的任务"）
  const siblings = useMemo(() => sameImageSiblings(tasks), [tasks])

  // 数据根：用来拼"打开这个任务的输出目录"的绝对路径（浏览器模式为空，按钮不可用）
  const [dataRoot, setDataRoot] = useState<string>('')
  useEffect(() => {
    if (!isTauri()) return
    void getStatus().then((s) => setDataRoot((s.data_root ?? '').replace(/^\\\\\?\\/, '').replace(/[\\/]+$/, '')))
  }, [])

  /** 在资源管理器里打开 output/<job>/（目录还不存在时回落 output/） */
  const openTaskDir = async (job: string) => {
    if (!isTauri() || !dataRoot) return
    try {
      await openOutputDir(`${dataRoot}\\output\\${job}`)
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    }
  }

  /** 同影像任务的说明（悬停可见）：每个任务写哪个目录、影像在哪个文件夹、会不会互相覆盖 */
  const siblingTitle = (t: TaskView, sibs: ImageSibling[]): string => {
    const lines = [
      isEn
        ? `${sibs.length + 1} tasks use an image named ${basenameOf(t.image)} (compared by file name only — same name does not guarantee the same image):`
        : `文件名为 ${basenameOf(t.image)} 的影像共有 ${sibs.length + 1} 个任务（只比较文件名，同名不一定是同一张图）：`,
      `· ${isEn ? 'this task' : '本任务'} → output/${t.job}/  (${t.image.replace(/^\\\\\?\\/, '')})`,
      ...sibs.map((s) => `· 「${s.name}」 → output/${s.job}/  (${s.image.replace(/^\\\\\?\\/, '')})`),
      isEn
        ? 'Different folders = results never overwrite each other; same folder = the later run overwrites the earlier one.'
        : '目录不同 = 结果互不覆盖；目录相同 = 后跑的检测会覆盖先跑的结果。',
    ]
    return lines.join('\n')
  }

  const eligibleVisible = useMemo(() => visible.filter(canBatchDetect), [visible])
  const allVisibleSelected =
    eligibleVisible.length > 0 && eligibleVisible.every((t) => selected.has(t.id))

  const toggleOne = (id: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const toggleAllVisible = () => {
    if (allVisibleSelected) {
      setSelected((prev) => {
        const next = new Set(prev)
        for (const t of eligibleVisible) next.delete(t.id)
        return next
      })
    } else {
      setSelected((prev) => {
        const next = new Set(prev)
        for (const t of eligibleVisible) next.add(t.id)
        return next
      })
    }
  }

  const buildBatchParams = () => {
    const dp = useAppStore.getState().detectParams
    return {
      workers: dp.workers,
      target_density_per_ha: dp.targetDensity,
      elevation_auto_chm: dp.chmAuto,
      elevation_core_chm: dp.chmCore,
      elevation_veto_chm: dp.chmVeto,
      allow_off_row: dp.allowOffRow,
      forest_mode: dp.forestMode ?? 'exclude',
    }
  }

  const runBatch = async (ids: string[]) => {
    if (ids.length === 0) return
    setErrMsg(null)
    setBusyMsg(isEn ? `Queueing ${ids.length} task(s)…` : `正在加入检测队列（${ids.length} 个任务）…`)
    try {
      await enqueueDetectTasks(ids, buildBatchParams())
      setSelected((prev) => {
        const next = new Set(prev)
        for (const id of ids) next.delete(id)
        return next
      })
      await onRefresh()
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    } finally {
      setBusyMsg(null)
    }
  }

  const handleOpen = async (id: string) => {
    setErrMsg(null)
    setOpeningId(id)
    try {
      await onOpenTask(id)
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    } finally {
      setOpeningId(null)
    }
  }

  const handleDelete = (t: TaskView) => {
    setErrMsg(null)
    setDelOutputs(false)
    setDelTask(t)
  }

  const confirmDelete = async () => {
    if (!delTask) return
    setDelBusy(true)
    setErrMsg(null)
    try {
      const targetId = delTask.id
      await deleteTask(targetId, delOutputs)
      setSelected((prev) => {
        const next = new Set(prev)
        next.delete(targetId)
        return next
      })
      setDelTask(null)
      await onRefresh()
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    } finally {
      setDelBusy(false)
    }
  }

  const handleBatchImport = async () => {
    if (!isTauri()) {
      setErrMsg(isEn ? 'Available in desktop app only.' : '批量导入仅在桌面端可用。')
      return
    }
    setErrMsg(null)
    const files = await pickImageFiles()
    if (files.length === 0) return
    setBusyMsg(isEn ? `Importing ${files.length} image(s)…` : `正在导入 ${files.length} 张影像…`)
    try {
      const createdIds: string[] = []
      for (const f of files) {
        const tv = await createTask({ image: f })
        createdIds.push(tv.id)
      }
      await onRefresh()
      if (createdIds.length > 0) {
        setSelected((prev) => {
          const next = new Set(prev)
          for (const id of createdIds) next.add(id)
          return next
        })
      }
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    } finally {
      setBusyMsg(null)
    }
  }

  const submitCreate = async (openImmediately: boolean) => {
    if (!newImage.trim()) {
      setErrMsg(isEn ? 'Please select an orthomosaic (.tif) file.' : '请先选择正射影像（.tif）')
      return
    }
    setCreating(true)
    setErrMsg(null)
    try {
      const tv = await createTask({
        image: newImage.trim(),
        name: newName.trim() || undefined,
        gaps: newGaps.trim() || undefined,
        notes: newNotes.trim() || undefined,
      })
      setShowCreate(false)
      setNewImage('')
      setNewGaps('')
      setNewName('')
      setNewNotes('')
      await onRefresh()
      if (openImmediately) {
        await handleOpen(tv.id)
      }
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : String(e))
    } finally {
      setCreating(false)
    }
  }

  const commitRename = async (id: string) => {
    const trimmed = renameVal.trim()
    setRenamingId(null)
    if (!trimmed) return
    try {
      await updateTask({ task_id: id, name: trimmed })
      await onRefresh()
    } catch {
      /* 忽略 */
    }
  }

  const activeSelectedIds = [...selected].filter((id) => {
    const t = tasks.find((x) => x.id === id)
    return t ? canBatchDetect(t) : false
  })

  return (
    <div className="home-root">
      <header className="home-header">
        <div className="tb-brand">
          <b>Forest Gap</b>
          <span className="tb-brand-sub">{isEn ? 'Task Center' : '任务中心'}</span>
        </div>

        <div className="home-header-actions">
          <button
            type="button"
            className="btn tiny mono"
            onClick={toggleAreaUnit}
            title={isEn ? 'Toggle global area unit (ha / m²)' : '切换全局面积单位（ha 公顷 / m² 平方米）'}
          >
            {areaUnit === 'ha' ? 'ha' : 'm²'}
          </button>
          <button
            type="button"
            className="btn tiny mono"
            onClick={toggleLocale}
            title={isEn ? 'Switch language' : '切换中英文'}
          >
            {locale === 'zh' ? 'EN' : '中文'}
          </button>
          {onExportDiag && (
            <button
              type="button"
              className="btn tiny"
              onClick={() => void onExportDiag()}
              title={isEn ? 'Export diagnostic bundle (.zip) for fast troubleshooting' : '一键打包环境信息、配置与日志 (.zip)，用于快速排障'}
            >
              {isEn ? 'Diagnostics' : '导出诊断包'}
            </button>
          )}
          <button
            type="button"
            className="btn tiny"
            onClick={() => setCheckinTaskId(null)}
            title={isEn ? 'Import mobile field planting check-in JSON & photos' : '导入外业手机回传的补种打卡验收包（含现场照片与 GPS 偏差）'}
          >
            {isEn ? '📱 Field Check-in' : '📱 外业验收'}
          </button>
          <button
            type="button"
            className="btn tiny"
            onClick={() => setShowCompare(true)}
            title={isEn ? 'Compare two survey periods to measure survival rate and new mortality' : '对比同一地块两期航拍结果，统计上次补种成活率与新发缺株'}
          >
            {isEn ? '📊 Multi-Period Compare' : '📊 多期对比'}
          </button>
          <button
            type="button"
            className="btn tiny"
            onClick={onOpenSettings}
            title={isEn ? 'Configure default detection parameters' : '配置批量与默认检测参数'}
          >
            {isEn ? 'Detect Params' : '检测参数'}
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => void handleBatchImport()}
            title={isEn ? 'Select multiple GeoTIFF images to create tasks in batch' : '一次选多张正射影像，快速创建多个任务'}
          >
            {isEn ? 'Batch Import…' : '批量导入影像…'}
          </button>
          <button
            type="button"
            className="btn primary"
            onClick={() => {
              setErrMsg(null)
              setShowCreate(true)
            }}
          >
            {isEn ? '+ New Task' : '+ 新建任务'}
          </button>
        </div>
      </header>

      <div className="home-main">
        {/* 顶部 4 个紧凑统计块 */}
        <section className="home-kpis" aria-label={isEn ? 'Overview' : '任务概览'}>
          <div className="home-kpi">
            <span className="hk-label">{isEn ? 'Total Tasks' : '全部任务'}</span>
            <b className="hk-val mono">{stats.total}</b>
          </div>
          <div className="home-kpi">
            <span className="hk-label">{isEn ? 'Ready / Reviewing' : '待复核 / 复核中'}</span>
            <b className="hk-val mono accent">{stats.readyReview}</b>
          </div>
          <div className="home-kpi">
            <span className="hk-label">{isEn ? 'Exported' : '已导出交付'}</span>
            <b className="hk-val mono ok">{stats.exported}</b>
          </div>
          <div className="home-kpi">
            <span className="hk-label">{isEn ? 'Queue Active' : '后台检测队列'}</span>
            <b className="hk-val mono warn">{stats.running + stats.queued}</b>
          </div>
        </section>

        {/* 后台多任务检测队列实时状态卡片 */}
        {(queue.running || queue.pending.length > 0) && (
          <section className="home-queue-card" aria-label="后台检测队列">
            <div className="hq-head">
              <div className="hq-title">
                <span className="dot ok" aria-hidden />
                <b>
                  {isEn ? 'Batch Detection Queue Running' : '后台批量检测运行中'}
                </b>
                <span className="mono dim">
                  {queue.total_batch > 0
                    ? `${Math.min(queue.completed_batch + 1, queue.total_batch)} / ${queue.total_batch}`
                    : ''}
                </span>
                <span className="hq-tip dim">
                  {isEn
                    ? 'You can open any completed task to review while the queue runs.'
                    : '排队检测期间，你可以直接点开其他已完成任务进入复核（互不阻塞）。'}
                </span>
              </div>
              <button
                type="button"
                className="btn tiny danger"
                onClick={() => void cancelQueueTask(null).then(() => onRefresh())}
              >
                {isEn ? 'Stop All' : '全部中止'}
              </button>
            </div>

            {queue.active && (
              <div className="hq-active">
                <div className="hq-active-row">
                  <span className="hq-name">{queue.active.name}</span>
                  <span className="hq-stage dim">{queue.active.stage}</span>
                  <b className="mono accent">{Math.round(queue.active.pct)}%</b>
                  <button
                    type="button"
                    className="btn tiny"
                    onClick={() => void cancelQueueTask(queue.active!.task_id).then(() => onRefresh())}
                  >
                    {isEn ? 'Skip' : '跳过此块'}
                  </button>
                </div>
                <div className="hq-track">
                  <div
                    className="hq-fill"
                    style={{ width: `${Math.max(2, Math.min(100, queue.active.pct))}%` }}
                  />
                </div>
              </div>
            )}

            {queue.pending.length > 0 && (
              <div className="hq-pending">
                <span className="dim">{isEn ? 'Up next:' : '排队中：'}</span>
                {queue.pending.map((p, idx) => (
                  <span key={p.task_id} className="hq-chip">
                    <span className="mono dim">#{idx + 1}</span> {p.name}
                    <button
                      type="button"
                      className="hq-chip-x"
                      title={isEn ? 'Remove from queue' : '移出队列'}
                      onClick={() => void cancelQueueTask(p.task_id).then(() => onRefresh())}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
          </section>
        )}

        {(errMsg || busyMsg) && (
          <div className={errMsg ? 'home-banner err' : 'home-banner info'} role="status">
            <span>{errMsg ?? busyMsg}</span>
            {errMsg && (
              <button type="button" className="btn tiny" onClick={() => setErrMsg(null)}>
                ✕
              </button>
            )}
          </div>
        )}

        {/* 筛选 + 批量操作条 */}
        <div className="home-toolbar">
          <div className="home-tabs" role="tablist">
            {(
              [
                ['all', isEn ? 'All' : '全部', stats.total],
                ['idle', isEn ? 'Pending' : '待检测', stats.idle + stats.running + stats.queued],
                ['review', isEn ? 'Review' : '待复核', stats.readyReview],
                ['exported', isEn ? 'Exported' : '已导出', stats.exported],
              ] as const
            ).map(([k, label, n]) => (
              <button
                key={k}
                type="button"
                role="tab"
                aria-selected={tab === k}
                className={tab === k ? 'home-tab active' : 'home-tab'}
                onClick={() => setTab(k)}
              >
                {label} <span className="mono dim">{n}</span>
              </button>
            ))}
          </div>

          <div className="home-toolbar-right">
            <input
              type="search"
              className="home-search"
              placeholder={isEn ? 'Search tasks or image path…' : '搜索任务名或影像路径…'}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <button
              type="button"
              className="btn tiny"
              onClick={() => void onRefresh()}
              disabled={loading}
              title={isEn ? 'Refresh task list' : '刷新任务状态'}
            >
              {isEn ? 'Refresh' : '刷新'}
            </button>
          </div>
        </div>

        {/* 批量选择与批量运行条 */}
        <div className="home-batch-bar">
          <label className="chk home-sel-all">
            <input
              type="checkbox"
              checked={allVisibleSelected}
              disabled={eligibleVisible.length === 0}
              onChange={toggleAllVisible}
            />
            <span>
              {activeSelectedIds.length > 0
                ? isEn
                  ? `${activeSelectedIds.length} selected`
                  : `已勾选 ${activeSelectedIds.length} 个任务`
                : isEn
                  ? 'Select tasks for batch detection'
                  : '勾选多个任务可一键加入后台批量检测队列'}
            </span>
          </label>
          <div className="home-batch-actions">
            {activeSelectedIds.length > 0 && (
              <>
                <span className="dim mono home-batch-params">
                  {detectParams.workers}W · {detectParams.targetDensity} /ha ·{' '}
                  {detectParams.chmAuto
                    ? 'CHM 自动'
                    : `CHM ${detectParams.chmCore.toFixed(1)}/${detectParams.chmVeto.toFixed(1)}`}{' '}
                  · {detectParams.allowOffRow ? '可离行≤2.2m' : '严格对行'}
                </span>
                <button
                  type="button"
                  className="btn primary"
                  onClick={() => setPendingQueueIds(activeSelectedIds)}
                >
                  {isEn
                    ? `▶ Run Batch Detect (${activeSelectedIds.length})`
                    : `▶ 批量运行检测（${activeSelectedIds.length} 个）`}
                </button>
                <button
                  type="button"
                  className="btn tiny"
                  onClick={() => setSelected(new Set())}
                >
                  {isEn ? 'Clear' : '取消勾选'}
                </button>
              </>
            )}
          </div>
        </div>

        {/* 任务列表 */}
        {loading && tasks.length === 0 ? (
          <div className="home-empty">{isEn ? 'Loading tasks…' : '正在读取任务列表…'}</div>
        ) : visible.length === 0 ? (
          <div className="home-empty">
            <p>
              {tasks.length === 0
                ? isEn
                  ? 'No tasks yet. Create your first task by selecting an orthomosaic GeoTIFF.'
                  : '还没有任务。点击右上角「+ 新建任务」或「批量导入影像…」，为每张无人机影像建立独立作业任务。'
                : isEn
                  ? 'No tasks match the current filter.'
                  : '当前筛选条件下没有匹配的任务。'}
            </p>
            {tasks.length === 0 && (
              <button
                type="button"
                className="btn primary"
                onClick={() => setShowCreate(true)}
              >
                {isEn ? '+ Create First Task' : '+ 创建第一个任务'}
              </button>
            )}
          </div>
        ) : (
          <div className="home-grid">
            {visible.map((t) => {
              const meta = taskPhaseMeta(t, locale)
              const selectable = canBatchDetect(t)
              const isChecked = selected.has(t.id)
              const reviewPct =
                t.review_total > 0 ? Math.min(100, Math.round((t.reviewed_count / t.review_total) * 100)) : 0
              const isBusyOpen = openingId === t.id
              const sibs = siblings.get(t.id)

              return (
                <article
                  key={t.id}
                  className={`task-card${isChecked ? ' checked' : ''}${t.current ? ' is-current' : ''}`}
                >
                  <div className="tc-top">
                    <label
                      className="chk tc-chk"
                      title={
                        selectable
                          ? isEn
                            ? 'Select for batch detection'
                            : '勾选加入批量检测'
                          : isEn
                            ? 'Not eligible right now'
                            : '当前不可勾选（影像缺失或已在队列中）'
                      }
                    >
                      <input
                        type="checkbox"
                        checked={isChecked}
                        disabled={!selectable}
                        onChange={() => toggleOne(t.id)}
                      />
                    </label>

                    <div className="tc-title-wrap">
                      {renamingId === t.id ? (
                        <input
                          className="tc-rename-input"
                          autoFocus
                          value={renameVal}
                          onChange={(e) => setRenameVal(e.target.value)}
                          onBlur={() => void commitRename(t.id)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') void commitRename(t.id)
                            if (e.key === 'Escape') setRenamingId(null)
                          }}
                        />
                      ) : (
                        <h3
                          className="tc-name"
                          title={t.name}
                          onDoubleClick={() => {
                            setRenamingId(t.id)
                            setRenameVal(t.name)
                          }}
                        >
                          {t.name}
                          {t.current && (
                            <span className="tc-cur-tag">{isEn ? 'Active' : '当前'}</span>
                          )}
                        </h3>
                      )}
                      <div className="tc-path mono dim" title={t.image}>
                        {basenameOf(t.image)}
                        {/* 同名影像放在不同文件夹时，靠文件夹名区分是哪一张 */}
                        {sibs && parentDirName(t.image) ? ` · ${parentDirName(t.image)}` : ''}
                      </div>
                      {/* 输出目录单独一行、可点开：多个任务做同一张图时，一眼看清"这张卡的结果在哪" */}
                      {t.job && (
                        <button
                          type="button"
                          className={`tc-dir mono${jobDiffersFromName(t) || sibs ? ' warn' : ''}`}
                          onClick={() => void openTaskDir(t.job)}
                          disabled={!isTauri() || !dataRoot}
                          title={
                            (jobDiffersFromName(t)
                              ? isEn
                                ? 'Output folder differs from the task name (same-name image elsewhere, auto-suffixed so results never overwrite). '
                                : '输出目录与任务名不同（别处有同名影像，自动加后缀避让，结果互不覆盖）。'
                              : '') + (isEn ? 'Click to open the folder.' : '点击在资源管理器里打开这个目录。')
                          }
                        >
                          {isEn ? 'Folder' : '输出目录'} output/{t.job}/
                        </button>
                      )}
                    </div>

                    <span className={`tc-badge tone-${meta.tone}`}>
                      {meta.label}
                      {t.queue_position === 0 && t.progress_pct != null
                        ? ` ${Math.round(t.progress_pct)}%`
                        : ''}
                    </span>
                  </div>

                  {/* 实时进度条（运行中）或复核进度条（已有结果） */}
                  {t.queue_position === 0 ? (
                    <div className="tc-prog">
                      <div className="tc-prog-head">
                        <span className="dim">{t.progress_stage ?? '检测中…'}</span>
                        <span className="mono accent">{Math.round(t.progress_pct ?? 0)}%</span>
                      </div>
                      <div className="tc-prog-track">
                        <div
                          className="tc-prog-fill"
                          style={{ width: `${Math.max(2, Math.min(100, t.progress_pct ?? 0))}%` }}
                        />
                      </div>
                    </div>
                  ) : (
                    <div className="tc-meta-row">
                      <span>
                        {t.gap_count != null
                          ? `${t.gap_count.toLocaleString()} ${isEn ? 'gaps' : '块空地'}`
                          : t.gaps_exists
                            ? isEn
                              ? 'Result ready'
                              : '已有检测结果'
                            : isEn
                              ? 'Not detected'
                              : '尚未检测'}
                      </span>
                      {t.total_area_sqm != null && t.total_area_sqm > 0 && (
                        <span className="mono">{formatArea(t.total_area_sqm, areaUnit)}</span>
                      )}
                      {t.review_total > 0 && (
                        <span className="mono dim">
                          {isEn ? 'Reviewed' : '已核'} {t.reviewed_count}/{t.review_total} ({reviewPct}%)
                        </span>
                      )}
                    </div>
                  )}

                  <div className="tc-tags">
                    <span className={t.image_exists ? 'tc-tag ok' : 'tc-tag err'}>
                      {t.image_exists ? (isEn ? 'TIF OK' : '影像就绪') : isEn ? 'TIF Missing' : '影像缺失'}
                    </span>
                    <span className={t.chm_exists ? 'tc-tag ok' : t.has_dsm ? 'tc-tag signal' : 'tc-tag dim'}>
                      {t.chm_exists
                        ? 'CHM ✓'
                        : t.has_dsm
                          ? isEn
                            ? 'Auto-CHM Ready'
                            : '将自动建 CHM'
                          : isEn
                            ? 'No CHM'
                            : '无 CHM'}
                    </span>
                    {t.roi_geojson && (
                      <span
                        className="tc-tag signal"
                        title={isEn ? 'Custom ROI polygon saved for this task' : '已保存专属圈选范围，批量检测时自动只跑圈内'}
                      >
                        {isEn ? 'ROI Saved' : '已存 ROI'}
                      </span>
                    )}
                    {t.detect_params && (
                      <span
                        className="tc-tag signal"
                        title={isEn ? 'Task-specific detection parameters configured' : '已配置该任务专属参数（批量运行时优先使用）'}
                      >
                        {t.detect_params.chmAuto === false
                          ? (presetByKey(
                              t.detect_params.chmPreset ??
                                matchPreset(
                                  t.detect_params.chmCore ?? detectParams.chmCore,
                                  t.detect_params.chmVeto ?? detectParams.chmVeto,
                                ),
                            )?.label ?? (isEn ? 'Custom CHM' : '手动CHM'))
                          : isEn
                            ? 'Auto CHM'
                            : 'CHM自动'}
                        {t.detect_params.targetDensity
                          ? ` · ${t.detect_params.targetDensity}/ha`
                          : ''}
                        {t.detect_params.allowOffRow ? (isEn ? ' · off-row' : ' · 离行') : ''}
                        {t.detect_params.minGapWidthM != null &&
                        Math.abs(t.detect_params.minGapWidthM - DEFAULT_MIN_GAP_WIDTH_M) > 1e-6
                          ? isEn
                            ? ` · neck ${t.detect_params.minGapWidthM}m`
                            : ` · 断颈 ${t.detect_params.minGapWidthM}m`
                          : ''}
                        {t.detect_params.minAreaSqm != null &&
                        t.detect_params.minAreaSqm !== DEFAULT_MIN_AREA_SQM
                          ? isEn
                            ? ` · floor ${t.detect_params.minAreaSqm}m²`
                            : ` · 去噪 ${t.detect_params.minAreaSqm}m²`
                          : ''}
                      </span>
                    )}
                    {(t.field_total_count ?? 0) > 0 && (
                      <button
                        type="button"
                        className="tc-tag ok tc-tag-btn"
                        onClick={() => setCheckinTaskId(t.id)}
                        title={isEn ? 'Click to view imported field check-in photos & stats' : '点击查看已导入的外业补种打卡照片与 GPS 偏差'}
                      >
                        🌱 {isEn ? 'Field' : '外业补种'} {t.field_planted_count ?? 0}/{t.field_total_count} (
                        {Math.round(((t.field_planted_count ?? 0) / Math.max(1, t.field_total_count ?? 1)) * 100)}%)
                      </button>
                    )}
                    {sibs && (
                      <span
                        className={`tc-tag ${sibs.some((s) => s.sameDir) ? 'err' : 'warn'}`}
                        title={siblingTitle(t, sibs)}
                      >
                        {sibs.some((s) => s.sameDir)
                          ? isEn
                            ? `Shares folder with "${sibs.find((s) => s.sameDir)?.name}"`
                            : `与「${sibs.find((s) => s.sameDir)?.name}」共用目录`
                          : isEn
                            ? `Same-name image ×${sibs.length + 1}`
                            : `同名影像 ×${sibs.length + 1}`}
                      </span>
                    )}
                    {t.notes && (
                      <span className="tc-tag dim" title={t.notes}>
                        {t.notes}
                      </span>
                    )}
                    <span className="tc-time mono dim">
                      {formatRelativeTime(t.updated_at, undefined, locale)}
                    </span>
                  </div>

                  {t.last_error && t.status === 'error' && (
                    <div className="tc-err" title={t.last_error}>
                      ⚠ {t.last_error}
                    </div>
                  )}

                  <div className="tc-actions">
                    <button
                      type="button"
                      className="btn primary tc-open-btn"
                      disabled={!t.image_exists || isBusyOpen}
                      onClick={() => void handleOpen(t.id)}
                    >
                      {isBusyOpen
                        ? isEn
                          ? 'Opening…'
                          : '正在打开…'
                        : t.gaps_exists
                          ? isEn
                            ? 'Open & Review →'
                            : '进入复核 →'
                          : isEn
                            ? 'Open Workspace →'
                            : '进入工作区 →'}
                    </button>

                    {t.queue_position != null ? (
                      <button
                        type="button"
                        className="btn tiny"
                        onClick={() => void cancelQueueTask(t.id).then(() => onRefresh())}
                      >
                        {isEn ? 'Cancel' : '取消排队'}
                      </button>
                    ) : (
                      <button
                        type="button"
                        className="btn tiny"
                        disabled={!t.image_exists}
                        onClick={() => setPendingQueueIds([t.id])}
                        title={
                          t.gaps_exists
                            ? isEn
                              ? 'Review parameters and queue re-detection'
                              : '确认参数并加入检测队列重新检测'
                            : isEn
                              ? 'Review parameters and queue detection'
                              : '确认参数并加入检测队列运行检测'
                        }
                      >
                        {t.gaps_exists ? (isEn ? 'Re-run' : '重跑') : isEn ? 'Detect' : '运行检测'}
                      </button>
                    )}

                    <button
                      type="button"
                      className="btn tiny"
                      onClick={() => openTaskConfig(t)}
                      title={
                        isEn
                          ? 'Configure task-specific age preset, density, row alignment, neck & noise floor'
                          : '配置此任务专属参数（林龄档位 / 密度 / 放样策略 / 断颈与去噪 / ROI 开关）'
                      }
                    >
                      ⚙
                    </button>
                    <button
                      type="button"
                      className="btn tiny"
                      onClick={() => {
                        setRenamingId(t.id)
                        setRenameVal(t.name)
                      }}
                      title={isEn ? 'Rename task' : '重命名任务'}
                    >
                      ✎
                    </button>
                    <button
                      type="button"
                      className="btn tiny"
                      disabled={t.queue_position != null}
                      onClick={() => handleDelete(t)}
                      title={isEn ? 'Remove task…' : '移除任务…'}
                    >
                      ✕
                    </button>
                  </div>
                </article>
              )
            })}
          </div>
        )}
      </div>

      {/* 单任务独立参数配置弹窗（支持幼龄林 / 成熟林混合批跑 + 独立 ROI 开关） */}
      {cfgTask && (
        <div
          className="ds-mask"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !cfgSaving) setCfgTask(null)
          }}
        >
          <div className="home-modal" role="dialog" aria-modal="true" aria-label="任务专属参数">
            <div className="ds-head">
              <b>
                {isEn ? 'Task Parameters' : '任务专属参数'} · {cfgTask.name}
              </b>
              <button
                type="button"
                className="btn tiny"
                disabled={cfgSaving}
                onClick={() => setCfgTask(null)}
              >
                ✕
              </button>
            </div>

            <div className="hm-body">
              <div className="hm-field">
                <span>{isEn ? 'CHM Canopy Adaptation' : '林龄与 CHM 树高判定'}</span>
                <div className="home-banner info">
                  {cfgChmAuto
                    ? isEn
                      ? '✨ Auto Mixed-Age Adaptation enabled (automatically fits seedlings, young & mature palms).'
                      : '✨ 默认「自动混龄适配」：同一张影像内自动区分幼苗与成熟油棕，无需手动选档。'
                    : isEn
                      ? `⚙️ Manual override active (${presetByKey(cfgPreset)?.label ?? 'Custom'}).`
                      : `⚙️ 当前已手动覆写为固定档位：${presetByKey(cfgPreset)?.label ?? '自定义'}。`}
                </div>
                <details open={!cfgChmAuto}>
                  <summary className="dim" style={{ cursor: 'pointer', fontSize: 12 }}>
                    {isEn ? 'Advanced: manual CHM override (troubleshooting)' : '高级：手动覆写林龄档位（仅排障用）'}
                  </summary>
                  <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <label className="chk" style={{ marginBottom: 0 }}>
                      <input
                        type="checkbox"
                        checked={!cfgChmAuto}
                        onChange={(e) => setCfgChmAuto(!e.target.checked)}
                      />
                      <span>{isEn ? 'Override auto CHM with fixed age preset' : '覆盖自动模式，固定使用以下林龄档位'}</span>
                    </label>
                    {!cfgChmAuto && (
                      <div className="seg">
                        {CHM_PRESETS.map((spec) => (
                          <button
                            key={spec.key}
                            type="button"
                            className={cfgPreset === spec.key ? 'seg-btn active' : 'seg-btn'}
                            onClick={() => setCfgPreset(spec.key as ChmPreset)}
                            title={`${spec.realHeight}｜救援 ${spec.core}m / 否决 ${spec.veto}m`}
                          >
                            {spec.label}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                </details>
              </div>

              <label className="hm-field">
                <span>{isEn ? 'Target Density (trees / ha)' : '目标密度（1 ha = xx 株，50~300）'}</span>
                <input
                  type="text"
                  value={cfgDensity}
                  onChange={(e) => setCfgDensity(e.target.value)}
                  placeholder="150"
                />
              </label>

              <div className="hm-field">
                <span>{isEn ? 'Row Alignment (also used at detection)' : '放样策略（检测时也用）'}</span>
                <div className="seg">
                  <button
                    type="button"
                    className={!cfgOffRow ? 'seg-btn active' : 'seg-btn'}
                    onClick={() => setCfgOffRow(false)}
                  >
                    {isEn ? 'Row-aligned' : '严格对行'}
                  </button>
                  <button
                    type="button"
                    className={cfgOffRow ? 'seg-btn active' : 'seg-btn'}
                    onClick={() => setCfgOffRow(true)}
                  >
                    {isEn ? 'Off-row ≤2.2 m' : '允许离行 ≤2.2 m'}
                  </button>
                </div>
              </div>

              <div className="hm-grid-2">
                <label className="hm-field">
                  <span>{isEn ? 'Narrow-Neck Cutoff (m, 0.4–4.0)' : '细缝断颈宽度（m，0.4~4.0）'}</span>
                  <input
                    type="number"
                    min={0.4}
                    max={4.0}
                    step={0.1}
                    value={cfgMinGapWidth}
                    onChange={(e) => setCfgMinGapWidth(e.target.value)}
                    placeholder={String(DEFAULT_MIN_GAP_WIDTH_M)}
                  />
                  <span className="dim">
                    {isEn
                      ? `Default ${DEFAULT_MIN_GAP_WIDTH_M} m · narrower necks are split`
                      : `默认 ${DEFAULT_MIN_GAP_WIDTH_M} m · 比此更窄的林缝会被切断`}
                  </span>
                </label>

                <label className="hm-field">
                  <span>{isEn ? 'Noise Floor Area (m², 5–200)' : '底层去噪最小面积（m²，5~200）'}</span>
                  <input
                    type="number"
                    min={5}
                    max={200}
                    step={5}
                    value={cfgMinArea}
                    onChange={(e) => setCfgMinArea(e.target.value)}
                    placeholder={String(DEFAULT_MIN_AREA_SQM)}
                  />
                  <span className="dim">
                    {isEn
                      ? `Default ${DEFAULT_MIN_AREA_SQM} m² · smaller pixel noise dropped`
                      : `默认 ${DEFAULT_MIN_AREA_SQM} m² · 小于此像素噪点直接丢弃`}
                  </span>
                </label>
              </div>

              {cfgTask.roi_geojson && (
                <label className="chk home-sel-all">
                  <input
                    type="checkbox"
                    checked={cfgUseRoi}
                    onChange={(e) => setCfgUseRoi(e.target.checked)}
                  />
                  <span>
                    {isEn
                      ? 'Apply saved ROI polygon when batch-detecting this task'
                      : '批量检测时只运行该任务已保存的 ROI 圈选范围'}
                  </span>
                </label>
              )}

              {!cfgTask.chm_exists && cfgTask.has_dsm && (
                <div className="home-banner info">
                  {isEn
                    ? 'DSM found next to image: batch queue will auto-generate CHM before detection.'
                    : '检测到影像旁有 dsm.tif：批量运行时会自动前置生成高度图（CHM），再执行空地检测。'}
                </div>
              )}
            </div>

            <div className="hm-foot">
              <button
                type="button"
                className="btn tiny"
                disabled={cfgSaving}
                onClick={() => void saveTaskConfig(true)}
              >
                {isEn ? 'Use Global Default' : '恢复跟随全局'}
              </button>
              <button
                type="button"
                className="btn"
                disabled={cfgSaving}
                onClick={() => setCfgTask(null)}
              >
                {isEn ? 'Cancel' : '取消'}
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={cfgSaving}
                onClick={() => void saveTaskConfig(false)}
              >
                {cfgSaving ? (isEn ? 'Saving…' : '保存中…') : isEn ? 'Save' : '保存任务参数'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 新建任务弹窗 */}
      {showCreate && (
        <div
          className="ds-mask"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !creating) setShowCreate(false)
          }}
        >
          <div className="home-modal" role="dialog" aria-modal="true" aria-label="新建任务">
            <div className="ds-head">
              <b>{isEn ? 'Create New Task' : '新建影像检测任务'}</b>
              <button
                type="button"
                className="btn tiny"
                disabled={creating}
                onClick={() => setShowCreate(false)}
              >
                ✕
              </button>
            </div>

            <div className="hm-body">
              <label className="hm-field">
                <span>
                  {isEn ? 'Orthomosaic Image (.tif)' : '正射影像（.tif）'}{' '}
                  <i className="req">{isEn ? 'Required' : '必填'}</i>
                </span>
                <div className="hm-pick-row">
                  <input
                    type="text"
                    value={newImage}
                    onChange={(e) => setNewImage(e.target.value)}
                    placeholder={isEn ? 'Select a GeoTIFF file…' : '选择无人机正射影像文件…'}
                  />
                  <button
                    type="button"
                    className="btn"
                    onClick={async () => {
                      const p = await pickFile('image')
                      if (p) {
                        setNewImage(p)
                        if (!newName.trim()) {
                          setNewName(basenameOf(p).replace(/\.[^.]+$/, ''))
                        }
                      }
                    }}
                  >
                    {isEn ? 'Browse…' : '浏览…'}
                  </button>
                </div>
              </label>

              <label className="hm-field">
                <span>{isEn ? 'Task Name' : '任务名称'}</span>
                <input
                  type="text"
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  placeholder={isEn ? 'Defaults to image filename' : '留空则默认使用影像文件名'}
                />
              </label>

              <label className="hm-field">
                <span>
                  {isEn ? 'Existing Result (.geojson)' : '已有检测结果（.geojson）'}{' '}
                  <i className="dim">{isEn ? 'Optional' : '可选'}</i>
                </span>
                <div className="hm-pick-row">
                  <input
                    type="text"
                    value={newGaps}
                    onChange={(e) => setNewGaps(e.target.value)}
                    placeholder={isEn ? 'Leave empty to detect later' : '留空则稍后运行检测'}
                  />
                  <button
                    type="button"
                    className="btn"
                    onClick={async () => {
                      const p = await pickFile('gaps')
                      if (p) setNewGaps(p)
                    }}
                  >
                    {isEn ? 'Browse…' : '浏览…'}
                  </button>
                </div>
              </label>

              <label className="hm-field">
                <span>{isEn ? 'Notes' : '备注'}</span>
                <input
                  type="text"
                  value={newNotes}
                  onChange={(e) => setNewNotes(e.target.value)}
                  placeholder={isEn ? 'Block / flight date / age…' : '如：2026-11 航拍 / 幼龄林…'}
                />
              </label>
            </div>

            <div className="hm-foot">
              <button
                type="button"
                className="btn"
                disabled={creating}
                onClick={() => setShowCreate(false)}
              >
                {isEn ? 'Cancel' : '取消'}
              </button>
              <button
                type="button"
                className="btn"
                disabled={creating || !newImage.trim()}
                onClick={() => void submitCreate(false)}
              >
                {isEn ? 'Save to List' : '仅创建（留在列表）'}
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={creating || !newImage.trim()}
                onClick={() => void submitCreate(true)}
              >
                {creating
                  ? isEn
                    ? 'Creating…'
                    : '创建中…'
                  : isEn
                    ? 'Create & Open →'
                    : '创建并进入工作区 →'}
              </button>
            </div>
          </div>
        </div>
      )}

      {checkinTaskId !== undefined && (
        <FieldCheckinDialog
          tasks={tasks}
          initialTaskId={checkinTaskId}
          onClose={() => setCheckinTaskId(undefined)}
          onSaved={onRefresh}
        />
      )}

      {showCompare && (
        <ChangeCompareDialog tasks={tasks} onClose={() => setShowCompare(false)} />
      )}

      {pendingQueueIds && pendingQueueIds.length > 0 && (
        <DetectSettings
          onClose={() => setPendingQueueIds(null)}
          onStart={() => {
            const ids = pendingQueueIds
            setPendingQueueIds(null)
            void runBatch(ids)
          }}
          startLabel={
            isEn
              ? `Queue ${pendingQueueIds.length} Task(s)`
              : pendingQueueIds.length === 1
                ? '按此参数加入队列'
                : `按此参数批量加入（${pendingQueueIds.length} 个）`
          }
          contextNote={
            pendingQueueIds.length === 1
              ? `即将加入队列：${tasks.find((x) => x.id === pendingQueueIds[0])?.name ?? pendingQueueIds[0]}`
              : `即将批量加入 ${pendingQueueIds.length} 个任务到后台串行检测队列`
          }
        />
      )}

      {/* 移除任务弹窗（可选是否同步删除 output/<job>/ 输出目录） */}
      {delTask && (
        <div
          className="ds-mask"
          onMouseDown={(e) => {
            if (e.target === e.currentTarget && !delBusy) setDelTask(null)
          }}
        >
          <div
            className="home-modal"
            role="dialog"
            aria-modal="true"
            aria-label={isEn ? 'Remove Task' : '移除任务'}
          >
            <div className="ds-head">
              <b>
                {isEn ? 'Remove Task' : '移除任务'} · {delTask.name}
              </b>
              <button
                type="button"
                className="btn tiny"
                disabled={delBusy}
                onClick={() => setDelTask(null)}
              >
                ✕
              </button>
            </div>

            <div className="hm-body">
              <div className="hm-field">
                <span>
                  {isEn
                    ? 'Remove this card from Task Center. By default, original .tif image and all result files on disk are kept.'
                    : '默认仅从任务列表移除此卡片，磁盘上的原始 .tif 影像与检测结果文件都会完整保留。'}
                </span>
                {delTask.job && (
                  <span className="dim mono">
                    {isEn ? 'Output folder: ' : '对应输出目录：'}output/{delTask.job}/
                  </span>
                )}
              </div>

              {delTask.job && (
                <label className="hm-check-row">
                  <input
                    type="checkbox"
                    checked={delOutputs}
                    disabled={delBusy}
                    onChange={(e) => setDelOutputs(e.target.checked)}
                  />
                  <span>
                    {isEn
                      ? `Also delete disk output folder output/${delTask.job}/ (gaps, CHM, caches & exports)`
                      : `同时删除磁盘输出目录 output/${delTask.job}/（含检测结果、高度图、缓存与导出包）`}
                  </span>
                </label>
              )}

              {delOutputs && delTask.job && (
                <div className="hm-danger-box">
                  {isEn
                    ? `Warning: output/${delTask.job}/ will be permanently deleted and cannot be undone. Your original .tif image will NOT be deleted.`
                    : `警告：output/${delTask.job}/ 内的所有产物将被永久删除且不可恢复；原始 .tif 影像不会受影响。`}
                </div>
              )}
            </div>

            <div className="hm-foot">
              <button
                type="button"
                className="btn"
                disabled={delBusy}
                onClick={() => setDelTask(null)}
              >
                {isEn ? 'Cancel' : '取消'}
              </button>
              <button
                type="button"
                className={`btn ${delOutputs ? 'danger' : 'primary'}`}
                disabled={delBusy}
                onClick={() => void confirmDelete()}
              >
                {delBusy
                  ? isEn
                    ? 'Removing…'
                    : '处理中…'
                  : delOutputs
                    ? isEn
                      ? 'Remove & Delete Folder'
                      : '移除并删除输出目录'
                    : isEn
                      ? 'Remove from List'
                      : '仅从列表移除'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
