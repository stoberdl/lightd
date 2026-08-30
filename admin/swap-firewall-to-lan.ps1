<#
.SYNOPSIS
    Move the API's firewall opening from the VM subnet to the apartment wifi.

.DESCRIPTION
    The Discord bot on the VM has been retired and the frontend now runs on the
    main PC, so the VM no longer needs to reach lightd. This removes its rule
    and adds one for the wifi LAN.

    Note what changes about the security posture. Previously the wifi had no
    route to the service at all - unreachable, not merely forbidden. Now it can
    open a connection, and the bearer token is the only thing in front of the
    lights. That is a deliberate trade for being able to use the frontend from
    another machine.

    If you know the main PC's fixed address, narrow RemoteAddress to that one
    host instead of the whole /24. It is a one-word change and worth doing.
#>

$ErrorActionPreference = 'Continue'

$isAdmin = ([Security.Principal.WindowsPrincipal] `
            [Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Write-Host "must run elevated" -ForegroundColor Red; exit 1 }

# The main PC, and nothing else on the wifi. Narrower than a /24 by a factor of
# 254: a guest phone or a compromised smart device on this network cannot even
# open a connection to the lighting API, let alone try a token against it.
$LanSubnet = '192.168.1.177'
$Port      = 8787

Write-Host "removing the VM's rule..."
Get-NetFirewallRule -DisplayName 'lightd - API from VM' -ErrorAction SilentlyContinue |
    ForEach-Object {
        Remove-NetFirewallRule -DisplayName $_.DisplayName
        Write-Host "   removed '$($_.DisplayName)'"
    }

Write-Host "adding the LAN rule..."
Get-NetFirewallRule -DisplayName 'lightd - API from LAN' -ErrorAction SilentlyContinue |
    ForEach-Object { Remove-NetFirewallRule -DisplayName $_.DisplayName }

New-NetFirewallRule -DisplayName 'lightd - API from LAN' `
    -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port `
    -RemoteAddress $LanSubnet -Profile Private `
    -Description 'Lighting API, reachable from the apartment wifi only' | Out-Null
Write-Host "   allow TCP/$Port from $LanSubnet"

Write-Host "`nlightd firewall rules now:"
Get-NetFirewallRule -DisplayName 'lightd*' -ErrorAction SilentlyContinue | ForEach-Object {
    $p = $_ | Get-NetFirewallPortFilter
    $a = $_ | Get-NetFirewallAddressFilter
    "   {0,-32} {1}/{2,-6} from {3}" -f $_.DisplayName, $p.Protocol, $p.LocalPort, $a.RemoteAddress
}

$bad = Get-NetFirewallRule -DisplayName 'lightd*' -ErrorAction SilentlyContinue |
       Where-Object { ($_ | Get-NetFirewallAddressFilter).RemoteAddress -eq 'Any' }
if ($bad) {
    Write-Host "`nWARNING: a lightd rule accepts ANY source:" -ForegroundColor Red
    $bad | ForEach-Object { Write-Host "   $($_.DisplayName)" -ForegroundColor Red }
} else {
    Write-Host "`nverified: no lightd rule accepts traffic from Any"
}

Write-Host "`nlistening sockets (192.168.1.86 should be absent):"
Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort | Format-Table -AutoSize | Out-String | Write-Host
