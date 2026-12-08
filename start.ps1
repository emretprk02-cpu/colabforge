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

$script:DEFAULT_AUTH_PROXY_URL = "https://auth-proxy-steel.vercel.app"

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

function Invoke-NativeSilent([string]$ExePath, [string[]]$ArgList) {
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $ExePath @ArgList 2>$null | Out-Null
        return $LASTEXITCODE
    } catch {
        return 1
    } finally {
        $ErrorActionPreference = $prevEAP
    }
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

function Update-EnvContentSecretsAndProxy(
    [string]$Content,
    [string]$SessionSecret,
    [string]$WatchdogSecret
) {
    $updated = [regex]::Replace(
        $Content,
        '(?m)^SESSION_SECRET_KEY=(?:["'']?)replace-with-[^\r\n]*(\r?)$',
        "SESSION_SECRET_KEY=$SessionSecret`$1"
    )
    $updated = [regex]::Replace(
        $updated,
        '(?m)^WATCHDOG_SHARED_SECRET=(?:["'']?)replace-with-[^\r\n]*(\r?)$',
        "WATCHDOG_SHARED_SECRET=$WatchdogSecret`$1"
    )
    $updated = [regex]::Replace(
        $updated,
        '(?m)^AUTH_PROXY_URL=(?:["'']?)https://auth\.colab-agent\.workers\.dev/?(?:["'']?)[ \t]*(\r?)$',
        "AUTH_PROXY_URL=$script:DEFAULT_AUTH_PROXY_URL`$1"
    )
    return $updated
}

function Initialize-EnvSecrets(
    [string]$TargetEnvPath,
    [string]$TemplatePath,
    [string]$SessionSecret,
    [string]$WatchdogSecret
) {
    $content = Get-Content -LiteralPath $TemplatePath -Raw -Encoding UTF8
    $content = Update-EnvContentSecretsAndProxy -Content $content -SessionSecret $SessionSecret -WatchdogSecret $WatchdogSecret
    [System.IO.File]::WriteAllText($TargetEnvPath, $content, [System.Text.UTF8Encoding]::new($false))
}

function Import-DotEnv([string]$FilePath) {
    if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) { return }
    foreach ($line in (Get-Content -LiteralPath $FilePath -Encoding UTF8)) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $idx = $trimmed.IndexOf("=")
        if ($idx -lt 1) { continue }
        $key = $trimmed.Substring(0, $idx).Trim()
        if ($key -cnotmatch '^[A-Za-z_][A-Za-z0-9_]*$') { continue }
        $val = $trimmed.Substring($idx + 1).Trim()
        if (($val.Length -ge 2) -and (
            ($val.StartsWith('"') -and $val.EndsWith('"') -and ($val.IndexOf('"', 1) -eq ($val.Length - 1))) -or
            ($val.StartsWith("'") -and $val.EndsWith("'") -and ($val.IndexOf("'", 1) -eq ($val.Length - 1)))
        )) {
            $val = $val.Substring(1, $val.Length - 2)
        }
        if (-not [Environment]::GetEnvironmentVariable($key, "Process")) {
            [Environment]::SetEnvironmentVariable($key, $val, "Process")
        }
    }
}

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

function Test-ValidPythonExe([string]$ExePath) {
    if ([string]::IsNullOrWhiteSpace($ExePath)) { return $false }
    if ($ExePath -like "*\WindowsApps\*") { return $false }
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) { return $false }
    $code = Invoke-NativeSilent -ExePath $ExePath -ArgList @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)")
    return ($code -eq 0)
}

function Find-ValidPythonExe {
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($cmdName in @("python", "python3")) {
        foreach ($cmd in @(Get-Command $cmdName -All -ErrorAction SilentlyContinue)) {
            if ($cmd -and $cmd.Source) {
                $candidates.Add($cmd.Source)
            }
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $pyRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
        foreach ($verDir in @("Python312", "Python312-arm64", "Python311", "Python311-arm64")) {
            $candidates.Add((Join-Path $pyRoot "$verDir\python.exe"))
        }
    }
    foreach ($cand in $candidates) {
        if (Test-ValidPythonExe -ExePath $cand) {
            return $cand
        }
    }
    return $null
}

function Test-ValidNodeDirectory([string]$DirPath) {
    if ([string]::IsNullOrWhiteSpace($DirPath)) { return $false }
    $npmPath = Join-Path $DirPath "npm.cmd"
    $npxPath = Join-Path $DirPath "npx.cmd"
    $nodePath = Join-Path $DirPath "node.exe"
    if (-not (Test-Path -LiteralPath $npmPath -PathType Leaf)) { return $false }
    if (-not (Test-Path -LiteralPath $npxPath -PathType Leaf)) { return $false }
    if (-not (Test-Path -LiteralPath $nodePath -PathType Leaf)) { return $false }

    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $verLines = @(& $nodePath -v 2>$null)
        $exitCode = $LASTEXITCODE
        $verRaw = if ($verLines.Count -gt 0) { [string]$verLines[0] } else { "" }
        if ($exitCode -ne 0 -or [string]::IsNullOrWhiteSpace($verRaw)) {
            return $false
        }
        if ($verRaw.Trim() -cmatch '^v(\d+)\.(\d+)\.(\d+)') {
            $major = [int]$Matches[1]
            $minor = [int]$Matches[2]
            if ($major -gt 18) { return $true }
            if ($major -eq 18 -and $minor -ge 18) { return $true }
        }
        return $false
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevEAP
    }
}

function Find-ValidNpmCmd {
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($cmd in @(Get-Command npm.cmd -All -ErrorAction SilentlyContinue)) {
        if ($cmd -and $cmd.Source) {
            $candidates.Add($cmd.Source)
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $candidates.Add((Join-Path $env:USERPROFILE ".local\nodejs\npm.cmd"))
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates.Add((Join-Path $env:LOCALAPPDATA "Programs\nodejs\npm.cmd"))
        $progRoot = Join-Path $env:LOCALAPPDATA "Programs"
        if (Test-Path -LiteralPath $progRoot) {
            foreach ($nd in @(Get-ChildItem -LiteralPath $progRoot -Directory -Filter "nodejs*" -ErrorAction SilentlyContinue | Sort-Object Name -Descending)) {
                $candidates.Add((Join-Path $nd.FullName "npm.cmd"))
            }
        }
    }
    $candidates.Add("C:\Program Files\nodejs\npm.cmd")

    foreach ($cand in $candidates) {
        if ($cand -and (Test-Path -LiteralPath $cand -PathType Leaf)) {
            $dir = Split-Path -Parent $cand
            if (Test-ValidNodeDirectory -DirPath $dir) {
                $pathEntries = @($env:PATH -split ';')
                if ($pathEntries.Count -eq 0 -or $pathEntries[0] -ine $dir) {
                    $env:PATH = "$dir;$env:PATH"
                    Write-Info "Detected Node.js at $dir and prepended to PATH."
                }
                return $cand
            }
        }
    }
    return $null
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

# 1. Auto-detect valid Node.js >= 18.18 directory (preferring npm.cmd)
$NpmCmdPath = Find-ValidNpmCmd

# 2. Ensure .env configuration exists with real cryptographic local secrets (Zero Client Secrets)
$GeneratedSessionSecret = New-UrlSafeRandomSecret -ByteLength 36
$GeneratedWatchdogSecret = New-UrlSafeRandomSecret -ByteLength 36

if (-not (Test-Path -LiteralPath $BackendEnv -PathType Leaf)) {
    if (Test-Path -LiteralPath $RootEnv -PathType Leaf) {
        Copy-Item -LiteralPath $RootEnv -Destination $BackendEnv -Force
        Write-Info "Copied root .env to backend/.env"
    } elseif (Test-Path -LiteralPath $BackendEnvExample -PathType Leaf) {
        Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $BackendEnvExample `
            -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        Write-Info "Created backend/.env with freshly generated cryptographic SESSION_SECRET_KEY and WATCHDOG_SHARED_SECRET."
    } elseif (Test-Path -LiteralPath $RootEnvExample -PathType Leaf) {
        Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $RootEnvExample `
            -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        Write-Info "Created backend/.env from .env.example with freshly generated cryptographic secrets."
    }
}

if (-not (Test-Path -LiteralPath $RootEnv -PathType Leaf) -and (Test-Path -LiteralPath $RootEnvExample -PathType Leaf)) {
    Initialize-EnvSecrets -TargetEnvPath $RootEnv -TemplatePath $RootEnvExample `
        -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
    Write-Info "Created root .env with freshly generated cryptographic secrets."
}

foreach ($envFile in @($BackendEnv, $RootEnv)) {
    if (Test-Path -LiteralPath $envFile -PathType Leaf) {
        $raw = [System.IO.File]::ReadAllText($envFile, [System.Text.Encoding]::UTF8)
        $migrated = Update-EnvContentSecretsAndProxy -Content $raw -SessionSecret $GeneratedSessionSecret -WatchdogSecret $GeneratedWatchdogSecret
        if ($migrated -ne $raw) {
            [System.IO.File]::WriteAllText($envFile, $migrated, [System.Text.UTF8Encoding]::new($false))
            Write-Info "Updated placeholder secrets or legacy AUTH_PROXY_URL in $envFile."
        }
    }
}

if ($Docker) {
    Write-Info "Starting Colab Agent IDE via Docker Compose..."
    Push-Location -LiteralPath $RootDir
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

if (-not $env:AUTH_PROXY_URL -or $env:AUTH_PROXY_URL -eq "https://auth.colab-agent.workers.dev") {
    $env:AUTH_PROXY_URL = $script:DEFAULT_AUTH_PROXY_URL
}

# 3. Verify backend port and auto-select a free Web UI port unless explicitly overridden
$webPortExplicit = $PSBoundParameters.ContainsKey("WebPort")
if (Test-PortInUse -Port $BackendPort) {
    Write-Warn "Port $BackendPort is already in use on 127.0.0.1. Stop the conflicting process or rerun with: .\start.ps1 -BackendPort 8001 -WebPort $WebPort"
    throw "Cannot start FastAPI backend because port $BackendPort is already occupied."
}
if ($webPortExplicit) {
    if ($BackendPort -eq $WebPort) {
        throw "BackendPort ($BackendPort) and WebPort ($WebPort) must be different."
    }
    if (Test-PortInUse -Port $WebPort) {
        Write-Warn "Port $WebPort is already in use on 127.0.0.1. Stop the conflicting process or rerun with: .\start.ps1 -BackendPort $BackendPort -WebPort 3001"
        throw "Cannot start Next.js frontend because port $WebPort is already occupied."
    }
} else {
    if (($WebPort -eq $BackendPort) -or (Test-PortInUse -Port $WebPort)) {
        $requestedWebPort = $WebPort
        $WebPort = Find-FreeWebPort -StartPort 3000 -EndPort 3100 -ExcludePort $BackendPort
        Write-Info "Port $requestedWebPort is already in use; automatically using free Web UI port $WebPort."
    }
}

$env:NEXT_PUBLIC_API_URL = "http://localhost:$BackendPort"
$env:NEXT_PUBLIC_WS_URL = "ws://localhost:$BackendPort/ws/agent"
$env:LOCAL_AUTH_CALLBACK_URL = "http://localhost:$BackendPort/auth/callback"
$env:FRONTEND_ORIGIN = "http://localhost:$WebPort"

$requiredOrigins = @(
    "http://localhost:$WebPort",
    "http://127.0.0.1:$WebPort",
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

# 4. Verify Python >= 3.11 (excluding WindowsApps stub) & Node >= 18.18
$PythonExe = Find-ValidPythonExe
if (-not $PythonExe) {
    throw "Python 3.11+ (excluding WindowsApps stub) is required but was not found."
}

if (-not $NpmCmdPath) {
    throw "Node.js 18.18+ (npm.cmd) is required but was not found in PATH or standard install locations."
}

# 5. Prepare Backend virtual environment
$VenvDir = Join-Path $BackendDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-ValidPythonExe -ExePath $VenvPython)) {
    Write-Info "Creating Python virtual environment at backend/.venv..."
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
        throw "Failed to create Python virtual environment at $VenvDir."
    }
}

if (-not $SkipInstall) {
    Write-Info "Installing/verifying backend Python dependencies..."
    $ReqRuntimePath = Join-Path $BackendDir "requirements-runtime.txt"
    $ReqPath = if (Test-Path -LiteralPath $ReqRuntimePath -PathType Leaf) { $ReqRuntimePath } else { Join-Path $BackendDir "requirements.txt" }
    & $VenvPython -m pip install --disable-pip-version-check --prefer-binary --quiet -r $ReqPath
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed for $ReqPath."
    }
}

# 6. Prepare Frontend Node.js dependencies
$WebNodeModules = Join-Path $WebDir "node_modules"
if (-not $SkipInstall -and -not (Test-Path -LiteralPath $WebNodeModules)) {
    Write-Info "Installing frontend npm dependencies in apps/web..."
    Push-Location -LiteralPath $WebDir
    try {
        & $NpmCmdPath install
        if ($LASTEXITCODE -ne 0) {
            throw "npm install failed in apps/web."
        }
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
            if ($resp.status -eq "ok" -and $resp.service -eq "colab-agent-ide-backend") {
                $healthy = $true
                break
            }
        } catch {
        }
        Start-Sleep -Milliseconds 500
    }

    if ($healthy) {
        Write-Info "Backend healthy at http://127.0.0.1:$BackendPort/health"
    } else {
        Write-Warn "Backend did not respond to /health yet; continuing frontend launch."
    }

    Write-Info "Starting Next.js frontend on http://127.0.0.1:$WebPort ..."
    $FrontendProc = Start-Process -FilePath $NpmCmdPath `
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
        Stop-ProcessTree -ProcessObj $proc
    }
    Write-Info "Shutdown complete."
}
