"""在当前连接和快照内计算向量与词法候选。"""

from collections.abc import Sequence

from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow, args_row

from ...domain.ids import FactId, SpaceId
from ...domain.vector import scale_by_max_abs
from ...ports.storage import validate_embedding_dimension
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
               1 - (embedding OPERATOR(public.<=>) %(vector)s::float8[]::public.vector)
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
                %(query)s, 'tokenizer', 'TokenBigram', 'normalizer', 'NormalizerNFKC150'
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
    """)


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
    statement = _VECTOR_SEARCH.format(conditions.where()) + _RANK_HITS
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
) -> list[tuple[FactId, float]]:
    """按词项命中和词法得分选择事实候选。

    Args:
        conn: 当前会话的连接。
        conditions: 含空间约束的事实筛选条件。
        query: 待分词的查询文本。
        min_score: 包含下界的最低分数，None 表示不限。
        limit: 最大候选数。

    Returns:
        按分数倒序排列的事实标识和分数，同分按事实标识升序排列。
    """
    statement = _LEXICAL_SEARCH.format(conditions.where()) + _RANK_HITS
    async with (
        conn.transaction(force_rollback=True),
        conn.cursor(row_factory=args_row(_hit)) as cursor,
    ):
        # 顺序扫描只返回零分，查询结束后用保存点恢复规划设置。
        await conn.execute("SET LOCAL enable_seqscan = off")
        await cursor.execute(
            statement,
            {
                **conditions.params,
                "query": query.replace("\x00", " "),
                "min_score": min_score,
                "limit": limit,
            },
            prepare=False,
        )
        return await cursor.fetchall()
