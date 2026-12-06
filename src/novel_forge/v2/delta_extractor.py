"""INVARIANT: Ledger deltas are derived from final prose before the chapter commit."""

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeVar

from .llm_port import LLMClient, llm_trace_context, parse_json_strict, text_digest
from .models import (
    AuditIssue,
    AuditRepair,
    ChapterArtifact,
    ChapterPlan,
    LedgerPatch,
    SceneDraft,
    StateLedger,
)
from .prompts import DEFAULT_PROMPTS, render_prompt
from .storage import StoryStore

_Item = TypeVar("_Item")


def _merge(
    existing: dict[str, _Item],
    updates: dict[str, _Item],
    new: list[_Item],
    identity: Callable[[_Item], str],
    field: str,
) -> dict[str, _Item]:
    result = existing.copy()
    for key, item in updates.items():
        if key not in existing or identity(item) != key:
            raise ValueError(f"{field}.{key} 必须指向已有且身份一致的账本项。")
        result[key] = item
    for item in new:
        key = identity(item)
        if not key or key in result:
            raise ValueError(f"{field} 包含无效或重复的新标识 {key!r}。")
        result[key] = item
    return result


def apply_ledger_patch(previous: StateLedger, patch: LedgerPatch) -> StateLedger:
    characters = _merge(
        previous.characters,
        patch.character_updates,
        patch.new_characters,
        lambda item: item.char_id,
        "characters",
    )
    info_gaps = _merge(
        previous.info_gaps,
        patch.info_gap_updates,
        patch.new_info_gaps,
        lambda item: item.gap_id,
        "info_gaps",
    )
    hooks = _merge(
        previous.open_hooks,
        patch.hook_updates,
        patch.new_hooks,
        lambda item: item.hook_id,
        "open_hooks",
    )
    for delta in patch.committed_deltas:
        if delta.before.strip() == delta.after.strip():
            raise ValueError(f"committed_deltas 中 {delta.target_id!r} 没有实质变化。")
    return previous.model_copy(
        update={
            "current_chapter": previous.current_chapter + 1,
            "characters": characters,
            "info_gaps": info_gaps,
            "open_hooks": hooks,
            "recent_conflict_tags": patch.chapter_conflict_tags,
        },
    ).model_copy(deep=True)


class StateDeltaExtractor:
    def __init__(
        self, store: StoryStore, llm: LLMClient, prompts_dir: Path = DEFAULT_PROMPTS
    ) -> None:
        self._store = store
        self._llm = llm
        self._prompts_dir = prompts_dir

    def extract_and_commit(
        self,
        book_id: str,
        plan: ChapterPlan,
        final_prose: str,
        *,
        raw_prose: str | None = None,
        audit_issues: Sequence[AuditIssue] = (),
        auto_repair: AuditRepair | None = None,
        expected_drafts: Sequence[SceneDraft] | None = None,
        expected_ledger: StateLedger | None = None,
    ) -> StateLedger:
        chapter_no = plan.chapter_no
        previous = self._store.get_ledger(book_id)
        if previous is None or previous.current_chapter != chapter_no - 1:
            raise ValueError(
                f"第 {chapter_no} 章入账需要第 {chapter_no - 1} 章是当前账本前沿。"
            )
        if expected_ledger is not None and previous != expected_ledger:
            raise ValueError("终稿核查使用的账本在提取前发生变化。")
        if not final_prose.strip():
            raise ValueError("不可从空白正文提取状态变化。")
        schema = json.dumps(LedgerPatch.model_json_schema(), ensure_ascii=False)
        system, user = render_prompt(
            self._prompts_dir,
            "extractor",
            chapter_no=chapter_no,
            prose=final_prose,
            ledger=previous.model_dump_json(
                exclude={"blueprint_sha256", "pacing_history"}
            ),
            schema=schema,
        )
        stage = "delta_extraction"
        with llm_trace_context(
            self._store,
            book_id,
            chapter_no,
            metadata={
                "output_schema": "LedgerPatch",
                "schema_sha256": text_digest(schema),
                "ledger_chapter": previous.current_chapter,
                "final_prose_sha256": text_digest(final_prose),
            },
        ) as trace:
            result = trace.complete(
                self._llm, system, user, temperature=0.2, json_mode=True, stage=stage
            )
            try:
                patch = parse_json_strict(result.text, LedgerPatch)
                ledger = apply_ledger_patch(previous, patch)
            except (ValueError, RecursionError):
                trace.record_gate(
                    stage, {"status": "rejected", "reason": "invalid_ledger_patch"}
                )
                raise
            artifact = ChapterArtifact(
                status="committed",
                raw_prose=raw_prose,
                polished_prose=final_prose,
                audit_issues=list(audit_issues),
                auto_repair=auto_repair,
                committed_deltas=patch.committed_deltas,
            )
            self._store.commit_chapter(
                previous, ledger, artifact, expected_drafts=expected_drafts
            )
            trace.record_gate(
                stage, {"status": "passed", "snapshot_chapter": ledger.current_chapter}
            )
            return ledger


DeltaExtractor = StateDeltaExtractor
