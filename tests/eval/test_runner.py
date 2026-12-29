"""验证评测预检、原文候选构造与模型调用选项。"""

import json

import httpx
import pytest
from pydantic import ValidationError

from eval import backends
from eval.benchmarks.data import Dataset
from eval.config import Config, Model
from eval.contracts import (
    BackendName,
    Benchmark,
    EvaluationError,
    Evidence,
    ModelCall,
    Query,
    Retrieval,
    Session,
    SourceMessage,
    Turn,
)
from eval.http import Chat, Http
from eval.mnemotrace import MnemoTrace, PreparedSpace
from eval.runner import (
    preflight,
    reader_for,
)
from tests.eval.support import MESSAGE_ID, recall_response


@pytest.mark.parametrize(
    ("enabled", "applied", "count", "valid"),
    [
        (False, False, 2, True),
        (False, True, 1, False),
        (True, False, 0, True),
        (True, False, 1, True),
        (True, True, 1, True),
        (True, True, 2, True),
        (True, True, 0, False),
        (True, False, 2, False),
        (True, None, 1, False),
        (True, "true", 1, False),
        (True, 1, 1, False),
    ],
)
def test_recall_rerank_contract(
    config: Config,
    enabled: bool,
    applied: bool | str | int | None,
    count: int,
    valid: bool,
) -> None:
    values = config.model_dump()
    values["mnemotrace"].update(
        rerank=enabled, rerank_model="model" if enabled else None
    )
    config = Config.model_validate(values)
    assert config.mnemotrace
    raw = recall_response(count)
    if applied is None:
        del raw["rerank_applied"]
    else:
        raw["rerank_applied"] = applied

    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["rerank"] is enabled
        return httpx.Response(200, json=raw)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = MnemoTrace(
            Http(client, "mnemotrace", config.mnemotrace), config, "owner"
        )
        space = PreparedSpace("d" * 32, {MESSAGE_ID: ("s1", "t1")}, [])
        if valid:
            assert backend.retrieve(space, Query("问题"), max(1, count)).raw == raw
        else:
            with pytest.raises(EvaluationError, match="重排|契约"):
                backend.retrieve(space, Query("问题"), max(1, count))


def test_preflight_reports_base_prompt_limit_for_bm25(
    config: Config, dataset: Dataset
) -> None:
    config = config.model_copy(
        update={
            "backends": ("bm25",),
            "reader": config.reader.model_copy(update={"context_tokens": 50}),
        }
    )
    with pytest.raises(EvaluationError, match="题目 q1 的基础回答提示超出模型窗口"):
        preflight(config, dataset, reader_for(config))


def test_preflight_rejects_full_context_outside_model_window(
    config: Config, dataset: Dataset
) -> None:
    config = config.model_copy(
        update={"reader": config.reader.model_copy(update={"context_tokens": 50})}
    )
    with pytest.raises(EvaluationError, match="题目 q1 的全文请求超出模型窗口"):
        preflight(config, dataset, reader_for(config))


@pytest.mark.parametrize("benchmark", ["longmemeval-s", "locomo"])
@pytest.mark.parametrize("backend", ["mnemotrace", "bm25"])
def test_preflight_requires_enough_ranked_candidates(
    config: Config, dataset: Dataset, benchmark: Benchmark, backend: BackendName
) -> None:
    config = config.model_copy(
        update={"benchmark": benchmark, "backends": (backend,), "top_k": 9}
    )
    with pytest.raises(EvaluationError, match=r"top_k.*10"):
        preflight(config, dataset, reader_for(config))
    legal = config.model_copy(update={"top_k": 10})
    assert preflight(legal, dataset, reader_for(legal)) == dataset.cases


@pytest.mark.parametrize(
    ("benchmark", "backend"), [("locomo", "full-context"), ("personamem-v2", "bm25")]
)
def test_preflight_allows_small_candidate_budget_without_rank_metrics(
    config: Config, dataset: Dataset, benchmark: Benchmark, backend: BackendName
) -> None:
    config = config.model_copy(
        update={"benchmark": benchmark, "backends": (backend,), "top_k": 3}
    )
    assert preflight(config, dataset, reader_for(config)) == dataset.cases


@pytest.mark.parametrize("benchmark", ["longmemeval-s", "locomo"])
def test_judged_benchmarks_require_judge_config(config: Config, benchmark: str) -> None:
    with pytest.raises(ValidationError, match="该基准需要配置裁判模型"):
        Config.model_validate(
            {**config.model_dump(), "benchmark": benchmark, "judge": None}
        )


def test_personamem_bm25_ranks_source_chunks_per_query(config: Config) -> None:
    """同份长历史的前后段按问题命中不同候选，保留原始发言 ID。"""
    config = config.model_copy(update={"benchmark": "personamem-v2"})
    history = (
        Session(
            "history",
            (
                Turn("first", "user", "Mercury " + "a" * 450),
                Turn("long", "assistant", "夏" * 360),
                Turn("last", "user", "Neptune " + "z" * 460),
            ),
        ),
    )
    bm25 = backends.build_original_backend("bm25", config)
    prepared = bm25.prepare(history)
    beginning = bm25.retrieve(prepared, Query("Mercury"), 1)
    ending = bm25.retrieve(prepared, Query("Neptune"), 1)
    all_chunks = bm25.retrieve(prepared, Query(""), 20).evidence
    original = backends.build_original_backend("full-context", config)
    full = original.retrieve(original.prepare(history), Query("Neptune"), 1).evidence

    assert beginning.evidence[0].turn_ids == ("first",)
    assert ending.evidence[0].turn_ids == ("last",)
    assert all(len(item.text.encode()) <= 512 for item in all_chunks)
    assert sum(item.text.count("夏") for item in all_chunks) == 360
    assert all("long" in item.turn_ids for item in all_chunks if "夏" in item.text)
    assert len(full) == 1 and full[0].turn_ids == ("first", "long", "last")


@pytest.mark.parametrize("provider", [None, "deepseek", "dashscope"])
def test_chat_can_opt_out_of_deepseek_thinking(provider: str | None) -> None:
    """仅在显式配置时关闭思考，保留短裁判输出上限。"""
    config = Model.model_validate(
        {
            "base_url": "https://judge.example.test",
            "model": "judge",
            "max_output_tokens": 10,
            "disable_thinking": provider,
        }
    )

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["max_tokens"] == 10
        if provider == "deepseek":
            assert body["thinking"] == {"type": "disabled"}
            assert "enable_thinking" not in body
        elif provider == "dashscope":
            assert body["enable_thinking"] is False
            assert "thinking" not in body
        else:
            assert "thinking" not in body
            assert "enable_thinking" not in body
        return httpx.Response(
            200, json={"model": "judge", "choices": [{"message": {"content": "yes"}}]}
        )

    calls: list[ModelCall] = []
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        chat = Chat(Http(client, "fixture", config), config)
        assert (
            chat.complete("Synthetic yes/no question", on_call=calls.append).text
            == "yes"
        )
    assert calls[0].status == 200


@pytest.mark.parametrize(
    "reasons",
    [
        ["date_parser_unavailable"],
        ["embedding_timeout", "date_parser_unavailable"],
        ["reranker_timeout"],
    ],
)
def test_reject_degraded_empty_recall(config: Config, reasons: list[str]) -> None:
    assert config.mnemotrace
    payload = {
        "evidence": [],
        "source_messages": None,
        "source_messages_truncated": False,
        "degraded_reasons": reasons,
        "rerank_applied": False,
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    with httpx.Client(transport=transport) as client:
        backend = MnemoTrace(
            Http(client, "mnemotrace", config.mnemotrace), config, "owner"
        )
        with pytest.raises(EvaluationError, match="召回发生降级"):
            backend.retrieve(PreparedSpace("d" * 32, {}, []), Query("问题"), 1)


def test_mnemotrace_retrieve_formats_validity_timestamps(config: Config) -> None:
    """召回证据保留事实类型、有效期、日程和原始精度。"""
    assert config.mnemotrace is not None
    mid = "a" * 32
    sid = "b" * 32
    payload = {
        "evidence": [
            {
                "text": "Visit museum.",
                "kind": "PLAN",
                "schedule": {
                    "start": None,
                    "end": None,
                    "deadline": {"value": "2023-01-20T00:00:00Z", "precision": "DAY"},
                },
                "valid_at": {"value": "2023-01-08T12:49:00Z", "precision": "SECOND"},
                "invalid_at": None,
                "source_message_ids": [mid],
            },
            {
                "text": "Lived in Seattle.",
                "kind": "STATE",
                "schedule": None,
                "valid_at": {"value": "2022-01-01T00:00:00Z", "precision": "SECOND"},
                "invalid_at": {"value": "2023-01-01T00:00:00Z", "precision": "SECOND"},
                "source_message_ids": [mid],
            },
            {
                "text": "Old membership.",
                "kind": "STATE",
                "schedule": None,
                "valid_at": None,
                "invalid_at": {"value": "2023-03-01T00:00:00Z", "precision": "SECOND"},
                "source_message_ids": [mid],
            },
            {
                "text": "Prefers concise replies.",
                "kind": "STATE",
                "schedule": None,
                "valid_at": None,
                "invalid_at": None,
                "source_message_ids": [mid],
            },
        ],
        "source_messages": None,
        "source_messages_truncated": False,
        "degraded_reasons": [],
        "rerank_applied": False,
    }

    seen_bodies: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, json=payload)

    prepared = PreparedSpace(sid, {mid: ("s1", "t1")}, [])
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = MnemoTrace(Http(client, "mnemotrace", config.mnemotrace), config, "u")
        retrieved = backend.retrieve(
            prepared, Query("museum", "2023-05-01T00:00:00Z"), 10
        )
        backend.retrieve(prepared, Query("museum"), 10)

    assert seen_bodies == [
        {
            "query": "museum",
            "top_k": 10,
            "track_usage": False,
            "rerank": False,
            "reference_time": "2023-05-01T00:00:00Z",
        },
        {"query": "museum", "top_k": 10, "track_usage": False, "rerank": False},
    ]

    assert [item.text for item in retrieved.evidence] == [
        "Visit museum. (kind=PLAN, valid_at=2023-01-08T12:49:00+00:00 (SECOND), deadline=2023-01-20 (DAY))",
        "Lived in Seattle. (kind=STATE, valid_at=2022-01-01T00:00:00+00:00 (SECOND), invalid_at=2023-01-01T00:00:00+00:00 (SECOND))",
        "Old membership. (kind=STATE, invalid_at=2023-03-01T00:00:00+00:00 (SECOND))",
        "Prefers concise replies. (kind=STATE)",
    ]


@pytest.mark.parametrize(
    "total,source,expected", [(4096, 1536, True), (40, 1536, False), (4096, 10, False)]
)
def test_pack_whole_sources_with_two_budgets(
    config: Config, total: int, source: int, expected: bool
) -> None:
    assert config.mnemotrace
    memory = config.mnemotrace.model_copy(
        update={"include_source_messages": True, "source_max_tokens": source}
    )
    reader = reader_for(
        config.model_copy(update={"evidence_tokens": total, "mnemotrace": memory})
    )
    messages = tuple(
        SourceMessage(
            message_id=key * 32,
            session_id="s",
            turn_id=key,
            role="assistant",
            content=text,
            sent_at=None,
            created_at="2026-01-01T00:00:00Z",
        )
        for key, text in (("a", "长" * 700), ("b", "详情"))
    )
    retrieval = Retrieval(
        evidence=(Evidence(text="事实" * 5, session_ids=("s",), turn_ids=("a", "b")),),
        is_ranked=True,
        sources_mappable=True,
        source_messages=messages,
    )
    context = reader.pack(retrieval, full=False)
    assert context.sources_truncated and reader.token_count(context.text) <= total
    assert context.source_tokens <= source
    assert context.source_ids == (("b" * 32,) if expected else ())
    assert ("详情" in context.text) is expected
    assert "2026-01-01" not in context.text
    skipped = retrieval.model_copy(
        update={"evidence": (Evidence(text="x" * (total + 1)), *retrieval.evidence)}
    )
    packed_skip = reader.pack(skipped, full=False)
    assert (
        packed_skip.candidate_ranks == (2,)
        and not packed_skip.source_ids
        and packed_skip.sources_truncated
    )
    if expected:
        assert "[M1 | assistant] 详情" in context.text
        dated = messages[1].model_copy(update={"sent_at": "2020-01-01T10:00:00Z"})
        packed = reader.pack(
            retrieval.model_copy(update={"source_messages": (dated,)}), full=False
        )
        assert "[M1 | assistant | sent_at=2020-01-01T10:00:00Z]" in packed.text
    assert "长" not in context.text and context.text.startswith("事实" * 5)


def test_sources_follow_response_not_server_internal_limits(config: Config) -> None:
    """评测按来源映射核验返回值，允许服务使用不同的字符和读取数量预算。"""
    assert config.mnemotrace
    settings = config.mnemotrace.model_copy(update={"include_source_messages": True})
    mids = [f"{i:032x}" for i in range(129)]
    mapping = {mid: ("s", mid) for mid in mids}
    raw = {
        "evidence": [
            {
                "kind": "STATE",
                "schedule": None,
                "valid_at": None,
                "invalid_at": None,
                "text": "合成事实",
                "source_message_ids": mids,
            }
        ],
        "source_messages": [
            {
                "message_id": mids[-1],
                "session_id": "c" * 32,
                "role": "user",
                "content": "甲" * 8001,
                "sent_at": None,
                "created_at": "2026-01-01T00:00:00Z",
            }
        ],
        "source_messages_truncated": True,
        "degraded_reasons": [],
        "rerank_applied": False,
    }
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=raw))
    with httpx.Client(transport=transport) as client:
        backend = MnemoTrace(
            Http(client, "mnemotrace", settings),
            config.model_copy(update={"mnemotrace": settings}),
            "owner",
        )
        space = PreparedSpace("d" * 32, mapping, [])
        result = backend.retrieve(space, Query("问题"), 1)
        assert result.source_messages_truncated
        assert result.source_messages[0].message_id == mids[-1]
        raw["source_messages_truncated"] = False
        with pytest.raises(EvaluationError, match="原文截断"):
            backend.retrieve(space, Query("问题"), 1)


@pytest.mark.parametrize("invalid", ["outside_history", "outside_top_k", "duplicate"])
def test_rejects_unbound_source_messages(config: Config, invalid: str) -> None:
    """服务响应不能带入其他历史、超出要求排名或重复的原文。"""
    assert config.mnemotrace
    settings = config.mnemotrace.model_copy(
        update={"include_source_messages": True, "source_top_k": 1}
    )
    first, second = "a" * 32, "b" * 32
    message = {
        "message_id": second if invalid == "outside_top_k" else first,
        "session_id": "c" * 32,
        "role": "assistant",
        "content": "合成文本",
        "sent_at": None,
        "created_at": "2026-01-01T00:00:00Z",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["source_top_k"] == 1
        return httpx.Response(
            200,
            json={
                "evidence": [
                    {
                        "kind": "STATE",
                        "schedule": None,
                        "valid_at": None,
                        "invalid_at": None,
                        "text": "合成事实",
                        "source_message_ids": [mid],
                    }
                    for mid in (first, second)
                ],
                "source_messages": [message] * (2 if invalid == "duplicate" else 1),
                "source_messages_truncated": False,
                "degraded_reasons": [],
                "rerank_applied": False,
            },
        )

    mapping = {second: ("s", "t2")}
    if invalid != "outside_history":
        mapping[first] = ("s", "t1")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = MnemoTrace(
            Http(client, "mnemotrace", settings),
            config.model_copy(update={"mnemotrace": settings}),
            "owner",
        )
        with pytest.raises(EvaluationError, match="原文来源"):
            backend.retrieve(PreparedSpace("d" * 32, mapping, []), Query("问题"), 2)


def test_pack_skips_whole_candidates_without_changing_ranks(config: Config) -> None:
    """超长计划不会留下正文或残缺日程，分隔符也计入预算。"""
    plan = Evidence(
        text="Trip (kind=PLAN, invalid_at=2026-06-05 (DAY), start=2026-06-20 (DAY))"
    )
    short = Evidence(text="ok")
    reader = reader_for(config.model_copy(update={"evidence_tokens": 6}))
    items = (plan, short, plan, short)
    assert reader.select_candidates(items, full=False) == ("ok\n\nok", (2, 4))
    assert reader.select_candidates((plan,), full=False) == ("", ())
    assert reader.select_candidates(items, full=True) == (
        "\n\n".join(e.text for e in items),
        (1, 2, 3, 4),
    )
    assert reader.select_candidates((short, Evidence(text="abc")), full=False) == (
        "ok",
        (1,),
    )
