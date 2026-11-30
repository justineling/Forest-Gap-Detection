import { useEffect, useRef, useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { useI18n } from '../lib/useI18n'

interface Props {
  gapCount: number
  hasImage: boolean
  onChangeData: () => void
  onReloadGaps: () => void
  onOpenSettings: () => void
  /** 生成高度图 / 林地边界（换园区必做） */
  onBuildDerived: () => void
  onAddGap: () => void
  onBoxSelect: () => void
  onEstimate: () => void
  onOpenLog: () => void
  onExportDiag?: () => void
}

/**
 * 菜单项的数据结构。
 *
 * 为什么不是"每一项直接写一段 JSX"：分成三组之后，每组都是
 * 「小标题 + 若干项」，用数据描述才能保证每一组的渲染长得一样
 * （间距、说明文字的灰度、禁用态），不会写着写着就走形。
 */
interface MenuItem {
  /** 主文案：一句话说清"点了会发生什么" */
  label: string
  /** 一行灰色说明：给非技术用户的补充，解释"什么时候该用" */
  desc: string
  /** 点击后的动作 */
  onSelect: () => void
  /** 前置条件不满足时置灰（例如没有影像就不能重新载入结果） */
  disabled?: boolean
}

/**
 * 「⋯ 更多」菜单 —— 低频操作的收容所。
 *
 * 判定标准：**一件事多久做一次？**
 *   · 每次交付都做 → 留在主流程（选影像 / 检测 / 复核 / 导出）
 *   · 换园区、调参数、补画一块 → 一周几次 → 收进这里
 *   · 看快捷键、看日志 → 几乎不做 → 收进这里
 *
 * 这样 header 上不会再有"⚙"这种只有老用户才知道是干嘛的图标。
 * 注意：菜单里**不重复**主流程已有的动作（开始检测、导出），
 * 否则又变成"两个地方都能点、行为还可能不一样"。
 *
 * ## 为什么分三组并给每一项加一行说明
 *
 * 原来是一个 8 项的平铺列表，每项只有半句话（"检测参数""手动补画"），
 * 只有做过这个项目的人看得懂。第一次用的用户面对的是 8 个陌生名词，
 * 只能一个个点进去试 —— 试错成本比多读一行字高得多。
 *
 * 所以按**用户的心智**分组（我是在换数据？还是在调工具？还是在排障？），
 * 每项下面补一句"这东西什么时候用"。分组标题也顺带解决了一个问题：
 * 8 项平铺时，用户会以为它们是一个层级的并列选项，实际上不是。
 */
export default function MoreMenu({
  gapCount,
  hasImage,
  onChangeData,
  onReloadGaps,
  onOpenSettings,
  onBuildDerived,
  onAddGap,
  onBoxSelect,
  onEstimate,
  onOpenLog,
  onExportDiag,
}: Props) {
  // 浏览器模式下 `?more=1` 直接展开（截图 / 回归用，不进打包逻辑）
  const [open, setOpen] = useState(
    () => !('__TAURI_INTERNALS__' in window) && new URLSearchParams(location.search).has('more'),
  )
  const boxRef = useRef<HTMLDivElement>(null)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const setAreaUnit = useAppStore((s) => s.setAreaUnit)
  const setLocale = useAppStore((s) => s.setLocale)
  const { locale, t } = useI18n()

  // 点外面 / 按 Esc 关闭。⚠️ 必须用 capture 之外的普通监听，
  // 且要在菜单内部的点击里 stopPropagation，否则点菜单项会立刻被关掉。
  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  /** 点完就关 —— 菜单是"一次性"的，停留只会让界面变乱 */
  const run = (fn: () => void) => () => {
    setOpen(false)
    fn()
  }

  /**
   * 三组菜单项。顺序 = 用户的使用顺序：
   * 先换数据 → 再调工具 → 出问题才来排障。
   *
   * `extra` 用来挂"不是按钮"的东西（快捷键折叠表）：它和按钮同组，
   * 但不需要 hover / disabled 那套样式，所以不走 MenuItem。
   */
  const groups: { title: string; items: MenuItem[]; extra?: JSX.Element }[] = [
    {
      title: t('mm.groupData'),
      items: [
        {
          label: t('mm.changeData'),
          desc: t('mm.changeDataDesc'),
          onSelect: run(onChangeData),
        },
        {
          label: t('mm.reloadGaps'),
          desc: t('mm.reloadGapsDesc'),
          onSelect: run(onReloadGaps),
          disabled: !hasImage,
        },
      ],
    },
    {
      title: t('mm.groupTools'),
      items: [
        {
          label: t('mm.settings'),
          desc: t('mm.settingsDesc'),
          onSelect: run(onOpenSettings),
        },
        {
          label: t('mm.buildDerived'),
          desc: t('mm.buildDerivedDesc'),
          onSelect: run(onBuildDerived),
        },
        {
          label: t('mm.addGap'),
          desc: t('mm.addGapDesc'),
          onSelect: run(onAddGap),
          disabled: gapCount === 0,
        },
        {
          label: t('mm.boxSelect'),
          desc: t('mm.boxSelectDesc'),
          onSelect: run(onBoxSelect),
          disabled: gapCount === 0,
        },
        {
          label: t('mm.estimate'),
          desc: t('mm.estimateDesc'),
          onSelect: run(onEstimate),
          disabled: gapCount === 0,
        },
      ],
    },
    {
      title: t('mm.groupHelp'),
      items: [
        {
          label: t('mm.openLog'),
          desc: t('mm.openLogDesc'),
          onSelect: run(onOpenLog),
        },
        ...(onExportDiag
          ? [
              {
                label: t('mm.diagBundle'),
                desc: t('mm.diagBundleDesc'),
                onSelect: run(onExportDiag),
              },
            ]
          : []),
      ],
      extra: (
        <details className="mm-help">
          <summary>{t('mm.shortcuts')}</summary>
          <dl>
            <dt>
              <kbd>Ctrl</kbd>+<kbd>Z</kbd>
            </dt>
            <dd>撤销（批量操作算一步）</dd>
            <dt>
              <kbd>Ctrl</kbd>+<kbd>Y</kbd>
            </dt>
            <dd>重做</dd>
            <dt>
              <kbd>Delete</kbd>
            </dt>
            <dd>删除选中</dd>
            <dt>
              <kbd>Shift</kbd>+点
            </dt>
            <dd>加选 / 减选</dd>
            <dt>
              <kbd>Esc</kbd>
            </dt>
            <dd>退出当前工具</dd>
          </dl>
        </details>
      ),
    },
  ]

  return (
    <div className="more-wrap" ref={boxRef}>
      <button
        type="button"
        className={open ? 'btn icon active' : 'btn icon'}
        onClick={() => setOpen((v) => !v)}
        title="更多操作"
        aria-haspopup="menu"
        aria-expanded={open}
      >
        ⋯
      </button>

      {open && (
        <div className="more-menu" role="menu">
          <div className="mm-prefs" aria-label={locale === 'en' ? 'Display preferences' : '显示偏好'}>
            <div className="mm-pref-item">
              <span className="mm-pref-label">{locale === 'en' ? 'Area' : '面积单位'}</span>
              <div className="mm-pref-seg" role="group" aria-label={t('tb.unitTitle')}>
                <button
                  type="button"
                  className={areaUnit === 'ha' ? 'mm-pref-btn active' : 'mm-pref-btn'}
                  onClick={() => setAreaUnit('ha')}
                >
                  ha
                </button>
                <button
                  type="button"
                  className={areaUnit === 'm2' ? 'mm-pref-btn active' : 'mm-pref-btn'}
                  onClick={() => setAreaUnit('m2')}
                >
                  m²
                </button>
              </div>
            </div>
            <div className="mm-pref-item">
              <span className="mm-pref-label">{locale === 'en' ? 'Lang' : '界面语言'}</span>
              <div className="mm-pref-seg" role="group" aria-label={t('tb.langTitle')}>
                <button
                  type="button"
                  className={locale === 'zh' ? 'mm-pref-btn active' : 'mm-pref-btn'}
                  onClick={() => setLocale('zh')}
                >
                  中文
                </button>
                <button
                  type="button"
                  className={locale === 'en' ? 'mm-pref-btn active' : 'mm-pref-btn'}
                  onClick={() => setLocale('en')}
                >
                  EN
                </button>
              </div>
            </div>
          </div>

          {groups.map((g) => (
            <div className="more-group" key={g.title} role="group" aria-label={g.title}>
              <div className="more-group-title">{g.title}</div>
              {g.items.map((it) => (
                <button
                  key={it.label}
                  role="menuitem"
                  disabled={it.disabled}
                  onClick={it.onSelect}
                >
                  <span className="more-item-label">{it.label}</span>
                  <span className="more-item-desc">{it.desc}</span>
                </button>
              ))}
              {g.extra}
            </div>
          ))}

          <div className="mm-note">
            排障用日志：<code>%LOCALAPPDATA%\fgd\logs\app.log</code>
          </div>
        </div>
      )}
    </div>
  )
}
