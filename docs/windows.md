# Freehand on Windows (Preview)

Freehand runs natively on Windows 10 (1809 or later) and Windows 11. It can also run in Linux under WSL2, which
behaves exactly like Linux; this page is about the native version.

This preview runs from source. The published `freehand-ai` 0.1.6 on PyPI does not include Windows support.
Choose [Desktop](#desktop-installation-x64) or [CLI and web](#cli-and-web-installation). You do not need to
install both.

## What you need

- [Git for Windows](https://git-scm.com/download/win) (`winget install --id Git.Git -e`). Freehand runs commands
  in Git Bash, not WSL, so they use your Windows files and tools.
- [uv](https://docs.astral.sh/uv/) to set up Python and the project dependencies.
- **Desktop only:** [Node.js](https://nodejs.org/) 22.12 or later, including npm.

Open PowerShell in the root of a Freehand checkout containing `install.ps1` and the `desktop` folder.

## Desktop installation (x64)

Build the installer on Windows x64. It includes the CLI, so you can skip `install.ps1`.

```powershell
uv sync --locked
cd desktop
npm ci
npm run dist
```

1. Open the `dist` folder inside `desktop` and double-click `Freehand-Beta-Setup-*.exe`. The filename includes
   the version number. This local build is unsigned, so Windows SmartScreen may show a warning. Do not distribute
   it as an official installer.
2. Open **Freehand** from the Start menu, sign in and choose a project folder. The app starts its local service
   automatically; you do not need to run `freehand web`.

**Try it without installing:** Run `npm start` instead of `npm run dist` after `npm ci`. To update a local build,
pull the latest changes, repeat the build from the repository root and run the new installer.

## CLI and web installation

In PowerShell at the repository root, install the CLI with Python 3.12, check Git Bash and sign in:

```powershell
.\install.ps1
freehand doctor
freehand login
```

Change to your project folder and run `freehand` for the terminal interface or `freehand web` for the browser.

## Troubleshooting

- **Git Bash not found:** Reopen PowerShell after installing Git for Windows. `freehand doctor` shows which shell
  Freehand found. For a custom installation, set `$env:FREEHAND_BASH = 'D:\Tools\Git\bin\bash.exe'` before launch.
  For the Start menu shortcut, set `FREEHAND_BASH` in your Windows user environment and restart the app. You can
  still read past conversations without Bash.
- **`freehand` not found in a new terminal:** After installing the CLI, run `uv tool update-shell` and reopen
  PowerShell. The desktop app uses its own bundled CLI.
- **`npm` not found:** Check that Node.js and npm are installed, then reopen PowerShell. Run `node --version`
  and `npm --version` to check that both commands are available.
- **Interactive UI in mintty:** Run `winpty freehand` or use Windows Terminal or PowerShell.

## What differs from macOS and Linux

- **Commands run in Git Bash, not in a Linux system.** `git`, `grep`, `sed`, `curl`, pipes and redirection work as
  elsewhere. Paths are written `/c/Users/you/project` (or `C:/Users/you/project`). There is no package manager, and
  `make`, `tmux` and the like are present only if you installed them. Programs such as `python`, `node` and `npm` are
  the Windows ones. `chmod` and symbolic links do little.
- **`python3` may not be Python.** Python's Windows installer provides `python` and `py`; `python3` is then a stub
  that points to the Microsoft Store and fails. The model reads that failure and uses `python`, at the price of a
  wasted command; Python from the Microsoft Store provides `python3` as well.
- **Piped input and command output use UTF-8.** A program that writes in a system code page (such as GBK) can
  display non-ASCII characters as `�`. Git Bash's own tools, Git, Node and Python with
  `PYTHONUTF8=1` write UTF-8.
- **Keep the data folder private.** Freehand normally stores sign-in data and sessions in `%USERPROFILE%\.freehand`.
  Windows uses folder permissions, not Unix `0600` modes. If you set `FREEHAND_HOME`, use a folder private to your
  account and check its Security tab before signing in. Freehand does not restrict an existing folder's access list.
- **The terminal in the web interface and the desktop app** opens PowerShell (or `%ComSpec%`); set `SHELL` to a
  program's path to open something else, Git Bash included.
- **Hooks** run in Git Bash, so a hook written for macOS or Linux works unchanged.
- **Editor integration over ACP** (`freehand acp`) is not available natively yet; use WSL2 for it.
- **Persistent MCP servers** are started for each call instead of being kept running between calls.
- **Updates:** Windows locks a running `freehand.exe`. Run `freehand update` for the PowerShell command for your
  installer, then close running sessions before upgrading. For a checkout, pull the changes and repeat
  `.\install.ps1`. If you built Desktop locally, rebuild it. Desktop offers manual downloads only when there is
  a matching official Windows installer; it does not replace a running installation.

## Stopping a command

A command and everything it started are ended together when you stop a turn or when the command's time runs out,
as on macOS and Linux. A program the model deliberately left running in the background (`nohup ... &`) keeps
running after the session ends.
