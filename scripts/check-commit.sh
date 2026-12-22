#!/usr/bin/env bash
set -euo pipefail

target=${1:-'@{upstream}'}
head=$(git rev-parse --verify HEAD)
base=$(git merge-base "$target" "$head")
git diff --check "$base" "$head"

# Include tracked files omitted from the deployment archive. Never copy the local .env.
venv="$PWD/.venv/bin"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export GIT_INDEX_FILE="$tmp/index"
git read-tree "$head"
git checkout-index --all --prefix="$tmp/head/"
cd "$tmp/head"
echo "Checking $head against $target (merge base $base)"
"$venv/ruff" format --check .
"$venv/ruff" check .
export DB_ENGINE=sqlite DB_NAME="$tmp/check.sqlite3"
"$venv/python" manage.py makemigrations --check
"$venv/python" manage.py check
