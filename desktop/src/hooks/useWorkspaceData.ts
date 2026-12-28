import { useCallback, useEffect, useRef, useState } from 'react'
import {
  fetchGaps,
  getStatus,
  isTauri,
  pickRoiFile,
  probeBackend,
  readTextFile,
  switchBlock as apiSwitchBlock,
  tileDiagnose,
  waitBackend,
  type AppStatus,
} from '../api/backend'
import type { DrawIntent } from '../components/MapCanvas'
import { decideGapsLoad, shouldLoadAfterWizard, shouldLoadJobResultOnSwitch } from '../lib/gapsLoad'
import { pickGeneratedAt, shouldAskResume } from '../lib/resume'
import { parseKmlOrGeoJsonRoi } from '../lib/roiImport'
import { parseSeedlingKmlOrGeoJson } from '../lib/seedlingKml'
import { useAppStore } from '../store/useAppStore'
import type { GapCollection, GapFeature, PlantingGrid } from '../types'

interface UseWorkspaceDataOptions {
  setShowDerived: (v: boolean) => void
  setShowExport: (v: boolean) => void
  setDrawIntent: (v: DrawIntent) => void
}

/**
 * 工作区数据生命周期 Hook：
 * - 启动探测（getStatus / probeBackend / 浏览器回归查询参数 mock）
 * - 结果载入与合并（loadGaps / 续跑弹窗 / gapsError / staleWarnings）
 * - 首次向导（wizard / onWizardDone）
 * - 区块切换（onSwitchBlock）与 KML/GeoJSON 范围导入（onImportRoi）
 */
export function useWorkspaceData({
  setShowDerived,
  setShowExport,
  setDrawIntent,
}: UseWorkspaceDataOptions) {
  const [, setLoadingGaps] = useState(false)
  const [appStatus, setAppStatus] = useState<AppStatus | null>(null)
  const [notices, setNotices] = useState<string[]>([])
  const [switchingBlock, setSwitchingBlock] = useState(false)
  const [wizard, setWizard] = useState<AppStatus | null>(null)
  const [gapsError, setGapsError] = useState<string | null>(null)
  const [staleWarnings, setStaleWarnings] = useState<string[]>([])
  const [overviewDismissed, setOverviewDismissed] = useState(false)
  const [overviewPreview, setOverviewPreview] = useState(false)
  const [demoHelp, setDemoHelp] = useState(false)
  const [resumeAsk, setResumeAsk] = useState<{
    count: number
    generatedAt: string | null
  } | null>(null)
  const [pendingResume, setPendingResume] = useState<{
    feats: GapFeature[]
    grid: PlantingGrid | null
  } | null>(null)

  const seenNotices = useRef<Set<string>>(new Set())
  const resumeAsked = useRef(false)
  const firstLoadDone = useRef(false)
  const skipNextLoad = useRef(false)
  const resumePending = useRef(false)

  const setBackend = useAppStore((s) => s.setBackend)
  const setGaps = useAppStore((s) => s.setGaps)
  const pushLog = useAppStore((s) => s.pushLog)
  const applyRerun = useAppStore((s) => s.applyRerun)
  const setRoi = useAppStore((s) => s.setRoi)
  const detectBegin = useAppStore((s) => s.detectBegin)
  const detectProgress = useAppStore((s) => s.detectProgress)
  const detectFinish = useAppStore((s) => s.detectFinish)

  const pushNotice = useCallback((msg: string) => {
    if (seenNotices.current.has(msg)) return
    seenNotices.current.add(msg)
    setNotices((prev) => [...prev, msg])
  }, [])

  const absorbStatus = useCallback(
    (st: AppStatus) => {
      setAppStatus(st)
      useAppStore.getState().syncBlockPrefs(st.job ?? null)
      for (const m of st.notices ?? []) pushNotice(m)
    },
    [pushNotice],
  )

  /** 切换任务/区块前清理暂存态与旧结果 */
  const resetForTaskSwitch = useCallback(() => {
    setGaps([])
    // 分区属于某个任务 / 区块：换任务时先清掉，由打开任务的流程再按任务记录恢复
    useAppStore.getState().setZones([])
    useAppStore.getState().setSeedlings(null)
    useAppStore.getState().setResultParams(null)
    setGapsError(null)
    skipNextLoad.current = false
    resumePending.current = false
    setPendingResume(null)
    setResumeAsk(null)
  }, [setGaps])

  const loadGaps = useCallback(
    async (opts?: { rerun?: boolean; fromWizard?: boolean }) => {
      const isFirstLoad = !firstLoadDone.current
      firstLoadDone.current = true
      if (skipNextLoad.current && !opts?.rerun && !opts?.fromWizard) {
        skipNextLoad.current = false
        setLoadingGaps(false)
        pushLog(
          '已清空界面上的结果（重新开始）。磁盘上的结果文件仍在，' +
            '想找回点「⋯ 更多 → 重新载入结果」。',
        )
        return
      }
      setLoadingGaps(true)
      try {
        const fc = await fetchGaps()
        const feats = fc.features ?? []
        const st = useAppStore.getState()
        const existing = st.gaps.length
        const reported = st.detect.finished?.gaps ?? null

        const decision = decideGapsLoad({
          incoming: feats.length,
          existing,
          reported,
          error: fc.error,
        })
        if (decision.action === 'keep') {
          setGapsError(decision.detail)
          const parts = [
            decision.reason === 'missing_file'
              ? `⚠️ ${decision.detail}`
              : `⚠️ 读到的结果文件是空的（可能还在写盘，或文件已损坏）：${decision.detail}`,
          ]
          if (existing > 0) parts.push(`现有 ${existing.toLocaleString()} 块结果已保留`)
          parts.push(
            decision.reason === 'missing_file'
              ? '结果可能写在别的目录 —— 请点右上角「⋯ 更多 → 更换影像或结果文件」指一下，或重新检测'
              : '请稍后点「重新载入结果」重试，或重新检测',
          )
          pushLog(parts.join('。'))
          if (opts?.rerun && st.detect.finished) {
            detectFinish({
              ...st.detect.finished,
              message:
                `检测已完成，但没读到结果：${decision.detail}` +
                (existing > 0 ? '（现有结果已保留）' : ''),
            })
          }
          return
        }
        setGapsError(null)
        if (fc.stale_warnings?.length) {
          setStaleWarnings(fc.stale_warnings)
          pushLog(`⚠️ ${fc.stale_warnings.join('；')}`)
        } else {
          setStaleWarnings([])
        }
        if (opts?.rerun) {
          // ⚠️ 必须在 setResultParams 之前进 applyRerun，否则 snap() 会把新 resultParams 存进撤销栈
          applyRerun(feats, 'keep_manual', fc.planting_grid ?? null, fc.result_params ?? null)
          setLoadingGaps(false)
          return
        }
        // 这份结果实际用的检测参数：界面参数改了没重跑时，参数窗 / 状态栏 / 导出窗据此提醒
        useAppStore.getState().setResultParams(fc.result_params ?? null)
        const askResume =
          !(!isTauri() && new URLSearchParams(window.location.search).has('noResume')) &&
          !opts?.fromWizard &&
          !resumeAsked.current &&
          shouldAskResume({
            firstLoad: isFirstLoad,
            detectedThisSession: useAppStore.getState().detect.finished != null,
            gapCount: feats.length,
          })
        if (askResume) {
          resumeAsked.current = true
          resumePending.current = true
          setPendingResume({ feats, grid: fc.planting_grid ?? null })
          setResumeAsk({ count: feats.length, generatedAt: pickGeneratedAt(fc) })
        } else if (resumePending.current) {
          pushLog('已有一次结果等待你确认是否继续，本次未应用新读到的结果')
        } else {
          setGaps(feats, fc.planting_grid ?? null)
          if (opts?.fromWizard) {
            pushLog(`已载入指定的结果文件（${feats.length.toLocaleString()} 块）`)
          }
        }
      } catch (e) {
        setGapsError(null)
        const existing = useAppStore.getState().gaps.length
        if (existing > 0) {
          pushLog(
            `⚠️ 后端不可用（${e instanceof Error ? e.message : e}）；` +
              `现有 ${existing.toLocaleString()} 块结果已保留（未载入内置样例）。` +
              '请检查影像服务是否在运行，或点「重新载入结果」重试。',
          )
          return
        }
        const demo = new URLSearchParams(window.location.search).has('demo')
        if (!demo) {
          pushLog(
            `后端不可用（${e instanceof Error ? e.message : e}）；` +
              '未载入任何结果。先选影像，服务起来后结果会自动载入。',
          )
          return
        }
        try {
          const res = await fetch('/sample-gaps.geojson')
          if (!res.ok) throw new Error(`HTTP ${res.status}`)
          const fc = (await res.json()) as GapCollection
          setGaps(fc.features ?? [], fc.planting_grid ?? null)
          pushLog(`演示模式：已载入内置样例数据（后端不可用：${e instanceof Error ? e.message : e}）`)
        } catch (e2) {
          pushLog(`载入失败：${e2 instanceof Error ? e2.message : String(e2)}`)
        }
      } finally {
        setLoadingGaps(false)
      }
    },
    [setGaps, pushLog, applyRerun, detectFinish],
  )

  const probeAndLoad = useCallback(
    async (opts?: { fromWizard?: boolean }) => {
      const st = await probeBackend()
      setBackend(st)
      if (st.online) {
        pushLog(
          `影像已就绪：${st.meta?.source ?? ''}（${st.meta?.width}×${st.meta?.height}，` +
            `${st.meta?.res_m.toFixed(2)} m/px）`,
        )
      } else {
        // 执行单 13.2：服务是自己人、但运行时太旧（不认会话令牌）时，前端只能看到
        // "Failed to fetch"。外壳能绕过 CORS 认出来 —— 有这条证据就直接说真因。
        const d = isTauri() ? await tileDiagnose() : null
        if (d && d.ours && d.auth_ok === false) {
          pushLog(
            '影像服务运行时版本过旧（不支持会话令牌），界面连不上它。' +
              '开发者请重新运行 scripts\\build_desktop_runtime.ps1 重建运行时；现场请安装同版本的完整安装包。',
          )
        } else {
          pushLog(
            '影像服务未连接。若是第一次使用，请点右上角「⋯ 更多 → 更换影像或结果文件」；' +
              '已选过则稍等几秒（首次要建索引），仍不行请查看日志文件。',
          )
        }
      }
      await loadGaps(opts?.fromWizard ? { fromWizard: true } : undefined)
    },
    [setBackend, pushLog, loadGaps],
  )

  // 启动：检查状态与浏览器预览参数
  useEffect(() => {
    ;(async () => {
      pushLog('启动：检查数据与影像服务…')
      const st = await getStatus()
      absorbStatus(st)
      const qs = new URLSearchParams(window.location.search)
      const force = !isTauri() && qs.has('wizard')
      if (!isTauri() && qs.has('detect')) {
        detectBegin()
        detectProgress({
          stage: 'tile_processing',
          done: 128,
          total: 528,
          ratio: 0.2424,
          elapsed_s: 84.5,
          eta_s: 264,
          gaps_found: 312,
        })
      }
      if (!isTauri() && qs.has('pf')) {
        return
      }
      if (st.needs_setup || force) {
        if (force || !isTauri()) {
          setWizard(st)
          pushLog('还没有选择正射影像 —— 已显示引导，选好文件即可开始')
        }
        return
      }
      await probeAndLoad()
      if (!isTauri() && qs.get('mock') === 'ready') {
        const noOvr = qs.has('noOvr')
        if (noOvr || qs.has('ovr')) setOverviewPreview(true)
        setBackend({
          online: true,
          meta: {
            ok: true,
            source: 'WGR17-002.tif',
            width: 47130,
            height: 44686,
            crs: 'EPSG:4326',
            res_m: 0.033,
            bounds_wgs84: [111.1969, 1.1771, 111.2109, 1.1904],
            center: [111.2039, 1.1838],
            zoom: 15,
            valid_ratio: 0.57,
            tile_url: '',
            has_overviews: !noOvr,
          } as never,
        })
      }
      if (!isTauri() && qs.has('derived')) setShowDerived(true)
      if (!isTauri() && qs.has('help')) setDemoHelp(true)
      if (!isTauri() && qs.has('resume')) {
        setResumeAsk({ count: 1726, generatedAt: '2026-10-21T14:23:00' })
      }
      if (!isTauri() && qs.has('gapsError')) {
        setGapsError('未找到检测结果文件（已查找：D:/fgd/data/output）')
      }
      if (!isTauri() && qs.has('roi')) {
        useAppStore.getState().setGaps([])
        useAppStore.getState().setRoi({
          type: 'Polygon',
          coordinates: [
            [
              [111.199, 1.18],
              [111.199, 1.186],
              [111.206, 1.186],
              [111.206, 1.18],
              [111.199, 1.18],
            ],
          ],
        })
      }
      if (!isTauri() && qs.has('zones')) {
        const sq = (x0: number, y0: number, x1: number, y1: number) => ({
          type: 'Polygon' as const,
          coordinates: [
            [
              [x0, y0],
              [x0, y1],
              [x1, y1],
              [x1, y0],
              [x0, y0],
            ] as [number, number][],
          ],
        })
        const st = useAppStore.getState()
        st.setRoi(sq(111.199, 1.18, 111.203, 1.184))
        st.addRoiPart(sq(111.204, 1.181, 111.207, 1.185))
        st.setZones([]) // dev 下 StrictMode 会把这段跑两遍，先清再画，保证只有一个
        st.addZone('exclude', sq(111.2, 1.181, 111.2015, 1.1825))
        st.addZone('exclude', sq(111.2045, 1.182, 111.206, 1.1835), { as: 'water' })
        st.addZone('age', sq(111.202, 1.182, 111.204, 1.1835), 'mature')
      }
      if (!isTauri() && qs.get('p2') === 'export') setShowExport(true)
      if (!isTauri() && qs.has('p1')) {
        if (qs.get('p1') === 'box') {
          setDrawIntent('box_select')
        } else {
          const cur = useAppStore.getState()
          cur.selectMany(cur.gaps.slice(0, 3).map((f) => f.properties.gap_id))
        }
      }
    })()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const onContinueResume = useCallback(() => {
    const pending = pendingResume
    resumePending.current = false
    if (pending) setGaps(pending.feats, pending.grid)
    setPendingResume(null)
    setResumeAsk(null)
  }, [pendingResume, setGaps])

  const onRestartResume = useCallback(() => {
    resumePending.current = false
    setPendingResume(null)
    setResumeAsk(null)
    setGaps([])
    setGapsError(null)
    setRoi(null)
    useAppStore.getState().setZones([])
    useAppStore.getState().setSeedlings(null)
  }, [setGaps, setRoi])

  const onPickNewResume = useCallback(() => {
    setWizard(appStatus ?? ({} as AppStatus))
  }, [appStatus])

  const onWizardDone = useCallback(
    async (info?: { gapsProvided: boolean }) => {
      setWizard(null)
      setResumeAsk(null)
      resumePending.current = false
      setPendingResume(null)
      const st = await getStatus()
      absorbStatus(st)

      if (shouldLoadAfterWizard(info)) {
        resetForTaskSwitch()
        await probeAndLoad({ fromWizard: true })
        return
      }

      if (
        shouldLoadJobResultOnSwitch({
          imageChanged: !!st.image && st.image !== (appStatus?.image ?? null),
          hasResult: !!st.gaps,
        })
      ) {
        resetForTaskSwitch()
        setRoi(null)
        pushLog(`已切换到区块 ${st.job ?? ''}，正在载入它自己的结果…`)
        await probeAndLoad({ fromWizard: true })
        return
      }

      setGaps([])
      setGapsError(null)
      setRoi(null)
      useAppStore.getState().setZones([])
      useAppStore.getState().setSeedlings(null)
      skipNextLoad.current = true
      const sameImage = !!st.image && st.image === (appStatus?.image ?? null)
      pushLog(
        sameImage
          ? '影像未变 → 按「重新开始」处理：界面结果已清空，磁盘文件保留'
          : '这张影像还没有结果 → 按「重新开始」处理：界面结果已清空，磁盘文件保留',
      )
      await probeAndLoad()
    },
    [absorbStatus, probeAndLoad, resetForTaskSwitch, setGaps, setRoi, appStatus?.image, pushLog],
  )

  const onSwitchBlock = useCallback(
    async (job: string) => {
      setSwitchingBlock(true)
      pushLog(`正在切换到区块 ${job}…`)
      try {
        const st = await apiSwitchBlock(job)
        absorbStatus(st)
        resetForTaskSwitch()
        setRoi(null)
        const ok = await waitBackend(60_000)
        if (!ok) {
          pushNotice(
            '切换区块后影像服务 60 秒内没有应答。请点右上角状态灯重试，或查看 app.log。',
          )
        }
        await probeAndLoad({ fromWizard: true })
        pushLog(`已切换到区块 ${job}`)
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e)
        pushLog(`切换区块失败：${msg}`)
        pushNotice(`切换区块失败：${msg}`)
      } finally {
        setSwitchingBlock(false)
      }
    },
    [absorbStatus, probeAndLoad, pushLog, pushNotice, resetForTaskSwitch, setRoi],
  )

  const onImportRoi = useCallback(async () => {
    const path = await pickRoiFile()
    if (!path) {
      if (!isTauri()) {
        pushLog('浏览器模式不能读取本地文件 —— 请用「启动桌面端.bat」打开桌面应用后再导入')
      }
      return
    }
    try {
      const text = await readTextFile(path)
      const r = parseKmlOrGeoJsonRoi(text, path)
      setRoi(r.geometry)
      const name = r.name || path.split(/[\\/]/).pop()
      pushLog(
        `已导入范围「${name}」：${r.polygonCount} 个多边形取最大，` +
          `${r.rawVertexCount} 个顶点` +
          (r.strippedAltitude ? '（已忽略高程，只保留经纬度）' : ''),
      )
    } catch (e) {
      pushLog(`导入范围失败：${e instanceof Error ? e.message : String(e)}`)
    }
  }, [setRoi, pushLog])

  const onImportSeedlings = useCallback(async () => {
    const path = await pickRoiFile()
    if (!path) {
      if (!isTauri()) {
        pushLog('浏览器模式不能读取本地文件 —— 请用「启动桌面端.bat」打开桌面应用后再导入小苗 GPS')
      }
      return
    }
    try {
      const text = await readTextFile(path)
      const bounds = useAppStore.getState().meta?.bounds_wgs84 ?? null
      const layer = parseSeedlingKmlOrGeoJson(text, path, bounds)
      if (layer.inBlockCount === 0) {
        const msg =
          `「${layer.filename}」共 ${layer.totalInFile.toLocaleString()} 个 GPS 点，但均不在当前区块范围内` +
          `（属于其他区块，已自动忽略）`
        pushLog(msg)
        useAppStore.getState().showToast(msg)
        return
      }
      useAppStore.getState().setSeedlings(layer)
      const extra = layer.dedupedCount > 0 ? `，合并重复打点 ${layer.dedupedCount} 个` : ''
      const msg =
        `已导入小苗 GPS「${layer.filename}」：自动筛出本区块 ${layer.inBlockCount.toLocaleString()} 株` +
        (layer.outsideBlockCount > 0
          ? `（已忽略其他区块 ${layer.outsideBlockCount.toLocaleString()} 个${extra}）`
          : extra
            ? `（${extra.slice(1)}）`
            : '')
      pushLog(msg)
      useAppStore.getState().showToast(msg)
    } catch (e) {
      const msg = `导入小苗 GPS 失败：${e instanceof Error ? e.message : String(e)}`
      pushLog(msg)
      useAppStore.getState().showToast(msg)
    }
  }, [pushLog])

  return {
    appStatus,
    notices,
    setNotices,
    pushNotice,
    absorbStatus,
    switchingBlock,
    setSwitchingBlock,
    wizard,
    setWizard,
    gapsError,
    staleWarnings,
    overviewDismissed,
    setOverviewDismissed,
    overviewPreview,
    demoHelp,
    setDemoHelp,
    resumeAsk,
    resetForTaskSwitch,
    loadGaps,
    probeAndLoad,
    onContinueResume,
    onRestartResume,
    onPickNewResume,
    onWizardDone,
    onSwitchBlock,
    onImportRoi,
    onImportSeedlings,
  }
}
