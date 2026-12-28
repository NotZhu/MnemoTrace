"""离线验证 DeepSeek tokenizer 的资产校验和文本预算。"""

from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest
import tiktoken
from tokenizers import Tokenizer, decoders, models, pre_tokenizers  # type: ignore[import-untyped]

from eval import tokenizer
from eval.config import Config
from eval.contracts import EvaluationError, Evidence
from eval.reader import Reader
from eval.runner import reader_for


def test_deepseek_budget_preserves_literal_tags_and_unicode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alphabet = sorted(pre_tokenizers.ByteLevel.alphabet())
    encoding = Tokenizer(models.BPE(dict(zip(alphabet, range(256), strict=True)), []))
    encoding.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    encoding.decoder = decoders.ByteLevel()
    encoding.add_special_tokens(["<think>"])
    asset = tmp_path / "tokenizer.json"
    encoding.save(str(asset))
    contents = asset.read_bytes()
    monkeypatch.setattr(
        tokenizer, "hf_hub_download", lambda *args, **kwargs: str(asset)
    )
    monkeypatch.setattr(tokenizer, "_DEEPSEEK_BYTES", len(contents))
    monkeypatch.setattr(tokenizer, "_DEEPSEEK_SHA256", sha256(contents).hexdigest())
    monkeypatch.setattr(
        tokenizer, "_load_deepseek", tokenizer._load_deepseek.__wrapped__
    )

    reader = Reader("deepseek-v4.1-flash", evidence_tokens=9, input_limit=2000)
    # 7 个 ASCII token 之后仅剩 2 个 token，放不下 3 字节汉字。
    assert reader.select_candidates(
        (Evidence(text="<think>夏"), Evidence(text="ok")), full=False
    ) == ("ok", (2,))

    asset.write_bytes(b" " + contents[1:])
    with pytest.raises(EvaluationError, match="tokenizer 校验失败"):
        Reader("deepseek-v4.1-flash", evidence_tokens=9, input_limit=2000)


def test_config_defaults_to_deepseek_and_honors_override(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = config.model_dump(exclude={"reader": {"tokenizer"}})
    assert Config.model_validate(settings).reader.tokenizer == "deepseek-v4.1-flash"

    encoding = Mock(spec=tiktoken.Encoding)
    encoding.encode.return_value = [1]
    get_encoding = Mock(return_value=encoding)
    monkeypatch.setattr(tiktoken, "get_encoding", get_encoding)
    settings["reader"]["tokenizer"] = "cl100k_base"
    reader = reader_for(Config.model_validate(settings))

    assert reader.select_candidates((Evidence(text="example"),), full=False) == (
        "example",
        (1,),
    )
    get_encoding.assert_called_once_with("cl100k_base")
    encoding.encode.assert_called_once_with("example", disallowed_special=())
