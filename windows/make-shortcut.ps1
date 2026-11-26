# Creates a Desktop shortcut that opens ClipEngine (local browser app).
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$bat  = Join-Path $here 'ClipEngine.bat'
$ico  = Join-Path $here 'ClipEngine.ico'
$desk = 'C:\Users\prash\OneDrive\Desktop'
if (-not (Test-Path -LiteralPath $desk)) {
    $desk = [Environment]::GetFolderPath('Desktop')
}
if (-not (Test-Path -LiteralPath $bat)) {
    Write-Error "ClipEngine.bat not found in $here"
    exit 1
}
$lnk = Join-Path $desk 'ClipEngine.lnk'
$w = New-Object -ComObject WScript.Shell
$s = $w.CreateShortcut($lnk)
$s.TargetPath = $bat
$s.WorkingDirectory = $here
$s.WindowStyle = 7
$s.Description = 'Open ClipEngine in your browser (local only)'
if (Test-Path -LiteralPath $ico) { $s.IconLocation = $ico }
$s.Save()
Write-Host "Shortcut created: $lnk"
