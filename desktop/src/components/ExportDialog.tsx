import { useRef, useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import {
  exportBundleWithProgress,
  isTauri,
  openPath,
  pickOutputDir,
  type ExportProgress,
  type ExportResponse,
} from '../api/backend'
import { polygonAreaM2 } from '../lib/geometry'
import { countClasses, describeExportPlan } from '../lib/exportPreview'
import { formatArea, isBelowPlantThreshold, isPlantable, thresholdDensityOf } from '../lib/estimate'
import { detectParamDrift } from '../lib/paramDrift'
import { useEscapeClose, useFocusTrap } from '../lib/dialogKeys'
import { useI18n } from '../lib/useI18n'
import type { GapCollection } from '../types'

function baseName(p: string): string {
  return p.split(/[\\/]/).pop() ?? p
}

/**
 * 导出交付包。
 *
 * 为什么做成对话框而不是直接导出：
 * 交付包是给现场/主管的最终产物，**输出目录必须让用户确认**（默认写到
 * 程序目录下的 output/ 里，用户根本找不到）。
 *
 * 导出内容由后端 `export_arcgis.py` 权威生成（WGS84 + UTM49N 双坐标系
 * GeoJSON / Shapefile、8 分类 KML、按类别分包、放样点位、一页报告）。
 */
export default function ExportDialog({
  onClose,
  onOpenRules,
}: {
  onClose: () => void
  onOpenRules?: () => void
}) {
  const gaps = useAppStore((s) => s.gaps)
  const clearanceM = useAppStore((s) => s.clearanceM)
  const minPlantTrees = useAppStore((s) => s.minPlantTrees)
  const minPlantAreaSqm = useAppStore((s) => s.minPlantAreaSqm)
  const thresholdMode = useAppStore((s) => s.thresholdMode)
  const plantTreeCounts = useAppStore((s) => s.plantTreeCounts)
  const targetDensity = useAppStore((s) => s.detectParams.targetDensity)
  const allowOffRow = useAppStore((s) => s.detectParams.allowOffRow)
  const plantingGrid = useAppStore((s) => s.plantingGrid)
  const thresholdBasis = useAppStore((s) => s.thresholdBasis)
  const detectParams = useAppStore((s) => s.detectParams)
  const resultParams = useAppStore((s) => s.resultParams)
  const manualAdded = useAppStore((s) => s.manualAdded)
  const manualEdited = useAppStore((s) => s.manualEdited)
  const manualDeleted = useAppStore((s) => s.manualDeleted)
  const meta = useAppStore((s) => s.meta)
  const roi = useAppStore((s) => s.roi)
  const outputDir = useAppStore((s) => s.outputDir)
  const setOutputDir = useAppStore((s) => s.setOutputDir)
  const markExported = useAppStore((s) => s.markExported)
  const pushLog = useAppStore((s) => s.pushLog)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const { locale, t } = useI18n()

  const [dir, setDir] = useState(outputDir)
  const [busy, setBusy] = useState(false)
  const [progress, setProgress] = useState<ExportProgress | null>(null)
  const [res, setRes] = useState<ExportResponse | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const dialogRef = useRef<HTMLDivElement>(null)
  // Esc = 关闭。导出中（busy）不响应：文件正在写盘，中途关窗会让人以为没导出。
  useEscapeClose(onClose, !busy)
  useFocusTrap(dialogRef, true)

  /**
   * 「点导出之前」的预览。
   *
   * 数字全部来自 `lib/exportPreview.ts`（纯函数、有单测），它对着
   * `scripts/tile_server.py::export_bundle()` 的实际产出清单逐项对齐 ——
   * 不写死任何"21 个文件"这类数字，因为**按类别分包的文件数随数据变化**。
   *
   * 计算放在渲染里而不是 `useMemo`：`gaps` 变化本来就整块重渲染，
   * 而且这里没有昂贵运算（一次 Set 去重）。**注意：不能加在任何 early return 之后。**
   */
  const treeFilter =
    thresholdMode === 'trees' && minPlantTrees >= 2
      ? { minTrees: minPlantTrees, countsByGapId: plantTreeCounts }
      : null
  const plantableActive = gaps.filter(
    (f) => isPlantable(f.properties.class) && !isBelowPlantThreshold(f, minPlantAreaSqm, treeFilter),
  )
  const plantableAreaSqm = plantableActive.reduce((acc, f) => acc + (f.properties.area_sqm ?? 0), 0)

  const isEn = locale === 'en'
  // 起种门槛实际换算依据（检测格网 / 设计密度）—— 取原始字段在渲染里算，避免选择器每次返回新对象
  const thrBasis = thresholdDensityOf(thresholdBasis, plantingGrid, targetDensity)
  // 检测参数改过但没重跑：交付包里的多边形仍是旧参数算的，导出前再提醒一次
  const drift = gaps.length > 0 ? detectParamDrift(resultParams, detectParams) : []
  const plan = describeExportPlan(
    {
      gapCount: gaps.length,
      classCount: countClasses(gaps),
      hasGrid: !!plantingGrid?.plant_pitch_m,
    },
    locale,
  )

  const chooseDir = async () => {
    try {
      const picked = await pickOutputDir()
      if (picked) {
        setDir(picked)
        setOutputDir(picked)
      } else if (!isTauri()) {
        pushLog('浏览器模式没有文件夹对话框 —— 直接在上面填路径（桌面应用里可以点「选择」）')
      }
    } catch (e) {
      pushLog(`选择目录失败：${e instanceof Error ? e.message : String(e)}`)
    }
  }

  const run = async () => {
    setBusy(true)
    setErr(null)
    setRes(null)
    setProgress(null)
    if (dir) setOutputDir(dir)
    // 发起导出这一刻的数据版本 —— 导出完成后"交付包是否过期"拿它比（见 lib/workflow.ts）
    const rev = useAppStore.getState().editRev
    try {
      const collection: GapCollection = { type: 'FeatureCollection', features: gaps }
      const out = await exportBundleWithProgress(
        {
          gaps: collection,
          outdir: dir || undefined,
          // ⚠️ 退让距离、起种门槛与密度必须与界面一致，否则报告里的株数与面积对不上
          clearance_m: clearanceM,
          min_plant_area_sqm: minPlantAreaSqm,
          min_plant_trees: thresholdMode === 'trees' && minPlantTrees >= 2 ? minPlantTrees : 0,
          threshold_mode: thresholdMode,
          target_density: targetDensity,
          // 门槛实际换算用的密度与来源：README / 报告写「≥ N 株 ≈ X m²（按检测格网 157.9 株/ha）」
          threshold_density: thrBasis.density,
          threshold_basis: thrBasis.basis,
          allow_off_row: allowOffRow,
          planting_grid: plantingGrid ?? undefined,
          audit: { added: manualAdded, edited: manualEdited, deleted: manualDeleted },
          image: meta
            ? {
                name: baseName(meta.source),
                width: meta.width,
                height: meta.height,
                res_m: meta.res_m,
                crs: meta.crs,
              }
            : undefined,
          roi: {
            has_roi: !!roi,
            area_sqm: roi ? Math.round(polygonAreaM2(roi)) : 0,
          },
          lang: locale,
        },
        (p) => setProgress(p),
      )
      if (out.ok === false) throw new Error(out.error || '后端返回失败')
      setRes(out)
      // 同时记下版本号、退让、起种门槛与密度：之后再改任一项，第 ⑤ 步要退回「需重导」。
      markExported({
        rev,
        clearance: clearanceM,
        minPlantAreaSqm,
        targetDensity,
        allowOffRow,
      })
      pushLog(`导出完成 → ${out.outdir}（${out.files.length} 个文件）`)
      for (const f of out.files) pushLog(`  · ${baseName(f)}`)
      for (const n of out.notes ?? []) pushLog(`  ⚠️ ${n}`)
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      setErr(msg)
      pushLog(`导出失败：${msg}`)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="wizard-mask">
      <div className="wizard export-dialog" ref={dialogRef} role="dialog" aria-modal="true">
        <div className="wizard-head">
          <h1>{t('exp.title')}</h1>
          <p className="dim">
            {isEn
              ? 'Generates a README guide, one-page HTML report, planting-area-only GIS layers (ArcGIS Pro & ArcMap 10.x), GPS planting points, and full per-class archives.'
              : '按中文易懂名称生成文件用途说明、一页汇总报告、仅可补种区（兼容 ArcGIS Pro 与 ArcMap 10.x）、放样点位，以及全部地物存档与按类别分包。'}
          </p>
        </div>

        <div className="exp-row">
          <span className="exp-label">{t('exp.outdir')}</span>
          <div className="exp-path">
            <input
              className="mono"
              value={dir}
              placeholder={
                isTauri()
                  ? isEn
                    ? 'Click "Choose" to pick a folder'
                    : '点「选择」挑一个文件夹'
                  : isEn
                    ? 'Leave blank = default output/<block>/export'
                    : '留空 = 后端默认 output/<区块>/export'
              }
              onChange={(e) => setDir(e.target.value)}
              spellCheck={false}
            />
            <button className="btn" onClick={chooseDir} disabled={busy}>
              {t('exp.choose')}
            </button>
          </div>
          <div className="exp-hint dim">
            {isEn ? (
              <>
                Remembers last choice. Blank writes to <span className="mono">output/&lt;block&gt;/export/</span>.
              </>
            ) : (
              <>
                记住上次选择。留空则写到项目 <span className="mono">output/&lt;区块&gt;/export/</span>。
              </>
            )}
          </div>
        </div>

        <div className="exp-summary">
          <div>
            <span className="k">{isEn ? 'Plantable' : '可补种'}</span>
            <b>
              {plantableActive.length.toLocaleString()} {isEn ? 'gaps' : '块'} · {formatArea(plantableAreaSqm, areaUnit)}
            </b>
          </div>
          <div>
            <span className="k">{isEn ? 'Density / Clearance' : '密度 / 退让 / 树行'}</span>
            <b>
              {targetDensity} {isEn ? 'trees/ha' : '株/ha'} · {clearanceM.toFixed(1)} m ·{' '}
              {allowOffRow
                ? isEn
                  ? 'Off-row ≤2.2m'
                  : '可离行≤2.2m'
                : isEn
                  ? 'Row-aligned'
                  : '严格对行'}
            </b>
          </div>
          <div>
            <span className="k">{isEn ? 'Min. Threshold' : '起种门槛'}</span>
            <b>
              {minPlantAreaSqm > 0
                ? `≥${minPlantTrees} ${isEn ? 'trees' : '株'} (${formatArea(minPlantAreaSqm, areaUnit)})`
                : isEn
                  ? 'No minimum'
                  : '不限(含单株)'}
              {minPlantAreaSqm > 0 && (
                <span className="dim exp-basis">
                  {isEn
                    ? ` · per ${thrBasis.basis === 'grid' ? 'detected grid' : 'design density'} ${thrBasis.density}/ha`
                    : ` · 按${thrBasis.basis === 'grid' ? '检测格网' : '设计密度'} ${thrBasis.density} 株/ha`}
                </span>
              )}
              {onOpenRules && !busy && (
                <button
                  type="button"
                  className="kpi-rules-link"
                  style={{ marginLeft: 8 }}
                  onClick={onOpenRules}
                  title={t('lp.filteredClickTitle')}
                >
                  {isEn ? 'Edit rules ↗' : '改口径 ↗'}
                </button>
              )}
            </b>
          </div>
          <div>
            <span className="k">{isEn ? 'Scope / Audit' : '范围 / 留痕'}</span>
            <b>
              {roi
                ? `${isEn ? 'ROI' : '圈选'} ${formatArea(polygonAreaM2(roi), areaUnit)}`
                : isEn
                  ? 'Full'
                  : '整幅'}{' '}
              · +{manualAdded}/✎{manualEdited}/−{manualDeleted}
            </b>
          </div>
        </div>

        {drift.length > 0 && (
          <div className="exp-drift" role="note">
            <b>{isEn ? '⚠️ Detection settings changed since this result' : '⚠️ 检测参数改过，还没重新检测'}</b>
            <span>
              {isEn
                ? 'The polygons below were detected with the old settings: '
                : '要导出的多边形仍是按旧参数检测的：'}
              {drift.map((d) => `${d.label} ${d.result} → ${d.current}`).join('；')}
              {isEn
                ? '. Close this dialog and re-run detection to deliver with the new settings.'
                : '。想按新参数交付，请先关掉此窗重新检测；照常导出则交付包如实记录结果文件里的参数。'}
            </span>
          </div>
        )}

        <div className="exp-plan">
          <div className="exp-plan-head">
            <b>{isEn ? 'Files to be generated' : '这次会生成什么'}</b>
            <span className="dim">
              {isEn ? (
                <>
                  Total <b className="exp-plan-total">{plan.totalFiles}</b> files
                  {gaps.length > 0 ? ` · from ${gaps.length.toLocaleString()} gaps` : ''}
                </>
              ) : (
                <>
                  共 <b className="exp-plan-total">{plan.totalFiles}</b> 个文件
                  {gaps.length > 0 ? ` · 基于当前 ${gaps.length.toLocaleString()} 块结果` : ''}
                </>
              )}
            </span>
          </div>
          <ul className="exp-plan-list">
            {plan.groups.map((g) => (
              <li key={g.key} className={g.files === 0 ? 'exp-plan-item off' : 'exp-plan-item'}>
                <span className="exp-plan-num">{g.files}</span>
                <span className="exp-plan-body">
                  <span className="exp-plan-label">
                    {g.label}
                    {g.variable && (
                      <span className="exp-plan-var">{isEn ? 'varies by data' : '随数据变化'}</span>
                    )}
                  </span>
                  <span className="exp-plan-detail dim">{g.detail}</span>
                </span>
              </li>
            ))}
          </ul>
          {plan.skipped.length > 0 && (
            <div className="exp-plan-skip">
              ⚠️ {isEn ? 'Skipped: ' : '会跳过：'}
              {plan.skipped.join(isEn ? '; ' : '；')}
            </div>
          )}
          <div className="exp-plan-where dim">
            {isEn ? (
              <>
                Output folder: <span className="mono">{dir || 'output/<block>/export'}</span> (per-class zips in{' '}
                <span className="mono">by-class/</span>)
              </>
            ) : (
              <>
                全部写进：<span className="mono">{dir || 'output/<区块>/export'}</span>（按类别分包的在{' '}
                <span className="mono">按类别分包</span> 子文件夹里）
              </>
            )}
          </div>
        </div>

        {busy && (
          <div className="exp-progress" role="status" aria-live="polite">
            <div className="exp-progress-head">
              <span>{progress?.stage || t('exp.busy')}</span>
              <span className="mono">
                {progress
                  ? `${progress.step}/${progress.total} · ${progress.files_done} ${locale === 'en' ? 'files' : '个文件'}`
                  : '…'}
              </span>
            </div>
            <div className="exp-progress-track">
              <div
                className="exp-progress-fill"
                style={{
                  width: `${
                    progress && progress.total > 0
                      ? Math.max(6, Math.min(100, Math.round((progress.step / progress.total) * 100)))
                      : 12
                  }%`,
                }}
              />
            </div>
          </div>
        )}

        {err && <div className="wizard-err">{err}</div>}

        {res && (
          <div className="exp-result">
            <div className="exp-result-head">
              <b>✓ 导出完成</b>
              <span className="dim">
                {res.counts?.features ?? 0} 个要素 · {res.counts?.planting_points ?? 0} 个放样点 ·{' '}
                {res.files.length} 个文件
              </span>
            </div>
            <ul className="exp-files">
              {res.files.map((f) => (
                <li key={f} className="mono">
                  {f.slice(res.outdir.length).replace(/^[\\/]/, '')}
                </li>
              ))}
            </ul>
            {res.report && (
              <div className="exp-report">
                一页汇总报告：<span className="mono">{baseName(res.report)}</span>
              </div>
            )}
            {(res.notes ?? []).length > 0 && (
              <ul className="exp-notes">
                {(res.notes ?? []).map((n) => (
                  <li key={n}>⚠️ {n}</li>
                ))}
              </ul>
            )}
          </div>
        )}

        <div className="wizard-foot">
          <div className="wizard-hint dim">
            交付包目录：<span className="mono">{res?.outdir || dir || 'output/<区块>/export'}</span>
          </div>
          <div className="wizard-actions">
            <button className="btn" onClick={onClose} disabled={busy}>
              {t('exp.close')}
            </button>
            {res?.field_app && (
              <button
                className="btn"
                onClick={() => void openPath(res.field_app!)}
                disabled={!isTauri()}
                title={
                  isTauri()
                    ? isEn
                      ? 'Open Offline Mobile GPS Field Navigator HTML (send to phone via WeChat/USB)'
                      : '预览手机离线外业补种导航页（发微信到手机即可离线 GPS 引导 + 拍照打卡）'
                    : '浏览器模式不支持'
                }
              >
                {isEn ? '📱 Field Nav App' : '📱 外业导航页'}
              </button>
            )}
            {res?.report && (
              <button
                className="btn"
                onClick={() => void openPath(res.report!)}
                disabled={!isTauri()}
                title={
                  isTauri()
                    ? isEn
                      ? 'Open Executive HTML Report in browser (Ctrl+P for A4 PDF)'
                      : '在浏览器中打开管理层一页报告（支持一键打印 PDF）'
                    : '浏览器模式不支持'
                }
              >
                {isEn ? '📄 Open Report' : '📄 打开报告'}
              </button>
            )}
            {res && (
              <button
                className="btn"
                onClick={() => void openPath(res.outdir)}
                disabled={!isTauri()}
                title={isTauri() ? '在资源管理器里打开' : '浏览器模式不支持'}
              >
                {t('exp.openFolder')}
              </button>
            )}
            <button className="btn primary big" onClick={run} disabled={busy || gaps.length === 0}>
              {busy ? t('exp.busy') : res ? t('exp.reexport') : t('exp.start')}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
