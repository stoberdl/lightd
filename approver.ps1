# lightd approver.
#
# Watches for automations waiting to be armed and puts a dialog on screen with
# two buttons. Nothing to type and nothing to read off a phone - the whole
# security decision is "does this look like something I asked for".
#
# This has to run in YOUR interactive session, because the service itself runs
# under the boot task in session 0 and cannot draw anything. It is launched at
# logon from the Startup folder.

$ErrorActionPreference = 'Continue'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$base     = 'http://127.0.0.1:8787'
$logDir   = 'D:\lightd\logs'
$interval = 15                    # seconds between checks
$seen     = @{}                   # ids already shown, so one dialog per item

New-Item -ItemType Directory -Path $logDir -Force | Out-Null

function Write-Log($msg) {
    Add-Content -Path "$logDir\approver.log" -Encoding utf8 `
        -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg)
}

function Get-Token {
    # The approver acts from localhost, where approval needs no second factor.
    # It still needs a token to talk to the API at all.
    $f = 'D:\lightd\secrets\approver.token'
    if (Test-Path $f) { return (Get-Content $f -Raw).Trim() }
    return $null
}

function Describe($a) {
    $t = $a.trigger
    $when = switch ($t.type) {
        'cron'     { "every day at {0:00}:{1:00}" -f $t.hour, $t.minute }
        'interval' { "every $($t.minutes) minutes" }
        'sun'      { "$($t.event)$(if($t.offset_min){" $($t.offset_min) min"})" }
        default    { $t.type }
    }
    $act = $a.action
    $what = switch ($act.type) {
        'theme'      { "set the theme to '$($act.theme)'" }
        'rotate'     { "rotate through $($act.themes.Count) themes" }
        'timeofday'  { "follow the time-of-day cycle" }
        'command'    { "set $($act.device) $($act.action) to $($act.value)" }
        default      { $act.type }
    }
    return @{ when = $when; what = $what }
}

function Show-Dialog($a) {
    $d = Describe $a

    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Approve automation?'
    $form.Size = New-Object System.Drawing.Size(520, 300)
    $form.StartPosition = 'CenterScreen'
    $form.TopMost = $true
    $form.FormBorderStyle = 'FixedDialog'
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.BackColor = [System.Drawing.Color]::FromArgb(24, 26, 34)

    $title = New-Object System.Windows.Forms.Label
    $title.Text = $a.name
    $title.Font = New-Object System.Drawing.Font('Segoe UI', 15, [System.Drawing.FontStyle]::Bold)
    $title.ForeColor = [System.Drawing.Color]::White
    $title.Location = New-Object System.Drawing.Point(24, 22)
    $title.Size = New-Object System.Drawing.Size(460, 32)
    $form.Controls.Add($title)

    $body = New-Object System.Windows.Forms.Label
    $body.Text = "Something asked to run this on its own:`r`n`r`n" +
                 "    $($d.what)`r`n    $($d.when)`r`n`r`n" +
                 "Requested by: $($a.created_by)   acting for: $($a.actor)"
    $body.Font = New-Object System.Drawing.Font('Segoe UI', 10)
    $body.ForeColor = [System.Drawing.Color]::FromArgb(200, 206, 220)
    $body.Location = New-Object System.Drawing.Point(24, 62)
    $body.Size = New-Object System.Drawing.Size(460, 130)
    $form.Controls.Add($body)

    $approve = New-Object System.Windows.Forms.Button
    $approve.Text = 'Approve'
    $approve.Size = New-Object System.Drawing.Size(130, 40)
    $approve.Location = New-Object System.Drawing.Point(240, 205)
    $approve.BackColor = [System.Drawing.Color]::FromArgb(52, 120, 90)
    $approve.ForeColor = [System.Drawing.Color]::White
    $approve.FlatStyle = 'Flat'
    $approve.DialogResult = [System.Windows.Forms.DialogResult]::Yes
    $form.Controls.Add($approve)

    $deny = New-Object System.Windows.Forms.Button
    $deny.Text = 'Delete it'
    $deny.Size = New-Object System.Drawing.Size(130, 40)
    $deny.Location = New-Object System.Drawing.Point(100, 205)
    $deny.BackColor = [System.Drawing.Color]::FromArgb(70, 44, 44)
    $deny.ForeColor = [System.Drawing.Color]::White
    $deny.FlatStyle = 'Flat'
    $deny.DialogResult = [System.Windows.Forms.DialogResult]::No
    $form.Controls.Add($deny)

    $form.AcceptButton = $approve
    $form.CancelButton = $deny
    return $form.ShowDialog()
}

Write-Log "approver started (pid $PID)"

while ($true) {
    $token = Get-Token
    if (-not $token) {
        Start-Sleep -Seconds $interval
        continue
    }
    $h = @{ Authorization = "Bearer $token" }

    try {
        $all = (Invoke-RestMethod "$base/automations" -Headers $h -TimeoutSec 8).automations
    } catch {
        Start-Sleep -Seconds $interval
        continue
    }

    foreach ($a in @($all | Where-Object { $_.status -eq 'pending' })) {
        if ($seen.ContainsKey($a.id)) { continue }
        $seen[$a.id] = $true
        Write-Log "asking about $($a.id) '$($a.name)'"

        $answer = Show-Dialog $a
        try {
            if ($answer -eq [System.Windows.Forms.DialogResult]::Yes) {
                Invoke-RestMethod "$base/automations/$($a.id)/approve" `
                    -Method Post -Headers $h -TimeoutSec 10 | Out-Null
                Write-Log "APPROVED $($a.id)"
            } else {
                Invoke-RestMethod "$base/automations/$($a.id)" `
                    -Method Delete -Headers $h -TimeoutSec 10 | Out-Null
                Write-Log "DELETED $($a.id)"
            }
        } catch {
            Write-Log "action failed on $($a.id): $($_.Exception.Message)"
            $seen.Remove($a.id)      # ask again next time round
        }
    }

    # forget ids that no longer exist, so a re-proposal is asked about again
    $live = @($all | ForEach-Object { $_.id })
    foreach ($k in @($seen.Keys)) { if ($live -notcontains $k) { $seen.Remove($k) } }

    Start-Sleep -Seconds $interval
}
