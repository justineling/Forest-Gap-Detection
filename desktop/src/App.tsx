import { useCallback, useMemo, useState } from 'react'
import MapCanvas, { type DrawIntent } from './components/MapCanvas'
import ErrorBoundary from './components/ErrorBoundary'
import TopToolbar from './components/TopToolbar'
import LeftPanel from './components/LeftPanel'
import RightPanel from './components/RightPanel'
import StatusBar from './components/StatusBar'
import DetectBar from './components/DetectBar'
import DetectSettings from './components/DetectSettings'
import BatchBar from './components/BatchBar'
import ToastBar from './components/ToastBar'
import NextStepCard from './components/NextStepCard'
import ZonePanel from './components/ZonePanel'
import HelpDialog from './components/HelpDialog'
import { getHelpDoc } from './lib/helpContent'
import PreflightDialog from './components/PreflightDialog'
import DerivedDialog from './components/DerivedDialog'
import ExportDialog from './components/ExportDialog'
import { useI18n } from './lib/useI18n'
import { useAppStore } from './store/useAppStore'
import { usePanelResize } from './hooks/usePanelResize'
import { useHotkeys } from './hooks/useHotkeys'
import { useSidecarEvents } from './hooks/useSidecarEvents'
import { useDraftAutosave } from './hooks/useDraftAutosave'
import { useWorkspaceData } from './hooks/useWorkspaceData'
import { useTaskCenter } from './hooks/useTaskCenter'
import { useDetectController } from './hooks/useDetectController'
import WelcomeWizard from './components/WelcomeWizard'
import HomePage from './components/HomePage'
import QueueBanner from './components/QueueBanner'
import OverviewNotice from './components/OverviewNotice'
import ResumeDialog from './components/ResumeDialog'
import Resizer from './components/Resizer'
import NoticeBar from './components/NoticeBar'
import { isTauri, openOutputDir, type AppStatus } from './api/backend'
import {
  exportStaleReason,
  nextAction,
  toInput,
  type ActionKind,
  type StepKey,
} from './lib/workflow'
import { shouldShowOverviewNotice } from './lib/overview'
import type { ExcludeMode, ZoneAge } from './types'

export default function App() {
  const { locale } = useI18n()
  const [drawIntent, setDrawIntent] = useState<DrawIntent>('none')
  const [drawAge, setDrawAge] = useState<ZoneAge>('mature')
  const [drawExcludeMode, setDrawExcludeMode] = useState<ExcludeMode>('undeveloped')
  const [splitTargetId, setSplitTargetId] = useState<string | null>(null)
  const onDrawDone = useCallback(() => {
    setDrawIntent('none')
    setSplitTargetId(null)
  }, [])
  const [showExport, setShowExport] = useState(false)
  const [showDerived, setShowDerived] = useState(false)
  const [rulesOpen, setRulesOpen] = useState(false)
  const [reviewPeek, setReviewPeek] = useState(0)

  // —— 布局尺寸、响应折叠与拖拽手柄（hooks/usePanelResize.ts）——
  const {
    leftOpen,
    rightOpen,
    toggleLeft,
    toggleRight,
    logOpen,
    setLogOpen,
    onDragLeft,
    onDragRight,
    onDragStatus,
    onEndLeft,
    onEndRight,
    onEndStatus,
    layoutVars,
  } = usePanelResize()

  // —— 工作区数据加载、向导、续跑弹窗与区块切换（hooks/useWorkspaceData.ts）——
  const ws = useWorkspaceData({
    setShowDerived,
    setShowExport,
    setDrawIntent,
  })

  // —— 任务中心、多任务后台队列与单任务参数/ROI/进度同步（hooks/useTaskCenter.ts）——
  const tc = useTaskCenter({
    job: ws.appStatus?.job ?? null,
    absorbStatus: ws.absorbStatus,
    pushNotice: ws.pushNotice,
    probeAndLoad: ws.probeAndLoad,
    setSwitchingBlock: ws.setSwitchingBlock,
    resetForTaskSwitch: ws.resetForTaskSwitch,
  })

  // —— 检测参数窗、预检与启动控制（hooks/useDetectController.ts）——
  const det = useDetectController(ws.appStatus?.job ?? null)

  // —— 商店状态订阅 ——
  const pushLog = useAppStore((s) => s.pushLog)
  const selectGap = useAppStore((s) => s.select)
  const meta = useAppStore((s) => s.meta)
  const roi = useAppStore((s) => s.roi)
  const zones = useAppStore((s) => s.zones)
  const setRoi = useAppStore((s) => s.setRoi)
  const detectParams = useAppStore((s) => s.detectParams)
  const detect = useAppStore((s) => s.detect)
  const backendOnline = useAppStore((s) => s.backendOnline)
  const gaps = useAppStore((s) => s.gaps)
  const wfFlags = useAppStore((s) => s.workflow)
  const markWorkflow = useAppStore((s) => s.markWorkflow)
  const outputDir = useAppStore((s) => s.outputDir)
  const runEstimate = useAppStore((s) => s.runEstimate)
  const manualAdded = useAppStore((s) => s.manualAdded)
  const manualDeleted = useAppStore((s) => s.manualDeleted)
  const manualEdited = useAppStore((s) => s.manualEdited)
  const editRev = useAppStore((s) => s.editRev)
  const exportSnap = useAppStore((s) => s.exportSnap)
  const clearanceM = useAppStore((s) => s.clearanceM)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)

  // 检测事件流订阅（按当前 job 隔离后台队列事件）
  const onReloadRerun = useCallback(() => ws.loadGaps({ rerun: true }), [ws.loadGaps])
  useSidecarEvents(onReloadRerun, ws.appStatus?.job ?? null)

  // 全局快捷键 + 复核草稿自动保存
  useHotkeys(onDrawDone)
  useDraftAutosave()

  /** 五步流程的输入（纯函数算状态，UI 只负责渲染） */
  const workflowInput = useMemo(
    () =>
      toInput({
        backendOnline,
        gaps,
        hasResult: wfFlags.loaded,
        roi,
        detectRunning: detect.running,
        detected: wfFlags.detected,
        reviewed: wfFlags.reviewed,
        exported: wfFlags.exported,
        exportStale: exportStaleReason(
          {
            exportSnap,
            editRev,
            clearanceM,
            minPlantAreaSqm,
            targetDensity: detectParams.targetDensity,
            allowOffRow: detectParams.allowOffRow,
          },
          locale,
        ),
        manualAdded,
        manualDeleted,
        manualEdited,
      }),
    [
      backendOnline,
      gaps,
      roi,
      detect.running,
      wfFlags,
      exportSnap,
      editRev,
      clearanceM,
      minPlantAreaSqm,
      detectParams.targetDensity,
      detectParams.allowOffRow,
      locale,
      manualAdded,
      manualDeleted,
      manualEdited,
    ],
  )

  /** 「下一步」卡片的动作分发 */
  const onWorkflowAction = useCallback(
    (kind: ActionKind) => {
      switch (kind) {
        case 'openData':
          ws.setWizard(ws.appStatus ?? ({} as AppStatus))
          break
        case 'drawRoi':
          setDrawIntent('roi')
          break
        case 'drawExclude':
          setDrawIntent('exclude')
          break
        case 'drawAge':
          setDrawIntent('age')
          break
        case 'pickRoi':
          void ws.onImportRoi()
          break
        case 'pickSeedlings':
          void ws.onImportSeedlings()
          break
        case 'clearRoi':
          setRoi(null)
          pushLog('已清除圈选 —— 回到第 2 步，可直接「跳过，跑整幅」')
          break
        case 'detect':
          if (nextAction(workflowInput).step === 'range') {
            pushLog('已选择「跳过，跑整幅」—— 确认参数后开始检测（约 6 分钟）')
          }
          void det.onDetect()
          break
        case 'boxSelect':
          setDrawIntent('box_select')
          break
        case 'goExport':
          markWorkflow({ reviewed: true })
          setShowExport(true)
          break
        case 'export':
          setShowExport(true)
          break
        case 'openOutput':
          openOutputDir(outputDir || undefined).catch((e) =>
            pushLog(`打开目录失败：${e instanceof Error ? e.message : String(e)}`),
          )
          break
      }
    },
    [ws.appStatus, ws.setWizard, ws.onImportRoi, ws.onImportSeedlings, det.onDetect, markWorkflow, outputDir, pushLog, setRoi, workflowInput],
  )

  /** 进入多边形画线切分模式（右侧属性栏 / 地图右键菜单触发） */
  const onStartSplit = useCallback(
    (gapId: string) => {
      selectGap(gapId)
      setSplitTargetId(gapId)
      setDrawIntent('split_gap')
    },
    [selectGap],
  )

  /** 点步进器上已完成的步骤 = 回看 / 重做这一步 */
  const onJumpStep = useCallback(
    (key: StepKey) => {
      switch (key) {
        case 'data':
          ws.setWizard(ws.appStatus ?? ({} as AppStatus))
          break
        case 'range':
          setDrawIntent('roi')
          break
        case 'detect':
          det.openSettings('detect')
          break
        case 'review':
          setReviewPeek((n) => n + 1)
          break
        case 'export':
          setShowExport(true)
          break
      }
    },
    [ws.appStatus, ws.setWizard, det.openSettings],
  )

  const showOvrNotice =
    shouldShowOverviewNotice(meta?.has_overviews, ws.overviewDismissed) &&
    (isTauri() || ws.overviewPreview)

  if (tc.view === 'home') {
    return (
      <div className="app app-home">
        <ErrorBoundary area="数据提示">
          <NoticeBar items={ws.notices} onDismiss={() => ws.setNotices([])} />
        </ErrorBoundary>
        <ErrorBoundary area="任务中心">
          <HomePage
            tasks={tc.tasks}
            loading={tc.tasksLoading}
            queue={tc.queueStatus}
            onRefresh={tc.refreshTasks}
            onOpenTask={tc.onOpenTaskFromHome}
            onOpenSettings={() => det.openSettings('edit')}
            onExportDiag={tc.onExportDiag}
          />
        </ErrorBoundary>
        {det.showSettings && (
          <ErrorBoundary area="检测参数">
            <DetectSettings onClose={det.closeSettings} />
          </ErrorBoundary>
        )}
      </div>
    )
  }

  return (
    <div className="app" style={layoutVars}>
      <ErrorBoundary area="数据提示">
        <NoticeBar items={ws.notices} onDismiss={() => ws.setNotices([])} />
      </ErrorBoundary>

      <div className="tb-wrap">
        <ErrorBoundary area="工具栏">
          <TopToolbar
            workflow={workflowInput}
            onJumpStep={onJumpStep}
            onGoHome={() => {
              tc.setView('home')
              void tc.refreshTasks()
            }}
            onChangeData={() => ws.setWizard(ws.appStatus ?? ({} as AppStatus))}
            onReloadGaps={() => void ws.loadGaps()}
            onOpenSettings={(tab) => det.openSettings('edit', tab ?? 'basic')}
            onBuildDerived={() => setShowDerived(true)}
            onAddGap={() => setDrawIntent('add_gap')}
            onBoxSelect={() => setDrawIntent('box_select')}
            onEstimate={runEstimate}
            blockJob={ws.appStatus?.job ?? null}
            onSwitchBlock={(job) => void ws.onSwitchBlock(job)}
            blockBusy={ws.switchingBlock}
            onOpenLog={() => {
              void openOutputDir(outputDir || undefined).catch(() =>
                pushLog('打开输出目录失败，可在「更多 → 更换影像」里查看当前数据目录'),
              )
            }}
            onExportDiag={() => void tc.onExportDiag()}
            rulesOpen={rulesOpen}
            onRulesOpenChange={setRulesOpen}
          />
        </ErrorBoundary>

        {det.showSettings && (
          <ErrorBoundary area="检测参数">
            <DetectSettings
              onClose={det.closeSettings}
              initialTab={det.settingsTab}
              contextNote={
                det.settingsIntent === 'detect'
                  ? (detectParams.useRoi && roi
                      ? '范围：只检测当前圈选范围（ROI）'
                      : '范围：整幅影像全量检测') +
                    (zones.length ? `；排除区 ${zones.length} 个（区内空地改判为非种植区）` : '')
                  : undefined
              }
              onStart={
                det.settingsIntent === 'detect'
                  ? () => {
                      det.closeSettings()
                      void det.doDetect()
                    }
                  : undefined
              }
              // 工作区里有当前结果：标「本次结果用的值」，改了检测参数关窗时问一次要不要重跑
              resultAware
              onRerun={() => {
                det.closeSettings()
                void det.doDetect()
              }}
            />
          </ErrorBoundary>
        )}
      </div>

      <QueueBanner
        queue={tc.queueStatus}
        currentJob={ws.appStatus?.job ?? null}
        onGoHome={() => {
          tc.setView('home')
          void tc.refreshTasks()
        }}
      />

      <main
        className={`body${leftOpen ? '' : ' left-collapsed'}${rightOpen ? '' : ' right-collapsed'}`}
      >
        <ErrorBoundary area="图层面板">
          <LeftPanel
            collapsed={!leftOpen}
            onToggle={toggleLeft}
            onOpenRules={() => det.openSettings('edit', 'rules')}
          />
        </ErrorBoundary>
        <Resizer
          dir="col"
          className="rs-left"
          label="拖动调整左侧面板宽度"
          onDrag={onDragLeft}
          onEnd={onEndLeft}
          hidden={!leftOpen}
        />
        <div className="map-cell">
          <ErrorBoundary area="地图">
            <MapCanvas
              drawIntent={drawIntent}
              drawAge={drawAge}
              onDrawAgeChange={setDrawAge}
              drawExcludeMode={drawExcludeMode}
              onDrawExcludeModeChange={setDrawExcludeMode}
              onDrawDone={onDrawDone}
              splitTargetId={splitTargetId}
              onStartSplit={onStartSplit}
            />
          </ErrorBoundary>
          <ErrorBoundary area="分区清单">
            <ZonePanel
              drawing={
                drawIntent === 'roi' || drawIntent === 'exclude' || drawIntent === 'age'
                  ? drawIntent
                  : null
              }
              onDraw={setDrawIntent}
              onImportSeedlings={() => void ws.onImportSeedlings()}
              defaultCollapsed={wfFlags.loaded}
            />
          </ErrorBoundary>
          {showOvrNotice && (
            <ErrorBoundary area="加速结构提示">
              <OverviewNotice
                onDone={ws.probeAndLoad}
                onDismiss={() => ws.setOverviewDismissed(true)}
              />
            </ErrorBoundary>
          )}
          <ErrorBoundary area="轻提示">
            <ToastBar />
          </ErrorBoundary>
          <ErrorBoundary area="批量操作">
            <BatchBar />
          </ErrorBoundary>
          <ErrorBoundary area="检测进度">
            <DetectBar />
          </ErrorBoundary>
          <ErrorBoundary area="下一步提示">
            <NextStepCard
              input={workflowInput}
              outputDir={outputDir || null}
              onAction={onWorkflowAction}
              loadError={ws.gapsError}
              settingsOpen={det.showSettings}
            />
          </ErrorBoundary>
        </div>
        <Resizer
          dir="col"
          className="rs-right"
          label="拖动调整右侧面板宽度"
          onDrag={onDragRight}
          onEnd={onEndRight}
          hidden={!rightOpen}
        />
        <ErrorBoundary area="属性面板">
          <RightPanel
            peekReview={reviewPeek}
            collapsed={!rightOpen}
            onToggle={toggleRight}
            onSplitGap={onStartSplit}
          />
        </ErrorBoundary>
      </main>

      <div className={`status-wrap${logOpen ? ' logs-open' : ''}`}>
        <Resizer
          dir="row"
          className="rs-status"
          label="拖动调整状态栏高度"
          onDrag={onDragStatus}
          onEnd={onEndStatus}
        />
        <ErrorBoundary area="状态栏">
          <StatusBar
            staleWarnings={ws.staleWarnings}
            onRerunDetect={() => det.openSettings('detect')}
            logOpen={logOpen}
            onToggleLog={() => setLogOpen((v) => !v)}
          />
        </ErrorBoundary>
      </div>

      {ws.demoHelp && (
        <HelpDialog doc={getHelpDoc('header', locale)} onClose={() => ws.setDemoHelp(false)} />
      )}

      {ws.wizard && (
        <WelcomeWizard
          status={ws.wizard}
          onDone={ws.onWizardDone}
          onCancel={() => {
            ws.setWizard(null)
            pushLog('已取消更换影像：界面与结果保持不变')
          }}
        />
      )}

      {ws.resumeAsk && !ws.wizard && (
        <ErrorBoundary area="继续上次结果">
          <ResumeDialog
            count={ws.resumeAsk.count}
            generatedAt={ws.resumeAsk.generatedAt}
            onContinue={ws.onContinueResume}
            onRestart={ws.onRestartResume}
            onPickNew={ws.onPickNewResume}
          />
        </ErrorBoundary>
      )}

      {showExport && (
        <ErrorBoundary area="导出">
          <ExportDialog
            onClose={() => setShowExport(false)}
            onOpenRules={() => {
              setShowExport(false)
              det.openSettings('edit', 'rules')
            }}
          />
        </ErrorBoundary>
      )}

      {showDerived && (
        <ErrorBoundary area="生成派生数据">
          <DerivedDialog
            imagePath={meta?.source ?? ''}
            onClose={() => setShowDerived(false)}
          />
        </ErrorBoundary>
      )}

      {det.preflight && (
        <PreflightDialog
          result={det.preflight}
          busy={det.starting}
          onCancel={() => det.setPreflight(null)}
          onOpenData={() => {
            det.setPreflight(null)
            ws.setWizard(ws.appStatus ?? ({} as AppStatus))
          }}
          onBuildDerived={() => {
            det.setPreflight(null)
            setShowDerived(true)
          }}
          onProceed={() => {
            const withRoi = detectParams.useRoi && !!roi
            void det.startDetect(det.preflight!.resolved, withRoi)
          }}
        />
      )}
    </div>
  )
}
