"""Check each sentence of a document answer against the chunks it relies on.

The model judges meaning, because code cannot.  Code then has the last word on
what it can verify: a citation must come from what was retrieved and the cited
document must be valid in the period asked about.  A sentence that cites nothing
must read as a limit, or repeat confirmed figures.  Anything not positively
confirmed is removed.
"""

import json
import re
from dataclasses import dataclass, replace
from datetime import date
from html import escape
from typing import Any, Literal

from app.core.config.snapshot import runtime_settings
from app.core.exceptions import StructuredOutputError
from app.core.gateway.base import ModelGateway
from app.modules.knowledge.rag.validity import ValidityWindow
from app.modules.reporting.numeric_validation import digits_backed_by, numbers_backed_by
from app.modules.runtime.context.engine import (
    ContextPolicy,
    build_context,
    require_fit,
)
from app.modules.runtime.context.manifest import ContextManifest
from app.modules.runtime.context.policies.support import SUPPORT
from app.modules.runtime.model_governance import model_context_scope
from app.modules.runtime.prompts import get_prompt_registry, inside_tag
from pydantic import BaseModel, ConfigDict, ValidationError

_SENTENCE_END = re.compile(r"(?<=[。！？!?；;\n])")
# "2. 资料未说明" and "3）…" number a list; the digit states nothing.
_LIST_MARK = re.compile(r"^\s*[（(]?\d{1,2}(?:[）)、]|[.．](?!\d))")
# What a sentence about missing material says.
# shortcut: words, not meaning; a denied fact ("公司没有裁员") still reads as a limit.
# Upgrade to a cited verdict if such sentences show up in published answers.
_LIMIT = re.compile(
    r"未(?!来)|没有|无法|不能|不足|不够|不代表|不适用|不涉及|不包含|仅|缺少|缺乏"
    r"|无相关|无记录|暂无|尚无|并无|无从|需(?:要)?(?:另行|进一步|补充|核实|结合)"
)

# Issue #276: "nothing found" needs more than a limit.  Every clause must say the
# material is silent, or that no answer follows; the material has to be the
# subject, so "公司没有裁员" and "供应商的检测文件未提供" stay facts.
# shortcut: common wordings only; any other falls back to "not enough evidence".
_MATERIAL = re.compile(
    r"(?:根据|从|在)?(?:现有|已有|当前|目前|所给|所提供|提供|检索到|已检索|上述|该|这些"
    r"|相关|公司|的)*(?:资料|文档|文件|材料|原文|《[^《》]{1,60}》)(?:中|里|内)?"
)
# With the material named in another clause, only words about looking or saying
# count: in "根据公司资料，没有提供折扣" it is the company that offers none.
_DENIED = r"[也均都并尚暂仍且]*(?:未|没有)(?:明确|具体|直接|详细|任何)*"
_SAID = r"说明|提及|提到|记载|找到|检索到|查到"
_NOT_SAID = re.compile(rf"{_DENIED}(?:{_SAID})(?!的)")
_NOT_WRITTEN = re.compile(
    rf"{_DENIED}(?:{_SAID}|给出|列出|写明|披露|载明|描述|包含|涉及|关于|有关|相关"
    r"|提供(?!给|$))(?!的)|[也均都并尚暂仍且]*(?:无|缺少|缺乏)(?:任何)?(?:相关|有关|关于)"
)
# What a clause must not go on to state after its denial.
_RULE = re.compile(r"但|不过|不予|不得|应(?:当|该|按|由|在)|须|需要|一律")
_NO_ANSWER = re.compile(
    r"(?:因此|所以|故)?(?:无法|不能)(?:据此)?(?:回答|判断|确定|确认|得出)"
)


def _silent(text: str) -> bool | None:
    """True: the material says nothing about it.  False: only that no answer
    follows.  None: the sentence says something else as well."""
    named = silent = False
    stated = _LIST_MARK.sub("", text).strip().rstrip("。！？!?；;")
    for clause in re.split("[，,]", stated):
        subject = _MATERIAL.match(clause)
        rest = clause[subject.end() :] if subject else clause
        named = named or subject is not None
        denied = (_NOT_WRITTEN if subject else _NOT_SAID).match(rest)
        if denied and not _RULE.search(rest, denied.end()):
            silent = True
        elif rest and not _NO_ANSWER.match(rest):
            return None
    return None if silent and not named else silent


def points_block(points: dict[int, str]) -> str:
    """#299: the points of the question by number, as both prompts list them."""
    listed = "\n".join(f"{number}. {text}" for number, text in points.items())
    return f"\n<points>\n{inside_tag('points', listed)}\n</points>"


def _known_points(answered: object, points: dict[int, str]) -> tuple[int, ...] | None:
    """The points a verdict names; None when it does not say, or names another."""
    if not isinstance(answered, list) or any(
        type(number) is not int or number not in points for number in answered
    ):
        return None
    return tuple(dict.fromkeys(answered))


def _system_prompt(has_confirmed_facts: bool) -> str:
    # A document may have its own "数据事实" heading. Offering data_fact with no
    # confirmed facts lets the model pick it for a supported sentence, which code
    # must then remove.
    registry = get_prompt_registry()
    option = (
        registry.text("knowledge.support_data_fact_option")
        if has_confirmed_facts
        else ""
    )
    return registry.render("knowledge.support_system", data_fact_option=option)


class SentenceVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")
    index: int
    verdict: Literal[
        "supported", "not_applicable", "unsupported", "boundary", "data_fact"
    ]
    chunk_ids: list[int] = []
    # Asked for only with points; a malformed one must not cost the verdict.
    points: object = None


class SupportVerdicts(BaseModel):
    model_config = ConfigDict(extra="ignore")
    verdicts: list[SentenceVerdict]


@dataclass(frozen=True)
class CheckedSentence:
    text: str
    verdict: str
    chunk_ids: tuple[int, ...]
    kept: bool
    # Why code overruled the model, when it did.
    overruled: str | None = None
    # #299: the points this cited sentence answers; None when nobody said.
    points: tuple[int, ...] | None = None


@dataclass(frozen=True)
class SupportOutcome:
    sentences: tuple[CheckedSentence, ...]

    @property
    def answer(self) -> str:
        return "".join(s.text for s in self.sentences if s.kept).strip()

    @property
    def cited_chunk_ids(self) -> list[int]:
        ids = [c for s in self.sentences if s.kept for c in s.chunk_ids]
        return list(dict.fromkeys(ids))

    @property
    def only_silence(self) -> bool:
        """Nothing was removed, and all that is left says the material is silent."""
        said = [
            _silent(s.text) if s.kept and s.verdict == "boundary" else None
            for s in self.sentences
        ]
        return None not in said and True in said


def split_sentences(answer: str) -> list[str]:
    """Split on Chinese sentence ends; a decimal point never ends a sentence."""
    return [part for part in _SENTENCE_END.split(answer) if part.strip()]


def _valid_in_window(evidence: dict, window: ValidityWindow) -> bool:
    starts, ends = evidence.get("effective_from"), evidence.get("effective_to")
    if starts is not None and date.fromisoformat(starts) > window.end:
        return False
    return ends is None or date.fromisoformat(ends) >= window.start


def _render_material(evidences: list[dict]) -> str:
    """The chunks exactly as the model reads them: id, validity, scope, words.

    Retrieval fields such as scores and document names are not shown, so the
    manifest does not count them either.
    """
    material = "\n".join(
        f'<evidence chunk_id="{e["chunk_id"]}"'
        + (
            f' valid_from="{e["effective_from"]}"'
            f' valid_to="{e.get("effective_to") or "至今"}"'
            if e.get("effective_from")
            else ""
        )
        + (f' applies_to="{escape(e["applies_to"])}"' if e.get("applies_to") else "")
        + f">\n{inside_tag('evidence', e['content'])}\n</evidence>"
        for e in evidences
    )
    return material


def _render_prompt(
    question: str,
    sentences: list[str],
    evidences: list[dict],
    confirmed_facts: list[str],
    points_text: str = "",
) -> str:
    material = _render_material(evidences)
    numbered = "\n".join(
        f"{index}. {sentence.strip()}" for index, sentence in enumerate(sentences)
    )
    facts = (
        "\n已确认经营事实：\n" + "\n".join(f"- {fact}" for fact in confirmed_facts)
        if confirmed_facts
        else ""
    )
    return (
        f"资料：\n{material}\n"
        f"问题：\n<question>\n{inside_tag('question', question)}\n</question>"
        f"{points_text}{facts}\n待核对的句子：\n{numbered}"
    )


def _parse(raw_output: str) -> dict[int, SentenceVerdict]:
    try:
        parsed = SupportVerdicts.model_validate(json.loads(raw_output))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise StructuredOutputError("Support check output is malformed") from exc
    return {verdict.index: verdict for verdict in parsed.verdicts}


def _overrule_uncited(
    verdict: str, text: str, question: str, chunks: list[str], facts: list[str]
) -> str | None:
    """Why a sentence without a citation may not stay, or None when it may."""
    stated = _LIST_MARK.sub("", text)
    if verdict == "data_fact":
        if not facts:
            return "no confirmed facts exist"
        # The year or customer number comes from the question; the figure must not.
        # Digits only: 约三成 alone has never been enough to keep a sentence.
        if digits_backed_by(stated, [question]) or not numbers_backed_by(
            stated, [question, *facts]
        ):
            return "not a confirmed figure"
        return None
    if not _LIMIT.search(stated):
        return "states no limit"
    if not numbers_backed_by(stated, [question, *chunks, *facts]):
        return "number found in no source"
    return None


def apply_code_checks(
    sentences: list[str],
    verdicts: dict[int, SentenceVerdict],
    evidences: list[dict],
    window: ValidityWindow,
    *,
    question: str,
    confirmed_facts: list[str],
    points: dict[int, str] | None = None,
) -> SupportOutcome:
    by_chunk = {evidence["chunk_id"]: evidence for evidence in evidences}
    chunks = [evidence["content"] for evidence in evidences]
    checked = []
    for index, text in enumerate(sentences):
        verdict = verdicts.get(index)
        if verdict is None:
            checked.append(
                CheckedSentence(text, "missing", (), False, "model gave no verdict")
            )
        elif verdict.verdict in ("boundary", "data_fact"):
            overruled = _overrule_uncited(
                verdict.verdict, text, question, chunks, confirmed_facts
            )
            checked.append(
                CheckedSentence(text, verdict.verdict, (), overruled is None, overruled)
            )
        elif verdict.verdict != "supported":
            checked.append(CheckedSentence(text, verdict.verdict, (), False))
        else:
            known = [c for c in verdict.chunk_ids if c in by_chunk]
            valid = tuple(c for c in known if _valid_in_window(by_chunk[c], window))
            overruled = None
            if not known:
                overruled = "no retrieved chunk cited"
            elif not valid:
                overruled = "cited document not valid in the period asked about"
            checked.append(
                CheckedSentence(
                    text,
                    "supported",
                    valid,
                    bool(valid),
                    overruled,
                    _known_points(verdict.points, points) if points else None,
                )
            )
    return SupportOutcome(tuple(checked))


def knowledge_manifest(
    policy: ContextPolicy, sections: dict[str, Any]
) -> ContextManifest | None:
    """What the ledger records with one document call: nothing when off, marked
    when only measured; enforce raises for one that cannot fit."""
    mode = runtime_settings().context_knowledge_mode
    if mode == "off":
        return None
    build = build_context(policy, sections)
    if mode == "shadow":
        return replace(build.manifest, policy=f"{policy.version}:shadow")
    require_fit(build)
    return build.manifest


def support_context_manifest(
    question: str,
    sentences: list[str],
    evidences: list[dict],
    confirmed_facts: list[str],
    system_prompt: str,
) -> ContextManifest | None:
    """The manifest recorded with one support check; enforce refuses one that
    cannot fit.

    The policy shrinks nothing, so a check that fits is sent exactly as built.
    """
    return knowledge_manifest(
        SUPPORT,
        {
            "system": system_prompt,
            "question": question,
            "sentences": sentences,
            "evidences": _render_material(evidences),
            "confirmed_facts": confirmed_facts,
        },
    )


def check_support(
    gateway: ModelGateway,
    *,
    question: str,
    answer: str,
    evidences: list[dict],
    window: ValidityWindow,
    confirmed_facts: list[str] | None = None,
    points: dict[int, str] | None = None,
) -> SupportOutcome:
    sentences = split_sentences(answer)
    system_prompt = _system_prompt(bool(confirmed_facts))
    listed = ""
    if points:
        system_prompt += get_prompt_registry().text("knowledge.support_points_rule")
        listed = points_block(points)
    manifest = support_context_manifest(
        question + listed, sentences, evidences, confirmed_facts or [], system_prompt
    )
    with model_context_scope(manifest):
        raw_output = gateway.chat(
            prompt=_render_prompt(
                question, sentences, evidences, confirmed_facts or [], listed
            ),
            system_prompt=system_prompt,
            json_mode=True,
        )
    return apply_code_checks(
        sentences,
        _parse(raw_output),
        evidences,
        window,
        question=question,
        confirmed_facts=confirmed_facts or [],
        points=points,
    )
