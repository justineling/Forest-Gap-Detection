import { useEffect, useRef, useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { overviewPlan } from '../api/backend'
import type { OverviewPlan } from '../lib/overview'
import { polygonAreaM2 } from '../lib/geometry'
import { formatArea } from '../lib/estimate'
import { useI18n } from '../lib/useI18n'
import { detectParamDrift } from '../lib/paramDrift'

interface Props {
  staleWarnings?: string[]
  /**
   * 日志区是否展开（2026-10-25）。
   *
   * 折叠态只显示**最后一条**日志（`.sb-logs.is-1line` 用 CSS 隐藏前面所有行）。
   * 为什么按"最后一条"而不是"最新三条"：日志是流水，用户真正关心的是
   * "刚才那步到底成了没有"，那永远是最新一条；要看上下文就展开。
   */
  logOpen?: boolean
  onToggleLog?: () => void
  /** 「检测参数已改、结果未更新」提示条上的「重新检测」：打开参数窗（带开始检测按钮） */
  onRerunDetect?: () => void
}

export default function StatusBar({
  staleWarnings = [],
  logOpen = false,
  onToggleLog,
  onRerunDetect,
}: Props) {
  const logs = useAppStore((s) => s.logs)
  const backendOnline = useAppStore((s) => s.backendOnline)
  const tilesState = useAppStore((s) => s.tilesState)
  const manualAdded = useAppStore((s) => s.manualAdded)
  const manualDeleted = useAppStore((s) => s.manualDeleted)
  const manualEdited = useAppStore((s) => s.manualEdited)
  const roi = useAppStore((s) => s.roi)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const meta = useAppStore((s) => s.meta)
  const gapCount = useAppStore((s) => s.gaps.length)
  const detectParams = useAppStore((s) => s.detectParams)
  const resultParams = useAppStore((s) => s.resultParams)
  const detectRunning = useAppStore((s) => s.detect.running)
  const revertToResult = useAppStore((s) => s.revertDetectParamsToResult)
  const { t } = useI18n()
  // 检测参数改了但还没重跑：地图上的结果与参数窗里的数字对不上（检测中不提示，跑完自然一致）
  const drift = gapCount > 0 && !detectRunning ? detectParamDrift(resultParams, detectParams) : []
  const hasBand = staleWarnings.length > 0 || drift.length > 0
  const boxRef = useRef<HTMLDivElement>(null)
  // 当前影像的加速结构（内部金字塔 / 外置 .ovr / 无）。
  // 为什么放状态栏：用户最常问的就是"为什么缩到远处这么慢"，
  // 而答案就在这一格 —— 没金字塔时它会直接写着"无"。
  const [ovr, setOvr] = useState<OverviewPlan | null>(null)
  useEffect(() => {
    if (!backendOnline) {
      setOvr(null)
      return
    }
    let alive = true
    overviewPlan()
      .then((p) => {
        if (alive) setOvr(p)
      })
      .catch(() => {
        /* 拿不到就不显示，不打扰 */
      })
    return () => {
      alive = false
    }
  }, [backendOnline, meta?.source])

  useEffect(() => {
    const el = boxRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [logs, logOpen])

  return (
    <footer
      className={`statusbar${logOpen ? ' is-open' : ' is-compact'}${
        hasBand ? ' has-stale' : ''
      }`}
    >
      {/* 过期提示放最前面：它比"影像已就绪"重要得多 —— 后者只是状态，
          前者意味着"你现在看到的数字可能不对"。用整条橙带而不是一个小图标，
          是因为这条信息会被忽略就等于没有。 */}
      {staleWarnings.length > 0 && (
        <div className="sb-stale" title={staleWarnings.join('\n')}>
          <b>⚠️ 结果可能已过期</b>
          <span>{staleWarnings[0]}</span>
          {staleWarnings.length > 1 && <span className="dim">（另有 {staleWarnings.length - 1} 项）</span>}
          {drift.length > 0 && <span className="dim">· 另：检测参数已改 {drift.length} 项</span>}
        </div>
      )}
      {/* 「参数改了没重跑」：比「结果过期」轻一档（结果本身没错，只是不是按现在的参数算的），
          所以只在没有过期警示时单独占这一行；有过期警示时并进上面那条，不叠两行。 */}
      {staleWarnings.length === 0 && drift.length > 0 && (
        <div
          className="sb-stale sb-drift"
          title={drift.map((d) => `${d.label}：本次结果 ${d.result} → 现在 ${d.current}`).join('\n')}
        >
          <b>⚙️ 检测参数已改 {drift.length} 项，地图上仍是旧参数的结果</b>
          <span>{drift.map((d) => `${d.label} ${d.result} → ${d.current}`).join('；')}</span>
          {onRerunDetect && (
            <button type="button" className="btn tiny" onClick={onRerunDetect}>
              重新检测…
            </button>
          )}
          <button
            type="button"
            className="btn tiny ghost"
            onClick={() => revertToResult('user')}
            title="把参数窗里的检测参数改回这份结果实际用的值"
          >
            撤回改动
          </button>
        </div>
      )}
      <div className="sb-left">
        {/* 点与文案读同一个真值：`backendOnline && tilesState !== 'failed'`。
            原来只看 backendOnline —— 影像读不出来时也照样绿点 + "已就绪"。 */}
        <span className={backendOnline && tilesState !== 'failed' ? 'dot ok' : 'dot bad'} />
        {/* `sb-state`：这句在窄窗也要保留（见 styles.css 的 980px 断点）——
            它是唯一告诉你"影像到底能不能看"的一句话，比分辨率和 ROI 都重要。 */}
        <span className="dim sb-opt sb-state">
          {!backendOnline
            ? t('sb.offline')
            : tilesState === 'failed'
              ? t('sb.tileFail')
              : tilesState === 'ok'
                ? t('sb.loaded')
                : t('sb.loading')}
        </span>
        <span className="sep sb-opt" />
        <span className="dim sb-opt">
          ROI：{roi ? t('sb.roiYes', { ha: formatArea(polygonAreaM2(roi), areaUnit) }) : t('sb.roiNo')}
        </span>
        {meta && (
          <>
            <span className="sep sb-opt" />
            <span className="mono dim">
              {typeof meta.area_ha === 'number' && meta.area_ha > 0
                ? formatArea(meta.area_ha * 10000, areaUnit)
                : formatArea(meta.width * meta.height * meta.res_m * meta.res_m, areaUnit)}
              {' · '}
              {meta.res_m.toFixed(2)} m/px
              <span className="sb-opt">
                {' '}
                · {meta.width.toLocaleString()}×{meta.height.toLocaleString()} px
              </span>
            </span>
          </>
        )}
        {ovr && (
          <>
            <span className="sep sb-opt" />
            <span
              className="dim sb-opt"
              title={
                ovr.kind === 'none'
                  ? '这张影像没有金字塔：缩放到远处会明显变慢，可点顶部横幅建立'
                  : ovr.kind === 'external'
                    ? `外置 .ovr 加速：${ovr.ovr_path ?? ''}`
                    : '金字塔写在 tif 内部'
              }
            >
              {ovr.kind === 'none'
                ? '⚠️ 无加速结构（远处会慢）'
                : `加速：${ovr.kind === 'external' ? '外置 .ovr' : '内部金字塔'} ×${ovr.levels?.length ?? 0}`}
            </span>
          </>
        )}
        <span className="sep sb-opt" />
        <span className="dim sb-opt">
          {t('sb.edits')}：+{manualAdded} / −{manualDeleted} / ✎{manualEdited}
        </span>
      </div>
      <div className={`sb-logs${logOpen ? '' : ' is-1line'}`} ref={boxRef}>
        {logs.length === 0 && (
          <span className="dim">就绪。跟着地图下方命令条走就行。</span>
        )}
        {logs.map((l, i) => (
          <div key={i} className="log-line">
            {l}
          </div>
        ))}
      </div>
      {/* 日志展开/收起：与顶部拖拽手柄并存 —— 拖 = 任意高度，点 = 两档。
          为什么两个都要：拖拽是"我要认真看"，点击是"我就瞄一眼刚才那步"。 */}
      {onToggleLog && (
        <button
          type="button"
          className="sb-more"
          onClick={onToggleLog}
          title={logOpen ? '收起日志（只留最新一条）' : `展开日志（共 ${logs.length} 条）`}
          aria-label={logOpen ? '收起日志' : '展开日志'}
          aria-expanded={logOpen}
        >
          {logOpen ? '⌄' : '⌃'}
        </button>
      )}
    </footer>
  )
}
