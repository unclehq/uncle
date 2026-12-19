#!/usr/bin/env bash
# All stages default to thinking/reasoning off for speed across runners.
#
# The self-hosted runner follows the same rule (scripts/lib/self_hosted_http.py, thinking_off_stage).
#
#   WORKFLOW_THINKING=on             restores thinking for every stage
#   WORKFLOW_THINKING_OFF_EXTRA      extra space-separated stage globs to switch off
#
# How it is switched off, per runner:
#   claude  MAX_THINKING_TOKENS=0 in the stage's environment.
#   codex   model_reasoning_effort=none, only if the model accepts it (many do not: gpt-6-astra
#           rejects `none` and `minimal` and starts at `low`).
#   kimi    KIMI_MODEL_THINKING_EFFORT=off (the shim's translation of effort `none`).
# Codex and Kimi are probed once per run and model with a one-word request; a runner that
# rejects the value keeps its configured effort, so this can never fail a stage.
#
# Sourcing this file defines functions and nothing else.

# uncle_stage_thinking_off <stage>: succeed when the stage should run without thinking.
uncle_stage_thinking_off() {
    local stage="$1"
    [[ "${WORKFLOW_THINKING:-auto}" != on ]] || return 1
    [[ -n "$stage" ]]
}

# uncle_runner_accepts_no_thinking <runner> <model>: succeed when Codex or Kimi takes the
# no-thinking setting for this model. Cached for the run; a failed probe says "no".
uncle_runner_accepts_no_thinking() {
    local runner="$1" model="$2" dir="${STATE_DIR:-.uncle/workflow}/effort-none" key scratch out verdict=no
    key="$runner-$(printf '%s' "${model:-default}" | tr -c 'A-Za-z0-9._-' '_')"
    if [[ ! -s "$dir/$key" ]]; then
        mkdir -p "$dir"
        scratch="$(mktemp -d)"
        case "$runner" in
            codex)
                out="$(cd "$scratch" && "${WORKFLOW_CODEX_CMD:-codex}" exec --skip-git-repo-check \
                    ${model:+-m "$model"} -c model_reasoning_effort=none --json \
                    'Reply with the single word ok' </dev/null 2>&1)" || true
                if grep -q 'turn.completed' <<<"$out" && ! grep -q 'turn.failed' <<<"$out"; then verdict=yes; fi
                ;;
            kimi)
                model="${model#kimi:}"; [[ "$model" != kimi ]] || model=""
                out="$(cd "$scratch" && KIMI_MODEL_THINKING_EFFORT=off "${WORKFLOW_KIMI_CMD:-kimi}" \
                    -p 'Reply with the single word ok' ${model:+-m "$model"} --output-format stream-json \
                    </dev/null 2>&1)" || true
                if grep -q '"role":"assistant"' <<<"$out" && ! grep -qi 'error' <<<"$out"; then verdict=yes; fi
                ;;
        esac
        rm -rf "$scratch"
        # Parallel workers may probe at once; each writes the same answer atomically.
        printf '%s\n' "$verdict" > "$dir/$key.$$" && mv -f "$dir/$key.$$" "$dir/$key"
    fi
    [[ "$(cat "$dir/$key")" == yes ]]
}
