"""CONSTRAINT: Continuity findings are advisory and do not reject a chapter."""

import json
import logging
from pathlib import Path

from pydantic import BaseModel

from .context_assembler import ContextAssembler
from .llm_port import (
    LLMClient,
    llm_trace_context,
    parse_json_strict,
)
from .models import AuditIssue, ChapterPlan, StateLedger
from .prompts import DEFAULT_PROMPTS, render_prompt
from .storage import StoryStore
from .validator import ClicheScanner

_LOGGER = logging.getLogger(__name__)


class _AuditReport(BaseModel):
    issues: list[AuditIssue]


class ProsePolisher:
    def __init__(
        self, store: StoryStore, llm: LLMClient, prompts_dir: Path = DEFAULT_PROMPTS
    ) -> None:
        self._store = store
        self._llm = llm
        self._prompts_dir = prompts_dir

    def polish(self, book_id: str, plan: ChapterPlan, raw_prose: str) -> str:
        hits = ClicheScanner.scan(raw_prose)
        notes = "\n".join(
            f"第 {hit.line_no} 行　{hit.pattern_name}　{hit.matched_sentence}"
            for hit in hits
        )
        system, user = render_prompt(
            self._prompts_dir,
            "polisher",
            chapter_no=plan.chapter_no,
            notes=notes,
            prose=raw_prose,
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
    def __init__(
        self, store: StoryStore, llm: LLMClient, prompts_dir: Path = DEFAULT_PROMPTS
    ) -> None:
        self._store = store
        self._llm = llm
        self._prompts_dir = prompts_dir

    def audit(
        self, book_id: str, plan: ChapterPlan, ledger: StateLedger, prose: str
    ) -> list[AuditIssue]:
        stage = "continuity_audit"
        issues: list[AuditIssue] = []
        try:
            ledger_json = ledger.model_dump_json(
                exclude={"blueprint_sha256", "pacing_history"}
            )
            system, user = render_prompt(
                self._prompts_dir,
                "auditor",
                ledger=ledger_json,
                plan=plan.model_dump_json(),
                prose=prose,
                schema=json.dumps(_AuditReport.model_json_schema(), ensure_ascii=False),
            )
            blueprint_slice = ContextAssembler(self._store).build_auditor_slice(
                ledger, plan.chapter_no
            )
            if blueprint_slice is not None:
                user += "\n\n## 冻结蓝图核查依据\n\n" + json.dumps(
                    blueprint_slice, ensure_ascii=False, indent=2
                )
            with llm_trace_context(self._store, book_id, plan.chapter_no) as trace:
                try:
                    result = trace.complete(
                        self._llm,
                        system,
                        user,
                        temperature=0.2,
                        json_mode=True,
                        stage=stage,
                    )
                    issues = parse_json_strict(result.text, _AuditReport).issues
                except Exception as error:
                    issues = [
                        _audit_warning(f"无法取得核查结果（{type(error).__name__}）。")
                    ]
                trace.record_gate(
                    stage,
                    {
                        "status": "warn_only",
                        "issues": [issue.model_dump(mode="json") for issue in issues],
                    },
                )
        except Exception as error:
            _LOGGER.warning(
                "Continuity audit could not record evidence (%s)", type(error).__name__
            )
            issues.append(_audit_warning(f"核查记录不可用（{type(error).__name__}）。"))
        return issues


def _audit_warning(message: str) -> AuditIssue:
    return AuditIssue(
        severity="warn",
        category="audit_unavailable",
        scene_no=None,
        excerpt="",
        suggestion=message,
    )
