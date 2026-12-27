#!/bin/zsh
set -eu
cd "${0:A:h}"
export PATH="$PWD/node_modules/.bin:/opt/homebrew/bin:$PATH"
exec node scripts/dev-runner.ts dev:desktop --home-dir "$PWD/.t3" --no-seed
