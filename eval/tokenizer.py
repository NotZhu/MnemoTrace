"""加载评测用的文本 tokenizer 并按 token 预算保留原文前缀。"""

from functools import cache
from hashlib import sha256
from pathlib import Path
from typing import Protocol, cast

import httpx
import tiktoken
from huggingface_hub import hf_hub_download
from tokenizers import Tokenizer as HubTokenizer  # type: ignore[import-untyped]

from .contracts import EvaluationError

DEFAULT_TOKENIZER = "deepseek-v4.1-flash"
_DEEPSEEK_REPO = "deepseek-ai/DeepSeek-V4.1-Flash"
_DEEPSEEK_REVISION = "314113f8a7dadb388215396ba5fbee2c610a04d6"
_DEEPSEEK_SHA256 = "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"
_DEEPSEEK_BYTES = 6_367_257
_CACHE_DIR = Path(__file__).resolve().parents[1] / ".artifacts" / "eval-tokenizers"


class TextTokenizer(Protocol):
    """为证据和回答提示提供统一的纯文本编码。"""

    def encode(self, text: str) -> list[int]: ...

    def decode(self, tokens: list[int]) -> str: ...


class _TiktokenText:
    def __init__(self, encoding: tiktoken.Encoding) -> None:
        self._encoding = encoding

    def encode(self, text: str) -> list[int]:
        return self._encoding.encode(text, disallowed_special=())

    def decode(self, tokens: list[int]) -> str:
        return self._encoding.decode(tokens, errors="ignore")


class _DeepSeekText:
    def __init__(self, encoding: HubTokenizer) -> None:
        self._encoding = encoding
        # 历史里的控制标记按原文切分，消息封装由模型端处理。
        self._encoding.encode_special_tokens = True

    def encode(self, text: str) -> list[int]:
        encoded = self._encoding.encode(text, add_special_tokens=False)
        return cast(list[int], encoded.ids)

    def decode(self, tokens: list[int]) -> str:
        return cast(str, self._encoding.decode(tokens, skip_special_tokens=False))


@cache
def _load_deepseek() -> TextTokenizer:
    try:
        path = hf_hub_download(
            _DEEPSEEK_REPO,
            "tokenizer.json",
            revision=_DEEPSEEK_REVISION,
            token=False,
            cache_dir=_CACHE_DIR,
        )
        with Path(path).open("rb") as file:
            contents = file.read(_DEEPSEEK_BYTES + 1)
    except (OSError, httpx.HTTPError) as error:
        raise EvaluationError(f"无法加载 {DEFAULT_TOKENIZER} tokenizer") from error
    if (
        len(contents) != _DEEPSEEK_BYTES
        or sha256(contents).hexdigest() != _DEEPSEEK_SHA256
    ):
        raise EvaluationError(f"{DEFAULT_TOKENIZER} tokenizer 校验失败")
    return _DeepSeekText(HubTokenizer.from_buffer(contents))


def load_tokenizer(name: str) -> TextTokenizer:
    """按配置加载 DeepSeek 或指定的 tiktoken 编码。"""
    if name == DEFAULT_TOKENIZER:
        return _load_deepseek()
    return _TiktokenText(tiktoken.get_encoding(name))


def text_prefix(
    tokenizer: TextTokenizer, text: str, tokens: list[int], limit: int
) -> str:
    """返回预算内的原文前缀，丢弃被切断的多字节字符。"""
    if len(tokens) <= limit:
        return text
    for end in range(limit, 0, -1):
        prefix = tokenizer.decode(tokens[:end])
        if text.startswith(prefix) and len(tokenizer.encode(prefix)) <= limit:
            return prefix
    return ""
