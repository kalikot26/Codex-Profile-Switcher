# install_aisw_shim.ps1 — point the `aisw` CLI at the stdlib Python shim.
#
# Windows Smart App Control blocks the unsigned aisw.exe (WinError 4551), which
# silently kills the GUI's profile list/switch/save/rename/remove. This installs
# a signed-Python shim in its place:
#   1. renames aisw.exe -> aisw.exe.sac-blocked-<date>.bak  (recoverable; the
#      rename is REQUIRED because app.py:_find_cli prefers the .exe name)
#   2. writes aisw.cmd that runs aisw_shim.py under the system Python, passing
#      through args (%*) and the exit code (cmd propagates by default)
#
# Rollback: delete aisw.cmd and rename the .bak back to aisw.exe.

param(
    [string]$AiswDir = "$env:LOCALAPPDATA\Programs\aisw",
    [string]$Python  = "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe",
    [string]$Shim    = "P:\Projects\Codex-Profile-Switcher\kalikot-aisw\gui\aisw_shim.py"
)
$ErrorActionPreference = 'Stop'

$exe = Join-Path $AiswDir 'aisw.exe'
if (Test-Path -LiteralPath $exe) {
    $bak = Join-Path $AiswDir ("aisw.exe.sac-blocked-{0}.bak" -f (Get-Date -Format 'yyyyMMdd'))
    Move-Item -LiteralPath $exe -Destination $bak
    Write-Host "renamed aisw.exe -> $(Split-Path -Leaf $bak)"
} else {
    Write-Host "aisw.exe not present (already installed?) — leaving any existing .bak alone"
}

$cmd = Join-Path $AiswDir 'aisw.cmd'
$line = '@"' + $Python + '" "' + $Shim + '" %*'
Set-Content -LiteralPath $cmd -Value $line -Encoding ascii
Write-Host "wrote $cmd"
Write-Host "verify: aisw list --json"
