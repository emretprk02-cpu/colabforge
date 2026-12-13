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
$LaunchVbs = Join-Path $RootDir "ColabForge.vbs"
$IconPath = Join-Path $RootDir "apps\desktop\src-tauri\icons\icon.ico"
$WScriptExe = Join-Path $env:WINDIR "System32\wscript.exe"
$PowerShellExe = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"

if (-not (Test-Path -LiteralPath $LaunchScript -PathType Leaf)) {
    throw "Missing launcher script: $LaunchScript"
}
if (-not (Test-Path -LiteralPath $IconPath -PathType Leaf)) {
    throw "Missing ColabForge icon: $IconPath"
}
if (-not (Test-Path -LiteralPath $PowerShellExe -PathType Leaf)) {
    throw "Windows PowerShell executable not found at $PowerShellExe"
}

if (Test-Path -LiteralPath $BootstrapScript -PathType Leaf) {
    . $BootstrapScript
    Unblock-ProjectFiles -RootDir $RootDir
} elseif (-not $ShortcutsOnly) {
    throw "Missing bootstrap script: $BootstrapScript"
}

if (-not $ShortcutsOnly) {
    [void](Ensure-ProjectDependencies -RootDir $RootDir -VerboseProgress -BuildWeb)
}

$WshShell = New-Object -ComObject WScript.Shell

function New-ColabForgeShortcut([string]$ShortcutPath) {
    $parent = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $shortcut = $WshShell.CreateShortcut($ShortcutPath)
    if ((Test-Path -LiteralPath $WScriptExe -PathType Leaf) -and (Test-Path -LiteralPath $LaunchVbs -PathType Leaf)) {
        $shortcut.TargetPath = $WScriptExe
        $shortcut.Arguments = "//B //NoLogo `"$LaunchVbs`""
    } else {
        $shortcut.TargetPath = $PowerShellExe
        $shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$LaunchScript`""
    }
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
