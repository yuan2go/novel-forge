"""INVARIANT: Ledger deltas are derived from final prose before the chapter commit."""

import json
from collections.abc import Callable, Sequence
from typing import TypeVar

from .llm_port import LLMClient, llm_trace_context, parse_json_strict, text_digest
from .models import (
    AuditIssue,
    ChapterArtifact,
    ChapterPlan,
    LedgerPatch,
    SceneDraft,
    StateLedger,
)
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


class DeltaExtractor:
    def __init__(self, store: StoryStore, llm: LLMClient) -> None:
        self._store = store
        self._llm = llm

    def extract_and_commit(
        self,
        book_id: str,
        plan: ChapterPlan,
        final_prose: str,
        *,
        raw_prose: str | None = None,
        audit_issues: Sequence[AuditIssue] = (),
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
        system = (
            "你是状态账本编辑。以最终正文为依据提取已发生的变化。规划只供理解，不代表事件已发生。"
            "角色、信息差和钩子使用现有稳定 ID，更新时给出该项的完整记录。"
            "保留既有信息差的知情者和受误导方，除非正文证明有变化。只输出符合 Schema 的 JSON。"
        )
        schema = json.dumps(LedgerPatch.model_json_schema(), ensure_ascii=False)
        user = f"## 第 {chapter_no} 章\n{final_prose}\n\n## 上一章账本\n{previous.model_dump_json()}\n\n## Schema\n{schema}"
        stage = "ledger_delta_extraction"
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
                self._llm, system, user, temperature=0.1, json_mode=True, stage=stage
            )
            try:
                patch = parse_json_strict(result.text, LedgerPatch)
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
                        raise ValueError(
                            f"committed_deltas 中 {delta.target_id!r} 没有实质变化。"
                        )
            except (ValueError, RecursionError):
                trace.record_gate(
                    stage, {"status": "rejected", "reason": "invalid_ledger_patch"}
                )
                raise
            ledger = previous.model_copy(
                update={
                    "current_chapter": chapter_no,
                    "characters": characters,
                    "info_gaps": info_gaps,
                    "open_hooks": hooks,
                    "recent_conflict_tags": patch.chapter_conflict_tags,
                },
                deep=True,
            )
            artifact = ChapterArtifact(
                status="committed",
                raw_prose=raw_prose,
                polished_prose=final_prose,
                audit_issues=list(audit_issues),
                committed_deltas=patch.committed_deltas,
            )
            self._store.commit_chapter(
                previous, ledger, artifact, expected_drafts=expected_drafts
            )
            trace.record_gate(
                stage, {"status": "passed", "snapshot_chapter": ledger.current_chapter}
            )
            return ledger
