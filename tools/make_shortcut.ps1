# Creates (or refreshes) a desktop shortcut that launches Recall
# with the app icon. Run once from the repo:
#
#     powershell -ExecutionPolicy Bypass -File tools\make_shortcut.ps1
#
$root = Split-Path -Parent $PSScriptRoot
$desktop = [Environment]::GetFolderPath('Desktop')
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut((Join-Path $desktop 'Recall.lnk'))
$lnk.TargetPath = Join-Path $root 'run.bat'
$lnk.WorkingDirectory = $root
$lnk.IconLocation = (Join-Path $root 'app.ico') + ',0'
$lnk.Description = 'Recall - local spaced repetition'
$lnk.WindowStyle = 7   # start the server console minimized
$lnk.Save()
# the app was called Recall & Reflect before; drop the shortcut this script made then
$old = Join-Path $desktop 'Recall & Reflect.lnk'
if (Test-Path $old) { Remove-Item $old }
Write-Host "Done - 'Recall' is on your Desktop."
