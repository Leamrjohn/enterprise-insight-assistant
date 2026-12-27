"""W2-4: the numbers of a document answer, checked sentence by sentence.

First against the quotes the model gave, with one try to rewrite what failed; then,
once the support check has chosen the citations, against the cited passages.
A sentence that still fails is removed; the rest of the answer stands.
"""

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.core.exceptions import (
    PermanentModelError,
    RetryableModelError,
    StructuredOutputError,
)
from app.core.gateway.base import ModelGateway
from app.modules.knowledge.rag.support import (
    CheckedSentence,
    knowledge_manifest,
    split_sentences,
)
from app.modules.reporting.numeric_validation import numbers_backed_by
from app.modules.reporting.placeholders import (
    LIST_MARK,
    Figures,
    check_text,
    quoted,
    read_quantities,
)
from app.modules.runtime.context.engine import ContextBudgetExceeded
from app.modules.runtime.context.policies.number_repair import NUMBER_REPAIR
from app.modules.runtime.model_governance import (
    ModelBudgetExceeded,
    extra_calls_fit,
    model_context_scope,
)
from app.modules.runtime.prompts import get_prompt_registry
from pydantic import BaseModel, Field, ValidationError

logger = logging.getLogger(__name__)

Quotes = list[tuple[int, str]]


class _Rewritten(BaseModel):
    index: int
    text: str = Field(min_length=1)


class _Quote(BaseModel):
    chunk_id: int
    quote: str


class _Rewrite(BaseModel):
    sentences: list[_Rewritten] = Field(default_factory=list)
    citations: list[_Quote] = Field(default_factory=list)


@dataclass
class NumberCheck:
    question: str
    figures: Figures  # only those of the facts the prompt shows
    contents: dict[int, str]  # every passage the model was given
    quotes: Quotes = field(default_factory=list)
    removed: int = 0

    def render(self, answer: str, gateway: ModelGateway) -> tuple[str, list[int]]:
        """The answer with its figures filled in, and the chunks really quoted."""
        drafts = [
            text
            for sentence in split_sentences(answer)
            if (text := LIST_MARK.sub("", sentence)).strip()
        ]
        checked = [self._first_check(text) for text in drafts]
        failed = [index for index, (_, problems) in enumerate(checked) if problems]
        # The rewrite, the support check, then the evidence review; tokens at the
        # p90 per call (TOKENS_PER_CALL in model_governance).
        if failed and extra_calls_fit({"knowledge": 2, "reviewer": 1}, 9_600):
            for index, text in self._rewrite(
                gateway, [(index, drafts[index], checked[index][1]) for index in failed]
            ).items():
                if index in failed:
                    checked[index] = self._first_check(text)
        kept = [text for text, problems in checked if not problems]
        self.removed = len(checked) - len(kept)
        logger.info(
            "Answer numbers checked",
            extra={
                "sentences": len(checked),
                "failed": len(failed),
                "removed": self.removed,
            },
        )
        return "".join(kept).strip(), self._quoted_chunks()

    def settle(self, sentences: Iterable[CheckedSentence]) -> tuple[str, list[int]]:
        """What stands on the final citations, and the citations that leaves."""
        kept = [sentence for sentence in sentences if sentence.kept]
        cited = [
            sentence
            for sentence in kept
            if sentence.chunk_ids and self._stands(sentence.text, sentence.chunk_ids)
        ]
        chunk_ids = list(dict.fromkeys(c for s in cited for c in s.chunk_ids))
        standing = [
            sentence
            for sentence in kept
            if sentence in cited
            or (not sentence.chunk_ids and self._stands(sentence.text, chunk_ids))
        ]
        self.removed += len(kept) - len(standing)
        answer = "".join(sentence.text for sentence in standing).strip()
        # As one text too: "5" and "万元" may stand on two lines.
        return (answer, chunk_ids) if self._stands(answer, chunk_ids) else ("", [])

    def _quoted_chunks(self) -> list[int]:
        return list(
            dict.fromkeys(
                chunk_id
                for chunk_id, quote in self.quotes
                if self._has_quote(chunk_id, quote)
            )
        )

    def _has_quote(self, chunk_id: int, quote: str) -> bool:
        quote = " ".join(quote.split())
        return bool(quote) and quote in " ".join(
            self.contents.get(chunk_id, "").split()
        )

    def _first_check(self, text: str) -> tuple[str, list[str]]:
        sources = [
            item
            for chunk_id, content in self.contents.items()
            for item in quoted(
                content, [quote for cited, quote in self.quotes if cited == chunk_id]
            )
        ]
        for texts in self.figures.texts.values():
            sources += [item for cell in texts for item in read_quantities(cell)]
        # "资料未说明 2024 年的标准" repeats the question.  Whether such a sentence
        # may stay is settled after the support check, which does not ask this.
        sources += read_quantities(self.question)
        return check_text(text, self.figures.values, sources)

    def _stands(self, text: str, chunk_ids: Iterable[int]) -> bool:
        """The number check here and the one before publication both pass."""
        backing = [
            *(self.contents[c] for c in chunk_ids if c in self.contents),
            *self.figures.values.values(),
            *(cell for texts in self.figures.texts.values() for cell in texts),
        ]
        sources = [item for source in backing for item in read_quantities(source)]
        return not check_text(text, {}, sources)[1] and numbers_backed_by(text, backing)

    def _rewrite(
        self, gateway: ModelGateway, failed: list[tuple[int, str, list[str]]]
    ) -> dict[int, str]:
        """One try; whatever goes wrong, the failed sentences are simply removed."""
        named = {chunk_id for chunk_id, _ in self.quotes} & self.contents.keys()
        payload: dict[str, Any] = {
            "question": self.question,
            "facts": list(self.figures.shown.values()),
            "passages": [
                {"chunk_id": chunk_id, "text": content}
                for chunk_id, content in self.contents.items()
                if chunk_id in named or not named
            ],
            "sentences": [
                {"index": index, "text": text, "problems": problems}
                for index, text, problems in failed
            ],
        }
        system_prompt = get_prompt_registry().text("knowledge.number_repair")
        try:
            manifest = knowledge_manifest(
                NUMBER_REPAIR, {"system": system_prompt, **payload}
            )
            with model_context_scope(manifest):
                raw = gateway.chat(
                    prompt=json.dumps(payload, ensure_ascii=False),
                    system_prompt=system_prompt,
                    json_mode=True,
                )
            rewrite = _Rewrite.model_validate_json(raw)
        except (
            ValidationError,
            StructuredOutputError,
            ContextBudgetExceeded,
            PermanentModelError,
            RetryableModelError,
            ModelBudgetExceeded,
        ) as error:
            logger.warning(
                "Sentences not rewritten", extra={"reason": type(error).__name__}
            )
            return {}
        self.quotes += [(item.chunk_id, item.quote) for item in rewrite.citations]
        # Without its full stop a sentence would run into the next one.
        return {
            item.index: text if text.endswith(tuple("。！？!?；;")) else f"{text}。"
            for item in rewrite.sentences
            if (text := LIST_MARK.sub("", item.text).strip())
        }
