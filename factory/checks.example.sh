#!/usr/bin/env bash
# The checks every job must pass. Owned by you: jobs can't edit this file, and run it with no
# network access. Exit non-zero on any failure.
set -euo pipefail
npm run lint
npm run typecheck
npm test
npm run build
