import { useEffect, useRef, useState } from 'react'
import {
  isTauri,
  loadTaskCheckin,
  pickFile,
  readTextFile,
  saveTaskCheckin,
  type TaskView,
} from '../api/backend'
import {
  matchTaskIdByBlock,
  parseFieldCheckin,
  type FieldCheckinPackage,
  type FieldCheckinStatus,
} from '../lib/fieldCheckin'
import { useEscapeClose, useFocusTrap } from '../lib/dialogKeys'
import { useI18n } from '../lib/useI18n'

interface Props {
  tasks: TaskView[]
  initialTaskId?: string | null
  onClose: () => void
  onSaved: () => Promise<void> | void
}

/**
 * 外业补种回传验收对话框（内业 + 外业闭环）。
 *
 * 支持导入工人手机离线导航页导出的 `field-checkin-*.json`：
 *   - 自动按区块名匹配对应任务；
 *   - 汇总补种完成率、已补种/不可种/跳过统计、平均 GPS 偏差与作业员；
 *   - 内嵌现场打卡照片缩略图预览（点击看大图）；
 *   - 落盘保存到 `<data_base>/output/<job>-checkin.json`，同步更新任务中心进度徽章，
 *     并在后续多期复飞对比时自动作为「上次补种成活率」的精准基准。
 */
export default function FieldCheckinDialog({ tasks, initialTaskId, onClose, onSaved }: Props) {
  const { locale } = useI18n()
  const isEn = locale === 'en'
  const dialogRef = useRef<HTMLDivElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const [selectedTaskId, setSelectedTaskId] = useState<string>(
    initialTaskId || tasks[0]?.id || '',
  )
  const [rawJson, setRawJson] = useState<string | null>(null)
  const [pkg, setPkg] = useState<FieldCheckinPackage | null>(null)
  const [filter, setFilter] = useState<'all' | FieldCheckinStatus>('all')
  const [saving, setSaving] = useState(false)
  const [savedNotice, setSavedNotice] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [zoomPhoto, setZoomPhoto] = useState<{ src: string; title: string } | null>(null)

  useEscapeClose(() => {
    if (zoomPhoto) setZoomPhoto(null)
    else onClose()
  }, !saving)
  useFocusTrap(dialogRef, true)

  // 若所选任务磁盘上已有验收记录，自动加载供随时复查
  useEffect(() => {
    if (!selectedTaskId || !isTauri()) return
    let alive = true
    void loadTaskCheckin(selectedTaskId).then((text) => {
      if (!alive || !text) return
      try {
        setPkg(parseFieldCheckin(text))
        setRawJson(text)
        setErr(null)
      } catch {
        /* 忽略损坏旧文件 */
      }
    })
    return () => {
      alive = false
    }
  }, [selectedTaskId])

  const ingestText = (text: string) => {
    setErr(null)
    setSavedNotice(null)
    try {
      const parsed = parseFieldCheckin(text)
      setPkg(parsed)
      setRawJson(text)
      const matched = matchTaskIdByBlock(tasks, parsed.block)
      if (matched) setSelectedTaskId(matched)
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    }
  }

  const pickCheckinFile = async () => {
    if (isTauri()) {
      const p = await pickFile('checkin')
      if (!p) return
      try {
        const text = await readTextFile(p)
        ingestText(text)
      } catch (e) {
        setErr(e instanceof Error ? e.message : String(e))
      }
    } else {
      fileInputRef.current?.click()
    }
  }

  const saveToTask = async () => {
    if (!pkg || !rawJson) return
    if (!selectedTaskId) {
      setErr(isEn ? 'Please select a target task.' : '请先选择要绑定的区块任务')
      return
    }
    setSaving(true)
    setErr(null)
    try {
      if (isTauri()) {
        await saveTaskCheckin({
          task_id: selectedTaskId,
          checkin_json: rawJson,
          planted_count: pkg.summary.planted_count,
          total_count: pkg.summary.total_points,
        })
        await onSaved()
      }
      setSavedNotice(
        isEn
          ? 'Saved to task. Future multi-temporal comparisons will automatically compute pit-level survival rate from this check-in.'
          : '已归档到该任务！后续对该区块执行「多期变化对比」时，将自动关联这份外业打卡计算精确补种成活率。',
      )
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  const visibleRecords = (pkg?.records ?? []).filter((r) =>
    filter === 'all' ? true : r.status === filter,
  )

  return (
    <div className="wizard-mask">
      <div className="wizard field-modal" ref={dialogRef} role="dialog" aria-modal="true">
        <div className="wizard-head">
          <h1>{isEn ? '📱 Field Check-in & Acceptance' : '📱 外业补种回传验收'}</h1>
          <p className="dim">
            {isEn
              ? 'Import the field-checkin-*.json exported from the offline mobile navigator to verify photos, GPS offsets, and bind survival tracking to this block.'
              : '导入工人用「03-外业补种导航-手机离线版.html」拍照打卡后回传的 JSON 文件，查看现场照片与 GPS 偏差，并自动绑定至任务用于下期复飞成活率统计。'}
          </p>
        </div>

        <div className="fc-controls">
          <div className="fc-field">
            <label>{isEn ? 'Target Task' : '绑定区块任务'}</label>
            <select
              value={selectedTaskId}
              onChange={(e) => {
                setSelectedTaskId(e.target.value)
                setPkg(null)
                setRawJson(null)
                setSavedNotice(null)
              }}
            >
              {tasks.length === 0 && (
                <option value="">{isEn ? 'No tasks yet' : '暂无任务'}</option>
              )}
              {tasks.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name} ({t.job})
                </option>
              ))}
            </select>
          </div>
          <div className="fc-actions">
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              style={{ display: 'none' }}
              onChange={(e) => {
                const f = e.target.files?.[0]
                if (!f) return
                void f.text().then(ingestText)
                e.target.value = ''
              }}
            />
            <button type="button" className="btn primary" onClick={() => void pickCheckinFile()}>
              {isEn ? '📥 Import Check-in JSON…' : '📥 选择外业回传 JSON…'}
            </button>
          </div>
        </div>

        {err && <div className="wizard-err">{err}</div>}
        {savedNotice && <div className="fc-notice">{savedNotice}</div>}

        {pkg ? (
          <>
            <div className="fc-kpis">
              <div className="fc-kpi">
                <span className="k">{isEn ? 'Planted / Total' : '已补种 / 总坑位'}</span>
                <b className="ok">
                  {pkg.summary.planted_count} / {pkg.summary.total_points} ({pkg.summary.completion_pct}%)
                </b>
              </div>
              <div className="fc-kpi">
                <span className="k">{isEn ? 'Blocked / Skipped' : '不可种 / 跳过'}</span>
                <b>
                  {pkg.summary.blocked_count} / {pkg.summary.skipped_count}
                </b>
              </div>
              <div className="fc-kpi">
                <span className="k">{isEn ? 'Site Photos' : '现场照片'}</span>
                <b>{pkg.summary.photo_count}</b>
              </div>
              <div className="fc-kpi">
                <span className="k">{isEn ? 'Avg GPS Offset' : '平均 GPS 偏差'}</span>
                <b>
                  {pkg.summary.avg_offset_m != null ? `${pkg.summary.avg_offset_m} m` : '—'}
                </b>
              </div>
            </div>

            <div className="fc-meta-line dim">
              <span>
                {isEn ? 'Block:' : '回传区块：'}
                <b className="mono">{pkg.block}</b>
              </span>
              {pkg.summary.workers.length > 0 && (
                <span>
                  {isEn ? 'Workers:' : '作业员：'}
                  {pkg.summary.workers.join('、')}
                </span>
              )}
              {pkg.exported_at && (
                <span className="mono">{pkg.exported_at.slice(0, 16).replace('T', ' ')}</span>
              )}
            </div>

            <div className="fc-tabs">
              {(
                [
                  ['all', isEn ? `All (${pkg.records.length})` : `全部 (${pkg.records.length})`],
                  ['planted', isEn ? `Planted (${pkg.summary.planted_count})` : `已补种 (${pkg.summary.planted_count})`],
                  ['blocked', isEn ? `Blocked (${pkg.summary.blocked_count})` : `不可种 (${pkg.summary.blocked_count})`],
                  ['skipped', isEn ? `Skipped (${pkg.summary.skipped_count})` : `已跳过 (${pkg.summary.skipped_count})`],
                ] as const
              ).map(([k, lbl]) => (
                <button
                  key={k}
                  type="button"
                  className={filter === k ? 'btn tiny primary' : 'btn tiny'}
                  onClick={() => setFilter(k)}
                >
                  {lbl}
                </button>
              ))}
            </div>

            <div className="fc-table-wrap">
              <table className="fc-table">
                <thead>
                  <tr>
                    <th>{isEn ? 'Pit ID' : '坑位编号'}</th>
                    <th>{isEn ? 'Status' : '状态'}</th>
                    <th>{isEn ? 'Worker' : '作业员'}</th>
                    <th>{isEn ? 'Offset' : 'GPS 偏差'}</th>
                    <th>{isEn ? 'Photo' : '现场照片'}</th>
                    <th>{isEn ? 'Note' : '备注'}</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleRecords.slice(0, 150).map((r) => (
                    <tr key={r.point_id}>
                      <td className="mono">
                        {r.point_id}
                        {r.gap_id ? <span className="dim"> · {r.gap_id}</span> : null}
                      </td>
                      <td>
                        <span className={`fc-st st-${r.status}`}>
                          {r.status === 'planted'
                            ? isEn
                              ? 'Planted'
                              : '已补种'
                            : r.status === 'blocked'
                              ? isEn
                                ? 'Blocked'
                                : '不可种'
                              : isEn
                                ? 'Skipped'
                                : '跳过'}
                        </span>
                      </td>
                      <td>{r.worker}</td>
                      <td className="mono">{r.offset_m != null ? `${r.offset_m} m` : '—'}</td>
                      <td>
                        {r.photo ? (
                          <img
                            src={r.photo}
                            alt={r.point_id}
                            className="fc-thumb"
                            onClick={() => setZoomPhoto({ src: r.photo!, title: `${r.point_id} · ${r.worker}` })}
                          />
                        ) : (
                          <span className="dim">—</span>
                        )}
                      </td>
                      <td className="dim">{r.note || '—'}</td>
                    </tr>
                  ))}
                  {visibleRecords.length === 0 && (
                    <tr>
                      <td colSpan={6} className="dim" style={{ textAlign: 'center', padding: 16 }}>
                        {isEn ? 'No records in this filter.' : '当前筛选无打卡记录'}
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <div className="fc-empty dim">
            {isEn
              ? 'No check-in data loaded yet. Export a bundle first to get "03-Field-Nav-Offline.html", let field workers check in offline on their phones, then import the returned JSON here.'
              : '尚未加载外业回传数据。先导出交付包获取「03-外业补种导航-手机离线版.html」发给工人手机打卡，再将回传的 JSON 导入此处即可验收归档。'}
          </div>
        )}

        <div className="wizard-foot">
          <div className="wizard-hint dim">
            {isEn
              ? 'Check-in JSON is stored locally alongside the block output.'
              : '验收文件将原子保存至数据目录 output/<区块>/<区块>-checkin.json'}
          </div>
          <div className="wizard-actions">
            <button type="button" className="btn" onClick={onClose} disabled={saving}>
              {isEn ? 'Close' : '关闭'}
            </button>
            <button
              type="button"
              className="btn primary"
              disabled={!pkg || !selectedTaskId || saving}
              onClick={() => void saveToTask()}
            >
              {saving
                ? isEn
                  ? 'Saving…'
                  : '正在归档…'
                : isEn
                  ? '✓ Save to Task'
                  : '✓ 归档到任务'}
            </button>
          </div>
        </div>
      </div>

      {zoomPhoto && (
        <div className="fc-lightbox" onClick={() => setZoomPhoto(null)}>
          <div className="fc-lightbox-inner" onClick={(e) => e.stopPropagation()}>
            <div className="fc-lightbox-head">
              <b>{zoomPhoto.title}</b>
              <button type="button" className="btn tiny" onClick={() => setZoomPhoto(null)}>
                ✕
              </button>
            </div>
            <img src={zoomPhoto.src} alt={zoomPhoto.title} />
          </div>
        </div>
      )}
    </div>
  )
}
