# claude-factory

Turns GitHub issues you label into reviewed pull requests, using Claude Code. You merge them, unless you turn on automatic merging for small, safe changes.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/how-it-works-dark.svg">
    <img src="docs/how-it-works-light.svg" width="760" alt="A queued issue goes through intake, plan, build, checks, reviews and a final decision, then is merged or handed to you. Intake can ask the author a question or reject the issue. Failed checks or requested changes go back to build.">
  </picture>
</p>

- Each step that needs judgement is a separate Claude run with only the tools it needs. A script moves the job from step to step.
- The builder works in its own copy of your project, in a sandbox with no GitHub access or credentials. Only the script commits, pushes and opens the pull request.
- Your checks (tests, type check, build) run where the job can't change them. Failed checks or requested changes go back to the builder, for up to 3 rounds.
- Reviewers: code on every change, security when sensitive areas or files are touched, a second opinion on high-risk work, and usability and design in a browser if you set that up.
- A job that gets stuck, runs out of rounds or money, or needs a person comes to you as a pull request saying what to check.

The pull request you get, with what changed, what was checked and what is left for you:

<p align="center">
  <img src="docs/pull-request.png" width="700" alt="A pull request opened by the factory: a short summary, the done criteria with pass marks, and a checklist of what to check by hand.">
</p>

## Requirements

Linux, macOS or Windows (see below), a project on GitHub, `git`, the GitHub CLI (`gh`, signed in), Claude Code 2.1.337+ and Python 3.13+. On Linux and WSL2 you also need `bubblewrap` and `socat`; macOS uses its built-in sandbox. Screen checks also need Node.js and npm.

On a Mac, the factory tests its sandbox when it starts and refuses to run, saying why, if any protection (no network, writes only in the job's copy, secrets unreadable, no Keychain or launcher access) can't be enforced. The Mac box is not identical to Linux's: connections to localhost are blocked, checks must use `TMPDIR` rather than `/tmp`, and it works by removing access from an otherwise open system, so it is a weaker guarantee than Linux's.

### Windows

The safe way is **WSL2** (Linux inside Windows); the factory then works exactly as on Linux:

1. In PowerShell as administrator, run `wsl --install`, then restart.
2. Open the **Ubuntu** app and install the requirements above there. Ubuntu may ship an older Python than 3.13; get 3.13 from the deadsnakes PPA or with `uv python install 3.13`.
3. Keep your project inside Ubuntu (for example `~/projects`), not under `/mnt/c`.
4. Install Claude Code inside Ubuntu and run `claude` from the Ubuntu terminal.

**Plain Windows works too, but without the safety box**, which only exists on Linux and Mac. You need Git for Windows (it provides `bash`), then add `"windows_no_safety_box": true` to `.factory/config.json`. Without that line the factory refuses to run on Windows. Know what you give up:

- The Claude agents that plan, build and review are not sandboxed: they can reach the internet and read or change any file you can, including your GitHub login and SSH keys. They are only asked not to push or touch credentials, and nothing enforces it.
- Your project's checks are not cut off from the internet or from your files.
- Every run prints a warning saying so.

Keep your project's `checks.sh` with Unix line endings (LF): bash fails on Windows ones. It has been tested on GitHub's Windows machine only as far as the unit tests; a full job on plain Windows has not been tried.

## Install

Open Claude Code in your project and paste:

```
Install claude-factory into this project: clone it with `gh repo clone domeist/claude-factory` into a temporary folder, then follow its INSTALL.md.
```

Claude copies the factory in, sets up checks from the tests and builds you already have, creates the labels and makes sure the checks pass. It asks before pushing anything. To update, paste the same line again.

## Use

In Claude Code, in your project:

1. `/factory new "Add dark mode toggle"` creates an issue and queues it. Or add the `factory:queued` label to an issue yourself.
2. `/factory run` works through the queue, 3 jobs at a time. `/factory run 12` does just issue 12.
3. Read the pull request. Merge it, or send feedback with `/factory feedback 12 "use the existing date helper"` (or reply on the pull request) and run again.

| Command | What it does |
|---|---|
| `/factory status` | Where each job is, its cost and time |
| `/factory board` | A local progress board; `/factory board stop` stops it |
| `/factory reject 12 "not needed"` | Drops a job |
| `/factory report`, `/factory suggestions` | A report across jobs, then its suggestions one at a time |

You can also just ask about a job.

The board, with jobs at different steps:

<p align="center">
  <img src="docs/board.png" width="760" alt="The progress board: columns for each step, with one job building, one in review, one waiting for you and several done.">
</p>

Good to know:

- It only does anything when you run it. Replies, your merges and closed pull requests are picked up on the next `/factory run`.
- If it asks a question before starting, answer on the issue.
- It only picks up issues where **you** added the label, and only reads replies from the issue's author and you.
- Each job's cost is shown; it is estimated at pay-per-use prices, not your subscription bill. A job stops at $10 by default.

## Before you trust it

- It opens real pull requests and, with `auto_merge` on, merges them. If merging publishes your app, a merge publishes it.
- Run one job at a time at first, and read the first few pull requests yourself before turning on `auto_merge`.
- Even with `auto_merge` on, these always come to you: sign-in, payments, permissions, database, dependency and deploy changes, high-risk jobs, anything you sent feedback on, and screen changes no reviewer saw in a browser. Before merging, it updates from the main branch and runs the checks again.

## Settings

In `.factory/config.json`. All defaults are at the top of `.factory/common.py`.

- `auto_merge` (off): merge changes that pass every check and review.
- `browser` (off): lets the builder and the usability and design reviewers use your app in a browser, signed in as a test account. Agents only get the settings you list. The test account's data is real data on your backend.
- `max_parallel_jobs` (3), `max_rounds` (3), `job_budget_usd` (10).
- `wait_out_usage_limit` (off): when Claude's usage limit is hit, wait for the reset instead of stopping.
- `stages` and `reviewers`: models and limits for each step. Most steps use Opus, and code review uses Sonnet on low-risk jobs. An entry you change replaces the default, so give it in full.

## Licence

[MIT](LICENSE). If you build on this, please link back to this project.
