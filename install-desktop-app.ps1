#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Creates ColabForge.lnk shortcuts with the custom ColabForge desktop icon.
.PARAMETER ProjectOnly
    Creates only the shortcut inside the project root folder (skips Desktop and Start Menu).
#>

[CmdletBinding()]
param(
    [switch]$ProjectOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VbsPath = Join-Path $RootDir "ColabForge.vbs"
$IconPath = Join-Path $RootDir "apps\desktop\src-tauri\icons\icon.ico"

if (-not (Test-Path $VbsPath)) {
    throw "Missing launcher script: $VbsPath"
}
if (-not (Test-Path $IconPath)) {
    throw "Missing ColabForge icon: $IconPath"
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
