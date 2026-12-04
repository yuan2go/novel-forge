"""CONSTRAINT: CLI model calls must use a configured, admitted Provider request binder."""

import argparse
import importlib
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel

from .llm_port import (
    ExistingProviderLLMAdapter,
    LLMClient,
    LLMResponse,
    parse_json_strict,
)
from .pipeline import DEFAULT_CONFIG, ChapterPipeline
from .storage import PostgresStoryStore, StoryStore

_MODEL_STEPS = {"plan", "draft", "patch-scene", "finalize", "run"}


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Novel Forge V2 chapter workflow")
    parser.add_argument("--workspace-dir", type=Path, default=Path("workspace"))
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("init")
    command.add_argument("book_id")
    command.add_argument("brief_path", type=Path)
    command.add_argument("--style-anchor", type=Path, required=True)
    for name in ("plan", "draft", "patch-scene", "finalize", "run", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("book_id")
        command.add_argument("chapter_no", type=int)
        if name == "draft":
            command.add_argument("--from-scene", type=int, default=1)
            command.add_argument("--auto", action="store_true")
        if name == "patch-scene":
            command.add_argument("scene_no", type=int)
            command.add_argument("--instruction", default="")
            command.add_argument("--cascade", action="store_true")
        if name == "run":
            command.add_argument("--auto", action="store_true")
    command = commands.add_parser("export")
    command.add_argument("book_id")
    command.add_argument("out_dir", type=Path)
    return parser


class _ProseResponse(BaseModel):
    prose: str


class _JsonTransportClient:
    """COMPATIBILITY: Existing OpenAI and DeepSeek transports return JSON objects."""

    def __init__(self, adapter: ExistingProviderLLMAdapter) -> None:
        self._adapter = adapter
        self.provider = adapter.provider

    def complete(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool = False,
        stage: str = "",
    ) -> LLMResponse:
        if json_mode:
            return self._adapter.complete(
                system,
                user,
                temperature=temperature,
                json_mode=True,
                stage=stage,
            )
        response = self._adapter.complete(
            system
            + '\n传输格式为 JSON 对象。将要求的完整正文放在字符串字段 "prose" 中。',
            user,
            temperature=temperature,
            json_mode=True,
            stage=stage,
        )
        return replace(
            response, text=parse_json_strict(response.text, _ProseResponse).prose
        )


def _provider_client(store: StoryStore) -> LLMClient:
    from novel_forge.modules.provider_control.composition import (
        build_provider_adapter_registry,
    )

    reference = os.environ.get("NOVEL_FORGE_V2_REQUEST_BINDER", "").strip()
    module_name, separator, attribute = reference.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError(
            "请将 NOVEL_FORGE_V2_REQUEST_BINDER 设为已获准的 Provider 请求绑定器 module:callable。"
            "绑定器须提供原有 ProviderInvocationRequest 和准入回执。"
        )
    binder = getattr(importlib.import_module(module_name), attribute, None)
    if not callable(binder):
        raise ValueError("NOVEL_FORGE_V2_REQUEST_BINDER 必须解析为可调用对象。")
    provider = (
        (
            os.environ.get("NOVEL_FORGE_PLANNING_PROVIDER")
            or os.environ.get("NOVEL_FORGE_MODEL_PROVIDER")
            or ""
        )
        .strip()
        .lower()
    )
    if provider not in {"openai", "deepseek"}:
        raise ValueError(
            "请将 NOVEL_FORGE_PLANNING_PROVIDER 或 NOVEL_FORGE_MODEL_PROVIDER 设为 openai 或 deepseek。"
        )
    registry = build_provider_adapter_registry(
        environment=os.environ.get("NOVEL_FORGE_ENVIRONMENT", "development"),
        provider_ids={provider},
    )
    return _JsonTransportClient(
        ExistingProviderLLMAdapter(registry.resolve(provider), binder, store=store)
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    store: StoryStore | None = None,
    llm: LLMClient | None = None,
    input_fn: Callable[[str], str] = input,
) -> int:
    args = make_parser().parse_args(argv)
    try:
        if store is None:
            dsn = os.environ.get("NOVEL_FORGE_DATABASE_URL", "").strip()
            if not dsn:
                raise ValueError(
                    "请设置 NOVEL_FORGE_DATABASE_URL 指向 PostgreSQL。"
                    "可先设置 NOVEL_FORGE_POSTGRES_TEST_DATABASE 和 NOVEL_FORGE_QUALIFICATION_RUN_ID，"
                    "再运行 docker compose -f compose.postgres-test.yml up -d --wait，"
                    "通过 docker compose -f compose.postgres-test.yml port authority-postgres-test 5432 查看端口。"
                )
            store = PostgresStoryStore(dsn, args.workspace_dir)
        store.ensure_schema()
        if args.command in _MODEL_STEPS and llm is None:
            llm = _provider_client(store)
        pipeline = ChapterPipeline(store, llm, config_dir=args.config_dir)
        book_id = args.book_id
        match args.command:
            case "init":
                pipeline.init_book(book_id, args.brief_path, args.style_anchor)
                print(f"{book_id} 已初始化第 0 章。")
            case "plan":
                plan = pipeline.plan(book_id, args.chapter_no)
                print(plan.model_dump_json(indent=2))
            case "draft":
                drafts = pipeline.draft(
                    book_id,
                    args.chapter_no,
                    reread=not args.auto,
                    from_scene_no=args.from_scene,
                )
                print(f"第 {args.chapter_no} 章已保存 {len(drafts)} 场草稿。")
            case "patch-scene":
                draft = pipeline.patch_scene(
                    book_id,
                    args.chapter_no,
                    args.scene_no,
                    args.instruction,
                    cascade=args.cascade,
                )
                print(f"第 {draft.scene_no} 场已保存第 {draft.version} 版。")
            case "finalize":
                ledger = pipeline.finalize(book_id, args.chapter_no)
                print(f"第 {ledger.current_chapter} 章已入账。")
            case "run":
                existing = store.get_chapter_artifact(book_id, args.chapter_no)
                if existing is None or existing.status != "committed":
                    if store.get_latest_plan(book_id, args.chapter_no) is None:
                        pipeline.plan(book_id, args.chapter_no)
                    if not args.auto:
                        mirror = (
                            Path(args.workspace_dir)
                            if store.workspace_dir is None
                            else store.workspace_dir
                        )
                        path = mirror / book_id / f"ch{args.chapter_no:02d}_plan.json"
                        input_fn(f"请检查或编辑 {path}，按回车后重读规划并开始写作。")
                    pipeline.draft(book_id, args.chapter_no, reread=not args.auto)
                ledger = pipeline.finalize(book_id, args.chapter_no)
                print(f"第 {ledger.current_chapter} 章已入账。")
            case "rollback":
                pipeline.rollback(book_id, args.chapter_no)
                print(f"已回退到第 {args.chapter_no} 章。")
            case "export":
                print(pipeline.export_book(book_id, args.out_dir))
    except (
        ValueError,
        LookupError,
        RuntimeError,
        ImportError,
        OSError,
        EOFError,
    ) as error:
        print(f"未完成：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
