import { useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { ALL_CLASSES } from '../lib/classes'
import { formatAreaBoth } from '../lib/estimate'
import { useI18n } from '../lib/useI18n'
import type { GapClass } from '../types'

/**
 * 批量操作栏（选中 ≥ 1 块时浮在地图底部）。
 *
 * 三个设计点：
 * 1. **显示合计面积**：用户框选一片时最想知道"这一片一共多少 m²"，
 *    因为它直接决定要不要改判成"非种植区"。
 * 2. **改判默认选「非种植区」**：最高频的批量操作是"这一片其实不是空地"，
 *    默认值就放在那儿，少一次点击。
 * 3. **一次操作 = 一步撤销**：走 store 的 `batchSetClass` / `batchDeleteGaps`，
 *    它们各自只压一个快照。否则框选 40 块删除后要按 40 次 Ctrl+Z。
 */
export default function BatchBar() {
  const selectedIds = useAppStore((s) => s.selectedIds)
  const gaps = useAppStore((s) => s.gaps)
  const batchSetClass = useAppStore((s) => s.batchSetClass)
  const batchDeleteGaps = useAppStore((s) => s.batchDeleteGaps)
  const clearSelection = useAppStore((s) => s.clearSelection)
  const reviewStyle = useAppStore((s) => s.reviewStyle)
  const { t, clsLabel } = useI18n()
  const [cls, setCls] = useState<GapClass>('undeveloped')

  if (selectedIds.length === 0) return null

  const pick = new Set(selectedIds)
  const picked = gaps.filter((f) => pick.has(f.properties.gap_id))
  const area = picked.reduce((a, f) => a + (f.properties.area_sqm ?? 0), 0)

  // 选中项可能跨多个类别 —— 显示出来，避免用户以为选中的都是同一类
  const byClass = new Map<GapClass, number>()
  for (const f of picked) byClass.set(f.properties.class, (byClass.get(f.properties.class) ?? 0) + 1)

  return (
    <div className="batch-bar" role="toolbar" aria-label="批量操作">
      <div className="bb-info">
        <b>{t('bb.selected', { n: picked.length })}</b>
        <span className="dim">{t('bb.total', { area: formatAreaBoth(area) })}</span>
        {byClass.size > 1 && (
          <span className="bb-mix">
            {[...byClass.entries()]
              .map(([c, n]) => `${clsLabel(c)} ${n}`)
              .join(' · ')}
          </span>
        )}
      </div>

      <div className="bb-actions">
        {reviewStyle === 'simple' ? (
          <>
            <button
              type="button"
              className="btn tiny bb-plant"
              onClick={() => batchSetClass(selectedIds, 'open_patch')}
            >
              {t('bb.batchPlant')}
            </button>
            <button
              type="button"
              className="btn tiny bb-exclude"
              onClick={() => batchSetClass(selectedIds, 'manual_exclude')}
            >
              {t('bb.batchExclude')}
            </button>
            <button
              type="button"
              className="btn tiny"
              onClick={() => batchSetClass(selectedIds, 'uncertain')}
            >
              {t('bb.batchUncertain')}
            </button>
          </>
        ) : (
          <>
            <span className="dim">{t('bb.changeTo')}</span>
            <select value={cls} onChange={(e) => setCls(e.target.value as GapClass)}>
              {ALL_CLASSES.map((c) => (
                <option key={c} value={c}>
                  {clsLabel(c)}
                </option>
              ))}
            </select>
            <button className="btn primary" onClick={() => batchSetClass(selectedIds, cls)}>
              {t('bb.apply')}
            </button>
          </>
        )}
        <button
          className="btn danger"
          onClick={() => batchDeleteGaps(selectedIds)}
          title="Ctrl+Z"
        >
          {t('bb.delete')}
        </button>
        <button className="btn tiny" onClick={clearSelection} title="Esc">
          {t('bb.clear')}
        </button>
      </div>
    </div>
  )
}
