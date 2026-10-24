# 界面设计规范 · Rhine Lab 纸感档案终端

> 2026-10-24 起，桌面端视觉按《莱茵生命 UI 设计系统》改造。本文只记**这个项目怎么落地**，
> 不复制规范原文（规范在 `~/.workbuddy-ai/skills/rhine-lab-ui/`）。

## 1. 设计契约（改样式前先读）

```
depth        moderate —— 换外壳 + kicker / 元信息对 / 细线 / 编号，布局不动
证据          skill 的 design-tokens.md + patterns.md（细线组织、反相墨块、编号系统）
主屏任务      用户在三秒内看清「当前在哪一块、走到第几步、下一步点什么」
不做什么      不做三维、不做启动序列、不加第二强调色、不用图标、不用圆角
```

## 2. 两层结构（为什么不是重写 styles.css）

| 层 | 文件 | 职责 |
|---|---|---|
| 布局层 | `desktop/src/styles.css` | 网格、定位、响应式、动画（3000 行，尽量别动布局） |
| 设计层 | `desktop/src/rhine.css` | 配色、字阶、细线、编号、墨块（**后加载，覆盖前者**） |

`main.tsx` 里 **`rhine.css` 必须在 `styles.css` 之后 import** —— 顺序反了整层静默失效。
改配色只改设计层；改布局只改布局层。

## 3. Token（`rhine.css` 的 `:root`）

| 用途 | 变量 | 值 |
|---|---|---|
| 页面底（暖灰纸） | `--rl-paper` | `#eae5e1` |
| 面板 / 浮层 | `--rl-panel` | `#edebe4` |
| 输入底（纸上的凹槽） | `--rl-field` | `#e7e3d9` |
| 主文字（带绿偏的近黑） | `--rl-ink` | `#080a08` |
| 次要可读文字 | `--rl-muted-text` | `#635f56` |
| 装饰灰（不要用于要读的字） | `--rl-muted` | `#77756d` |
| 主线 / 次线 | `--rl-line` / `--rl-line-soft` | `#aaa59a` / `#c9c1b2` |
| **唯一强调色**（暖杏金） | `--rl-accent` | `#9b7247` |
| 反相墨块 | `--rl-solid` / `--rl-on-solid` | `#252820` / `#f0eee5` |

旧的 `--bg/--panel/--text/--dim/--accent` **保留为别名**（值同上）。
理由：3000 行里引用了它们 300 多次，改名只会产生一次纯机械的大 diff，没有视觉收益。

## 4. 命门（这几样决定"像不像"，缺一个就退化成"米色后台"）

| 命门 | 在哪 | 实现 |
|---|---|---|
| 品牌块三行字 | 工具栏最左 | `FOREST GAP` / `Detection Archive` / `Archive OS`，15/8/8px，行高压到 1 |
| Kicker 元信息条 | 工具栏下沿 | `ARCHIVE OS ｜ ACCESS LEVEL 04 ｜ BLOCK wgr17-002 ｜ STEP 02/05` + 5 根刻度 |
| 编号系统 | 步进器 | `01`–`05`（不是对勾），完成=墨色、当前=墨块、待办=灰 |
| 一屏一个墨块 | `.sr-item.active` / `.btn.primary` | 当前步骤与主操作；其余按钮一律 outline |
| 细线分隔 | 面板 / 列表 / 菜单 | 只用 1px 线，不用背景色分区、不用卡片描边成组 |
| 短黑线 | `.rl-rule--short` | 72px 墨线，用作段落签名 |

## 5. 与规范的三处有意偏差（都不是遗漏）

1. **审计脚本报 3 个 SPA 误报**（`index.html → /src/main.tsx` 找不到、`main/nav/header/footer`
   语义标签、JS 查询的类名不在 HTML 里）。原因：这是 React 单页应用，DOM 由组件运行时生成，
   脚本按"静态 HTML + 类名钩子"的模型检查。**代码里这些都有**：
   `App.tsx` 的 `<header className="toolbar">` / `<nav className="step-rail">` /
   `<main className="body">` / `<footer className="statusbar">`。
2. **中文小字不加 1px 字距**。规范原文就是「≤12px 的**拉丁/数字**标签 1px 起；**中文小字不加字距**，
   改用 `--rl-muted` 降权」。审计按字号统一判，分不出中英文 —— 保留 warning。
3. **界面里仍有 emoji**（⚠️ ✓ ✕ ★）。规范要求"文字即装饰、不用 emoji"，但这些符号出现在
   **日志文案与状态字符串**里（部分被 e2e 断言锁定），替换成纯文字是一次独立的文案工程。
   待办：统一改成大写拉丁状态词（`RESTRICTED` / `RECORD EXPORTED`）。

## 6. 数据色（类别配色）也一起降饱和了

`src/lib/classes.ts` 的 9 个类别色从"地图库默认亮色"换成档案色调：
铁锈红 / 赭石 / 橄榄金 / 暖灰 / 深暖灰 / 石板青 / 砂 / 灰紫 / 灰绿。
**没有纯蓝**（原 `#4a90d9` 水体色违反"不用蓝"）。

⚠️ 这些颜色同时用于**地图多边形填充**与**图例色点**，改一处两处同步 ——
这也是它们能一次改完的原因（唯一来源 `CLASS_STYLES`）。

## 7. 怎么验收

```bash
cd desktop && npx tsc --noEmit            # 0 错
cd desktop && npm test                     # 810 项
node desktop/tests/e2e/verify_render.mjs   # 171 项（需要 dev server），会出 12 张截图
node ~/.workbuddy-ai/skills/rhine-lab-ui/scripts/audit-rhine-ui.mjs ./desktop
```

审计基线：**20 passed / 2 warnings / 3 errors**（3 个 error 即上面第 5 节第 1 条的 SPA 误报）。
