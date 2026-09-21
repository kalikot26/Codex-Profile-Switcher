# KalikotAISW

KalikotAISW is a local Windows-first profile manager for AI coding CLIs. It
keeps account credentials on the computer and uses the AISW profile layout so
the GUI and a compatible `aisw` command can share the same profiles.

## Supported account modes

| Tab | Account type | Isolation model |
| --- | --- | --- |
| Codex / ChatGPT | ChatGPT-managed Codex login | Existing desktop switcher plus independent `CODEX_HOME` CLI sessions |
| Claude Code | Claude Pro, Max, Team, or Enterprise browser login | Independent `CLAUDE_CONFIG_DIR` per profile; concurrent sessions supported |
| Google / Antigravity | Personal Google OAuth | One shared live login; transactional single-active switching only |

Personal Google Free, Pro, and Ultra accounts no longer run through Gemini CLI.
Google moved that terminal experience to Antigravity CLI on June 18, 2026.
Gemini CLI enterprise, Vertex AI, and API-key profiles are not part of this
release.

## Quick installation

Windows users should follow [WINDOWS_SETUP.md](WINDOWS_SETUP.md). The short
source workflow is:

```powershell
git clone https://github.com/kalikot26/Codex-Profile-Switcher.git
Set-Location .\Codex-Profile-Switcher\kalikot-aisw
python -m pip install -r requirements-build.txt
python .\gui\app.py
```

Build the standalone GUI with:

```powershell
.\gui\build.bat
```

The result is `dist\KalikotAISW.exe`.

macOS Codex support remains available, but new Claude and Antigravity workflows
are not yet verified there. See [MACOS_SETUP.md](MACOS_SETUP.md).

## First use

1. Open the relevant provider tab.
2. If its CLI is missing, select **Install / Upgrade CLI**. The app shows a
   confirmation and runs the official installer visibly.
3. Add or import an account. Enter only a local profile name; KalikotAISW derives
   the email label from provider-owned OAuth metadata when available.
4. Launch the selected CLI profile.

Claude profiles are independent. You may run several Claude accounts at the
same time. Each terminal receives only its own `CLAUDE_CONFIG_DIR`.

Antigravity has no supported per-profile auth root. Before switching Google
accounts, KalikotAISW stops every `agy` process, proves they exited, snapshots
the outgoing account, applies the target account, verifies it, and starts a
fresh terminal. If any process survives, the switch aborts before credentials
are changed.

**Launch Active CLI** may open multiple terminals for the same active Google
account. Different personal Google accounts cannot run concurrently under one
Windows user: Antigravity 1.2.7 uses one fixed Windows Credential Manager login
and exposes no supported profile/auth-store selector. Use **Switch & Launch** to
change accounts; it closes every existing `agy` session first.

## Credential locations

KalikotAISW never writes raw credential values to its logs or caches.

- AISW registry: `~/.aisw/config.json`
- Claude profiles: `~/.aisw/profiles/claude/<name>/`
- Codex profiles: `~/.aisw/profiles/codex/<name>/`
- Antigravity profile metadata/state: `~/.aisw/profiles/antigravity/<name>/`
- Antigravity OAuth secrets: Windows Credential Manager
- Recoverable profile backups: `~/.aisw/backups/`
- Non-secret GUI metadata and PID files: `~/.kalikot-profile-switcher/`

Do not copy credential files between profiles manually.

## AISW runtime selection and updates

At startup, the app probes `aisw version --json` and
`aisw capabilities --json`. A complete upstream runtime is preferred. If the
binary is missing, incompatible, or blocked by Windows Smart App Control, the
bundled Python fallback handles the GUI-required provider operations.

The updater checks GitHub at most once every 24 hours. It only notifies when a
newer release exists. Installation always requires confirmation. Downloads are
verified against the release's published SHA-256 before execution. A failed or
blocked runtime probe leaves the working fallback active and writes a rollback
receipt in `%LOCALAPPDATA%\Programs\aisw`.

## Verification

```powershell
python -m compileall -q gui tests
python -m unittest discover -s tests -v
aisw version --json
aisw capabilities --json
aisw doctor --json
aisw verify --json
```

`doctor` and `verify` report metadata and health only. They must not print
tokens, authorization codes, API keys, or complete credential documents.

## Recovery and removal

Profile removal first creates an AISW backup. To recover manually, inspect the
matching timestamped directory under `~/.aisw/backups/` before making further
changes.

To remove only the GUI, delete its executable or source checkout. This does not
delete `~/.aisw`, Windows Credential Manager entries, or CLI installations.
Credential deletion is intentionally separate and must be done through the
provider/AISW removal workflow.
