# Installing the factory (instructions for Claude)

You are installing claude-factory into the user's current project. Work out what you can from the project itself. Ask only what you can't. Keep what you tell the user short and in plain English.

## 1. Check the basics

If this is plain Windows (PowerShell, cmd or Git Bash, not a Linux shell inside WSL2), tell the user plainly: the factory's safety box only exists on Linux and Mac, so on Windows it can run without one, and then the Claude agents are not sandboxed (they can reach the internet and read or change any file the user can, including their GitHub login and SSH keys), and the project's checks are not cut off either. The safe route is WSL2 (`wsl --install` in PowerShell as administrator, then restart, then use the Ubuntu app, with the project inside Ubuntu, not `/mnt/c`), and then this install is the same as on Linux. Ask which they want. If they choose plain Windows, they need Git for Windows (it provides bash), and only after they say yes do you add `"windows_no_safety_box": true` to `.factory/config.json`. Without it the factory refuses to run on Windows.

The project must be a git repository on GitHub. Check `git`, `gh auth status`, `claude --version` (2.1.337 or later), `python3 --version` (3.13 or later, `python` on Windows) and, on Linux or WSL2, `bwrap` and `socat` (a Mac uses its built-in sandbox, and `python3 .factory/factory.py init` refuses to continue if that can't do its job; plain Windows has none); screen checks also need `node` and `npm`. If something is missing, give the command that installs it and stop.

## 2. Copy

Run `install.sh <project folder>` from this repository. If the project already had `.factory/`, this is an update: look at `git diff .factory .claude` and put back anything the project had changed on purpose. Then skip to step 5.

## 3. Write `.factory/config.json`

Only what differs from the defaults (see `DEFAULTS` in `.factory/common.py`):

- `main_branch`: the branch pull requests go into.
- `setup`: installs dependencies in a fresh copy (for example `npm ci`).
- `network_allow`: the package registries `setup` needs.
- `copy_into_job`: local files a fresh copy can't work without. Never files holding real keys.
- `board_port`: only if 8765 is already in use.
- `reviewers` and `always_person`: only if this project keeps screens, sign-in, money or database code somewhere the default file patterns would miss.

Leave `auto_merge` off.

**Screen checks** (only for a web app): ask the user whether they want them. If so, add `browser` as in `factory/config.example.json`. The user creates a test account in their app and puts its email and password in the env file themselves; you only need the two setting names. Never read or print the values. Tell them that account's data is real data on their backend.

## 4. Write `.factory/checks.sh`

The tests, type check, lint and build the project already has (see `factory/checks.example.sh`). Don't invent new ones. They run with **no network**, so give builds placeholder values for any settings they need.

## 5. Check it works

From the project, run `python3 .factory/factory.py init`. It creates the GitHub labels, tells git to ignore job files and runs the checks. If they fail, say which and why; fix only the factory's own setup, never the project's code or tests, unless the user asks.

## 6. Finish

Ask the user before committing and pushing `.factory/`, `.claude/skills/factory/` and `.gitignore` to the main branch (jobs only see what is pushed). Then tell them, in a few lines: what the checks are, whether they passed, and to try `/factory new "<a small change>"` followed by `/factory run`. If `/factory` isn't found, they need to restart Claude Code.
