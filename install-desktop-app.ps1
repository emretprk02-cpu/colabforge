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
$LaunchScript = Join-Path $RootDir "launch-app.ps1"
$IconPath = Join-Path $RootDir "apps\desktop\src-tauri\icons\icon.ico"

if (-not (Test-Path $LaunchScript)) {
    throw "Missing launcher script: $LaunchScript"
}
if (-not (Test-Path $IconPath)) {
    throw "Missing ColabForge icon: $IconPath"
}

if (Test-Path $BootstrapScript) {
    . $BootstrapScript
    Unblock-ProjectFiles -RootDir $RootDir
} elseif (-not $ShortcutsOnly) {
    throw "Missing bootstrap script: $BootstrapScript"
}

if (-not $ShortcutsOnly) {
    [void](Ensure-ProjectDependencies -RootDir $RootDir -VerboseProgress)
}

$WshShell = New-Object -ComObject WScript.Shell

function New-ColabForgeShortcut([string]$ShortcutPath) {
    $parent = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $shortcut = $WshShell.CreateShortcut($ShortcutPath)
    $shortcut.TargetPath = "$env:WINDIR\System32\WindowsPowerShell\v1.0\powershell.exe"
    $shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$LaunchScript`""
    $shortcut.WorkingDirectory = $RootDir
    $shortcut.IconLocation = "$IconPath,0"
    $shortcut.Description = "ColabForge - GPU AI Coding IDE"
    $shortcut.WindowStyle = 7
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
