"""验证事实抽取在输出截断时的有界二分恢复与失败原子性。"""

import asyncio
import json
from typing import NotRequired, TypedDict, cast
from unittest.mock import Mock

import httpx
import pytest

from mnemotrace.application import extraction
from mnemotrace.application.extraction import extract_facts
from mnemotrace.application.operations import (
    ClaimedOperation,
    OperationQueue,
    OperationRunner,
)
from mnemotrace.application.remember import MessageInput, Remember
from mnemotrace.application.sessions import create_session
from mnemotrace.domain.enums import Role
from mnemotrace.domain.message import Message
from mnemotrace.domain.space import Space
from mnemotrace.ports.inference import (
    CompletionRefused,
    CompletionTruncated,
    InferenceInputTooLarge,
    InvalidStructuredOutput,
)
from mnemotrace.ports.queries import FactQuery

from ..ports.decision import FakeDecision
from ..ports.fakes import FakeClock, FakeEmbedder, FakeIdGenerator, FakeStorage
from .sample import CHAT_ENV, chat_response, configured_chat
from .test_extraction import _CONFIRMED_AT, _ZONE, _batch, _fact, _message


class _PromptRow(TypedDict):
    message_number: int
    role: str
    content: str
    sent_at: str | None


class _ExtractionPromptPayload(TypedDict):
    timezone: str
    previous: list[_PromptRow]
    messages: list[_PromptRow]
    session_summary: NotRequired[str]


def _extraction_payload(request: httpx.Request) -> _ExtractionPromptPayload:
    body = json.loads(request.content)
    return cast(_ExtractionPromptPayload, json.loads(body["messages"][1]["content"]))


def _seq_messages(
    prefix: str, count: int, *, content_suffix: str = ""
) -> tuple[Message, ...]:
    return tuple(
        _message(
            f"{prefix}-{index}",
            Role.USER if index % 2 == 1 else Role.ASSISTANT,
            f"{prefix} 第 {index} 条合成消息{content_suffix}",
            _CONFIRMED_AT + index * 60,
        )
        for index in range(1, count + 1)
    )


@pytest.mark.parametrize("recover", [True, False], ids=["recover", "fail"])
def test_extraction_retries_truncation_once(
    recover: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """原始单条批次截断后原样重抽一次，第二次截断仍向调用方报告失败。"""
    requests: list[bytes] = []
    previous, (single, _) = _batch()

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.content)
        if len(requests) == 2 and recover:
            return chat_response(json.dumps({"facts": [_fact()]}))
        return chat_response('{"facts": [', finish_reason="length")

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with caplog.at_level("INFO", logger="mnemotrace.application.extraction"):
                if recover:
                    (fact,) = await extract_facts(
                        llm, previous, (single,), timezone=_ZONE
                    )
                    assert fact.text == _fact()["text"]
                else:
                    with pytest.raises(CompletionTruncated):
                        await extract_facts(llm, previous, (single,), timezone=_ZONE)
        assert len(requests) == 2
        assert requests[0] == requests[1]
        assert "batch_size=1 split_depth=0" in caplog.text

    asyncio.run(exercise())


def test_extraction_splits_four_messages_on_truncation_and_preserves_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """四条消息首次截断时按中点二分，先左后右并顺序聚合。"""
    context = _seq_messages("prev", 1)
    new = _seq_messages("msg", 4)
    seen_windows: list[tuple[list[str], list[str]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        prev_texts = [row["content"] for row in payload["previous"]]
        msg_texts = [row["content"] for row in payload["messages"]]
        seen_windows.append((prev_texts, msg_texts))
        if len(msg_texts) == 4:
            return chat_response('{"facts": [', finish_reason="length")
        if len(seen_windows) == 2:
            left_fact = _fact(
                text="左半批提取的事实。",
                valid_at=None,
                source_message_numbers=[2],
            )
            return chat_response(json.dumps({"facts": [left_fact]}))
        right_fact = _fact(
            text="右半批提取的事实。",
            valid_at=None,
            source_message_numbers=[4],
        )
        return chat_response(json.dumps({"facts": [right_fact]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with caplog.at_level("INFO", logger="mnemotrace.application.extraction"):
                first, second = await extract_facts(llm, context, new, timezone=_ZONE)
        assert len(seen_windows) == 3
        assert seen_windows[0] == (
            [context[0].content],
            [m.content for m in new],
        )
        assert seen_windows[1] == (
            [context[0].content],
            [new[0].content, new[1].content],
        )
        assert seen_windows[2] == (
            [context[0].content, new[0].content, new[1].content],
            [new[2].content, new[3].content],
        )
        assert first.text == "左半批提取的事实。"
        assert first.provenance == (new[0].id,)
        assert second.text == "右半批提取的事实。"
        assert second.provenance == (new[2].id,)
        assert "batch_size=4 split_depth=1" in caplog.text

    asyncio.run(exercise())


def test_extraction_splits_odd_batch_recursively() -> None:
    """奇数条批次递归二分后连续、无遗漏、无重叠且顺序稳定。"""
    new = _seq_messages("odd", 5)
    windows: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        msg_texts = [row["content"] for row in payload["messages"]]
        windows.append(msg_texts)
        if len(msg_texts) in {5, 3}:
            return chat_response('{"facts": [', finish_reason="length")
        first_new_number = len(payload["previous"]) + 1
        fact = _fact(
            text=f"窗口首句：{msg_texts[0]}",
            valid_at=None,
            source_message_numbers=[first_new_number],
        )
        return chat_response(json.dumps({"facts": [fact]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            facts = await extract_facts(llm, (), new, timezone=_ZONE)
        assert [len(w) for w in windows] == [5, 2, 3, 1, 2]
        assert windows[1] == [new[0].content, new[1].content]
        assert windows[3] == [new[2].content]
        assert windows[4] == [new[3].content, new[4].content]
        assert [f.provenance for f in facts] == [
            (new[0].id,),
            (new[2].id,),
            (new[3].id,),
        ]

    asyncio.run(exercise())


def test_extraction_recovers_full_depth_two_tree_for_eight_messages() -> None:
    """八条消息完整两层树恢复按先左后右共发起七次补全。"""
    new = _seq_messages("tree", 8)
    windows: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        msg_texts = [row["content"] for row in payload["messages"]]
        windows.append(msg_texts)
        if len(msg_texts) > 2:
            return chat_response('{"facts": [', finish_reason="length")
        first_new_number = len(payload["previous"]) + 1
        fact = _fact(
            text=f"叶子首句：{msg_texts[0]}",
            valid_at=None,
            source_message_numbers=[first_new_number],
        )
        return chat_response(json.dumps({"facts": [fact]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            facts = await extract_facts(llm, (), new, timezone=_ZONE)
        assert [len(w) for w in windows] == [8, 4, 2, 2, 4, 2, 2]
        assert [f.provenance for f in facts] == [
            (new[0].id,),
            (new[2].id,),
            (new[4].id,),
            (new[6].id,),
        ]

    asyncio.run(exercise())


def test_extraction_stops_splitting_at_max_depth() -> None:
    """达到深度 2 仍截断时立即失败，不继续拆分也不请求后续兄弟窗口。"""
    new = _seq_messages("deep", 8)
    windows: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        msg_texts = [row["content"] for row in payload["messages"]]
        windows.append(msg_texts)
        if len(windows) == 2:
            # 深度 1 左窗口成功
            return chat_response('{"facts": []}')
        return chat_response('{"facts": [', finish_reason="length")

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with pytest.raises(CompletionTruncated):
                await extract_facts(llm, (), new, timezone=_ZONE)
        assert [len(w) for w in windows] == [8, 4, 4, 2]

    asyncio.run(exercise())


def test_extraction_fails_immediately_when_split_single_message_truncates() -> None:
    """拆分后仅剩一条消息再截断时立即传播，不原样重抽也不请求右侧窗口。"""
    new = _seq_messages("pair", 2)
    windows: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        windows.append([row["content"] for row in payload["messages"]])
        return chat_response('{"facts": [', finish_reason="length")

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with pytest.raises(CompletionTruncated):
                await extract_facts(llm, (), new, timezone=_ZONE)
        assert [len(w) for w in windows] == [2, 1]

    asyncio.run(exercise())


def test_extraction_passes_empty_left_window_messages_as_right_previous() -> None:
    """左窗口返回空事实时，右窗口仍收到左窗口原文作为候选前文。"""
    new = _seq_messages("empty-left", 4)
    seen_previous: list[list[str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        seen_previous.append([row["content"] for row in payload["previous"]])
        if len(payload["messages"]) == 4:
            return chat_response('{"facts": [', finish_reason="length")
        if len(seen_previous) == 2:
            return chat_response('{"facts": []}')
        fact = _fact(
            text="右窗口基于左窗口背景提取的事实。",
            valid_at=None,
            source_message_numbers=[3],
        )
        return chat_response(json.dumps({"facts": [fact]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            (fact,) = await extract_facts(llm, (), new, timezone=_ZONE)
        assert seen_previous[2] == [new[0].content, new[1].content]
        assert fact.provenance == (new[2].id,)

    asyncio.run(exercise())


@pytest.mark.parametrize("valid_right", [True, False], ids=["cross-cite", "prev-only"])
def test_extraction_cross_split_citations_and_previous_only_rejection(
    valid_right: bool,
) -> None:
    """右窗口可同时引用左窗口和自身原文，但仅引用 previous 不能通过校验。"""
    new = _seq_messages("cite", 4)

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        if len(payload["messages"]) == 4:
            return chat_response('{"facts": [', finish_reason="length")
        if not payload["previous"]:
            return chat_response('{"facts": []}')
        sources = [1, 3] if valid_right else [1]
        fact = _fact(
            text="跨拆分边界引用的合成事实。",
            valid_at=None,
            source_message_numbers=sources,
        )
        return chat_response(json.dumps({"facts": [fact]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            if valid_right:
                (fact,) = await extract_facts(llm, (), new, timezone=_ZONE)
                assert fact.provenance == (new[0].id, new[2].id)
            else:
                with pytest.raises(
                    InvalidStructuredOutput,
                    match=r"messages \(3\.\.4\).*previous \(1\.\.2\)",
                ):
                    await extract_facts(llm, (), new, timezone=_ZONE)

    asyncio.run(exercise())


def test_extraction_previous_only_error_formats_single_number_without_range() -> None:
    """前文和当前批均仅一条消息时，报错显示单数字编号而非重复起止区间。"""
    prev = _seq_messages("prev", 1)
    cur = _seq_messages("cur", 1)

    def respond(_: httpx.Request) -> httpx.Response:
        fact = _fact(
            text="仅引用单条前文的事实。", valid_at=None, source_message_numbers=[1]
        )
        return chat_response(json.dumps({"facts": [fact]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            with pytest.raises(
                InvalidStructuredOutput,
                match=r"messages \(2\).*previous \(1\)",
            ):
                await extract_facts(llm, prev, cur, timezone=_ZONE)

    asyncio.run(exercise())


def test_extraction_child_window_rebuilds_previous_and_summary_within_budget() -> None:
    """左右子窗口均基于未裁剪原始前文，按十条上限和各自预算重装前文与摘要。"""
    # 1) 验证最多 10 条连续后缀（RECENT_MESSAGE_WINDOW）
    long_history = _seq_messages("hist", 12)
    batch = _seq_messages("cur", 4)
    suffix_calls: list[list[str]] = []

    def respond_suffix(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        suffix_calls.append([row["content"] for row in payload["previous"]])
        if len(payload["messages"]) == 4:
            return chat_response('{"facts": [', finish_reason="length")
        return chat_response('{"facts": []}')

    # 2) 验证预算受限时，父窗口被裁掉的前文和摘要在左窗口与右分支子窗口都能恢复
    filler = "a" * 1500
    context_budget = _seq_messages("bg", 3, content_suffix=filler)
    new_budget = _seq_messages("nw", 4, content_suffix=filler)
    summary = "summary " * 180
    budget_payloads: list[_ExtractionPromptPayload] = []

    def respond_budget(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        budget_payloads.append(payload)
        # 深度 0（4 条）和深度 1 右窗口（后 2 条）均截断，触发深度 2 的右左/右右单条子窗
        if len(payload["messages"]) == 4 or (
            len(payload["messages"]) == 2
            and payload["messages"][0]["content"] == new_budget[2].content
        ):
            return chat_response('{"facts": [', finish_reason="length")
        return chat_response('{"facts": []}')

    async def exercise() -> None:
        async with configured_chat(respond_suffix) as llm:
            assert await extract_facts(llm, long_history, batch) == ()
        assert suffix_calls[1] == [m.content for m in long_history[-10:]]
        assert suffix_calls[2] == [
            *(m.content for m in long_history[-8:]),
            batch[0].content,
            batch[1].content,
        ]

        # 按当前系统提示和 Schema 字节数动态卡紧预算，使父窗口（4 条长新消息）放不下全部 3 条背景和摘要；
        # 拆成左 2 条后可装回全部 3 条背景和摘要；右 2 条再截断拆成单条后，
        # 深度 2 右左窗口（nw-3）因省去 nw-4 的空间，能重新装回被父窗口和右窗口裁掉的背景。
        system_bytes = len(extraction._SYSTEM.encode("utf-8"))
        schema_bytes = len(
            json.dumps(
                extraction._SCHEMA, ensure_ascii=False, separators=(",", ":")
            ).encode()
        )
        tight_env = {
            **CHAT_ENV,
            "MNEMOTRACE_LLM_CONTEXT_WINDOW_TOKENS": str(
                14_100 + system_bytes + schema_bytes
            ),
        }
        async with configured_chat(respond_budget, env=tight_env) as llm:
            assert (
                await extract_facts(
                    llm, context_budget, new_budget, session_summary=summary
                )
                == ()
            )
        parent_payload, left_payload, right_payload, right_left_payload, _ = (
            budget_payloads
        )
        parent_prev = [row["content"] for row in parent_payload["previous"]]
        left_prev = [row["content"] for row in left_payload["previous"]]
        right_prev = [row["content"] for row in right_payload["previous"]]
        right_left_prev = [row["content"] for row in right_left_payload["previous"]]

        assert 0 < len(parent_prev) < len(context_budget)
        assert "session_summary" not in parent_payload
        pruned_bg = context_budget[-(len(parent_prev) + 1)].content
        assert pruned_bg not in parent_prev
        assert pruned_bg not in right_prev
        assert left_prev == [m.content for m in context_budget]
        assert left_payload.get("session_summary") == summary
        assert pruned_bg in right_left_prev
        assert right_left_prev[-2:] == [new_budget[0].content, new_budget[1].content]

    asyncio.run(exercise())


def test_extraction_deduplicates_within_subbatch_and_keeps_distinct_cross_split_provenance() -> (
    None
):
    """子批内部全字段去重，跨子批正文相同但来源不同的候选事实均保留。"""
    new = _seq_messages("dedup", 4)
    shared = {
        "text": "用户偏好深色界面。",
        "kind": "STATE",
        "schedule": None,
        "valid_at": None,
        "invalid_at": None,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        if len(payload["messages"]) == 4:
            return chat_response('{"facts": [', finish_reason="length")
        if not payload["previous"]:
            dup = _fact(**shared, source_message_numbers=[1])
            return chat_response(json.dumps({"facts": [dup, dup]}))
        other = _fact(**shared, source_message_numbers=[3])
        return chat_response(json.dumps({"facts": [other]}))

    async def exercise() -> None:
        async with configured_chat(respond) as llm:
            first, second = await extract_facts(llm, (), new, timezone=_ZONE)
        assert first.text == second.text == shared["text"]
        assert first.provenance == (new[0].id,)
        assert second.provenance == (new[2].id,)

    asyncio.run(exercise())


def test_extraction_splits_on_correction_truncation_and_keeps_non_truncation_errors() -> (
    None
):
    """纠错轮截断进入二分拆分，拒答、JSON 错误和输入超限不触发拆批。"""
    new = _seq_messages("err", 4)

    # 1) 纠错轮截断 -> 触发二分拆批并恢复
    correction_calls = 0

    def respond_correction_trunc(request: httpx.Request) -> httpx.Response:
        nonlocal correction_calls
        correction_calls += 1
        payload = _extraction_payload(request)
        if len(payload["messages"]) == 4:
            if correction_calls == 1:
                return chat_response(
                    json.dumps({"facts": [_fact(source_message_numbers=[99])]})
                )
            return chat_response('{"facts": [', finish_reason="length")
        first_new = len(payload["previous"]) + 1
        return chat_response(
            json.dumps(
                {
                    "facts": [
                        _fact(
                            text=f"纠错拆分恢复-{first_new}",
                            valid_at=None,
                            source_message_numbers=[first_new],
                        )
                    ]
                }
            )
        )

    # 2) 非截断错误不触发拆批
    non_trunc_cases: list[tuple[httpx.Response, type[Exception]]] = [
        (
            chat_response(None, finish_reason="content_filter", refusal="拒绝"),
            CompletionRefused,
        ),
        (chat_response("not-json"), InvalidStructuredOutput),
        (
            httpx.Response(400, json={"error": {"code": "context_length_exceeded"}}),
            InferenceInputTooLarge,
        ),
    ]

    async def exercise() -> None:
        async with configured_chat(respond_correction_trunc) as llm:
            left_fact, right_fact = await extract_facts(llm, (), new, timezone=_ZONE)
        assert correction_calls == 4
        assert left_fact.provenance == (new[0].id,)
        assert right_fact.provenance == (new[2].id,)

        for response, expected in non_trunc_cases:
            calls = 0

            def respond_error(
                _: httpx.Request, fixed: httpx.Response = response
            ) -> httpx.Response:
                nonlocal calls
                calls += 1
                return fixed

            async with configured_chat(respond_error) as llm:
                with pytest.raises(expected):
                    await extract_facts(llm, (), new, timezone=_ZONE)
            assert calls == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["right_fails", "cancelled"])
def test_remember_keeps_atomicity_when_split_fails_or_is_cancelled(
    mode: str,
) -> None:
    """左子批成功后右子批最终失败或取消时，不发布原文/事实也不触发后继步骤。"""
    inputs = tuple(
        MessageInput("user" if i % 2 == 1 else "assistant", f"原子测试消息 {i}")
        for i in range(1, 5)
    )
    right_entered = asyncio.Event()
    release_right = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = _extraction_payload(request)
        if len(payload["messages"]) == 4:
            return chat_response('{"facts": [', finish_reason="length")
        if not payload["previous"]:
            fact = _fact(
                text="左子批已抽取但不应发布的事实。",
                valid_at=None,
                source_message_numbers=[1],
            )
            return chat_response(json.dumps({"facts": [fact]}))
        if mode == "cancelled":
            right_entered.set()
            await release_right.wait()
        return chat_response('{"facts": [', finish_reason="length")

    async def exercise() -> None:
        storage = FakeStorage()
        ids = FakeIdGenerator()
        clock = FakeClock()
        embedder = Mock(wraps=FakeEmbedder())
        decision = FakeDecision()
        space = Space(ids.new_space_id(), "owner", "测试空间", clock.now())
        await storage.create_space(space)
        session_id = await create_session(storage, space.id, ids)
        job = ClaimedOperation(
            "write-split-atomicity",
            space.id,
            "owner",
            session_id,
            inputs,
            clock.now(),
            1,
            "lease",
        )
        queue = Mock(spec=OperationQueue)
        queue.claim.return_value = job
        async with configured_chat(respond) as llm:
            remember = Remember(
                decision=decision,
                space_id=space.id,
                storage=storage,
                llm=llm,
                embedder=embedder,
                clock=clock,
                ids=ids,
            )
            runner = OperationRunner(queue, lambda _: remember, lambda _: False)
            if mode == "right_fails":
                assert await runner.run_once()
                queue.record_attempt_failure.assert_awaited_once_with(
                    job, "invalid_model_output", "extraction", None
                )
            else:
                task = asyncio.create_task(runner.run_once())
                await right_entered.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                queue.record_attempt_failure.assert_not_awaited()

        embedder.embed.assert_not_called()
        assert decision.batches == []
        queue.complete.assert_not_awaited()
        async with storage.session(space.id) as reader:
            messages = await reader.last_messages(session_id, 10)
            facts = await reader.query_facts(FactQuery(), reference_time=clock.now())
        assert not messages and not facts

    asyncio.run(exercise())
