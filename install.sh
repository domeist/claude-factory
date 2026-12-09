#!/usr/bin/env bash
# Copies the factory into a project, or updates it. Your settings, checks and job records are left alone.
# Usage: ./install.sh /path/to/project
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
project=${1:?Usage: install.sh /path/to/project}
git -C "$project" rev-parse --git-dir >/dev/null
mkdir -p "$project/.factory/prompts" "$project/.claude/skills/factory"
cp "$src"/factory/*.py "$src"/factory/board.html "$src"/factory/browse.mjs "$project/.factory/"
cp "$src"/factory/prompts/*.md "$project/.factory/prompts/"
cp "$src"/skill/SKILL.md "$project/.claude/skills/factory/"
echo "Factory copied into $project/.factory"
