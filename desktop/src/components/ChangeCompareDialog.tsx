import { useMemo, useRef, useState } from 'react'
import {
  isTauri,
  openPath,
  pickFile,
  runChangeDetect,
  type ChangeDetectResult,
  type TaskView,
} from '../api/backend'
import { formatArea } from '../lib/estimate'
import { useAppStore } from '../store/useAppStore'
import { useEscapeClose, useFocusTrap } from '../lib/dialogKeys'
import { useI18n } from '../lib/useI18n'

interface Props {
  tasks: TaskView[]
  onClose: () => void
}

/**
 * 多期航拍变化监测对比弹窗（一期基准 vs 二期复飞）。
 *
 * 自动识别：
 *   1. 已恢复 / 补种成活（若一期任务已导入外业补种打卡 JSON，则自动计算精确单株补种成活率）；
 *   2. 持续空缺（未补种或补种未成活）；
 *   3. 新发枯死 / 新增缺株（按面积降序给出优先派工清单）；
 *   4. 生成带内联 SVG 空间变化图的离线 HTML/PDF 管理层报告与标准 GeoJSON。
 */
export default function ChangeCompareDialog({ tasks, onClose }: Props) {
  const { locale } = useI18n()
  const areaUnit = useAppStore((s) => s.areaUnit)
  const isEn = locale === 'en'
  const dialogRef = useRef<HTMLDivElement>(null)

  const readyTasks = useMemo(() => tasks.filter((t) => t.gaps_exists && t.gaps), [tasks])

  const [t1TaskId, setT1TaskId] = useState<string>(readyTasks[0]?.id ?? '__custom__')
  const [t2TaskId, setT2TaskId] = useState<string>(
    readyTasks[1]?.id ?? readyTasks[0]?.id ?? '__custom__',
  )
  const [customT1, setCustomT1] = useState('')
  const [customT2, setCustomT2] = useState('')
  const [customCheckin, setCustomCheckin] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [res, setRes] = useState<ChangeDetectResult | null>(null)

  useEscapeClose(onClose, !busy)
  useFocusTrap(dialogRef, true)

  const t1Task = readyTasks.find((t) => t.id === t1TaskId) ?? null
  const t2Task = readyTasks.find((t) => t.id === t2TaskId) ?? null

  const resolvedT1 = t1TaskId === '__custom__' ? customT1.trim() : (t1Task?.gaps ?? '')
  const resolvedT2 = t2TaskId === '__custom__' ? customT2.trim() : (t2Task?.gaps ?? '')
  const resolvedCheckin = customCheckin.trim() || t1Task?.field_checkin_path || null

  const canRun = Boolean(resolvedT1 && resolvedT2) && !busy

  const run = async () => {
    if (!resolvedT1 || !resolvedT2) {
      setErr(isEn ? 'Please choose both baseline (T1) and follow-up (T2) GeoJSON files.' : '请先选择一期基准与二期复飞的结果文件')
      return
    }
    setBusy(true)
    setErr(null)
    setRes(null)
    try {
      const out = await runChangeDetect({
        baseline_gaps: resolvedT1,
        followup_gaps: resolvedT2,
        baseline_label: t1Task?.name || undefined,
        followup_label: t2Task?.name || undefined,
        checkin_path: resolvedCheckin,
        lang: locale,
      })
      setRes(out)
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="wizard-mask">
      <div className="wizard field-modal" ref={dialogRef} role="dialog" aria-modal="true">
        <div className="wizard-head">
          <h1>{isEn ? '📊 Multi-Temporal Change Detection' : '📊 多期航拍变化监测与成活率对比'}</h1>
          <p className="dim">
            {isEn
              ? 'Compare Baseline (T1) and Follow-up (T2) flight detections to measure replanting survival rate, canopy recovery, persisted gaps, and new tree mortality.'
              : '对比同一地块前后两期无人机检测结果，自动统计「上次补种成活率 / 冠层恢复率」、「持续空缺」与「新发枯死缺株」，并输出独立可打印的变化监测报告。'}
          </p>
        </div>

        <div className="cc-grid">
          <div className="fc-field">
            <label>{isEn ? 'Baseline Period (T1 · Earlier)' : '一期基准（T1 · 较早航拍）'}</label>
            <select value={t1TaskId} onChange={(e) => setT1TaskId(e.target.value)}>
              {readyTasks.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                  {t.field_checkin_path ? (isEn ? ' [Has Field Check-in]' : ' [含外业打卡]') : ''}
                </option>
              ))}
              <option value="__custom__">
                {isEn ? 'Choose GeoJSON file manually…' : '手动选择 GeoJSON 文件…'}
              </option>
            </select>
            {t1TaskId === '__custom__' && (
              <div className="exp-path" style={{ marginTop: 6 }}>
                <input
                  className="mono"
                  value={customT1}
                  onChange={(e) => setCustomT1(e.target.value)}
                  placeholder="output/block-t1-gaps.geojson"
                />
                <button
                  type="button"
                  className="btn tiny"
                  onClick={async () => {
                    const p = await pickFile('gaps')
                    if (p) setCustomT1(p)
                  }}
                >
                  {isEn ? 'Browse' : '浏览'}
                </button>
              </div>
            )}
          </div>

          <div className="fc-field">
            <label>{isEn ? 'Follow-up Period (T2 · Later)' : '二期复飞（T2 · 较新航拍）'}</label>
            <select value={t2TaskId} onChange={(e) => setT2TaskId(e.target.value)}>
              {readyTasks.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name}
                </option>
              ))}
              <option value="__custom__">
                {isEn ? 'Choose GeoJSON file manually…' : '手动选择 GeoJSON 文件…'}
              </option>
            </select>
            {t2TaskId === '__custom__' && (
              <div className="exp-path" style={{ marginTop: 6 }}>
                <input
                  className="mono"
                  value={customT2}
                  onChange={(e) => setCustomT2(e.target.value)}
                  placeholder="output/block-t2-gaps.geojson"
                />
                <button
                  type="button"
                  className="btn tiny"
                  onClick={async () => {
                    const p = await pickFile('gaps')
                    if (p) setCustomT2(p)
                  }}
                >
                  {isEn ? 'Browse' : '浏览'}
                </button>
              </div>
            )}
          </div>
        </div>

        <div className="cc-checkin-row">
          <div className="dim" style={{ fontSize: 12 }}>
            {resolvedCheckin ? (
              <span className="ok-text">
                {isEn
                  ? `✓ Linked T1 field check-in (${resolvedCheckin.split(/[\\/]/).pop()}) — will calculate exact pit-level survival rate.`
                  : `✓ 已自动关联一期外业补种打卡（${resolvedCheckin.split(/[\\/]/).pop()}），将计算精确单株补种成活率`}
              </span>
            ) : (
              <span>
                {isEn
                  ? 'Optional: attach T1 field-checkin-*.json to compute exact pit-level survival rate (otherwise canopy recovery rate is computed).'
                  : '可选：附加一期外业补种回传 JSON 可精确到「单株补种成活率」（不填则按冠层面积统计恢复率）。'}
              </span>
            )}
          </div>
          <button
            type="button"
            className="btn tiny"
            onClick={async () => {
              const p = await pickFile('checkin')
              if (p) setCustomCheckin(p)
            }}
          >
            {isEn ? 'Attach Check-in…' : '手动指定打卡 JSON…'}
          </button>
        </div>

        {err && <div className="wizard-err">{err}</div>}

        {res && (
          <div className="cc-result">
            <div className="fc-kpis">
              <div className="fc-kpi">
                <span className="k">
                  {res.survival.survival_rate_pct != null
                    ? isEn
                      ? 'Replanting Survival Rate'
                      : '上次补种成活率'
                    : isEn
                      ? 'Canopy Recovery Rate'
                      : '冠层恢复率'}
                </span>
                <b className="ok">
                  {res.survival.survival_rate_pct != null
                    ? `${res.survival.survival_rate_pct}%`
                    : `${res.canopy_recovery_pct}%`}
                </b>
                <span className="dim" style={{ fontSize: 11 }}>
                  {res.survival.evaluated_points > 0
                    ? `${res.survival.survived_points}/${res.survival.evaluated_points} ${isEn ? 'survived' : '株成活'}`
                    : `${formatArea(res.area_sqm.recovered, areaUnit)} ${isEn ? 'closed' : '已闭合'}`}
                </span>
              </div>
              <div className="fc-kpi">
                <span className="k">{isEn ? 'Recovered Gaps' : '已恢复 / 补种成活'}</span>
                <b className="ok">{res.counts.recovered}</b>
                <span className="dim" style={{ fontSize: 11 }}>{formatArea(res.area_sqm.recovered, areaUnit)}</span>
              </div>
              <div className="fc-kpi">
                <span className="k">{isEn ? 'Persisted Gaps' : '持续空缺（未补/未活）'}</span>
                <b className="warn-text">{res.counts.persisted}</b>
                <span className="dim" style={{ fontSize: 11 }}>{formatArea(res.area_sqm.persisted_t2, areaUnit)}</span>
              </div>
              <div className="fc-kpi">
                <span className="k">{isEn ? 'New Mortality / Gaps' : '新发枯死 / 新增缺株'}</span>
                <b className="err-text">{res.counts.new_gap}</b>
                <span className="dim" style={{ fontSize: 11 }}>
                  {formatArea(res.area_sqm.new_gap, areaUnit)} · {isEn ? 'Net' : '净变'}{' '}
                  {res.area_sqm.net_change > 0 ? '+' : ''}
                  {formatArea(Math.abs(res.area_sqm.net_change), areaUnit)}
                </span>
              </div>
            </div>

            {res.top_new_gaps.length > 0 && (
              <div className="fc-table-wrap" style={{ maxHeight: 165 }}>
                <table className="fc-table">
                  <thead>
                    <tr>
                      <th>{isEn ? 'New Gap ID' : '新发缺株编号'}</th>
                      <th>{isEn ? 'Area' : '二期面积'}</th>
                      <th>{isEn ? 'Coordinates (Lat, Lon)' : '中心坐标 (纬, 经)'}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {res.top_new_gaps.map((g) => (
                      <tr key={g.gap_id}>
                        <td className="mono">{g.gap_id}</td>
                        <td className="mono">{formatArea(g.area_sqm, areaUnit)}</td>
                        <td className="mono dim">
                          {g.lat.toFixed(5)}, {g.lon.toFixed(5)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}

        <div className="wizard-foot">
          <div className="wizard-hint dim">
            {res
              ? `${isEn ? 'Output:' : '已保存至：'} ${res.outdir}`
              : isEn
                ? 'Generates change-detection.geojson & printable HTML/PDF report.'
                : '将输出 change-detection.geojson 与可打印变化监测报告'}
          </div>
          <div className="wizard-actions">
            <button type="button" className="btn" onClick={onClose} disabled={busy}>
              {isEn ? 'Close' : '关闭'}
            </button>
            {res?.report && (
              <button
                type="button"
                className="btn"
                disabled={!isTauri()}
                onClick={() => void openPath(res.report)}
              >
                {isEn ? '📄 Open Change Report' : '📄 打开变化监测报告'}
              </button>
            )}
            {res?.outdir && (
              <button
                type="button"
                className="btn"
                disabled={!isTauri()}
                onClick={() => void openPath(res.outdir)}
              >
                {isEn ? '📂 Open Folder' : '📂 打开目录'}
              </button>
            )}
            <button
              type="button"
              className="btn primary"
              disabled={!canRun}
              onClick={() => void run()}
            >
              {busy
                ? isEn
                  ? 'Comparing…'
                  : '正在分析变化…'
                : res
                  ? isEn
                    ? 'Re-run Comparison'
                    : '重新对比'
                  : isEn
                    ? '▶ Run Comparison'
                    : '▶ 开始变化对比'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
