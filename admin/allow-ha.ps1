$r = Get-NetFirewallRule -DisplayName 'lightd - API from LAN' -EA SilentlyContinue
if ($r) { Set-NetFirewallRule -DisplayName 'lightd - API from LAN' -RemoteAddress @('192.168.1.177','192.168.1.106') }
Get-NetFirewallRule -DisplayName 'lightd*' | ForEach-Object { $a=$_|Get-NetFirewallAddressFilter; $p=$_|Get-NetFirewallPortFilter; "   {0,-30} {1}/{2} from {3}" -f $_.DisplayName,$p.Protocol,$p.LocalPort,($a.RemoteAddress -join ',') }
