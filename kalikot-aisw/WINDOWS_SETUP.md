# Windows installation and account setup

## 1. Requirements

- Windows 10 1809 or newer
- Python 3.11 or newer for source use
- Git for cloning the repository
- Internet access for provider login and optional CLI/runtime installers

Codex, Claude, and Antigravity are external CLIs. KalikotAISW detects each one
independently; you do not need every provider installed.

## 2. Run from source

```powershell
git clone https://github.com/kalikot26/Codex-Profile-Switcher.git
Set-Location .\Codex-Profile-Switcher\kalikot-aisw
python -m pip install -r requirements-build.txt
python .\gui\app.py
```

No administrator shell is required.

## 3. Build the standalone executable

```powershell
.\gui\build.bat
```

The build uses pinned versions from `requirements-build.txt` and produces
`dist\KalikotAISW.exe`.

## 4. Install the AISW fallback command

Smart App Control may block the unsigned upstream Rust executable. The fallback
installer preserves blocked binaries and places the Python engine in a stable
application-owned directory instead of pointing at this checkout:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\gui\install_aisw_shim.ps1
aisw version --json
aisw capabilities --json
```

The script copies its engine to
`%LOCALAPPDATA%\Programs\KalikotAISW\engine` and writes
`%LOCALAPPDATA%\Programs\aisw\aisw.cmd`.

Rollback:

1. Remove `aisw.cmd`.
2. Restore the desired versioned `aisw.exe.*.bak` to `aisw.exe` only if Windows
   permits it to run.
3. Run `aisw version --json` and `aisw capabilities --json` before using it.

## 5. AISW v0.3.10 update

The GUI checks the official GitHub release endpoint once per day. When an
update is available it asks before downloading anything. The updater:

1. downloads the Windows executable and adjacent `.sha256` file;
2. verifies SHA-256;
3. stages a versioned executable;
4. probes `version`, `capabilities`, and provider health;
5. promotes only a runnable binary;
6. retains the previous runtime and a JSON rollback receipt.

If Smart App Control rejects the binary, status is **PARTIAL**: the verified
download is retained as a blocked backup and the Python fallback remains active.

## 6. Install provider CLIs

Use **Install / Upgrade CLI** inside each provider tab, or install manually.

Claude Code:

```powershell
winget install --id Anthropic.ClaudeCode --exact
claude --version
```

Antigravity CLI:

```powershell
curl.exe -fsSL https://antigravity.google/cli/install.ps1 -o "$env:TEMP\antigravity-install.ps1"
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:TEMP\antigravity-install.ps1"
agy --version
```

The GUI downloads the same official Antigravity script to a temporary file and
runs it visibly. It does not execute an opaque `irm | iex` pipeline.

## 7. Claude profiles

1. Open **Claude Code**.
2. Select **Add / Login Account**.
3. Enter a profile name. The email label is detected from Claude OAuth metadata
   after login; no separate label prompt is shown.
4. Complete browser login in the terminal and let the login command finish.
5. Select the profile and choose **Launch CLI Session**.

Credentials, settings, history, and MCP configuration stay inside that
profile's `CLAUDE_CONFIG_DIR`. New profiles do not inherit global Claude state.
Several profiles may run simultaneously. Stop a profile session before renaming
or removing it.

## 8. Personal Google profiles

Open **Google / Antigravity**. This tab is intentionally single-active.

To save the account currently signed into `agy`:

1. Exit every Antigravity terminal.
2. Select **Import Current Account**.
3. Name the profile.

The Google email label is detected from the Antigravity ID token; no separate
label prompt is shown.

To add another account:

1. Select **Add / Login Account**.
2. Follow the terminal instructions, sign out if needed, sign into the desired
   Google account, then exit the login terminal.
3. KalikotAISW captures the new account and restores the previously active one.

To switch, select a profile and choose **Switch & Launch**. If `agy` is running,
the GUI asks before stopping every process tree. Failure to prove shutdown aborts
the operation before the live keyring or `~/.gemini` state changes.

Use **Launch Active CLI** to open another terminal for the already-active Google
account. Multiple terminals for that one identity are supported. Do not use it
to run different saved Google accounts concurrently: Antigravity 1.2.7 exposes
one fixed Windows keyring login and no supported per-profile auth root. Switching
accounts therefore remains stop-all, switch, verify, then relaunch.

Antigravity CLI 1.2.x stores its live Windows credential as
`gemini:antigravity`, while older AISW/keyring-rs builds looked for
`antigravity.gemini`. KalikotAISW reads both formats and writes the current
Antigravity format for live sessions.

## 9. Backups and troubleshooting

- `profile store is busy`: wait for the other AISW operation to finish.
- `credentials missing`: rerun the provider login; do not copy another profile's
  credential file.
- `process still running`: close the named CLI and retry. Credentials were not
  changed.
- Smart App Control / WinError 4551: leave the versioned executable in its
  blocked-backup name and reinstall the fallback command.
- Failed switch: check `~/.aisw/backups/` and the update/switch receipt before
  attempting manual recovery.

Safe diagnostics:

```powershell
aisw doctor --json
aisw verify --json
python -m unittest discover -s tests -v
```

Never paste credential JSON, refresh tokens, OAuth authorization codes, or
Windows Credential Manager values into an issue report.
