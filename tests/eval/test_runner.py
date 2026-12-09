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
    ModelCall,
    Session,
    Turn,
)
from eval.http import Chat, Http
from eval.mnemotrace import MnemoTrace, PreparedSpace
from eval.runner import (
    preflight,
    reader_for,
)


def test_preflight_reports_base_prompt_limit_for_bm25(
    config: Config, dataset: Dataset
) -> None:
    config = config.model_copy(
        update={"backends": ("bm25",), "reader_context_tokens": 50}
    )
    with pytest.raises(EvaluationError, match="题目 q1 的基础回答提示超出模型窗口"):
        preflight(config, dataset, reader_for(config))


def test_preflight_rejects_full_context_outside_model_window(
    config: Config, dataset: Dataset
) -> None:
    config = config.model_copy(update={"reader_context_tokens": 50})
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
    beginning = bm25.retrieve(prepared, "Mercury", 1)
    ending = bm25.retrieve(prepared, "Neptune", 1)
    all_chunks = bm25.retrieve(prepared, "", 20).evidence
    original = backends.build_original_backend("full-context", config)
    full = original.retrieve(original.prepare(history), "Neptune", 1).evidence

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


def test_mnemotrace_retrieve_formats_validity_timestamps(config: Config) -> None:
    """召回证据按 valid_at 与 invalid_at 组合添加时间前缀。"""
    assert config.mnemotrace is not None
    mid = "a" * 32
    sid = "b" * 32
    payload = {
        "evidence": [
            {
                "text": "Visited museum.",
                "valid_at": "2023-01-08T12:49:00Z",
                "invalid_at": None,
                "source_message_ids": [mid],
            },
            {
                "text": "Lived in Seattle.",
                "valid_at": "2022-01-01T00:00:00Z",
                "invalid_at": "2023-01-01T00:00:00Z",
                "source_message_ids": [mid],
            },
            {
                "text": "Old membership.",
                "valid_at": None,
                "invalid_at": "2023-03-01T00:00:00Z",
                "source_message_ids": [mid],
            },
            {
                "text": "Prefers concise replies.",
                "valid_at": None,
                "invalid_at": None,
                "source_message_ids": [mid],
            },
        ],
        "degraded_reason": None,
    }

    def handle(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    prepared = PreparedSpace(sid, {mid: ("s1", "t1")}, [])
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        backend = MnemoTrace(Http(client, "mnemotrace", config.mnemotrace), config, "u")
        retrieved = backend.retrieve(prepared, "museum", 10)

    assert [item.text for item in retrieved.evidence] == [
        "[2023-01-08T12:49:00Z] Visited museum.",
        "[2022-01-01T00:00:00Z to 2023-01-01T00:00:00Z] Lived in Seattle.",
        "[until 2023-03-01T00:00:00Z] Old membership.",
        "Prefers concise replies.",
    ]
