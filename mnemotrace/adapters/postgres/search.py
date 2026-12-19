"""在当前连接和快照内计算向量与词法候选。"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow, args_row
from psycopg.types.json import Jsonb

from ...domain.ids import FactId, SpaceId
from ...domain.vector import scale_by_max_abs
from ...ports.storage import (
    ComparisonHits,
    ComparisonQuery,
    SearchHits,
    validate_embedding_dimension,
)
from .fact_filters import FactConditions


def cosine_vector(vector: Sequence[float]) -> list[float]:
    """等比缩放向量，避免 pgvector 单精度计算的溢出和下溢。

    Args:
        vector: 待校验的向量分量。

    Returns:
        与输入向量同方向、最大分量绝对值为 1 的列表。

    Raises:
        ValueError: 向量为空、维度超过上限、含非有限分量或所有分量为零。
    """
    validate_embedding_dimension(len(vector))
    return scale_by_max_abs(vector)


async def embedding_dim(
    conn: AsyncConnection[TupleRow], space_id: SpaceId, embedding_space: str
) -> int | None:
    """读取空间内指定模型的登记维度。

    Args:
        conn: 当前会话的连接。
        space_id: 查询限定的空间标识。
        embedding_space: 向量模型及版本标识。

    Returns:
        模型的登记维度，尚未登记时为 None。

    Raises:
        ValueError: 嵌入空间标识为空白。
    """
    if not embedding_space.strip():
        raise ValueError("embedding_space 须为非空标识")
    async with conn.cursor(row_factory=args_row(int)) as cursor:
        await cursor.execute(
            """
            SELECT dim FROM mnemotrace.embedding_spaces
            WHERE space_id = %s AND embedding_space = %s
            """,
            (space_id.value, embedding_space),
        )
        return await cursor.fetchone()


def _hit(fact_id: str, score: float) -> tuple[FactId, float]:
    return FactId(fact_id), score


_RANK_HITS = sql.SQL("""
    SELECT fact_id, score FROM scored
    WHERE %(min_score)s::double precision IS NULL OR score >= %(min_score)s
    ORDER BY score DESC, fact_id ASC LIMIT %(limit)s
    """)

_VECTOR_SEARCH = sql.SQL("""
    WITH eligible AS MATERIALIZED (
        SELECT v.fact_id, v.embedding
        FROM mnemotrace.fact_vectors AS v
        JOIN mnemotrace.facts AS f
          ON f.space_id = v.space_id AND f.fact_id = v.fact_id
        WHERE {} AND v.embedding_space = %(embedding_space)s
    ), scored AS (
        SELECT fact_id,
               1 - (embedding OPERATOR(public.<=>) {vector})
                   AS score
        FROM eligible
    )
    """)

# 标量子查询让全文条件进入索引扫描，物化结果避免重复扫描覆盖分数。
# IS TRUE 让事实筛选在评分前执行，同时避免其成为影响 PGroonga 得分的索引条件。
_LEXICAL_SEARCH = sql.SQL("""
    WITH query AS (
        SELECT public.pgroonga_condition(
            string_agg(public.pgroonga_query_escape(term), ' OR '),
            index_name => 'mnemotrace.facts_text_pgroonga'
        ) AS condition
        FROM (
            SELECT DISTINCT token->>'value' AS term
            FROM unnest(public.pgroonga_tokenize(
                {query}, 'tokenizer', 'TokenBigram', 'normalizer', 'NormalizerNFKC150'
            )) AS tokens(token)
            WHERE (token->>'value') COLLATE pg_catalog.pg_unicode_fast ~ '[[:alnum:]]'
        ) AS words
        HAVING count(*) > 0
    ), scored AS MATERIALIZED (
        SELECT f.fact_id, public.pgroonga_score(f.tableoid, f.ctid) AS score
        FROM mnemotrace.facts AS f
        WHERE EXISTS (SELECT FROM query)
          AND f.space_id OPERATOR(public.&=) %(space_id)s
          AND f.text OPERATOR(public.&@~) (SELECT condition FROM query)
          AND ({}) IS TRUE
    )
    SELECT scored.fact_id, scored.score FROM scored
    LEFT JOIN unnest({semantic_ids}) WITH ORDINALITY
        AS semantic(fact_id, semantic_rank) USING (fact_id)
    WHERE %(min_score)s::double precision IS NULL OR score >= %(min_score)s
    ORDER BY score DESC, semantic_rank ASC NULLS LAST, scored.fact_id ASC
    LIMIT %(limit)s
    """)


@asynccontextmanager
async def _lexical_index(conn: AsyncConnection[TupleRow]) -> AsyncIterator[None]:
    """顺序扫描只返回零分，查询结束后用保存点恢复规划设置。"""
    async with conn.transaction(force_rollback=True):
        await conn.execute("SET LOCAL enable_seqscan = off")
        yield


def vector_statement(conditions: FactConditions) -> sql.Composed:
    """构造单次精确向量检索，与批量查旧共用评分和排序规则。"""
    return (
        _VECTOR_SEARCH.format(
            conditions.where(), vector=sql.SQL("%(vector)s::float8[]::public.vector")
        )
        + _RANK_HITS
    )


def lexical_statement(conditions: FactConditions) -> sql.Composed:
    """构造单次词法检索，与批量查旧共用评分和排序规则。"""
    return _LEXICAL_SEARCH.format(
        conditions.where(),
        query=sql.Placeholder("query"),
        semantic_ids=sql.SQL("%(semantic_ids)s::text[]"),
    )


# 查旧覆盖完整时间线，仅按各自的有效区间排除已错开的旧事实。
_OVERLAP = sql.SQL("""
    f.space_id = %(space_id)s
    AND (b.start_at IS NULL OR f.invalid_at IS NULL OR f.invalid_at > b.start_at)
    AND (b.end_at IS NULL OR f.valid_at IS NULL OR f.valid_at < b.end_at)
    """)
_BATCH = sql.SQL("""
    SELECT b.idx, hit.fact_id, hit.score
    FROM {inputs} AS b
    CROSS JOIN LATERAL ({search}) AS hit
    ORDER BY b.idx, hit.score DESC, {tie_break} hit.fact_id
    """)

# OFFSET 0 阻止子查询被展开，避免为每条旧事实重复转换输入向量。
_BATCH_VECTORS = _BATCH.format(
    inputs=sql.SQL("""(
        SELECT idx, start_at, end_at, components::public.vector AS embedding
        FROM jsonb_to_recordset(%(inputs)s)
            AS items(idx int, start_at float8, end_at float8, components float8[])
        OFFSET 0
    )"""),
    search=_VECTOR_SEARCH.format(_OVERLAP, vector=sql.SQL("b.embedding")) + _RANK_HITS,
    tie_break=sql.SQL(""),
)
_BATCH_LEXICAL = _BATCH.format(
    inputs=sql.SQL("""(
        SELECT idx, start_at, end_at, body, ids, components::public.vector AS embedding
        FROM jsonb_to_recordset(%(inputs)s)
            AS items(idx int, start_at float8, end_at float8, body text, ids text[],
                     components float8[])
        OFFSET 0
    )"""),
    # 先取词法前几名，不补位。内层 OFFSET 0 让向量按候选 ID 查找，
    # 避免连接展开后为每条候选扫描同一嵌入空间的大量向量。
    search=sql.SQL("""
        SELECT ranked.fact_id, ranked.score
        FROM ({ranked}) AS ranked
        CROSS JOIN LATERAL (
            SELECT v.embedding FROM mnemotrace.fact_vectors AS v
            WHERE v.space_id = %(space_id)s AND v.embedding_space = %(embedding_space)s
              AND v.fact_id = ranked.fact_id
            OFFSET 0
        ) AS matched
        WHERE 1 - (matched.embedding OPERATOR(public.<=>) b.embedding) >= %(lexical_min_cosine)s
        """).format(
        ranked=_LEXICAL_SEARCH.format(
            _OVERLAP, query=sql.SQL("b.body"), semantic_ids=sql.SQL("b.ids")
        )
    ),
    tie_break=sql.SQL("array_position(b.ids, hit.fact_id) ASC NULLS LAST,"),
)


async def _batch_hits(
    conn: AsyncConnection[TupleRow],
    statement: sql.Composed,
    inputs: list[dict[str, object]],
    space_id: SpaceId,
    limit: int,
    *,
    embedding_space: str,
    min_score: float | None = None,
    lexical_min_cosine: float | None = None,
) -> list[SearchHits]:
    groups: list[list[tuple[FactId, float]]] = [[] for _ in inputs]
    async with conn.cursor() as cursor:
        await cursor.execute(
            statement,
            {
                "inputs": Jsonb(inputs),
                "space_id": space_id.value,
                "limit": limit,
                "min_score": min_score,
                "lexical_min_cosine": lexical_min_cosine,
                "embedding_space": embedding_space,
            },
            prepare=False,
        )
        async for index, fact_id, score in cursor:
            groups[index].append(_hit(fact_id, score))
    return [tuple(group) for group in groups]


async def search_comparisons(
    conn: AsyncConnection[TupleRow],
    space_id: SpaceId,
    queries: Sequence[ComparisonQuery],
    embedding_space: str,
    dim: int | None,
    min_cosine: float,
    lexical_min_cosine: float,
    limit: int,
) -> tuple[ComparisonHits, ...]:
    """先批量查向量，再用每组的向量名次打破词法同分。"""
    rows: list[dict[str, object]] = []
    for index, item in enumerate(queries):
        vector = cosine_vector(item.vector)
        if dim is not None and len(vector) != dim:
            raise ValueError("查询向量与嵌入空间登记的维度不一致")
        rows.append(
            {
                "idx": index,
                "start_at": item.valid_at,
                "end_at": item.invalid_at,
                "components": vector,
            }
        )
    if dim is None:
        return tuple(ComparisonHits((), ()) for _ in queries)
    vectors = await _batch_hits(
        conn,
        _BATCH_VECTORS,
        rows,
        space_id,
        limit,
        embedding_space=embedding_space,
        min_score=min_cosine,
    )
    for row, item, hits in zip(rows, queries, vectors, strict=True):
        row["body"] = item.text.replace("\x00", " ")
        row["ids"] = [key.value for key, _ in hits]
    async with _lexical_index(conn):
        lexical = await _batch_hits(
            conn,
            _BATCH_LEXICAL,
            rows,
            space_id,
            limit,
            embedding_space=embedding_space,
            lexical_min_cosine=lexical_min_cosine,
        )
    return tuple(ComparisonHits(v, l) for v, l in zip(vectors, lexical, strict=True))


async def search_vectors(
    conn: AsyncConnection[TupleRow],
    conditions: FactConditions,
    vector: Sequence[float],
    embedding_space: str,
    min_score: float | None,
    limit: int,
) -> list[tuple[FactId, float]]:
    """在符合事实条件的同模型向量中执行精确余弦检索。

    Args:
        conn: 当前会话的连接。
        conditions: 含空间约束的事实筛选条件。
        vector: 已校验并缩放的查询向量。
        embedding_space: 查询对应的嵌入空间标识。
        min_score: 包含下界的最低分数，None 表示不限。
        limit: 最大候选数。

    Returns:
        按分数倒序排列的事实标识和分数，同分按事实标识升序排列。
    """
    statement = vector_statement(conditions)
    async with conn.cursor(row_factory=args_row(_hit)) as cursor:
        await cursor.execute(
            statement,
            {
                **conditions.params,
                "vector": vector,
                "embedding_space": embedding_space,
                "min_score": min_score,
                "limit": limit,
            },
        )
        return await cursor.fetchall()


async def search_lexical(
    conn: AsyncConnection[TupleRow],
    conditions: FactConditions,
    query: str,
    min_score: float | None,
    limit: int,
    semantic_ids: Sequence[FactId],
) -> list[tuple[FactId, float]]:
    """按词项命中和词法得分选择事实候选。

    Args:
        conn: 当前会话的连接。
        conditions: 含空间约束的事实筛选条件。
        query: 待分词的查询文本。
        min_score: 包含下界的最低分数，None 表示不限。
        limit: 最大候选数。
        semantic_ids: 仅用于词法同分时排序的向量命中序列。

    Returns:
        按词法分数降序排列，同分时向量名次靠前的优先，最后按事实标识升序。
    """
    statement = lexical_statement(conditions)
    async with (
        _lexical_index(conn),
        conn.cursor(row_factory=args_row(_hit)) as cursor,
    ):
        await cursor.execute(
            statement,
            {
                **conditions.params,
                "query": query.replace("\x00", " "),
                "semantic_ids": list(
                    dict.fromkeys(item.value for item in semantic_ids)
                ),
                "min_score": min_score,
                "limit": limit,
            },
            prepare=False,
        )
        return await cursor.fetchall()
