"""Feature switches decided per deployment."""

from __future__ import annotations

from typing import Literal

from app.core.config.base import ConfigDomain


class FeatureFlags(ConfigDomain):
    knowledge_support_check_enabled: bool = True
    # How evidence review marks document boundaries: copied text or sentence numbers.
    review_qualification_mode: Literal["text", "sentence_ref"] = "sentence_ref"
    # Whether SQL generation sees the stored entity values a question names.
    sql_entity_grounding_enabled: bool = False
    # Whether a retry after a failed metric check is told what exactly was wrong.
    sql_repair_detail_enabled: bool = False
    # Whether SQL prompts say one query may declare several registered metrics.
    sql_multi_metric_enabled: bool = False
    # Whether SQL prompts state up front the join rules the metric check enforces.
    sql_join_rules_enabled: bool = False
    # Whether SQL prompts ask for machine column names (revenue), shown in Chinese by code.
    sql_machine_column_names_enabled: bool = False
    # Whether a model proposes causes and open questions for diagnostic questions.
    inference_writer_enabled: bool = False
    # Whether models write business figures as placeholders and quote what they cite.
    number_placeholders_enabled: bool = False
    # Whether a report opens with which sources were used and names any missing source.
    report_coverage_opening_enabled: bool = True
    # Whether the Planner sees what each source can answer and splits the question.
    planner_points_enabled: bool = False
    # Whether documents are searched once per point of a split question and the support
    # check says which point each sentence answers (issue #299).
    knowledge_by_point_enabled: bool = False
    # Whether a direct reply that states a figure or conclusion is planned again or
    # replaced, a declined question is told what can be asked (W3-4), code answers
    # "你能做什么" from the sources the task may use, and the action loop sends a text
    # reply back once to be submitted through a tool (issue #305).
    direct_reply_check_enabled: bool = False
    # Whether a question that is only partly clear gets its clear part answered and one
    # question back about the rest (issue #305).
    partial_clarification_enabled: bool = False
    # Whether code checks, before the user is asked back, that the condition is not
    # already in the question; if all are there, it is planned once more (issue #305).
    clarification_check_enabled: bool = False
    # Whether the plan's period also decides which document versions are valid, and an
    # assumed period survives a replan (W3-5).
    plan_period_enabled: bool = False
    # Whether the router sizes a retry round by what this task's calls really took (W3-2).
    retry_estimate_from_usage_enabled: bool = False
    # Whether code marks a question that asks why as diagnostic (issue #290).
    diagnostic_depth_enabled: bool = False
    # Whether queries without a registered metric may run, marked "口径未登记", and the
    # metric check accepts percentages in any order, shares and declared units (W2-0).
    metric_gate_relaxed_enabled: bool = False
    # Whether an unfinished task shows what was done, why it stopped and what to do (W4-4).
    unfinished_explanation_enabled: bool = False
    # Whether history is cut by tokens alone and, when every message left out is in the
    # summary, the Planner is told nothing is missing (issue #302).
    complete_history_window_enabled: bool = False
    # Whether a data_only dead end with documents falls back to documents once, and a
    # hybrid document_question with ready documents stops on a repairable data error (B3b).
    data_dead_end_document_fallback_enabled: bool = False
    # Post-task prompt-injection & unsafe-content check (off: disabled; shadow: log-only).
    content_check_mode: Literal["off", "shadow"] = "off"
