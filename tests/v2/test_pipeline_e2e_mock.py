import json

import pytest

from novel_forge.v2.cli import _JsonTransportClient, main, make_parser
from novel_forge.v2.llm_port import FakeLLMClient
from novel_forge.v2.models import (
    ChapterPlan,
    InformationGap,
    LedgerPatch,
    SceneCard,
    StateDelta,
)
from novel_forge.v2.pipeline import ChapterPipeline
from novel_forge.v2.storage import InMemoryStoryStore

BOOK = "白沙渡"


def plan_for(chapter):
    return ChapterPlan(
        chapter_no=chapter,
        title_candidate=f"水痕 {chapter}",
        inherited_consequence="上一章的铁链被拉紧后，木箱在守卫面前浮出水面。",
        core_conflict="抢在封闸前取回箱里的账簿",
        conflict_tags=[f"变化-{chapter}"],
        scenes=[
            SceneCard(
                scene_no=n,
                location="渡口",
                cast_ids=[],
                goal="取到铁链",
                obstacle="桥板松动",
                turn="浮标被扯低",
                concrete_details=["赤铜锁"],
                exit_state="船已系牢",
            )
            for n in (1, 2, 3)
        ],
        planned_deltas=[
            StateDelta(
                dimension="resource",
                target_id=f"绳索-{n}",
                before="未系",
                after="系住",
                irreversible_reason="守卫已封缆",
            )
            for n in (1, 2)
        ],
        ending_hook_type="实物",
        ending_hook_final_beat="第二个箱子浮出水面。",
    )


def test_three_chapters_manual_edit_patch_information_gap_export_and_rollback(tmp_path):
    workspace = tmp_path / "workspace"
    store = InMemoryStoryStore(workspace)
    brief = tmp_path / "brief.md"
    brief.write_text(
        "# 世界规则\n闸门白天开放。\n# 卷纲目标\n找回渡口账簿。", encoding="utf-8"
    )
    anchor = tmp_path / "style.md"
    anchor.write_text("有人把铜锁推过桌面。\n", encoding="utf-8")
    gap = InformationGap(
        gap_id="真相",
        fact_truth="箱锁被掉包",
        holders=["船工"],
        misled_targets={"守门人": "箱里是粮"},
        stakes="谁可过闸",
        status="active",
        introduced_chapter=1,
    )
    partial = gap.model_copy(
        update={"status": "partially_exposed", "holders": ["船工", "守门人"]}
    )
    resolved = partial.model_copy(update={"status": "resolved", "misled_targets": {}})
    tail = "　他把铜锁推向岸边。"
    chapter_one = "前段文字" * 400 + "\n" + tail
    audit = {
        "issues": [
            {
                "severity": "critical_continuity",
                "category": "knowledge",
                "scene_no": 1,
                "excerpt": "铜锁",
                "suggestion": "核对知情顺序。",
            }
        ]
    }
    fake = FakeLLMClient(
        responses_by_stage={
            "story_planning": [plan_for(n).model_dump_json() for n in (1, 2, 3)],
            "scene_writing": [
                f"接力正文 {n}。"
                + (plan_for(1).ending_hook_final_beat if n in {2, 5, 6, 9} else "")
                for n in range(10)
            ],
            "scene_patching": "改写后，船工藏起铜锁。",
            "prose_polishing": [chapter_one, "锁眼留着盐霜。", "推起闸板的是守门人。"],
            "continuity_audit": [json.dumps(audit), '{"issues":[]}', '{"issues":[]}'],
            "delta_extraction": [
                LedgerPatch(
                    new_info_gaps=[gap], chapter_conflict_tags=["变化-1"]
                ).model_dump_json(),
                LedgerPatch(
                    info_gap_updates={gap.gap_id: partial},
                    chapter_conflict_tags=["变化-2"],
                ).model_dump_json(),
                LedgerPatch(
                    info_gap_updates={gap.gap_id: resolved},
                    chapter_conflict_tags=["变化-3"],
                ).model_dump_json(),
            ],
        }
    )
    assert (
        main(["init", BOOK, str(brief), "--style-anchor", str(anchor)], store=store)
        == 0
    )
    assert store.get_ledger(BOOK).volume_arc_goal == "找回渡口账簿。"

    def confirm(prompt):
        assert "ch01_plan.json" in prompt
        path = workspace / BOOK / "ch01_plan.json"
        current = json.loads(path.read_text(encoding="utf-8"))
        current["title_candidate"] = "人工确认的标题"
        path.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
        return ""

    assert main(["run", BOOK, "1"], store=store, llm=fake, input_fn=confirm) == 0
    assert store.is_plan_human_approved(BOOK, 1)
    assert store.get_latest_plan(BOOK, 1).title_candidate == "人工确认的标题"
    assert store.get_ledger(BOOK, 1).info_gaps[gap.gap_id] == gap
    assert (
        store.get_chapter_artifact(BOOK, 1).audit_issues[0].severity
        == "critical_continuity"
    )
    scene_calls = [call for call in fake.calls if call[-1] == "scene_writing"]
    assert anchor.read_text(encoding="utf-8") in scene_calls[0][1]

    pipeline = ChapterPipeline(store, fake)
    pipeline.plan(BOOK, 2)
    planner_call = [call for call in fake.calls if call[-1] == "story_planning"][-1]
    assert (
        f"<previous_chapter_tail>\n{tail}\n</previous_chapter_tail>" in planner_call[1]
    )
    assert "前段文字" not in planner_call[1]
    pipeline.draft(BOOK, 2, reread=False)
    draft = pipeline.patch_scene(BOOK, 2, 2, "把铜锁藏起来")
    assert draft.version == 2
    assert store.get_scene_draft(BOOK, 2, 3).stale
    assert store.get_latest_working_prose(BOOK, 2) is None
    with pytest.raises(ValueError, match="已失效"):
        pipeline.finalize(BOOK, 2)
    drafts = pipeline.draft(BOOK, 2, reread=False, from_scene_no=3)
    assert drafts[1] == draft and not drafts[2].stale
    assert pipeline.finalize(BOOK, 2).info_gaps[gap.gap_id] == partial

    def no_pause(prompt):
        pytest.fail(f"--auto paused: {prompt}")

    assert (
        main(["run", BOOK, "3", "--auto"], store=store, llm=fake, input_fn=no_pause)
        == 0
    )
    assert store.get_ledger(BOOK, 3).info_gaps[gap.gap_id] == resolved
    count = len(fake.calls)
    assert pipeline.finalize(BOOK, 3).current_chapter == 3
    assert len(fake.calls) == count
    out = tmp_path / "out"
    assert main(["export", BOOK, str(out)], store=store) == 0
    manuscript = (out / "manuscript.md").read_text(encoding="utf-8")
    assert all(
        prose in manuscript
        for prose in (tail, "锁眼留着盐霜。", "推起闸板的是守门人。")
    )
    export = json.loads((out / "chapter-workspaces.json").read_text(encoding="utf-8"))
    assert [row["chapter_number"] for row in export] == [1, 2, 3]
    assert all(
        row["acceptance"] is None and row["run"]["command"]["chapter_plan_content_hash"]
        for row in export
    )
    assert (out / "chapter-3-candidate.txt").is_file()

    assert main(["rollback", BOOK, "1"], store=store) == 0
    assert store.get_ledger(BOOK).info_gaps[gap.gap_id] == gap
    assert store.get_latest_plan(BOOK, 3) is None
    assert store.get_scene_drafts(BOOK, 2) == []
    assert store.get_chapter_artifact(BOOK, 3) is None
    assert not (workspace / BOOK / "ch03_plan.json").exists()


def test_legacy_brief_and_parser(tmp_path):
    store = InMemoryStoryStore(tmp_path / "workspace")
    brief = tmp_path / "brief.json"
    brief.write_text(
        json.dumps(
            {
                "idea": "找回货单",
                "constraints": ["夜里封桥"],
                "source_boundaries": ["仅本书素材"],
            }
        ),
        encoding="utf-8",
    )
    style = tmp_path / "anchor.md"
    style.write_text("门边挂了一只旧灯笼。", encoding="utf-8")
    ledger = ChapterPipeline(store, FakeLLMClient()).init_book(BOOK, brief, style)
    assert (ledger.current_chapter, ledger.volume_arc_goal) == (0, "找回货单")
    assert ledger.world_rules_summary == "夜里封桥\n仅本书素材"
    options = make_parser().parse_args(
        ["patch-scene", BOOK, "2", "3", "--cascade", "--instruction", "保留钩子"]
    )
    assert (
        options.chapter_no,
        options.scene_no,
        options.cascade,
        options.instruction,
    ) == (2, 3, True, "保留钩子")
    assert not make_parser().parse_args(["run", BOOK, "2"]).auto


def test_cli_explains_missing_database(monkeypatch, capsys):
    monkeypatch.delenv("NOVEL_FORGE_DATABASE_URL", raising=False)
    assert main(["export", BOOK, "out"]) == 1
    error = capsys.readouterr().err
    assert "NOVEL_FORGE_DATABASE_URL" in error and "compose.postgres-test.yml" in error


def test_cli_prose_transport_uses_json_envelope_without_changing_prose():
    fake = FakeLLMClient(['{"prose":"船靠岸了。\\n"}'])
    response = _JsonTransportClient(fake).complete(
        "写作",
        "前文",
        temperature=0.45,
        stage="scene_writing",
    )
    assert response.text == "船靠岸了。\n"
    assert fake.calls[0][3] is True
    assert '"prose"' in fake.calls[0][0]


def test_cli_refuses_real_dispatch_without_an_authority_binder(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.delenv("NOVEL_FORGE_V2_REQUEST_BINDER", raising=False)
    store = InMemoryStoryStore(tmp_path / "workspace")
    assert main(["plan", BOOK, "1"], store=store) == 1
    assert "NOVEL_FORGE_V2_REQUEST_BINDER" in capsys.readouterr().err
