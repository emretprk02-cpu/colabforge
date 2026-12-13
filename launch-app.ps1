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

if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}
if (-not (Test-Path -LiteralPath $BootstrapScript -PathType Leaf)) {
    throw "Missing runtime bootstrap script: $BootstrapScript"
}
. $BootstrapScript
Unblock-ProjectFiles -RootDir $RootDir

function Test-PortInUse([int]$Port) {
    try {
        $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
        foreach ($ep in @($listeners)) {
            if ($null -ne $ep -and $ep.Port -eq $Port) {
                return $true
            }
        }
    } catch {
    }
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

function Find-FreeWebPort([int]$StartPort = 3000, [int]$EndPort = 3100, [int]$ExcludePort = 8000) {
    for ($p = $StartPort; $p -le $EndPort; $p++) {
        if ($p -eq $ExcludePort) { continue }
        if (-not (Test-PortInUse -Port $p)) {
            return $p
        }
    }
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        $ephemeral = $null
        $chosen = $null
        try {
            $ephemeral = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
            $ephemeral.Start()
            $chosen = ([System.Net.IPEndPoint]$ephemeral.LocalEndpoint).Port
        } catch {
            $chosen = $null
        } finally {
            if ($null -ne $ephemeral) {
                try { $ephemeral.Stop() } catch { }
            }
        }
        if ($null -ne $chosen -and $chosen -ne $ExcludePort -and -not (Test-PortInUse -Port $chosen)) {
            return [int]$chosen
        }
    }
    throw "No free TCP port could be allocated for the ColabForge UI."
}

function Test-BackendHealthy([int]$Port) {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2 -ErrorAction Stop
        return ($resp.status -eq "ok" -and $resp.service -eq "colab-agent-ide-backend")
    } catch {
        return $false
    }
}

function Test-FrontendHealthy([int]$Port) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/login" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($resp.StatusCode -eq 200 -and ($resp.Content -cmatch "ColabForge|Colab Agent")) {
            return $true
        }
    } catch {
    }
    return $false
}

function Test-BackendAllowsOrigin([int]$Port, [string]$Origin) {
    try {
        $headers = @{
            "Origin" = $Origin
            "Access-Control-Request-Method" = "GET"
        }
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -Method Options -Headers $headers -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        $allowOrigin = $resp.Headers["Access-Control-Allow-Origin"]
        if ($allowOrigin -and (($allowOrigin -eq $Origin) -or ($allowOrigin -eq "*"))) {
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
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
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
        $prevEAP = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $netstatLines = & netstat.exe -ano 2>$null
            $fallbackPid = $null
            foreach ($line in $netstatLines) {
                if ($line -match "^\s*\S+\s+\S+:$Port\s+(\S+)\s+\S+\s+(\d+)\s*$") {
                    $foreignAddr = $Matches[1]
                    $candidatePid = [int]$Matches[2]
                    if ($foreignAddr -match '^(0\.0\.0\.0:0|\[::\]:0|\*:\*)$') {
                        $owningPid = $candidatePid
                        break
                    }
                    if (-not $fallbackPid) {
                        $fallbackPid = $candidatePid
                    }
                }
            }
            if (-not $owningPid -and $fallbackPid) {
                $owningPid = $fallbackPid
            }
        } catch {
        } finally {
            $ErrorActionPreference = $prevEAP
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

function Test-HasVisibleAppProfileWindow([string]$ProfileDir) {
    $wmiProcs = @(Get-AppProfileBrowserProcesses -ProfileDir $ProfileDir)
    if ($wmiProcs.Count -eq 0) { return $false }
    $pids = @()
    foreach ($wp in $wmiProcs) {
        if ($null -ne $wp.ProcessId) {
            $pids += [int]$wp.ProcessId
        }
    }
    if ($pids.Count -eq 0) { return $false }
    $visible = @(Get-Process -Id $pids -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero })
    return ($visible.Count -gt 0)
}

function Stop-ProcessTree([System.Diagnostics.Process]$ProcessObj) {
    if ($null -eq $ProcessObj) { return }
    try {
        if ($ProcessObj.HasExited) { return }
    } catch {
        return
    }
    $taskkillExe = Join-Path $env:WINDIR "System32\taskkill.exe"
    if (Test-Path -LiteralPath $taskkillExe -PathType Leaf) {
        try {
            Start-Process -FilePath $taskkillExe `
                -ArgumentList @("/PID", "$($ProcessObj.Id)", "/T", "/F") `
                -WindowStyle Hidden `
                -Wait `
                -ErrorAction SilentlyContinue | Out-Null
        } catch {
        }
    }
    try {
        if (-not $ProcessObj.HasExited) {
            Stop-Process -Id $ProcessObj.Id -Force -ErrorAction SilentlyContinue
        }
    } catch {
    }
}

$StartedBackendProc = $null
$StartedFrontendProc = $null

try {
    $BackendPort = 8000
    $WebPort = $null

    $bootstrapMutex = New-Object System.Threading.Mutex($false, "Local\ColabForgeBootstrapLock")
    $hasMutex = $false
    try {
        try {
            $hasMutex = $bootstrapMutex.WaitOne([TimeSpan]::FromMinutes(10))
        } catch [System.Threading.AbandonedMutexException] {
            $hasMutex = $true
        }
        if (-not $hasMutex) {
            throw "Timed out waiting for another ColabForge launch to complete."
        }

        # 1. Ensure .env is created/migrated (live Auth Proxy URL by default)
        Ensure-BackendEnv -RootDir $RootDir
        Import-DotEnv $BackendEnv
        Import-DotEnv $RootEnv
        if (-not $env:AUTH_PROXY_URL -or $env:AUTH_PROXY_URL -eq "https://auth.colab-agent.workers.dev") {
            $env:AUTH_PROXY_URL = "https://auth-proxy-steel.vercel.app"
        }

        foreach ($candidatePort in 3000..3050) {
            if ($candidatePort -eq $BackendPort) { continue }
            if ((Test-PortInUse -Port $candidatePort) -and (Test-FrontendHealthy -Port $candidatePort)) {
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

        # 2. Fast-path when .venv, node_modules, production .next/BUILD_ID, and Node.js are ready
        $FastVenvPython = Join-Path $BackendDir ".venv\Scripts\python.exe"
        $FastNextBin = Join-Path $WebDir "node_modules\.bin\next.cmd"
        $BuildIdPath = Join-Path $WebDir ".next\BUILD_ID"
        $Deps = $null
        if (-not $BackendHealthy -or -not $FrontendHealthy) {
            $FastNpmCmd = $null
            if (
                (Test-Path -LiteralPath $FastVenvPython -PathType Leaf) -and
                (Test-Path -LiteralPath $FastNextBin -PathType Leaf) -and
                (Test-Path -LiteralPath $BuildIdPath -PathType Leaf)
            ) {
                $FastNpmCmd = Find-RealNode
            }
            if ($FastNpmCmd) {
                $Deps = @{ VenvPython = $FastVenvPython; NpmCmd = $FastNpmCmd }
            } else {
                $Deps = Ensure-ProjectDependencies -RootDir $RootDir
            }
        }

        # 3. Start backend silently if not already healthy
        if (-not $BackendHealthy) {
            if (Test-PortInUse -Port $BackendPort) {
                $conflict = Get-ListeningPortProcessInfo -Port $BackendPort
                throw "Port $BackendPort is already in use by '$($conflict.Name)' (PID $($conflict.Pid)). Close it and relaunch ColabForge."
            }

            if ($null -eq $WebPort) {
                $WebPort = Find-FreeWebPort -StartPort 3000 -EndPort 3100 -ExcludePort $BackendPort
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
                $WebPort = Find-FreeWebPort -StartPort 3000 -EndPort 3100 -ExcludePort $BackendPort
            }

            if ($BackendHealthy) {
                $targetOrigin = "http://127.0.0.1:$WebPort"
                $corsAllowed = Test-BackendAllowsOrigin -Port $BackendPort -Origin $targetOrigin
                if (-not $corsAllowed) {
                    $warnMsg = "WARNING: Reusing already-running backend on port $BackendPort while starting frontend on port $WebPort. Backend CORS is not configured for $targetOrigin; API requests from the UI may fail unless backend is restarted or ALLOWED_ORIGINS includes $targetOrigin."
                    Write-Warning $warnMsg
                    try {
                        [System.IO.File]::AppendAllText((Join-Path $LogDir "launcher-warning.log"), "$warnMsg`r`n", [System.Text.UTF8Encoding]::new($false))
                    } catch {
                    }
                }
            }

            $env:NEXT_PUBLIC_API_URL = "http://127.0.0.1:$BackendPort"
            $env:NEXT_PUBLIC_WS_URL = "ws://127.0.0.1:$BackendPort/ws/agent"
            $NextBin = Join-Path $WebDir "node_modules\.bin\next.cmd"
            $NextSubcommand = if (Test-Path -LiteralPath $BuildIdPath -PathType Leaf) { "start" } else { "dev" }
            $StartedFrontendProc = Start-Process -FilePath $NextBin `
                -ArgumentList @($NextSubcommand, "--hostname", "127.0.0.1", "--port", "$WebPort") `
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
    } finally {
        if ($hasMutex) {
            try { $bootstrapMutex.ReleaseMutex() } catch { }
        }
        $bootstrapMutex.Dispose()
    }

    # 5. Open dedicated frameless app window (zero browser tabs/address bar)
    $AppUrl = "http://127.0.0.1:$WebPort"
    $BrowserExe = Find-AppBrowserExecutable
    if ($BrowserExe) {
        $ProfileDir = Join-Path $env:LOCALAPPDATA "ColabForge\AppProfile"
        if (-not (Test-Path -LiteralPath $ProfileDir)) {
            New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
        }
        $AppProc = Start-Process -FilePath $BrowserExe `
            -ArgumentList @(
                "--app=$AppUrl",
                "--user-data-dir=`"$ProfileDir`"",
                "--window-size=1440,920",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-mode",
                "--disable-features=msEdgeSidebarV2"
            ) `
            -PassThru
        $windowSeen = $false
        for ($i = 0; $i -lt 20; $i++) {
            if (Test-HasVisibleAppProfileWindow -ProfileDir $ProfileDir) {
                $windowSeen = $true
                break
            }
            Start-Sleep -Milliseconds 500
        }
        $noWindowCount = 0
        while ($true) {
            $hasVisibleWindow = Test-HasVisibleAppProfileWindow -ProfileDir $ProfileDir
            if ($hasVisibleWindow) {
                $windowSeen = $true
                $noWindowCount = 0
            } elseif ($windowSeen) {
                $noWindowCount++
                if ($noWindowCount -ge 2) {
                    break
                }
            } elseif ($null -eq $AppProc -or $AppProc.HasExited) {
                break
            }
            Start-Sleep -Seconds 2
        }
    } else {
        Start-Process $AppUrl
        if ($null -ne $StartedBackendProc -or $null -ne $StartedFrontendProc) {
            $hasConsoleWindow = $false
            try {
                $currentProc = Get-Process -Id $PID -ErrorAction SilentlyContinue
                if ($null -ne $currentProc -and $currentProc.MainWindowHandle -ne [IntPtr]::Zero) {
                    $hasConsoleWindow = $true
                }
            } catch {
            }
            if ($hasConsoleWindow) {
                Write-Host "[ColabForge] Running at $AppUrl in your default browser." -ForegroundColor Cyan
                Write-Host "[ColabForge] Keep this window open; press Ctrl+C to stop ColabForge servers." -ForegroundColor Gray
                while ($true) {
                    $backendAlive = ($null -ne $StartedBackendProc -and -not $StartedBackendProc.HasExited)
                    $frontendAlive = ($null -ne $StartedFrontendProc -and -not $StartedFrontendProc.HasExited)
                    if (-not $backendAlive -and -not $frontendAlive) {
                        break
                    }
                    Start-Sleep -Seconds 2
                }
            } else {
                try {
                    $wshInfo = New-Object -ComObject WScript.Shell
                    [void]$wshInfo.Popup("ColabForge is running in your default browser at $AppUrl.`r`n`r`nClick OK when you want to stop the ColabForge background servers.", 0, "ColabForge", 64)
                } catch {
                    while ($true) {
                        $backendAlive = ($null -ne $StartedBackendProc -and -not $StartedBackendProc.HasExited)
                        $frontendAlive = ($null -ne $StartedFrontendProc -and -not $StartedFrontendProc.HasExited)
                        if (-not $backendAlive -and -not $frontendAlive) {
                            break
                        }
                        Start-Sleep -Seconds 2
                    }
                }
            }
        }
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
        Stop-ProcessTree -ProcessObj $proc
    }
}
