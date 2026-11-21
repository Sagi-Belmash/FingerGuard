# Adds (or with -Remove, removes) a shortcut in your Startup folder so
# AntiFingerBiting starts automatically when you log in to Windows.
param([switch]$Remove)

$startup = [Environment]::GetFolderPath('Startup')
$lnk = Join-Path $startup 'AntiFingerBiting.lnk'

if ($Remove) {
    Remove-Item $lnk -ErrorAction SilentlyContinue
    Write-Host "Removed auto-start shortcut."
    return
}

$dir = $PSScriptRoot
$shell = New-Object -ComObject WScript.Shell
$s = $shell.CreateShortcut($lnk)
$s.TargetPath = Join-Path $dir '.venv\Scripts\pythonw.exe'
$s.Arguments = '"' + (Join-Path $dir 'finger_guard.py') + '"'
$s.WorkingDirectory = $dir
$s.Description = 'AntiFingerBiting - reminds you to stop biting your fingers'
$s.Save()
Write-Host "Auto-start shortcut created: $lnk"
