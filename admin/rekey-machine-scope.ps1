<#
.SYNOPSIS
    Re-encrypt the Govee API key so a task running without your password can
    still read it.

.DESCRIPTION
    The key is currently DPAPI-encrypted to your USER profile, which is the
    strongest option but requires the process to run as you with your password
    stored. Your account is a Microsoft account and you sign in with a PIN, so
    Windows has no password to store - that route is closed.

    This switches the key to DPAPI LocalMachine scope, which any process on
    THIS machine can decrypt, and then restricts the file with an NTFS ACL so
    only you and SYSTEM can open it at all.

    Net effect: the key is protected by file permissions plus machine-bound
    encryption, rather than by your user profile. It is still useless if copied
    to another computer.

    Reversible: re-run scripts\store_key.py to go back to user scope.
#>

[CmdletBinding()]
param([switch]$DryRun)

$KeyFile = 'D:\lightd\secrets\govee.key'

if (-not (Test-Path $KeyFile)) {
    Write-Host "key file not found: $KeyFile" -ForegroundColor Red
    exit 1
}

Add-Type -AssemblyName System.Security

# --- read with the CURRENT protection (user scope) --------------------------
try {
    $blob  = [Convert]::FromBase64String((Get-Content $KeyFile -Raw).Trim())
    $plain = [System.Security.Cryptography.ProtectedData]::Unprotect(
                 $blob, $null, 'CurrentUser')
} catch {
    Write-Host "could not decrypt the existing key: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "(if it is already machine-scoped, nothing to do)" -ForegroundColor Yellow
    exit 1
}
Write-Host "decrypted existing key ($($plain.Length) bytes) with user scope"

if ($DryRun) { Write-Host "dry run - stopping here" -ForegroundColor Yellow; exit 0 }

# --- keep a copy of the old file, then rewrite machine-scoped ---------------
Copy-Item $KeyFile "$KeyFile.userscope.bak" -Force
Write-Host "backed up to $KeyFile.userscope.bak"

$machine = [System.Security.Cryptography.ProtectedData]::Protect(
               $plain, $null, 'LocalMachine')
[Convert]::ToBase64String($machine) | Out-File $KeyFile -Encoding ascii -NoNewline
Write-Host "rewrote $KeyFile with LocalMachine scope"

# --- lock the file down so machine scope is not the whole story -------------
# Machine-scoped DPAPI means any process here COULD decrypt it, so the NTFS
# permissions become the real gate: only this user and SYSTEM may read it.
$acl = New-Object System.Security.AccessControl.FileSecurity
$acl.SetAccessRuleProtection($true, $false)      # drop inherited permissions
foreach ($who in @("$env:COMPUTERNAME\$env:USERNAME", 'NT AUTHORITY\SYSTEM')) {
    $acl.AddAccessRule((New-Object System.Security.AccessControl.FileSystemAccessRule(
        $who, 'FullControl', 'Allow')))
}
$acl.SetOwner((New-Object System.Security.Principal.NTAccount("$env:COMPUTERNAME\$env:USERNAME")))
Set-Acl -Path $KeyFile -AclObject $acl
Write-Host "restricted ACL to $env:USERNAME and SYSTEM only"

# --- prove it still decrypts ------------------------------------------------
$check = [System.Security.Cryptography.ProtectedData]::Unprotect(
             [Convert]::FromBase64String((Get-Content $KeyFile -Raw).Trim()),
             $null, 'LocalMachine')
if ([System.Text.Encoding]::UTF8.GetString($check) -eq
    [System.Text.Encoding]::UTF8.GetString($plain)) {
    Write-Host "verified: key round-trips correctly" -ForegroundColor Green
} else {
    Write-Host "MISMATCH after re-encryption - restore the .bak file" -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "Effective access now:" -ForegroundColor Cyan
(Get-Acl $KeyFile).Access | ForEach-Object { "   $($_.IdentityReference)  $($_.FileSystemRights)" }
