<#
.SYNOPSIS
    Everything lightd needs that requires administrator rights, in one run.

.DESCRIPTION
    Four jobs, each independent and each idempotent - re-running is safe:

      1. Network profile   Public -> Private, so Windows Firewall will accept
                           inbound connections at all.
      2. Firewall rules    Open UDP 4002 to the wifi LAN (Govee LAN replies)
                           and TCP 8787 to the VM's NAT subnet ONLY.
      3. Power             Stop the machine sleeping, and stop Windows powering
                           down the Wi-Fi and Bluetooth radios to save power.
      4. Boot start        A scheduled task so lightd runs after a reboot,
                           without anyone logging in.

.NOTES
    Run from an ELEVATED PowerShell:
        powershell -ExecutionPolicy Bypass -File D:\lightd\admin\setup-elevated.ps1

    Preview without changing anything:
        ... -File D:\lightd\admin\setup-elevated.ps1 -DryRun

    Skip the boot task (it is the only part that needs your password):
        ... -File D:\lightd\admin\setup-elevated.ps1 -SkipBootTask
#>

[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$SkipBootTask,
    # Register the boot task with S4U logon: no password is stored at all.
    # Requires the Govee key to be machine-scoped first - see
    # admin\rekey-machine-scope.ps1. Use this when the account signs in with a
    # PIN, because Windows then has no password to hand the scheduler.
    [switch]$NoPassword
)

$ErrorActionPreference = 'Continue'

# --- what this machine looks like -------------------------------------------
$WifiSubnet = '192.168.0.0/24'      # the apartment LAN, where the lights are
$VmSubnet   = '192.168.1.95/24'    # VMware VMnet8 NAT, where the VM is
$ApiPort    = 8787
$LanPort    = 4002                  # Govee devices reply here
$Root       = 'D:\lightd'
$Python     = "$Root\.venv\Scripts\pythonw.exe"
$TaskName   = 'lightd-boot'

$script:Changed = @()
$script:Skipped = @()
$script:Failed  = @()

function Step($name, [scriptblock]$action) {
    Write-Host "`n== $name" -ForegroundColor Cyan
    if ($DryRun) { Write-Host "   (dry run - not applied)" -ForegroundColor DarkGray; return }
    try { & $action }
    catch {
        Write-Host "   FAILED: $($_.Exception.Message)" -ForegroundColor Red
        $script:Failed += $name
    }
}

# --- guard ------------------------------------------------------------------
$isAdmin = ([Security.Principal.WindowsPrincipal] `
            [Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
    Write-Host "This script must run as administrator." -ForegroundColor Red
    Write-Host "Right-click PowerShell -> Run as administrator, then:" -ForegroundColor Yellow
    Write-Host "  powershell -ExecutionPolicy Bypass -File $PSCommandPath"
    exit 1
}

Write-Host "lightd elevated setup" -ForegroundColor Green
if ($DryRun) { Write-Host "DRY RUN - nothing will be changed" -ForegroundColor Yellow }


# === 1. network profile =====================================================
Step "Network profile -> Private" {
    $profiles = Get-NetConnectionProfile | Where-Object { $_.NetworkCategory -eq 'Public' }
    if (-not $profiles) {
        Write-Host "   already Private/Domain on every interface"
        $script:Skipped += 'network profile'
        return
    }
    foreach ($p in $profiles) {
        Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private
        Write-Host "   '$($p.Name)' ($($p.InterfaceAlias)) -> Private"
        $script:Changed += "profile $($p.Name)"
    }
}


# === 2. firewall ============================================================
# Scope matters more than the port here. 8787 is opened to the VM subnet only,
# never to the wifi LAN - that is what keeps the API off your home network.
Step "Firewall rules" {
    $rules = @(
        @{ Name = 'lightd - Govee LAN replies'
           Port = $LanPort;  Protocol = 'UDP'; Remote = $WifiSubnet
           Why  = 'Govee devices reply to UDP 4002' },
        @{ Name = 'lightd - API from VM'
           Port = $ApiPort;  Protocol = 'TCP'; Remote = $VmSubnet
           Why  = 'the VM only; NOT the wifi LAN' }
    )

    foreach ($r in $rules) {
        $existing = Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue
        if ($existing) {
            Remove-NetFirewallRule -DisplayName $r.Name
            Write-Host "   replacing existing rule '$($r.Name)'"
        }
        New-NetFirewallRule -DisplayName $r.Name `
            -Direction Inbound -Action Allow `
            -Protocol $r.Protocol -LocalPort $r.Port `
            -RemoteAddress $r.Remote `
            -Profile Private `
            -Description $r.Why | Out-Null
        Write-Host "   allow $($r.Protocol)/$($r.Port) from $($r.Remote)  - $($r.Why)"
        $script:Changed += "firewall $($r.Protocol)/$($r.Port)"
    }

    # Make it explicit that nothing opened the API to the wifi LAN.
    $bad = Get-NetFirewallRule -Direction Inbound -Enabled True -ErrorAction SilentlyContinue |
           Where-Object { $_.DisplayName -like 'lightd*' } |
           ForEach-Object {
               $f = $_ | Get-NetFirewallAddressFilter
               if ($f.RemoteAddress -eq 'Any') { $_.DisplayName }
           }
    if ($bad) {
        Write-Host "   WARNING: these lightd rules accept ANY source: $($bad -join ', ')" -ForegroundColor Red
    } else {
        Write-Host "   verified: no lightd rule accepts traffic from Any"
    }
}


# === 3. power ===============================================================
# The most common reason a machine like this quietly stops being a brain.
Step "Power settings" {
    powercfg /change standby-timeout-ac 0    | Out-Null
    powercfg /change hibernate-timeout-ac 0  | Out-Null
    powercfg /change disk-timeout-ac 0       | Out-Null
    Write-Host "   sleep, hibernate and disk timeouts disabled on AC"
    $script:Changed += 'power timeouts'

    # Stop Windows switching off the radios to save power.
    # Set-NetAdapterPowerManagement takes no -AllowComputerToTurnOffDevice
    # parameter: fetch the object, set the property, pass it back.
    foreach ($alias in @('Wi-Fi')) {
        try {
            $pm = Get-NetAdapterPowerManagement -Name $alias -ErrorAction Stop
            $pm.AllowComputerToTurnOffDevice = 'Disabled'
            Set-NetAdapterPowerManagement -InputObject $pm -ErrorAction Stop
            $now = (Get-NetAdapterPowerManagement -Name $alias).AllowComputerToTurnOffDevice
            Write-Host "   '$alias' AllowComputerToTurnOffDevice = $now"
            $script:Changed += "power mgmt $alias"
        } catch {
            Write-Host "   '$alias' - could not change power management: $($_.Exception.Message)" -ForegroundColor Yellow
            Write-Host "   (Device Manager -> adapter -> Power Management tab)" -ForegroundColor DarkGray
        }
    }

    # Bluetooth is a PnP radio, not a net adapter, so it is set differently.
    # Enable=$false here means "do not let the computer power this device down".
    try {
        $bt = @(Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable -ErrorAction Stop |
                Where-Object { $_.InstanceName -match 'BTH|USB' })
        $done = 0
        foreach ($d in $bt) {
            try {
                Set-CimInstance -InputObject $d -Property @{ Enable = $false } -ErrorAction Stop
                $done++
            } catch { }
        }
        if ($done) {
            Write-Host "   power saving disabled on $done Bluetooth/USB device(s)"
            $script:Changed += 'bluetooth power mgmt'
        } else {
            Write-Host "   no Bluetooth power-management entries could be set"
            Write-Host "   (Device Manager -> Bluetooth radio -> Power Management)" -ForegroundColor DarkGray
        }
    } catch {
        Write-Host "   Bluetooth power management unchanged: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}


# === 4. start at boot =======================================================
# The Govee API key is DPAPI-encrypted to this user's profile, so the task MUST
# run as this user with the profile loaded. A LocalSystem service would start
# fine and then fail to decrypt the key.
Step "Start at boot (runs without anyone logging in)" {
    if ($SkipBootTask) {
        Write-Host "   skipped (-SkipBootTask)"
        $script:Skipped += 'boot task'
        return
    }
    if (-not (Test-Path $Python)) {
        Write-Host "   cannot find $Python - is the venv built?" -ForegroundColor Red
        $script:Failed += 'boot task'
        return
    }

    if ($NoPassword) {
        # S4U ("service for user") runs the task as this account without any
        # stored password. The profile is not fully loaded, so a user-scoped
        # DPAPI secret would NOT decrypt - the key must be machine-scoped.
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
            -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Root\supervise.ps1`""
        $trigger  = New-ScheduledTaskTrigger -AtStartup
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -MultipleInstances IgnoreNew -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero)
        $principal = New-ScheduledTaskPrincipal `
            -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType S4U -RunLevel Limited
        try {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                -Settings $settings -Principal $principal -Force -ErrorAction Stop `
                -Description 'Starts the lightd supervisor at boot (S4U, no stored password)' | Out-Null
        } catch {
            Write-Host "   COULD NOT REGISTER (S4U): $($_.Exception.Message)" -ForegroundColor Red
            $script:Failed += 'boot task'
            return
        }
        if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
            Write-Host "   registered '$TaskName' with S4U logon - no password stored"
            Write-Host "   the Govee key must be machine-scoped for this to work:"
            Write-Host "     powershell -File $Root\admin\rekey-machine-scope.ps1" -ForegroundColor DarkGray
            $script:Changed += "scheduled task $TaskName (S4U)"
        } else {
            Write-Host "   registration reported no error but the task is absent" -ForegroundColor Red
            $script:Failed += 'boot task'
        }
        return
    }

    Write-Host "   The task must run as you, with your password stored by Windows."
    Write-Host "   Why: your Govee API key is encrypted to your user profile (DPAPI);"
    Write-Host "   a SYSTEM account would start lightd but fail to decrypt the key."
    Write-Host ""
    Write-Host "   This account is a MICROSOFT ACCOUNT, so the password Windows wants" -ForegroundColor Yellow
    Write-Host "   is your Microsoft account password - NOT your PIN." -ForegroundColor Yellow
    Write-Host ""
    $cred = Get-Credential -UserName "$env:COMPUTERNAME\$env:USERNAME" `
                           -Message 'Microsoft account password for the boot task'
    if (-not $cred) {
        Write-Host "   cancelled - lightd will still start at logon via the Startup folder"
        $script:Skipped += 'boot task'
        return
    }

    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Root\supervise.ps1`""
    $trigger  = New-ScheduledTaskTrigger -AtStartup
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -MultipleInstances IgnoreNew -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit ([TimeSpan]::Zero)

    # Microsoft accounts can be addressed several ways and only one of them is
    # accepted, depending on how the profile was created. Try each with the
    # same password before giving up.
    $plain = $cred.GetNetworkCredential().Password
    $entered = $cred.UserName
    $bare = ($entered -split '\\')[-1]

    $candidates = [System.Collections.Generic.List[string]]::new()
    foreach ($c in @(
        "$env:COMPUTERNAME\$env:USERNAME",
        $env:USERNAME,
        $entered,
        "$env:COMPUTERNAME\$bare",
        "MicrosoftAccount\$bare",
        $bare
    )) { if ($c -and -not $candidates.Contains($c)) { $candidates.Add($c) } }

    # Is the password itself right? This separates "wrong password" from
    # "right password, wrong user name format", which the task registration
    # error cannot distinguish.
    try {
        Add-Type -AssemblyName System.DirectoryServices.AccountManagement -ErrorAction Stop
        $ctx = New-Object System.DirectoryServices.AccountManagement.PrincipalContext('Machine')
        if ($ctx.ValidateCredentials($env:USERNAME, $plain)) {
            Write-Host "   password verified against the local account" -ForegroundColor Green
        } else {
            Write-Host "   that password does NOT match this Windows account" -ForegroundColor Red
            Write-Host "   (it is your Microsoft account password, not your PIN)" -ForegroundColor Yellow
        }
    } catch {
        Write-Host "   (could not pre-validate the password: $($_.Exception.Message))" -ForegroundColor DarkGray
    }

    # -ErrorAction Stop matters: without it this is a NON-TERMINATING error,
    # so a rejected password prints a red block and then falls straight through
    # to the success message below. Verify afterwards rather than assume.
    $registered = $false
    foreach ($user in $candidates) {
        try {
            Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
                -Settings $settings -User $user -Password $plain `
                -RunLevel Limited -Force -ErrorAction Stop `
                -Description 'Starts the lightd supervisor at boot' | Out-Null
            Write-Host "   accepted as '$user'" -ForegroundColor Green
            $registered = $true
            break
        } catch {
            Write-Host "   '$user' rejected: $($_.Exception.Message)" -ForegroundColor DarkYellow
        }
    }

    if (-not $registered) {
        Write-Host ""
        Write-Host "   COULD NOT REGISTER with any user name format." -ForegroundColor Red
        Write-Host "   The password Windows wants is your MICROSOFT ACCOUNT password" -ForegroundColor Yellow
        Write-Host "   (the one for your @outlook/@gmail sign-in), not your PIN." -ForegroundColor Yellow
        Write-Host "   Reset or check it at https://account.live.com/password/reset" -ForegroundColor Yellow
        Write-Host "   lightd still starts at logon via the Startup folder." -ForegroundColor DarkGray
        $script:Failed += 'boot task'
        return
    }

    if (-not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
        Write-Host "   registration reported no error but the task is absent" -ForegroundColor Red
        $script:Failed += 'boot task'
        return
    }

    Write-Host "   registered task '$TaskName' (at startup, as $($cred.UserName))"
    Write-Host "   the Startup-folder copy stays as a backup; lightd's mutex"
    Write-Host "   stops the two ever running duplicate instances."
    $script:Changed += "scheduled task $TaskName"
}


# === verify =================================================================
Write-Host "`n`n== Verification" -ForegroundColor Cyan

if (-not $DryRun) {
    Write-Host "`n-- network profile"
    Get-NetConnectionProfile | Select-Object Name, InterfaceAlias, NetworkCategory |
        Format-Table -AutoSize | Out-String | Write-Host

    Write-Host "-- lightd firewall rules"
    Get-NetFirewallRule -DisplayName 'lightd*' -ErrorAction SilentlyContinue | ForEach-Object {
        $p = $_ | Get-NetFirewallPortFilter
        $a = $_ | Get-NetFirewallAddressFilter
        "   {0,-32} {1}/{2,-6} from {3}" -f $_.DisplayName, $p.Protocol, $p.LocalPort, $a.RemoteAddress
    } | Write-Host

    Write-Host "`n-- boot task"
    $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($t) { Write-Host "   $TaskName : $($t.State)" }
    else    { Write-Host "   not registered" }

    Write-Host "`n-- is lightd answering right now?"
    try {
        $h = Invoke-RestMethod 'http://127.0.0.1:8787/healthz' -TimeoutSec 5
        Write-Host "   yes: $($h | ConvertTo-Json -Compress)"
    } catch {
        Write-Host "   no - start it with: wscript $Root\lightd.vbs" -ForegroundColor Yellow
    }

    Write-Host "`n-- listening sockets (must NOT include 0.0.0.0 or 192.168.0.x)"
    Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue |
        Select-Object LocalAddress, LocalPort | Format-Table -AutoSize | Out-String | Write-Host
}

Write-Host "`n== Summary" -ForegroundColor Green
if ($script:Changed) { Write-Host "   changed: $($script:Changed -join ', ')" }
if ($script:Skipped) { Write-Host "   skipped: $($script:Skipped -join ', ')" }
if ($script:Failed)  { Write-Host "   FAILED : $($script:Failed -join ', ')" -ForegroundColor Red }

Write-Host @"

Still worth doing by hand:
  - Close the Govee Desktop app if you want the LAN fast path. It holds UDP
    4002 exclusively, which is why lan_reachable currently reads 0.
  - Enable LAN Control per device in the Govee app, then:
      POST http://127.0.0.1:8787/manifest/refresh
  - Give every light a DHCP reservation on the router. Multicast discovery
    does not cross bands on this network, so lightd addresses lights by fixed
    IP and a changed lease would silently break the LAN path.
"@ -ForegroundColor DarkGray
