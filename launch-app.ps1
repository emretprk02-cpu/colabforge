#!/usr/bin/env pwsh
<#
.SYNOPSIS
    ColabForge - Native Standalone Application Launcher (No Browser Tabs/Address Bar).
.DESCRIPTION
    Starts the local FastAPI backend and Next.js frontend silently in the background
    (reusing healthy instances if already running) and opens ColabForge in a dedicated
    app-mode window without browser chrome, tabs, or address bar.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendDir = Join-Path $RootDir "backend"
$WebDir = Join-Path $RootDir "apps\web"
$LogDir = Join-Path $RootDir ".logs"
$RootEnv = Join-Path $RootDir ".env"
$RootEnvExample = Join-Path $RootDir ".env.example"
$BackendEnv = Join-Path $BackendDir ".env"
$BackendEnvExample = Join-Path $BackendDir ".env.example"

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

function New-UrlSafeRandomSecret([int]$ByteLength = 36) {
    $bytes = New-Object byte[] $ByteLength
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    return [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
}

function Initialize-EnvSecrets(
    [string]$TargetEnvPath,
    [string]$TemplatePath,
    [string]$SessionSecret,
    [string]$WatchdogSecret
) {
    $content = Get-Content -Path $TemplatePath -Raw -Encoding UTF8
    $content = [regex]::Replace(
        $content,
        '(?m)^SESSION_SECRET_KEY=replace-with-.*$',
        "SESSION_SECRET_KEY=$SessionSecret"
    )
    $content = [regex]::Replace(
        $content,
        '(?m)^WATCHDOG_SHARED_SECRET=replace-with-.*$',
        "WATCHDOG_SHARED_SECRET=$WatchdogSecret"
    )
    [System.IO.File]::WriteAllText($TargetEnvPath, $content, [System.Text.UTF8Encoding]::new($false))
}

function Import-DotEnv([string]$FilePath) {
    if (-not (Test-Path $FilePath)) { return }
    foreach ($line in Get-Content -Path $FilePath -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $idx = $trimmed.IndexOf("=")
        if ($idx -lt 1) { continue }
        $key = $trimmed.Substring(0, $idx).Trim()
        $val = $trimmed.Substring($idx + 1).Trim()
        if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
            if ($val.Length -ge 2) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        if ($key -and -not [Environment]::GetEnvironmentVariable($key, "Process")) {
            [Environment]::SetEnvironmentVariable($key, $val, "Process")
        }
    }
}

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
    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

# 1. Auto-detect Node.js & Python
$NpmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $NpmCmd) {
    foreach ($dir in @((Join-Path $env:LOCALAPPDATA "Programs\nodejs"), "C:\Program Files\nodejs")) {
        if ($dir -and (Test-Path (Join-Path $dir "npm.cmd"))) {
            $env:PATH = "$dir;$env:PATH"
            break
        }
    }
    $NpmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
}

$StartedBackendProc = $null
$StartedFrontendProc = $null

try {
    # 2. Initialize .env safely if missing (never overwrite existing backend/.env)
    $GeneratedSessionSecret = New-UrlSafeRandomSecret -ByteLength 36
    $GeneratedWatchdogSecret = New-UrlSafeRandomSecret -ByteLength 36
    if (-not (Test-Path $BackendEnv)) {
        if (Test-Path $RootEnv) {
            Copy-Item -Path $RootEnv -Destination $BackendEnv
        } elseif (Test-Path $BackendEnvExample) {
            Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $BackendEnvExample `
                -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        } elseif (Test-Path $RootEnvExample) {
            Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $RootEnvExample `
                -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        }
    }

    Import-DotEnv $BackendEnv
    Import-DotEnv $RootEnv

    $BackendPort = 8000
    $WebPort = $null

    foreach ($candidatePort in @(3000, 3001)) {
        if (Test-FrontendHealthy -Port $candidatePort) {
            $WebPort = $candidatePort
            break
        }
    }

    # 3. Start backend silently if not already healthy
    if (-not (Test-BackendHealthy -Port $BackendPort)) {
        $VenvDir = Join-Path $BackendDir ".venv"
        $VenvPython = Join-Path $VenvDir "Scripts\python.exe"
        if (-not (Test-Path $VenvPython)) {
            $SysPython = Get-Command python -ErrorAction SilentlyContinue
            if (-not $SysPython) { throw "Python 3.12+ is required to start ColabForge backend." }
            & $SysPython.Source -m venv $VenvDir
            & $VenvPython -m pip install --quiet -r (Join-Path $BackendDir "requirements.txt")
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

        $env:FRONTEND_ORIGIN = "http://localhost:$WebPort"
        $DefaultOrigins = "http://localhost:$WebPort,http://127.0.0.1:$WebPort,tauri://localhost,http://tauri.localhost"
        if (-not $env:ALLOWED_ORIGINS) {
            $env:ALLOWED_ORIGINS = $DefaultOrigins
        } elseif (-not $env:ALLOWED_ORIGINS.Contains("http://localhost:$WebPort")) {
            $env:ALLOWED_ORIGINS = "$($env:ALLOWED_ORIGINS),http://localhost:$WebPort,http://127.0.0.1:$WebPort"
        }

        $StartedBackendProc = Start-Process -FilePath $VenvPython `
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
    if ($null -eq $WebPort -or -not (Test-FrontendHealthy -Port $WebPort)) {
        if ($null -eq $WebPort) {
            foreach ($p in 3000..3010) {
                if (-not (Test-PortInUse -Port $p)) {
                    $WebPort = $p
                    break
                }
            }
            if ($null -eq $WebPort) { throw "No free port found between 3000 and 3010." }
        }

        if (-not $NpmCmd) { throw "Node.js 22+ (npm.cmd) is required to start ColabForge frontend." }
        if (-not (Test-Path (Join-Path $WebDir "node_modules"))) {
            Push-Location $WebDir
            try { & $NpmCmd.Source install --no-audit --no-fund } finally { Pop-Location }
        }

        $env:NEXT_PUBLIC_API_URL = "http://localhost:$BackendPort"
        $env:NEXT_PUBLIC_WS_URL = "ws://localhost:$BackendPort/ws/agent"
        $NextBin = Join-Path $WebDir "node_modules\.bin\next.cmd"
        $StartedFrontendProc = Start-Process -FilePath $NextBin `
            -ArgumentList @("dev", "--hostname", "127.0.0.1", "--port", "$WebPort") `
            -WorkingDirectory $WebDir `
            -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $LogDir "frontend.log") `
            -RedirectStandardError (Join-Path $LogDir "frontend.err.log") `
            -PassThru

        $webReady = $false
        for ($i = 0; $i -lt 60; $i++) {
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
    $AppUrl = "http://localhost:$WebPort"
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
                "--no-default-browser-check"
            ) `
            -PassThru
        if ($null -ne $AppProc) {
            Wait-Process -Id $AppProc.Id -ErrorAction SilentlyContinue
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
