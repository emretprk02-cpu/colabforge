#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Bootstraps Python 3.12, Node.js 22, dependencies, and ColabForge.lnk shortcuts.
.PARAMETER ProjectOnly
    Creates only the shortcut inside the project root folder (skips Desktop and Start Menu).
.PARAMETER ShortcutsOnly
    Skips runtime/dependency installation and only writes shortcuts.
#>

[CmdletBinding()]
param(
    [switch]$ProjectOnly,
    [switch]$ShortcutsOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BootstrapScript = Join-Path $RootDir "scripts\bootstrap-runtime.ps1"
$VbsPath = Join-Path $RootDir "ColabForge.vbs"
$IconPath = Join-Path $RootDir "apps\desktop\src-tauri\icons\icon.ico"

if (-not (Test-Path $VbsPath)) {
    throw "Missing launcher script: $VbsPath"
}
if (-not (Test-Path $IconPath)) {
    throw "Missing ColabForge icon: $IconPath"
}

if (-not $ShortcutsOnly) {
    if (-not (Test-Path $BootstrapScript)) {
        throw "Missing bootstrap script: $BootstrapScript"
    }
    . $BootstrapScript
    [void](Ensure-ProjectDependencies -RootDir $RootDir -VerboseProgress)
}

$WshShell = New-Object -ComObject WScript.Shell

function New-ColabForgeShortcut([string]$ShortcutPath) {
    $parent = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $shortcut = $WshShell.CreateShortcut($ShortcutPath)
    $shortcut.TargetPath = "$env:WINDIR\System32\wscript.exe"
    $shortcut.Arguments = "//B `"$VbsPath`""
    $shortcut.WorkingDirectory = $RootDir
    $shortcut.IconLocation = "$IconPath,0"
    $shortcut.Description = "ColabForge - GPU AI Coding IDE"
    $shortcut.WindowStyle = 1
    $shortcut.Save()
    Write-Host "[ColabForge] Shortcut created: $ShortcutPath" -ForegroundColor Cyan
}

$ProjectShortcut = Join-Path $RootDir "ColabForge.lnk"
New-ColabForgeShortcut -ShortcutPath $ProjectShortcut

if (-not $ProjectOnly) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $StartMenuDir = Join-Path ([Environment]::GetFolderPath("Programs")) "ColabForge"
    if ($DesktopDir) {
        New-ColabForgeShortcut -ShortcutPath (Join-Path $DesktopDir "ColabForge.lnk")
    }
    if ($StartMenuDir) {
        New-ColabForgeShortcut -ShortcutPath (Join-Path $StartMenuDir "ColabForge.lnk")
    }
}
