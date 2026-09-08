# Supervisor for the whole apartment stack: two VMs and two services.
#
# Task Scheduler registration is denied to non-admin accounts on this machine,
# so this long-lived loop does the same job: start each thing, then keep
# checking and restart it if it stops answering. Launched at logon from the
# Startup folder via lightd.vbs (which runs it with no console window), and
# also registered as the scheduled task `lightd-boot`.
#
# Four things, not two:
#
#   Home Assistant (VM)  observes power, brightness and reachability for every
#                        light, and is the fast local path for control.
#   Ubuntu (VM)          the Discord bot. On NAT, deliberately - it must not be
#                        able to reach the dashboard or the lights.
#   lightd               scenes, themes, the day cycle, all automation.
#   dashboard            the proxy on 8790 that the browser and the panel talk
#                        to; it attaches the bearer token so no page sees it.
#
# Any one of them down means part of the apartment stops working, so all four
# are watched - but VMs and services are watched differently. See below.

$ErrorActionPreference = 'Continue'

# Only one supervisor. Two are started on this machine - the `lightd-boot`
# scheduled task at boot, and lightd.vbs from the Startup folder at logon - and
# both were previously left running. That was harmless when the loop only ever
# said "start it if nothing answers", but now that each supervisor tracks the
# PID it started, a second one would keep spawning copies that lose the port
# bind and exit. First one in wins; the other returns immediately.
#
# A lock file rather than a named mutex: the boot task runs as a service in
# session 0 and the Startup copy runs in the desktop session, so the guard has
# to cross sessions - and a `Global\` mutex needs a privilege this non-admin
# account does not have. An exclusive file handle needs none, and Windows drops
# it automatically when the holder dies, so a hard reset cannot wedge it.
$root = 'D:\lightd'
try {
    $lock = [System.IO.File]::Open("$root\supervisor.lock",
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None)
} catch { return }

$logDir   = "$root\logs"
$interval = 60          # seconds between checks
$maxLog   = 2MB
$vmrun    = 'D:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe'
$haHostFile = "$root\data\ha.host"

New-Item -ItemType Directory -Path $logDir -Force | Out-Null

function Write-Log($msg) {
    $line = "{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    $path = "$logDir\watchdog.log"
    if ((Test-Path $path) -and (Get-Item $path).Length -gt $maxLog) {
        Move-Item $path "$logDir\watchdog.1.log" -Force
    }
    Add-Content -Path $path -Value $line -Encoding utf8
}

# ---------------------------------------------------------------- the VMs --
#
# A VM is never recycled the way a service is. A service that stops answering
# has usually wedged and is cheap to restart; a VM that stops answering is
# often just booting, applying updates or busy, and killing it costs a dirty
# shutdown of a real filesystem. So the rule here is only ever "start it if
# VMware says it is not running" - nothing in this script kills a live VM.
#
# The one exception this guards against is the failure that caused all of
# this: a vmware-vmx process left alive holding 4.4 GB and an exclusive lock
# on the disk, while VMware itself reported the VM as powered off. That state
# cannot be cleared without administrator rights, so it is detected and
# logged loudly rather than papered over.
$vms = @(
    # Order matters and is the order of this array - `Sort-Object Order` does
    # not read a key off a hashtable in PS 5.1 and quietly reversed these,
    # which would start the Discord bot before the lights at boot.
    @{
        # First: the lights are the point of the machine, and lightd spends
        # its first minute trying to reach this.
        Name = 'home-assistant'
        Vmx  = 'D:\VMs\HomeAssistant\HomeAssistant.vmx'
    },
    @{
        Name = 'ubuntu-bot'
        Vmx  = 'D:\Users\owner\Documents\Virtual Machines\Ubuntu 64-bit\Ubuntu 64-bit.vmx'
    }
)

function Get-RunningVms {
    try {
        $out = & $vmrun -T ws list 2>$null
        return @($out | Where-Object { $_ -like '*.vmx' })
    } catch {
        Write-Log "vmrun list failed: $($_.Exception.Message)"
        return @()
    }
}

function Test-VmRunning($vm, $running) {
    return ($running -contains $vm.Vmx)
}

function Start-Vm($vm) {
    # A stale vmx process holding the lock will make this fail every time, so
    # say which case we are in rather than retrying silently forever.
    $stale = Get-ChildItem -Path (Split-Path $vm.Vmx) -Filter '*.lck' -Force -ErrorAction SilentlyContinue
    if ($stale) {
        Write-Log ("{0}: stale .lck present - a wedged vmware-vmx may still hold this VM's disk. Needs an elevated kill." -f $vm.Name)
    }
    Write-Log ("starting VM {0}" -f $vm.Name)
    try {
        $out = & $vmrun -T ws start $vm.Vmx nogui 2>&1
        if ($LASTEXITCODE -ne 0) { Write-Log ("{0}: vmrun start said: {1}" -f $vm.Name, ($out -join ' ')) }
        else                     { Write-Log ("{0}: powered on" -f $vm.Name) }
    } catch {
        Write-Log ("{0}: start failed - {1}" -f $vm.Name, $_.Exception.Message)
    }
}

# Home Assistant is a VM with a DHCP lease, and the lease moves. It was pinned
# in ha.py as .73; the lease became .71, every HA call failed with a connect
# timeout, and the breaker read that as "the network is gone" - so the whole
# dashboard reported the apartment unreachable while HA answered perfectly on
# another address. Ask VMware where it actually is instead of guessing.
function Sync-HaHost {
    try {
        $ip = (& $vmrun -T ws getGuestIPAddress 'D:\VMs\HomeAssistant\HomeAssistant.vmx' 2>$null | Select-Object -First 1)
    } catch { return $false }
    if (-not $ip) { return $false }
    $ip = $ip.Trim()
    if ($ip -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { return $false }

    $old = ''
    if (Test-Path $haHostFile) { $old = (Get-Content $haHostFile -Raw).Trim() }
    if ($ip -eq $old) { return $false }

    # ascii, not utf8: PowerShell 5.1's `-Encoding utf8` writes a BOM, and a
    # BOM in front of an IP address produces a host that does not resolve.
    # An IPv4 address has no character that needs anything richer.
    Set-Content -Path $haHostFile -Value $ip -Encoding ascii -NoNewline
    Write-Log ("home assistant moved: {0} -> {1}; recycling lightd to pick it up" -f $old, $ip)
    return $true
}

# ----------------------------------------------------------- the services --
#
# Health is judged by asking over HTTP, never by looking for the process.
# Win32_Process reports an empty CommandLine for our own pythonw processes on
# this box, so the old `-like '*serve.py*'` match never fired - and it could not
# have told the two apart anyway, since both services are a file named serve.py
# run under pythonw. A PID from Start-Process -PassThru is unambiguous.
$services = @(
    @{
        Name   = 'lightd'
        Exe    = "$root\.venv\Scripts\pythonw.exe"
        Args   = @("$root\serve.py")
        Cwd    = $root
        Health = 'http://127.0.0.1:8787/healthz'
        Pid    = $null
    },
    @{
        # The Store `python.exe` is a stub that prints an advert and exits, so
        # this is pinned to the real interpreter. --no-browser because nothing
        # is logged in to look at a tab at boot time.
        Name   = 'dashboard'
        Exe    = 'D:\Apps\Python312\pythonw.exe'
        Args   = @('C:\Users\owner\Desktop\Lights\serve.py', '--no-browser')
        Cwd    = 'C:\Users\owner\Desktop\Lights'
        Health = 'http://127.0.0.1:8790/api/config'
        Pid    = $null
    }
)

function Test-Healthy($svc) {
    try {
        $r = Invoke-WebRequest -Uri $svc.Health -TimeoutSec 5 -UseBasicParsing
        return $r.StatusCode -eq 200
    } catch { return $false }
}

function Start-Service-Proc($svc) {
    Write-Log ("starting {0}" -f $svc.Name)
    try {
        $p = Start-Process -FilePath $svc.Exe `
                           -ArgumentList $svc.Args `
                           -WorkingDirectory $svc.Cwd `
                           -WindowStyle Hidden `
                           -RedirectStandardOutput ("{0}\{1}.out.log" -f $logDir, $svc.Name) `
                           -RedirectStandardError  ("{0}\{1}.err.log" -f $logDir, $svc.Name) `
                           -PassThru
        $svc.Pid = $p.Id
    } catch {
        Write-Log ("{0} would not start: {1}" -f $svc.Name, $_.Exception.Message)
        return
    }
    Start-Sleep -Seconds 8
    if (Test-Healthy $svc) { Write-Log ("{0} healthy (pid {1})" -f $svc.Name, $svc.Pid) }
    else                   { Write-Log ("{0} did not come up; see {1}.err.log" -f $svc.Name, $svc.Name) }
}

# --------------------------------------------------------------- the loop --

Write-Log "supervisor started (pid $PID)"

# Bring the VMs up first and stagger them. Two VMs booting at once on one
# spinning-rust-era laptop disk turns a 40-second boot into several minutes,
# and Home Assistant is the one the lights need.
$runningNow = Get-RunningVms
foreach ($vm in $vms) {
    if (-not (Test-VmRunning $vm $runningNow)) {
        Start-Vm $vm
        Start-Sleep -Seconds 30
    } else {
        Write-Log ("{0}: already running" -f $vm.Name)
    }
}

$failures = @{}
foreach ($s in $services) { $failures[$s.Name] = 0 }
$tick = 0

while ($true) {
    # --- VMs: start what is not running, never touch what is ---------------
    $running = Get-RunningVms
    foreach ($vm in $vms) {
        if (-not (Test-VmRunning $vm $running)) {
            Write-Log ("{0}: not running" -f $vm.Name)
            Start-Vm $vm
        }
    }

    # --- has Home Assistant's address moved? -------------------------------
    # Every fifth pass (~5 min). vmrun's guest query is not free and the answer
    # changes at most once per DHCP lease.
    if (($tick % 5) -eq 0) {
        if (Sync-HaHost) {
            # lightd reads the address once at import, so it has to come back.
            $ld = $services | Where-Object { $_.Name -eq 'lightd' }
            if ($ld.Pid) { Stop-Process -Id $ld.Pid -Force -ErrorAction SilentlyContinue }
        }
    }
    $tick++

    # --- services ----------------------------------------------------------
    foreach ($svc in $services) {
        if (Test-Healthy $svc) {
            $failures[$svc.Name] = 0
            continue
        }
        # Not answering. If we know we started it, give it a couple of cycles
        # before killing it - a slow apply or a long Claude run can block the
        # health check briefly, and recycling mid-command is worse than waiting.
        $proc = $null
        if ($svc.Pid) { $proc = Get-Process -Id $svc.Pid -ErrorAction SilentlyContinue }
        if ($proc) {
            $failures[$svc.Name]++
            Write-Log ("{0} unhealthy but alive (pid {1}), strike {2}" -f $svc.Name, $svc.Pid, $failures[$svc.Name])
            if ($failures[$svc.Name] -ge 3) {
                Write-Log ("recycling {0}" -f $svc.Name)
                Stop-Process -Id $svc.Pid -Force -ErrorAction SilentlyContinue
                Start-Sleep -Seconds 3
                Start-Service-Proc $svc
                $failures[$svc.Name] = 0
            }
        } else {
            # Either it was never started by us, or it has exited. Something
            # else may still hold the port (a hand-started copy from an earlier
            # session); the bind will fail harmlessly and the next health check
            # will pass, so this is safe to attempt either way.
            Start-Service-Proc $svc
            $failures[$svc.Name] = 0
        }
    }
    Start-Sleep -Seconds $interval
}
