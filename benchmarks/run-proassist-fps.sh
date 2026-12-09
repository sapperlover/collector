#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
source "${COLLECTOR_CONFIG:-$root/docs/collector.local.sh}"
score_only=false
if [[ ${1:-} == --score-only ]]; then
    score_only=true
    shift
fi
output=${1:-"$EVENTS_DIR/proassist-fps-sweep"}
eval_cli="$VENV/bin/esp32-eval"
fps_levels=(0.5 1 2 4 8)
health_url="http://127.0.0.1:$PROASSIST_TUNNEL_PORT/health"
cases=(
    --dataset proassist --split test --subset holoassist
    --manifest "$PROASSIST_MANIFEST" --proassist-source-manifest "$HOLOASSIST_MANIFEST"
    --case-list "$root/benchmarks/proassist-holoassist-small-test.txt"
)

mkdir -p "$output"
exec 9>"$output/.run.lock"
flock -n 9 || { echo "An FPS sweep is already running in this directory." >&2; exit 1; }

health() {
    curl -fsS --max-time 3 "$health_url" 2>/dev/null
}

ready() {
    jq -e '.ready and (.connected | not) and .mode == "full"
      and .settings.fps == 8 and .settings.context_tokens == 4096
      and .settings.not_talk_threshold == 0.3 and .settings.max_new_tokens == 100
      and .settings.initial_prompt == ""' >/dev/null
}

ssh_pid=
cleanup() {
    if [[ -n $ssh_pid ]]; then
        kill "$ssh_pid" 2>/dev/null || true
        wait "$ssh_pid" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

start_adapter() {
    local current_health launch deadline
    if current_health=$(health); then
        if ! ready <<< "$current_health"; then
            echo "The existing ProAssist endpoint is busy or uses different model settings." >&2
            exit 1
        fi
        return
    fi
    printf -v launch 'source %q && export PYTHONPATH=%q${PYTHONPATH:+:$PYTHONPATH} && exec env OMP_NUM_THREADS=2 %q -m esp32_collector.proassist_adapter --repo %q --model %q --port %q --fps 8 --context-tokens 4096 --not-talk-threshold 0.3' \
        "$PROASSIST_ENV" "$PROASSIST_PYTHONPATH" "$PROASSIST_PYTHON" "$PROASSIST_REPO" "$PROASSIST_MODEL" "$PROASSIST_PORT"
    ssh -tt -o BatchMode=yes -o ConnectTimeout=10 -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -p "$SSH_PORT" \
        -L "$PROASSIST_FORWARD" "$SSH_TARGET" "$launch" </dev/null >"$output/server.log" 2>&1 &
    ssh_pid=$!
    deadline=$((SECONDS + 180))
    until health | ready; do
        if ! kill -0 "$ssh_pid" 2>/dev/null || (( SECONDS >= deadline )); then
            echo "ProAssist did not become ready. See server.log." >&2
            exit 1
        fi
        sleep 2
    done
}

if ! $score_only; then
    start_adapter
    health >"$output/adapter-health.json"
    for fps in "${fps_levels[@]}"; do
        condition="$output/fps-$fps"
        mkdir -p "$condition"
        echo "Starting FPS $fps"
        "$eval_cli" run "${cases[@]}" --pipeline proassist --publish-url "$PROASSIST_PUBLISH_URL" \
            --resume --replay-fps "$fps" --max-video-side 384 --jpeg-quality 60 \
            --output "$condition/records.jsonl" >"$condition/run.log" 2>&1 || {
                echo "FPS $fps replay failed. See the condition run.log." >&2
                exit 1
            }
        "$eval_cli" score "$condition/records.jsonl" --quick --output "$condition/quick-report.json"
        jq -e '.case_status == {completed: 2} and .quality[0].targets == 129
               and .transport[0].cases_with_adapter_counts == 2' "$condition/quick-report.json" >/dev/null || {
            echo "FPS $fps is incomplete. Resume the sweep using the same output directory." >&2
            exit 1
        }
        echo "Completed FPS $fps"
    done

    cleanup
    ssh_pid=
fi

score_options=()
if [[ -n ${STS_MODEL:-} ]]; then
    score_options=(--sts-model "$STS_MODEL")
fi
reports=()
for fps in "${fps_levels[@]}"; do
    condition="$output/fps-$fps"
    report="$condition/quick-report.json"
    if [[ -n ${SCORE_PYTHON:-} ]]; then
        report="$condition/report.json"
        PYTHONPATH="$root/src${PYTHONPATH:+:$PYTHONPATH}" "$SCORE_PYTHON" -m esp32_collector.evaluation score \
            "$condition/records.jsonl" --proassist-repo "$PROASSIST_REFERENCE_REPO" \
            "${score_options[@]}" --output "$report"
    fi
    reports+=("$report")
done
jq -s 'map(. as $row | $row.transport[0] as $t |
    ([$row.telemetry[] | select(.stage == "message" and .name == "capture_to_return_ms")][0]) as $latency |
    $row.proassist_source.pooled[0] as $semantic | {
    cases: $row.case_status.completed,
    upload_fps: $t.upload_fps,
    processed_fps: ($t.adapter_processed_fps // 0),
    frames_sent: $t.frames_sent,
    frames_processed: ($t.adapter_frames_processed // 0),
    frames_dropped: $t.adapter_frames_dropped,
    frames_invalid: $t.adapter_frames_invalid,
    upload_mbps: ($t.media_packet_bps / 1000000),
    message_latency_p95_ms: $latency.p95,
    message_latency_samples: ($latency.samples // 0),
    reference_coverage: $row.quality[0].coverage,
    token_f1: $row.quality[0].token_f1,
    semantic_f1: $semantic.F1,
    semantic_precision: $semantic.precision,
    semantic_recall: $semantic.recall,
    semantic_time_diff_s: $semantic.time_diff
}) | to_entries | map(.value + {target_fps: [0.5, 1, 2, 4, 8][.key]})' "${reports[@]}" >"$output/summary.json"
cat "$output/summary.json"
