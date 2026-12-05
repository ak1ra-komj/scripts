#!/usr/bin/env bash
set -o errexit -o nounset -o errtrace

: "${HOME:?HOME must be set}"

SCRIPT_NAME="$(basename "$(readlink -f "${0}")")"
readonly SCRIPT_NAME
readonly BIN_DIR="${HOME}/.local/bin"
readonly UNIT_DIR="${HOME}/.config/systemd/user"
readonly CONFIG_DIR="${HOME}/.config/agent-warmup"
readonly COMMAND_DIR="${CONFIG_DIR}/commands"
readonly WARMUP_BIN="${BIN_DIR}/agent-warmup"
readonly SERVICE_FILE="${UNIT_DIR}/agent-warmup@.service"

DAYS_SPEC=""
DELAY_SEC=""
INTERVAL_MIN=""
UNTIL_TIME=""
ENABLE_LINGER=0
UNINSTALL=0
declare -a REMOVE_AGENTS=()
declare -A AGENT_TIMES=()
declare -A AGENT_COMMANDS=()
declare -r -A BUILTIN_COMMANDS=(
    [codex]="codex exec --skip-git-repo-check \"\${AGENT_WARMUP_PROMPT}\""
    [agy]="agy -p \"\${AGENT_WARMUP_PROMPT}\""
)

warn() { printf 'Warning: %s\n' "${*}" >&2; }
die() {
    printf 'Error: %s\n' "${*}" >&2
    exit 1
}

require_command() {
    local -a missing=()
    local cmd
    for cmd in "${@}"; do
        command -v "${cmd}" >/dev/null 2>&1 || missing+=("${cmd}")
    done
    [[ ${#missing[@]} -eq 0 ]] || die "Required command(s) not installed: ${missing[*]}"
}

validate_agent() {
    [[ "${1}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "Invalid agent name '${1}'"
}

normalize_time() {
    local val="${1}" label="${2}"
    [[ "${val}" =~ ^([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9])?$ ]] || die "Invalid time '${val}' for ${label}"
    [[ "${val}" =~ ^[0-9]{2}:[0-9]{2}$ ]] && val="${val}:00"
    printf '%s' "${val}"
}

expand_agent_times() {
    local start="${1}" h m s cur until_sec step_sec
    IFS=: read -r h m s <<<"${start}"
    cur=$((10#${h} * 3600 + 10#${m} * 60 + 10#${s}))
    IFS=: read -r h m s <<<"${UNTIL_TIME}"
    until_sec=$((10#${h} * 3600 + 10#${m} * 60 + 10#${s}))
    step_sec=$((10#${INTERVAL_MIN} * 60))

    printf '%02d:%02d:%02d\n' $((cur / 3600)) $(((cur % 3600) / 60)) $((cur % 60))
    [[ "${step_sec}" -gt 0 ]] || return 0
    cur=$((cur + step_sec))
    while [[ "${cur}" -le "${until_sec}" ]]; do
        printf '%02d:%02d:%02d\n' $((cur / 3600)) $(((cur % 3600) / 60)) $((cur % 60))
        cur=$((cur + step_sec))
    done
}

usage() {
    local code="${1:-0}" fd=1
    [[ "${code}" -eq 0 ]] || fd=2
    cat <<EOF >&"${fd}"
Usage: ${SCRIPT_NAME} [options] <agent>=<HH:MM> [...]

Arguments:
  <agent>=<HH:MM>          Agent name and daily first warmup time (24h HH:MM or
                           HH:MM:SS). Repeats every --interval minutes up to
                           --until. Built-ins: codex, agy. Others need --command
                           on first setup; existing commands/<agent>.sh files are
                           kept unless overridden with --command.

Options:
  -h, --help               Show this help
  --command <agent>=<cmd>  Bash warmup command using \${AGENT_WARMUP_PROMPT}
                           (repeatable; agent must also be scheduled)
  --days <spec>            Systemd calendar day spec (default: "*-*-*", daily;
                           accepts "daily" or specs like "Mon..Fri")
  --interval <min>         Repeat interval in minutes (default: 305, i.e. 5h05m;
                           0 disables repeating)
  --until <HH:MM>          Latest time of day to start a new warmup window
                           (default: 23:00; skips late-night hours after this)
  --delay <sec>            RandomizedDelaySec in seconds (default: 120)
  --linger                 Run 'loginctl enable-linger' for the current user
  --remove <agent>         Remove an agent's timer (repeatable; keeps command)
  --uninstall              Remove all timers, service, runner, and commands

Runner env: AGENT_WARMUP_PROMPT, AGENT_WARMUP_TIMEOUT (default: 45s)
EOF
    exit "${code}"
}

parse_args() {
    local args arg agent val
    if ! args="$(getopt --options="h" --longoptions="help,command:,days:,interval:,until:,delay:,linger,remove:,uninstall" --name="${SCRIPT_NAME}" -- "${@}")"; then
        usage 1
    fi
    eval set -- "${args}"

    while true; do
        case "${1}" in
            -h | --help) usage 0 ;;
            --command)
                [[ "${2}" == *=* ]] || die "--command expects <agent>=<command>"
                agent="${2%%=*}"
                val="${2#*=}"
                validate_agent "${agent}"
                [[ -n "${val//[[:space:]]/}" ]] || die "Empty command for agent '${agent}'"
                AGENT_COMMANDS["${agent}"]="${val}"
                shift 2
                ;;
            --days)
                [[ -n "${2//[[:space:]]/}" && "${2}" != *$'\n'* ]] || die "Invalid --days specification"
                DAYS_SPEC="${2}"
                shift 2
                ;;
            --interval)
                [[ "${2}" =~ ^[0-9]+$ ]] || die "--interval requires an integer (got '${2}')"
                INTERVAL_MIN="${2}"
                shift 2
                ;;
            --until)
                UNTIL_TIME="$(normalize_time "${2}" "--until")"
                shift 2
                ;;
            --delay)
                [[ "${2}" =~ ^[0-9]+$ ]] || die "--delay requires an integer (got '${2}')"
                DELAY_SEC="${2}"
                shift 2
                ;;
            --linger)
                ENABLE_LINGER=1
                shift
                ;;
            --remove)
                validate_agent "${2}"
                REMOVE_AGENTS+=("${2}")
                shift 2
                ;;
            --uninstall)
                UNINSTALL=1
                shift
                ;;
            --)
                shift
                break
                ;;
            *) die "Unexpected option: ${1}" ;;
        esac
    done

    for arg in "${@}"; do
        [[ "${arg}" == *=* ]] || die "Expected <agent>=<HH:MM>, got '${arg}'"
        agent="${arg%%=*}"
        val="${arg#*=}"
        validate_agent "${agent}"
        AGENT_TIMES["${agent}"]="$(normalize_time "${val}" "'${agent}'")"
    done
}

validate_requests() {
    local agent t cal_expr

    if [[ "${UNINSTALL}" -eq 1 ]]; then
        if [[ -n "${DAYS_SPEC}" || -n "${DELAY_SEC}" || -n "${INTERVAL_MIN}" || -n "${UNTIL_TIME}" || "${ENABLE_LINGER}" -eq 1 || ${#REMOVE_AGENTS[@]} -gt 0 || ${#AGENT_TIMES[@]} -gt 0 || ${#AGENT_COMMANDS[@]} -gt 0 ]]; then
            die "--uninstall cannot be combined with other options or arguments"
        fi
        return 0
    fi

    if [[ ${#AGENT_TIMES[@]} -eq 0 && ${#REMOVE_AGENTS[@]} -eq 0 && ${#AGENT_COMMANDS[@]} -eq 0 && "${ENABLE_LINGER}" -eq 0 ]]; then
        printf 'Error: No agents or actions specified\n' >&2
        usage 1
    fi

    for agent in "${!AGENT_COMMANDS[@]}"; do
        [[ -n "${AGENT_TIMES[${agent}]:-}" ]] || die "--command for '${agent}' requires a schedule, e.g. ${agent}=06:00"
    done

    [[ ${#AGENT_TIMES[@]} -gt 0 ]] || return 0

    if [[ -z "${DAYS_SPEC}" || "${DAYS_SPEC}" == "daily" ]]; then
        DAYS_SPEC="*-*-*"
    fi
    DELAY_SEC="${DELAY_SEC:-120}"
    INTERVAL_MIN="${INTERVAL_MIN:-305}"
    UNTIL_TIME="${UNTIL_TIME:-23:00:00}"

    for agent in "${!AGENT_TIMES[@]}"; do
        if [[ -z "${AGENT_COMMANDS[${agent}]:-}" && ! -f "${COMMAND_DIR}/${agent}.sh" ]]; then
            [[ -n "${BUILTIN_COMMANDS[${agent}]:-}" ]] || die "No warmup command for '${agent}'; pass --command '${agent}=<cmd>'"
            AGENT_COMMANDS["${agent}"]="${BUILTIN_COMMANDS[${agent}]}"
        fi

        if command -v systemd-analyze >/dev/null 2>&1; then
            while IFS= read -r t; do
                cal_expr="${DAYS_SPEC} ${t}"
                systemd-analyze calendar "${cal_expr}" >/dev/null 2>&1 || die "Invalid OnCalendar expression '${cal_expr}'"
            done < <(expand_agent_times "${AGENT_TIMES[${agent}]}")
        fi
    done
}

uninstall_all() {
    local timer unit_name
    printf '%s\n' "Uninstalling agent-warmup timers, service, runner, and commands..."
    shopt -s nullglob
    for timer in "${UNIT_DIR}"/agent-warmup-*.timer; do
        unit_name="$(basename "${timer}")"
        systemctl --user disable --now "${unit_name}" 2>/dev/null || true
        rm -f "${timer}"
        printf '  Removed %s\n' "${unit_name}"
    done
    shopt -u nullglob

    systemctl --user stop 'agent-warmup@*.service' 2>/dev/null || true
    rm -f "${SERVICE_FILE}" "${WARMUP_BIN}"
    rm -rf -- "${COMMAND_DIR:?}"
    rmdir "${CONFIG_DIR}" 2>/dev/null || true
    systemctl --user daemon-reload
    systemctl --user reset-failed 'agent-warmup@*.service' 'agent-warmup-*.timer' 2>/dev/null || true
    printf '%s\n' "Done."
}

remove_agent_timers() {
    local agent unit_name timer_file
    for agent in "${REMOVE_AGENTS[@]}"; do
        unit_name="agent-warmup-${agent}.timer"
        timer_file="${UNIT_DIR}/${unit_name}"
        systemctl --user disable --now "${unit_name}" 2>/dev/null || true
        systemctl --user stop "agent-warmup@${agent}.service" 2>/dev/null || true
        if [[ -e "${timer_file}" || -L "${timer_file}" ]]; then
            rm -f "${timer_file}"
            printf 'Removed timer: %s\n' "${unit_name}"
        else
            warn "No timer found for '${agent}'"
        fi
    done
    systemctl --user daemon-reload
    for agent in "${REMOVE_AGENTS[@]}"; do
        systemctl --user reset-failed "agent-warmup@${agent}.service" "agent-warmup-${agent}.timer" 2>/dev/null || true
    done
}

resolve_path_prefix() {
    local agent="${1}" cmd="${2}" word bin dir real prefix=""
    local -a words=() candidates=("${agent}") dirs=()

    read -r -a words <<<"${cmd}"
    for word in "${words[@]}"; do
        [[ "${word}" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]] && continue
        word="${word#[\"\']}"
        word="${word%[\"\']}"
        [[ -n "${word}" ]] && candidates+=("${word}")
        break
    done

    for word in "${candidates[@]}"; do
        bin="$(command -v -- "${word}" 2>/dev/null || true)"
        [[ "${bin}" == */* ]] || continue
        dir="$(dirname -- "${bin}")"
        [[ "${dir}" == /* ]] || dir="$(readlink -f -- "${dir}" 2>/dev/null || true)"
        [[ -n "${dir}" ]] && dirs+=("${dir}")
        real="$(readlink -f -- "${bin}" 2>/dev/null || true)"
        [[ -n "${real}" ]] && dirs+=("$(dirname -- "${real}")")
    done

    for dir in "${dirs[@]}"; do
        [[ ":${prefix}:" == *":${dir}:"* ]] || prefix="${prefix:+${prefix}:}${dir}"
    done
    printf '%s' "${prefix}"
}

write_command_file() {
    local agent="${1}" cmd="${2}" path_prefix
    path_prefix="$(resolve_path_prefix "${agent}" "${cmd}")"
    [[ -n "${path_prefix}" ]] || warn "Executable for '${agent}' not found in current PATH"

    {
        printf '%s\n' '#!/usr/bin/env bash' '# Generated by agent-warmup-setup.sh; edit via --command.' 'set -o errexit -o nounset' ''
        [[ -z "${path_prefix}" ]] || printf "export PATH=%q:\"\${PATH:-}\"\n\n" "${path_prefix}"
        printf '%s\n' "${cmd}"
    } >"${COMMAND_DIR}/${agent}.sh"
    chmod 700 "${COMMAND_DIR}/${agent}.sh"
}

write_runner() {
    cat <<'EOF' >"${WARMUP_BIN}"
#!/usr/bin/env bash
set -o errexit -o nounset

export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${HOME}/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

AGENT="${1:-}"
if [[ -z "${AGENT}" || ! "${AGENT}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    echo "Usage: agent-warmup <agent>" >&2
    exit 1
fi

COMMAND_FILE="${HOME}/.config/agent-warmup/commands/${AGENT}.sh"
[[ -f "${COMMAND_FILE}" ]] || {
    echo "No warmup command configured for '${AGENT}'" >&2
    exit 1
}

if [[ -z "${AGENT_WARMUP_PROMPT:-}" ]]; then
    DEFAULT_PROMPTS=(
        "In one short sentence, explain the difference between SIGTERM and SIGKILL."
        "In one short sentence, explain when to prefer git rebase over git merge."
        "In one short sentence, explain what makes an HTTP method idempotent."
        "In one short sentence, explain the difference between a process and a thread."
        "In one short sentence, explain why TCP uses a three-way handshake."
        "In one short sentence, explain the difference between hard links and symlinks in Linux."
        "In one short sentence, explain what a zombie process is in Unix."
        "In one short sentence, explain the purpose of an index in a relational database."
    )
    AGENT_WARMUP_PROMPT="${DEFAULT_PROMPTS[RANDOM % ${#DEFAULT_PROMPTS[@]}]}"
fi
export AGENT_WARMUP_PROMPT
WARMUP_TIMEOUT="${AGENT_WARMUP_TIMEOUT:-45s}"

cd /tmp
status=0
output="$(timeout --kill-after=10s "${WARMUP_TIMEOUT}" bash "${COMMAND_FILE}" </dev/null 2>&1)" || status=$?
if [[ "${status}" -ne 0 ]]; then
    [[ -z "${output}" ]] || printf '%s\n' "${output}" >&2
    exit "${status}"
fi
EOF
    chmod 755 "${WARMUP_BIN}"
}

write_units_and_enable() {
    local agent t timer_name summary
    local -a timers=() slots=()

    cat <<'EOF' >"${SERVICE_FILE}"
# Generated by agent-warmup-setup.sh. Do not edit.
[Unit]
Description=Pre-warm 5-hour quota window for %i
StartLimitIntervalSec=10min
StartLimitBurst=2

[Service]
Type=oneshot
WorkingDirectory=/tmp
TimeoutStartSec=90s
ExecStart="%h/.local/bin/agent-warmup" %i
Restart=on-failure
RestartSec=30s
EOF

    for agent in "${!AGENT_TIMES[@]}"; do
        mapfile -t slots < <(expand_agent_times "${AGENT_TIMES[${agent}]}")
        summary="${slots[0]}"
        for t in "${slots[@]:1}"; do
            summary+=", ${t}"
        done
        timer_name="agent-warmup-${agent}.timer"
        {
            cat <<EOF
# Generated by agent-warmup-setup.sh. Do not edit.
[Unit]
Description=Pre-warm timer for ${agent} (${DAYS_SPEC} ${summary})

[Timer]
Unit=agent-warmup@${agent}.service
EOF
            for t in "${slots[@]}"; do
                printf 'OnCalendar=%s %s\n' "${DAYS_SPEC}" "${t}"
            done
            cat <<EOF
RandomizedDelaySec=${DELAY_SEC}
Persistent=false

[Install]
WantedBy=timers.target
EOF
        } >"${UNIT_DIR}/${timer_name}"
        printf 'Configured %s: %s (%s)\n' "${agent}" "${DAYS_SPEC}" "${summary}"
        timers+=("${timer_name}")
    done

    # Stop timers before daemon-reload to avoid immediate trigger on OnCalendar change (systemd#16732).
    for timer_name in "${timers[@]}"; do
        systemctl --user stop "${timer_name}" 2>/dev/null || true
    done
    systemctl --user daemon-reload
    systemctl --user enable --now "${timers[@]}"
}

install_all() {
    local agent
    mkdir -p "${BIN_DIR}" "${UNIT_DIR}" "${COMMAND_DIR}"
    chmod 700 "${COMMAND_DIR}"

    for agent in "${!AGENT_TIMES[@]}"; do
        [[ -z "${AGENT_COMMANDS[${agent}]:-}" ]] || write_command_file "${agent}" "${AGENT_COMMANDS[${agent}]}"
    done

    write_runner
    write_units_and_enable

    printf '\n%s\n' "Active warmup timers:"
    systemctl --user list-timers 'agent-warmup*' --no-pager
}

main() {
    require_command getopt
    parse_args "${@}"
    validate_requests

    require_command systemctl
    [[ "${ENABLE_LINGER}" -eq 0 ]] || require_command loginctl

    if [[ "${UNINSTALL}" -eq 1 ]]; then
        uninstall_all
        return 0
    fi
    [[ ${#REMOVE_AGENTS[@]} -eq 0 ]] || remove_agent_timers
    [[ ${#AGENT_TIMES[@]} -eq 0 ]] || install_all
    if [[ "${ENABLE_LINGER}" -eq 1 ]]; then
        loginctl enable-linger "$(id -un)" || warn "Failed to enable linger (may require sudo)."
    fi
}

main "${@}"
