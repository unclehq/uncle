. "$(cd "${BASH_SOURCE[0]%/*}" && pwd)/strings.sh"

# Never let an API key reach a stage. The claude CLI prefers ANTHROPIC_API_KEY
# over the operator's OAuth/subscription login when both exist, which silently
# moves every stage onto pay-per-token billing. Every driver and the launcher
# source this file before spawning anything, so dropping the variable here
# means each runner, reviewer, supervisor and helper inherits an environment
# that can only authenticate through the login. The launcher alone hands the
# TUI a copy (UNCLE_MODEL_REFRESH_KEY) for the model-list refresh; a stray one
# is dropped here so a driver never inherits it.
unset ANTHROPIC_API_KEY UNCLE_MODEL_REFRESH_KEY
# Bearer credentials override the login the same way, and a stale one makes every
# stage fail with "401 Invalid bearer token". The launcher keeps ANTHROPIC_AUTH_TOKEN
# aside (UNCLE_MODEL_REFRESH_AUTH_TOKEN) for the TUI's model-list refresh only.
unset ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN UNCLE_MODEL_REFRESH_AUTH_TOKEN
# Per-stage settings, read from the project's .uncle/config at the moment a
# stage starts.
#
# The launcher used to resolve the whole config into environment variables once,
# when it spawned the driver. That made every setting a snapshot: a run stops at
# four human gates, which is exactly when an operator looks at what a stage
# produced and decides the next one should run somewhere else — and that edit
# reached nothing, because the driver was still holding the values it was
# started with.
#
# So the file is the authority and it is re-read per stage. A WORKFLOW_* value
# in the environment still wins, for a driver invoked directly with an explicit
# override, but nothing derives one from the file behind the operator's back.
#
# Format (see .uncle/config.example):
#   <stage>.runner | <stage>.effort | <stage>.model | <stage>.network VALUE
#
# The older global keys (runner / model / effort / reviewer, and a bare
# "<stage> <model>" line) are still honored as the fallback for a stage the
# file does not configure, so a config written before the per-stage format
# keeps working until it is next saved.

UNCLE_REVIEWER_STAGES=" adversarial-review test-review manual-checklist final-audit "
# Applied to any stage the operator has not configured, ahead of the
# installed-agent scan below. Mirrors uncle_tui.py's DEFAULT_RUNNER so the
# screen's idea of what a stage will run matches what the driver actually runs.
UNCLE_DEFAULT_RUNNER="claude"
UNCLE_DEFAULT_EFFORT="low"

# Hosted mode (UNCLE_HOSTED exactly 1, mirrors scripts/lib/hosted.py): the model is self-hosted
# unless config names a runner, and publish takes its hosted default only when unset or empty; the preview is served for the host.
uncle_is_hosted() { [[ "${UNCLE_HOSTED:-}" == 1 ]]; }
if uncle_is_hosted; then
    UNCLE_DEFAULT_RUNNER="self-hosted"
    [[ -n "${UNCLE_PUBLISH_MODE:-}" ]] || export UNCLE_PUBLISH_MODE=handoff
fi

uncle_config_file() {
    printf '%s' "${UNCLE_CONFIG:-${PROJECT_ROOT:-$PWD}/.uncle/config}"
}

# Print the value of one key, or nothing. Comments and blank lines are ignored;
# a repeated key takes its first value, which is what the writers produce.
uncle_config_get() {
    local key="$1" file line rest
    file="$(uncle_config_file)"
    [[ -s "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%%#*}"
        line="${line//$'\r'/}"
        line="${line//$'\t'/ }"
        while [[ "$line" == " "* ]]; do line="${line# }"; done
        [[ -n "$line" ]] || continue
        if [[ "${line%% *}" == "$key" && "$line" == *" "* ]]; then
            rest="${line#* }"
            while [[ "$rest" == " "* ]]; do rest="${rest# }"; done
            while [[ "$rest" == *" " ]]; do rest="${rest% }"; done
            while [[ "$rest" == *"  "* ]]; do rest="${rest//  / }"; done
            [[ -n "$rest" ]] || return 0
            printf '%s' "$rest"
            return 0
        fi
    done < "$file"
    return 0
}

# The preview is deliberately not a Configure row: it is an implementation
# shortcut, not an independently approved stage.  It therefore inherits the
# first configured model stage, including that stage's runner.  Looking up the
# model alone is unsafe: `local/foo` belongs to OpenCode, not to another runner.
uncle_first_configured_model_stage() {
    local file line key value
    file="$(uncle_config_file)"
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%%#*}"
        line="${line//$'\r'/}"
        line="${line//$'\t'/ }"
        while [[ "$line" == " "* ]]; do line="${line# }"; done
        [[ "${line%% *}" == *.model && "$line" == *" "* ]] || continue
        key="${line%% *}"
        value="${line#* }"
        while [[ "$value" == " "* ]]; do value="${value# }"; done
        [[ -n "$value" ]] || continue
        # Supervision is a separate diagnostic conversation, not a workflow
        # stage whose runner/model may build a preview.  It conventionally
        # appears first in config, so including it made a supervisor choice
        # silently select preview-build's model.
        [[ "$key" == "supervision.model" ]] && continue
        printf '%s' "${key%.model}"
        return 0
    done < "$file"
}

# The config stage whose runner, model and effort the classifier uses (see uncle_config_stage): its own classify-change.* when
# any is set; otherwise the supervisor's (supervision.*) when the supervisor's runner is installed; otherwise the stage that
# planned the build, named by the driver in UNCLE_CLASSIFY_FALLBACK_STAGE.
uncle_classify_config_stage() {
    local supervisor installed
    if [[ -n "$(uncle_config_get classify-change.runner)$(uncle_config_get classify-change.model)$(uncle_config_get classify-change.effort)" ]]; then
        printf 'classify-change'
        return 0
    fi
    supervisor="$(uncle_config_get supervision.runner)"
    supervisor="${supervisor:-claude}"
    # Captured, not piped into `grep -q`: under pipefail grep's early exit kills the writer with SIGPIPE and the test flips.
    installed="$(uncle_installed_runners)"
    if [[ $'\n'"$installed"$'\n' == *$'\n'"$supervisor"$'\n'* ]]; then
        printf 'supervision'
        return 0
    fi
    printf '%s' "${UNCLE_CLASSIFY_FALLBACK_STAGE:-project-plan}"
}

# The config stage the requirements pair (requirements, requirements-investigate) runs under: its own requirements.* when any of
# runner, model or effort is set, otherwise project-plan, so a user who never touches the row still configures the coupled
# early-planning pair once. The three keys move together so a runner and a model from different rows are never mixed.
uncle_requirements_config_stage() {
    if [[ -n "$(uncle_config_get requirements.runner)$(uncle_config_get requirements.model)$(uncle_config_get requirements.effort)" ]]; then
        printf 'requirements'
    else
        printf 'project-plan'
    fi
}

# Base and delta are executions of the configured checklist stage.
uncle_config_stage() {
    case "$1" in
        # The adversarial panel's historical names are
        # `adversarial-review-worker-<lens>`. Here `review` belongs to the
        # parent stage, rather than marking a `*-review-worker-*` suffix.
        # Handle it before the generic form, which would otherwise reduce the
        # parent to the nonexistent `adversarial` config row.
        adversarial-review-worker-*) printf 'adversarial-review' ;;
        # Likewise, `test-review-worker-<lens>` has `review` in the parent
        # name, not as a separator before `worker`.
        test-review-worker-*) printf 'test-review' ;;
        *-review-worker-*) printf '%s' "${1%%-review-worker-*}" ;;
        preview-build|preview-build-part-*)
            local first_model_stage
            first_model_stage="$(uncle_first_configured_model_stage)"
            [[ -n "$first_model_stage" ]] && printf '%s' "$first_model_stage" || printf '%s' "$1"
            ;;
        # The classifier is a small judgment call: it runs where the supervisor runs unless classify-change.* is configured,
        # and falls back to the stage that planned the build when the supervisor's runner is not installed (so a Codex-only,
        # Kimi-only or self-hosted setup classifies too).
        classify-change) uncle_classify_config_stage ;;
        plan-executability) printf 'adversarial-review' ;;
        plan-recovery) printf 'updated-plan' ;;
        manual-checklist-base|manual-checklist-delta) printf 'manual-checklist' ;;
        # The investigation and its format-only conversion pass are two
        # calls of one stage; the second reuses the parent's own name (it
        # writes the canonical artifact), so only the first needs a mapping
        # here.
        test-review-investigate) printf 'test-review' ;;
        updated-plan-investigate|plan-check-repair-updated-plan) printf 'updated-plan' ;;
        adversarial-review-investigate) printf 'adversarial-review' ;;
        manual-checklist-investigate) printf 'manual-checklist' ;;
        final-audit-investigate) printf 'final-audit' ;;
        project-plan-investigate|project-plan-section-*|project-plan-stage-duties|plan-check-repair-project-plan) printf 'project-plan' ;;
        change-plan-stage-duties) printf 'change-plan' ;;
        requirements|requirements-investigate) uncle_requirements_config_stage ;;
        preflight-investigate) printf 'preflight' ;;
        implementation-investigate|module-interfaces) printf 'implementation' ;;
        repair-investigate) printf 'repair' ;;
        # A driver-owned worker inherits the parent stage's runner, model,
        # effort, billing, and network policy for every supported runner.
        *-worker-*) printf '%s' "${1%%-worker-*}" ;;
        implementation-step-*|implementation-report) printf 'implementation' ;;
        *) printf '%s' "$1" ;;
    esac
}

# <stage>.<key> from the config. A repair pass has its own key so it can run
# on a stronger model than bulk implementation; unset, it inherits
# implementation's setting, which is what it always used.
uncle_stage_key() {
    local stage="$1" key="$2" v
    v="$(uncle_config_get "$stage.$key")"
    if [[ -z "$v" && "$stage" == repair ]]; then
        v="$(uncle_config_get "implementation.$key")"
    fi
    printf '%s' "$v"
}

uncle_stage_side() {
    # Preview inherits a configured stage's runner/model, but it is always an
    # implementation write stage. If the inherited model comes from a review
    # stage (for example adversarial-review's self-hosted model), resolving its
    # side after the alias launches reviewer-self-hosted without --max-turns.
    # OpenCode then rejects it before it sees the prompt. Keep the inherited
    # runner/model pairing while preserving preview's agent protocol.
    [[ "$1" == "preview-build" || "$1" == preview-build-part-* ]] && { printf '%s' agent; return 0; }
    [[ "$1" == *-review-worker-* ]] && { printf '%s' reviewer; return 0; }
    local stage
    stage="$(uncle_config_stage "$1")"
    case "$UNCLE_REVIEWER_STAGES" in
        *" $stage "*) printf 'reviewer' ;;
        *)        printf 'agent' ;;
    esac
}

# Rejects a runner value dispatch cannot run (the removed cline, a typo, or an
# empty value). Two messages (removal text only for cline); never falls back to another
# runner. Python twins hold the same text (uncle_tui.py, supervisor_runner.py).
uncle_unsupported_runner() {
    local r
    r="$(printf '%s' "${1-}" | LC_ALL=C tr -d '\000-\037\177')"
    r="${r:0:64}"
    printf "uncle: runner '%s' is not supported (Cline support was removed). Set it to claude, codex, kimi or self-hosted with 'uncle' -> Configure.\n" "$r" >&2
    return 1
}

# Start-of-run check of every saved runner key (global `runner`, any
# `<stage>.runner`: primary, reviewer, checklist and `supervision.runner`). Rejects the removed
# cline runner or any unknown value before any stage or agent starts.
uncle_validate_config_runners() {
    local file line key value rc=0
    file="$(uncle_config_file)"
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%%#*}"
        line="${line//$'\r'/}"
        line="${line//$'\t'/ }"
        while [[ "$line" == " "* ]]; do line="${line# }"; done
        key="${line%% *}"
        [[ "$key" == runner || "$key" == *.runner ]] || continue
        [[ "$line" == *" "* ]] || continue
        value="${line#* }"
        while [[ "$value" == " "* ]]; do value="${value# }"; done
        value="${value%% *}"
        case "$(printf '%s' "$value" | tr '[:upper:]' '[:lower:]')" in
            ""|claude|codex|kimi|self-hosted|opencode|aider|aws-bedrock|anthropic-api) ;;
            *) uncle_unsupported_runner "$value" || rc=1 ;;
        esac
    done < "$file"
    return "$rc"
}

# The CLI that runs one stage. The sides are not interchangeable: an agent
# stage writes code, a reviewer stage must stay read-only, and codex has no
# agent shim.
uncle_runner_cmd() {
    local runner="$1" side="$2" root="${ROOT:-.}"
    if [[ "$side" == "reviewer" ]]; then
        case "$runner" in
        aider|opencode|self-hosted) printf '%s' "$root/scripts/$side-self-hosted.sh" ;;
            kimi)   printf '%s' "$root/scripts/reviewer-kimi.sh" ;;
            codex)  printf 'codex' ;;
            claude) printf '%s' "$root/scripts/reviewer-claude.sh" ;;
            *)      uncle_unsupported_runner "$runner"; return 1 ;;
        esac
        return 0
    fi
    case "$runner" in
        aider|opencode|self-hosted) printf '%s' "$root/scripts/$side-self-hosted.sh" ;;
        claude) printf 'claude' ;;
        kimi)   printf '%s' "$root/scripts/agent-kimi.sh" ;;
        codex)  printf '%s' "$root/scripts/agent-codex.sh" ;;
        *)      uncle_unsupported_runner "$runner"; return 1 ;;
    esac
}

# Only executable regular PATH files count; never execute a discovery probe.
uncle_installed_runners() {
    local binary runner rest dir found
    for binary in claude codex kimi opencode; do
        rest="${PATH-}:"
        found=false
        while [[ "$rest" == *:* ]]; do
            dir="${rest%%:*}"; rest="${rest#*:}"
            dir="${dir:-.}"
            if [[ -d "$dir" && ( ! -r "$dir" || ! -x "$dir" ) ]]; then
                printf 'uncle: cannot search PATH directory: %s\n' "$dir" >&2
                continue
            fi
            if [[ -f "$dir/$binary" ]]; then
                if [[ -x "$dir/$binary" ]]; then found=true; break; fi
                printf 'uncle: not executable: %s\n' "$dir/$binary" >&2
            fi
        done
        if [[ "$found" == true ]]; then
            runner="$binary"
            [[ "$binary" != opencode ]] || runner=self-hosted
            printf '%s\n' "$runner"
        fi
    done
}

uncle_no_runner() {
    echo 'uncle: no agents installed. Install claude, codex, kimi, or opencode and add its executable to PATH.' >&2
    return 1
}

# Dynamically scoped in each driver invocation, so command/model share a runner.
# Explicit commands bypass discovery, including when no binaries are installed.
uncle_resolve_stage_runner() {
    local stage="$1" side="$2" var global
    local _k; uncle_upper_to _k "$stage" "-."
    var="WORKFLOW_${side}_CMD_$_k"
    global="WORKFLOW_${side}_CMD"
    UNCLE_RESOLVED_RUNNER=""
    if [[ -n "${!var:-}" || -n "${!global:-}" ]]; then
        stage="$(uncle_config_stage "$stage")"
        UNCLE_RESOLVED_RUNNER="$(uncle_stage_key "$stage" runner)"
        [[ -n "$UNCLE_RESOLVED_RUNNER" ]] || UNCLE_RESOLVED_RUNNER="$(uncle_config_get runner)"
        case "$(printf '%s' "$UNCLE_RESOLVED_RUNNER" | tr '[:upper:]' '[:lower:]')" in opencode|aider|aws-bedrock|anthropic-api) UNCLE_RESOLVED_RUNNER=self-hosted ;; esac
        return 0
    fi
    UNCLE_RESOLVED_RUNNER="$(uncle_stage_runner "$stage")"
    [[ -n "$UNCLE_RESOLVED_RUNNER" ]] || uncle_no_runner
}

# The runner exactly as configured (lowercased), before shell normalization.
uncle_raw_stage_runner() {
    local stage v
    stage="$(uncle_config_stage "$1")"
    v="$(uncle_stage_key "$stage" runner)"
    [[ -n "$v" ]] || v="$(uncle_config_get runner)"
    printf '%s' "$v" | tr '[:upper:]' '[:lower:]'
}

uncle_stage_runner() {
    local stage v
    stage="$(uncle_config_stage "$1")"
    v="$(uncle_stage_key "$stage" runner)"
    [[ -n "$v" ]] || v="$(uncle_config_get runner)"
    case "$(printf '%s' "$v" | tr '[:upper:]' '[:lower:]')" in opencode|aider|aws-bedrock|anthropic-api) v=self-hosted ;; esac
    if [[ -z "$v" ]]; then
        v="$UNCLE_DEFAULT_RUNNER"
    fi
    if [[ -z "$v" ]]; then
        v="$(uncle_installed_runners)"
        v="${v%%$'\n'*}"
    fi
    printf '%s' "$v"
}

uncle_stage_effort() {
    local stage v runner
    stage="$(uncle_config_stage "$1")"
    case "$stage" in implementation-step-*|implementation-report) stage=implementation ;; esac
    v="$(uncle_stage_key "$stage" effort)"
    [[ -n "$v" ]] || v="$(uncle_config_get effort)"
    if [[ -z "$v" ]]; then
        runner="$(uncle_stage_runner "$stage")"
        [[ "$runner" == self-hosted ]] && v=none || v="$UNCLE_DEFAULT_EFFORT"
    fi
    printf '%s' "$v"
}

# A configured model is always an operator choice and must reach the runner.
# An empty value deliberately lets that runner use its own default.  In
# particular, Codex accepts `-m` and the Configure screen persists Codex model
# ids, so discarding them here made preview-build fall through to Claude's
# `haiku` alias when it inherited a Codex stage.
uncle_stage_model() {
    local stage v runner
    stage="$(uncle_config_stage "$1")"
    runner="${2-$(uncle_stage_runner "$stage")}"
    if [[ "$runner" == "self-hosted" && "$(uncle_raw_stage_runner "$stage")" == "aws-bedrock" ]]; then
        v="${UNCLE_AWS_BEDROCK_MODEL:-$(uncle_stage_key "$stage" model)}"
        [[ -n "$v" ]] || v="$(uncle_config_get aws-bedrock.model)"
        printf '%s' "$v"
        return 0
    fi
    if [[ "$runner" == "self-hosted" && "$(uncle_raw_stage_runner "$stage")" == "anthropic-api" ]]; then
        v="${UNCLE_ANTHROPIC_API_MODEL:-$(uncle_stage_key "$stage" model)}"
        [[ -n "$v" ]] || v="$(uncle_config_get anthropic-api.model)"
        printf '%s' "$v"
        return 0
    fi
    if [[ "$runner" == "self-hosted" ]]; then
        v="${UNCLE_SELF_HOSTED_MODEL:-$(uncle_stage_key "$stage" model)}"
        [[ -n "$v" ]] || v="$(uncle_config_get self-hosted.model)"
        if [[ -z "$v" ]] && uncle_is_hosted; then  # standard names last: SEREN_MODEL, then UNCLE_MODEL; blank is unset
            v="$(printf '%s' "${SEREN_MODEL:-}" | tr -d '[:space:]')"
            [[ -n "$v" ]] || v="$(printf '%s' "${UNCLE_MODEL:-}" | tr -d '[:space:]')"
        fi
        printf '%s' "$v"
        return 0
    fi
    if [[ "$runner" == "claude" ]]; then
        # A claude stage ran on the CLI's default tier with no way to choose
        # one, even though the config header documents `<stage>.model` and both
        # claude paths -- the bare CLI for an agent, reviewer-claude.sh for a
        # reviewer -- already take --model. Empty stays empty, so a stage that
        # names no model keeps the default it has always had.
        uncle_stage_key "$stage" model
        return 0
    fi
    if [[ "$runner" == "kimi" ]]; then
        # Kimi's shell accepts the dispatch token `kimi`; the selected raw
        # provider id travels separately so it is not mistaken for a runner
        # command or silently discarded by the adapter.
        v="$(uncle_stage_key "$stage" model)"
        [[ -n "$v" ]] || v="$(uncle_config_get "$stage")"
        [[ -n "$v" ]] || v="$(uncle_config_get model)"
        [[ -n "$v" ]] && export WORKFLOW_KIMI_MODEL="$v"
        printf 'kimi'
        return 0
    fi
    if [[ "$runner" == "codex" ]]; then
        v="$(uncle_stage_key "$stage" model)"
        [[ -n "$v" ]] || v="$(uncle_config_get "$stage")"
        [[ -n "$v" ]] || v="$(uncle_config_get model)"
        printf '%s' "$v"
        return 0
    fi
    return 0
}

uncle_stage_cmd() {
    local stage="$1" side runner
    side="$(uncle_stage_side "$stage")"
    runner="${2-$(uncle_stage_runner "$stage")}"
    [[ -n "$runner" ]] || { uncle_no_runner; return 1; }
    uncle_runner_cmd "$runner" "$side"
}

# True when the project has a config file at all. Without one there is nothing
# to re-read; runner selection still uses PATH discovery.
uncle_has_config() {
    [[ -s "$(uncle_config_file)" ]]
}

# Explicit per-stage environment settings override config and defaults.
uncle_effective_stage_effort() {
    local stage="$1" var value
    local _k; uncle_upper_to _k "$stage" "-."
    var="WORKFLOW_EFFORT_$_k"
    value="${!var:-}"
    if [[ -z "$value" && "$stage" == implementation-step-* ]]; then
        value="${WORKFLOW_EFFORT_IMPLEMENTATION:-}"
    fi
    [[ -n "$value" ]] || value="$(uncle_stage_effort "$stage")"
    printf '%s' "$value"
}

# Whether a stage's sandbox may reach the network. Default false.
#
# codex's workspace-write sandbox denies network access unless its config says
# otherwise, and that denial includes binding a loopback port. A checklist
# stage that has to serve the site it is verifying cannot start that server, so
# every row depending on the running page records BLOCKED -- and records it
# again on every repair, because no amount of retrying grants a socket. That is
# a prerequisite, not a failure, so it is a setting rather than a retry.
#
# It stays opt-in per stage because the boundary is the product: an agent that
# writes code and can also open a socket is a different proposition from one
# that cannot, and that trade belongs to the operator, not to a default.
uncle_stage_network() {
    local stage v
    stage="$(uncle_config_stage "$1")"
    case "$stage" in implementation-step-*) stage=implementation ;; esac
    v="$(uncle_stage_key "$stage" network)"
    [[ -n "$v" ]] || v="$(uncle_config_get network)"
    local _l; uncle_lower_to _l "${v:-false}"
    case "$_l" in
        1|true|yes|on) printf 'true' ;;
        *)             printf 'false' ;;
    esac
}

# Which CLI runs one stage. An explicit variable always wins over the config
# file — a driver invoked with WORKFLOW_AGENT_CMD set means it — and the
# built-in default applies only when the project has no config at all.
stage_agent_cmd() {
    local var
    local _k; uncle_upper_to _k "$1" "-."
    var="WORKFLOW_AGENT_CMD_$_k"
    if [[ -n "${!var:-}" ]]; then
        printf '%s' "${!var}"
    elif [[ -n "${WORKFLOW_AGENT_CMD:-}" ]]; then
        printf '%s' "$WORKFLOW_AGENT_CMD"
    else
        uncle_stage_cmd "$1" "${UNCLE_RESOLVED_RUNNER-$(uncle_stage_runner "$1")}"
    fi
}

stage_reviewer_cmd() {
    local var
    var="WORKFLOW_REVIEWER_CMD_$(printf '%s' "$1" | tr '[:lower:]-.' '[:upper:]__')"
    if [[ -n "${!var:-}" ]]; then
        printf '%s' "${!var}"
    elif [[ -n "${WORKFLOW_REVIEWER_CMD:-}" ]]; then
        printf '%s' "$WORKFLOW_REVIEWER_CMD"
    else
        uncle_stage_cmd "$1" "${UNCLE_RESOLVED_RUNNER-$(uncle_stage_runner "$1")}"
    fi
}

stage_command_overridden() {
    local side="$1" stage="$2" var global
    local _k; uncle_upper_to _k "$stage" "-."
    var="WORKFLOW_${side}_CMD_$_k"
    global="WORKFLOW_${side}_CMD"
    [[ -n "${!var:-}" || -n "${!global:-}" ]]
}
