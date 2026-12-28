"""Versioned system prompts read from app/prompts/ (G1).

Each prompt is a file listed in ``app/prompts/manifest.json`` with a version,
the variables it takes and the sha256 of its text.  Loading checks all three,
so a file edited without updating the manifest fails at startup instead of
reaching a model.  Rendering uses ``string.Template`` (``${name}``; a literal
dollar sign is ``$$``) and refuses missing or extra variables.

Task-level ``prompt_set_version`` goes into every model call record, so a
metric change can be traced to the prompt set that produced it.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template
from typing import Any

from app.core.settings import get_settings

PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"


def inside_tag(tag: str, text: str) -> str:
    """Text for <tag>...</tag> that cannot close the tag itself.

    Only that closing tag changes (``</tag>`` becomes ``<\\/tag>``, still valid
    JSON), so ordinary text reaches the model exactly as written.
    """
    return re.sub(
        rf"<(\s*)(/\s*{re.escape(tag)}\b)", r"<\1\\\2", text, flags=re.IGNORECASE
    )


class PromptRegistryError(RuntimeError):
    pass


@dataclass(frozen=True)
class PromptEntry:
    prompt_id: str
    version: str
    variables: frozenset[str]
    sha256: str
    template: Template


def _read_text(path: Path) -> str:
    # Files end with one newline that is not part of the prompt; a Windows
    # checkout may also turn LF into CRLF.
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    return text.removesuffix("\n")


def _load_prompt_version(
    directory: Path, prompt_id: str, version: str, item: Mapping[str, Any]
) -> PromptEntry:
    path = directory / item["file"]
    if not path.is_file():
        raise PromptRegistryError(f"{prompt_id}@{version}: missing file {item['file']}")
    text = _read_text(path)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if digest != item["sha256"]:
        raise PromptRegistryError(
            f"{prompt_id}@{version}: {item['file']} changed without updating the "
            "manifest sha256 and version"
        )
    template = Template(text)
    if not template.is_valid():
        raise PromptRegistryError(f"{prompt_id}@{version}: invalid placeholder")
    declared = frozenset(item["variables"])
    found = frozenset(template.get_identifiers())
    if declared != found:
        raise PromptRegistryError(
            f"{prompt_id}@{version}: declares {sorted(declared)} but uses {sorted(found)}"
        )
    return PromptEntry(prompt_id, version, declared, digest, template)


class PromptRegistry:
    def __init__(self, entries: dict[str, PromptEntry]) -> None:
        self._entries = entries
        lines = sorted(
            f"{entry.prompt_id}@{entry.version}:{entry.sha256}"
            for entry in entries.values()
        )
        digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
        self.prompt_set_version = f"prompts@{digest[:16]}"

    @classmethod
    def load(
        cls,
        directory: Path = PROMPTS_DIR,
        overrides: Mapping[str, str] | None = None,
    ) -> PromptRegistry:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        entries: dict[str, PromptEntry] = {}
        versions_by_id: dict[str, dict[str, PromptEntry]] = {}
        for prompt_id, item in manifest.items():
            current_version = item["version"]
            current_entry = _load_prompt_version(
                directory, prompt_id, current_version, item
            )
            versions_for_id: dict[str, PromptEntry] = {current_version: current_entry}
            raw_history = item.get("versions") or {}
            if not isinstance(raw_history, dict):
                raise PromptRegistryError(
                    f"{prompt_id}: versions must be an object mapping version -> spec"
                )
            for hist_version, hist_spec in raw_history.items():
                if hist_version == current_version:
                    raise PromptRegistryError(
                        f"{prompt_id}: versions must not duplicate current version "
                        f"{current_version}"
                    )
                if not isinstance(hist_spec, Mapping):
                    raise PromptRegistryError(
                        f"{prompt_id}@{hist_version}: version entry must be an object"
                    )
                hist_entry = _load_prompt_version(
                    directory, prompt_id, hist_version, hist_spec
                )
                if hist_entry.variables != current_entry.variables:
                    raise PromptRegistryError(
                        f"{prompt_id}@{hist_version}: variables "
                        f"{sorted(hist_entry.variables)} do not match current "
                        f"{sorted(current_entry.variables)}"
                    )
                versions_for_id[hist_version] = hist_entry
            versions_by_id[prompt_id] = versions_for_id
            entries[prompt_id] = current_entry

        if overrides:
            for prompt_id, target_version in overrides.items():
                if prompt_id not in versions_by_id:
                    raise PromptRegistryError(
                        f"PROMPT_VERSION_OVERRIDES: unknown prompt_id {prompt_id!r}"
                    )
                if target_version not in versions_by_id[prompt_id]:
                    raise PromptRegistryError(
                        f"PROMPT_VERSION_OVERRIDES: {prompt_id} has no version "
                        f"{target_version!r}"
                    )
                entries[prompt_id] = versions_by_id[prompt_id][target_version]
        return cls(entries)

    def render(self, prompt_id: str, **variables: str) -> str:
        entry = self._entries[prompt_id]
        if set(variables) != entry.variables:
            raise PromptRegistryError(
                f"{prompt_id}: needs {sorted(entry.variables)}, got {sorted(variables)}"
            )
        return entry.template.substitute(variables)

    def text(self, prompt_id: str) -> str:
        return self.render(prompt_id)

    def version_of(self, prompt_id: str) -> str:
        return f"{prompt_id}@{self._entries[prompt_id].version}"


@lru_cache
def get_prompt_registry() -> PromptRegistry:
    return PromptRegistry.load(overrides=get_settings().prompt_version_overrides)
