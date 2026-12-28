"""验证有界分组证据和画像模型的发布契约。"""

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from mnemotrace.application.profile import (
    MAX_PROFILE_EVIDENCE_PER_GROUP,
    ProfileEvidence,
    ProfileInputTooLarge,
    generate_profile,
)
from mnemotrace.application.profile_evidence import (
    ProfileFactState,
    changed_profile_evidence,
    profile_evidence_impact,
)
from mnemotrace.application.profile_refresh import (
    ClaimedProfileRefresh,
    ProfileRefreshQueue,
    ProfileRefreshRunner,
    ProfileSnapshot,
)
from mnemotrace.domain.enums import ProfileGroup, Source
from mnemotrace.domain.ids import EntityId, FactId, SpaceId
from mnemotrace.domain.profile import ProfileEntry
from mnemotrace.domain.space import Space
from mnemotrace.domain.temporal import FactKind, TemporalValue, TimePrecision
from mnemotrace.ports.inference import InvalidStructuredOutput
from tests.inference.sample import CHAT_ENV, chat_response, configured_chat
from tests.ports.fakes import FakeClock, FakeLLM, FakeStorage

_BASIC = ProfileGroup.BASIC
_COMMUNICATION = ProfileGroup.COMMUNICATION_PREFERENCES
_CONSTRAINT = ProfileGroup.CONSTRAINTS


def test_profile_evidence_impact_at_effective_boundaries() -> None:
    subject = EntityId("profile-user")
    before = ProfileFactState(subject, Source.EXTRACTED, False, (_BASIC,), 100.0, 120.0)
    later = replace(before, valid_at=110.0)
    created = changed_profile_evidence(
        ((None, before), (None, later), (before, before)), subject
    )
    future = profile_evidence_impact(created, at=99.0)
    assert future.dirty == set()
    assert future.expiries == []
    assert future.transitions == {_BASIC: 100.0}

    active = profile_evidence_impact(created, at=100.0)
    assert active.dirty == {_BASIC}
    assert active.transitions == {_BASIC: 110.0}

    moved = replace(before, groups=(_CONSTRAINT,))
    reclassified = changed_profile_evidence(((before, moved),), subject)
    assert profile_evidence_impact(reclassified, at=100.0).dirty == {
        _BASIC,
        _CONSTRAINT,
    }
    for after in (None, moved, replace(before, sensitive=True)):
        changes = changed_profile_evidence(((before, after),), subject)
        expired = profile_evidence_impact(changes, at=120.0)
        assert expired.dirty == set()
        assert expired.expiries == [(frozenset({_BASIC}), 120.0)]
        assert expired.transitions == {}


class _ProfileLLM(FakeLLM):
    def __init__(self, response: Mapping[str, object]) -> None:
        self.response = response
        self.calls: list[tuple[str, str, Mapping[str, object]]] = []

    async def _structured_response(
        self, *, system: str, prompt: str, schema: Mapping[str, object]
    ) -> Mapping[str, object]:
        self.calls.append((system, prompt, schema))
        return self.response


def _fact(identifier: str, text: str = "合成偏好") -> ProfileEvidence:
    return ProfileEvidence(
        FactId(identifier),
        "language",
        text,
        FactKind.STATE,
        None,
        TemporalValue(80, TimePrecision.SECOND),
        None,
    )


def _generate(
    llm: _ProfileLLM, evidence: Mapping[ProfileGroup, Sequence[ProfileEvidence]]
) -> dict[ProfileGroup, tuple[ProfileEntry, ...]]:
    return asyncio.run(generate_profile(llm, evidence, timezone="UTC"))


def test_profile_uses_space_month_across_utc_boundary() -> None:
    llm = _ProfileLLM({_BASIC: []})
    fact = replace(
        _fact("month"),
        valid_at=TemporalValue.from_calendar(
            datetime(2026, 6, 1), TimePrecision.MONTH, ZoneInfo("Asia/Shanghai")
        ),
    )
    asyncio.run(generate_profile(llm, {_BASIC: (fact,)}, timezone="Asia/Shanghai"))
    [(_, prompt, _)] = llm.calls
    [row] = json.loads(prompt)["facts"]
    assert row["valid_at"] == {"value": "2026-06", "precision": "MONTH"}
    assert row["invalid_at"] is None


def test_profile_sends_shared_evidence_once_and_preserves_group_references() -> None:
    default = _fact("default", "默认使用中文")
    exception = _fact("exception", "涉外邮件必须用英文")
    llm = _ProfileLLM(
        {
            _COMMUNICATION: [
                {"text": "默认用中文，涉外邮件例外", "evidence_numbers": [1, 2]}
            ],
            _CONSTRAINT: [{"text": "涉外邮件必须用英文", "evidence_numbers": [2]}],
        }
    )
    result = _generate(
        llm, {_COMMUNICATION: (default, exception), _CONSTRAINT: (exception,)}
    )
    assert result == {
        _COMMUNICATION: (
            ProfileEntry("默认用中文，涉外邮件例外", (default.id, exception.id)),
        ),
        _CONSTRAINT: (ProfileEntry("涉外邮件必须用英文", (exception.id,)),),
    }
    [(_, prompt, schema)] = llm.calls
    assert schema["required"] == [_COMMUNICATION, _CONSTRAINT]
    payload = json.loads(prompt)
    assert payload["allowed_fact_numbers"] == {
        _COMMUNICATION: [1, 2],
        _CONSTRAINT: [2],
    }
    rows = payload["facts"]
    assert [row["text"] for row in rows] == [default.text, exception.text]
    assert rows[0]["valid_at"] == {
        "value": "1970-01-01T00:01:20+00:00",
        "precision": "SECOND",
    }
    assert rows[1]["profile_groups"] == [_COMMUNICATION, _CONSTRAINT]


def test_profile_rejects_references_from_another_group() -> None:
    model = _ProfileLLM(
        {_BASIC: [{"text": "无依据", "evidence_numbers": [2]}], _CONSTRAINT: []}
    )
    with pytest.raises(InvalidStructuredOutput, match="current profile group") as info:
        _generate(model, {_BASIC: (_fact("basic"),), _CONSTRAINT: (_fact("rule"),)})
    [issue] = info.value.issues
    assert issue.path == "basic[0].evidence_numbers"
    assert "Fact number(s) 2 are not tagged with basic (2->constraints)." in issue.rule
    assert "Use only numbers in allowed_fact_numbers.basic." in issue.rule


@pytest.mark.anyio
async def test_profile_collects_all_cross_group_issues_and_succeeds_after_correction() -> (
    None
):
    """跨组引用时一次返回全部违规路径和编号，纠错轮次据此修复后成功发布。"""
    secret = "synthetic-private-text"
    basic = _fact("basic", secret)
    constraint = _fact("constraint", secret)
    pref_one = _fact("pref-1", secret)
    pref_two = _fact("pref-2", secret)
    prompts: list[list[dict[str, str]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        prompts.append(messages)
        if len(prompts) == 1:
            return chat_response(
                json.dumps(
                    {
                        "basic": [{"text": "条目甲", "evidence_numbers": [1, 2]}],
                        "constraints": [],
                        "preferences": [
                            {"text": "条目乙", "evidence_numbers": [3]},
                            {"text": "条目丙", "evidence_numbers": [2, 4]},
                        ],
                    }
                )
            )
        return chat_response(
            json.dumps(
                {
                    "basic": [{"text": "条目甲", "evidence_numbers": [1]}],
                    "constraints": [{"text": "条目丁", "evidence_numbers": [2]}],
                    "preferences": [
                        {"text": "条目乙", "evidence_numbers": [3]},
                        {"text": "条目丙", "evidence_numbers": [4]},
                    ],
                }
            )
        )

    async with configured_chat(respond) as llm:
        result = await generate_profile(
            llm,
            {
                _BASIC: (basic,),
                _CONSTRAINT: (constraint,),
                ProfileGroup.PREFERENCES: (pref_one, pref_two),
            },
            timezone="UTC",
        )
    assert len(prompts) == 2
    feedback = prompts[1][-1]["content"]
    assert "Field path basic[0].evidence_numbers:" in feedback
    assert "2->constraints" in feedback
    assert "Use only numbers in allowed_fact_numbers.basic." in feedback
    assert "Field path preferences[1].evidence_numbers:" in feedback
    assert "Use only numbers in allowed_fact_numbers.preferences." in feedback
    assert secret not in feedback
    assert result == {
        _BASIC: (ProfileEntry("条目甲", (basic.id,)),),
        _CONSTRAINT: (ProfileEntry("条目丁", (constraint.id,)),),
        ProfileGroup.PREFERENCES: (
            ProfileEntry("条目乙", (pref_one.id,)),
            ProfileEntry("条目丙", (pref_two.id,)),
        ),
    }


@pytest.mark.parametrize(
    ("reason", "phase", "rounds"),
    [
        ("invalid_json", "json", 0),
        ("schema_mismatch", "schema", 0),
        ("model_refused", "completion", 0),
        ("output_truncated", "completion", 0),
        ("missing_evidence", "domain", 2),
        ("invalid_evidence_number", "domain", 2),
        ("cross_group_evidence", "domain", 2),
    ],
)
@pytest.mark.anyio
async def test_profile_failure_diagnostics(
    reason: str, phase: str, rounds: int, caplog: pytest.LogCaptureFixture
) -> None:
    """以真实解析和纠错路径验证失败日志，不暴露正文或改变任务结算。"""
    secret = "synthetic-private"
    space = Space(SpaceId("a" * 32), "owner", "测试", 1.0)
    storage = FakeStorage()
    await storage.create_space(space)
    shared = _fact("first", secret)
    job = ClaimedProfileRefresh(space.id, space.owner_id, 1, 1, secret)
    queue = AsyncMock(spec=ProfileRefreshQueue)
    queue.claim.return_value = job
    queue.has_active_lease.return_value = True
    queue.snapshot.return_value = ProfileSnapshot(
        {},
        {_BASIC: (shared,), _CONSTRAINT: (shared, _fact("second"))},
        secret,
        100.0,
        {},
        timezone="UTC",
    )
    calls = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if reason == "invalid_json":
            return chat_response(secret)
        if reason == "schema_mismatch":
            return chat_response(json.dumps({secret: []}))
        if reason == "model_refused":
            return chat_response(None, refusal=secret)
        if reason == "output_truncated":
            return chat_response(secret, finish_reason="length")
        numbers = {
            "missing_evidence": [],
            "invalid_evidence_number": [3],
            "cross_group_evidence": [2],
        }.get(reason, [1])
        return chat_response(
            json.dumps(
                {
                    "basic": [{"text": secret, "evidence_numbers": numbers}],
                    "constraints": [],
                }
            )
        )

    async with configured_chat(respond) as llm:
        runner = ProfileRefreshRunner(
            queue, lambda _: storage, llm, FakeClock(), lambda _: False
        )
        assert await runner.run_once()
    queue.record_attempt_failure.assert_awaited_once()
    assert queue.record_attempt_failure.await_args.args == (
        job,
        "invalid_model_output",
        None,
    )
    assert calls == rounds + 1
    group = "basic" if phase == "domain" else "-"
    assert f"phase={phase} reason={reason} group={group}" in caplog.text
    assert f"correction_rounds={rounds} evidence_count=2 elapsed_ms=" in caplog.text
    assert secret not in caplog.text
    assert CHAT_ENV["MNEMOTRACE_LLM_API_KEY"] not in caplog.text


def test_profile_skips_generation_for_a_group_without_evidence() -> None:
    llm = _ProfileLLM({_BASIC: []})
    assert _generate(llm, {_BASIC: (_fact("new"),), _CONSTRAINT: ()}) == {
        _BASIC: (),
        _CONSTRAINT: (),
    }
    assert llm.calls[0][2]["required"] == [_BASIC]
    assert _generate(llm, {_BASIC: ()}) == {_BASIC: ()}
    assert len(llm.calls) == 1


def test_profile_checks_group_row_limit_before_inference() -> None:
    llm = _ProfileLLM({_BASIC: []})
    facts = tuple(
        _fact(str(index)) for index in range(MAX_PROFILE_EVIDENCE_PER_GROUP + 1)
    )
    assert MAX_PROFILE_EVIDENCE_PER_GROUP == 512
    for size in (128, 129, 512):
        assert _generate(llm, {_BASIC: facts[:size]}) == {_BASIC: ()}
        assert len(json.loads(llm.calls[-1][1])["facts"]) == size
    with pytest.raises(ProfileInputTooLarge, match="条数"):
        _generate(llm, {_BASIC: facts})
    assert len(llm.calls) == 3


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"basic": [], "constraints": []},
        {"basic": {}},
        {"basic": ["内容"]},
        {"basic": [{"text": "内容", "evidence_numbers": [1], "extra": 0}]},
        {"basic": [{"text": 15, "evidence_numbers": [1]}]},
        {"basic": [{"text": "  ", "evidence_numbers": [1]}]},
        {"basic": [{"text": "甲\x00", "evidence_numbers": [1]}]},
        {"basic": [{"text": "甲\ud800", "evidence_numbers": [1]}]},
        {"basic": [{"text": "内容", "evidence_numbers": []}]},
        {"basic": [{"text": "内容", "evidence_numbers": [True]}]},
        {"basic": [{"text": "内容", "evidence_numbers": [1.5]}]},
        {"basic": [{"text": "内容", "evidence_numbers": [0]}]},
    ],
)
def test_profile_rejects_malformed_response(response: Mapping[str, object]) -> None:
    with pytest.raises(InvalidStructuredOutput):
        _generate(_ProfileLLM(response), {_BASIC: (_fact("new"),)})


@pytest.mark.anyio
async def test_long_profile_preserves_text_and_logs_published_groups(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """五条证据生成千字符画像，不因长度触发纠错；共享证据只计一次。"""
    space = Space(SpaceId("b" * 32), "owner", "测试", 1.0)
    storage = FakeStorage()
    await storage.create_space(space)
    facts = tuple(_fact(str(i), "synthetic-private-fact") for i in range(5))
    group = ProfileGroup.PREFERENCES
    queue = AsyncMock(spec=ProfileRefreshQueue)
    queue.claim.return_value = ClaimedProfileRefresh(
        space.id, space.owner_id, 2, 1, "lease"
    )
    queue.has_active_lease.return_value = True
    queue.snapshot.return_value = ProfileSnapshot(
        {}, {group: facts, _CONSTRAINT: facts[:1]}, "token", 100.0, {}, timezone="UTC"
    )
    first = "茶A🍵" * 100 + "。"
    second = "合成B" * 233
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        system = json.loads(request.content)["messages"][0]["content"]
        assert "300 characters" not in system
        assert "Merge redundant or overlapping statements" in system
        return chat_response(
            json.dumps(
                {
                    "preferences": [
                        {"text": f" {first} ", "evidence_numbers": [1, 1.0]},
                        {"text": second, "evidence_numbers": [2, 3, 4, 5]},
                    ],
                    "constraints": [],
                }
            )
        )

    caplog.set_level(logging.INFO, logger=ProfileRefreshRunner.__module__)
    async with configured_chat(respond) as llm:
        runner = ProfileRefreshRunner(
            queue, lambda _: storage, llm, FakeClock(), lambda _: False
        )
        assert await runner.run_once()
    assert calls == 1
    queue.complete.assert_awaited_once()
    assert queue.complete.await_args.args[3] == {
        group: (
            ProfileEntry(first, (facts[0].id,)),
            ProfileEntry(second, tuple(f.id for f in facts[1:])),
        ),
        _CONSTRAINT: (),
    }
    assert caplog.text.count("画像分组统计") == 2
    assert (
        "group=preferences evidence_count=5 entry_count=2 total_chars=1000"
        in caplog.text
    )
    assert (
        "group=constraints evidence_count=1 entry_count=0 total_chars=0" in caplog.text
    )
    assert (
        "attempt=1 evidence_count=5 entry_count=2 total_chars=1000 elapsed_ms="
        in caplog.text
    )
    for private in (
        "synthetic-private-fact",
        "茶A",
        "合成B",
        CHAT_ENV["MNEMOTRACE_LLM_API_KEY"],
    ):
        assert private not in caplog.text


@pytest.mark.anyio
async def test_combined_evidence_checked_before_inference() -> None:
    """四组各自合法，但完整请求超出预算时不调用模型。"""
    facts = {
        group: tuple(_fact(f"{group}-{i}", "合成事实" * 12) for i in range(512))
        for group in ProfileGroup
    }

    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("超出请求预算时不应发起模型请求")

    async with configured_chat(unexpected) as llm:
        with pytest.raises(ProfileInputTooLarge, match="上下文"):
            await generate_profile(llm, facts, timezone="UTC")


@pytest.mark.parametrize("oversized", [False, True])
def test_profile_uses_configured_model_budget(oversized: bool) -> None:
    calls = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return chat_response('{"basic":[{"text":"称呼阿宁。","evidence_numbers":[1]}]}')

    async def exercise() -> None:
        evidence = _fact("name", "中" * 4000 if oversized else "称呼阿宁。")
        env = {**CHAT_ENV, "MNEMOTRACE_LLM_CONTEXT_WINDOW_TOKENS": "8192"}
        async with configured_chat(respond, env) as llm:
            if oversized:
                with pytest.raises(ProfileInputTooLarge, match="上下文"):
                    await generate_profile(llm, {_BASIC: (evidence,)}, timezone="UTC")
            else:
                assert await generate_profile(
                    llm, {_BASIC: (evidence,)}, timezone="UTC"
                ) == {_BASIC: (ProfileEntry("称呼阿宁。", (evidence.id,)),)}
        assert calls == int(not oversized)

    asyncio.run(exercise())
