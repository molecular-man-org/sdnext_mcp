#!/usr/bin/env bash
# Update this project to a version of the template, and show what it did.
#
#   scripts/kit-update.sh v0.6.0
#   scripts/kit-update.sh v3.9.1 --data agent_issues=false     also change one of the project's answers (copier.yml)
#
# It runs `copier update`, stops if a file that is not the kit's own changed
# (an update must never touch the project's files), runs the project's check
# command, and prints the standard's score before and after.
#
# Run it on a clean branch. It commits nothing. Copier merges a project's edit to a file that the new version also
# changed by writing both into the file between markers (`<<<<<<< before updating` ... `>>>>>>> after updating`).
# A kit file is the kit's, whole: one left with markers is REPLACED by the new version's file and staged, and the
# update lists it, so a project never has to pick halves of a file it does not own (Issue #256). Where the project's
# copy differed from the last version only in blank lines and spaces at the ends of lines (its formatter's doing),
# the list says so: nothing was lost. Where it held changes of the project's own, the update still finishes but ends
# 3: read the listed files, and carry over what the project needs, before the change is merged. A marker in any other
# file fails the update: a committed marker is read by whoever opens the file (realm-weaver, Issue #170).
#
# Owned by the template: change it there, not in a project.
set -uo pipefail

# After `copier update` the script hands over to the copy the update just wrote (`--after-update BEFORE`), so
# the list of the kit's files below is always the new version's. An old copy does not know the files that were
# added since it was made.
if [ "${1:-}" = "--after-update" ]; then
  after_update=1
  before=${2:-unknown}
else
  after_update=0
fi

version=${1:-}
if [ "$after_update" = 0 ] && [ -z "$version" ]; then
  echo "usage: scripts/kit-update.sh VERSION [--data NAME=VALUE]...   (for example v0.6.0)" >&2
  exit 2
fi
# Answers to change with the update. Anything else after the version is refused: an argument that nothing read would
# look like it had worked. The second half is handed them too (after BEFORE), and reads each back from the answers file.
data=()
shift
if [ "$after_update" = 1 ] && [ $# -gt 0 ]; then shift; fi
# The first half says, with --self-replaced real|formatting, that it put the kit's version over this very script
# (below): an argument, not a variable a caller's environment could hold.
self_replaced=
self=()
while [ $# -gt 0 ]; do
  if [ "$after_update" = 1 ] && [ "$1" = "--self-replaced" ] && [[ "${2:-}" =~ ^(real|formatting)$ ]]; then
    self_replaced=$2
    shift 2
    continue
  fi
  if [ "$1" != "--data" ] || [[ "${2:-}" != ?*=* ]]; then
    printf 'usage: scripts/kit-update.sh VERSION [--data NAME=VALUE]...   (not understood: %s)\n' "$*" >&2
    exit 2
  fi
  data+=(--data "$2")
  shift 2
done

here=$(cd "$(dirname "$0")" && pwd)
root=$(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE git -C "$here" rev-parse --show-toplevel) || exit 2
cd "$root" || exit 2

score() { python3 "$here/standard_check.py" --repo "$root" --report-only | tail -n 1; }

# Copier's marker lines are exact, so a Markdown rule (`=======` under a heading) or a diff in a document is not one.
markers='^(<<<<<<< before updating|>>>>>>> after updating)$'

# Fill the array `names` with every path `git status` lists, read with -z: a name with a space or a non-ASCII letter
# comes as it is, not in quotes (Issue #256). A rename gives its new name; the old one, which follows it, is skipped.
list_changed() {
  names=()
  local entry skip=0
  while IFS= read -r -d '' entry; do
    if [ "$skip" = 1 ]; then skip=0; continue; fi
    case "${entry:0:1}" in R | C) skip=1 ;; esac
    names+=("${entry:3}")
  done < <(git status --porcelain -z "$@")
}

# Is the project's side of a conflicted file the last version's file but for blank lines and white space at the ends
# of lines? Copier records the last version's file as stage 1 of the conflict and the project's as stage 2. Space
# inside a line or at its start is never formatting: in Python, YAML and shell it changes what the file does
# (`rm -rf / tmp/build`, a line indented into an `if`). A file the last version did not have ("added by both": no
# stage 1, or the empty one Copier records) is never formatting only.
formatting_only() {
  local old mine difference
  old=$(git rev-parse -q --verify ":1:$1") || return 1
  mine=$(git rev-parse -q --verify ":2:$1") || return 1
  [ "$(git cat-file -s "$old")" != 0 ] || return 1
  # No external diff program or text filter of the project's or the user's git configuration may answer for git.
  difference=$(git diff --no-ext-diff --no-textconv --ignore-blank-lines --ignore-space-at-eol "$old" "$mine") || return 1
  [ -z "$difference" ]
}

if [ "$after_update" = 0 ]; then
  if [ -n "$(git status --porcelain)" ]; then
    echo "The working tree is not clean. Commit or stash first, so the update's changes can be read on their own." >&2
    exit 2
  fi
  before=$(score)
  echo "==> update to $version"
  uvx --quiet copier@9.18.2 update --trust --defaults --vcs-ref "$version" ${data[@]+"${data[@]}"} || {
    echo "FAILED: copier update did not finish. Nothing else was done." >&2
    exit 1
  }
  # The update may have left this very script with conflict markers, which bash cannot run. It is a kit file: the
  # new version's copy (stage 3 of the conflict) goes there before the hand-over, and the second half lists it.
  if grep -q -E "$markers" scripts/kit-update.sh; then
    if ! git cat-file -e ":3:scripts/kit-update.sh" 2>/dev/null; then
      echo "FAILED: the update left conflict markers in scripts/kit-update.sh itself and git holds no new version of it. Put the kit's file there by hand, then run: scripts/kit-update.sh --after-update unknown" >&2
      exit 1
    fi
    self_replaced=real
    if formatting_only scripts/kit-update.sh; then self_replaced=formatting; fi
    if ! git checkout --theirs -- scripts/kit-update.sh || ! git add -- scripts/kit-update.sh \
      || grep -q -E "$markers" scripts/kit-update.sh; then
      echo "FAILED: scripts/kit-update.sh itself holds conflict markers and could not be replaced by the kit's version." >&2
      exit 1
    fi
    self=(--self-replaced "$self_replaced")
  fi
  exec bash "$root/scripts/kit-update.sh" --after-update "$before" ${data[@]+"${data[@]}"} ${self[@]+"${self[@]}"}
fi

# The kit's own files: everything an update is allowed to rewrite.
kit='^(\.copier-answers\.yml|standard-baseline\.json|scripts/(standard_check\.py|standard-checks\.sh|ci-tools\.sh|ci-verdict\.py|pr_flow\.py|fix_workflows\.py|fix_standard\.py|format-check\.sh|lint-check\.sh|lane-fix\.sh|kit-update\.sh|vuln-scan\.py|dep_merge\.py|work\.py|automerge\.py|branch_cleanup\.py|tidy\.py|issue_count\.py|issue_hygiene\.py|copy_sync\.py|stale_checks\.py|daily_release\.py|migration-new\.py|ipad-smoke\.py|failure_issue\.py|builder_refresh\.py|ran_tests\.py|flaky_summary\.py)|docs/phone-app-decisions\.md|supabase/tests/kit_text_columns_capped\.test\.sql|e2e/kit/|\.claude/(hooks|agents|skills)/|\.claude/queue\.md|\.github/workflows/(builder-(sync|cleanup)[^/]*|daily-release|stale-checks|vuln-scan|dependency-merge|automerge|branch-cleanup|failure-issue|agent-issue|e2e-full)\.yml)'
# A project with its own `.yamllint.yaml` is read by yamllint before the kit's `.yamllint.yml`, which would do nothing
# there; copier puts it back after the project deleted it (Issue #206). Drop the one the update just added.
if [ -f .yamllint.yaml ] && [ "$(git status --porcelain -- .yamllint.yml)" = "?? .yamllint.yml" ]; then
  rm -f .yamllint.yml
  echo "==> removed the kit's .yamllint.yml: this project has its own .yamllint.yaml, which yamllint reads first"
fi
# A project that answered `agent_issues: false` does not get agent-issue.yml (Issue #227). Copier stops rendering an
# excluded file; whether it also deletes the copy the project has depends on the update (from a kit without the
# question it leaves it), so it is deleted here. The deletion is staged, the one thing this script stages: the checker
# lists the files git knows, and would read a file deleted only on disk as an empty workflow (CI-4 fails).
agent=.github/workflows/agent-issue.yml
if grep -q -E '^agent_issues:[[:space:]]*false[[:space:]]*$' .copier-answers.yml 2>/dev/null &&
  { [ -f "$agent" ] || git ls-files --error-unmatch -- "$agent" >/dev/null 2>&1; }; then
  rm -f "$agent"
  git rm -q --cached --ignore-unmatch -- "$agent"
  echo "==> removed $agent: this project answered agent_issues: false (.copier-answers.yml)"
fi
list_changed
changed=()
others=()
for name in ${names[@]+"${names[@]}"}; do
  changed+=("$name")
  if ! printf '%s\n' "$name" | grep -q -E "$kit"; then others+=("$name"); fi
done

# A newer version of the standard may count something it did not count before. Such a rule starts at today's
# figure, so that the update itself never turns the checks red. A count already recorded is not touched, with one
# exception: where the checker changed the way it counts a rule, that figure is re-recorded once, and what the project
# was over it before, it is over it after.
echo "==> counted rules that are new in this version"
python3 "$here/standard_check.py" --repo "$root" --extend-baseline || true

echo "==> changed by the update"
if [ "${#changed[@]}" -gt 0 ]; then printf '%s\n' "${changed[@]}"; else echo "(nothing)"; fi

failed=0
# An answer given with --data that the answers file does not hold did nothing: a misspelt name (Copier takes any name
# and says nothing), a question this project is not asked, or a value Copier read as something else.
if [ "${#data[@]}" -gt 0 ]; then
  if ! python3 - "${data[@]}" <<'PY'
import re
import sys

text = open(".copier-answers.yml", encoding="utf-8").read()
words = {**dict.fromkeys(("true", "yes", "on", "y", "1"), "true"), **dict.fromkeys(("false", "no", "off", "n", "0"), "false")}


def plain(value):
    value = value.strip()
    if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1].replace("''", "'") if value[0] == "'" else value[1:-1]
    return words.get(value.lower(), value)


bad = 0
for pair in sys.argv[2::2]:
    name, _, given = pair.partition("=")
    found = re.search(r"(?m)^" + re.escape(name) + r":[ \t]*(.*)$", text)
    if found is None:
        print(f"FAILED: --data {pair}: the answers file has no `{name}`. Is the name right (see copier.yml), and is this "
              "project asked that question?", file=sys.stderr)
        bad = 1
    elif plain(found.group(1)) != plain(given):
        print(f"FAILED: --data {pair}: the answers file says `{name}: {found.group(1).strip()}`.", file=sys.stderr)
        bad = 1
sys.exit(bad)
PY
  then
    failed=1
  fi
fi
if [ "${#others[@]}" -gt 0 ]; then
  echo "FAILED: the update changed files that are the project's own, or left a conflict:" >&2
  printf '  %s\n' "${others[@]}" >&2
  echo "Read each one before going on. A file ending in .rej is a change that did not apply." >&2
  failed=1
fi

# Copier merges a project's edit to a file with the new version by writing both into the file between markers.
# In a kit file the kit's side wins (Issue #256): Copier records the new version's file as stage 3 of the conflict in
# the index, which `git checkout --theirs` writes out whole, byte for byte. The file is then staged, so no unmerged
# path is left for the project's commit to stop on. Any other file with markers, and a kit file whose new version git
# cannot give (no conflict recorded in the index), fails the update as before.
conflicted=()
replaced=()
formatted=()
# The first half replaced this script itself before it handed over, and said which kind it was (--self-replaced).
case "$self_replaced" in
  real) replaced+=("scripts/kit-update.sh") ;;
  formatting) formatted+=("scripts/kit-update.sh") ;;
esac
list_changed --untracked-files=all
for name in ${names[@]+"${names[@]}"}; do
  if [ ! -f "$name" ] || ! grep -q -E "$markers" "$name"; then continue; fi
  kind=real
  if formatting_only "$name"; then kind=formatting; fi  # read before the stages go, at `git add`
  # Without a stage 3 `git checkout --theirs` would quietly write the project's committed file back: ask first.
  if printf '%s\n' "$name" | grep -q -E "$kit" && git cat-file -e ":3:$name" 2>/dev/null \
    && git checkout --theirs -- "$name" 2>/dev/null && ! grep -q -E "$markers" "$name" && git add -- "$name"; then
    if [ "$kind" = formatting ]; then formatted+=("$name"); else replaced+=("$name"); fi
  else
    conflicted+=("$name")
  fi
done
replaced_block() {
  if [ "${#replaced[@]}" -gt 0 ]; then
    echo "REPLACED with the kit's version (the project's own changes to these kit files are not kept):"
    printf '  %s\n' "${replaced[@]}"
    echo "  To see what was lost in one: git diff HEAD -- FILE. A change the project needs in a kit file is asked for"
    echo "  in claude-repo-template (the \"Kit bug\" form), never made in the project's copy."
  fi
  if [ "${#formatted[@]}" -gt 0 ]; then
    echo "Replaced, formatting only (nothing of the project's was lost):"
    printf '  %s\n' "${formatted[@]}"
  fi
}
replaced_block
if [ "${#conflicted[@]}" -gt 0 ]; then
  echo "FAILED: the update left conflict markers (<<<<<<< before updating) in:" >&2
  printf '  %s\n' "${conflicted[@]}" >&2
  echo "These are not kit files the update could replace. Keep the right half of each, delete the markers, and run" >&2
  echo "the update's checks again. Never commit them." >&2
  failed=1
fi

# Where the project formats with Prettier, every file the update wrote gets the project's format (dot-folders and
# workflows included), so the update itself does not fail the project's format check (realm-weaver, v1.3.9: the two new
# workflows; bmodbridge-mobile-dev, v3.8.0: queue.md, .copier-answers.yml and a workflow, Issue #199). rollout.py does
# the same.
prettier=$(python3 -c 'import json; d=json.load(open("package.json")); print({**d.get("dependencies",{}),**d.get("devDependencies",{})}.get("prettier","").lstrip("^~"))' 2>/dev/null || true)
if [ -n "$prettier" ]; then
  pretty=()
  list_changed --untracked-files=all
  for name in ${names[@]+"${names[@]}"}; do
    if [ -f "$name" ]; then pretty+=("$name"); fi
  done
  if [ "${#pretty[@]}" -gt 0 ]; then
    echo "==> formatting ${#pretty[@]} of the update's files with the project's Prettier $prettier"
    npx --yes "prettier@$prettier" --write --ignore-unknown "${pretty[@]}" >/dev/null || echo "Prettier did not finish; the format check says what is left." >&2
    npx --yes "prettier@$prettier" --check --ignore-unknown "${pretty[@]}" >/dev/null 2>&1 || echo "Some files are still not in the project's format; the format check names them." >&2
  fi
fi

command=$(python3 -c 'import json,sys; print(json.load(open("standard.json")).get("check_command","scripts/check.sh"))' 2>/dev/null || echo scripts/check.sh)
# A check command that is a script file without its executable bit (realm-weaver's run_checks.py was) runs through
# its interpreter rather than failing with "Permission denied".
if [ -f "$command" ] && [ ! -x "$command" ]; then
  case "$command" in
    *.py) command="python3 $command" ;;
    *) command="bash $command" ;;
  esac
fi
echo "==> check command: $command"
if ! bash -c "$command"; then
  echo "FAILED: the check command does not pass after the update." >&2
  failed=1
fi

echo "==> score"
echo "before: $before"
echo "after:  $(score)"
replaced_block
# Changes of the project's own were replaced: the update is done, but not to be merged unread (Issue #256).
if [ "$failed" = 0 ] && [ "${#replaced[@]}" -gt 0 ]; then
  echo "STOP: the update replaced changes of this project's own in the kit files listed under REPLACED:" >&2
  printf '  %s\n' "${replaced[@]}" >&2
  echo "Do not merge it before reading each (git diff HEAD -- FILE) and carrying over what the project still needs" >&2
  echo "another way. Open its pull request with that list in the body and the label \`parked\`." >&2
  exit 3
fi

exit $failed
