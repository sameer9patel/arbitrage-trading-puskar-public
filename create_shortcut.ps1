$desktop = [Environment]::GetFolderPath('Desktop')
$targetPath = "D:\AI AGENTS\ARBITRAGE TRADING-PUSKAR\Run_Trading_Suite.bat"
$workingDir = "D:\AI AGENTS\ARBITRAGE TRADING-PUSKAR"
$lnkPath = Join-Path $desktop "Pushkar Arbitrage.lnk"

$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut($lnkPath)
$lnk.TargetPath = $targetPath
$lnk.WorkingDirectory = $workingDir
$lnk.Description = "Single-click run for Pushkar Arbitrage"
$lnk.IconLocation = "C:\Windows\System32\shell32.dll,238"
$lnk.Save()

Write-Host "Created: $lnkPath"
