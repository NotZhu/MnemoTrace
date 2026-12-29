"""评测测试共用的 HTTP 替身和运行入口。"""

import json
from dataclasses import dataclass, field

import httpx
from pydantic import JsonValue

from eval import runner
from eval.benchmarks.data import Dataset
from eval.config import Config
from eval.contracts import Case
from eval.reader import Reader
from eval.results.artifacts import Manifest, Store
from eval.spaces import RunSpaces

SPACE_ID = "1" * 32
OTHER_SPACE_ID = "2" * 32
SESSION_ID = "session-1"
OPERATION_ID = "4" * 32
MESSAGE_ID = "5" * 32
SECOND_SPACE_ID = "6" * 32
THIRD_SPACE_ID = "7" * 32
EVENT_TIME = "2020-01-01T10:00:00+00:00"
OWNER_ID = "fixture-eval-owner"


def recall_response(count: int = 1, *, applied: bool = False) -> dict[str, JsonValue]:
    """生成与 HTTP 契约一致的合成召回响应。"""
    return {
        "evidence": [
            {
                "kind": "STATE",
                "schedule": None,
                "valid_at": None,
                "invalid_at": None,
                "text": "format XLSX",
                "source_message_ids": [MESSAGE_ID],
            }
            for _ in range(count)
        ],
        "source_messages": None,
        "source_messages_truncated": False,
        "degraded_reasons": [],
        "rerank_applied": applied,
    }


@dataclass
class FakeEvalApi:
    spaces: dict[str, str] = field(default_factory=dict)
    created: list[str] = field(default_factory=list)
    remember_keys: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    reader_prompts: list[str] = field(default_factory=list)
    fail_write: bool = False
    fail_recall: bool = True
    rerank: bool = False
    fail_delete: bool = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        port, path, method = request.url.port, request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        if port in {8001, 8002}:
            assert path == "/v1/chat/completions"
            prompt = body["messages"][0]["content"]
            if port == 8001:
                assert "SECRET-GOLD" not in prompt
                self.reader_prompts.append(prompt)
            else:
                assert "SECRET-GOLD" in prompt
            return httpx.Response(
                200,
                json={
                    "model": "reader" if port == 8001 else "judge",
                    "choices": [
                        {
                            "message": {"content": "XLSX" if port == 8001 else "no"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 2},
                },
            )
        assert "SECRET-GOLD" not in request.content.decode()
        assert port == 8000
        if path == "/v1/me":
            assert method == "GET"
            return httpx.Response(200, json={"owner_id": OWNER_ID})
        if path == "/v1/spaces" and method == "POST":
            space_id = (SPACE_ID, SECOND_SPACE_ID, THIRD_SPACE_ID)[len(self.created)]
            assert space_id not in self.spaces
            self.created.append(space_id)
            self.spaces[space_id] = body["name"]
            return httpx.Response(
                201,
                json={
                    "timezone": "UTC",
                    "memory_decay": False,
                    "space_id": space_id,
                    "name": body["name"],
                },
            )
        if path == "/v1/spaces":
            if "cursor" not in request.url.params:
                return httpx.Response(
                    200,
                    json={
                        "items": [{"space_id": OTHER_SPACE_ID, "name": "unrelated"}],
                        "next_cursor": "next",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"space_id": space_id, "name": scope}
                        for space_id, scope in self.spaces.items()
                    ],
                    "next_cursor": None,
                },
            )
        if method == "DELETE":
            space_id = path.rsplit("/", 1)[1]
            if space_id not in self.spaces:
                return httpx.Response(404)
            if self.fail_delete:
                return httpx.Response(503)
            self.deleted.append(path)
            del self.spaces[space_id]
            return httpx.Response(204)
        # 重建空间会产生新任务，同一空间的受理重试仍返回同一个 ID。
        operation_id = {SECOND_SPACE_ID: "8" * 32, THIRD_SPACE_ID: "9" * 32}.get(
            path.split("/")[3], OPERATION_ID
        )
        if path.endswith("/remember"):
            self.remember_keys.append(request.headers["Idempotency-Key"])
            assert body == {
                "session_id": SESSION_ID,
                "messages": [
                    {"role": "user", "content": "format XLSX", "sent_at": EVENT_TIME}
                ],
            }
            if len(self.remember_keys) == 1:
                raise httpx.ReadTimeout("lost acknowledgement", request=request)
            return httpx.Response(
                202,
                json={
                    "operation_id": operation_id,
                    "session_id": "session-1",
                    "status": "queued",
                },
            )
        if path.endswith(f"/operations/{operation_id}"):
            if self.fail_write:
                return httpx.Response(
                    200,
                    json={
                        "operation_id": operation_id,
                        "session_id": "session-1",
                        "status": "failed",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "operation_id": operation_id,
                    "session_id": "session-1",
                    "status": "succeeded",
                    "message_ids": [MESSAGE_ID],
                },
            )
        assert path.endswith("/recall")
        assert path.split("/")[3] in self.spaces
        sources = None
        if body.pop("include_source_messages", False):
            assert body.pop("source_top_k") == 3
            sources = [
                {
                    "message_id": MESSAGE_ID,
                    "session_id": SESSION_ID,
                    "role": "user",
                    "content": "format XLSX",
                    "sent_at": EVENT_TIME,
                    "created_at": EVENT_TIME,
                }
            ]
        assert body == {
            "query": "Which format?",
            "top_k": 15,
            "track_usage": False,
            "rerank": self.rerank,
            "reference_time": EVENT_TIME,
        }
        flag = "embedding_timeout" if self.fail_recall else None
        return httpx.Response(
            200,
            json={
                **recall_response(applied=self.rerank and not flag),
                "source_messages": sources,
                "degraded_reasons": [flag] if flag else [],
            },
        )


def make_manifest(
    config: Config,
    dataset: Dataset,
    cases: tuple[Case, ...],
    *,
    keep_spaces: bool = False,
) -> Manifest:
    return runner.make_manifest(
        config,
        dataset,
        cases,
        keep_spaces=keep_spaces,
        mnemotrace_owner_id=OWNER_ID if "mnemotrace" in config.backends else None,
    )


def execute(
    store: Store, dataset: Dataset, reader: Reader, client: httpx.Client
) -> None:
    runner.execute(
        store, dataset, reader, client, spaces=RunSpaces.connect(store, client)
    )


def cleanup(
    store: Store, client: httpx.Client, *, confirm_uncertain: bool = False
) -> None:
    RunSpaces.connect(store, client, cleanup_only=True).cleanup(
        confirm_uncertain=confirm_uncertain
    )
