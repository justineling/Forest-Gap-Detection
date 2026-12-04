import { useEffect, useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { polygonAreaM2 } from '../lib/geometry'
import { roiParts } from '../lib/zones'
import { useI18n } from '../lib/useI18n'

interface Props {
  /** 正在画哪一种（画的时候两个「+」按钮都禁用，当前那个高亮） */
  drawing: 'roi' | 'exclude' | null
  onDraw: (kind: 'roi' | 'exclude') => void
  /** 已经有检测结果时默认折叠：复核阶段地图要留给影像 */
  defaultCollapsed: boolean
}

function fmtArea(m2: number, isEn: boolean): string {
  if (m2 >= 1000) return `${(m2 / 1e4).toFixed(2)} ha`
  return `${Math.round(m2).toLocaleString(isEn ? 'en' : 'zh-CN')} m²`
}

/**
 * 分区清单（人工分区圈选 MVP 第 1 片，2026-12-05）。
 *
 * 浮在地图左上角，列出画了的检测范围（青）和排除区（红），每行可删；底部两个按钮继续画。
 * 只在至少画了一块时出现 —— 一块都没画时，入口在「下一步」命令条（圈定范围 / 画排除区）。
 *
 * 为什么是浮层而不是塞进左侧面板：左侧面板是"结果的图层与类别"，分区是"检测的输入"，
 * 混在一起会让人以为勾掉分区能隐藏结果。浮层贴着地图，和地图上的青框 / 红框一一对应。
 */
export default function ZonePanel({ drawing, onDraw, defaultCollapsed }: Props) {
  const { locale } = useI18n()
  const isEn = locale === 'en'
  const roi = useAppStore((s) => s.roi)
  const zones = useAppStore((s) => s.zones)
  const useRoi = useAppStore((s) => s.detectParams.useRoi)
  const removeRoiPart = useAppStore((s) => s.removeRoiPart)
  const removeZone = useAppStore((s) => s.removeZone)
  /** null = 跟随默认（有结果就折叠）；用户点过之后以用户为准 */
  const [userCollapsed, setUserCollapsed] = useState<boolean | null>(null)
  useEffect(() => {
    setUserCollapsed(null)
  }, [defaultCollapsed])

  const parts = roiParts(roi)
  if (parts.length === 0 && zones.length === 0) return null
  const collapsed = userCollapsed ?? defaultCollapsed
  const total = parts.length + zones.length

  if (collapsed) {
    return (
      <button
        type="button"
        className="zone-pill"
        onClick={() => setUserCollapsed(false)}
        title={isEn ? 'Show zones' : '展开分区清单'}
      >
        <span className="zp-sw zp-detect" aria-hidden />
        <span className="zp-sw zp-exclude" aria-hidden />
        {isEn ? `Zones ${total}` : `分区 ${total}`}
      </button>
    )
  }

  const busy = drawing !== null
  return (
    <section className="zone-panel" aria-label={isEn ? 'Zones' : '分区'}>
      <header className="zp-head">
        <span className="zp-title">{isEn ? 'Zones' : '分区'}</span>
        <span className="zp-n mono">{total}</span>
        <button
          type="button"
          className="zp-min"
          onClick={() => setUserCollapsed(true)}
          title={isEn ? 'Collapse' : '收起'}
          aria-label={isEn ? 'Collapse zones' : '收起分区清单'}
        >
          ⌄
        </button>
      </header>

      <ul className="zp-list">
        {parts.map((g, i) => (
          <li key={`d${i}`} className="zp-row">
            <span className="zp-sw zp-detect" aria-hidden />
            <span className="zp-label">
              {isEn ? `Range ${i + 1}` : `检测范围 ${i + 1}`}
            </span>
            <span className="zp-area mono">{fmtArea(polygonAreaM2(g), isEn)}</span>
            <button
              type="button"
              className="zp-del"
              disabled={busy}
              onClick={() => removeRoiPart(i)}
              title={isEn ? `Delete range ${i + 1}` : `删除检测范围 ${i + 1}`}
              aria-label={isEn ? `Delete range ${i + 1}` : `删除检测范围 ${i + 1}`}
            >
              ×
            </button>
          </li>
        ))}
        {zones.map((z) => (
          <li key={z.id} className="zp-row">
            <span className="zp-sw zp-exclude" aria-hidden />
            <span className="zp-label">
              {isEn ? `Exclusion ${z.id}` : `排除区 ${z.id}`}
            </span>
            <span className="zp-area mono">{fmtArea(polygonAreaM2(z.geometry), isEn)}</span>
            <button
              type="button"
              className="zp-del"
              disabled={busy}
              onClick={() => removeZone(z.id)}
              title={isEn ? `Delete exclusion ${z.id}` : `删除排除区 ${z.id}`}
              aria-label={isEn ? `Delete exclusion ${z.id}` : `删除排除区 ${z.id}`}
            >
              ×
            </button>
          </li>
        ))}
      </ul>

      <div className="zp-actions">
        <button
          type="button"
          className={`btn tiny${drawing === 'roi' ? ' active' : ''}`}
          disabled={busy}
          onClick={() => onDraw('roi')}
        >
          + {isEn ? 'Range' : '检测范围'}
        </button>
        <button
          type="button"
          className={`btn tiny zp-add-exclude${drawing === 'exclude' ? ' active' : ''}`}
          disabled={busy}
          onClick={() => onDraw('exclude')}
        >
          + {isEn ? 'Exclusion' : '排除区'}
        </button>
      </div>

      <p className="zp-note">
        {parts.length > 0 && useRoi
          ? isEn
            ? 'Only the cyan ranges are analyzed. '
            : '只检测青框内。'
          : isEn
            ? 'The full image is analyzed. '
            : '整幅检测。'}
        {zones.length > 0 &&
          (isEn
            ? 'Gaps inside red areas become “not for planting”.'
            : '红框内的空地改判为非种植区，不计入补种。')}
        {parts.length > 0 && !useRoi && (
          <span className="zp-warn">
            {isEn
              ? ' “Detect ROI only” is off in settings — ranges are ignored this run.'
              : '（检测参数里关了「只跑圈选范围」，本次不按青框裁剪）'}
          </span>
        )}
      </p>
    </section>
  )
}
