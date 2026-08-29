# Keep lightd alive.
#
# Run on a schedule: checks the health endpoint and starts the service if it is
# not answering. Safe to run repeatedly - it never starts a second copy.

$ErrorActionPreference = 'Stop'
$root   = 'D:\lightd'
$python = "$root\.venv\Scripts\pythonw.exe"
$logDir = "$root\logs"
$stamp  = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'

New-Item -ItemType Directory -Path $logDir -Force | Out-Null

function Write-Log($msg) {
    Add-Content -Path "$logDir\watchdog.log" -Value "$stamp  $msg" -Encoding utf8
}

# Healthy already?
try {
    $r = Invoke-RestMethod -Uri 'http://127.0.0.1:8787/healthz' -TimeoutSec 5
    if ($r.ok) { exit 0 }
} catch {
    # not answering - fall through and start it
}

# Don't race a copy that is mid-startup but not yet listening.
$existing = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like '*serve.py*' }
if ($existing) {
    Write-Log "serve.py already running (pid $($existing.ProcessId)) but not healthy yet; leaving it"
    exit 0
}

Write-Log 'lightd not responding - starting it'
Start-Process -FilePath $python `
              -ArgumentList "$root\serve.py" `
              -WorkingDirectory $root `
              -WindowStyle Hidden `
              -RedirectStandardOutput "$logDir\lightd.out.log" `
              -RedirectStandardError  "$logDir\lightd.err.log"

Start-Sleep -Seconds 6
try {
    $r = Invoke-RestMethod -Uri 'http://127.0.0.1:8787/healthz' -TimeoutSec 5
    Write-Log ("started ok: " + ($r | ConvertTo-Json -Compress))
} catch {
    Write-Log "FAILED to start: $($_.Exception.Message)"
    exit 1
}
