#!/usr/bin/env bash
# E10a: run one offline or replayed evaluation and compare it with the baseline.
# No step calls a model: replay fails closed on a missing recording, and the
# retrieval models are local and loaded offline.
#
#   scripts/evaluation/behavior_gate.sh routing    # no database (Settings still needs placeholder passwords)
#   scripts/evaluation/behavior_gate.sh sql        # needs the acme demo database
#   scripts/evaluation/behavior_gate.sh retrieval  # needs agent_platform_test and HF_HOME
#   scripts/evaluation/behavior_gate.sh long_conversation  # no database
#
# Reports go to ${GATE_OUT:-gate-reports}; run from backend/.
set -euo pipefail

out="${GATE_OUT:-gate-reports}"
mkdir -p "$out"
export PYTHONPATH="${PYTHONPATH:-.}"
fixtures=tests/fixtures
gate=scripts/evaluation/check_behavior_gate.py

case "${1:-}" in
  routing)
    python scripts/evaluation/run_planner_route_evaluation.py --mode replay \
      --cassette-dir "$fixtures/evaluation_routing/cassettes_heldout_v1" \
      --cases "$fixtures/evaluation_routing/plan_rules_heldout_v1.json" \
      > "$out/planner_route.json"
    python scripts/evaluation/run_plan_rules_evaluation.py \
      --planner-results "$out/planner_route.json" > "$out/plan_rules.json"
    python "$gate" planner_route "$out/planner_route.json"
    python "$gate" plan_rules "$out/plan_rules.json"
    ;;
  sql)
    python scripts/evaluation/run_sql_result_evaluation.py --mode replay \
      --cassette-dir "$fixtures/evaluation_sql/cassettes_v2" \
      --report "$out/sql_results.json" > /dev/null
    python "$gate" sql_results "$out/sql_results.json"
    ;;
  model_route)
    # T15: the layered set (template / large results / vague) on the model-chosen route.
    python scripts/evaluation/run_sql_result_evaluation.py --mode replay \
      --strategy tools_on_demand \
      --cases "$fixtures/evaluation_sql/sql_results_layers_v1.json" \
      --cassette-dir "$fixtures/evaluation_sql/cassettes_layers_v1" \
      --report "$out/model_route.json" > /dev/null
    python "$gate" model_route "$out/model_route.json"
    ;;
  retrieval)
    # Only the policy the main chain uses (settings.rag_retrieval_policy); the
    # eight-policy comparison stays a manual experiment (about 25 minutes).
    HF_HUB_OFFLINE=1 python scripts/evaluation/run_retrieval_evaluation.py \
      --policies "$(python -c 'from app.core.config.settings import get_settings; print(get_settings().rag_retrieval_policy)')" \
      > "$out/retrieval.json"
    python "$gate" retrieval "$out/retrieval.json"
    ;;
  long_conversation)
    # shadow sends the prompt as given (so it matches the recording) and still
    # measures whether the Planner context would fit.
    CONTEXT_PLANNER_MODE=shadow python scripts/evaluation/run_long_conversation_evaluation.py \
      --mode replay --cassette-dir "$fixtures/evaluation_context/cassettes_c9e_v1" \
      --arms state,state_summary --report "$out/long_conversation.json" > /dev/null
    python "$gate" long_conversation "$out/long_conversation.json"
    ;;
  *)
    echo "usage: $0 routing|sql|retrieval|long_conversation" >&2
    exit 2
    ;;
esac
