# ColabForge - Shared Windows Runtime Bootstrapper (Pure ASCII, PowerShell 5.1 Compatible)

$script:DEFAULT_AUTH_PROXY_URL = "https://auth-proxy-steel.vercel.app"
$script:LEGACY_AUTH_PROXY_URL = "https://auth.colab-agent.workers.dev"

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
    $content = [regex]::Replace(
        $content,
        '(?m)^AUTH_PROXY_URL=https://auth\.colab-agent\.workers\.dev/?\s*$',
        "AUTH_PROXY_URL=$script:DEFAULT_AUTH_PROXY_URL`r`n"
    )
    [System.IO.File]::WriteAllText($TargetEnvPath, $content, [System.Text.UTF8Encoding]::new($false))
}

function Ensure-BackendEnv([string]$RootDir) {
    $BackendEnv = Join-Path $RootDir "backend\.env"
    $BackendEnvExample = Join-Path $RootDir "backend\.env.example"
    $RootEnv = Join-Path $RootDir ".env"
    $RootEnvExample = Join-Path $RootDir ".env.example"

    $SessionSecret = New-UrlSafeRandomSecret -ByteLength 36
    $WatchdogSecret = New-UrlSafeRandomSecret -ByteLength 36

    if (-not (Test-Path $BackendEnv)) {
        if (Test-Path $RootEnv) {
            Copy-Item -Path $RootEnv -Destination $BackendEnv -Force
        } elseif (Test-Path $BackendEnvExample) {
            Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $BackendEnvExample `
                -SessionSecret $SessionSecret -WatchdogSecret $WatchdogSecret
        } elseif (Test-Path $RootEnvExample) {
            Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $RootEnvExample `
                -SessionSecret $SessionSecret -WatchdogSecret $WatchdogSecret
        }
    }

    if (Test-Path $BackendEnv) {
        $raw = [System.IO.File]::ReadAllText($BackendEnv, [System.Text.Encoding]::UTF8)
        $migrated = [regex]::Replace(
            $raw,
            '(?m)^AUTH_PROXY_URL=https://auth\.colab-agent\.workers\.dev/?\s*$',
            "AUTH_PROXY_URL=$script:DEFAULT_AUTH_PROXY_URL`r`n"
        )
        if ($migrated -ne $raw) {
            [System.IO.File]::WriteAllText($BackendEnv, $migrated, [System.Text.UTF8Encoding]::new($false))
        }
    }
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

function Unblock-ProjectFiles([string]$RootDir) {
    if ([string]::IsNullOrWhiteSpace($RootDir) -or -not (Test-Path -LiteralPath $RootDir)) {
        return
    }
    $excludedDirs = @(".venv", "node_modules", ".next", ".git")
    $extensions = @(".ps1", ".bat", ".vbs", ".sh")
    $stack = New-Object System.Collections.Generic.Stack[string]
    $stack.Push($RootDir)

    while ($stack.Count -gt 0) {
        $currentDir = $stack.Pop()
        $items = Get-ChildItem -LiteralPath $currentDir -Force -ErrorAction SilentlyContinue
        foreach ($item in $items) {
            if ($item.PSIsContainer) {
                if ($excludedDirs -notcontains $item.Name) {
                    $stack.Push($item.FullName)
                }
            } else {
                $ext = $item.Extension
                if ($ext -and ($extensions -contains $ext.ToLowerInvariant())) {
                    Unblock-File -LiteralPath $item.FullName -ErrorAction SilentlyContinue
                }
            }
        }
    }
}

function Get-CpuArchitecture {
    $arch = $env:PROCESSOR_ARCHITEW6432
    if ([string]::IsNullOrWhiteSpace($arch)) {
        $arch = $env:PROCESSOR_ARCHITECTURE
    }
    if ($null -eq $arch) { $arch = "" }
    $norm = $arch.Trim().ToUpperInvariant()
    if ($norm -eq "ARM64") {
        return "arm64"
    }
    if ($norm -eq "AMD64") {
        return "amd64"
    }
    throw "64-bit Windows (x64 or ARM64) is required for ColabForge (Node.js 22 LTS)."
}

function Test-ValidPythonExe([string]$ExePath) {
    if ([string]::IsNullOrWhiteSpace($ExePath)) { return $false }
    if ($ExePath -like "*\WindowsApps\*") { return $false }
    if (-not (Test-Path -LiteralPath $ExePath -PathType Leaf)) { return $false }
    try {
        & $ExePath -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-RealPython([string]$RootDir) {
    $candidates = New-Object System.Collections.Generic.List[string]
    $searchRoots = @()
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $searchRoots += (Join-Path $env:LOCALAPPDATA "Programs\Python")
    }
    $searchRoots += "C:\Program Files"
    $searchRoots += "C:\"

    # 1) Python 3.12 across standard roots
    foreach ($baseRoot in $searchRoots) {
        if ($baseRoot -and (Test-Path -LiteralPath $baseRoot)) {
            $candidates.Add((Join-Path $baseRoot "Python312\python.exe"))
        }
    }

    # 2) Python 3.11 across standard roots
    foreach ($baseRoot in $searchRoots) {
        if ($baseRoot -and (Test-Path -LiteralPath $baseRoot)) {
            $candidates.Add((Join-Path $baseRoot "Python311\python.exe"))
        }
    }

    # 3) Any other Python3* (>= 3.11), sorted descending
    foreach ($baseRoot in $searchRoots) {
        if ($baseRoot -and (Test-Path -LiteralPath $baseRoot)) {
            $dirs = Get-ChildItem -Path $baseRoot -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending
            foreach ($d in $dirs) {
                if ($d.Name -ne "Python312" -and $d.Name -ne "Python311") {
                    $candidates.Add((Join-Path $d.FullName "python.exe"))
                }
            }
        }
    }

    # 4) py.exe -3.12 then py.exe -3
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($pyArg in @("-3.12", "-3")) {
            try {
                $resolved = (& $pyLauncher.Source $pyArg -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
                if ($resolved) { $candidates.Add($resolved.Trim()) }
            } catch {
            }
        }
    }

    # 5) python / python3 in PATH
    foreach ($cmdName in @("python", "python3")) {
        foreach ($cmd in @(Get-Command $cmdName -All -ErrorAction SilentlyContinue)) {
            if ($cmd -and $cmd.Source) {
                $candidates.Add($cmd.Source)
            }
        }
    }

    # 6) Project .venv fallback
    if ($RootDir) {
        $candidates.Add((Join-Path $RootDir "backend\.venv\Scripts\python.exe"))
    }

    foreach ($cand in $candidates) {
        if (Test-ValidPythonExe -ExePath $cand) {
            return $cand
        }
    }
    return $null
}

function Ensure-Python([string]$RootDir, [switch]$VerboseProgress) {
    $found = Find-RealPython -RootDir $RootDir
    if ($found) { return $found }

    $arch = Get-CpuArchitecture
    if ($VerboseProgress) {
        Write-Host "[ColabForge] Python 3.11+ not found. Downloading and installing Python 3.12.8 ($arch, no admin required)..." -ForegroundColor Yellow
    }

    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $installerFile = "python-3.12.8-$arch.exe"
    $installerUrl = "https://www.python.org/ftp/python/3.12.8/$installerFile"
    $installerPath = Join-Path $env:TEMP "colabforge-$installerFile"

    Invoke-WebRequest -Uri $installerUrl -OutFile $installerPath -UseBasicParsing
    $proc = Start-Process -FilePath $installerPath `
        -ArgumentList @("/quiet", "InstallAllUsers=0", "PrependPath=1", "Include_test=0", "Include_pip=1") `
        -Wait `
        -PassThru

    Remove-Item -Path $installerPath -Force -ErrorAction SilentlyContinue

    if ($proc.ExitCode -ne 0) {
        throw "Automatic Python 3.12 installation failed (exit code $($proc.ExitCode)). Please install Python 3.12 from python.org."
    }

    $py312Dir = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312"
    $py312Scripts = Join-Path $py312Dir "Scripts"
    if (Test-Path $py312Dir) {
        $env:PATH = "$py312Dir;$py312Scripts;$env:PATH"
    }

    $installed = Find-RealPython -RootDir $RootDir
    if (-not $installed) {
        throw "Python 3.12 finished installing but python.exe could not be located."
    }
    return $installed
}

function Find-RealNode {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\nodejs\npm.cmd"),
        "C:\Program Files\nodejs\npm.cmd"
    )
    $cmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        $candidates = @($cmd.Source) + $candidates
    }

    foreach ($cand in $candidates) {
        if ($cand -and (Test-Path $cand)) {
            $dir = Split-Path -Parent $cand
            if ($env:PATH -notlike "*$dir*") {
                $env:PATH = "$dir;$env:PATH"
            }
            return $cand
        }
    }
    return $null
}

function Ensure-Node([switch]$VerboseProgress) {
    $found = Find-RealNode
    if ($found) { return $found }

    $arch = Get-CpuArchitecture
    $nodeArch = if ($arch -eq "arm64") { "win-arm64" } else { "win-x64" }

    if ($VerboseProgress) {
        Write-Host "[ColabForge] Node.js not found. Downloading portable Node.js 22 LTS ($nodeArch, no admin required)..." -ForegroundColor Yellow
    }

    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $nodeVersion = "v22.14.0"
    try {
        $index = Invoke-RestMethod -Uri "https://nodejs.org/dist/index.json" -TimeoutSec 15 -ErrorAction Stop
        $lts = $index | Where-Object { $_.version -like "v22.*" -and $_.lts } | Select-Object -First 1
        if ($lts -and $lts.version) {
            $nodeVersion = $lts.version
        }
    } catch {
    }

    $zipUrl = "https://nodejs.org/dist/$nodeVersion/node-$nodeVersion-$nodeArch.zip"
    $zipPath = Join-Path $env:TEMP "colabforge-node-$nodeVersion.zip"
    $extractStage = Join-Path $env:TEMP "colabforge-node-stage"
    $targetDir = Join-Path $env:LOCALAPPDATA "Programs\nodejs"

    if (Test-Path $extractStage) { Remove-Item -Recurse -Force $extractStage -ErrorAction SilentlyContinue }
    Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -UseBasicParsing
    Expand-Archive -Path $zipPath -DestinationPath $extractStage -Force
    Remove-Item -Path $zipPath -Force -ErrorAction SilentlyContinue

    $innerDir = Get-ChildItem -Path $extractStage -Directory | Select-Object -First 1
    if (-not $innerDir) {
        throw "Extracted Node.js archive was empty."
    }

    if (Test-Path $targetDir) { Remove-Item -Recurse -Force $targetDir -ErrorAction SilentlyContinue }
    $parentDir = Split-Path -Parent $targetDir
    if (-not (Test-Path $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    Move-Item -Path $innerDir.FullName -Destination $targetDir -Force
    Remove-Item -Recurse -Force $extractStage -ErrorAction SilentlyContinue

    $npmPath = Join-Path $targetDir "npm.cmd"
    if (-not (Test-Path $npmPath)) {
        throw "Portable Node.js installation failed: npm.cmd not found in $targetDir."
    }
    $env:PATH = "$targetDir;$env:PATH"
    return $npmPath
}

function Ensure-ProjectDependencies([string]$RootDir, [switch]$VerboseProgress) {
    Ensure-BackendEnv -RootDir $RootDir
    $PythonExe = Ensure-Python -RootDir $RootDir -VerboseProgress:$VerboseProgress
    $NpmCmd = Ensure-Node -VerboseProgress:$VerboseProgress

    $BackendDir = Join-Path $RootDir "backend"
    $VenvDir = Join-Path $BackendDir ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"

    if (-not (Test-ValidPythonExe -ExePath $VenvPython)) {
        if ($VerboseProgress) {
            Write-Host "[ColabForge] Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
        }
        & $PythonExe -m venv $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPython)) {
            throw "Failed to create Python virtual environment at $VenvDir."
        }
    }

    $ReqRuntimePath = Join-Path $BackendDir "requirements-runtime.txt"
    $ReqPath = if (Test-Path $ReqRuntimePath) { $ReqRuntimePath } else { Join-Path $BackendDir "requirements.txt" }
    & $VenvPython -c "import fastapi, uvicorn, cryptography, httpx, pydantic_settings" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        if ($VerboseProgress) {
            Write-Host "[ColabForge] Installing Python backend packages (first run may take 1-2 minutes)..." -ForegroundColor Cyan
        }
        & $VenvPython -m pip install --disable-pip-version-check --prefer-binary --quiet -r $ReqPath
        if ($LASTEXITCODE -ne 0) {
            throw "pip install failed for $ReqPath."
        }
    }

    $WebDir = Join-Path $RootDir "apps\web"
    $NextBin = Join-Path $WebDir "node_modules\.bin\next.cmd"
    if (-not (Test-Path $NextBin)) {
        if ($VerboseProgress) {
            Write-Host "[ColabForge] Installing Node.js UI packages (first run may take 1-2 minutes)..." -ForegroundColor Cyan
        }
        Push-Location $WebDir
        try {
            & $NpmCmd install --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) {
                throw "npm install failed in apps/web."
            }
        } finally {
            Pop-Location
        }
    }

    return @{
        PythonExe  = $PythonExe
        VenvPython = $VenvPython
        NpmCmd     = $NpmCmd
    }
}
