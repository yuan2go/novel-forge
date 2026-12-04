"""CONSTRAINT: Real model calls use the existing Provider admission boundary."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from time import perf_counter
from typing import TYPE_CHECKING, Protocol, TypeVar
from uuid import uuid4

from pydantic import BaseModel, JsonValue

if TYPE_CHECKING:
    from novel_forge.modules.provider_control.contracts import ProviderInvocationRequest
    from novel_forge.modules.provider_control.registry import ProviderAdapterV2

    from .storage import StoryStore


@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    latency_ms: float


class LLMClient(Protocol):
    def complete(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool = False,
        stage: str = "",
    ) -> LLMResponse: ...


_Model = TypeVar("_Model", bound=BaseModel)
_FENCED_JSON = re.compile(
    r"^[ \t]*\x60{3}(?:json)?[ \t]*\r?\n(.*?)^[ \t]*\x60{3}[ \t]*\r?$",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_JSON_START = re.compile(r'\{|\[(?=\s*(?:"|[\[\]{}]|-?\d|true\b|false\b|null\b))')


def _unique_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 字段重复 {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError(f"JSON 不允许非有限数值 {value}")


_JSON_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_object, parse_constant=_reject_constant
)


def parse_json_strict(raw_text: str, model_cls: type[_Model]) -> _Model:
    source = raw_text.removeprefix("\ufeff").strip()
    fenced = _FENCED_JSON.findall(source)
    if len(fenced) > 1:
        raise ValueError("只允许一个 JSON 输出")
    if fenced:
        source = fenced[0].strip()
        _JSON_DECODER.decode(source)
        return model_cls.model_validate_json(source, strict=True)

    try:
        _JSON_DECODER.decode(source)
    except json.JSONDecodeError:
        match = _JSON_START.search(source)
        if match is None:
            raise
        _, end = _JSON_DECODER.raw_decode(source, match.start())
        if source[end:].lstrip().startswith(("]", "}")):
            raise ValueError("JSON 输出包含多余的闭合符号")
        if _JSON_START.search(source, end):
            raise ValueError("只允许一个 JSON 输出")
        source = source[match.start() : end]
    return model_cls.model_validate_json(source, strict=True)


def text_digest(text: str) -> str:
    return "sha256:" + sha256(text.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class _CallTrace:
    store: StoryStore
    book_id: str
    chapter_no: int
    trace_id: str
    metadata: dict[str, JsonValue]
    recorded: bool = False
    provider: str = "llm_port"
    model: str = "unknown"

    def record_call(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool,
        stage: str,
        provider: str,
        response: LLMResponse | None = None,
        evidence: dict[str, JsonValue] | None = None,
    ) -> None:
        details: dict[str, JsonValue] = {
            **self.metadata,
            "system_sha256": text_digest(system),
            "user_sha256": text_digest(user),
            "requested_temperature": temperature,
            "requested_json_mode": json_mode,
            "outcome": "success" if response is not None else "error",
            "cost": {"status": "UNKNOWN"},
            **(evidence or {}),
        }
        self.provider = provider
        if response is not None:
            self.model = response.model
            details.update(
                {
                    "output_sha256": text_digest(response.text),
                    "prompt_tokens": response.prompt_tokens,
                    "completion_tokens": response.completion_tokens,
                    "latency_ms": response.latency_ms,
                }
            )
        # INVARIANT: An uncertain trace commit must not trigger a second write from the caller.
        self.recorded = True
        self.store.record_llm_trace(
            self.book_id,
            self.chapter_no,
            trace_id=self.trace_id,
            span_id="call",
            stage=stage or "completion",
            provider=provider,
            model=self.model,
            evidence=details,
        )

    def complete(
        self,
        llm: LLMClient,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool = False,
        stage: str = "",
    ) -> LLMResponse:
        provider = getattr(llm, "provider", "llm_port")
        try:
            response = llm.complete(
                system,
                user,
                temperature=temperature,
                json_mode=json_mode,
                stage=stage,
            )
        except Exception as error:
            if not self.recorded:
                self.record_call(
                    system,
                    user,
                    temperature=temperature,
                    json_mode=json_mode,
                    stage=stage,
                    provider=provider,
                    evidence={"error_type": type(error).__name__},
                )
            raise
        if not self.recorded:
            self.record_call(
                system,
                user,
                temperature=temperature,
                json_mode=json_mode,
                stage=stage,
                provider=provider,
                response=response,
            )
        return response

    def record_gate(self, stage: str, evidence: dict[str, JsonValue]) -> None:
        self.store.record_llm_trace(
            self.book_id,
            self.chapter_no,
            trace_id=self.trace_id,
            span_id="gate",
            stage=stage,
            provider=self.provider,
            model=self.model,
            evidence={**self.metadata, **evidence},
        )


_active_trace: ContextVar[_CallTrace | None] = ContextVar("v2_llm_trace", default=None)


@contextmanager
def llm_trace_context(
    store: StoryStore,
    book_id: str,
    chapter_no: int,
    *,
    metadata: dict[str, JsonValue] | None = None,
) -> Iterator[_CallTrace]:
    trace = _CallTrace(store, book_id, chapter_no, uuid4().hex, metadata or {})
    token = _active_trace.set(trace)
    try:
        yield trace
    finally:
        _active_trace.reset(token)


class _RequestBinder(Protocol):
    def __call__(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool,
        stage: str,
    ) -> ProviderInvocationRequest: ...


class ProviderCompletionError(RuntimeError):
    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        super().__init__(f"Provider completion did not yield usable text ({outcome})")


def _token_count(usage: Mapping[str, object], key: str) -> int | None:
    value = usage.get(key)
    return value if type(value) is int and value >= 0 else None


class ExistingProviderLLMAdapter:
    """CONSTRAINT: A caller-owned binder must supply an already admitted Provider request."""

    def __init__(
        self,
        provider: ProviderAdapterV2,
        bind_request: _RequestBinder,
        *,
        store: StoryStore | None = None,
        book_id: str | None = None,
        chapter_no: int | None = None,
    ) -> None:
        if (book_id is None) != (chapter_no is None):
            raise ValueError("book_id and chapter_no must be supplied together")
        if book_id is not None and chapter_no is not None:
            if store is None:
                raise ValueError("A story store is required for a bound trace context")
            if not book_id.strip() or chapter_no < 1:
                raise ValueError(
                    "Trace context requires a book_id and a positive chapter_no"
                )
            self._book_context: tuple[str, int] | None = (book_id, chapter_no)
        else:
            self._book_context = None
        self._provider = provider
        self._bind_request = bind_request
        self._store = store
        self.provider = provider.provider

    @contextmanager
    def _trace_context(self) -> Iterator[_CallTrace | None]:
        active = _active_trace.get()
        if active is not None:
            if self._store is not None and active.store is not self._store:
                raise ValueError("The active trace uses a different story store")
            if (
                self._book_context is not None
                and (active.book_id, active.chapter_no) != self._book_context
            ):
                raise ValueError("The active trace targets a different book or chapter")
            if active.recorded:
                raise ValueError("Each LLM call requires a fresh trace context")
            yield active
        elif self._store is not None:
            if self._book_context is None:
                raise ValueError(
                    "Supply book_id and chapter_no or enter llm_trace_context before calling the Provider"
                )
            with llm_trace_context(self._store, *self._book_context) as trace:
                yield trace
        else:
            yield None

    def complete(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool = False,
        stage: str = "",
    ) -> LLMResponse:
        with self._trace_context() as trace:
            return self._invoke(
                system,
                user,
                temperature=temperature,
                json_mode=json_mode,
                stage=stage,
                trace=trace,
            )

    def _invoke(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool,
        stage: str,
        trace: _CallTrace | None,
    ) -> LLMResponse:
        from novel_forge.modules.provider_control.contracts import ProviderControlLevel

        evidence: dict[str, JsonValue] = {"request_sent": False}
        request = None
        response = None
        started = perf_counter()
        try:
            request = self._bind_request(
                system,
                user,
                temperature=temperature,
                json_mode=json_mode,
                stage=stage,
            )
            evidence.update(
                {
                    "provider_trace_id": request.trace_id,
                    "provider_stage": request.stage,
                    "operation_id": request.operation_id,
                    "external_effect_id": request.external_effect_id,
                    "request_hash": request.request_hash,
                    "requested_model": request.model,
                }
            )
            if request.provider != self.provider:
                raise ValueError(
                    "The bound Provider request targets a different adapter"
                )
            if (
                self._provider.capability_profile.control_level
                is ProviderControlLevel.V2_CONTROLLED
            ):
                from novel_forge.modules.command_kernel.dispatch_control import (
                    process_dispatch_suspended,
                )

                if not request.provider_admission:
                    raise ValueError("PROVIDER_ADMISSION_REQUIRED")
                if process_dispatch_suspended():
                    raise ProviderCompletionError("dispatch_paused")
            started = perf_counter()
            evidence["request_sent"] = None
            result = self._provider.invoke(request)
            elapsed = (perf_counter() - started) * 1000
            evidence.update(
                {
                    "outcome": result.outcome,
                    "request_sent": result.request_sent,
                    "provider_request_id": result.handle.provider_request_id
                    if result.handle
                    else None,
                    "latency_ms": elapsed,
                }
            )
            data = result.evidence
            raw_usage = data.get("usage")
            usage = raw_usage if isinstance(raw_usage, Mapping) else {}
            prompt_tokens = _token_count(usage, "input_tokens")
            completion_tokens = _token_count(usage, "output_tokens")
            evidence.update(
                {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
            )
            cost = data.get("cost")
            if isinstance(cost, dict):
                evidence["cost"] = cost
            if result.outcome != "success":
                raise ProviderCompletionError(result.outcome)
            text = data.get("raw_output_text")
            if not isinstance(text, str):
                output = data.get("result")
                if not isinstance(output, dict):
                    raise ProviderCompletionError("missing_output")
                text = json.dumps(output, ensure_ascii=False)
            response = LLMResponse(
                text,
                str(
                    data.get("served_model_id") or data.get("model_id") or request.model
                ),
                prompt_tokens,
                completion_tokens,
                elapsed,
            )
            return response
        except Exception as error:
            evidence["error_type"] = type(error).__name__
            evidence.setdefault("latency_ms", (perf_counter() - started) * 1000)
            if evidence["request_sent"] is None:
                evidence["request_sent"] = getattr(error, "request_sent", None)
            if isinstance(error, ProviderCompletionError):
                evidence["outcome"] = error.outcome
            raise
        finally:
            if trace is not None:
                if request is not None:
                    trace.model = request.model
                trace.record_call(
                    system,
                    user,
                    temperature=temperature,
                    json_mode=json_mode,
                    stage=stage,
                    provider=self.provider,
                    response=response,
                    evidence=evidence,
                )


_FakeResponse = LLMResponse | str


class FakeLLMClient:
    provider = "fake"

    def __init__(
        self,
        responses: Iterable[_FakeResponse] = (),
        *,
        responses_by_stage: Mapping[str, _FakeResponse | Iterable[_FakeResponse]]
        | None = None,
    ) -> None:
        self._responses = deque(responses)
        self._by_stage = {
            stage: deque([items] if isinstance(items, (str, LLMResponse)) else items)
            for stage, items in (responses_by_stage or {}).items()
        }
        self.calls: list[tuple[str, str, float, bool, str]] = []

    def complete(
        self,
        system: str,
        user: str,
        *,
        temperature: float,
        json_mode: bool = False,
        stage: str = "",
    ) -> LLMResponse:
        self.calls.append((system, user, temperature, json_mode, stage))
        queue = self._by_stage.get(stage, self._responses)
        if not queue:
            raise RuntimeError(f"No fake response queued for stage {stage!r}")
        value = queue.popleft()
        return (
            value
            if isinstance(value, LLMResponse)
            else LLMResponse(value, "fake", 0, 0, 0)
        )
