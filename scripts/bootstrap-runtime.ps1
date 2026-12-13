# ColabForge - Shared Windows Runtime Bootstrapper (Pure ASCII, PowerShell 5.1 Compatible)

$script:DEFAULT_AUTH_PROXY_URL = "https://auth-proxy-steel.vercel.app"
$script:LEGACY_AUTH_PROXY_URL = "https://auth.colab-agent.workers.dev"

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

function Invoke-NativeLogged([string]$ExePath, [string[]]$ArgList, [switch]$VerboseProgress) {
    if ($VerboseProgress) {
        & $ExePath @ArgList | Out-Host
    } else {
        & $ExePath @ArgList | Out-Null
    }
    return $LASTEXITCODE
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

function Ensure-BackendEnv([string]$RootDir) {
    $BackendEnv = Join-Path $RootDir "backend\.env"
    $BackendEnvExample = Join-Path $RootDir "backend\.env.example"
    $RootEnv = Join-Path $RootDir ".env"
    $RootEnvExample = Join-Path $RootDir ".env.example"

    $SessionSecret = New-UrlSafeRandomSecret -ByteLength 36
    $WatchdogSecret = New-UrlSafeRandomSecret -ByteLength 36

    if (-not (Test-Path -LiteralPath $BackendEnv -PathType Leaf)) {
        if (Test-Path -LiteralPath $RootEnv -PathType Leaf) {
            Copy-Item -LiteralPath $RootEnv -Destination $BackendEnv -Force
        } elseif (Test-Path -LiteralPath $BackendEnvExample -PathType Leaf) {
            Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $BackendEnvExample `
                -SessionSecret $SessionSecret -WatchdogSecret $WatchdogSecret
        } elseif (Test-Path -LiteralPath $RootEnvExample -PathType Leaf) {
            Initialize-EnvSecrets -TargetEnvPath $BackendEnv -TemplatePath $RootEnvExample `
                -SessionSecret $SessionSecret -WatchdogSecret $WatchdogSecret
        }
    }

    foreach ($envPath in @($BackendEnv, $RootEnv)) {
        if (Test-Path -LiteralPath $envPath -PathType Leaf) {
            $raw = [System.IO.File]::ReadAllText($envPath, [System.Text.Encoding]::UTF8)
            $migrated = Update-EnvContentSecretsAndProxy -Content $raw -SessionSecret $SessionSecret -WatchdogSecret $WatchdogSecret
            if ($migrated -ne $raw) {
                [System.IO.File]::WriteAllText($envPath, $migrated, [System.Text.UTF8Encoding]::new($false))
            }
        }
    }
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
    $code = Invoke-NativeSilent -ExePath $ExePath -ArgList @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)")
    return ($code -eq 0)
}

function Find-RealPython([string]$RootDir) {
    $candidates = New-Object System.Collections.Generic.List[string]
    $searchRoots = @()
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $searchRoots += (Join-Path $env:LOCALAPPDATA "Programs\Python")
    }
    $searchRoots += "C:\Program Files"
    $searchRoots += "C:\"

    # 1) Python 3.12 across standard roots (x64 and arm64)
    foreach ($baseRoot in $searchRoots) {
        if ($baseRoot -and (Test-Path -LiteralPath $baseRoot)) {
            $candidates.Add((Join-Path $baseRoot "Python312\python.exe"))
            $candidates.Add((Join-Path $baseRoot "Python312-arm64\python.exe"))
        }
    }

    # 2) Python 3.11 across standard roots (x64 and arm64)
    foreach ($baseRoot in $searchRoots) {
        if ($baseRoot -and (Test-Path -LiteralPath $baseRoot)) {
            $candidates.Add((Join-Path $baseRoot "Python311\python.exe"))
            $candidates.Add((Join-Path $baseRoot "Python311-arm64\python.exe"))
        }
    }

    # 3) Any other Python3* (>= 3.11), sorted descending
    $knownNames = @("Python312", "Python312-arm64", "Python311", "Python311-arm64")
    foreach ($baseRoot in $searchRoots) {
        if ($baseRoot -and (Test-Path -LiteralPath $baseRoot)) {
            $dirs = Get-ChildItem -LiteralPath $baseRoot -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending
            foreach ($d in $dirs) {
                if ($knownNames -notcontains $d.Name) {
                    $candidates.Add((Join-Path $d.FullName "python.exe"))
                }
            }
        }
    }

    # 4) py.exe -3.12 then py.exe -3
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($pyArg in @("-3.12", "-3")) {
            $prevEAP = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            try {
                $resolved = (& $pyLauncher.Source $pyArg -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
                if ($LASTEXITCODE -eq 0 -and $resolved) {
                    $candidates.Add($resolved.Trim())
                }
            } catch {
            } finally {
                $ErrorActionPreference = $prevEAP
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

    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $installerFile = "python-3.12.8-$arch.exe"
    $installerUrl = "https://www.python.org/ftp/python/3.12.8/$installerFile"
    $tempDir = Join-Path $env:TEMP ("colabforge-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

    try {
        $installerPath = Join-Path $tempDir $installerFile
        Invoke-WebRequest -Uri $installerUrl -OutFile $installerPath -UseBasicParsing

        $sig = Get-AuthenticodeSignature -LiteralPath $installerPath
        $subject = if ($null -ne $sig -and $null -ne $sig.SignerCertificate) { $sig.SignerCertificate.Subject } else { "" }
        if ($null -eq $sig -or $sig.Status -ne "Valid" -or ($subject -inotmatch '(?:^|,\s*)CN=(?:"Python Software Foundation"|Python Software Foundation)(?:\s*,|$)')) {
            throw "Authenticode signature verification failed for Python installer ($installerFile)."
        }

        $proc = Start-Process -FilePath $installerPath `
            -ArgumentList @("/quiet", "InstallAllUsers=0", "PrependPath=1", "Include_test=0", "Include_pip=1") `
            -Wait `
            -PassThru

        if ($proc.ExitCode -ne 0) {
            throw "Automatic Python 3.12 installation failed (exit code $($proc.ExitCode)). Please install Python 3.12 from python.org."
        }
    } finally {
        if (Test-Path -LiteralPath $tempDir) {
            Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    foreach ($pyFolder in @("Python312", "Python312-arm64")) {
        $pyDir = Join-Path $env:LOCALAPPDATA "Programs\Python\$pyFolder"
        $pyScripts = Join-Path $pyDir "Scripts"
        if (Test-Path -LiteralPath $pyDir) {
            $env:PATH = "$pyDir;$pyScripts;$env:PATH"
        }
    }

    $installed = Find-RealPython -RootDir $RootDir
    if (-not $installed) {
        throw "Python 3.12 finished installing but python.exe could not be located."
    }
    return $installed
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
        $verTrim = $verRaw.Trim()
        if ($verTrim -cmatch '^v(\d+)\.(\d+)\.(\d+)') {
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

function Find-RealNode {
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
                }
                return $cand
            }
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
        Write-Host "[ColabForge] Node.js 18.18+ not found. Downloading portable Node.js 22 LTS ($nodeArch, no admin required)..." -ForegroundColor Yellow
    }

    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $nodeVersion = "v22.14.0"
    try {
        $index = Invoke-RestMethod -Uri "https://nodejs.org/dist/index.json" -TimeoutSec 15 -ErrorAction Stop
        $lts = $index | Where-Object { ($_.version -cmatch '^v22\.\d+\.\d+$') -and $_.lts } | Select-Object -First 1
        if ($lts -and $lts.version -and ($lts.version -cmatch '^v22\.\d+\.\d+$')) {
            $nodeVersion = $lts.version
        }
    } catch {
    }

    if ($nodeVersion -cnotmatch '^v22\.\d+\.\d+$') {
        throw "Invalid Node.js version string: $nodeVersion"
    }

    $zipFileName = "node-$nodeVersion-$nodeArch.zip"
    $zipUrl = "https://nodejs.org/dist/$nodeVersion/$zipFileName"
    $shaUrl = "https://nodejs.org/dist/$nodeVersion/SHASUMS256.txt"
    $targetDir = Join-Path $env:LOCALAPPDATA "Programs\nodejs"
    $tempDir = Join-Path $env:TEMP ("colabforge-" + [Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

    try {
        $zipPath = Join-Path $tempDir $zipFileName
        $shaPath = Join-Path $tempDir "SHASUMS256.txt"
        $extractStage = Join-Path $tempDir "stage"

        Invoke-WebRequest -Uri $shaUrl -OutFile $shaPath -UseBasicParsing
        $expectedHash = $null
        $shaPattern = "^\s*([0-9a-fA-F]{64})\s+\*?" + [regex]::Escape($zipFileName) + "\s*$"
        foreach ($line in (Get-Content -LiteralPath $shaPath -Encoding ASCII)) {
            if ($line -cmatch $shaPattern) {
                $expectedHash = $Matches[1].ToLowerInvariant()
                break
            }
        }
        if (-not $expectedHash) {
            throw "Could not find SHA-256 checksum for $zipFileName in SHASUMS256.txt."
        }

        Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -UseBasicParsing
        $actualHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne $expectedHash) {
            throw "SHA-256 verification failed for $zipFileName (expected $expectedHash, got $actualHash)."
        }

        Expand-Archive -LiteralPath $zipPath -DestinationPath $extractStage -Force
        $innerDir = Get-ChildItem -LiteralPath $extractStage -Directory | Select-Object -First 1
        if (-not $innerDir) {
            throw "Extracted Node.js archive was empty."
        }

        if (Test-Path -LiteralPath $targetDir) {
            try {
                Remove-Item -LiteralPath $targetDir -Recurse -Force -ErrorAction Stop
            } catch {
                $targetDir = Join-Path $env:LOCALAPPDATA "Programs\nodejs-$nodeVersion"
                if (Test-Path -LiteralPath $targetDir) {
                    Remove-Item -LiteralPath $targetDir -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        }
        New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
        Get-ChildItem -LiteralPath $innerDir.FullName -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $targetDir -Recurse -Force
        }
    } finally {
        if (Test-Path -LiteralPath $tempDir) {
            Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    $npmPath = Join-Path $targetDir "npm.cmd"
    if (-not (Test-ValidNodeDirectory -DirPath $targetDir)) {
        throw "Portable Node.js installation failed: valid node.exe/npm.cmd not found in $targetDir."
    }
    $env:PATH = "$targetDir;$env:PATH"
    return $npmPath
}

function Ensure-ProjectDependencies([string]$RootDir, [switch]$VerboseProgress, [switch]$BuildWeb) {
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
        $venvExit = Invoke-NativeLogged -ExePath $PythonExe -ArgList @("-m", "venv", $VenvDir) -VerboseProgress:$VerboseProgress
        if ($venvExit -ne 0 -or -not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
            throw "Failed to create Python virtual environment at $VenvDir."
        }
    }

    $ReqRuntimePath = Join-Path $BackendDir "requirements-runtime.txt"
    $ReqPath = if (Test-Path -LiteralPath $ReqRuntimePath -PathType Leaf) { $ReqRuntimePath } else { Join-Path $BackendDir "requirements.txt" }
    $importCheckCode = Invoke-NativeSilent -ExePath $VenvPython -ArgList @(
        "-c",
        "import fastapi, uvicorn, pydantic, pydantic_settings, httpx, itsdangerous, cryptography, dotenv, websockets"
    )
    if ($importCheckCode -ne 0) {
        if ($VerboseProgress) {
            Write-Host "[ColabForge] Installing Python backend packages (first run may take 1-2 minutes)..." -ForegroundColor Cyan
        }
        $pipExit = Invoke-NativeLogged -ExePath $VenvPython -ArgList @(
            "-m", "pip", "install", "--disable-pip-version-check", "--prefer-binary", "--quiet", "-r", $ReqPath
        ) -VerboseProgress:$VerboseProgress
        if ($pipExit -ne 0) {
            throw "pip install failed for $ReqPath."
        }
    }

    $WebDir = Join-Path $RootDir "apps\web"
    $NextBin = Join-Path $WebDir "node_modules\.bin\next.cmd"
    if (-not (Test-Path -LiteralPath $NextBin -PathType Leaf)) {
        if ($VerboseProgress) {
            Write-Host "[ColabForge] Installing Node.js UI packages (first run may take 1-2 minutes)..." -ForegroundColor Cyan
        }
        Push-Location -LiteralPath $WebDir
        try {
            $npmExit = Invoke-NativeLogged -ExePath $NpmCmd -ArgList @("install", "--no-audit", "--no-fund") -VerboseProgress:$VerboseProgress
            if ($npmExit -ne 0) {
                throw "npm install failed in apps/web."
            }
        } finally {
            Pop-Location
        }
    }

    $BuildIdPath = Join-Path $WebDir ".next\BUILD_ID"
    if ($BuildWeb -and -not (Test-Path -LiteralPath $BuildIdPath -PathType Leaf)) {
        if ($VerboseProgress) {
            Write-Host "[ColabForge] Building optimized UI bundle once for fast startup..." -ForegroundColor Cyan
        }
        Push-Location -LiteralPath $WebDir
        try {
            $env:NEXT_PUBLIC_API_URL = "http://127.0.0.1:8000"
            $env:NEXT_PUBLIC_WS_URL = "ws://127.0.0.1:8000/ws/agent"
            $buildExit = Invoke-NativeLogged -ExePath $NpmCmd -ArgList @("run", "build") -VerboseProgress:$VerboseProgress
            if ($buildExit -ne 0 -or -not (Test-Path -LiteralPath $BuildIdPath -PathType Leaf)) {
                if ($VerboseProgress) {
                    Write-Host "[ColabForge] WARNING: Production UI build skipped; falling back to dev mode." -ForegroundColor Yellow
                }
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
