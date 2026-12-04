"""CONSTRAINT: Preflight and prose scanning are deterministic and run offline."""

import re
from typing import NamedTuple

from pydantic import BaseModel

from .models import ChapterPlan, StateLedger


class ValidationResult(BaseModel):
    passed: bool
    errors: list[str]


class PreFlightValidator:
    @staticmethod
    def validate_plan(plan: ChapterPlan, ledger: StateLedger) -> ValidationResult:
        errors: list[str] = []
        scene_count = len(plan.scenes)
        if not 3 <= scene_count <= 4:
            errors.append(f"scenes：需要 3 到 4 个场景，当前有 {scene_count} 个。")
        for index, scene in enumerate(plan.scenes):
            field = f"scenes[{index}]"
            expected_no = index + 1
            if scene.scene_no != expected_no:
                errors.append(
                    f"{field}.scene_no：场次必须从 1 连续编号，此处应为 {expected_no}，"
                    f"当前为 {scene.scene_no}。"
                )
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
