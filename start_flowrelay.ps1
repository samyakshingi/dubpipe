# FlowRelay + DubPipe Unified Windows Launcher (PowerShell 5.1)
param(
    [switch]$NoTunnel
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

$EnvFile = Join-Path $RepoRoot ".env"
$FlowRelayPython = Join-Path $RepoRoot "flowrelay\venv\Scripts\python.exe"
$DubPipeExe = Join-Path $RepoRoot ".venv\Scripts\dubpipe.exe"
$CloudflaredExe = Join-Path $RepoRoot "flowrelay\cloudflared.exe"
$LogsDir = Join-Path $RepoRoot "flowrelay\logs"

function Read-SharedText {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return "" }
    $fs = $null
    $sr = $null
    try {
        $fs = [System.IO.File]::Open(
            $Path,
            [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read,
            [System.IO.FileShare]::ReadWrite
        )
        $sr = New-Object System.IO.StreamReader($fs)
        return $sr.ReadToEnd()
    } catch {
        return ""
    } finally {
        if ($sr) { $sr.Dispose() }
        if ($fs) { $fs.Dispose() }
    }
}

function Set-EnvVarLine {
    param(
        [string]$FilePath,
        [string]$Key,
        [string]$Value
    )
    # Updates only the target key line in UTF-8 (no BOM); never prints other lines or secrets.
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $lines = [System.IO.File]::ReadAllLines($FilePath)
    $pattern = "^\s*" + [regex]::Escape($Key) + "\s*="
    $updated = $false
    for ($i = 0; $i -lt $lines.Length; $i++) {
        if ($lines[$i] -match $pattern) {
            $lines[$i] = "$Key=$Value"
            $updated = $true
            break
        }
    }
    if (-not $updated) {
        $lines = @($lines) + "$Key=$Value"
    }
    [System.IO.File]::WriteAllLines($FilePath, $lines, $utf8NoBom)
}

if (-not (Test-Path $EnvFile)) {
    Write-Host "[ERROR] Missing root .env file at $EnvFile. Copy .env.example to .env and fill it in." -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $FlowRelayPython)) {
    Write-Host "[ERROR] Missing FlowRelay Python venv at $FlowRelayPython." -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $DubPipeExe)) {
    Write-Host "[ERROR] Missing DubPipe CLI executable at $DubPipeExe." -ForegroundColor Red
    exit 1
}

# Read only non-secret tunnel and Studio UI settings from root .env
$TunnelUrl = ""
$LocalPort = 8000
$StudioUiPort = 8080
foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
    if ($line -match '^\s*(CLOUDFLARE_TUNNEL_URL|TUNNEL_URL)\s*=\s*(.+?)\s*$') {
        $val = $Matches[2].Trim('"').Trim("'")
        if ($val -and -not $TunnelUrl) {
            $TunnelUrl = $val.TrimEnd('/')
        }
    } elseif ($line -match '^\s*PORT_LOCAL_SERVER\s*=\s*(\d+)\s*$') {
        $LocalPort = [int]$Matches[1]
    } elseif ($line -match '^\s*STUDIO_UI_PORT\s*=\s*(\d+)\s*$') {
        $StudioUiPort = [int]$Matches[1]
    }
}

$WebDistIndex = Join-Path $RepoRoot "flowrelay\web\dist\index.html"
if (-not (Test-Path $WebDistIndex)) {
    Write-Host "[WARN] Web Studio build missing at $WebDistIndex." -ForegroundColor Yellow
    Write-Host "       Build it with: cd flowrelay\web; npm run build" -ForegroundColor Yellow
} else {
    Write-Host "[OK] Web Studio UI ready: http://127.0.0.1:$StudioUiPort" -ForegroundColor Green
}

$TunnelProc = $null
$TunnelReady = $false

if ($TunnelUrl) {
    $HealthUrl = "$TunnelUrl/health"
    try {
        $resp = Invoke-WebRequest -Uri $HealthUrl -Method Get -TimeoutSec 4 -UseBasicParsing -ErrorAction Stop
        if ($resp.StatusCode -eq 200) {
            Write-Host "[OK] Existing Cloudflare Tunnel reachable ($($resp.StatusCode))." -ForegroundColor Green
            $TunnelReady = $true
        }
    } catch {
        $TunnelReady = $false
    }
}

if (-not $TunnelReady -and -not $NoTunnel) {
    if (Test-Path $CloudflaredExe) {
        if (-not (Test-Path $LogsDir)) {
            New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
        }
        $OutLog = Join-Path $LogsDir "cloudflared_stdout.log"
        $ErrLog = Join-Path $LogsDir "cloudflared_stderr.log"
        Remove-Item $OutLog, $ErrLog -Force -ErrorAction SilentlyContinue

        Write-Host "[INFO] Starting auto-managed Cloudflare Tunnel (HTTP/2 -> 127.0.0.1:$LocalPort)..." -ForegroundColor Cyan
        $TunnelProc = Start-Process `
            -FilePath $CloudflaredExe `
            -ArgumentList @("tunnel", "--protocol", "http2", "--url", "http://127.0.0.1:$LocalPort") `
            -RedirectStandardOutput $OutLog `
            -RedirectStandardError $ErrLog `
            -NoNewWindow `
            -PassThru

        $NewUrl = ""
        $Registered = $false
        $Deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $Deadline) {
            if ($TunnelProc.HasExited) { break }
            $combined = (Read-SharedText $OutLog) + "`n" + (Read-SharedText $ErrLog)
            if (-not $NewUrl -and $combined -match '(https://[a-z0-9-]+\.trycloudflare\.com)') {
                $NewUrl = $Matches[1].TrimEnd('/')
            }
            if ($combined -match 'Registered tunnel connection') {
                $Registered = $true
            }
            if ($NewUrl -and $Registered) { break }
            Start-Sleep -Milliseconds 500
        }

        if ($NewUrl -and $Registered) {
            Set-EnvVarLine -FilePath $EnvFile -Key "CLOUDFLARE_TUNNEL_URL" -Value $NewUrl
            $env:CLOUDFLARE_TUNNEL_URL = $NewUrl
            $TunnelUrl = $NewUrl
            $TunnelReady = $true
            Write-Host "[OK] Auto-managed tunnel ready & saved to .env: $NewUrl" -ForegroundColor Green
        } elseif ($NewUrl) {
            Set-EnvVarLine -FilePath $EnvFile -Key "CLOUDFLARE_TUNNEL_URL" -Value $NewUrl
            $env:CLOUDFLARE_TUNNEL_URL = $NewUrl
            Write-Host "[WARN] Tunnel URL captured ($NewUrl) but edge registration still pending; continuing." -ForegroundColor Yellow
        } else {
            Write-Host "[WARN] Could not capture quick-tunnel URL within 30s (see $ErrLog)." -ForegroundColor Yellow
            Write-Host "       Dubbing, Telegram review, and YouTube Shorts still work without it." -ForegroundColor Yellow
        }
    } else {
        Write-Host "[WARN] $CloudflaredExe not found; Instagram publishing needs an active tunnel." -ForegroundColor Yellow
    }
} elseif ($NoTunnel) {
    Write-Host "[INFO] -NoTunnel specified; skipping auto-managed cloudflared launch." -ForegroundColor Cyan
}

$ExitCode = 0
try {
    Write-Host "[INFO] Launching FlowRelay + DubPipe (Ctrl+C to stop)..." -ForegroundColor Cyan
    & $FlowRelayPython -m flowrelay.main
    $ExitCode = $LASTEXITCODE
} finally {
    if ($TunnelProc -and -not $TunnelProc.HasExited) {
        Write-Host "[INFO] Stopping managed Cloudflare Tunnel (PID $($TunnelProc.Id))..." -ForegroundColor Cyan
        Stop-Process -Id $TunnelProc.Id -Force -ErrorAction SilentlyContinue
    }
}
exit $ExitCode
