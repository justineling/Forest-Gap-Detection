"""外业离线导航与补种验收单文件 Web App 生成器（内业 + 外业闭环）。

把交付包中的补种放样点位与空地轮廓打包成一个 **零外部依赖、纯离线、单文件 HTML**：
  - 工人通过微信 / 数据线传到手机浏览器即可离线打开（无需安装 App / 无需林区网络）；
  - 实时手机 GPS 定位 + 指南针方位/距离引导 + 最近未补种坑位自动排序；
  - 交互式离线矢量点位地图（Canvas 渲染空地轮廓 + 点位状态 + 实时定位脉冲与引导虚线）；
  - 到点拍照打卡（前端自动压缩为 ~40KB JPEG 缩略图）+ 实测 GPS 偏差记录 + 状态（已补种 / 不可种 / 跳过）；
  - 打卡进度与压缩照片实时写入浏览器 IndexedDB（突破 localStorage ~5 MB 上限，自动迁移旧版记录并兼容回退），
    支持一键导出 `field-checkin-*.json`（schema: `fgd_field_checkin_v1`）回传桌面端验收归档，
    并直接作为下一期复飞「补种成活率」统计的精准基准。

用法：
  python scripts/field_companion.py --selftest
"""

from __future__ import annotations

import argparse
import html
import json
import sys
import tempfile
import time
from pathlib import Path


SCHEMA_VERSION = "fgd_field_checkin_v1"


def _simplify_ring(ring: list, max_pts: int = 24) -> list[list[float]]:
    """轻量抽稀多边形外环顶点，保证离线手机 HTML 体积精简、渲染流畅。"""
    if not ring or len(ring) < 3:
        return []
    n = len(ring)
    if n <= max_pts:
        return [[round(float(p[0]), 6), round(float(p[1]), 6)] for p in ring]
    step = max(1, n // max_pts)
    sampled = ring[::step]
    if sampled[-1] != ring[-1]:
        sampled.append(ring[-1])
    return [[round(float(p[0]), 6), round(float(p[1]), 6)] for p in sampled]


def _compact_payload(payload: dict) -> dict:
    """规范化并压缩嵌入离线 HTML 的点位与空地轮廓数据包。"""
    lang = "en" if str(payload.get("lang") or "zh").lower().startswith("en") else "zh"
    block = str(payload.get("block") or payload.get("project") or "block").strip() or "block"
    generated_at = str(payload.get("generated_at") or time.strftime("%Y-%m-%d %H:%M"))
    raw_points = payload.get("points") or []
    pts = []
    for idx, p in enumerate(raw_points, 1):
        try:
            lon = round(float(p.get("lon")), 7)
            lat = round(float(p.get("lat")), 7)
        except (TypeError, ValueError):
            continue
        pid = str(p.get("point_id") or p.get("id") or f"P{idx:04d}")
        pts.append(
            {
                "id": pid,
                "gap": str(p.get("gap_id") or ""),
                "lon": lon,
                "lat": lat,
                "src": str(p.get("source") or "grid"),
                "cls": str(p.get("class") or p.get("cls") or "open_patch"),
            }
        )

    polys = []
    for g in (payload.get("polygons") or [])[:1500]:
        rings = g.get("rings") or []
        if not rings:
            continue
        outer = _simplify_ring(rings[0], max_pts=20)
        if len(outer) >= 3:
            polys.append(outer)

    return {
        "schema": SCHEMA_VERSION,
        "lang": lang,
        "block": block,
        "generated_at": generated_at,
        "clearance_m": float(payload.get("clearance_m") or 0.5),
        "target_density": float(payload.get("target_density") or 150.0),
        "points": pts,
        "polygons": polys,
    }


def build_field_companion_html(payload: dict) -> str:
    """构建 100% 离线、零外部依赖的移动端外业导航与补种打卡单文件 HTML。"""
    data = _compact_payload(payload)
    is_en = data["lang"] == "en"
    title = (
        f"Field Planting Navigator · {data['block']}"
        if is_en
        else f"外业补种导航与验收 · {data['block']}"
    )
    # 防止 JSON 中出现 </script> 意外闭合标签
    safe_json = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace(
        "</", "<\\/"
    )

    return f"""<!DOCTYPE html>
<html lang="{'en' if is_en else 'zh-CN'}">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover" />
<meta name="theme-color" content="#0f172a" />
<title>{html.escape(title)}</title>
<style>
:root {{
  --bg:#0b1120; --panel:#111827; --card:#1e293b; --line:#334155;
  --text:#f8fafc; --muted:#94a3b8; --accent:#22d3ee;
  --green:#22c55e; --amber:#f59e0b; --red:#ef4444; --gray:#64748b;
}}
body.sun {{
  --bg:#f8fafc; --panel:#ffffff; --card:#f1f5f9; --line:#cbd5e1;
  --text:#0f172a; --muted:#475569; --accent:#0284c7;
  --green:#16a34a; --amber:#d97706; --red:#dc2626; --gray:#64748b;
}}
* {{ box-sizing:border-box; -webkit-tap-highlight-color:transparent; }}
html,body {{ margin:0; padding:0; height:100%; background:var(--bg); color:var(--text);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
.app {{ display:flex; flex-direction:column; height:100dvh; max-width:720px; margin:0 auto; }}
.hdr {{ display:flex; align-items:center; justify-content:space-between; gap:8px;
  padding:10px 12px; background:var(--panel); border-bottom:1px solid var(--line); }}
.hdr-title {{ font-size:14px; font-weight:700; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.hdr-sub {{ font-size:11px; color:var(--muted); }}
.hdr-btns {{ display:flex; gap:6px; flex-shrink:0; }}
.btn {{ border:1px solid var(--line); background:var(--card); color:var(--text); border-radius:8px;
  padding:6px 10px; font-size:12px; font-weight:600; cursor:pointer; display:inline-flex; align-items:center; gap:4px; }}
.btn:active {{ opacity:.82; transform:scale(.98); }}
.btn.primary {{ background:var(--accent); color:#04121d; border-color:var(--accent); }}
.btn.green {{ background:var(--green); color:#041b0c; border-color:var(--green); }}
.btn.red {{ background:var(--red); color:#fff; border-color:var(--red); }}
.btn.amber {{ background:var(--amber); color:#1a1100; border-color:var(--amber); }}
.btn.sm {{ padding:4px 8px; font-size:11px; }}
.kpi-bar {{ display:grid; grid-template-columns:repeat(4,1fr); gap:6px; padding:8px 12px; background:var(--panel); border-bottom:1px solid var(--line); }}
.kpi {{ background:var(--card); border:1px solid var(--line); border-radius:8px; padding:6px 8px; text-align:center; }}
.kpi .v {{ font-size:15px; font-weight:800; font-variant-numeric:tabular-nums; }}
.kpi .l {{ font-size:10px; color:var(--muted); margin-top:1px; }}
.prog-wrap {{ height:4px; background:var(--card); width:100%; }}
.prog-fill {{ height:100%; background:var(--green); width:0%; transition:width .25s; }}
.gps-bar {{ display:flex; align-items:center; justify-content:space-between; gap:8px;
  padding:7px 12px; background:var(--card); border-bottom:1px solid var(--line); font-size:12px; }}
.gps-dot {{ width:8px; height:8px; border-radius:50%; background:var(--gray); display:inline-block; margin-right:6px; }}
.gps-dot.ok {{ background:var(--green); box-shadow:0 0 0 4px rgba(34,197,94,.25); }}
.gps-dot.sim {{ background:var(--accent); }}
.map-box {{ position:relative; height:225px; flex:0 0 auto; background:#070d19; border-bottom:1px solid var(--line); overflow:hidden; }}
body.sun .map-box {{ background:#e2e8f0; }}
canvas#map {{ width:100%; height:100%; display:block; touch-action:none; }}
.map-ctrls {{ position:absolute; right:8px; top:8px; display:flex; flex-direction:column; gap:5px; }}
.map-ctrls button {{ width:32px; height:32px; border-radius:8px; border:1px solid var(--line);
  background:var(--panel); color:var(--text); font-size:16px; font-weight:700; cursor:pointer; }}
.map-legend {{ position:absolute; left:8px; bottom:6px; background:rgba(15,23,42,.82); color:#e2e8f0;
  border-radius:6px; padding:3px 7px; font-size:10px; display:flex; gap:8px; pointer-events:none; }}
.lg {{ display:inline-flex; align-items:center; gap:3px; }}
.lg i {{ width:7px; height:7px; border-radius:50%; display:inline-block; }}
.nav-card {{ padding:10px 12px; background:var(--panel); border-bottom:1px solid var(--line); display:flex; flex-direction:column; gap:8px; }}
.nav-top {{ display:flex; align-items:center; justify-content:space-between; gap:8px; }}
.nav-id {{ font-size:15px; font-weight:800; font-family:ui-monospace,Consolas,monospace; }}
.nav-meta {{ font-size:11px; color:var(--muted); }}
.nav-guide {{ display:flex; align-items:center; gap:10px; background:var(--card); border:1px solid var(--line); border-radius:10px; padding:8px 10px; }}
.arrow {{ width:36px; height:36px; border-radius:50%; background:rgba(34,211,238,.15); border:1px solid var(--accent);
  display:flex; align-items:center; justify-content:center; font-size:18px; flex-shrink:0; transition:transform .2s; }}
.nav-dist {{ font-size:18px; font-weight:800; color:var(--accent); font-variant-numeric:tabular-nums; }}
.nav-dist.arrived {{ color:var(--green); }}
.nav-acts {{ display:flex; gap:6px; flex-wrap:wrap; }}
.nav-acts .btn {{ flex:1 1 auto; justify-content:center; padding:8px 10px; }}
.toolbar {{ display:flex; align-items:center; gap:6px; padding:8px 12px; background:var(--bg); border-bottom:1px solid var(--line); }}
.tabs {{ display:flex; gap:4px; flex:1; overflow-x:auto; }}
.tab {{ border:1px solid var(--line); background:var(--panel); color:var(--muted); border-radius:99px;
  padding:4px 10px; font-size:11px; font-weight:600; cursor:pointer; white-space:nowrap; }}
.tab.on {{ background:var(--accent); color:#04121d; border-color:var(--accent); }}
.search {{ width:110px; background:var(--panel); border:1px solid var(--line); color:var(--text);
  border-radius:8px; padding:4px 8px; font-size:12px; }}
.list {{ flex:1; overflow-y:auto; padding:6px 12px 24px; display:flex; flex-direction:column; gap:6px; }}
.row {{ display:flex; align-items:center; justify-content:space-between; gap:8px; padding:9px 10px;
  background:var(--panel); border:1px solid var(--line); border-radius:10px; cursor:pointer; }}
.row.sel {{ border-color:var(--accent); box-shadow:0 0 0 1px var(--accent); }}
.row-l {{ display:flex; align-items:center; gap:8px; min-width:0; }}
.badge {{ font-size:10px; font-weight:700; padding:2px 6px; border-radius:99px; white-space:nowrap; }}
.b-pending {{ background:rgba(245,158,11,.18); color:var(--amber); }}
.b-planted {{ background:rgba(34,197,94,.2); color:var(--green); }}
.b-blocked {{ background:rgba(239,68,68,.2); color:var(--red); }}
.b-skipped {{ background:rgba(100,116,139,.25); color:var(--muted); }}
.row-id {{ font-weight:700; font-size:13px; font-family:ui-monospace,Consolas,monospace; }}
.row-sub {{ font-size:11px; color:var(--muted); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.row-r {{ text-align:right; flex-shrink:0; font-size:12px; font-weight:700; font-variant-numeric:tabular-nums; }}
.modal-mask {{ position:fixed; inset:0; background:rgba(2,6,23,.76); display:none; align-items:flex-end; justify-content:center; z-index:99; }}
.modal-mask.open {{ display:flex; }}
.modal {{ width:100%; max-width:560px; max-height:90dvh; overflow-y:auto; background:var(--panel);
  border-top:1px solid var(--line); border-radius:16px 16px 0 0; padding:16px; display:flex; flex-direction:column; gap:12px; }}
.modal h3 {{ margin:0; font-size:16px; }}
.field {{ display:flex; flex-direction:column; gap:4px; }}
.field label {{ font-size:12px; color:var(--muted); font-weight:600; }}
.field input[type=text], .field textarea {{ width:100%; background:var(--card); border:1px solid var(--line);
  color:var(--text); border-radius:8px; padding:8px 10px; font-size:14px; font-family:inherit; }}
.status-grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:8px; }}
.st-opt {{ border:2px solid var(--line); background:var(--card); color:var(--text); border-radius:10px;
  padding:10px 6px; font-size:13px; font-weight:700; text-align:center; cursor:pointer; }}
.st-opt.on-planted {{ border-color:var(--green); background:rgba(34,197,94,.16); color:var(--green); }}
.st-opt.on-blocked {{ border-color:var(--red); background:rgba(239,68,68,.16); color:var(--red); }}
.st-opt.on-skipped {{ border-color:var(--amber); background:rgba(245,158,11,.16); color:var(--amber); }}
.photo-preview {{ max-width:100%; max-height:180px; border-radius:8px; border:1px solid var(--line); object-fit:cover; display:none; }}
.toast {{ position:fixed; left:50%; bottom:18px; transform:translateX(-50%); background:#0f172a; color:#f8fafc;
  border:1px solid var(--accent); border-radius:99px; padding:8px 16px; font-size:12px; font-weight:600;
  z-index:120; opacity:0; pointer-events:none; transition:opacity .2s; }}
.toast.show {{ opacity:1; }}
</style>
</head>
<body>
<div class="app">
  <header class="hdr">
    <div style="min-width:0">
      <div class="hdr-title" id="hdrTitle"></div>
      <div class="hdr-sub" id="hdrSub"></div>
    </div>
    <div class="hdr-btns">
      <button class="btn sm" id="btnTheme" type="button">☀️</button>
      <button class="btn sm primary" id="btnExport" type="button"></button>
    </div>
  </header>

  <div class="prog-wrap"><div class="prog-fill" id="progFill"></div></div>

  <div class="kpi-bar">
    <div class="kpi"><div class="v" id="kTotal">0</div><div class="l" id="lTotal"></div></div>
    <div class="kpi"><div class="v" style="color:var(--green)" id="kPlanted">0</div><div class="l" id="lPlanted"></div></div>
    <div class="kpi"><div class="v" style="color:var(--amber)" id="kPending">0</div><div class="l" id="lPending"></div></div>
    <div class="kpi"><div class="v" style="color:var(--accent)" id="kPct">0%</div><div class="l" id="lPct"></div></div>
  </div>

  <div class="gps-bar">
    <div style="display:flex;align-items:center;min-width:0">
      <span class="gps-dot" id="gpsDot"></span>
      <span id="gpsText" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis"></span>
    </div>
    <div style="display:flex;gap:5px;flex-shrink:0">
      <button class="btn sm" id="btnGps" type="button"></button>
      <button class="btn sm" id="btnSim" type="button"></button>
    </div>
  </div>

  <div class="map-box">
    <canvas id="map"></canvas>
    <div class="map-ctrls">
      <button id="zIn" type="button" title="Zoom in">+</button>
      <button id="zOut" type="button" title="Zoom out">−</button>
      <button id="zFit" type="button" title="Fit">◎</button>
    </div>
    <div class="map-legend">
      <span class="lg"><i style="background:#f59e0b"></i><span id="lgPending"></span></span>
      <span class="lg"><i style="background:#22c55e"></i><span id="lgPlanted"></span></span>
      <span class="lg"><i style="background:#ef4444"></i><span id="lgBlocked"></span></span>
      <span class="lg"><i style="background:#22d3ee"></i>GPS</span>
    </div>
  </div>

  <section class="nav-card" id="navCard">
    <div class="nav-top">
      <div>
        <div class="nav-id" id="curId">-</div>
        <div class="nav-meta" id="curMeta"></div>
      </div>
      <span class="badge b-pending" id="curBadge"></span>
    </div>
    <div class="nav-guide">
      <div class="arrow" id="navArrow">➤</div>
      <div style="flex:1;min-width:0">
        <div class="nav-dist" id="navDist">--</div>
        <div class="nav-meta" id="navHint"></div>
      </div>
      <button class="btn sm" id="btnNext" type="button"></button>
    </div>
    <div class="nav-acts">
      <button class="btn green" id="btnCheckin" type="button"></button>
      <button class="btn" id="btnExtMap" type="button"></button>
    </div>
  </section>

  <div class="toolbar">
    <div class="tabs" id="tabs"></div>
    <input class="search" id="search" type="search" />
  </div>

  <div class="list" id="list"></div>
</div>

<div class="modal-mask" id="modalMask">
  <div class="modal">
    <h3 id="mTitle"></h3>
    <div class="status-grid" id="stGrid"></div>
    <div class="field">
      <label id="lWorker"></label>
      <input type="text" id="inWorker" />
    </div>
    <div class="field">
      <label id="lPhoto"></label>
      <input type="file" id="inPhoto" accept="image/*" capture="environment" />
      <img id="photoPrev" class="photo-preview" alt="photo" />
    </div>
    <div class="field">
      <label id="lNote"></label>
      <textarea id="inNote" rows="2"></textarea>
    </div>
    <div style="display:flex;gap:8px;justify-content:flex-end">
      <button class="btn" id="mCancel" type="button"></button>
      <button class="btn primary" id="mSave" type="button"></button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script id="fgd-data" type="application/json">{safe_json}</script>
<script>
(function() {{
  const DATA = JSON.parse(document.getElementById('fgd-data').textContent);
  const EN = DATA.lang === 'en';
  const T = (zh, en) => EN ? en : zh;
  const STORE_KEY = 'fgd_field_' + DATA.block + '_' + DATA.points.length;
  const WORKER_KEY = 'fgd_field_worker';
  const IDB_NAME = 'fgd_field_companion_db';
  const IDB_STORE = 'checkins';

  const I18N = {{
    exportBtn: T('导出回传 JSON', 'Export JSON'),
    total: T('总坑位', 'Total'),
    planted: T('已补种', 'Planted'),
    pending: T('待补种', 'Pending'),
    pct: T('完成率', 'Done'),
    gpsWait: T('未开启 GPS（点右侧定位或模拟）', 'GPS off (tap Locate or Sim)'),
    gpsBtn: T('开启 GPS', 'Locate'),
    gpsOn: T('定位中', 'Tracking'),
    simBtn: T('模拟到达', 'Sim GPS'),
    nextBtn: T('下个最近 →', 'Nearest →'),
    checkinBtn: T('📷 拍照打卡 / 验收', '📷 Photo Check-in'),
    extMapBtn: T('🗺 外部地图', '🗺 Maps'),
    searchPh: T('搜点位/空地', 'Search ID'),
    workerLabel: T('作业人员姓名', 'Field Worker Name'),
    workerPh: T('例如：张工 / Team A', 'e.g. Worker A'),
    photoLabel: T('现场拍照（自动压缩，IndexedDB 离线大容量保存）', 'Site Photo (auto-compressed offline in IndexedDB)'),
    noteLabel: T('备注（可选）', 'Notes (optional)'),
    notePh: T('例如：树苗已栽稳 / 积水无法种植', 'e.g. Seedling planted / waterlogged'),
    cancel: T('取消', 'Cancel'),
    save: T('保存打卡记录', 'Save Check-in'),
    stPlanted: T('✅ 已补种', '✅ Planted'),
    stBlocked: T('⛔ 不可种', '⛔ Blocked'),
    stSkipped: T('⏭ 暂跳过', '⏭ Skipped'),
    bPending: T('待补种', 'Pending'),
    bPlanted: T('已补种', 'Planted'),
    bBlocked: T('不可种', 'Blocked'),
    bSkipped: T('已跳过', 'Skipped'),
  }};

  document.getElementById('hdrTitle').textContent = T('外业补种导航 · ', 'Field Nav · ') + DATA.block;
  document.getElementById('hdrSub').textContent = DATA.generated_at + ' · ' + DATA.points.length + T(' 个补种坑位', ' pits');
  document.getElementById('btnExport').textContent = I18N.exportBtn;
  document.getElementById('lTotal').textContent = I18N.total;
  document.getElementById('lPlanted').textContent = I18N.planted;
  document.getElementById('lPending').textContent = I18N.pending;
  document.getElementById('lPct').textContent = I18N.pct;
  document.getElementById('gpsText').textContent = I18N.gpsWait;
  document.getElementById('btnGps').textContent = I18N.gpsBtn;
  document.getElementById('btnSim').textContent = I18N.simBtn;
  document.getElementById('lgPending').textContent = I18N.bPending;
  document.getElementById('lgPlanted').textContent = I18N.bPlanted;
  document.getElementById('lgBlocked').textContent = I18N.bBlocked;
  document.getElementById('btnNext').textContent = I18N.nextBtn;
  document.getElementById('btnCheckin').textContent = I18N.checkinBtn;
  document.getElementById('btnExtMap').textContent = I18N.extMapBtn;
  document.getElementById('search').placeholder = I18N.searchPh;
  document.getElementById('lWorker').textContent = I18N.workerLabel;
  document.getElementById('inWorker').placeholder = I18N.workerPh;
  document.getElementById('lPhoto').textContent = I18N.photoLabel;
  document.getElementById('lNote').textContent = I18N.noteLabel;
  document.getElementById('inNote').placeholder = I18N.notePh;
  document.getElementById('mCancel').textContent = I18N.cancel;
  document.getElementById('mSave').textContent = I18N.save;

  let records = {{}};
  let idbPromise = null;

  function readLegacyLocal() {{
    try {{
      const raw = localStorage.getItem(STORE_KEY);
      if (raw) return JSON.parse(raw) || {{}};
    }} catch (e) {{}}
    return {{}};
  }}

  function saveRecordsFallback() {{
    try {{
      localStorage.setItem(STORE_KEY, JSON.stringify(records));
    }} catch (e) {{
      toast(T('本地存储已满，请先导出 JSON 回传包', 'Storage full — please export JSON now'));
    }}
  }}

  function openCheckinDb() {{
    if (idbPromise) return idbPromise;
    idbPromise = new Promise(resolve => {{
      if (typeof indexedDB === 'undefined') {{ resolve(null); return; }}
      try {{
        const req = indexedDB.open(IDB_NAME, 1);
        req.onupgradeneeded = () => {{
          const db = req.result;
          if (!db.objectStoreNames.contains(IDB_STORE)) {{
            db.createObjectStore(IDB_STORE, {{ keyPath: 'key' }});
          }}
        }};
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
        req.onblocked = () => resolve(null);
      }} catch (e) {{
        resolve(null);
      }}
    }});
    return idbPromise;
  }}

  function idbGet(key) {{
    return openCheckinDb().then(db => new Promise(resolve => {{
      if (!db) {{ resolve(null); return; }}
      try {{
        const tx = db.transaction(IDB_STORE, 'readonly');
        const req = tx.objectStore(IDB_STORE).get(key);
        req.onsuccess = () => resolve(req.result ? (req.result.records || null) : null);
        req.onerror = () => resolve(null);
      }} catch (e) {{
        resolve(null);
      }}
    }}));
  }}

  function idbPut(key, dataObj) {{
    return openCheckinDb().then(db => new Promise(resolve => {{
      if (!db) {{ resolve(false); return; }}
      try {{
        const tx = db.transaction(IDB_STORE, 'readwrite');
        tx.objectStore(IDB_STORE).put({{ key, records: dataObj, updated_at: Date.now() }});
        tx.oncomplete = () => resolve(true);
        tx.onerror = () => resolve(false);
        tx.onabort = () => resolve(false);
      }} catch (e) {{
        resolve(false);
      }}
    }}));
  }}

  async function loadRecords() {{
    const legacy = readLegacyLocal();
    const idbData = await idbGet(STORE_KEY);
    const merged = Object.assign({{}}, legacy || {{}}, idbData || {{}}, records);
    const hasData = Object.keys(merged).length > 0;
    if (hasData) {{
      records = merged;
    }}
    if (legacy && Object.keys(legacy).length > 0) {{
      const ok = await idbPut(STORE_KEY, records);
      if (ok) {{
        try {{ localStorage.removeItem(STORE_KEY); }} catch (e) {{}}
      }}
    }}
    if (hasData) {{
      render();
    }}
  }}

  let activeTab = 'pending';
  let searchText = '';
  let selectedId = DATA.points.length ? DATA.points[0].id : null;
  let gps = null; // {{ lon, lat, acc, sim }}
  let watchId = null;
  let modalStatus = 'planted';
  let modalPhoto = '';

  function saveRecords() {{
    idbPut(STORE_KEY, records).then(ok => {{
      if (!ok) saveRecordsFallback();
    }});
  }}

  function toast(msg) {{
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove('show'), 2200);
  }}

  function haversineM(lon1, lat1, lon2, lat2) {{
    const R = 6371000;
    const toRad = d => d * Math.PI / 180;
    const dLat = toRad(lat2 - lat1), dLon = toRad(lon2 - lon1);
    const a = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }}

  function bearingDeg(lon1, lat1, lon2, lat2) {{
    const toRad = d => d * Math.PI / 180;
    const y = Math.sin(toRad(lon2 - lon1)) * Math.cos(toRad(lat2));
    const x = Math.cos(toRad(lat1)) * Math.sin(toRad(lat2)) -
              Math.sin(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.cos(toRad(lon2 - lon1));
    return (Math.atan2(y, x) * 180 / Math.PI + 360) % 360;
  }}

  function dirText(deg) {{
    const dirs = EN ? ['N','NE','E','SE','S','SW','W','NW'] : ['正北','东北','正东','东南','正南','西南','正西','西北'];
    return dirs[Math.round(deg / 45) % 8];
  }}

  function statusOf(id) {{
    return (records[id] && records[id].status) || 'pending';
  }}

  // ---- Offline Canvas Map ----
  const canvas = document.getElementById('map');
  const ctx = canvas.getContext('2d');
  let bounds = null;
  let cam = {{ cx: 0, cy: 0, scale: 1 }};

  function computeBounds() {{
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const p of DATA.points) {{
      if (p.lon < minX) minX = p.lon; if (p.lon > maxX) maxX = p.lon;
      if (p.lat < minY) minY = p.lat; if (p.lat > maxY) maxY = p.lat;
    }}
    for (const ring of DATA.polygons) {{
      for (const pt of ring) {{
        if (pt[0] < minX) minX = pt[0]; if (pt[0] > maxX) maxX = pt[0];
        if (pt[1] < minY) minY = pt[1]; if (pt[1] > maxY) maxY = pt[1];
      }}
    }}
    if (!Number.isFinite(minX)) return {{ minX: 0, minY: 0, maxX: 1, maxY: 1 }};
    return {{ minX, minY, maxX, maxY }};
  }}
  bounds = computeBounds();

  function fitMap() {{
    const w = canvas.clientWidth || 320, h = canvas.clientHeight || 220;
    const dx = Math.max(1e-5, bounds.maxX - bounds.minX);
    const dy = Math.max(1e-5, bounds.maxY - bounds.minY);
    cam.cx = (bounds.minX + bounds.maxX) / 2;
    cam.cy = (bounds.minY + bounds.maxY) / 2;
    cam.scale = Math.min((w - 36) / dx, (h - 36) / dy);
    drawMap();
  }}

  function toScreen(lon, lat) {{
    const w = canvas.clientWidth || 320, h = canvas.clientHeight || 220;
    return [w / 2 + (lon - cam.cx) * cam.scale, h / 2 - (lat - cam.cy) * cam.scale];
  }}

  function drawMap() {{
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 320, h = canvas.clientHeight || 220;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {{
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }}
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    // Gap polygons
    ctx.fillStyle = document.body.classList.contains('sun') ? 'rgba(217,119,6,0.16)' : 'rgba(245,158,11,0.14)';
    ctx.strokeStyle = document.body.classList.contains('sun') ? 'rgba(217,119,6,0.55)' : 'rgba(245,158,11,0.45)';
    ctx.lineWidth = 1;
    for (const ring of DATA.polygons) {{
      ctx.beginPath();
      ring.forEach((pt, idx) => {{
        const [sx, sy] = toScreen(pt[0], pt[1]);
        if (idx === 0) ctx.moveTo(sx, sy); else ctx.lineTo(sx, sy);
      }});
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
    }}

    const sel = DATA.points.find(p => p.id === selectedId);
    // Guidance dashed line from GPS to selected pit
    if (gps && sel) {{
      const [gx, gy] = toScreen(gps.lon, gps.lat);
      const [tx, ty] = toScreen(sel.lon, sel.lat);
      ctx.save();
      ctx.strokeStyle = '#22d3ee';
      ctx.lineWidth = 2;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(gx, gy);
      ctx.lineTo(tx, ty);
      ctx.stroke();
      ctx.restore();
    }}

    // Planting points
    for (const p of DATA.points) {{
      const [sx, sy] = toScreen(p.lon, p.lat);
      if (sx < -10 || sx > w + 10 || sy < -10 || sy > h + 10) continue;
      const st = statusOf(p.id);
      ctx.fillStyle = st === 'planted' ? '#22c55e' : st === 'blocked' ? '#ef4444' : st === 'skipped' ? '#64748b' : '#f59e0b';
      const isSel = p.id === selectedId;
      ctx.beginPath();
      ctx.arc(sx, sy, isSel ? 6 : 3.5, 0, Math.PI * 2);
      ctx.fill();
      if (isSel) {{
        ctx.strokeStyle = '#ffffff';
        ctx.lineWidth = 2;
        ctx.stroke();
      }}
    }}

    // Live GPS marker
    if (gps) {{
      const [gx, gy] = toScreen(gps.lon, gps.lat);
      ctx.fillStyle = 'rgba(34,211,238,0.22)';
      ctx.beginPath(); ctx.arc(gx, gy, 13, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = '#22d3ee';
      ctx.strokeStyle = '#ffffff';
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(gx, gy, 5.5, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    }}
  }}

  // Map pan & tap
  let drag = null;
  canvas.addEventListener('pointerdown', e => {{
    drag = {{ x: e.clientX, y: e.clientY, cx: cam.cx, cy: cam.cy, moved: false }};
    canvas.setPointerCapture(e.pointerId);
  }});
  canvas.addEventListener('pointermove', e => {{
    if (!drag) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (Math.hypot(dx, dy) > 4) drag.moved = true;
    cam.cx = drag.cx - dx / cam.scale;
    cam.cy = drag.cy + dy / cam.scale;
    drawMap();
  }});
  canvas.addEventListener('pointerup', e => {{
    if (drag && !drag.moved) {{
      const rect = canvas.getBoundingClientRect();
      const px = e.clientX - rect.left, py = e.clientY - rect.top;
      let best = null, bestD = 20;
      for (const p of DATA.points) {{
        const [sx, sy] = toScreen(p.lon, p.lat);
        const d = Math.hypot(sx - px, sy - py);
        if (d < bestD) {{ bestD = d; best = p; }}
      }}
      if (best) {{ selectedId = best.id; render(); }}
    }}
    drag = null;
  }});
  document.getElementById('zIn').onclick = () => {{ cam.scale *= 1.45; drawMap(); }};
  document.getElementById('zOut').onclick = () => {{ cam.scale /= 1.45; drawMap(); }};
  document.getElementById('zFit').onclick = fitMap;

  function renderTabs() {{
    const tabs = [
      ['pending', I18N.bPending],
      ['all', T('全部', 'All')],
      ['planted', I18N.bPlanted],
      ['blocked', I18N.bBlocked],
    ];
    const box = document.getElementById('tabs');
    box.innerHTML = '';
    for (const [k, label] of tabs) {{
      const b = document.createElement('button');
      b.className = 'tab' + (activeTab === k ? ' on' : '');
      b.textContent = label;
      b.onclick = () => {{ activeTab = k; render(); }};
      box.appendChild(b);
    }}
  }}

  function render() {{
    let planted = 0, blocked = 0, skipped = 0;
    for (const p of DATA.points) {{
      const st = statusOf(p.id);
      if (st === 'planted') planted++;
      else if (st === 'blocked') blocked++;
      else if (st === 'skipped') skipped++;
    }}
    const total = DATA.points.length;
    const pending = Math.max(0, total - planted - blocked - skipped);
    const pct = total ? Math.round((planted / total) * 100) : 0;

    document.getElementById('kTotal').textContent = total;
    document.getElementById('kPlanted').textContent = planted;
    document.getElementById('kPending').textContent = pending;
    document.getElementById('kPct').textContent = pct + '%';
    document.getElementById('progFill').style.width = pct + '%';

    // Selected point guidance card
    const sel = DATA.points.find(p => p.id === selectedId) || DATA.points[0] || null;
    if (sel) {{
      selectedId = sel.id;
      const st = statusOf(sel.id);
      const rec = records[sel.id];
      document.getElementById('curId').textContent = sel.id + (sel.gap ? ' · ' + sel.gap : '');
      document.getElementById('curMeta').textContent =
        sel.lat.toFixed(6) + ', ' + sel.lon.toFixed(6) + (rec && rec.checked_at ? ' · ' + rec.checked_at.slice(5, 16).replace('T', ' ') : '');
      const b = document.getElementById('curBadge');
      b.className = 'badge b-' + st;
      b.textContent = st === 'planted' ? I18N.bPlanted : st === 'blocked' ? I18N.bBlocked : st === 'skipped' ? I18N.bSkipped : I18N.bPending;

      const distEl = document.getElementById('navDist');
      const hintEl = document.getElementById('navHint');
      const arrEl = document.getElementById('navArrow');
      if (gps) {{
        const d = haversineM(gps.lon, gps.lat, sel.lon, sel.lat);
        const deg = bearingDeg(gps.lon, gps.lat, sel.lon, sel.lat);
        arrEl.style.transform = 'rotate(' + Math.round(deg - 90) + 'deg)';
        distEl.textContent = d < 1000 ? d.toFixed(1) + ' m' : (d / 1000).toFixed(2) + ' km';
        distEl.className = 'nav-dist' + (d <= 5 ? ' arrived' : '');
        hintEl.textContent = d <= 5
          ? T('已到达目标坑位范围（≤5m），可拍照打卡', 'Arrived within 5 m — ready for check-in')
          : T('朝 ', 'Head ') + dirText(deg) + ' (' + Math.round(deg) + '°) ' + T('前行', '');
      }} else {{
        arrEl.style.transform = 'rotate(0deg)';
        distEl.textContent = '-- m';
        distEl.className = 'nav-dist';
        hintEl.textContent = T('点击上方「开启 GPS」实时引导走向坑位', 'Tap Locate above for live GPS guidance');
      }}
    }}

    renderTabs();

    // Filtered + nearest-sorted list (cap rendered rows at 200 for silky mobile scroll)
    const q = searchText.trim().toLowerCase();
    let rows = DATA.points.filter(p => {{
      const st = statusOf(p.id);
      if (activeTab !== 'all' && st !== activeTab) return false;
      if (q && !(p.id.toLowerCase().includes(q) || p.gap.toLowerCase().includes(q))) return false;
      return true;
    }});
    if (gps) {{
      rows = rows.map(p => ({{ p, d: haversineM(gps.lon, gps.lat, p.lon, p.lat) }}))
                 .sort((a, b) => a.d - b.d);
    }} else {{
      rows = rows.map(p => ({{ p, d: null }}));
    }}

    const listEl = document.getElementById('list');
    listEl.innerHTML = '';
    for (const item of rows.slice(0, 200)) {{
      const p = item.p;
      const st = statusOf(p.id);
      const rec = records[p.id];
      const div = document.createElement('div');
      div.className = 'row' + (p.id === selectedId ? ' sel' : '');
      div.innerHTML =
        '<div class="row-l">' +
          '<span class="badge b-' + st + '">' + (st === 'planted' ? I18N.bPlanted : st === 'blocked' ? I18N.bBlocked : st === 'skipped' ? I18N.bSkipped : I18N.bPending) + '</span>' +
          '<div style="min-width:0"><div class="row-id">' + p.id + (rec && rec.photo ? ' 📷' : '') + '</div>' +
          '<div class="row-sub">' + (p.gap || '-') + (rec && rec.note ? ' · ' + rec.note.replace(/</g, '&lt;') : '') + '</div></div>' +
        '</div>' +
        '<div class="row-r">' + (item.d != null ? (item.d < 1000 ? item.d.toFixed(0) + ' m' : (item.d/1000).toFixed(1) + ' km') : p.src) + '</div>';
      div.onclick = () => {{ selectedId = p.id; cam.cx = p.lon; cam.cy = p.lat; render(); }};
      listEl.appendChild(div);
    }}
    if (rows.length === 0) {{
      listEl.innerHTML = '<div style="text-align:center;color:var(--muted);padding:24px;font-size:13px">' + T('当前筛选无坑位', 'No pits in this filter') + '</div>';
    }}
    drawMap();
  }}

  // Nearest pending button
  document.getElementById('btnNext').onclick = () => {{
    const pend = DATA.points.filter(p => statusOf(p.id) === 'pending');
    if (!pend.length) {{ toast(T('全部坑位已完成打卡！', 'All pits checked in!')); return; }}
    let next = pend[0];
    if (gps) {{
      let bestD = Infinity;
      for (const p of pend) {{
        const d = haversineM(gps.lon, gps.lat, p.lon, p.lat);
        if (d < bestD) {{ bestD = d; next = p; }}
      }}
    }}
    selectedId = next.id;
    cam.cx = next.lon; cam.cy = next.lat;
    render();
  }};

  // GPS tracking
  document.getElementById('btnGps').onclick = () => {{
    if (!navigator.geolocation) {{
      toast(T('当前浏览器不支持 GPS 定位', 'Geolocation unavailable'));
      return;
    }}
    if (watchId !== null) {{
      navigator.geolocation.clearWatch(watchId);
      watchId = null;
      document.getElementById('btnGps').textContent = I18N.gpsBtn;
      document.getElementById('gpsDot').className = 'gps-dot';
      return;
    }}
    document.getElementById('btnGps').textContent = I18N.gpsOn;
    watchId = navigator.geolocation.watchPosition(
      pos => {{
        gps = {{ lon: pos.coords.longitude, lat: pos.coords.latitude, acc: pos.coords.accuracy || 0, sim: false }};
        document.getElementById('gpsDot').className = 'gps-dot ok';
        document.getElementById('gpsText').textContent =
          'GPS ' + gps.lat.toFixed(5) + ', ' + gps.lon.toFixed(5) + ' (±' + Math.round(gps.acc) + 'm)';
        render();
      }},
      err => toast(T('定位失败：', 'GPS error: ') + err.message),
      {{ enableHighAccuracy: true, maximumAge: 2000, timeout: 15000 }}
    );
  }};

  // Simulate GPS near selected pit (for desktop/offline demo)
  document.getElementById('btnSim').onclick = () => {{
    const sel = DATA.points.find(p => p.id === selectedId) || DATA.points[0];
    if (!sel) return;
    gps = {{ lon: sel.lon + 0.000015, lat: sel.lat - 0.000012, acc: 2.4, sim: true }};
    document.getElementById('gpsDot').className = 'gps-dot sim';
    document.getElementById('gpsText').textContent = T('模拟定位：已接近 ', 'Simulated GPS near ') + sel.id + ' (±2.4m)';
    render();
  }};

  // External map fallback
  document.getElementById('btnExtMap').onclick = () => {{
    const sel = DATA.points.find(p => p.id === selectedId);
    if (!sel) return;
    const url = 'https://maps.google.com/?q=' + sel.lat.toFixed(6) + ',' + sel.lon.toFixed(6);
    window.open(url, '_blank', 'noopener');
  }};

  // Theme toggle (dark vs high-contrast sunlight)
  document.getElementById('btnTheme').onclick = () => {{
    document.body.classList.toggle('sun');
    document.getElementById('btnTheme').textContent = document.body.classList.contains('sun') ? '🌙' : '☀️';
    drawMap();
  }};

  document.getElementById('search').oninput = e => {{ searchText = e.target.value; render(); }};

  // ---- Check-in Modal ----
  function renderStatusButtons() {{
    const grid = document.getElementById('stGrid');
    grid.innerHTML = '';
    const opts = [
      ['planted', I18N.stPlanted],
      ['blocked', I18N.stBlocked],
      ['skipped', I18N.stSkipped],
    ];
    for (const [k, lbl] of opts) {{
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'st-opt' + (modalStatus === k ? ' on-' + k : '');
      b.textContent = lbl;
      b.onclick = () => {{ modalStatus = k; renderStatusButtons(); }};
      grid.appendChild(b);
    }}
  }}

  document.getElementById('btnCheckin').onclick = () => {{
    const sel = DATA.points.find(p => p.id === selectedId);
    if (!sel) return;
    const old = records[sel.id] || {{}};
    modalStatus = old.status || 'planted';
    modalPhoto = old.photo || '';
    document.getElementById('mTitle').textContent = T('坑位打卡验收 · ', 'Pit Check-in · ') + sel.id;
    document.getElementById('inWorker').value = old.worker || localStorage.getItem(WORKER_KEY) || '';
    document.getElementById('inNote').value = old.note || '';
    document.getElementById('inPhoto').value = '';
    const img = document.getElementById('photoPrev');
    if (modalPhoto) {{ img.src = modalPhoto; img.style.display = 'block'; }}
    else {{ img.style.display = 'none'; }}
    renderStatusButtons();
    document.getElementById('modalMask').classList.add('open');
  }};

  document.getElementById('inPhoto').onchange = e => {{
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = ev => {{
      const im = new Image();
      im.onload = () => {{
        const maxSide = 640;
        const ratio = Math.min(1, maxSide / Math.max(im.width, im.height));
        const c = document.createElement('canvas');
        c.width = Math.max(1, Math.round(im.width * ratio));
        c.height = Math.max(1, Math.round(im.height * ratio));
        c.getContext('2d').drawImage(im, 0, 0, c.width, c.height);
        modalPhoto = c.toDataURL('image/jpeg', 0.72);
        const prev = document.getElementById('photoPrev');
        prev.src = modalPhoto;
        prev.style.display = 'block';
      }};
      im.src = ev.target.result;
    }};
    reader.readAsDataURL(file);
  }};

  document.getElementById('mCancel').onclick = () => document.getElementById('modalMask').classList.remove('open');
  document.getElementById('mSave').onclick = () => {{
    const sel = DATA.points.find(p => p.id === selectedId);
    if (!sel) return;
    const worker = document.getElementById('inWorker').value.trim();
    if (worker) try {{ localStorage.setItem(WORKER_KEY, worker); }} catch (e) {{}}
    const offsetM = gps ? Number(haversineM(gps.lon, gps.lat, sel.lon, sel.lat).toFixed(2)) : null;
    records[sel.id] = {{
      point_id: sel.id,
      gap_id: sel.gap,
      planned_lon: sel.lon,
      planned_lat: sel.lat,
      status: modalStatus,
      worker: worker || T('外业人员', 'Field Worker'),
      note: document.getElementById('inNote').value.trim(),
      checked_at: new Date().toISOString(),
      gps_lon: gps ? Number(gps.lon.toFixed(7)) : null,
      gps_lat: gps ? Number(gps.lat.toFixed(7)) : null,
      gps_accuracy_m: gps ? Number((gps.acc || 0).toFixed(1)) : null,
      offset_m: offsetM,
      photo: modalPhoto || null,
    }};
    saveRecords();
    document.getElementById('modalMask').classList.remove('open');
    toast(T('已保存打卡：', 'Saved check-in: ') + sel.id);
    render();
  }};

  // ---- Export Return Package JSON ----
  document.getElementById('btnExport').onclick = () => {{
    const recList = Object.values(records);
    let planted = 0, blocked = 0, skipped = 0, photos = 0;
    const offsets = [];
    for (const r of recList) {{
      if (r.status === 'planted') planted++;
      else if (r.status === 'blocked') blocked++;
      else if (r.status === 'skipped') skipped++;
      if (r.photo) photos++;
      if (typeof r.offset_m === 'number') offsets.push(r.offset_m);
    }}
    const avgOffset = offsets.length ? Number((offsets.reduce((a, b) => a + b, 0) / offsets.length).toFixed(2)) : null;
    const payload = {{
      schema: DATA.schema,
      block: DATA.block,
      exported_at: new Date().toISOString(),
      worker: localStorage.getItem(WORKER_KEY) || '',
      summary: {{
        total_points: DATA.points.length,
        checked_count: recList.length,
        planted_count: planted,
        blocked_count: blocked,
        skipped_count: skipped,
        photo_count: photos,
        completion_pct: DATA.points.length ? Number(((planted / DATA.points.length) * 100).toFixed(1)) : 0,
        avg_offset_m: avgOffset,
      }},
      records: recList,
    }};
    const blob = new Blob([JSON.stringify(payload, null, 2)], {{ type: 'application/json;charset=utf-8' }});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 12);
    a.href = url;
    a.download = 'field-checkin-' + DATA.block.replace(/[^a-zA-Z0-9_-]+/g, '_') + '-' + stamp + '.json';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast(T('已导出外业回传包（可发回电脑端验收）', 'Exported check-in JSON for desktop import'));
  }};

  window.addEventListener('resize', drawMap);
  fitMap();
  render();
  void loadRecords();
}})();
</script>
</body>
</html>
"""


def write_field_companion(payload: dict, out_path: Path) -> Path:
    """将离线外业导航单文件写入目标路径。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(build_field_companion_html(payload), encoding="utf-8")
    return out_path


def _selftest() -> int:
    sample = {
        "lang": "zh",
        "block": "WGR17-002",
        "generated_at": "2026-11-28 14:50",
        "clearance_m": 0.5,
        "target_density": 150,
        "points": [
            {"point_id": "P0001", "gap_id": "G0001", "lon": 111.201, "lat": 1.181, "source": "grid"},
            {"point_id": "P0002", "gap_id": "G0001", "lon": 111.2015, "lat": 1.1812, "source": "slot"},
        ],
        "polygons": [
            {"rings": [[[111.2008, 1.1808], [111.2018, 1.1808], [111.2018, 1.1815], [111.2008, 1.1815], [111.2008, 1.1808]]]}
        ],
    }
    zh_html = build_field_companion_html(sample)
    en_html = build_field_companion_html({**sample, "lang": "en"})
    assert SCHEMA_VERSION in zh_html
    assert "WGR17-002" in zh_html
    assert "P0001" in zh_html and "P0002" in zh_html
    assert "Field Nav · " in en_html
    assert "navigator.geolocation.watchPosition" in zh_html
    assert 'capture="environment"' in zh_html
    assert "fgd_field_companion_db" in zh_html
    assert "indexedDB" in zh_html
    assert "localStorage" in zh_html
    # 严禁外部 script / stylesheet CDN（确保离线林区 100% 可用）
    assert "<script src=" not in zh_html
    assert "<link rel=\"stylesheet\"" not in zh_html

    with tempfile.TemporaryDirectory() as td:
        out = write_field_companion(sample, Path(td) / "field.html")
        assert out.exists() and out.stat().st_size > 8000

    print("field_companion --selftest OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成纯离线移动端外业补种导航与拍照打卡 Web App")
    ap.add_argument("--selftest", action="store_true", help="运行自检")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
