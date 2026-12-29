param(
    [string]$Repo = "C:\Users\LOQ\Projects\docmaker-mcp",
    [string]$HomeDir = "C:\Users\LOQ\.docmaker-mcp",
    [string]$ProjectsDir = "C:\Users\LOQ\Projects\docmaker-projects",
    [int]$Port = 8765,
    [int]$IntervalSeconds = 20
)

$ErrorActionPreference = "SilentlyContinue"
$UserHome = Split-Path $HomeDir -Parent
$env:USERPROFILE = $UserHome
$env:HOME = $UserHome
$env:APPDATA = Join-Path $UserHome "AppData\Roaming"
$env:LOCALAPPDATA = Join-Path $UserHome "AppData\Local"
$LogDir = Join-Path $HomeDir "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "watchdog.log"

function Write-Log([string]$Message) {
    Add-Content -Path $LogFile -Value ("{0} {1}" -f (Get-Date -Format o), $Message)
}

# One watchdog per user session.
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, "Global\DocmakerMcpWatchdog", [ref]$createdNew)
if (-not $createdNew) { exit 0 }

# Load local secrets into this process only; never log them.
$EnvFile = Join-Path $HomeDir ".env"
if (Test-Path $EnvFile) {
    foreach ($line in Get-Content $EnvFile) {
        $t = $line.Trim()
        if (-not $t -or $t.StartsWith("#")) { continue }
        $idx = $t.IndexOf("=")
        if ($idx -lt 1) { continue }
        $k = $t.Substring(0, $idx).Trim()
        $v = $t.Substring($idx + 1).Trim().Trim('"').Trim("'")
        if ($k -and -not [Environment]::GetEnvironmentVariable($k, "Process")) {
            [Environment]::SetEnvironmentVariable($k, $v, "Process")
        }
    }
}

$env:DOCMAKER_HOME = $HomeDir
$env:DOCMAKER_PROJECTS_DIR = $ProjectsDir
$Python = "C:\Users\LOQ\AppData\Local\Programs\Python\Python311\python.exe"
$Tailscale = "C:\Program Files\Tailscale\tailscale.exe"
$HealthUrl = "http://127.0.0.1:$Port/health"
$FallbackDns = "laptop-0c5498cl.tail24e5c2.ts.net"

function Get-TailscaleDns {
    try {
        $j = & $Tailscale status --json 2>$null | ConvertFrom-Json
        if ($j.Self.DNSName) { return $j.Self.DNSName.TrimEnd(".") }
    } catch {}
    return $FallbackDns
}

function Test-Health {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri $HealthUrl -TimeoutSec 3
        return $r.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Test-PublicHealth([string]$Dns) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri "https://$Dns/health" -TimeoutSec 8
        return $r.StatusCode -eq 200
    } catch {
        return $false
    }
}

function Set-ConnectorUrl([string]$Dns) {
    $pluginKey = [Environment]::GetEnvironmentVariable("DOCMAKER_MCP_PLUGIN_KEY", "Process")
    if (-not $pluginKey) { return }
    $url = "https://$Dns/mcp?key=$pluginKey"
    $urlFile = Join-Path $HomeDir "chatgpt-connector-url.txt"
    $existing = if (Test-Path $urlFile) { (Get-Content $urlFile -Raw).Trim() } else { "" }
    if ($existing -ne $url) {
        Set-Content -Path $urlFile -Value $url -NoNewline -Encoding ascii
        Write-Log "connector URL file updated for host $Dns"
    }
}

function Start-Funnel {
    try {
        Start-Process -FilePath $Tailscale -ArgumentList @("funnel", "--bg", "$Port") -WindowStyle Hidden | Out-Null
    } catch {
        Write-Log "funnel start error: $_"
    }
}

function Repair-Funnel([string]$Dns) {
    try {
        $st = (& $Tailscale funnel status 2>&1 | Out-String)
        $hasProxy = $st -match [regex]::Escape("proxy http://127.0.0.1:$Port")
        if (-not $hasProxy) {
            Write-Log "funnel config missing; re-applying"
            Start-Funnel
            Start-Sleep -Seconds 2
            return
        }
        if (-not (Test-PublicHealth $Dns)) {
            Write-Log "public funnel health failed; resetting funnel"
            & $Tailscale funnel reset 2>$null | Out-Null
            Start-Sleep -Seconds 1
            Start-Funnel
            Start-Sleep -Seconds 3
            if (Test-PublicHealth $Dns) { Write-Log "public funnel recovered" } else { Write-Log "public funnel still unhealthy" }
        }
    } catch {
        Write-Log "funnel repair error: $_"
    }
}

function Ensure-Server {
    if (Test-Health) { return }
    $dns = Get-TailscaleDns
    $allowed = "$dns,127.0.0.1:$Port,localhost:$Port"
    Write-Log "starting docmaker http server on 127.0.0.1:$Port (allowed host $dns)"
    $out = Join-Path $LogDir "server.out.log"
    $err = Join-Path $LogDir "server.err.log"
    $serverArgs = @(
        (Join-Path $Repo "run_server.py"),
        "--transport", "streamable-http",
        "--host", "127.0.0.1",
        "--port", "$Port",
        "--allowed-hosts", $allowed
    )
    Start-Process -FilePath $Python -ArgumentList $serverArgs -WorkingDirectory $Repo `
        -RedirectStandardOutput $out -RedirectStandardError $err -WindowStyle Hidden | Out-Null
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Health) { break }
    }
    if (Test-Health) { Write-Log "server health OK" } else { Write-Log "server failed health check" }
}

Write-Log "watchdog started"
$loop = 0
while ($true) {
    try {
        $dns = Get-TailscaleDns
        Set-ConnectorUrl $dns
        Ensure-Server
        if ($loop % 3 -eq 0) { Repair-Funnel $dns }
        $loop++
    } catch {
        Write-Log "loop error: $_"
    }
    Start-Sleep -Seconds $IntervalSeconds
}
