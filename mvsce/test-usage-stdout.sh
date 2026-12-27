#!/usr/bin/env bash
# Regression test for mvsce-target's help text (mvs-docker#68).
#
# The help text never goes to stdout, not for an error and not for --help:
# callers run `eval "$(mvsce-target ...)"`, and the lines of the help text are
# commands (among them `reap`, which stops every old instance).
#
# Only fakes are ever run: a `docker` that logs its arguments and never touches
# a real container, and an `ssh` that logs its arguments and runs the remote
# command on this machine, so that `--host` reaches the same fake `docker`.
# The script under test is reached through a symlink in the fake PATH, so the
# `eval` cases can run its output.
set -u

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script="$here/mvsce-target"
work=$(mktemp -d "${TMPDIR:-/tmp}/mvsce-usage-test.XXXXXX") || exit 1
trap 'rm -rf "$work"' EXIT

bin="$work/bin"
log="$work/docker.log"
sshlog="$work/ssh.log"
mkdir -p "$bin"
: > "$log"
: > "$sshlog"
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

# Fake ssh: log the call; `ssh -G HOST` answers with a hostname; otherwise the
# remote command (its environment assignments, then `bash -s -- ...`) runs
# here, with the script on stdin as it would be remotely.
cat > "$bin/ssh" <<'EOF'
#!/usr/bin/env bash
echo "ssh $*" >> "$FAKE_SSH_LOG"
if [ "$1" = -G ]; then echo "hostname fakehost.invalid"; exit 0; fi
while [ $# -gt 0 ]; do
    case "$1" in
        -o) shift 2 ;;
        -*) shift ;;
        *) break ;;
    esac
done
shift                      # the host
exec env "$@"
EOF
chmod +x "$bin/ssh"

export FAKE_DOCKER_LOG="$log"
export FAKE_SSH_LOG="$sshlog"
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
ssh_calls()    { grep -c "^ssh .*bash -s" "$sshlog" || true; }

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
check "no command writes the help to stderr" "$(grep -q 'mvsce-target up' <<<"$err" && echo 0 || echo 1)"

# 3. Unknown command: same contract.
out=$(mvsce-target bogus 2>/dev/null); rc=$?
check "unknown command exits 1" "$([ "$rc" -eq 1 ] && echo 0 || echo 1)"
check "unknown command writes nothing to stdout" "$([ -z "$out" ] && echo 0 || echo 1)"

# 4. The eval pattern from the bug report must not run reap (or any docker stop/rm).
: > "$log"
eval "$(mvsce-target 2>/dev/null)" >/dev/null 2>&1
check "eval of the no-command output runs no docker stop" "$([ "$(docker_calls stop)" -eq 0 ] && echo 0 || echo 1)"
check "eval of the no-command output runs no docker rm" "$([ "$(docker_calls rm)" -eq 0 ] && echo 0 || echo 1)"

# 5. --help exits 0, but its help text goes to stderr too, so eval runs nothing.
out=$(mvsce-target --help 2>/dev/null); rc=$?
check "--help exits 0" "$([ "$rc" -eq 0 ] && echo 0 || echo 1)"
check "--help writes nothing to stdout" "$([ -z "$out" ] && echo 0 || echo 1)"
err=$(mvsce-target --help 2>&1 >/dev/null)
check "--help writes the help to stderr" "$(grep -q 'mvsce-target up' <<<"$err" && echo 0 || echo 1)"
: > "$log"
eval "$(mvsce-target --help 2>/dev/null)" >/dev/null 2>&1
check "eval of --help runs no docker stop" "$([ "$(docker_calls stop)" -eq 0 ] && echo 0 || echo 1)"

# 6. --host: the same contract on the remote path. Positive control first:
#    reap through the fake ssh must reach the fake docker's stop.
: > "$log"; : > "$sshlog"
mvsce-target --host fakehost reap >/dev/null 2>&1
check "--host control: reap runs remotely and stops the fake instances" "$([ "$(docker_calls stop)" -ge 2 ] && echo 0 || echo 1)"
check "--host control: the remote script was sent over ssh" "$([ "$(ssh_calls)" -ge 1 ] && echo 0 || echo 1)"

# 6a. --host with no command: fails before any ssh call, nothing on stdout.
: > "$log"; : > "$sshlog"
out=$(mvsce-target --host fakehost 2>/dev/null); rc=$?
check "--host without command exits 1" "$([ "$rc" -eq 1 ] && echo 0 || echo 1)"
check "--host without command writes nothing to stdout" "$([ -z "$out" ] && echo 0 || echo 1)"
check "--host without command sends nothing over ssh" "$([ "$(ssh_calls)" -eq 0 ] && echo 0 || echo 1)"
: > "$log"; : > "$sshlog"
eval "$(mvsce-target --host fakehost 2>/dev/null)" >/dev/null 2>&1
check "eval of --host without command runs no docker stop" "$([ "$(docker_calls stop)" -eq 0 ] && echo 0 || echo 1)"

# 6b. --host with an unknown command: the remote usage must not reach stdout.
: > "$log"; : > "$sshlog"
out=$(mvsce-target --host fakehost bogus 2>/dev/null); rc=$?
check "--host unknown command exits 1" "$([ "$rc" -eq 1 ] && echo 0 || echo 1)"
check "--host unknown command writes nothing to stdout" "$([ -z "$out" ] && echo 0 || echo 1)"
: > "$log"; : > "$sshlog"
eval "$(mvsce-target --host fakehost bogus 2>/dev/null)" >/dev/null 2>&1
check "eval of --host unknown command runs no docker stop" "$([ "$(docker_calls stop)" -eq 0 ] && echo 0 || echo 1)"

if [ "$fails" -ne 0 ]; then
    echo "$fails check(s) failed"
    exit 1
fi
echo "all checks passed"
