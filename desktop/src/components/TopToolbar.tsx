import { useState } from 'react'
import { useAppStore } from '../store/useAppStore'
import { probeBackend } from '../api/backend'
import StepRail from './StepRail'
import MoreMenu from './MoreMenu'
import PlantingRulesMenu from './PlantingRulesMenu'
import BlockSwitcher from './BlockSwitcher'
import HelpDialog from './HelpDialog'
import { getHelpDoc } from '../lib/helpContent'
import { useI18n } from '../lib/useI18n'
import type { StepKey, WorkflowInput } from '../lib/workflow'

interface Props {
  workflow: WorkflowInput
  onJumpStep: (key: StepKey) => void
  onChangeData: () => void
  onReloadGaps: () => void
  onOpenSettings: () => void
  onBuildDerived: () => void
  onAddGap: () => void
  onBoxSelect: () => void
  onEstimate: () => void
  onOpenLog: () => void
  onExportDiag?: () => void
  /** 当前区块名（多区块切换用；null = 还没跑过检测） */
  blockJob?: string | null
  /** 切到另一个区块 */
  onSwitchBlock?: (job: string) => void
  /** 正在切换（禁用下拉，避免连点触发两次重启） */
  blockBusy?: boolean
  /** 返回任务中心（Home Page） */
  onGoHome?: () => void
  /** 顶栏「补种口径」全局规则弹层是否打开（受控，便于左栏提示条/导出窗一键打开） */
  rulesOpen?: boolean
  onRulesOpenChange?: (open: boolean) => void
}

/**
 * 顶部工具栏（简化版）。
 *
 * ## 改了什么
 *
 * 原来是 **14 个平铺按钮**：影像状态 / 载入结果 / 数据 / 撤销 / 重做 /
 * 圈选 / 导入范围 / 清除 / 框选 / 开始检测 / 参数 / 新增空地 / 估算 / 导出。
 * 每个单独看都合理，堆在一起就是"我不知道先点哪个"——用户会怀疑软件不成熟。
 *
 * 现在只剩三块：
 *
 *   ① 品牌（一行，缩到最小）
 *   ② **五步流程条** —— 唯一告诉用户"我在哪、还剩几步"的东西
 *   ③ 四个图标：影像状态灯 / 撤销 / 重做 / 更多
 *
 * 高频动作（选影像、检测、复核、导出）全部搬到「下一步」卡片里，
 * 低频动作（换数据、参数、补画、估算、日志）收进「⋯ 更多」。
 *
 * ## 为什么撤销/重做留在这里
 *
 * 它是**随时可能用到**的（改错一块就想撤），不是流程的一步。
 * 藏进菜单会让用户不敢下手改 —— 这是 P1 花大力气做的功能，不能藏。
 */
export default function TopToolbar({
  workflow,
  onJumpStep,
  onChangeData,
  onReloadGaps,
  onOpenSettings,
  onBuildDerived,
  onAddGap,
  onBoxSelect,
  onEstimate,
  onOpenLog,
  onExportDiag,
  blockJob,
  onSwitchBlock,
  blockBusy,
  onGoHome,
  rulesOpen,
  onRulesOpenChange,
}: Props) {
  const [help, setHelp] = useState(false)
  const [localRulesOpen, setLocalRulesOpen] = useState(false)
  const isRulesOpen = rulesOpen ?? localRulesOpen
  const setRulesOpen = onRulesOpenChange ?? setLocalRulesOpen
  const backendOnline = useAppStore((s) => s.backendOnline)
  const setBackend = useAppStore((s) => s.setBackend)
  /**
   * 绿点必须同时满足两件事：服务在线 **且** 瓦片真的画出来了。
   * 只看 `backendOnline` 会在"影像读不出来"时继续亮绿灯 —— 那是最坏的一种谎报
   * （用户以为有图，实际对着黑屏判空地）。
   */
  const tilesState = useAppStore((s) => s.tilesState)
  const setTilesState = useAppStore((s) => s.setTilesState)
  const tilesFailed = tilesState === 'failed'
  const healthy = backendOnline && !tilesFailed
  const pushLog = useAppStore((s) => s.pushLog)
  const past = useAppStore((s) => s.past)
  const future = useAppStore((s) => s.future)
  const undo = useAppStore((s) => s.undo)
  const redo = useAppStore((s) => s.redo)
  const peepBase = useAppStore((s) => s.peepBase)
  const togglePeepBase = useAppStore((s) => s.togglePeepBase)
  const outlineOnly = useAppStore((s) => s.outlineOnly)
  const toggleOutlineOnly = useAppStore((s) => s.toggleOutlineOnly)
  const areaUnit = useAppStore((s) => s.areaUnit)
  const toggleAreaUnit = useAppStore((s) => s.toggleAreaUnit)
  const { locale, toggleLocale, t } = useI18n()

  const reconnect = async () => {
    pushLog('正在探测影像服务…')
    const st = await probeBackend()
    setBackend(st)
    // 探测只证明 /meta 应答；瓦片是否真能读出来由 MapCanvas 的 map 事件判定。
    // 这里把上一轮的结论清掉，避免"换了影像、绿灯还是上一张图的"。
    setTilesState('unknown')
    pushLog(
      st.online
        ? `影像服务已就绪：${st.meta?.source ?? ''}`
        : '影像服务还没连上。请点「⋯ 更多 → 更换影像或结果文件」重新选择；已选过则稍等几秒（首次要建索引）。',
    )
  }

  return (
    <header className="toolbar">
      {/* 返回任务中心（Home Page）：一键回到多任务列表与批量运行视图 */}
      {onGoHome && (
        <button
          type="button"
          className="btn tiny tb-home-btn"
          onClick={onGoHome}
          title={locale === 'en' ? 'Back to Task Center (manage & batch-detect multiple images)' : '返回任务中心（管理全部任务 / 批量检测）'}
        >
          ← {locale === 'en' ? 'Tasks' : '任务中心'}
        </button>
      )}

      {/* 品牌块：压缩体大写 + 一行微标签，左侧一道青色信号条（外壳的"系统在跑"标记）。
          这套体系里**不放 logo、不放图标** —— 字本身就是标识。 */}
      <div className="tb-brand" title="Forest Gap Detection · 油棕园空地智能检测">
        <b>Forest Gap</b>
        <span className="tb-brand-sub">Detection System</span>
      </div>

      <StepRail input={workflow} onJump={onJumpStep} />

      <div className="tb-right">
        {/* 区块切换：多区块下唯一能回答"我跑过哪几块、现在在哪块"的东西。
            放在状态灯左边 —— 它属于"我现在看的是什么数据"，与状态灯同一类。 */}
        {onSwitchBlock && (
          <BlockSwitcher
            current={blockJob ?? null}
            onSwitch={onSwitchBlock}
            busy={blockBusy}
          />
        )}

        <button
          type="button"
          className="btn icon"
          onClick={reconnect}
          title={
            !backendOnline
              ? '影像未连接 —— 点此重试；仍未连上请用「⋯ 更多 → 更换影像」'
              : tilesFailed
                ? '服务在线，但影像瓦片读不出来 —— 点此重试；仍失败请用「⋯ 更多 → 更换影像」重新指一下'
                : '影像服务已就绪，点此重新检测连接'
          }
          aria-label={healthy ? '影像已就绪' : tilesFailed ? '影像读不出来' : '影像未连接'}
        >
          <span className={healthy ? 'dot ok' : 'dot bad'} />
        </button>

        <button
          type="button"
          className={peepBase ? 'btn tiny active' : 'btn tiny'}
          onClick={togglePeepBase}
          title={t('tb.peepBaseTitle')}
          aria-pressed={peepBase}
        >
          {t('tb.peepBase')}
        </button>

        <button
          type="button"
          className={outlineOnly ? 'btn tiny active' : 'btn tiny'}
          onClick={toggleOutlineOnly}
          title={t('tb.outlineOnlyTitle')}
          aria-pressed={outlineOnly}
        >
          {t('tb.outlineOnly')}
        </button>

        <PlantingRulesMenu open={isRulesOpen} onOpenChange={setRulesOpen} />

        <button
          type="button"
          className="btn tiny mono"
          onClick={toggleAreaUnit}
          title={t('tb.unitTitle')}
          aria-label={t('tb.unitTitle')}
        >
          {areaUnit === 'ha' ? 'ha' : 'm²'}
        </button>

        <button
          type="button"
          className="btn tiny mono"
          onClick={toggleLocale}
          title={t('tb.langTitle')}
          aria-label={t('tb.langTitle')}
        >
          {locale === 'zh' ? 'EN' : '中文'}
        </button>

        {/* 悬停直接说出**这一下撤的是什么**（缺陷台账 P2-3：只看到「↶ 3」不敢按）。
            名字取自撤销栈顶 —— 与日志里「↶ 撤销：…」是同一个字符串。 */}
        <button
          type="button"
          className="btn icon"
          onClick={undo}
          disabled={past.length === 0}
          title={
            past.length === 0
              ? '撤销（Ctrl+Z）—— 还没有可撤销的修改'
              : `撤销「${past[past.length - 1].label}」（Ctrl+Z）—— 共可撤 ${past.length} 步，批量操作算一步`
          }
        >
          ↶<span className="icon-n">{past.length || ''}</span>
        </button>
        <button
          type="button"
          className="btn icon"
          onClick={redo}
          disabled={future.length === 0}
          title={
            future.length === 0
              ? '重做（Ctrl+Y / Ctrl+Shift+Z）—— 没有可重做的步骤'
              : `重做「${future[0].label}」（Ctrl+Y / Ctrl+Shift+Z）—— 共可重做 ${future.length} 步`
          }
        >
          ↷<span className="icon-n">{future.length || ''}</span>
        </button>

        <button
          type="button"
          className="btn icon"
          onClick={() => setHelp(true)}
          title="这个软件怎么用？（五步流程 / 图标含义 / 快捷键）"
          aria-label="使用说明"
        >
          ?
        </button>

        <MoreMenu
          gapCount={workflow.gapCount}
          hasImage={workflow.hasImage}
          onChangeData={onChangeData}
          onReloadGaps={onReloadGaps}
          onOpenSettings={onOpenSettings}
          onBuildDerived={onBuildDerived}
          onAddGap={onAddGap}
          onBoxSelect={onBoxSelect}
          onEstimate={onEstimate}
          onOpenLog={onOpenLog}
          onExportDiag={onExportDiag}
        />
      </div>

      {help && <HelpDialog doc={getHelpDoc('header', locale)} onClose={() => setHelp(false)} />}
    </header>
  )
}
