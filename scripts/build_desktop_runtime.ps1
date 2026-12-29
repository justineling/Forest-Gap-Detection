<#
.SYNOPSIS
    打包桌面端的 Python 运行时（PyInstaller 单入口 --onedir）。

.DESCRIPTION
    把 `scripts/desktop_entry.py` 打成一个自带 Python 与全部依赖的目录
    `desktop/runtime/desktop_entry/`，供 Tauri `bundle.resources` 收进安装包。

    ★ 为什么是**单入口**：
      桌面端要拉起两个 Python 进程（tile_server 常驻 + sidecar 按需）。
      如果各打一个 --onedir，rasterio/numpy/scipy/shapely/pyproj 的动态库会被
      复制两遍，包体直接翻倍（~350 MB → ~700 MB）。单入口靠第一个参数分发，
      两个服务共享同一份 `_internal`。

    ★ 为什么严禁 --onefile：
      每次启动都要把数百 MB 解压到 %TEMP%，冷启动 6~10 秒，且极易被杀软拦。

.PARAMETER Smoke
    打包完立刻做冻结态冒烟测试（脱离 .venv 直接调 exe）。

.PARAMETER SkipInstall
    跳过 PyInstaller 的安装检查（离线环境 / 已确认装好时用）。

.PARAMETER Lang
    面向用户的输出语言。传 "en" 走英文分支；留空（默认）走中文，
    行为与历史版本完全一致。

.PARAMETER CheckStale
    只做"运行时是否过期"判定，不打包。供 `_环境准备.bat` 的 ensure_py_runtime 调用。
    退出码：0 = 新鲜（可复用）；1 = 过期（源码比 exe 新，必须重建）；2 = 尚未打包。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_desktop_runtime.ps1 -Smoke

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_desktop_runtime.ps1 -Smoke -Lang en

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\build_desktop_runtime.ps1 -CheckStale
#>
param(
    [switch]$Smoke,
    [switch]$SkipInstall,
    [string]$Lang = '',
    [switch]$CheckStale
)

$ErrorActionPreference = 'Stop'
$IsEn = ($Lang -eq 'en')
$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$Entry = Join-Path $Root 'scripts\desktop_entry.py'
$DistDir = Join-Path $Root 'desktop\runtime'
$WorkDir = Join-Path $Root 'build\pyinstaller'
$SpecDir = Join-Path $Root 'build'
$OutExe = Join-Path $DistDir 'desktop_entry\desktop_entry.exe'

# 双语输出助手：$IsEn 为真走英文，否则走中文（默认行为不变）。
function Write-Stage([string]$Cn, [string]$En) {
    $text = if ($IsEn) { $En } else { $Cn }
    Write-Host ''
    Write-Host ('  ' + ('-' * 60))
    Write-Host ('  ' + $text)
    Write-Host ('  ' + ('-' * 60))
}

function Say([string]$Cn, [string]$En) {
    if ($IsEn) { Write-Host $En } else { Write-Host $Cn }
}

# 调用外部命令（python / PyInstaller / exe）时临时把 ErrorActionPreference 降到
# Continue：PowerShell 5.1 会把原生命令写到 stderr 的内容包成 NativeCommandError，
# 在 Stop 下直接变成终止错误 —— 例如「No module named PyInstaller」会把脚本打断，
# 连自动安装都跑不到（这正是历史上运行时一直没被产出的原因）。退出码仍由
# $LASTEXITCODE 显式判断，行为不打折。
function Invoke-Native([scriptblock]$Block) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Block } finally { $ErrorActionPreference = $prev }
}

# ============================================================
#  新鲜度判定（-CheckStale）：不打包，只回答"这个运行时还能用吗"
#  ------------------------------------------------------------
#  为什么需要它：`_环境准备.bat` 的 `ensure_py_runtime` 原来只判
#  "exe 存不存在"，存在就打印「[已就绪]」跳过打包。
#
#  2026-10-21 的代价：编码修复（[E4099] charmap）改的是 **Python 侧**，
#  而 `desktop\runtime` 里的 exe 还是 10-19 冻的旧产物 —— 构建脚本照样
#  说"已就绪"，修复根本没进包。真机验证时 bug 依旧，很容易被误判成
#  "修复无效"，白跑一整轮构建 + 安装。
#
#  判据（2026-12-02 起按**内容**，不再按修改时间）：
#  打包成功时把"会被冻进 exe 的东西"的指纹写进运行时目录的 source-manifest.json：
#    · scripts\*.py（排除 check_ / test_）与 requirements.txt 的 SHA-256；
#    · `.venv` 里 `pip freeze` 的 SHA-256（升级了库也算过期）。
#  -CheckStale 重新算一遍逐项比对：内容变了、新增、删除、依赖库变了 → 过期。
#
#  为什么不再比修改时间：mtime 回答的是"文件被碰过没有"，不是"打进去的代码和现在一样吗"。
#  带着旧时间戳复制进来的改动、删掉的模块、.venv 里升级的库，mtime 都发现不了，
#  会把旧算法当成"已就绪"打进安装包（用户要求：构建安装包必须确保用最新代码）。
#  反过来，只是被 git 切换"碰过"、内容没变的文件，也不会再触发一次白白的重建。
#
#  保守但便宜：重建只要 3~8 分钟，而漏掉一次修复要花掉一整天。
# ============================================================
$ManifestPath = Join-Path $DistDir 'desktop_entry\source-manifest.json'

function Get-Sha256Text([string]$Text) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $bytes = [Text.Encoding]::UTF8.GetBytes($Text)
    return -join ($sha.ComputeHash($bytes) | ForEach-Object { $_.ToString('x2') })
}

function Get-SourceFingerprint {
    $files = [ordered]@{}
    $items = @(
        Get-ChildItem -LiteralPath (Join-Path $Root 'scripts') -Filter '*.py' -File |
            Where-Object { $_.Name -notmatch '^(check_|test_)' } | Sort-Object Name
    )
    $items += Get-Item -LiteralPath (Join-Path $Root 'requirements.txt')
    foreach ($it in $items) {
        $files[$it.Name] = (Get-FileHash -LiteralPath $it.FullName -Algorithm SHA256).Hash.ToLower()
    }
    # Slice B4：将 YOLO26 模型权重纳入内容指纹，换新版权重时 -CheckStale 自动判定过期重打
    foreach ($rel in @('models/yolo26-palm/best.onnx', 'models/yolo26-palm/classes.json')) {
        $mp = Join-Path $Root ($rel -replace '/', '\')
        if (Test-Path -LiteralPath $mp) {
            $files[$rel] = (Get-FileHash -LiteralPath $mp -Algorithm SHA256).Hash.ToLower()
        }
    }
    $deps = $null
    if (Test-Path $Py) {
        $freeze = @(Invoke-Native { & $Py -m pip freeze --disable-pip-version-check 2>$null }) | Sort-Object
        $deps = Get-Sha256Text ($freeze -join "`n")
    }
    return [ordered]@{ files = $files; pip_freeze_sha256 = $deps }
}

if ($CheckStale) {
    if (-not (Test-Path $OutExe)) {
        Say '  [缺失]   Python 运行时尚未打包' '  [missing] Python runtime bundle not built yet'
        exit 2
    }
    if (-not (Test-Path $ManifestPath)) {
        Say '  [过期]   运行时没有源码指纹（2026-12-02 之前打的包），无法确认是否最新，需重建' `
            '  [stale]  Python runtime has no source fingerprint (built before 2026-12-02); rebuild required'
        exit 1
    }
    $old = Get-Content -LiteralPath $ManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $now = Get-SourceFingerprint
    $staleCn = @(); $staleEn = @()
    foreach ($k in $now.files.Keys) {
        $prev = $old.files.$k
        if (-not $prev) { $staleCn += "$k（新增）"; $staleEn += "$k (added)" }
        elseif ($prev -ne $now.files[$k]) { $staleCn += $k; $staleEn += $k }
    }
    foreach ($p in $old.files.PSObject.Properties) {
        if (-not $now.files.Contains($p.Name)) { $staleCn += "$($p.Name)（已删除）"; $staleEn += "$($p.Name) (removed)" }
    }
    if ($now.pip_freeze_sha256 -and $old.pip_freeze_sha256 -ne $now.pip_freeze_sha256) {
        $staleCn += 'Python 依赖库（pip freeze 变了）'; $staleEn += 'Python packages (pip freeze changed)'
    }
    if ($staleCn.Count -gt 0) {
        Say ('  [过期]   Python 运行时与源码内容不一致，需重建：' + ($staleCn -join '、')) `
            ('  [stale]  Python runtime differs from sources: ' + ($staleEn -join ', '))
        exit 1
    }
    Say ('  [已就绪] Python 运行时（与源码内容一致，打包于 ' + $old.built_at + '，提交 ' + $old.git_head + '）') `
        ('  [ready]  Python runtime (matches sources; built ' + $old.built_at + ', commit ' + $old.git_head + ')')
    exit 0
}

Write-Host ''
Write-Host '  ===================================================='
Say '    Forest Gap Detection - 打包 Python 运行时' '    Forest Gap Detection - Bundle Python Runtime'
Write-Host '  ===================================================='

# ============================================================
#  阶段 1/4：检查环境
# ============================================================
Write-Stage '[1/4] 检查环境' '[1/4] Check environment'

if (-not (Test-Path $Py)) {
    Say '  [错误] 找不到 .venv\Scripts\python.exe' '  [ERROR] .venv\Scripts\python.exe not found'
    Say '         请先双击 scripts\一键配置环境.bat 配置环境。' '         Run scripts\一键配置环境.bat first to set up the environment.'
    exit 1
}
Say ('  [已就绪] Python: ' + $Py) ('  [ready]   Python: ' + $Py)

if (-not (Test-Path $Entry)) {
    Say ('  [错误] 找不到入口脚本: ' + $Entry) ('  [ERROR] entry script not found: ' + $Entry)
    exit 1
}
Say ('  [已就绪] 入口脚本: ' + $Entry) ('  [ready]   entry script: ' + $Entry)

if (-not $SkipInstall) {
    $pyiVer = Invoke-Native { & $Py -m PyInstaller --version 2>$null }
    if (-not $pyiVer) {
        Say '  [缺失] PyInstaller，正在安装（约 1 分钟）...' '  [missing] PyInstaller - installing now, about 1 minute...'
        Invoke-Native { & $Py -m pip install pyinstaller --no-cache-dir -q }
        if ($LASTEXITCODE -ne 0) {
            Say '  [错误] PyInstaller 安装失败（检查网络 / 代理）' '  [ERROR] PyInstaller install failed - check network / proxy'
            exit 1
        }
        $pyiVer = Invoke-Native { & $Py -m PyInstaller --version }
    }
    Say ('  [已就绪] PyInstaller ' + $pyiVer) ('  [ready]   PyInstaller ' + $pyiVer)
} else {
    Say '  [跳过] PyInstaller 检查（-SkipInstall）' '  [skip]    PyInstaller check -SkipInstall'
}

# ============================================================
#  阶段 2/4：清理旧产物
# ============================================================
Write-Stage '[2/4] 清理旧产物' '[2/4] Clean previous output'
foreach ($p in @($DistDir, $WorkDir, (Join-Path $SpecDir 'desktop_entry.spec'))) {
    if (Test-Path $p) {
        Remove-Item -Recurse -Force $p -ErrorAction SilentlyContinue
        Say ('  已删除 ' + $p) ('  Removed ' + $p)
    }
}
Say '  清理完成' '  Cleanup done'

# ============================================================
#  阶段 3/4：PyInstaller 打包
# ============================================================
Write-Stage '[3/4] PyInstaller 打包（首次约 3~8 分钟）' '[3/4] PyInstaller build - first run about 3-8 minutes'
Write-Host ''
Say '  说明：' '  Notes:'
Say '    · --onedir 目录模式（不是 --onefile）：启动零解压，不会被杀软拦' '    - --onedir mode - not --onefile: no extraction at startup, not flagged by antivirus'
Say '    · --exclude-module torch/av/transformers/matplotlib/pyogrio（保留 cv2 用于 3.8x CPU 检测加速）：' '    - --exclude-module torch/av/transformers/matplotlib/pyogrio (keep cv2 for 3.8x CPU acceleration):'
Say '      数据文件（proj.db / gdal_data）静态分析抓不全，必须显式收集' '      data files - proj.db / gdal_data - are not fully caught by static analysis, so collect them explicitly'
Say '    · 单入口：tile_server 与 sidecar 共享同一份动态库' '    - single entry: tile_server and sidecar share the same dynamic libraries'
Write-Host ''

Invoke-Native {
    & $Py -m PyInstaller `
        --noconfirm --clean --onedir --name desktop_entry `
        --distpath $DistDir --workpath $WorkDir --specpath $SpecDir `
        --collect-all rasterio `
        --collect-all pyproj `
        --collect-all shapely `
        --collect-submodules scipy.ndimage `
        --collect-submodules scipy.spatial `
        --hidden-import shapefile `
        --hidden-import cv2 `
        --hidden-import yolo26_engine `
        --hidden-import eval_yolo26_palm `
        --hidden-import seedling_kml `
        --hidden-import narrow_ditches `
        --exclude-module torch `
        --exclude-module torchvision `
        --exclude-module av `
        --exclude-module transformers `
        --exclude-module matplotlib `
        --exclude-module pyogrio `
        $Entry
}

if ($LASTEXITCODE -ne 0) {
    Write-Host ''
    Say '  [错误] PyInstaller 打包失败，见上方日志。' '  [ERROR] PyInstaller build failed; see the log above.'
    Say '  常见原因：' '  Common causes:'
    Say '    · 磁盘空间不足（需要 ~1.5 GB 临时空间）' '    - not enough disk space - about 1.5 GB temp space needed'
    Say '    · 杀毒软件拦截写入（把项目目录加入信任）' '    - antivirus blocking writes - add the project folder to the trust list'
    Say '    · 某些包缺 .pyd：补 --collect-all <包名>' '    - a package is missing .pyd files: add --collect-all <package>'
    exit 1
}

if (-not (Test-Path $OutExe)) {
    Say ('  [错误] 打包结束但找不到 ' + $OutExe) ('  [ERROR] build finished but not found: ' + $OutExe)
    exit 1
}

# Slice B4：将 YOLO26 ONNX 权重与类别表随运行时一起打入安装包（开箱即用 YOLO26 默认引擎）
$ModelSrcDir = Join-Path $Root 'models\yolo26-palm'
$ModelDstDir = Join-Path $DistDir 'desktop_entry\models\yolo26-palm'
$OnnxSrc = Join-Path $ModelSrcDir 'best.onnx'
$ClsSrc = Join-Path $ModelSrcDir 'classes.json'
if (-not (Test-Path -LiteralPath $OnnxSrc)) {
    Say ('  [错误] 找不到 YOLO26 权重：' + $OnnxSrc + '（请先从 Google Drive yolo26-palm/ 拷回）') `
        ('  [ERROR] YOLO26 model missing: ' + $OnnxSrc + ' (copy from Google Drive yolo26-palm/ first)')
    exit 1
}
New-Item -ItemType Directory -Force -Path $ModelDstDir | Out-Null
Copy-Item -LiteralPath $OnnxSrc -Destination (Join-Path $ModelDstDir 'best.onnx') -Force
if (Test-Path -LiteralPath $ClsSrc) {
    Copy-Item -LiteralPath $ClsSrc -Destination (Join-Path $ModelDstDir 'classes.json') -Force
}
Say ('  已随包内置 YOLO26 模型：' + $ModelDstDir) ('  Bundled YOLO26 model: ' + $ModelDstDir)

$sizeMb = [math]::Round(((Get-ChildItem -Recurse (Split-Path $OutExe) | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Host ''
Say '  打包完成：' '  Build complete:'
Say ('    目录：' + (Split-Path $OutExe)) ('    Directory: ' + (Split-Path $OutExe))
Say ('    入口：' + $OutExe) ('    Entry: ' + $OutExe)
Say ('    体积：约 ' + $sizeMb + ' MB') ('    Size: about ' + $sizeMb + ' MB')

# ------------------------------------------------------------
#  恢复 .gitkeep 占位文件
#  ------------------------------------------------------------
#  阶段 2 的清理会 `Remove-Item -Recurse desktop\runtime`，把
#  `desktop\runtime\desktop_entry\.gitkeep` 一并删掉。而它有两个硬用途：
#    ① tauri-build 对 `bundle.resources` 做**存在性硬检查**（目录不在 → 编译期报错）；
#    ② CI 在干净 clone 上跑 `cargo test`，全靠这个文件把目录"撑"出来。
#  2026-10-21 就是这样丢的：打包后 `.gitkeep` 消失，随后 `git add` 把删除
#  一起提交，CI 的编译期检查重新变红 —— 而本地因为目录里有真产物，完全看不出来。
#  所以：打包成功后自动补回，不指望人记得。
$KeepFile = Join-Path $DistDir 'desktop_entry\.gitkeep'
if (-not (Test-Path $KeepFile)) {
    New-Item -ItemType File -Path $KeepFile -Force | Out-Null
    Say '  已恢复占位文件 desktop\runtime\desktop_entry\.gitkeep（CI 依赖它）' `
        '  Restored placeholder desktop\runtime\desktop_entry\.gitkeep (required by CI)'
}

# 源码指纹：只在打包成功后写。阶段 2 会删掉整个 desktop\runtime，
# 所以打包中途被打断时不会留下指纹 → 下次 -CheckStale 判"过期"，自动重打。
# 指纹随运行时目录一起进安装包，装好的程序也能查到"自己是哪份代码打的"。
$fp = Get-SourceFingerprint
$gitHead = (Invoke-Native { git -C $Root rev-parse --short HEAD 2>$null })
$gitDirty = [bool](Invoke-Native { git -C $Root status --porcelain -- scripts requirements.txt 2>$null })
$manifest = [ordered]@{
    built_at          = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    git_head          = if ($gitHead) { "$gitHead" } else { 'unknown' }
    git_dirty_scripts = $gitDirty
    pip_freeze_sha256 = $fp.pip_freeze_sha256
    files             = $fp.files
}
[IO.File]::WriteAllText($ManifestPath, ($manifest | ConvertTo-Json -Depth 4),
    (New-Object System.Text.UTF8Encoding($false)))
Say ('  已写入源码指纹 source-manifest.json（' + $fp.files.Count + ' 个文件 + 依赖库，提交 ' + $manifest.git_head + '）') `
    ('  Wrote source fingerprint source-manifest.json (' + $fp.files.Count + ' files + packages, commit ' + $manifest.git_head + ')')

# ============================================================
#  阶段 4/4：冻结态冒烟（可选）
# ============================================================
if ($Smoke) {
    Write-Stage '[4/4] 冻结态冒烟测试（脱离 .venv）' '[4/4] Frozen smoke test - detached from .venv'
    Write-Host ''
    Say '  ① 自检（import + EPSG 转换 + GDAL 驱动）：' '  [1] Self-test: import + EPSG transform + GDAL drivers:'
    Invoke-Native { & $OutExe --self-test }
    $rc = $LASTEXITCODE
    if ($rc -ne 0) {
        Say ('  [失败] --self-test 退出码 ' + $rc) ('  [FAIL] --self-test exit code ' + $rc)
        Say '  排查：PROJ_DATA / GDAL_DATA 没定位到 → 看输出里的 proj_dir / gdal_dir' '  Check: PROJ_DATA / GDAL_DATA not located - see proj_dir / gdal_dir in the output'
        exit 1
    }
    Say '  [通过] 自检 OK' '  [PASS] self-test OK'
    Write-Host ''
    Say '  ② 瓦片服务 /meta（另起进程，5 秒后自动结束）：' '  [2] Tile service /meta - separate process, auto-stops after 5 seconds:'
    # 执行单 13.2：服务要求会话令牌，经环境变量传入（子进程继承），请求头带上
    $env:FGD_TOKEN = [guid]::NewGuid().ToString('N')
    # 冻结态的"自动探测影像"只看运行时目录与 D:\WGR\，仓库里的影像必须用 --source 显式传入，
    # 否则服务找不到影像直接退出，/meta 报"无法连接"（2026-12-02 在 MSI 上踩到）。
    # 影像 12-01 由 WGR17-002.tif 改名为 WGR17.tif，两个名字都认。
    # 2026-12-04 起原始数据按区块分子文件夹（drone data\WGR17\），先找子文件夹，再找旧的平铺放法。
    $DataRoot = Join-Path $Root 'drone data'
    $Img = @('WGR17\WGR17.tif', 'WGR17.tif', 'WGR17-002.tif') | ForEach-Object { Join-Path $DataRoot $_ } |
        Where-Object { Test-Path $_ } | Select-Object -First 1
    # ②③ 都在临时目录里跑：冻结态的数据根 = **当前目录**，sidecar 的相对路径（output/<job>/、
    # 缓存）也按当前目录解析。只设 FGD_DATA_ROOT 不够 —— 12-02 第一次修时就因此把
    # output/smoke-frozen/ 写进了仓库。与 Rust 启动打包运行时的方式一致：cwd 与 FGD_DATA_ROOT 同指数据根。
    $SmokeRoot = Join-Path $env:TEMP ('fgd-smoke-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Force $SmokeRoot | Out-Null
    $prevRoot = $env:FGD_DATA_ROOT
    $env:FGD_DATA_ROOT = $SmokeRoot
    if (-not $Img) {
        Say '  [跳过] drone data\WGR17\ 与 drone data 下都找不到 WGR17.tif / WGR17-002.tif' '  [skip] WGR17.tif / WGR17-002.tif not found under drone data\WGR17\ or drone data'
    } else {
        $srvArgs = @('--run-tile-server', '--port', '8799', '--source', ('"' + $Img + '"'))
        $srv = Start-Process -FilePath $OutExe -ArgumentList $srvArgs -WorkingDirectory $SmokeRoot -PassThru -WindowStyle Hidden
        Start-Sleep -Seconds 6
        $metaOk = $false
        try {
            $meta = Invoke-RestMethod -Uri 'http://127.0.0.1:8799/meta' -TimeoutSec 20 -Headers @{ 'X-FGD-Token' = $env:FGD_TOKEN }
            $metaOk = [bool]$meta.ok
            Say ('  [通过] /meta ok=' + $meta.ok + '  金字塔=' + $meta.has_overviews + '  中心=' + ($meta.center -join ',')) ('  [PASS] /meta ok=' + $meta.ok + '  overviews=' + $meta.has_overviews + '  center=' + ($meta.center -join ','))
        } catch {
            Say ('  [失败] /meta 请求失败：' + $_.Exception.Message) ('  [FAIL] /meta request failed: ' + $_.Exception.Message)
        } finally {
            if ($srv -and -not $srv.HasExited) { Stop-Process -Id $srv.Id -Force }
        }
        if (-not $metaOk) { $env:FGD_DATA_ROOT = $prevRoot; exit 1 }
    }
    Write-Host ''
    Say '  ③ 多进程检测（--workers 2 + ROI + limit 4）：' '  [3] Multi-process detection: --workers 2 + ROI + limit 4:'
    Say '     需要 data 目录里有影像；没有就跳过。' '     Needs an image under the data directory; skipped if absent.'
    if ($Img) {
        # ⚠️ 参数走文件（--params-file），不走 --params-json：Windows PowerShell 5.1 把字符串传给原生程序时
        #    会吞掉 JSON 里的双引号，sidecar 收到的不是合法 JSON（E1002）。
        $ParamFile = Join-Path $SmokeRoot 'params.json'
        $params = @{
            input = $Img
            job = 'smoke-frozen'
            method = 'structural'
            workers = 2
            limit = 4
            force = $true
        } | ConvertTo-Json -Compress
        [IO.File]::WriteAllText($ParamFile, $params, (New-Object System.Text.UTF8Encoding($false)))
        Push-Location $SmokeRoot
        try {
            Invoke-Native { & $OutExe --params-file $ParamFile 2>$null } | Select-String '"event": "result"|"event": "error"'
            $rc = $LASTEXITCODE
        } finally {
            Pop-Location
            $env:FGD_DATA_ROOT = $prevRoot
        }
        if ($rc -eq 0) {
            Say ('  [通过] 冻结态多进程检测 exit 0（产物在 ' + $SmokeRoot + '）') ('  [PASS] frozen multi-process detection exit 0 (output in ' + $SmokeRoot + ')')
        } else {
            Say ('  [失败] 冻结态检测退出码 ' + $rc) ('  [FAIL] frozen detection exit code ' + $rc)
            exit 1
        }
    } else {
        $env:FGD_DATA_ROOT = $prevRoot
        Say ('  [跳过] drone data\WGR17\ 与 drone data 下都找不到 WGR17.tif / WGR17-002.tif') ('  [skip] WGR17.tif / WGR17-002.tif not found under drone data\WGR17\ or drone data')
    }
}

Write-Host ''
Write-Host '  ===================================================='
Say '   完成。下一步：' '   Done. Next steps:'
Say '     · 桌面端开发：1. 启动桌面端.bat' '     - Desktop development: 1. 启动桌面端.bat'
Say '     · 出安装包：  2. 构建安装包.bat' '     - Build installer:     2. 构建安装包.bat'
Write-Host '  ===================================================='
Write-Host ''
