# install_aisw_shim.ps1 - point the `aisw` CLI at the stdlib Python shim.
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
    [string]$Python  = "",
    [string]$InstallDir = "$env:LOCALAPPDATA\Programs\KalikotAISW\engine"
)
$ErrorActionPreference = 'Stop'

if (-not $Python) {
    $resolvedPython = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $resolvedPython) { $resolvedPython = Get-Command python -ErrorAction SilentlyContinue }
    if (-not $resolvedPython) { throw 'Python 3 was not found on PATH.' }
    $Python = $resolvedPython.Source
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python executable not found: $Python"
}

New-Item -ItemType Directory -Force -Path $AiswDir, $InstallDir | Out-Null
$sourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
foreach ($file in @('aisw_shim.py', 'provider_engine.py', 'windows_credentials.py')) {
    $source = Join-Path $sourceDir $file
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw "Missing engine file: $source" }
    Copy-Item -LiteralPath $source -Destination (Join-Path $InstallDir $file) -Force
}
$Shim = Join-Path $InstallDir 'aisw_shim.py'

$exe = Join-Path $AiswDir 'aisw.exe'
if (Test-Path -LiteralPath $exe) {
    $bak = Join-Path $AiswDir ("aisw.exe.sac-blocked-{0}.bak" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
    Move-Item -LiteralPath $exe -Destination $bak
    Write-Host "renamed aisw.exe -> $(Split-Path -Leaf $bak)"
} else {
    Write-Host "aisw.exe not present (already installed?) - leaving any existing .bak alone"
}

$cmd = Join-Path $AiswDir 'aisw.cmd'
$line = [string][char]64 + '"' + $Python + '" "' + $Shim + '" %*'
Set-Content -LiteralPath $cmd -Value $line -Encoding ascii
Write-Host "wrote $cmd"
Write-Host "verify: aisw list --json"
