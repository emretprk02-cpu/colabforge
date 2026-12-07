#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Colab Agent IDE (v2.0) - Single-command Windows launcher.
.DESCRIPTION
    Auto-detects local Node.js (avoiding Restricted ExecutionPolicy npm.ps1 issues),
    initializes local .env files with cryptographically random SESSION_SECRET_KEY
    and WATCHDOG_SHARED_SECRET (Zero Client Secrets - uses Centralized Auth Proxy),
    prepares Python .venv and Node dependencies, verifies port availability, and
    starts the FastAPI backend and Next.js frontend together with clean Ctrl+C shutdown.
.PARAMETER Docker
    Launch via `docker compose up --build` instead of local Python/Node processes.
.PARAMETER SkipInstall
    Skip pip/npm dependency installation checks for faster startup.
.PARAMETER BackendPort
    TCP port for the local FastAPI backend (default: 8000).
.PARAMETER WebPort
    TCP port for the local Next.js frontend (default: 3000).
#>

[CmdletBinding()]
param(
    [switch]$Docker,
    [switch]$SkipInstall,
    [ValidateRange(1024, 65535)]
    [int]$BackendPort = 8000,
    [ValidateRange(1024, 65535)]
    [int]$WebPort = 3000
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BackendDir = Join-Path $RootDir "backend"
$WebDir = Join-Path $RootDir "apps\web"
$RootEnv = Join-Path $RootDir ".env"
$RootEnvExample = Join-Path $RootDir ".env.example"
$BackendEnv = Join-Path $BackendDir ".env"
$BackendEnvExample = Join-Path $BackendDir ".env.example"

function Write-Info([string]$Message) {
    Write-Host "[colab-agent-ide] $Message" -ForegroundColor Cyan
}

function Write-Warn([string]$Message) {
    Write-Host "[colab-agent-ide] WARNING: $Message" -ForegroundColor Yellow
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

# 1. Auto-detect local Node.js directory if npm.cmd is not yet on PATH
$NpmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $NpmCmd) {
    $CandidateNodeDirs = @(
        (Join-Path $env:LOCALAPPDATA "Programs\nodejs"),
        "C:\Program Files\nodejs"
    )
    foreach ($dir in $CandidateNodeDirs) {
        if ($dir -and (Test-Path (Join-Path $dir "npm.cmd"))) {
            $env:PATH = "$dir;$env:PATH"
            Write-Info "Detected local Node.js at $dir and prepended to PATH."
            break
        }
    }
    $NpmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
}

# 2. Ensure .env configuration exists with real cryptographic local secrets (Zero Client Secrets)
$GeneratedSessionSecret = New-UrlSafeRandomSecret -ByteLength 36
$GeneratedWatchdogSecret = New-UrlSafeRandomSecret -ByteLength 36

if (-not (Test-Path $BackendEnv)) {
    if (Test-Path $RootEnv) {
        Copy-Item -Path $RootEnv -Destination $BackendEnv
        Write-Info "Copied root .env to backend/.env"
    } elseif (Test-Path $BackendEnvExample) {
        Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $BackendEnvExample `
            -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        Write-Info "Created backend/.env with freshly generated cryptographic SESSION_SECRET_KEY and WATCHDOG_SHARED_SECRET."
    } elseif (Test-Path $RootEnvExample) {
        Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $RootEnvExample `
            -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        Write-Info "Created backend/.env from .env.example with freshly generated cryptographic secrets."
    }
}

if (-not (Test-Path $RootEnv) -and (Test-Path $RootEnvExample)) {
    Initialize-EnvSecrets -TargetEnvPath $RootEnv -TemplatePath $RootEnvExample `
        -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
    Write-Info "Created root .env with freshly generated cryptographic secrets."
}

if ($Docker) {
    Write-Info "Starting Colab Agent IDE via Docker Compose..."
    Push-Location $RootDir
    try {
        docker compose up --build
    } finally {
        Pop-Location
    }
    exit $LASTEXITCODE
}

# Load environment variables into current process (never echoing secrets)
Import-DotEnv $BackendEnv
Import-DotEnv $RootEnv

if (-not $env:AUTH_PROXY_URL) { $env:AUTH_PROXY_URL = "https://auth-proxy-steel.vercel.app" }
$env:NEXT_PUBLIC_API_URL = "http://localhost:$BackendPort"
$env:NEXT_PUBLIC_WS_URL = "ws://localhost:$BackendPort/ws/agent"
$env:LOCAL_AUTH_CALLBACK_URL = "http://localhost:$BackendPort/auth/callback"
$env:FRONTEND_ORIGIN = "http://localhost:$WebPort"

$DefaultOrigins = "http://localhost:$WebPort,http://127.0.0.1:$WebPort,tauri://localhost,http://tauri.localhost"
if (-not $env:ALLOWED_ORIGINS) {
    $env:ALLOWED_ORIGINS = $DefaultOrigins
} elseif (-not $env:ALLOWED_ORIGINS.Contains("http://localhost:$WebPort")) {
    $env:ALLOWED_ORIGINS = "$($env:ALLOWED_ORIGINS),http://localhost:$WebPort,http://127.0.0.1:$WebPort"
}

# 3. Verify port availability before launching services
if ($BackendPort -eq $WebPort) {
    throw "BackendPort ($BackendPort) and WebPort ($WebPort) must be different."
}
if (Test-PortInUse -Port $BackendPort) {
    Write-Warn "Port $BackendPort is already in use on 127.0.0.1. Stop the conflicting process or rerun with: .\start.ps1 -BackendPort 8001 -WebPort $WebPort"
    throw "Cannot start FastAPI backend because port $BackendPort is already occupied."
}
if (Test-PortInUse -Port $WebPort) {
    Write-Warn "Port $WebPort is already in use on 127.0.0.1. Stop the conflicting process or rerun with: .\start.ps1 -BackendPort $BackendPort -WebPort 3001"
    throw "Cannot start Next.js frontend because port $WebPort is already occupied."
}

# 4. Verify Python & Node toolchains (preferring npm.cmd to bypass Restricted npm.ps1 policy)
$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $PythonCmd) { $PythonCmd = Get-Command python3 -ErrorAction SilentlyContinue }
if (-not $PythonCmd) {
    throw "Python 3.12+ is required but was not found in PATH."
}

if (-not $NpmCmd) {
    throw "Node.js 22+ (npm.cmd) is required but was not found in PATH or $env:LOCALAPPDATA\Programs\nodejs."
}

# 5. Prepare Backend virtual environment
$VenvDir = Join-Path $BackendDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Info "Creating Python virtual environment at backend/.venv..."
    & $PythonCmd.Source -m venv $VenvDir
}

if (-not $SkipInstall) {
    Write-Info "Installing/verifying backend Python dependencies..."
    $ReqRuntimePath = Join-Path $BackendDir "requirements-runtime.txt"
    $ReqPath = if (Test-Path $ReqRuntimePath) { $ReqRuntimePath } else { Join-Path $BackendDir "requirements.txt" }
    & $VenvPython -m pip install --disable-pip-version-check --prefer-binary --quiet -r $ReqPath
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed for $ReqPath."
    }
}

# 6. Prepare Frontend Node.js dependencies
$WebNodeModules = Join-Path $WebDir "node_modules"
if (-not $SkipInstall -and -not (Test-Path $WebNodeModules)) {
    Write-Info "Installing frontend npm dependencies in apps/web..."
    Push-Location $WebDir
    try {
        & $NpmCmd.Source install
    } finally {
        Pop-Location
    }
}

# 7. Start Backend & Frontend concurrently with clean Ctrl+C shutdown
$BackendProc = $null
$FrontendProc = $null

try {
    Write-Info "Starting FastAPI backend on http://127.0.0.1:$BackendPort (Auth Proxy: $env:AUTH_PROXY_URL) ..."
    $BackendProc = Start-Process -FilePath $VenvPython `
        -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "$BackendPort", "--reload") `
        -WorkingDirectory $BackendDir `
        -NoNewWindow `
        -PassThru

    # Wait briefly for backend /health
    $healthy = $false
    for ($i = 0; $i -lt 25; $i++) {
        if ($BackendProc.HasExited) {
            throw "Backend exited prematurely with code $($BackendProc.ExitCode)."
        }
        try {
            $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$BackendPort/health" -TimeoutSec 2 -ErrorAction Stop
            if ($resp.status -eq "ok") {
                $healthy = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }

    if ($healthy) {
        Write-Info "Backend healthy at http://127.0.0.1:$BackendPort/health"
    } else {
        Write-Warn "Backend did not respond to /health yet; continuing frontend launch."
    }

    Write-Info "Starting Next.js frontend on http://127.0.0.1:$WebPort ..."
    $FrontendProc = Start-Process -FilePath $NpmCmd.Source `
        -ArgumentList @("exec", "--", "next", "dev", "-H", "127.0.0.1", "-p", "$WebPort") `
        -WorkingDirectory $WebDir `
        -NoNewWindow `
        -PassThru

    Write-Host ""
    Write-Host "=================================================================" -ForegroundColor Green
    Write-Host "  Colab Agent IDE (v2.0) is running!" -ForegroundColor Green
    Write-Host "  Frontend   : http://localhost:$WebPort" -ForegroundColor White
    Write-Host "  Backend    : http://127.0.0.1:$BackendPort  (Health: /health)" -ForegroundColor White
    Write-Host "  Auth Proxy : $env:AUTH_PROXY_URL" -ForegroundColor White
    Write-Host "  Press Ctrl+C to stop both services cleanly." -ForegroundColor Gray
    Write-Host "=================================================================" -ForegroundColor Green
    Write-Host ""

    while (-not $BackendProc.HasExited -and -not $FrontendProc.HasExited) {
        Start-Sleep -Milliseconds 500
    }
} finally {
    Write-Info "Stopping Colab Agent IDE services..."
    foreach ($proc in @($FrontendProc, $BackendProc)) {
        if ($null -ne $proc -and -not $proc.HasExited) {
            try {
                Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
            } catch {
                # Process already terminated
            }
        }
    }
    Write-Info "Shutdown complete."
}
