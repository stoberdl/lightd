$t = (Get-Date).Date.AddDays(1).AddHours(8)
while ((Get-Date) -lt $t) { Start-Sleep -Seconds 60 }
Start-Process wscript.exe -ArgumentList '"C:\Users\owner\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\lightd.vbs"'
