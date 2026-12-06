"""CONSTRAINT: Continuity findings are advisory and do not reject a chapter."""

import json
import logging
import re
from pathlib import Path

from pydantic import BaseModel

from .context_assembler import ContextAssembler
from .llm_port import (
    LLMClient,
    llm_trace_context,
    parse_json_strict,
    text_digest,
)
from .models import CLOSURE_MODES, AuditIssue, ChapterPlan, StateLedger
from .prompts import DEFAULT_PROMPTS, render_prompt
from .storage import StoryStore
from .validator import ClicheScanner

_LOGGER = logging.getLogger(__name__)
_LEADING_CHAPTER_HEADINGS = re.compile(
    r"\A\ufeff?(?:[ \t]*\r?\n)*"
    r"(?:[ \t]{0,3}#{1,3}[ \t]*第[ \t]*"
    r"[0-9０-９〇零一二三四五六七八九十百千万两]+[ \t]*章[^\r\n]*"
    r"(?:\r?\n|\Z)(?:[ \t]*\r?\n)*)+"
)


def strip_leading_chapter_headings(prose: str) -> str:
    return _LEADING_CHAPTER_HEADINGS.sub("", prose, count=1)


def _compact_audit_notes(issues: list[AuditIssue]) -> str:
    notes = (
        f"- {issue.scene_no or '未定位'} 场 [{issue.severity}/{issue.category}] "
        f"「{' '.join(issue.excerpt.split())}」 → {' '.join(issue.suggestion.split())}"
        for issue in issues
    )
    return "\n".join(dict.fromkeys(notes))


class _AuditReport(BaseModel):
    issues: list[AuditIssue]


class ProsePolisher:
    def __init__(
        self, store: StoryStore, llm: LLMClient, prompts_dir: Path = DEFAULT_PROMPTS
    ) -> None:
        self._store = store
        self._llm = llm
        self._prompts_dir = prompts_dir

    def polish(
        self,
        book_id: str,
        plan: ChapterPlan,
        raw_prose: str,
        *,
        residual_warnings: list[AuditIssue] | None = None,
    ) -> str:
        hits = ClicheScanner.scan(raw_prose)
        notes = "\n".join(
            f"第 {hit.line_no} 行　{hit.pattern_name}　{hit.matched_sentence}"
            for hit in hits
        )
        warnings = ""
        if residual_warnings:
            warnings = "\n\n## 待处理的核查问题\n" + _compact_audit_notes(
                residual_warnings
            )
            warnings += "\n核对原文并局部修正仍存在的问题，保留其余事实和情节。"
        system, user = render_prompt(
            self._prompts_dir,
            "polisher",
            chapter_no=plan.chapter_no,
            notes=notes,
            residual_warnings=warnings,
            prose=raw_prose,
        )
        if warnings and warnings not in user:
            user += warnings
        if plan.chapter_mode in CLOSURE_MODES:
            system += "\n本章收官。保留清算动作及其代价，结尾保留余韵，禁止增加新危机。"
            user += "\n\n## 收官必兑现清单\n" + "\n".join(
                f"- {payoff}" for payoff in plan.mandatory_payoffs
            )
        stage = "prose_polishing"
        with llm_trace_context(self._store, book_id, plan.chapter_no) as trace:
            result = trace.complete(
                self._llm, system, user, temperature=0.35, stage=stage
            )
            prose = strip_leading_chapter_headings(result.text)
            if not prose.strip():
                trace.record_gate(
                    stage, {"status": "rejected", "reason": "empty_prose"}
                )
                raise ValueError("精修返回空白正文。")
            trace.record_gate(stage, {"status": "passed", "cliche_hits": len(hits)})
            return prose


class ContinuityAuditor:
    def __init__(
        self, store: StoryStore, llm: LLMClient, prompts_dir: Path = DEFAULT_PROMPTS
    ) -> None:
        self._store = store
        self._llm = llm
        self._prompts_dir = prompts_dir

    def audit(
        self,
        book_id: str,
        plan: ChapterPlan,
        ledger: StateLedger,
        prose: str,
        *,
        skeleton_version: int | None = None,
        final_check: bool = False,
    ) -> list[AuditIssue]:
        stage = "continuity_audit"
        issues: list[AuditIssue] = []
        try:
            ledger_json = ledger.model_dump_json(
                exclude={
                    "blueprint_sha256",
                    "pacing_history",
                    "archived_chronicle",
                    "tactics_history",
                    "props",
                }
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
                ledger, plan.chapter_no, plan
            )
            if blueprint_slice is not None:
                user += "\n\n## 冻结蓝图核查依据\n\n" + json.dumps(
                    blueprint_slice, ensure_ascii=False, indent=2
                )
            metadata = {"input_sha256": text_digest(prose)}
            if skeleton_version is not None:
                metadata["skeleton_version"] = skeleton_version
                system += "\n当前输入是章骨架，核查跨场物理状态、动作归属、称谓、规则与披露边界。"
            elif final_check:
                system += "\n终检只看扩写造成的硬冲突，包括重演、泄密和错称对话对象。"
            with llm_trace_context(
                self._store, book_id, plan.chapter_no, metadata=metadata
            ) as trace:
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
