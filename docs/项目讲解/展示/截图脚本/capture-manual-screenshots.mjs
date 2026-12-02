/**
 * 产品手册截图脚本（dual-explain 展示模式）。界面改了重跑一次即可重拍。
 *
 * 前置（两个终端，仓库根目录）：
 *   .venv/Scripts/python.exe scripts/tile_server.py --source "drone data/WGR17-002.tif" \
 *       --gaps output/_baseline/FROZEN-BASELINE-wgr17-gaps.geojson --gaps-locked --port 8765
 *   cd desktop && npm run dev            # 或 npx vite preview（生产构建）
 *
 * 运行（仓库根目录；Node 20 需加 --experimental-websocket，Node 22+ 不需要）：
 *   node docs/项目讲解/展示/截图脚本/capture-manual-screenshots.mjs
 *
 * 输出 PNG 到 OUT（默认 tmp/manual-shots/，已被 .gitignore 忽略）；
 * 再用同目录的 embed_shots.py 压成 JPEG 并内联进产品手册。
 *
 * 只用真实数据：不带 ?mock=ready（它会伪造 /meta），所有画面都来自本机瓦片服务与正式交付结果。
 * 环境变量：APP_URL（默认 http://localhost:5173/）、CHROME_PATH、CDP_PORT、OUT、ONLY（只拍某一张，填文件名前缀）
 */
import { spawn } from 'node:child_process'
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const CHROME = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
const PORT = Number(process.env.CDP_PORT || 9481)
const APP = (process.env.APP_URL || 'http://localhost:5173/').replace(/\/?$/, '/')
const OUT = process.env.OUT || 'tmp/manual-shots'
const ONLY = process.env.ONLY || ''

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

/**
 * 场景表：file 决定在手册里的顺序；query 是浏览器预览开关（见 desktop/src/hooks/useTaskCenter.ts、
 * useWorkspaceData.ts）；ready 是"数据到齐"的判据；wheel 在截图前用滚轮放大地图；
 * url 用于交付包里的页面（先导出到 EXPORT_DIR，见 embed_shots.py 顶部说明）。
 */
const EXPORT_DIR = process.env.EXPORT_DIR || 'tmp/practice/export/wgr17-final'
const fileUrl = (name) => 'file:///' + resolve(EXPORT_DIR, name).split('\\').join('/')

const SCENES = [
  // 工作区：真实 /meta 与 /gaps；p1=sel 会预选前 3 块，用来展示批量操作栏
  { file: '01-工作区全景', query: '?p1=sel&noResume=1', w: 1440, h: 900,
    ready: `document.querySelectorAll('.maplibregl-canvas').length > 0 && /连片空地|株位空缺/.test(document.body.innerText)` },
  // 放大：在地图中央滚轮放大 6 格，看清多边形与类别颜色
  { file: '02-放大看空地', query: '?noResume=1&p1=sel', w: 1440, h: 900,
    ready: `document.querySelectorAll('.maplibregl-canvas').length > 0 && /连片空地/.test(document.body.innerText)`,
    wheel: { x: 760, y: 420, ticks: 7 } },
  { file: '03-导出交付包', query: '?p2=export&noResume=1', w: 1440, h: 900,
    ready: `/这次会生成什么/.test(document.body.innerText)` },
  { file: '04-使用帮助', query: '?help=1&noResume=1', w: 1440, h: 900,
    ready: `/五步流程/.test(document.body.innerText)` },
  // 交付包里的两个页面：由真实导出生成（先按 embed 说明导出到 EXPORT_DIR）
  { file: '05-一页汇总报告', url: () => fileUrl('01-补种勘察一页报告.html'), w: 1240, h: 1600,
    ready: `/补种/.test(document.body.innerText)` },
  { file: '06-手机外业导航', url: () => fileUrl('03-外业补种导航-手机离线版.html'), w: 390, h: 844, dpr: 2,
    ready: `document.body.innerText.length > 50` },
]

async function pageWs() {
  for (let i = 0; i < 80; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json()
      const page = list.find((t) => t.type === 'page')
      if (page?.webSocketDebuggerUrl) return page.webSocketDebuggerUrl
    } catch {
      /* Chrome 还没起来 */
    }
    await sleep(150)
  }
  throw new Error('Chrome CDP 没有就绪')
}

function client(ws) {
  let id = 0
  const pending = new Map()
  ws.addEventListener('message', (ev) => {
    const msg = JSON.parse(ev.data)
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id)
      pending.delete(msg.id)
      msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result)
    }
  })
  return (method, params = {}) =>
    new Promise((resolve, reject) => {
      const mid = ++id
      pending.set(mid, { resolve, reject })
      ws.send(JSON.stringify({ id: mid, method, params }))
    })
}

async function main() {
  mkdirSync(OUT, { recursive: true })
  const profile = mkdtempSync(join(tmpdir(), 'fgd-manual-'))
  const chrome = spawn(CHROME, [
    '--headless=new', `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--hide-scrollbars',
    '--use-angle=swiftshader', '--enable-unsafe-swiftshader', 'about:blank',
  ], { stdio: 'ignore' })
  const ws = new WebSocket(await pageWs())
  await new Promise((r) => ws.addEventListener('open', r))
  const send = client(ws)
  await send('Page.enable')
  await send('Runtime.enable')
  const evalJs = async (expression) =>
    (await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })).result.value

  let failed = 0
  for (const s of SCENES) {
    if (ONLY && !s.file.startsWith(ONLY)) continue
    await send('Emulation.setDeviceMetricsOverride', {
      width: s.w, height: s.h, deviceScaleFactor: s.dpr || 1, mobile: s.w < 768,
    })
    await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] })
    await send('Page.navigate', { url: s.url ? s.url() : APP + s.query })
    let ok = false
    for (let i = 0; i < 60 && !ok; i++) {
      await sleep(500)
      ok = !!(await evalJs(s.ready).catch(() => false))
    }
    await sleep(4000) // 等地图瓦片与列表填满
    if (s.wheel) {
      for (let i = 0; i < s.wheel.ticks; i++) {
        await send('Input.dispatchMouseEvent', { type: 'mouseWheel', x: s.wheel.x, y: s.wheel.y, deltaX: 0, deltaY: -240 })
        await sleep(350)
      }
      await sleep(5000)
    }
    const shot = await send('Page.captureScreenshot', { format: 'png' })
    const p = join(OUT, `${s.file}.png`)
    writeFileSync(p, Buffer.from(shot.data, 'base64'))
    const text = (await evalJs('document.body.innerText.slice(0, 200).replace(/\\s+/g, " ")')) || ''
    console.log(`${ok ? '✓' : '✗ 数据未就绪'}  ${p}  ·  ${text}`)
    if (!ok) failed++
  }
  chrome.kill()
  ws.close()
  try { rmSync(profile, { recursive: true, force: true }) } catch {}
  process.exitCode = failed ? 1 : 0
}

main().catch((e) => {
  console.error(e)
  process.exitCode = 1
})
