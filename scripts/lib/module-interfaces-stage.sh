#!/usr/bin/env bash
# Derive a shared, binding module-interfaces contract from an approved plan,
# before parallel implementation steps -- each written in isolation, unable
# to see each other's files -- start guessing independently at the shape of
# whatever they import from a sibling step.
#
# Shared by the new-application driver (UPDATED_PROJECT_PLAN.md) and the
# change-workflow driver (CHANGE_PLAN.md), which runs the identical
# parallel_groups/parallel_run_group fan-out against its own plan and has
# exactly the same cross-file-interface-guessing risk. The caller names
# which plan is approved; it defaults to the new-application one so
# stagegate.sh's existing call site needed no change.
#
# Needs from the caller: ROOT, STATE_DIR, LOG_DIR, hash_file (scripts/lib/sha256.sh),
# run_claude.
derive_module_interfaces() {
    local plan="${1:-.uncle/docs/UPDATED_PROJECT_PLAN.md}"
    # 1 always, 0 never, `auto` only for a plan with a vertical module (a step owning source and its own tests): those workers each
    # write against the others' exports and cannot read them, and run 28 lost a repair to `useReducer(reduce, undefined, initialState)`
    # against an `initialState` that is a value. A plan with no module step keeps the cheaper path.
    case "${WORKFLOW_MODULE_INTERFACES:-1}" in
        1) ;;
        auto)
            if declare -f tests_enabled > /dev/null 2>&1 && tests_enabled; then
                :
            elif declare -f parallel_implement_enabled > /dev/null 2>&1 && ! parallel_implement_enabled; then
                return 1
            else
                [[ "$(python3 -B "$ROOT/scripts/lib/step_groups.py" has-module "$plan" 2> /dev/null)" == 1 ]] || return 1
            fi
            ;;
        *) return 1 ;;
    esac
    local canonical="$STATE_DIR/documents/MODULE_INTERFACES.json"
    local hash_file_path="$STATE_DIR/module-interfaces-plan.sha256" plan_hash
    [[ -s "$plan" ]] || return 1
    plan_hash="$(hash_file "$plan")"
    if [[ -s "$canonical" && -s "$hash_file_path" && "$(cat "$hash_file_path")" == "$plan_hash" ]] \
            && python3 -B "$ROOT/scripts/lib/module_interfaces.py" --validate-json "$canonical" >/dev/null 2>&1; then
        return 0
    fi
    local directory="$STATE_DIR/module-interfaces" prompt canonical_abs
    rm -rf "$directory"; mkdir -p "$directory" "$(dirname "$canonical")"
    canonical_abs="$(cd "$(dirname "$canonical")" && pwd)/$(basename "$canonical")"
    prompt="$directory/prompt.md"
    sed "s#{{CANONICAL_PATH}}#$canonical_abs#" "$ROOT/prompts/module-interfaces.md" > "$prompt"
    cat "$plan" >> "$prompt"
    rm -f "$canonical"
    # A subshell: run_claude exits the whole process on a failure it judges
    # unrecoverable (a crashed agent, turns exhausted after its own retry).
    # This stage is explicitly optional and must never take the run down
    # with it -- only the validity check below decides whether it worked.
    ( UNCLE_WORKER_PACKET_PATH="$canonical" run_claude "$prompt" module-interfaces ) \
        > "$LOG_DIR/module-interfaces.log" 2>&1 || true
    if [[ ! -s "$canonical" ]]; then
        python3 -B "$ROOT/scripts/lib/structured_output.py" recover "$LOG_DIR/module-interfaces.jsonl" "$canonical" 2>/dev/null || true
    fi
    if [[ ! -s "$canonical" ]] \
            || ! python3 -B "$ROOT/scripts/lib/module_interfaces.py" --validate-json "$canonical" 2>"$directory/error.txt"; then
        echo "Module interfaces could not be derived; parallel steps will run without a shared contract. See $LOG_DIR/module-interfaces.log." >&2
        rm -f "$canonical" "$hash_file_path"
        return 1
    fi
    printf '%s' "$plan_hash" > "$hash_file_path"
    echo "Module interfaces derived: parallel steps share one exact contract for cross-file exports."
    return 0
}

# module_interfaces_stage <plan_doc> -- the shared MODULE_INTERFACES state body
# for both drivers' main loops. Runs once, right after the approved plan is
# in hand and before IMPLEMENT begins, so a dedicated, resumable, triage-
# visible state exists for what used to be a side-effect buried inside
# run_stepwise_implementation's serial path and parallel_implement_run_groups.
#
# Deliberately fail-open, matching derive_module_interfaces's own documented
# contract: this state unconditionally transitions to IMPLEMENT whether
# derivation succeeded, failed, or was disabled
# (WORKFLOW_MODULE_INTERFACES=0). It must never gate or block the run -- that
# was an explicit choice (a real distinct state, not a non-optional one), not
# an oversight.
#
# A dying/restarted process re-enters this state on resume (set_state only
# advances past it on return), and derive_module_interfaces's own plan-hash
# idempotency check means re-running it here costs nothing when the prior
# attempt already succeeded.
module_interfaces_stage() {
    local plan_doc="$1"
    derive_module_interfaces "$plan_doc" || true
    set_state IMPLEMENT
}
