"""CONSTRAINT: Continuity findings are advisory and do not reject a chapter."""

import json

from pydantic import BaseModel

from .llm_port import (
    LLMClient,
    ProviderCompletionError,
    llm_trace_context,
    parse_json_strict,
)
from .models import AuditIssue, ChapterPlan, StateLedger
from .storage import StoryStore
from .validator import ClicheScanner


class _AuditReport(BaseModel):
    issues: list[AuditIssue]


class ProsePolisher:
    def __init__(self, store: StoryStore, llm: LLMClient) -> None:
        self._store = store
        self._llm = llm

    def polish(self, book_id: str, plan: ChapterPlan, raw_prose: str) -> str:
        hits = ClicheScanner.scan(raw_prose)
        notes = "\n".join(
            f"第 {hit.line_no} 行　{hit.pattern_name}　{hit.matched_sentence}"
            for hit in hits
        )
        system = "你是连载文字编辑。删减套话和空泛解释，把情绪落到动作与物件。保持事件、信息差、视角和断章事实。只输出完整精修正文。"
        user = (
            f"第 {plan.chapter_no} 章\n\n## 套话候选\n{notes}\n\n## 原文\n{raw_prose}"
        )
        stage = "prose_polishing"
        with llm_trace_context(self._store, book_id, plan.chapter_no) as trace:
            result = trace.complete(
                self._llm, system, user, temperature=0.35, stage=stage
            )
            if not result.text.strip():
                trace.record_gate(
                    stage, {"status": "rejected", "reason": "empty_prose"}
                )
                raise ValueError("精修返回空白正文。")
            trace.record_gate(stage, {"status": "passed", "cliche_hits": len(hits)})
            return result.text


class ContinuityAuditor:
    def __init__(self, store: StoryStore, llm: LLMClient) -> None:
        self._store = store
        self._llm = llm

    def audit(
        self, book_id: str, plan: ChapterPlan, ledger: StateLedger, prose: str
    ) -> list[AuditIssue]:
        system = "你是连载事实核查员。依据账本找出角色知道了尚未公开的信息、人物状态和位置冲突，以及具体因果断裂。为每项给出原文和修订建议。仅输出符合 Schema 的 JSON。"
        user = (
            f"## 账本\n{ledger.model_dump_json()}\n\n## 场景规划\n{plan.model_dump_json()}"
            f"\n\n## 正文\n{prose}\n\n## Schema\n"
            + json.dumps(_AuditReport.model_json_schema(), ensure_ascii=False)
        )
        stage = "continuity_audit"
        with llm_trace_context(self._store, book_id, plan.chapter_no) as trace:
            try:
                result = trace.complete(
                    self._llm,
                    system,
                    user,
                    temperature=0.1,
                    json_mode=True,
                    stage=stage,
                )
            except ProviderCompletionError as error:
                issues = [
                    _audit_warning(f"Provider 未返回可用核查结果（{error.outcome}）。")
                ]
            else:
                try:
                    issues = parse_json_strict(result.text, _AuditReport).issues
                except (ValueError, RecursionError) as error:
                    issues = [
                        _audit_warning(f"核查结果无法解析（{type(error).__name__}）。")
                    ]
            trace.record_gate(
                stage,
                {
                    "status": "warn_only",
                    "issues": [issue.model_dump(mode="json") for issue in issues],
                },
            )
            return issues


def _audit_warning(message: str) -> AuditIssue:
    return AuditIssue(
        severity="warn",
        category="audit_unavailable",
        scene_no=None,
        excerpt="",
        suggestion=message,
    )
