$repo = "C:\Users\LOQ\Projects\docmaker-mcp"
$script = Join-Path $repo "scripts\watchdog.ps1"
$cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`""
Set-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name "DocmakerMcpWatchdog" -Value $cmd
Write-Output "Registered HKCU Run entry: DocmakerMcpWatchdog"
