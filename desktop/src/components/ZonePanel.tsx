import { useEffect, useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { polygonAreaM2 } from '../lib/geometry'
import {
  AGE_ZONE_META,
  EXCLUDE_MODES,
  EXCLUDE_ZONE_META,
  ZONE_AGE_VALUES,
  roiParts,
} from '../lib/zones'
import { useI18n } from '../lib/useI18n'
import type { ExcludeMode, ZoneAge } from '../types'

interface Props {
  /** 正在画哪一种（画的时候按钮禁用，当前那个高亮） */
  drawing: 'roi' | 'exclude' | 'age' | null
  onDraw: (kind: 'roi' | 'exclude' | 'age') => void
  /** 导入 GPS 小苗 KML / GeoJSON（Slice B3） */
  onImportSeedlings?: () => void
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
export default function ZonePanel({ drawing, onDraw, onImportSeedlings, defaultCollapsed }: Props) {
  const { locale } = useI18n()
  const isEn = locale === 'en'
  const roi = useAppStore((s) => s.roi)
  const zones = useAppStore((s) => s.zones)
  const seedlings = useAppStore((s) => s.seedlings)
  const useRoi = useAppStore((s) => s.detectParams.useRoi)
  const removeRoiPart = useAppStore((s) => s.removeRoiPart)
  const removeZone = useAppStore((s) => s.removeZone)
  const clearSeedlings = useAppStore((s) => s.clearSeedlings)
  const updateZoneAge = useAppStore((s) => s.updateZoneAge)
  const updateZoneExcludeAs = useAppStore((s) => s.updateZoneExcludeAs)
  /** null = 跟随默认（有结果就折叠）；用户点过之后以用户为准 */
  const [userCollapsed, setUserCollapsed] = useState<boolean | null>(null)
  useEffect(() => {
    setUserCollapsed(null)
  }, [defaultCollapsed])

  const parts = roiParts(roi)
  const hasSeedlings = seedlings !== null && seedlings.inBlockCount > 0
  if (parts.length === 0 && zones.length === 0 && !hasSeedlings) return null
  const collapsed = userCollapsed ?? defaultCollapsed
  const total = parts.length + zones.length + (hasSeedlings ? 1 : 0)

  const hasPlainExcl = zones.some((z) => z.kind === 'exclude' && !z.as)
  const hasRoadExcl = zones.some((z) => z.kind === 'exclude' && z.as === 'road')
  const hasWaterExcl = zones.some((z) => z.kind === 'exclude' && z.as === 'water')
  const hasExcl = hasPlainExcl || hasRoadExcl || hasWaterExcl
  const hasAge = zones.some((z) => z.kind === 'age')

  if (collapsed) {
    return (
      <button
        type="button"
        className="zone-pill"
        onClick={() => setUserCollapsed(false)}
        title={isEn ? 'Show zones' : '展开分区清单'}
      >
        {parts.length > 0 && <span className="zp-sw zp-detect" aria-hidden />}
        {hasPlainExcl && <span className="zp-sw zp-exclude" aria-hidden />}
        {hasRoadExcl && <span className="zp-sw zp-exclude-road" aria-hidden />}
        {hasWaterExcl && <span className="zp-sw zp-exclude-water" aria-hidden />}
        {hasAge && <span className="zp-sw zp-age-mature" aria-hidden />}
        {hasSeedlings && <span className="zp-sw zp-seedling" aria-hidden />}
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
        {zones.map((z) => {
          if (z.kind === 'age') {
            const age: ZoneAge = z.age ?? 'mature'
            return (
              <li key={z.id} className="zp-row">
                <span className={`zp-sw zp-age-${age}`} aria-hidden />
                <select
                  className="zp-age-sel"
                  value={age}
                  disabled={busy}
                  aria-label={isEn ? `Tree size for ${z.id}` : `修改分区 ${z.id} 的树大小`}
                  title={isEn ? AGE_ZONE_META[age].descEn : AGE_ZONE_META[age].desc}
                  onChange={(e) => updateZoneAge(z.id, e.target.value as ZoneAge)}
                >
                  {ZONE_AGE_VALUES.map((a) => (
                    <option key={a} value={a}>
                      {isEn ? `${AGE_ZONE_META[a].shortEn} ${z.id}` : `${AGE_ZONE_META[a].short} ${z.id}`}
                    </option>
                  ))}
                </select>
                <span className="zp-area mono">{fmtArea(polygonAreaM2(z.geometry), isEn)}</span>
                <button
                  type="button"
                  className="zp-del"
                  disabled={busy}
                  onClick={() => removeZone(z.id)}
                  title={isEn ? `Delete tree-size zone ${z.id}` : `删除树龄分区 ${z.id}`}
                  aria-label={isEn ? `Delete tree-size zone ${z.id}` : `删除树龄分区 ${z.id}`}
                >
                  ×
                </button>
              </li>
            )
          }
          const mode: ExcludeMode = z.as ?? 'undeveloped'
          const swCls = mode === 'undeveloped' ? 'zp-exclude' : `zp-exclude-${mode}`
          return (
            <li key={z.id} className="zp-row">
              <span className={`zp-sw ${swCls}`} aria-hidden />
              <select
                className="zp-age-sel"
                value={mode}
                disabled={busy}
                aria-label={isEn ? `Exclusion type for ${z.id}` : `修改排除区 ${z.id} 的类型`}
                title={isEn ? EXCLUDE_ZONE_META[mode].descEn : EXCLUDE_ZONE_META[mode].desc}
                onChange={(e) => updateZoneExcludeAs(z.id, e.target.value as ExcludeMode)}
              >
                {EXCLUDE_MODES.map((mKey) => (
                  <option key={mKey} value={mKey}>
                    {isEn
                      ? `${EXCLUDE_ZONE_META[mKey].shortEn} ${z.id}`
                      : `${EXCLUDE_ZONE_META[mKey].short} ${z.id}`}
                  </option>
                ))}
              </select>
              <span className="zp-area mono">{fmtArea(polygonAreaM2(z.geometry), isEn)}</span>
              <button
                type="button"
                className="zp-del"
                disabled={busy}
                onClick={() => removeZone(z.id)}
                title={isEn ? `Delete exclusion ${z.id}` : `删除${EXCLUDE_ZONE_META[mode].short} ${z.id}`}
                aria-label={isEn ? `Delete exclusion ${z.id}` : `删除${EXCLUDE_ZONE_META[mode].short} ${z.id}`}
              >
                ×
              </button>
            </li>
          )
        })}
        {hasSeedlings && seedlings && (
          <li
            key="seedlings-kml"
            className="zp-row"
            title={
              isEn
                ? `${seedlings.filename}: ${seedlings.inBlockCount} in block (${seedlings.outsideBlockCount} outside skipped)`
                : `${seedlings.filename}：全文件 ${seedlings.totalInFile} 点，自动筛出本区块 ${seedlings.inBlockCount} 株（已忽略他区 ${seedlings.outsideBlockCount} 个）`
            }
          >
            <span className="zp-sw zp-seedling" aria-hidden />
            <span className="zp-label">{isEn ? 'Seedlings GPS' : '小苗 GPS'}</span>
            <span className="zp-area mono">
              {seedlings.inBlockCount.toLocaleString(isEn ? 'en' : 'zh-CN')} {isEn ? 'pts' : '株'}
            </span>
            <button
              type="button"
              className="zp-del"
              disabled={busy}
              onClick={() => clearSeedlings()}
              title={isEn ? 'Clear imported seedlings' : '清除已导入的小苗 GPS 点位'}
              aria-label={isEn ? 'Clear imported seedlings' : '清除已导入的小苗 GPS 点位'}
            >
              ×
            </button>
          </li>
        )}
      </ul>

      <div className="zp-actions">
        <button
          type="button"
          className={`btn tiny${drawing === 'roi' ? ' active' : ''}`}
          disabled={busy}
          onClick={() => onDraw('roi')}
        >
          + {isEn ? 'Range' : '范围'}
        </button>
        <button
          type="button"
          className={`btn tiny zp-add-exclude${drawing === 'exclude' ? ' active' : ''}`}
          disabled={busy}
          onClick={() => onDraw('exclude')}
        >
          + {isEn ? 'Exclude' : '排除'}
        </button>
        <button
          type="button"
          className={`btn tiny zp-add-age${drawing === 'age' ? ' active' : ''}`}
          disabled={busy}
          onClick={() => onDraw('age')}
          title={
            isEn
              ? 'Mark tall palms / cleared land, medium palms, or young seedlings'
              : '告诉程序这片地是大树/刚清完的空地、中等树还是新种小苗'
          }
        >
          + {isEn ? 'Tree Size' : '标树大小'}
        </button>
        {onImportSeedlings && (
          <button
            type="button"
            className="btn tiny"
            disabled={busy}
            onClick={onImportSeedlings}
            title={
              isEn
                ? 'Import handheld GPS seedling KML/GeoJSON (auto-filtered to current block)'
                : '导入手持 GPS 小苗 KML/GeoJSON（整园多区块文件会自动筛出当前区块点位）'
            }
          >
            + {isEn ? 'Seedlings' : '小苗 GPS'}
          </button>
        )}
      </div>

      <p className="zp-note">
        {parts.length > 0 && useRoi
          ? isEn
            ? 'Cyan = detect inside only. '
            : '青框 = 只测框内。'
          : isEn
            ? 'Full image analyzed. '
            : '整幅检测。'}
        {hasExcl &&
          (isEn
            ? 'Red/Gray/Blue = skip / road / water (splits gaps, 0 points). '
            : '红/灰/蓝框 = 不种 / 道路 / 水体（直接切开空地、不排点）。')}
        {hasAge &&
          (isEn
            ? 'Yellow/Purple/Green = recognize trees by your marked size (auto elsewhere).'
            : '黄/紫/绿框 = 按你标的树大小认树（未圈处自动判断）。')}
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
