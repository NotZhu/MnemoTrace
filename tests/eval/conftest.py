"""提供评测测试共用的合成数据和模型配置。"""

from pathlib import Path

import pytest

from eval import mnemotrace, tokenizer
from eval.benchmarks.data import Dataset, Release
from eval.config import Config, Memory, Model, ReaderModel
from eval.contracts import Case, Query, Reference, Session, Turn
from tests.eval.support import EVENT_TIME


class _ByteEncoding:
    def encode(self, text: str) -> list[int]:
        return list(text.encode())

    def decode(self, tokens: list[int]) -> str:
        return bytes(tokens).decode(errors="ignore")


@pytest.fixture
def dataset() -> Dataset:
    """返回带有真实来源标记和独立金标的合成样本。"""
    return Dataset(
        Release(revision="fixture", question_count=1, files={}),
        (
            Case(
                "q1",
                "history",
                Query("Which format?", EVENT_TIME),
                Reference("single-session-user", "SECRET-GOLD", ("s1",)),
            ),
        ),
        {
            "history": (
                Session(
                    "s1", (Turn("t1", "user", "format XLSX", EVENT_TIME),), EVENT_TIME
                ),
            )
        },
    )


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """配置本地假端点及无需下载的确定性 tokenizer。"""
    monkeypatch.setattr(tokenizer, "_load_deepseek", _ByteEncoding)
    monkeypatch.setattr(mnemotrace, "sleep", lambda _: None)
    return Config(
        benchmark="longmemeval-s",
        data_dir=tmp_path,
        reader=ReaderModel(
            context_tokens=2000,
            base_url="http://127.0.0.1:8001/v1",
            model="reader",
            max_output_tokens=5,
        ),
        judge=Model(
            base_url="http://127.0.0.1:8002/v1", model="judge", max_output_tokens=5
        ),
        mnemotrace=Memory(
            base_url="http://127.0.0.1:8000",
            version="fixture",
            write_model="writer",
            decision_model="decision",
            embedding_model="embedder",
            rerank=False,
        ),
    )
