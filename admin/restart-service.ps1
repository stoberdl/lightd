<#
.SYNOPSIS
    Restart lightd when it is running under the boot task.

.DESCRIPTION
    Once lightd is started by the lightd-boot scheduled task it runs under a
    token an ordinary user session cannot signal - Stop-Process and taskkill
    both return Access Denied. That is good for security and awkward for
    deploying code, so this script restarts it with elevation.

    Prefer POST http://127.0.0.1:8787/admin/restart from a localhost caller;
    it needs no elevation. Use this when that endpoint is unavailable, which
    includes the first deploy of the endpoint itself.
#>

$ErrorActionPreference = 'Continue'

$isAdmin = ([Security.Principal.WindowsPrincipal] `
            [Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "must run elevated" -ForegroundColor Red
    exit 1
}

Write-Host "stopping the boot task and any running lightd..."
Stop-ScheduledTask -TaskName 'lightd-boot' -ErrorAction SilentlyContinue

Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*serve.py*' } |
    ForEach-Object {
        Write-Host "   killing lightd pid $($_.ProcessId)"
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }

Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*supervise.ps1*' } |
    ForEach-Object {
        Write-Host "   killing supervisor pid $($_.ProcessId)"
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }

Start-Sleep -Seconds 3
Write-Host "starting the boot task again..."
Start-ScheduledTask -TaskName 'lightd-boot'

for ($i = 1; $i -le 15; $i++) {
    Start-Sleep -Seconds 5
    try {
        $h = Invoke-RestMethod 'http://127.0.0.1:8787/healthz' -TimeoutSec 4
        if ($h.ok) { Write-Host "lightd healthy after ~$($i*5)s" -ForegroundColor Green; break }
    } catch { }
}

try {
    $v = Invoke-RestMethod 'http://127.0.0.1:8787/healthz' -TimeoutSec 4
    Write-Host ($v | ConvertTo-Json -Compress)
} catch {
    Write-Host "lightd did not come back - see D:\lightd\logs\lightd.err.log" -ForegroundColor Red
}
