#!/usr/bin/env bash
set -euo pipefail

log() {
    local timestamp
    timestamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    echo "[$timestamp] $*" | tee -a "$LOG_FILE"
}

run_logged_command() {
    local label="$1"
    shift

    local output_file
    local status
    local since
    output_file=$(mktemp)
    since=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)

    set +e
    "$@" 2>&1 | tee -a "$LOG_FILE" "$output_file"
    status=${PIPESTATUS[0]}
    # One Slack message per run with every logged agent action; never stops trading.
    python -m tools.slack_notify --label "$label" --since "$since" --status "$status" \
        --output "$output_file" 2>&1 | tee -a "$LOG_FILE"
    set -e

    if [ "$status" -ne 0 ]; then
        if grep -Eiq '(auth|oauth|token).*(expir|invalid|missing|unauthor)|401|403|unauthorized|forbidden' "$output_file"; then
            log "ERROR: $label failed because Moomoo authentication appears invalid or expired. Run: python -m tools.moomoo_auth --status"
        else
            log "ERROR: $label failed with exit status $status. Review $LOG_FILE for details."
        fi
        rm -f "$output_file"
        return "$status"
    fi

    rm -f "$output_file"
}

run_session() {
    local label="$1"
    log "Starting $label session..."
    run_logged_command "$label session" python -m tools.run_session --broker moomoo --no-dry-run
    log "$label session complete."
}

run_monitor() {
    local slot
    slot=$(printf "%02d:%02d" "$1" "$2")
    log "Starting live monitor check at ${slot} ET..."
    run_logged_command "monitor check at ${slot} ET" python -m tools.run_session --broker moomoo --no-dry-run
    log "Live monitor check at ${slot} ET complete."
}

run_research() {
    log "Starting research dry-run mark..."
    # A dry-run Moomoo session: it marks the book and places nothing.
    run_logged_command "research dry-run mark" python -m tools.run_session --broker moomoo
    log "Research dry-run mark complete."
}

wait_until_et() {
    local target_hour=$1
    local target_min=$2
    local now_et
    local target
    target=$(printf "%02d%02d" "$target_hour" "$target_min")

    while true; do
        now_et=$(TZ=America/New_York date +%H%M)
        if ((10#$now_et >= 10#$target)); then
            break
        fi
        sleep 30
    done
}

# Decide which events remain from the script's start time. If an earlier event runs
# long, later events that were pending at startup still run instead of being skipped.
should_run() {
    local target_hour=$1
    local target_min=$2
    local target
    target=$(printf "%02d%02d" "$target_hour" "$target_min")
    ((10#$schedule_start_et <= 10#$target))
}

run_schedule() {
    local hour minute slot
    # One foreground run per quarter-hour slot; named sessions replace the monitor.
    # Keep the existing 05:00 start, with the last check at 19:45 ET.
    for ((hour=5; hour<=19; hour++)); do
        for minute in 0 15 30 45; do
            if should_run "$hour" "$minute"; then
                slot=$(printf "%02d:%02d" "$hour" "$minute")
                log "Next local run: ${slot} ET (15-minute cadence)."
                wait_until_et "$hour" "$minute"
                case "$slot" in
                    08:45) run_session "pre-market-08:45" ;;
                    10:00) run_session "rebalance-10:00" ;;
                    16:15) run_session "close-16:15" ;;
                    16:30) run_research ;;
                    *) run_monitor "$hour" "$minute" ;;
                esac
            fi
        done
    done
    log "Today's local schedule complete."
}

# Sourcing exposes only functions, allowing offline schedule tests without credentials.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    cd "/Users/kaikeat/Desktop/moomoo agent"
    source .venv/bin/activate
    export $(grep -v '^#' .env | xargs)
    LOG_FILE="logs/local_sessions.log"
    touch "$LOG_FILE"
    schedule_start_et=$(TZ=America/New_York date +%H%M)
    run_schedule
fi
