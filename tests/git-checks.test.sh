#!/usr/bin/env bash
set -euo pipefail

export LC_ALL=C
repo=$PWD
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE
git init -q "$tmp"
cd "$tmp"
ln -s "$repo/.venv" .venv
cp -r "$repo/.githooks" .
cp "$repo/pyproject.toml" .
git config --local core.hooksPath .githooks
file='sample [a].py'
printf 'untracked=9\n' > 'sample a.py'
printf 'number=1' > "$file"
git --literal-pathspecs add -- pyproject.toml "$file"
git hook run pre-commit
test "$(git show ":$file")" = 'number = 1'
git diff --exit-code
test "$(cat 'sample a.py')" = 'untracked=9'

# A clean staged version must be linted independently of unstaged changes.
printf 'unused = undefined\n' >> "$file"
git hook run pre-commit
test "$(git show ":$file")" = 'number = 1'
grep -q undefined "$file"

expect_failure() {
  if git hook run pre-commit > "$tmp/output" 2>&1; then
    echo "Hook unexpectedly accepted $1" >&2
    exit 1
  fi
  grep -q "$1" "$tmp/output" || { cat "$tmp/output"; exit 1; }
}

# A hidden worktree change must never cause Git to omit a required formatting patch.
printf 'number=2\n' > "$file"
git --literal-pathspecs add -- "$file"
git update-index --assume-unchanged -- "$file"
expect_failure 'assume-unchanged'
test "$(git show ":$file")" = 'number=2'
test "$(cat "$file")" = 'number=2'
git update-index --no-assume-unchanged -- "$file"
git update-index --skip-worktree -- "$file"
expect_failure 'skip-worktree'
git update-index --no-skip-worktree -- "$file"

# git apply --index would recreate the old path after a deletion or rename.
printf 'second=3\n' > second.py
git add second.py
mv "$file" renamed.py
expect_failure 'Cannot safely format'
test ! -e "$file"
test "$(cat renamed.py)" = 'number=2'
test "$(git show ":$file")" = 'number=2'
test "$(git show :second.py)" = 'second=3'
test "$(cat second.py)" = 'second=3'
mv renamed.py "$file"
unlink second.py
expect_failure 'Cannot safely format'
test ! -e second.py
test "$(git show :second.py)" = 'second=3'
test "$(cat "$file")" = 'number=2'
test "$(git show ":$file")" = 'number=2'
git checkout-index -- second.py
# Restored files can have new timestamps even when their contents match the index.
touch -t 200001010000 second.py
git hook run pre-commit
test "$(cat 'sample a.py')" = 'untracked=9'
test -z "$(git ls-files -- 'sample a.py')"
test "$(git show ":$file")" = 'number = 2'
test "$(git show :second.py)" = 'second = 3'

# Formatting a partially staged file must never drop edits or stage them implicitly.
printf 'number=2\n' > "$file"
git --literal-pathspecs add -- "$file"
printf 'other = 3\n' >> "$file"
expect_failure 'Cannot safely format'
test "$(git show ":$file")" = 'number=2'
test "$(cat "$file")" = $'number=2\nother = 3'

printf 'number = missing\n' > "$file"
git --literal-pathspecs add -- "$file"
printf 'number = 3\n' > "$file"
expect_failure 'F821'
test "$(git show ":$file")" = 'number = missing'
git --literal-pathspecs add -- "$file"
mkdir -p sample/migrations
printf 'number=4\n' > sample/migrations/0001_initial.py
git add sample/migrations
git hook run pre-commit
test "$(git show :sample/migrations/0001_initial.py)" = 'number=4'
printf 'bad whitespace  \n' > sample.txt
git add sample.txt
expect_failure 'trailing whitespace'
