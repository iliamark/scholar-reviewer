# Called by install-windows.bat. Creates two shortcuts that run the reviewer without a console window:
#   Startup folder: starts it in the background at login (no browser)
#   Desktop:        starts it if needed and opens the page
$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $dir 'scholar.py'
$pyw = (Get-Command pyw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyw) { $pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
if (-not $pyw) {
  Write-Host 'Python was not found. Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.'
  exit 1
}
$shell = New-Object -ComObject WScript.Shell
function New-Shortcut($path, $arguments) {
  $s = $shell.CreateShortcut($path)
  $s.TargetPath = $pyw
  $s.Arguments = "`"$script`" review $arguments"
  $s.WorkingDirectory = $dir
  $s.Description = 'Scholar Reviewer'
  $s.Save()
}
New-Shortcut (Join-Path ([Environment]::GetFolderPath('Startup')) 'Scholar Reviewer.lnk') '--no-browser'
New-Shortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Scholar Reviewer.lnk') ''
Start-Process -FilePath $pyw -ArgumentList "`"$script`" review" -WorkingDirectory $dir
Write-Host 'OK: Scholar Reviewer is starting at http://127.0.0.1:8766/ and will start automatically at login.'
Write-Host 'A "Scholar Reviewer" icon is on your desktop. Messages go to server.log in this folder.'
Write-Host 'To undo: delete the two "Scholar Reviewer" shortcuts (desktop, and shell:startup in the Explorer address bar).'
