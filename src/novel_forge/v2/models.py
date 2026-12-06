"""INVARIANT: Ledger snapshots and chapter plans use typed, serializable contracts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ChapterMode = Literal["setup", "escalation", "reversal", "volume_climax", "finale"]
CLOSURE_MODES = frozenset({"volume_climax", "finale"})
CLOSURE_HOOKS = frozenset({"volume_closure", "series_finale"})

ChapterStatus = Literal["planned", "drafted", "polished", "committed"]


class ValueConflict(BaseModel):
    choice: str
    cost: str
    thematic_tension: str


class ThemeContract(BaseModel):
    thematic_question: str
    opposing_answers: list[str]
    value_conflicts: list[ValueConflict]


class WorldRule(BaseModel):
    rule_id: str
    rule: str
    cost: str
    exception: str


class StoryTruth(BaseModel):
    truth_id: str
    truth: str
    reveal_window_start: int
    reveal_window_end: int
    early_leak_forbidden: bool = True


class CharacterBlueprint(BaseModel):
    char_id: str
    name: str
    role: str
    voice_anchors: list[str]
    desire: str
    need: str
    false_belief: str
    arc_direction: str
    initial_location: str
    initial_resources: list[str] = Field(default_factory=list)
    initial_relationships: dict[str, str] = Field(default_factory=dict)


class VolumeBlueprint(BaseModel):
    volume_no: int
    title: str
    chapter_start: int
    chapter_end: int
    volume_goal: str
    turning_points: list[str]


class NarrativeArcSegment(BaseModel):
    arc_id: str
    name: str
    volume_no: int
    chapter_start: int
    chapter_end: int
    goal: str
    emotion_curve: list[str]
    arc_cadence: str
    related_arc_ids: list[str] = Field(default_factory=list)
    chapter_mode: ChapterMode | None = None
    mandatory_payoffs: list[str] = Field(default_factory=list)


class PropState(BaseModel):
    prop_id: str
    name: str
    holder_id: str | None = None
    location: str | None = None
    condition: str = "完好"
    last_changed_chapter: int = Field(default=0, ge=0)

    @field_validator("holder_id", "location")
    @classmethod
    def _clean_position(cls, value: str | None) -> str | None:
        return (value.strip() or None) if value is not None else None

    @model_validator(mode="after")
    def _require_position(self) -> "PropState":
        if self.holder_id is not None:
            self.location = None
        elif self.location is None:
            raise ValueError("道具须有唯一持有者或明确地点。")
        return self


class PropPatch(BaseModel):
    prop_id: str
    name: str | None = None
    holder_id: str | None = None
    location: str | None = None
    condition: str | None = None
    transfer_evidence: str = ""


class BookBlueprint(BaseModel):
    book_id: str
    title: str
    schema_version: str = "2.1"
    theme: ThemeContract
    world_rules: list[WorldRule]
    ground_truths: list[StoryTruth]
    characters: list[CharacterBlueprint]
    volumes: list[VolumeBlueprint]
    arcs: list[NarrativeArcSegment]
    key_props: list[PropState] = Field(default_factory=list)


class FrozenBlueprintManifest(BaseModel):
    book_id: str
    freeze_id: str
    blueprint_sha256: str
    frozen_at: str
    blueprint_path: str


class VolumeArcFreeze(BaseModel):
    book_id: str
    volume_no: int = Field(ge=1)
    freeze_id: str
    arcs_sha256: str
    arcs: list[NarrativeArcSegment]
    calibrated_truth_windows: list[dict] = Field(default_factory=list)
    frozen_at: str
    base_blueprint_sha256: str | None = None
    based_on_chapter: int | None = Field(default=None, ge=0)


class ChronicleEntry(BaseModel):
    volume_no: int
    chapter_range: str
    summary: str = Field(max_length=200)
    resolved_truth_ids: list[str] = Field(default_factory=list)
    archived_hook_ids: list[str] = Field(default_factory=list)


class PacingObservation(BaseModel):
    chapter_no: int
    scene_count: int
    cast_ids: list[str]
    two_person_loop_streak: int
    conflict_tags: list[str]
    pacing_guidance: list[str]
    absent_core_chars: dict[str, int] = Field(default_factory=dict)
    repeated_tactics: list[str] = Field(default_factory=list)


class CharacterState(BaseModel):
    char_id: str
    name: str
    status: Literal["alive", "injured", "captured", "missing", "dead"]
    location: str
    current_goal: str
    resources: list[str] = Field(default_factory=list)
    relationships: dict[str, str] = Field(default_factory=dict)
    last_seen_chapter: int = Field(ge=0)


class InformationGap(BaseModel):
    gap_id: str
    fact_truth: str
    holders: list[str] = Field(default_factory=list)
    misled_targets: dict[str, str] = Field(default_factory=dict)
    stakes: str
    status: Literal["active", "partially_exposed", "resolved"]
    introduced_chapter: int = Field(ge=0)
    last_changed_chapter: int | None = Field(default=None, ge=0)


class OpenHook(BaseModel):
    hook_id: str
    description: str
    urgency: Literal["immediate", "arc", "long_term"]
    status: Literal["open", "paid_off", "expired"]
    introduced_chapter: int = Field(ge=0)
    due_by_chapter: int | None = None
    last_changed_chapter: int | None = Field(default=None, ge=0)


class StateDelta(BaseModel):
    dimension: Literal[
        "resource", "relationship", "information_gap", "threat", "location", "status"
    ]
    target_id: str
    before: str
    after: str
    irreversible_reason: str


class StateLedger(BaseModel):
    book_id: str
    current_chapter: int = Field(ge=0)
    world_rules_summary: str = Field(max_length=1500)
    volume_arc_goal: str
    characters: dict[str, CharacterState] = Field(default_factory=dict)
    info_gaps: dict[str, InformationGap] = Field(default_factory=dict)
    open_hooks: dict[str, OpenHook] = Field(default_factory=dict)
    recent_conflict_tags: list[str] = Field(
        default_factory=list,
        description="本快照所对应章节的冲突标签。历史标签按快照分章保存。",
    )
    blueprint_sha256: str | None = None
    pacing_history: list[PacingObservation] = Field(default_factory=list)
    archived_chronicle: list[ChronicleEntry] = Field(default_factory=list)
    recent_tactics: list[str] = Field(default_factory=list)
    tactics_history: dict[int, list[str]] = Field(default_factory=dict)
    props: dict[str, PropState] = Field(default_factory=dict)


class SceneCard(BaseModel):
    scene_no: int = Field(ge=1, le=4)
    location: str
    cast_ids: list[str]
    allow_dead_cast_ids: list[str] = Field(default_factory=list)
    goal: str
    obstacle: str
    turn: str
    concrete_details: list[str]
    exit_state: str
    target_chars: int = 900


class ChapterPlan(BaseModel):
    chapter_no: int = Field(ge=1)
    title_candidate: str
    inherited_consequence: str
    core_conflict: str
    conflict_tags: list[str]
    scenes: list[SceneCard]
    planned_deltas: list[StateDelta]
    ending_hook_type: str = Field(
        description="连载悬念保留既有类型。卷末结算用 volume_closure，全书终局用 series_finale。"
    )
    ending_hook_final_beat: str
    chapter_mode: ChapterMode = "escalation"
    mandatory_payoffs: list[str] = Field(default_factory=list)
    tactics_used: list[str] = Field(default_factory=list)


class SceneDraft(BaseModel):
    scene_no: int = Field(ge=1, le=4)
    prose: str
    version: int = Field(ge=1)
    stale: bool = False


class AuditIssue(BaseModel):
    severity: Literal["info", "warn", "critical_continuity"]
    category: str
    scene_no: int | None = None
    excerpt: str
    suggestion: str

    @field_validator("scene_no", mode="before")
    @classmethod
    def _usable_scene_number(cls, value: object) -> int | None:
        return value if type(value) is int else None


class AuditRepair(BaseModel):
    auto_patched_scenes: list[int] = Field(default_factory=list)
    warnings: list[AuditIssue] = Field(default_factory=list)


class SceneSkeleton(BaseModel):
    scene_no: int = Field(ge=1, le=4)
    location: str
    cast_ids: list[str]
    entry_physical_state: str
    physical_blocking: str
    key_dialogue_beats: list[str] = Field(min_length=2, max_length=4)
    exit_physical_state: str


class ChapterSkeleton(BaseModel):
    chapter_no: int = Field(ge=1)
    scenes: list[SceneSkeleton]
    version: int = Field(default=1, ge=1)
    audit_issues: list[AuditIssue] = Field(default_factory=list)


class CharacterPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["alive", "injured", "captured", "missing", "dead"] | None = None
    location: str | None = None
    current_goal: str | None = None
    last_seen_chapter: int | None = Field(default=None, ge=0)
    resources_add: list[str] = Field(default_factory=list)
    resources_remove: list[str] = Field(default_factory=list)
    relationships_upsert: dict[str, str] = Field(default_factory=dict)


class LedgerPatch(BaseModel):
    character_updates: dict[str, CharacterPatch | CharacterState] = Field(
        default_factory=dict
    )
    new_characters: list[CharacterState] = Field(default_factory=list)
    info_gap_updates: dict[str, InformationGap] = Field(default_factory=dict)
    new_info_gaps: list[InformationGap] = Field(default_factory=list)
    hook_updates: dict[str, OpenHook] = Field(default_factory=dict)
    new_hooks: list[OpenHook] = Field(default_factory=list)
    committed_deltas: list[StateDelta] = Field(default_factory=list)
    chapter_conflict_tags: list[str] = Field(default_factory=list)
    chapter_tactics: list[str] = Field(default_factory=list)
    prop_updates: list[PropPatch] = Field(default_factory=list)


class ChapterArtifact(BaseModel):
    status: ChapterStatus
    raw_prose: str | None = None
    polished_prose: str | None = None
    audit_issues: list[AuditIssue] = Field(default_factory=list)
    auto_repair: AuditRepair | None = None
    committed_deltas: list[StateDelta] = Field(default_factory=list)
