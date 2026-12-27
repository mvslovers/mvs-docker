#!/usr/bin/env bash
# Regression test for mvsce-target's help text (mvs-docker#68).
#
# A wrong or missing command must not write the help text to stdout: callers
# run `eval "$(mvsce-target ...)"`, and the lines of the help text are
# commands (among them `reap`, which stops every old instance).
#
# Only a fake `docker` is ever run: it logs its arguments and never touches a
# real container. The script under test is reached through a symlink in the
# fake PATH, so the `eval` case can run its help lines.
set -u

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script="$here/mvsce-target"
work=$(mktemp -d "${TMPDIR:-/tmp}/mvsce-usage-test.XXXXXX") || exit 1
trap 'rm -rf "$work"' EXIT

bin="$work/bin"
log="$work/docker.log"
mkdir -p "$bin"
: > "$log"
ln -s "$script" "$bin/mvsce-target"

# Fake docker: log every call; report two old instances carrying the label
# so that `reap` has something to stop; every other call succeeds silently.
cat > "$bin/docker" <<'EOF'
#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_DOCKER_LOG"
case "$1" in
    ps) case "$*" in *label=*) printf 'mvsce-fake1\nmvsce-fake2\n' ;; esac ;;
    inspect) echo 1 ;;
esac
exit 0
EOF
chmod +x "$bin/docker"

export FAKE_DOCKER_LOG="$log"
export PATH="$bin:$PATH"
export MVSCE_TARGET_RUNTIME=docker
unset MVSCE_TARGET_HOST

fails=0
check() {    # check DESCRIPTION CONDITION-RESULT
    if [ "$2" = 0 ]; then
        echo "ok   $1"
    else
        echo "FAIL $1"
        fails=$((fails + 1))
    fi
}
docker_calls() { grep -c "^docker $1" "$log" || true; }

# 1. Positive control: reap must reach docker stop with the fake in place.
: > "$log"
mvsce-target reap >/dev/null 2>&1
check "control: reap stops the fake instances" "$([ "$(docker_calls stop)" -ge 2 ] && echo 0 || echo 1)"

# 2. No command: exit 1, nothing on stdout, help on stderr.
: > "$log"
out=$(mvsce-target 2>/dev/null); rc=$?
check "no command exits 1" "$([ "$rc" -eq 1 ] && echo 0 || echo 1)"
check "no command writes nothing to stdout" "$([ -z "$out" ] && echo 0 || echo 1)"
err=$(mvsce-target 2>&1 >/dev/null)
check "no command writes the help to stderr" "$(grep -q 'mvsce-target up' <<<"$err" ; echo $?)"

# 3. Unknown command: same contract.
out=$(mvsce-target bogus 2>/dev/null); rc=$?
check "unknown command exits 1" "$([ "$rc" -eq 1 ] && echo 0 || echo 1)"
check "unknown command writes nothing to stdout" "$([ -z "$out" ] && echo 0 || echo 1)"

# 4. The eval pattern from the bug report must not run reap (or any docker stop/rm).
: > "$log"
eval "$(mvsce-target 2>/dev/null)" >/dev/null 2>&1
check "eval of the no-command output runs no docker stop" "$([ "$(docker_calls stop)" -eq 0 ] && echo 0 || echo 1)"
check "eval of the no-command output runs no docker rm" "$([ "$(docker_calls rm)" -eq 0 ] && echo 0 || echo 1)"

# 5. --help is a request, so it keeps stdout and exits 0.
out=$(mvsce-target --help 2>/dev/null); rc=$?
check "--help exits 0" "$([ "$rc" -eq 0 ] && echo 0 || echo 1)"
check "--help writes the help to stdout" "$(grep -q 'usage\|mvsce-target' <<<"$out"; echo $?)"

if [ "$fails" -ne 0 ]; then
    echo "$fails check(s) failed"
    exit 1
fi
echo "all checks passed"
