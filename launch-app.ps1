#!/usr/bin/env pwsh
<#
.SYNOPSIS
    ColabForge - Native Standalone Application Launcher (No Browser Tabs/Address Bar).
.DESCRIPTION
    Auto-bootstraps Python 3.12, Node.js 22, .env, .venv, and node_modules if missing,
    starts the FastAPI backend and Next.js frontend silently (reusing healthy instances),
    and opens ColabForge in a dedicated frameless app window.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendDir = Join-Path $RootDir "backend"
$WebDir = Join-Path $RootDir "apps\web"
$LogDir = Join-Path $RootDir ".logs"
$RootEnv = Join-Path $RootDir ".env"
$BackendEnv = Join-Path $BackendDir ".env"
$BootstrapScript = Join-Path $RootDir "scripts\bootstrap-runtime.ps1"

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
if (-not (Test-Path $BootstrapScript)) {
    throw "Missing runtime bootstrap script: $BootstrapScript"
}
. $BootstrapScript
Unblock-ProjectFiles -RootDir $RootDir

function Test-PortInUse([int]$Port) {
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
        $listener.Start()
        return $false
    } catch {
        return $true
    } finally {
        if ($null -ne $listener) {
            try { $listener.Stop() } catch { }
        }
    }
}

function Test-BackendHealthy([int]$Port) {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -ErrorAction Stop
        return ($resp.status -eq "ok")
    } catch {
        return $false
    }
}

function Test-FrontendHealthy([int]$Port) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/login" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($resp.StatusCode -eq 200 -and ($resp.Content -match "ColabForge|Colab Agent")) {
            return $true
        }
    } catch {
    }
    return $false
}

function Find-AppBrowserExecutable {
    $candidates = @(
        "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "C:\Program Files\Google\Chrome\Application\chrome.exe",
        "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
    )
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Microsoft\Edge\Application\msedge.exe")
        $candidates += (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe")
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) { return $candidate }
    }
    return $null
}

function Get-ListeningPortProcessInfo([int]$Port) {
    $owningPid = $null
    if (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue) {
        try {
            $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($conn -and $conn.OwningProcess) {
                $owningPid = [int]$conn.OwningProcess
            }
        } catch {
        }
    }
    if (-not $owningPid) {
        try {
            $netstatLines = & netstat.exe -ano 2>$null
            foreach ($line in $netstatLines) {
                if ($line -match "^\s*TCP\s+\S+:$Port\s+\S+\s+LISTENING\s+(\d+)\s*$") {
                    $owningPid = [int]$Matches[1]
                    break
                }
            }
        } catch {
        }
    }
    $procName = "unknown"
    if ($owningPid) {
        try {
            $p = Get-Process -Id $owningPid -ErrorAction SilentlyContinue
            if ($p -and $p.ProcessName) {
                $procName = $p.ProcessName
            }
        } catch {
        }
    } else {
        $owningPid = "unknown"
    }
    return @{
        Pid  = $owningPid
        Name = $procName
    }
}

function Get-AppProfileBrowserProcesses([string]$ProfileDir) {
    if ([string]::IsNullOrWhiteSpace($ProfileDir)) { return @() }
    $procs = $null
    try {
        if (Get-Command Get-CimInstance -ErrorAction SilentlyContinue) {
            $procs = Get-CimInstance -ClassName Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" -ErrorAction SilentlyContinue
        } else {
            $procs = Get-WmiObject -Class Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" -ErrorAction SilentlyContinue
        }
    } catch {
        try {
            $procs = Get-WmiObject -Class Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'" -ErrorAction SilentlyContinue
        } catch {
            $procs = @()
        }
    }
    $matched = @()
    foreach ($p in @($procs)) {
        if ($null -ne $p -and $p.CommandLine -and ($p.CommandLine.IndexOf($ProfileDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0)) {
            $matched += $p
        }
    }
    return $matched
}

$StartedBackendProc = $null
$StartedFrontendProc = $null

try {
    # 1. Ensure .env is created/migrated (live Auth Proxy URL by default)
    Ensure-BackendEnv -RootDir $RootDir
    Import-DotEnv $BackendEnv
    Import-DotEnv $RootEnv
    if (-not $env:AUTH_PROXY_URL -or $env:AUTH_PROXY_URL -eq "https://auth.colab-agent.workers.dev") {
        $env:AUTH_PROXY_URL = "https://auth-proxy-steel.vercel.app"
    }

    $BackendPort = 8000
    $WebPort = $null

    foreach ($candidatePort in 3000..3010) {
        if (Test-FrontendHealthy -Port $candidatePort) {
            $WebPort = $candidatePort
            break
        }
    }

    $BackendHealthy = Test-BackendHealthy -Port $BackendPort
    if (-not $BackendHealthy -and (Test-PortInUse -Port $BackendPort)) {
        $conflict = Get-ListeningPortProcessInfo -Port $BackendPort
        throw "Port $BackendPort is already in use by '$($conflict.Name)' (PID $($conflict.Pid)). Close it and relaunch ColabForge."
    }
    $FrontendHealthy = ($null -ne $WebPort)

    # 2. Bootstrap Python/Node/.venv/node_modules automatically if either service needs launching
    $Deps = $null
    if (-not $BackendHealthy -or -not $FrontendHealthy) {
        $Deps = Ensure-ProjectDependencies -RootDir $RootDir
    }

    # 3. Start backend silently if not already healthy
    if (-not $BackendHealthy) {
        if (Test-PortInUse -Port $BackendPort) {
            $conflict = Get-ListeningPortProcessInfo -Port $BackendPort
            throw "Port $BackendPort is already in use by '$($conflict.Name)' (PID $($conflict.Pid)). Close it and relaunch ColabForge."
        }

        if ($null -eq $WebPort) {
            foreach ($p in 3000..3010) {
                if (-not (Test-PortInUse -Port $p)) {
                    $WebPort = $p
                    break
                }
            }
            if ($null -eq $WebPort) { throw "No free port found between 3000 and 3010." }
        }

        $env:LOCAL_AUTH_CALLBACK_URL = "http://127.0.0.1:$BackendPort/auth/callback"
        $env:FRONTEND_ORIGIN = "http://127.0.0.1:$WebPort"
        $requiredOrigins = @(
            "http://127.0.0.1:$WebPort",
            "http://localhost:$WebPort",
            "tauri://localhost",
            "http://tauri.localhost"
        )
        $originList = New-Object System.Collections.Generic.List[string]
        if ($env:ALLOWED_ORIGINS) {
            foreach ($item in ($env:ALLOWED_ORIGINS -split ",")) {
                $trimmed = $item.Trim()
                if ($trimmed -and ($originList -notcontains $trimmed)) {
                    $originList.Add($trimmed)
                }
            }
        }
        foreach ($reqOrigin in $requiredOrigins) {
            if ($originList -notcontains $reqOrigin) {
                $originList.Add($reqOrigin)
            }
        }
        $env:ALLOWED_ORIGINS = ($originList -join ",")

        $StartedBackendProc = Start-Process -FilePath $Deps.VenvPython `
            -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "$BackendPort") `
            -WorkingDirectory $BackendDir `
            -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $LogDir "backend.log") `
            -RedirectStandardError (Join-Path $LogDir "backend.err.log") `
            -PassThru

        $backendReady = $false
        for ($i = 0; $i -lt 40; $i++) {
            if ($StartedBackendProc.HasExited) {
                throw "ColabForge backend failed to start. See .logs/backend.err.log."
            }
            if (Test-BackendHealthy -Port $BackendPort) {
                $backendReady = $true
                break
            }
            Start-Sleep -Milliseconds 500
        }
        if (-not $backendReady) {
            throw "Timed out waiting for ColabForge backend health check."
        }
    }

    # 4. Start Next.js frontend silently if not already serving ColabForge
    if (-not $FrontendHealthy) {
        if ($null -eq $WebPort) {
            foreach ($p in 3000..3010) {
                if (-not (Test-PortInUse -Port $p)) {
                    $WebPort = $p
                    break
                }
            }
            if ($null -eq $WebPort) { throw "No free port found between 3000 and 3010." }
        }

        $env:NEXT_PUBLIC_API_URL = "http://127.0.0.1:$BackendPort"
        $env:NEXT_PUBLIC_WS_URL = "ws://127.0.0.1:$BackendPort/ws/agent"
        $NextBin = Join-Path $WebDir "node_modules\.bin\next.cmd"
        $StartedFrontendProc = Start-Process -FilePath $NextBin `
            -ArgumentList @("dev", "--hostname", "127.0.0.1", "--port", "$WebPort") `
            -WorkingDirectory $WebDir `
            -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $LogDir "frontend.log") `
            -RedirectStandardError (Join-Path $LogDir "frontend.err.log") `
            -PassThru

        $webReady = $false
        for ($i = 0; $i -lt 240; $i++) {
            if ($StartedFrontendProc.HasExited) {
                throw "ColabForge UI failed to start. See .logs/frontend.err.log."
            }
            if (Test-FrontendHealthy -Port $WebPort) {
                $webReady = $true
                break
            }
            Start-Sleep -Milliseconds 500
        }
        if (-not $webReady) {
            throw "Timed out waiting for ColabForge UI on port $WebPort."
        }
    }

    # 5. Open dedicated frameless app window (zero browser tabs/address bar)
    $AppUrl = "http://127.0.0.1:$WebPort"
    $BrowserExe = Find-AppBrowserExecutable
    if ($BrowserExe) {
        $ProfileDir = Join-Path $env:LOCALAPPDATA "ColabForge\AppProfile"
        if (-not (Test-Path $ProfileDir)) {
            New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
        }
        $AppProc = Start-Process -FilePath $BrowserExe `
            -ArgumentList @(
                "--app=$AppUrl",
                "--user-data-dir=$ProfileDir",
                "--window-size=1440,920",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=msEdgeSidebarV2"
            ) `
            -PassThru
        for ($i = 0; $i -lt 16; $i++) {
            if (@(Get-AppProfileBrowserProcesses -ProfileDir $ProfileDir).Count -gt 0) {
                break
            }
            Start-Sleep -Milliseconds 500
        }
        while (($null -ne $AppProc -and -not $AppProc.HasExited) -or (@(Get-AppProfileBrowserProcesses -ProfileDir $ProfileDir).Count -gt 0)) {
            Start-Sleep -Seconds 2
        }
    } else {
        Start-Process $AppUrl
    }
} catch {
    $errText = "$($_.Exception.Message)`r`n$($_.ScriptStackTrace)"
    try {
        [System.IO.File]::WriteAllText((Join-Path $LogDir "launcher-error.log"), $errText, [System.Text.UTF8Encoding]::new($false))
    } catch {
    }
    try {
        $wsh = New-Object -ComObject WScript.Shell
        [void]$wsh.Popup("ColabForge startup error: $($_.Exception.Message)", 0, "ColabForge", 16)
    } catch {
    }
    throw
} finally {
    foreach ($proc in @($StartedFrontendProc, $StartedBackendProc)) {
        if ($null -ne $proc -and -not $proc.HasExited) {
            try {
                Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            } catch {
            }
        }
    }
}
