import { useCallback, useEffect, useRef, useState, type CSSProperties } from 'react'
import {
  LEFT_LIMIT,
  LAYOUT_DEFAULT,
  RIGHT_LIMIT,
  STATUS_LIMIT,
  clampLayoutWidths,
  clampSize,
  maxLeftW,
  maxRightW,
} from '../lib/layout'

type LayoutSize = { leftW: number; rightW: number; statusH: number }

/**
 * 面板拖拽尺寸、响应式折叠与状态栏日志展开状态。
 *
 * 刻意只放 React state（不持久化），每次重新打开应用恢复默认布局。
 */
export function usePanelResize() {
  const [leftW, setLeftW] = useState<number>(LAYOUT_DEFAULT.leftW)
  const [rightW, setRightW] = useState<number>(LAYOUT_DEFAULT.rightW)
  const [statusH, setStatusH] = useState<number>(LAYOUT_DEFAULT.statusH)
  const [viewportW, setViewportW] = useState<number>(() =>
    typeof window === 'undefined' ? 1440 : window.innerWidth,
  )
  const [panelOverride, setPanelOverride] = useState<{ left?: boolean; right?: boolean }>({})
  const [logOpen, setLogOpen] = useState(false)

  const autoLeftOpen = viewportW >= 1180
  const autoRightOpen = viewportW >= 980
  useEffect(() => {
    setPanelOverride({})
  }, [autoLeftOpen, autoRightOpen])

  const leftOpen = panelOverride.left ?? autoLeftOpen
  const rightOpen = panelOverride.right ?? autoRightOpen
  const toggleLeft = useCallback(() => setPanelOverride((o) => ({ ...o, left: !leftOpen })), [leftOpen])
  const toggleRight = useCallback(
    () => setPanelOverride((o) => ({ ...o, right: !rightOpen })),
    [rightOpen],
  )

  const sizeBase = useRef<LayoutSize>({
    leftW: LAYOUT_DEFAULT.leftW,
    rightW: LAYOUT_DEFAULT.rightW,
    statusH: LAYOUT_DEFAULT.statusH,
  })
  const sizeNow = useRef<LayoutSize>({
    leftW: LAYOUT_DEFAULT.leftW,
    rightW: LAYOUT_DEFAULT.rightW,
    statusH: LAYOUT_DEFAULT.statusH,
  })
  useEffect(() => {
    sizeNow.current = { leftW, rightW, statusH }
  })

  const onDragLeft = useCallback((delta: number) => {
    const limit = maxLeftW(sizeNow.current.rightW, window.innerWidth)
    setLeftW(clampSize(sizeBase.current.leftW + delta, LEFT_LIMIT.min, limit))
  }, [])
  const onDragRight = useCallback((delta: number) => {
    const limit = maxRightW(sizeNow.current.leftW, window.innerWidth)
    setRightW(clampSize(sizeBase.current.rightW - delta, RIGHT_LIMIT.min, limit))
  }, [])
  const onDragStatus = useCallback((delta: number) => {
    setLogOpen(true)
    setStatusH(clampSize(sizeBase.current.statusH - delta, STATUS_LIMIT.min, STATUS_LIMIT.max))
  }, [])

  const onEndLeft = useCallback(() => {
    sizeBase.current.leftW = sizeNow.current.leftW
  }, [])
  const onEndRight = useCallback(() => {
    sizeBase.current.rightW = sizeNow.current.rightW
  }, [])
  const onEndStatus = useCallback(() => {
    sizeBase.current.statusH = sizeNow.current.statusH
  }, [])

  useEffect(() => {
    const onResize = (): void => {
      setViewportW(window.innerWidth)
      const r = clampLayoutWidths(sizeNow.current.leftW, sizeNow.current.rightW, window.innerWidth)
      setLeftW(r.left)
      setRightW(r.right)
      sizeBase.current.leftW = r.left
      sizeBase.current.rightW = r.right
    }
    window.addEventListener('resize', onResize)
    onResize()
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const layoutVars: CSSProperties &
    Record<'--left-w' | '--right-w' | '--status-h', string> = {
    '--left-w': `${leftW}px`,
    '--right-w': `${rightW}px`,
    '--status-h': `${statusH}px`,
  }

  return {
    leftOpen,
    rightOpen,
    toggleLeft,
    toggleRight,
    logOpen,
    setLogOpen,
    onDragLeft,
    onDragRight,
    onDragStatus,
    onEndLeft,
    onEndRight,
    onEndStatus,
    layoutVars,
  }
}
