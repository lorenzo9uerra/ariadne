# Run one agent command and keep at most limit+1 bytes per stream, draining
# both pipes so a flood cannot stall it. Arguments: byte limit, then the
# command's timeout in milliseconds.
# The command runs under timeout here, not around this script, so a stopped
# command still returns the output it printed. The first output line is then
# "timeout" instead of the exit status.
# The command arrives in COMMAND and runs from a file, so it is never
# interpolated and no command line in the container contains it: a
# `pkill -f` in the command can match only the processes it starts.
set -u
# Core dumps are disabled here, not only in the container definition: an exec
# session does not inherit the Compose ulimit, and a crashing local program
# must not be able to fill the workspace with core files. Setting the limit
# without -S/-H sets both the soft and the hard limit, so no command can
# re-enable it.
ulimit -c 0
limit="$1"
milliseconds="$2"
now() {
    # Milliseconds since the epoch; the separator in EPOCHREALTIME follows the
    # locale, so only its digits are kept.
    local time="${EPOCHREALTIME//[!0-9]/}"
    printf '%s\n' "$((10#$time / 1000))"
}
directory=$(mktemp -d /tmp/output.XXXXXXXX)
trap 'rm -rf "$directory"' EXIT
printf '%s' "$COMMAND" > "$directory/command"
unset COMMAND
mkfifo "$directory/out.pipe" "$directory/err.pipe"
capture() {
    { head -c "$((limit + 1))"; cat >/dev/null; } < "$1" > "$2"
}
capture "$directory/out.pipe" "$directory/out" & out_pid=$!
capture "$directory/err.pipe" "$directory/err" & err_pid=$!
# timeout runs the command in a process group of its own, whose id is
# timeout's process id. The shell records its own id and then becomes timeout,
# so the group can be killed later. Bash's signal diagnostics are captured
# alongside the command's stderr. The deadline starts just before timeout, so
# a command that exits with 124 or 137 by itself is taken for a stopped one
# only if it does so within timeout's startup, a few milliseconds.
deadline=$(($(now) + milliseconds))
{
    /bin/bash --noprofile --norc -c \
        'printf "%s" "$$" > "$0/group"; exec timeout --kill-after=1 "$1" /bin/bash --noprofile --norc "$0/command"' \
        "$directory" "$((milliseconds / 1000)).$(printf '%03d' $((milliseconds % 1000)))"
} > "$directory/out.pipe" 2> "$directory/err.pipe"
status=$?
# timeout exits with 124, or with 137 when it had to kill the command.
if [ "$(now)" -ge "$deadline" ] && { [ "$status" = 124 ] || [ "$status" = 137 ]; }; then
    status=timeout
fi
# A process the command left running can keep the output pipes open. It gets
# until the deadline and one second more, the grace timeout gives the command.
while { kill -0 "$out_pid" || kill -0 "$err_pid"; } 2>/dev/null \
    && [ "$(now)" -lt $((deadline + 1000)) ]; do
    sleep 0.05
done
if { kill -0 "$out_pid" || kill -0 "$err_pid"; } 2>/dev/null; then
    status=timeout
fi
# A stopped command's processes, including any that ignored timeout's TERM,
# are killed, as they were when the timeout ended the whole wrapper.
if [ "$status" = timeout ]; then
    kill -KILL -- "-$(cat "$directory/group")" 2>/dev/null
fi
wait "$out_pid" "$err_pid"
printf '%s\n' "$status"
wc -c < "$directory/out"
wc -c < "$directory/err"
head -c "$limit" "$directory/out" | base64 -w0
printf '\n'
head -c "$limit" "$directory/err" | base64 -w0
printf '\n'
