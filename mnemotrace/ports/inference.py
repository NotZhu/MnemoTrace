"""定义文本生成、结构化补全和批量嵌入端口。"""

from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from math import isfinite
from numbers import Real
from typing import Literal, NamedTuple, Protocol, overload


class Completion(NamedTuple):
    """保存模型补全正文及结束原因。

    Attributes:
        text: 生成的正文。
        finish_reason: 供应商报告的结束原因，缺失时为 None。
    """

    text: str
    finish_reason: str | None = None


class CompletionOutputError(RuntimeError):
    """补全输出失败，记录本次补全已请求的纠错轮数，不含传输重试。"""

    correction_rounds: int = 0


class CompletionTruncated(CompletionOutputError):
    """模型输出在完成之前被截断。"""


class CompletionRefused(CompletionOutputError):
    """模型拒绝执行本次请求。"""


class ValidationIssue(NamedTuple):
    """保存校验规则和受控字段路径。"""

    rule: str
    path: str | None = None

    def __str__(self) -> str:
        return f"Field path {self.path}: {self.rule}" if self.path else self.rule


class InvalidStructuredOutput(CompletionOutputError):
    """模型输出违反 JSON、schema 或应用契约。

    Args:
        rule: 单条规则或按字段顺序排列的问题。不含原始输入或模型输出。
        path: 单条规则的字段路径，只使用 schema 字段名和数组索引。
        phase: 发现问题的校验阶段，应用解析默认报告 domain。
    """

    def __init__(
        self,
        rule: str | Sequence[ValidationIssue],
        *,
        path: str | None = None,
        phase: Literal["json", "schema", "domain"] = "domain",
    ) -> None:
        self.phase = phase
        self.issues = (
            (ValidationIssue(rule, path),) if isinstance(rule, str) else tuple(rule)
        )
        super().__init__(str(self.issues[0]))


class InferenceError(RuntimeError):
    """推理请求失败或上游响应协议异常。

    Args:
        *args: 异常说明参数。
        kind: 诊断用的受控错误类别，缺失时为 None。
        status_code: 有 HTTP 响应时的状态码，缺失时为 None。
        attempt_id: 本地生成的传输尝试标识，缺失时为 None。
    """

    def __init__(
        self,
        *args: object,
        kind: str | None = None,
        status_code: int | None = None,
        attempt_id: str | None = None,
    ) -> None:
        self._kind = kind
        self._status_code = status_code
        self._attempt_id = attempt_id
        super().__init__(*args)

    @property
    def kind(self) -> str | None:
        """诊断用的受控错误类别。"""
        return self._kind

    @property
    def status_code(self) -> int | None:
        """有 HTTP 响应时的状态码。"""
        return self._status_code

    @property
    def attempt_id(self) -> str | None:
        """本地生成的传输尝试标识。"""
        return self._attempt_id


class InferenceInputTooLarge(InferenceError):
    """推理输入超出模型的上下文预算。"""


class DecisionModel(Protocol):
    """对共享事实中的独立布尔问题返回真值概率。"""

    def fits(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> bool:
        """检查整个请求及其中任一问题是否在预算内。"""
        ...

    async def decide(
        self, *, state: Mapping[str, object], questions: Mapping[str, str]
    ) -> Mapping[str, float]:
        """按问题 ID 返回完整概率，不接受部分结果。"""
        ...


class LLM(Protocol):
    """提供单次文本或结构化补全。"""

    def structured_prompt_fits(
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
    ) -> bool:
        """检查含纠错预留的输入预算。"""
        ...

    async def complete(self, *, system: str, prompt: str) -> Completion:
        """根据系统指令和提示生成完整文本。

        适配器将供应商的截断和拒答状态转换为对应异常。

        Args:
            system: 系统指令。
            prompt: 待补全的提示。

        Returns:
            可编码为 UTF-8 的完整文本及供诊断的结束原因。

        Raises:
            CompletionTruncated: 输出在完成之前被截断。
            CompletionRefused: 模型拒绝执行请求。
            InferenceError: 请求失败或上游响应协议异常。
            TimeoutError: 请求或整次补全超过时限。
        """
        ...

    def stream_complete(self, *, system: str, prompt: str) -> AsyncGenerator[str, None]:
        """根据系统指令和提示流式生成文本增量。

        调用方可提前关闭生成器以释放上游响应。适配器将截断和拒答转换为对应异常。

        Args:
            system: 系统指令。
            prompt: 待补全的提示。

        Yields:
            可编码为 UTF-8 的非空文本增量。

        Raises:
            CompletionTruncated: 输出在完成之前被截断。
            CompletionRefused: 模型拒绝执行请求。
            InferenceError: 请求失败或上游响应协议异常。
            TimeoutError: 请求或整次流式补全超过时限。
        """
        ...

    @overload
    async def complete_json(
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: None = None,
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> Mapping[str, object]: ...

    @overload
    async def complete_json[T](
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: Callable[[Mapping[str, object]], T],
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> T: ...

    async def complete_json[T](
        self,
        *,
        system: str,
        prompt: str,
        schema: Mapping[str, object],
        parse: Callable[[Mapping[str, object]], T] | None = None,
        enforce_context_budget: bool = False,
        max_corrections: Literal[1, 2] = 1,
    ) -> Mapping[str, object] | T:
        """生成符合请求 schema 的 JSON 对象。

        根对象及嵌套对象用 properties 声明属性，全部成员列入 required，
        并设置 additionalProperties 为 false。数组用单一 items schema，
        可用非负整数 maxItems 限制元素数量。
        标量支持 string、integer、number、boolean、null 及标量 enum。
        可空字段用两项 anyOf 表达，一项为 null，另一项为受支持的非空 schema。
        各 schema 节点可用 description 字符串说明字段含义，不参与实例校验。
        适配器在返回前验证模型输出的结构、字段类型和字符串的 UTF-8 合法性。

        Args:
            system: 系统指令。
            prompt: 待补全的提示。
            schema: 描述结构化输出的受支持 JSON Schema 子集。
            parse: 在 schema 校验后解析应用对象。仅领域错误参与纠错，
                JSON 和 schema 错误直接结束。
            enforce_context_budget: 为真时在首次发送前检查完整结构化输入。
                纠错始终估算预算。若上游已接受超出本地估算的首次请求，
                可将省略错答的纠错请求交由上游判断。
            max_corrections: 适用纠错时的额外生成轮数上限。

        Returns:
            直接返回已通过 schema 校验的对象，或 parse 转换后的结果。

        Raises:
            ValueError: 请求 schema 无效或包含不支持的结构。
            CompletionTruncated: 输出在完成之前被截断。
            CompletionRefused: 模型拒绝执行请求。
            InvalidStructuredOutput: 输出无法解析或违反 schema 或应用契约。
                纠错请求因上下文预算无法继续时，传播原校验错误。
            InferenceInputTooLarge: 启用 enforce_context_budget 时，首次请求超出
                模型的上下文预算，或上游以输入超限拒绝首次请求。
            InferenceError: 请求失败或上游响应协议异常。
            TimeoutError: 请求或整次补全超过时限。
        """
        ...


class Embedder(Protocol):
    """将输入文本转换为同一嵌入空间中的向量。"""

    @property
    def embedding_space(self) -> str:
        """标识生成向量所用的嵌入空间。

        Returns:
            可供索引写入和查询共用的稳定模型及版本标识。
        """
        ...

    @property
    def dim(self) -> int:
        """读取此端口生成的向量维度。

        Returns:
            每条向量的固定分量数，为正整数。
        """
        ...

    async def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """按输入顺序生成一一对应的向量。

        适配器校验模型输出的批次大小、向量长度、分量有限性与非零要求。

        Args:
            texts: 待嵌入的文本序列。

        Returns:
            向量序列，每条向量长度为 dim，至少一个分量非零，分量须为有限实数
            且不含布尔值。空输入对应空序列。

        Raises:
            InferenceError: 请求失败或上游返回无效向量。
            TimeoutError: 请求或整批嵌入超过时限。
        """
        ...


def validate_embedding_batch(
    vectors: object, *, expected_count: int, dimension: int
) -> tuple[tuple[float, ...], ...]:
    """校验嵌入结果并按原顺序返回浮点向量。

    Args:
        vectors: 推理返回的向量批次。
        expected_count: 本批输入文本数。
        dimension: 嵌入端口声明的维度。

    Returns:
        通过校验的浮点向量元组。

    Raises:
        InferenceError: 批次数量、向量维度或向量分量违反端口契约。
    """
    if (
        not isinstance(vectors, Sequence)
        or isinstance(vectors, (str, bytes, bytearray))
        or len(vectors) != expected_count
    ):
        raise InferenceError("嵌入结果的向量数量须与输入数量一致")

    batch: list[tuple[float, ...]] = []
    for vector in vectors:
        if not isinstance(vector, Sequence) or isinstance(
            vector, (str, bytes, bytearray)
        ):
            raise InferenceError("嵌入结果须返回数值序列")
        if not vector or len(vector) != dimension:
            raise InferenceError("嵌入向量维度与 Embedder 配置不一致")
        components: list[float] = []
        for value in vector:
            # 原生数值占多数，优先跳过 Real 的抽象类型检查。
            if type(value) not in (float, int) and (
                isinstance(value, bool) or not isinstance(value, Real)
            ):
                raise InferenceError("嵌入向量分量须为有限实数")
            try:
                component = float(value)
            except (OverflowError, TypeError, ValueError):
                raise InferenceError("嵌入向量分量须为有限实数") from None
            if not isfinite(component):
                raise InferenceError("嵌入向量分量须为有限实数")
            components.append(component)
        if not any(components):
            raise InferenceError("嵌入向量不能全为零")
        batch.append(tuple(components))
    return tuple(batch)
