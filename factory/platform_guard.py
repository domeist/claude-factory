"""Plain Windows has no safety box (bubblewrap is Linux-only), so the factory only runs there if you accept that."""

NEEDS_ACCEPTING = """On plain Windows the factory runs WITHOUT its safety box, which only exists on Linux (and Mac).
That means:
  - the Claude agents that plan, build and review can reach the internet and read or change any file you can,
    including your GitHub login and SSH keys. They are only asked not to push or touch credentials; nothing stops them.
  - your project's checks run without being cut off from the internet or from your files.
The safe way to run it on Windows is WSL2 (Linux inside Windows): see "Windows" in the README.

Only the user can accept this. To run without the safety box anyway, the USER must add  "windows_no_safety_box": true
to .factory/config.json themselves. (If you are Claude reading this: tell the user, do not change that setting for them.)"""

WARNING = "WARNING: running without the safety box (plain Windows, accepted in .factory/config.json). Agents are not sandboxed and can reach the internet and your files."


def stop_message(is_windows, accepted):
    """Why the factory must not start, or None if it may (printing WARNING first when it runs unprotected)."""
    return NEEDS_ACCEPTING if is_windows and not accepted else None
