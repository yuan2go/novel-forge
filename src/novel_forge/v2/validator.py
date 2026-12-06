"""CONSTRAINT: Preflight and prose scanning are deterministic and run offline."""

import re
from graphlib import CycleError, TopologicalSorter
from typing import NamedTuple

from pydantic import BaseModel

from .models import BookBlueprint, ChapterPlan, StateLedger


class ValidationResult(BaseModel):
    passed: bool
    errors: list[str]


class BlueprintValidator:
    @staticmethod
    def validate(
        blueprint: BookBlueprint,
        *,
        check_truth_bounds: bool = True,
        require_earlier_arcs: bool = False,
    ) -> ValidationResult:
        errors: list[str] = []
        theme = blueprint.theme
        if (
            len({answer.strip() for answer in theme.opposing_answers if answer.strip()})
            < 2
        ):
            errors.append("theme.opposing_answers：至少需要两个不同的非空答案。")
        if not theme.value_conflicts:
            errors.append("theme.value_conflicts：至少需要一项价值冲突。")

        if not blueprint.world_rules:
            errors.append("world_rules：至少需要一条世界规则。")
        for index, rule in enumerate(blueprint.world_rules):
            for field in ("rule", "cost"):
                if not getattr(rule, field).strip():
                    errors.append(f"world_rules[{index}].{field}：不可为空。")

        if not blueprint.volumes:
            errors.append("volumes：至少需要第 1 卷。")
        volumes = sorted(
            enumerate(blueprint.volumes), key=lambda item: item[1].volume_no
        )
        chapter_ranges: list[tuple[int, int]] = []
        for number, (index, volume) in enumerate(volumes, 1):
            field = f"volumes[{index}]"
            start, end = volume.chapter_start, volume.chapter_end
            if volume.volume_no != number:
                errors.append(f"{field}.volume_no：卷号须从 1 连续编号。")
            if not 1 <= start <= end:
                errors.append(f"{field}.chapter_start：卷章域须为正数且起止有序。")
                continue
            if chapter_ranges and start <= chapter_ranges[-1][1] + 1:
                prior_start, prior_end = chapter_ranges[-1]
                if start <= prior_end:
                    errors.append(f"{field}.chapter_start：卷章域重叠或次序倒置。")
                chapter_ranges[-1] = (min(start, prior_start), max(end, prior_end))
            else:
                chapter_ranges.append((start, end))

        for index, truth in enumerate(blueprint.ground_truths):
            start, end = truth.reveal_window_start, truth.reveal_window_end
            if not 1 <= start <= end or (
                check_truth_bounds
                and not any(
                    first <= start <= end <= last for first, last in chapter_ranges
                )
            ):
                errors.append(
                    f"ground_truths[{index}].reveal_window_start/reveal_window_end："
                    "披露窗须起止有序且完整落在全书有效章域内。"
                )

        for index, character in enumerate(blueprint.characters):
            for field in ("desire", "need", "false_belief"):
                if not getattr(character, field).strip():
                    errors.append(f"characters[{index}].{field}：不可为空。")
            if not any(anchor.strip() for anchor in character.voice_anchors):
                errors.append(
                    f"characters[{index}].voice_anchors：至少需要一条非空锚点。"
                )

        for collection, identity in (
            ("world_rules", "rule_id"),
            ("ground_truths", "truth_id"),
            ("characters", "char_id"),
            ("arcs", "arc_id"),
        ):
            seen: set[str] = set()
            for index, item in enumerate(getattr(blueprint, collection)):
                value = getattr(item, identity)
                if not value.strip() or value in seen:
                    errors.append(
                        f"{collection}[{index}].{identity}：标识须非空且唯一。"
                    )
                seen.add(value)

        arc_order = {
            arc.arc_id: (arc.chapter_start, index)
            for index, arc in enumerate(blueprint.arcs)
        }
        by_volume = {volume.volume_no: volume for volume in blueprint.volumes}
        graph: TopologicalSorter[str] = TopologicalSorter()
        for index, arc in enumerate(blueprint.arcs):
            field = f"arcs[{index}]"
            volume = by_volume.get(arc.volume_no)
            if volume is None or not (
                volume.chapter_start
                <= arc.chapter_start
                <= arc.chapter_end
                <= volume.chapter_end
            ):
                errors.append(
                    f"{field}.chapter_start/chapter_end：弧章域须落在所属卷内。"
                )
            for related in arc.related_arc_ids:
                if related == arc.arc_id:
                    errors.append(
                        f"{field}.related_arc_ids：弧 {arc.arc_id!r} 不可引用自身。"
                    )
                elif related not in arc_order:
                    errors.append(f"{field}.related_arc_ids：弧 {related!r} 不存在。")
                else:
                    graph.add(arc.arc_id, related)
                    if require_earlier_arcs and arc_order[related] >= (
                        arc.chapter_start,
                        index,
                    ):
                        errors.append(
                            f"{field}.related_arc_ids：{related!r} 必须早于 {arc.arc_id!r}。"
                        )
        try:
            graph.prepare()
        except CycleError as error:
            cycle = " → ".join(error.args[1])
            errors.append(f"arcs.related_arc_ids：存在循环依赖 {cycle}。")
        return ValidationResult(passed=not errors, errors=errors)


class PreFlightValidator:
    @staticmethod
    def validate_plan(
        plan: ChapterPlan, ledger: StateLedger, *, enforce_scene_coverage: bool = True
    ) -> ValidationResult:
        errors: list[str] = []
        scene_count = len(plan.scenes)
        if not 3 <= scene_count <= 4:
            errors.append(f"scenes：需要 3 到 4 个场景，当前有 {scene_count} 个。")
        goals: dict[str, int] = {}
        chapter_cast: set[str] = set()
        for index, scene in enumerate(plan.scenes):
            field = f"scenes[{index}]"
            expected_no = index + 1
            if scene.scene_no != expected_no:
                errors.append(
                    f"{field}.scene_no：场次必须从 1 连续编号，此处应为 {expected_no}，"
                    f"当前为 {scene.scene_no}。"
                )
            goal = scene.goal.strip()
            if enforce_scene_coverage and goal in goals:
                errors.append(f"{field}.goal：与 scenes[{goals[goal]}].goal 重复。")
            else:
                goals[goal] = index
            chapter_cast.update(scene.cast_ids)
            allowed = set(scene.allow_dead_cast_ids)
            for cast_index, char_id in enumerate(scene.cast_ids):
                character = ledger.characters.get(char_id)
                if character and character.status == "dead" and char_id not in allowed:
                    errors.append(
                        f"{field}.cast_ids[{cast_index}]：角色 {char_id!r} 已死亡。"
                        f"请移除该角色，或在回忆、验尸等场景中将其加入 {field}.allow_dead_cast_ids。"
                    )

        delta_count = len(plan.planned_deltas)
        if delta_count < 2:
            errors.append(
                f"planned_deltas：至少需要 2 条实质状态变化，当前有 {delta_count} 条。"
            )
        for index, delta in enumerate(plan.planned_deltas):
            if (
                enforce_scene_coverage
                and delta.target_id in ledger.characters
                and delta.target_id not in chapter_cast
            ):
                errors.append(
                    f"planned_deltas[{index}].target_id：角色 {delta.target_id!r} 未在本章出场。"
                )
            if delta.before.strip() == delta.after.strip():
                errors.append(
                    f"planned_deltas[{index}].after：目标 {delta.target_id!r} 的 before 和 after"
                    " 去除首尾空白后相同，请给出变化后的状态。"
                )

        consequence_length = len(plan.inherited_consequence.strip())
        if plan.chapter_no > 1 and consequence_length < 15:
            errors.append(
                "inherited_consequence：第 2 章起需写明上一章留下的具体后果，"
                f"去除首尾空白后至少 15 字，当前为 {consequence_length} 字。"
            )

        current = set(plan.conflict_tags)
        previous = set(ledger.recent_conflict_tags)
        union = current | previous
        if union:
            shared = current & previous
            similarity = len(shared) / len(union)
            if similarity >= 0.7:
                errors.append(
                    f"conflict_tags：与上一章标签的 Jaccard 相似度为 {similarity:.2f}，"
                    f"达到 0.70 上限。重复标签为 {sorted(shared)}，请调整本章冲突结构。"
                )

        return ValidationResult(passed=not errors, errors=errors)


class ClicheHit(NamedTuple):
    line_no: int
    pattern_name: str
    matched_sentence: str


class ClicheScanner:
    patterns = {
        "这一刻明白": re.compile(r"这一刻.{0,8}明白"),
        "命运的齿轮": re.compile(r"命运的齿轮"),
        "眼中闪过一丝": re.compile(r"眼(?:中|底)闪过一丝"),
        "深吸一口气": re.compile(r"深吸(?:了)?一口气"),
        "空气仿佛凝固": re.compile(r"空气(?:仿佛|像是)凝固"),
        "总而言之": re.compile(r"总而言之"),
        "这仅仅是个开始": re.compile(r"这(?:仅仅|只)是一?个开始"),
        "不由自主地": re.compile(r"不由自主地"),
        "嘴角勾起一抹": re.compile(r"嘴角(?:微微)?勾起一抹"),
        "心头一震": re.compile(r"心头(?:猛地)?一震"),
        "时间仿佛静止": re.compile(r"时间(?:仿佛|像是)静止"),
        "倒吸一口凉气": re.compile(r"倒吸(?:了)?一口凉气"),
        "说时迟那时快": re.compile(r"说时迟[，,、\s]*那时快"),
        "仿佛过了一个世纪": re.compile(r"仿佛过了一个世纪"),
    }
    _sentence = re.compile(r"[^。！？!?；;…]+[。！？!?；;…]*")

    @classmethod
    def scan(cls, prose: str) -> list[ClicheHit]:
        hits: list[ClicheHit] = []
        for line_no, line in enumerate(prose.splitlines(), start=1):
            for sentence in cls._sentence.findall(line):
                matches = []
                for name, pattern in cls.patterns.items():
                    match = pattern.search(sentence)
                    if match:
                        matches.append((match.start(), name))
                for _, name in sorted(matches):
                    hits.append(ClicheHit(line_no, name, sentence.strip()))
        return hits
