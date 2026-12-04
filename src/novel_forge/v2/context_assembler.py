"""CONSTRAINT: V2 writing context comes from the book's ledger, working prose, and local style anchor."""

import re
from dataclasses import dataclass
from pathlib import Path

from .models import (
    ChapterPlan,
    CharacterState,
    InformationGap,
    OpenHook,
    SceneCard,
    StateDelta,
    StateLedger,
)
from .storage import StoryStore

_HOOK_ORDER = {"immediate": 0, "arc": 1, "long_term": 2}
_STYLE_ANCHOR = (
    Path(__file__).resolve().parents[3] / "config" / "v2_lean" / "style_anchor.md"
)


def extract_tail_prose(prose: str, max_chars: int = 1500) -> str:
    if max_chars < 0:
        raise ValueError("max_chars must be >= 0")
    if max_chars == 0:
        return ""
    start = max(0, len(prose) - max_chars)
    if start == 0 or prose[start - 1] == "\n":
        return prose[start:]
    line_break = prose.find("\n", start)
    if line_break != -1 and line_break + 1 < len(prose):
        return prose[line_break + 1 :]
    return prose[start:]


def _last_two_paragraphs(prose: str) -> str:
    paragraphs = [
        paragraph
        for paragraph in re.split(r"\n[^\S\n]*\n+", "\n".join(prose.splitlines()))
        if paragraph.strip()
    ]
    if len(paragraphs) == 1:
        paragraphs = [line for line in paragraphs[0].splitlines() if line.strip()]
    return "\n\n".join(paragraphs[-2:])


@dataclass(frozen=True, slots=True)
class PlanningContext:
    book_id: str
    chapter_no: int
    ledger: StateLedger
    previous_chapter_tail: str
    active_characters: list[CharacterState]
    active_info_gaps: list[InformationGap]
    open_hooks: list[OpenHook]
    recent_deltas: list[StateDelta]
    recent_delta_chapters: list[int]

    @property
    def volume_arc_goal(self) -> str:
        return self.ledger.volume_arc_goal


@dataclass(frozen=True, slots=True)
class SceneContext:
    book_id: str
    chapter_no: int
    scene_no: int
    scene: SceneCard
    active_characters: list[CharacterState]
    active_info_gaps: list[InformationGap]
    prev_scene_prose: str
    physical_scene_anchor: str
    next_scene_head: str
    style_anchor: str


class ContextAssembler:
    def __init__(
        self, store: StoryStore, style_anchor_path: Path | None = None
    ) -> None:
        self._store = store
        self._style_anchor_path = (
            style_anchor_path if style_anchor_path is not None else _STYLE_ANCHOR
        )

    def _chapter_ledger(self, book_id: str, chapter_no: int) -> StateLedger:
        if chapter_no < 1:
            raise ValueError("chapter_no must be >= 1")
        latest = self._store.get_ledger(book_id)
        if latest is not None:
            if latest.current_chapter < chapter_no:
                return latest
            for previous in range(chapter_no - 1, -1, -1):
                ledger = self._store.get_ledger(book_id, previous)
                if ledger is not None:
                    return ledger
        raise LookupError(
            f"No ledger snapshot before chapter {chapter_no} for {book_id!r}"
        )

    @staticmethod
    def _active_info_gaps(ledger: StateLedger) -> list[InformationGap]:
        return sorted(
            (gap for gap in ledger.info_gaps.values() if gap.status != "resolved"),
            key=lambda gap: (gap.introduced_chapter, gap.gap_id),
        )

    def build_planning_context(self, book_id: str, chapter_no: int) -> PlanningContext:
        ledger = self._chapter_ledger(book_id, chapter_no)
        previous = (
            self._store.get_latest_working_prose(book_id, chapter_no - 1)
            if chapter_no > 1
            else None
        )
        active_characters = sorted(
            ledger.characters.values(),
            key=lambda character: (-character.last_seen_chapter, character.char_id),
        )[:12]
        open_hooks = sorted(
            (hook for hook in ledger.open_hooks.values() if hook.status == "open"),
            key=lambda hook: (
                _HOOK_ORDER[hook.urgency],
                hook.introduced_chapter,
                hook.hook_id,
            ),
        )
        deltas: list[StateDelta] = []
        delta_chapters: list[int] = []
        for previous_chapter in range(max(1, chapter_no - 3), chapter_no):
            artifact = self._store.get_chapter_artifact(book_id, previous_chapter)
            if artifact is not None and artifact.committed_deltas:
                deltas.extend(artifact.committed_deltas)
                delta_chapters.append(previous_chapter)
        return PlanningContext(
            book_id=book_id,
            chapter_no=chapter_no,
            ledger=ledger,
            previous_chapter_tail=extract_tail_prose(previous or ""),
            active_characters=active_characters,
            active_info_gaps=self._active_info_gaps(ledger),
            open_hooks=open_hooks,
            recent_deltas=deltas,
            recent_delta_chapters=delta_chapters,
        )

    def build_scene_context(
        self,
        book_id: str,
        chapter_no: int,
        plan: ChapterPlan,
        scene_no: int,
        prev_scene_prose: str,
        next_scene_head: str,
    ) -> SceneContext:
        if plan.chapter_no != chapter_no:
            raise ValueError(
                f"plan.chapter_no={plan.chapter_no} does not match chapter_no={chapter_no}"
            )
        matching_scenes = [scene for scene in plan.scenes if scene.scene_no == scene_no]
        if len(matching_scenes) != 1:
            raise ValueError(
                f"scene_no={scene_no} must identify exactly one scene in chapter {chapter_no}"
            )
        scene = matching_scenes[0]
        ledger = self._chapter_ledger(book_id, chapter_no)
        cast_ids = dict.fromkeys(scene.cast_ids)
        characters = [
            ledger.characters[char_id]
            for char_id in cast_ids
            if char_id in ledger.characters
        ]
        gaps = [
            gap
            for gap in self._active_info_gaps(ledger)
            if cast_ids.keys() & gap.holders
            or cast_ids.keys() & gap.misled_targets.keys()
        ]
        return SceneContext(
            book_id=book_id,
            chapter_no=chapter_no,
            scene_no=scene_no,
            scene=scene,
            active_characters=characters,
            active_info_gaps=gaps,
            prev_scene_prose=prev_scene_prose,
            physical_scene_anchor=(
                _last_two_paragraphs(prev_scene_prose) if scene_no > 1 else ""
            ),
            next_scene_head=next_scene_head,
            style_anchor=self._style_anchor_path.read_text(encoding="utf-8-sig"),
        )
