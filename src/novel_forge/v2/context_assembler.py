"""CONSTRAINT: V2 stage context exposes only the frozen blueprint fields each stage needs."""

import re
from dataclasses import dataclass
from pathlib import Path

from .blueprint import merge_volume_arc_freezes
from .models import (
    CLOSURE_MODES,
    BookBlueprint,
    ChapterMode,
    ChapterPlan,
    CharacterState,
    InformationGap,
    OpenHook,
    SceneCard,
    StateDelta,
    StateLedger,
    StoryTruth,
)
from .pacing import arc_emotions, arcs_for_chapter
from .storage import StoryStore

_HOOK_ORDER = {"immediate": 0, "arc": 1, "long_term": 2}
_STYLE_ANCHOR = (
    Path(__file__).resolve().parents[3] / "config" / "v2_lean" / "style_anchor.md"
)


def frozen_blueprint_for_ledger(
    store: StoryStore, ledger: StateLedger
) -> BookBlueprint | None:
    record = (
        store.get_latest_frozen_blueprint(
            ledger.book_id, blueprint_sha256=ledger.blueprint_sha256
        )
        if ledger.blueprint_sha256 is not None
        else store.get_latest_frozen_blueprint(ledger.book_id)
    )
    if record is not None:
        blueprint, manifest = record
        return merge_volume_arc_freezes(
            blueprint,
            store.get_volume_arc_freezes(ledger.book_id),
            manifest.blueprint_sha256,
        )
    if ledger.blueprint_sha256 is not None:
        raise LookupError(f"找不到账本绑定的冻结蓝图 {ledger.blueprint_sha256}。")
    return None


def prop_ownership(ledger: StateLedger) -> dict[str, object]:
    if not ledger.props:
        return {}
    return {
        "【关键道具唯一归属表】": {
            key: {
                "name": prop.name,
                **(
                    {"holder_id": prop.holder_id}
                    if prop.holder_id
                    else {"location": prop.location}
                ),
                "condition": prop.condition,
            }
            for key, prop in sorted(ledger.props.items())
        }
    }


def _unrevealed_truths(blueprint: BookBlueprint, chapter_no: int) -> list[StoryTruth]:
    return [
        truth
        for truth in blueprint.ground_truths
        if truth.early_leak_forbidden and chapter_no < truth.reveal_window_start
    ]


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
    blueprint_slice: dict[str, object] | None = None

    expected_chapter_mode: ChapterMode = "escalation"
    expected_payoffs: tuple[str, ...] = ()
    previous_committed_prose: str = ""

    @property
    def volume_arc_goal(self) -> str:
        if self.blueprint_slice is not None:
            goal = self.blueprint_slice["volume_goal"]
            if isinstance(goal, str):
                return goal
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
    blueprint_slice: dict[str, object] | None = None
    prop_table: dict[str, object] | None = None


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
        previous_committed_prose = ""
        for previous_chapter in range(max(1, chapter_no - 3), chapter_no):
            artifact = self._store.get_chapter_artifact(book_id, previous_chapter)
            if artifact is None:
                continue
            if previous_chapter == chapter_no - 1 and artifact.status == "committed":
                previous_committed_prose = artifact.polished_prose or ""
            if artifact.committed_deltas:
                deltas.extend(artifact.committed_deltas)
                delta_chapters.append(previous_chapter)
        gaps = self._active_info_gaps(ledger)
        blueprint = frozen_blueprint_for_ledger(self._store, ledger)
        blueprint_slice = None
        mode: ChapterMode = "escalation"
        payoffs: list[str] = []
        if blueprint is not None:
            forbidden = _unrevealed_truths(blueprint, chapter_no)
            gaps = self._visible_gaps(gaps, forbidden)
            active_ids = {char.char_id for char in active_characters}
            volume = next(
                (
                    item
                    for item in blueprint.volumes
                    if item.chapter_start <= chapter_no <= item.chapter_end
                ),
                None,
            )
            arcs = arcs_for_chapter(blueprint, chapter_no)
            mode = next(
                (arc.chapter_mode for arc in arcs if arc.chapter_mode), "escalation"
            )
            if volume is not None and chapter_no == volume.chapter_end:
                mode = (
                    "finale"
                    if chapter_no == max(v.chapter_end for v in blueprint.volumes)
                    else "volume_climax"
                )
            payoffs = [payoff for arc in arcs for payoff in arc.mandatory_payoffs]
            if mode in CLOSURE_MODES:
                if volume is not None:
                    payoffs.extend(volume.turning_points)
                payoffs.extend(arc.goal for arc in arcs)
            if mode == "finale":
                resolved = {
                    *(
                        gap.gap_id
                        for gap in ledger.info_gaps.values()
                        if gap.status == "resolved"
                    ),
                    *(
                        truth_id
                        for entry in ledger.archived_chronicle
                        for truth_id in entry.resolved_truth_ids
                    ),
                }
                payoffs.extend(
                    f"清算真相 {truth.truth_id}：{truth.truth}"
                    for truth in blueprint.ground_truths
                    if truth.truth_id not in resolved and truth not in forbidden
                )
                payoffs.extend(
                    f"兑现价值冲突：{conflict.choice}，代价：{conflict.cost}，张力：{conflict.thematic_tension}"
                    for conflict in blueprint.theme.value_conflicts
                )
            blueprint_slice = {
                "theme": blueprint.theme.model_dump(mode="json"),
                "volume_goal": volume.volume_goal if volume is not None else None,
                "arcs": [arc.model_dump(mode="json") for arc in arcs],
                "reveal_allowed": [
                    truth.model_dump(mode="json")
                    for truth in blueprint.ground_truths
                    if truth.reveal_window_start
                    <= chapter_no
                    <= truth.reveal_window_end
                ],
                "early_leak_forbidden": [
                    truth.model_dump(mode="json") for truth in forbidden
                ],
                "character_arcs": {
                    char.char_id: char.model_dump(
                        include={"desire", "need", "false_belief"}
                    )
                    for char in blueprint.characters
                    if char.char_id in active_ids
                },
                "pacing_guidance": ledger.pacing_history[-1].pacing_guidance
                if ledger.pacing_history
                else [],
            }
        return PlanningContext(
            book_id=book_id,
            chapter_no=chapter_no,
            ledger=ledger,
            previous_chapter_tail=extract_tail_prose(previous or ""),
            active_characters=active_characters,
            active_info_gaps=gaps,
            open_hooks=open_hooks,
            recent_deltas=deltas,
            recent_delta_chapters=delta_chapters,
            blueprint_slice=blueprint_slice,
            expected_chapter_mode=mode,
            previous_committed_prose=previous_committed_prose,
            expected_payoffs=tuple(
                dict.fromkeys(payoff.strip() for payoff in payoffs if payoff.strip())
            ),
        )

    @staticmethod
    def _visible_gaps(
        gaps: list[InformationGap], forbidden: list[StoryTruth]
    ) -> list[InformationGap]:
        forbidden_ids = {truth.truth_id for truth in forbidden}
        forbidden_text = {truth.truth for truth in forbidden}
        return [
            gap
            for gap in gaps
            if gap.gap_id not in forbidden_ids and gap.fact_truth not in forbidden_text
        ]

    def build_auditor_slice(
        self, ledger: StateLedger, chapter_no: int, plan: ChapterPlan | None = None
    ) -> dict[str, object] | None:
        constraints = prop_ownership(ledger)
        blueprint = frozen_blueprint_for_ledger(self._store, ledger)
        if blueprint is not None:
            constraints.update(
                {
                    "world_rules": [
                        rule.model_dump(mode="json") for rule in blueprint.world_rules
                    ],
                    "early_leak_forbidden": [
                        truth.model_dump(mode="json")
                        for truth in _unrevealed_truths(blueprint, chapter_no)
                    ],
                }
            )
        if plan is not None and plan.chapter_mode in CLOSURE_MODES:
            constraints["收官必兑现清单"] = plan.mandatory_payoffs
        return constraints or None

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
        blueprint = frozen_blueprint_for_ledger(self._store, ledger)
        blueprint_slice = None
        if blueprint is not None:
            gaps = self._visible_gaps(gaps, _unrevealed_truths(blueprint, chapter_no))
            blueprint_slice = {
                "voice_anchors": {
                    char.char_id: char.voice_anchors
                    for char in blueprint.characters
                    if char.char_id in cast_ids
                },
                "arc_emotions": arc_emotions(blueprint, chapter_no),
            }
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
            blueprint_slice=blueprint_slice,
            prop_table=prop_ownership(ledger) or None,
        )
