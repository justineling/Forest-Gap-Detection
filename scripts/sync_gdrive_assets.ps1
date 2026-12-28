<#
.SYNOPSIS
    从本机挂载的 Google Drive 同步项目未入库资产（大影像、小苗 GPS KML、YOLO26 权重与基线）。

.DESCRIPTION
    换新电脑克隆仓库后运行，按 AGENTS.md「换新电脑」映射表自动把 Google Drive
    中 `Forest Gap Detection/` 的文件复制到仓库对应目录：
      1. yolo26-palm/           -> models/yolo26-palm/（必需：YOLO26 默认视觉引擎权重）
      2. WGR/GPS Point/         -> drone data/GPS Point/（现场小苗 GPS KML）
      3. output/_baseline/      -> output/_baseline/（跳过已受 git 跟踪的 validation-*.json 与 baseline-fingerprint.json）
      4. WGR/WGR Block 15 & 17/ -> drone data/WGR15/ & WGR17/（加 -SkipImages 可先跳过 11 GB 原图）
      5. output/wgr15 & wgr17/  -> output/wgr15/ & wgr17/（加 -IncludeDerived 时同步可选 CHM/掩膜）

    默认幂等跳过同名且大小一致的已有文件；加 -DryRun 只预览不复制。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sync_gdrive_assets.ps1 -DryRun

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sync_gdrive_assets.ps1 -DriveRoot "G:\My Drive\Forest Gap Detection"
#>
#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$DriveRoot = '',
    [switch]$SkipImages,
    [switch]$IncludeDerived,
    [switch]$Force,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot

# 1. 自动探测本地 Google Drive 挂载目录
if ([string]::IsNullOrWhiteSpace($DriveRoot)) {
    $candidates = @(
        'G:\My Drive\Forest Gap Detection',
        'G:\我的云端硬盘\Forest Gap Detection',
        'H:\My Drive\Forest Gap Detection',
        'H:\我的云端硬盘\Forest Gap Detection'
    )
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c) {
            $DriveRoot = $c
            break
        }
    }
}

if ([string]::IsNullOrWhiteSpace($DriveRoot) -or -not (Test-Path -LiteralPath $DriveRoot)) {
    Write-Host '[错误] 未找到挂载的 Google Drive 目录 "Forest Gap Detection"。' -ForegroundColor Red
    Write-Host '       请先登录 Google Drive 桌面版（仅连云端硬盘，勿选本机同步），或显式传入：' -ForegroundColor Yellow
    Write-Host '       powershell -NoProfile -ExecutionPolicy Bypass -File scripts\sync_gdrive_assets.ps1 -DriveRoot "<盘符>:\My Drive\Forest Gap Detection"' -ForegroundColor Yellow
    exit 1
}

Write-Host "源目录：$DriveRoot" -ForegroundColor Cyan
Write-Host "目标库：$RepoRoot" -ForegroundColor Cyan
if ($DryRun) { Write-Host '[预览模式 -DryRun：不会写入任何文件]' -ForegroundColor Yellow }

$GitProtectedBaseline = @(
    'baseline-fingerprint.json',
    'validation-sample-150.json',
    'validation-gt-150.json',
    'validation-sample-exam-90.json',
    'validation-gt-exam-90.json'
)

function Sync-Folder {
    param(
        [string]$SrcRel,
        [string]$DstRel,
        [string[]]$SkipNames = @()
    )
    $src = Join-Path $DriveRoot $SrcRel
    $dst = Join-Path $RepoRoot $DstRel
    if (-not (Test-Path -LiteralPath $src)) {
        Write-Host "  [跳过] 云端缺少 $SrcRel" -ForegroundColor Yellow
        return
    }
    $files = Get-ChildItem -LiteralPath $src -File
    if (-not $files) {
        Write-Host "  [跳过] $SrcRel 为空" -ForegroundColor DarkGray
        return
    }
    if (-not $DryRun -and -not (Test-Path -LiteralPath $dst)) {
        New-Item -ItemType Directory -Path $dst -Force | Out-Null
    }
    $copied = 0
    $skipped = 0
    foreach ($f in $files) {
        if ($SkipNames -contains $f.Name) {
            Write-Host "    [保留Git] $DstRel\$($f.Name)" -ForegroundColor DarkGray
            $skipped++
            continue
        }
        $target = Join-Path $dst $f.Name
        if (-not $Force -and (Test-Path -LiteralPath $target)) {
            $existing = Get-Item -LiteralPath $target
            if ($existing.Length -eq $f.Length) {
                $skipped++
                continue
            }
        }
        $mb = [Math]::Round($f.Length / 1MB, 2)
        if ($DryRun) {
            Write-Host "    [预览] $SrcRel\$($f.Name) -> $DstRel\ ($mb MB)" -ForegroundColor Gray
        } else {
            Write-Host "    [复制] $SrcRel\$($f.Name) -> $DstRel\ ($mb MB)" -ForegroundColor Green
            Copy-Item -LiteralPath $f.FullName -Destination $target -Force
        }
        $copied++
    }
    Write-Host "  [完成] $DstRel（复制 $copied，跳过 $skipped）" -ForegroundColor Cyan
}

# 2. 核心必需：YOLO26 模型权重、GPS 小苗 KML、冻结基线
Sync-Folder -SrcRel 'yolo26-palm' -DstRel 'models\yolo26-palm'
Sync-Folder -SrcRel 'WGR\GPS Point' -DstRel 'drone data\GPS Point'
Sync-Folder -SrcRel 'output\_baseline' -DstRel 'output\_baseline' -SkipNames $GitProtectedBaseline

# 3. 原始航测影像（约 11 GB，可加 -SkipImages 跳过）
if (-not $SkipImages) {
    Sync-Folder -SrcRel 'WGR\WGR Block 15' -DstRel 'drone data\WGR15'
    Sync-Folder -SrcRel 'WGR\WGR Block 17' -DstRel 'drone data\WGR17'
} else {
    Write-Host '  [跳过] 已指定 -SkipImages，跳过 WGR15 / WGR17 原始影像' -ForegroundColor DarkGray
}

# 4. 可选预处理 CHM / 掩膜（加 -IncludeDerived 时同步）
if ($IncludeDerived) {
    Sync-Folder -SrcRel 'output\wgr15' -DstRel 'output\wgr15'
    Sync-Folder -SrcRel 'output\wgr17' -DstRel 'output\wgr17'
}

# 5. 关键文件 SHA-256 核对（与 Google Drive 先看这里.txt 对齐）
if (-not $DryRun) {
    Write-Host ''
    Write-Host '关键资产校验：' -ForegroundColor Cyan
    $checks = @(
        @{ Rel = 'models\yolo26-palm\best.onnx'; Prefix = '87b9d0c6bf49' },
        @{ Rel = 'models\yolo26-palm\best.pt';   Prefix = '63df6c89a351' },
        @{ Rel = 'drone data\GPS Point\20261124_WGR_Tree.kml'; Prefix = '304086577c11' }
    )
    foreach ($ck in $checks) {
        $p = Join-Path $RepoRoot $ck.Rel
        if (Test-Path -LiteralPath $p) {
            $h = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower().Substring(0, 12)
            if ($h -eq $ck.Prefix) {
                Write-Host "  [ OK ] $($ck.Rel) (SHA12=$h)" -ForegroundColor Green
            } else {
                Write-Host "  [警告] $($ck.Rel) SHA12=$h（预期 $($ck.Prefix)，请核对是否为新版）" -ForegroundColor Yellow
            }
        } else {
            Write-Host "  [缺失] $($ck.Rel)" -ForegroundColor Red
        }
    }
}
