"""验证双路检索、模型维度和事实索引的事务一致性。"""

from dataclasses import replace
from math import inf, nan, nextafter

import pytest
from psycopg import AsyncConnection, sql
from psycopg.rows import TupleRow

from mnemotrace.adapters.postgres import PostgresStorage
from mnemotrace.adapters.postgres import search as postgres_search
from mnemotrace.adapters.postgres.fact_filters import fact_conditions
from mnemotrace.domain.entity import Entity
from mnemotrace.domain.ids import FactId, SpaceId
from mnemotrace.domain.values import Label
from mnemotrace.ports.queries import FactFilter, FactQuery

from .conftest import PgDatabase
from .sample import fact, message, pool, run, space

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("value", [nan, inf, -inf])
def test_postgres_rejects_nonfinite_query_values(
    database: PgDatabase, value: float
) -> None:
    """拒绝非有限查询参数，显式有效时点可覆盖默认时点。"""

    async def exercise() -> None:
        scope = space()
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            async with storage.session(scope.id) as reader:
                with pytest.raises(ValueError, match="reference_time"):
                    await reader.query_facts(FactQuery(), reference_time=value)
                assert (
                    await reader.query_facts(
                        FactQuery(filters=FactFilter(valid_at=10.0)),
                        reference_time=value,
                    )
                    == ()
                )
                with pytest.raises(ValueError, match="min_score"):
                    await reader.search_lexical(
                        "星河项目",
                        1,
                        filters=FactFilter(),
                        reference_time=10.0,
                        min_score=value,
                    )
                with pytest.raises(ValueError, match="min_score"):
                    await reader.search_vectors(
                        (1.0, 0.0),
                        1,
                        filters=FactFilter(),
                        reference_time=10.0,
                        min_score=value,
                        embedding_space="fixture",
                    )

    run(exercise())


def test_vector_top_k_filters_scope_before_ranking(
    database: PgDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """更近的不可见向量不占候选名额，同分稳定按 ID 排序。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope, sibling = space(), space()
            await storage.create_space(scope)
            await storage.create_space(sibling)
            subject = Entity(scope.id, "甲")
            foreign_subject = Entity(sibling.id, "乙")
            foreign_fact = fact(foreign_subject, "foreign")
            async with storage.session(sibling.id, write=True) as writer:
                await writer.upsert_entity(foreign_subject)
                await writer.save_facts((foreign_fact,), changed_at=15.0)
                await writer.upsert_vectors(
                    ((foreign_fact.id, (1.0, 0.0, 0.0)),), embedding_space="v1"
                )
            source_a, source_b = message(scope, "sa"), message(scope, "sb")
            label = Label("food")
            a = replace(
                fact(subject, "a", provenance=(source_a.id, source_b.id)),
                valid_at=10.0,
                labels=(label,),
            )
            b = replace(a, id=FactId("b"))
            unrelated = tuple(fact(subject, f"outside-{i}") for i in range(30))
            secret = replace(a, id=FactId("secret"), sensitive=True)
            closed = replace(b, id=FactId("closed"), invalid_at=11.0, expired_at=15.0)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                for session_id in {source_a.session_id, source_b.session_id}:
                    await writer.register_session(session_id)
                await writer.append_messages((source_a, source_b))
                await writer.save_facts(
                    (b, a, secret, closed, *unrelated), changed_at=15.0
                )
                await writer.upsert_vectors(
                    (
                        (b.id, (4.0, 3.0)),
                        (a.id, (1.0, 0.0)),
                        (a.id, (4.0, 3.0)),
                        *(
                            (item.id, (1.0, 0.0))
                            for item in (*unrelated, secret, closed)
                        ),
                    ),
                    embedding_space="v1",
                )
                await writer.upsert_vectors(
                    ((a.id, (1e300, 0.0, 1e300)),), embedding_space="v2"
                )
                for invalid in (
                    (0.0, 0.0),
                    (nan, 0.0),
                    (1.0, inf),
                    (1.0, 0.0, 0.0),
                    (),
                ):
                    with pytest.raises(ValueError):
                        await writer.upsert_vectors(
                            ((a.id, invalid),), embedding_space="v1"
                        )
                with pytest.raises(ValueError):
                    await writer.upsert_vectors(
                        ((a.id, (0.0, 1.0)), (foreign_fact.id, (1.0, 0.0))),
                        embedding_space="invalid-batch",
                    )
            lookups: list[tuple[SpaceId, str]] = []
            embedding_dim = postgres_search.embedding_dim

            async def count_lookup(
                conn: AsyncConnection[TupleRow], space_id: SpaceId, embedding_space: str
            ) -> int | None:
                lookups.append((space_id, embedding_space))
                return await embedding_dim(conn, space_id, embedding_space)

            monkeypatch.setattr(postgres_search, "embedding_dim", count_lookup)
            async with storage.session(scope.id) as reader:
                filters = FactFilter(
                    subject=a.subject,
                    predicate=a.predicate,
                    labels=(label,),
                    provenance=(source_b.id, source_a.id),
                    exclude_sensitive=True,
                )
                hits = await reader.search_vectors(
                    (1.0, 0.0),
                    2,
                    filters=filters,
                    reference_time=20.0,
                    embedding_space="v1",
                )
                assert [item for item, _ in hits] == [a.id, b.id]
                assert [score for _, score in hits] == pytest.approx([0.8, 0.8])
                threshold = hits[0][1]
                assert (
                    await reader.search_vectors(
                        (1.0, 0.0),
                        1,
                        filters=filters,
                        reference_time=20.0,
                        embedding_space="v1",
                        min_score=threshold,
                    )
                    == hits[:1]
                )
                assert (
                    await reader.search_vectors(
                        (1.0, 0.0),
                        2,
                        filters=filters,
                        reference_time=20.0,
                        embedding_space="v1",
                        min_score=nextafter(threshold, inf),
                    )
                    == ()
                )
                (second_model,) = await reader.search_vectors(
                    (1e-300, 0.0, 1e-300),
                    2,
                    filters=filters,
                    reference_time=20.0,
                    embedding_space="v2",
                )
                assert second_model[0] == a.id
                assert second_model[1] == pytest.approx(1.0)
                assert (
                    await reader.search_vectors(
                        (1.0,),
                        2,
                        filters=filters,
                        reference_time=20.0,
                        embedding_space="invalid-batch",
                    )
                    == ()
                )
                for invalid_query in ((1.0,), (0.0, 0.0), (nan, 0.0)):
                    with pytest.raises(ValueError):
                        await reader.search_vectors(
                            invalid_query,
                            2,
                            filters=filters,
                            reference_time=20.0,
                            embedding_space="v1",
                        )
                assert await reader.search_vectors(
                    (1.0, 0.0),
                    2,
                    filters=FactFilter(state="history"),
                    reference_time=20.0,
                    embedding_space="v1",
                ) == ((closed.id, 1.0),)
            assert lookups == [
                (scope.id, "v1"),
                (scope.id, "v2"),
                (scope.id, "invalid-batch"),
            ]

    run(exercise())


def test_lexical_search_uses_fact_text_and_same_filter_semantics(
    database: PgDatabase,
) -> None:
    """C locale 下仍支持中英词项、阈值和过滤顺序。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "entityonly")
            a = fact(subject, "a", text="喝乌龙 AZ938 developed PostgreSQL")
            b = replace(a, id=FactId("b"))
            hidden = replace(a, id=FactId("0"), sensitive=True)
            different_text = fact(subject, "other", text="软件质量")
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((b, a, hidden, different_text), changed_at=20.0)
            async with storage.session(scope.id) as reader:
                filters = FactFilter(exclude_sensitive=True)
                for query in (
                    "乌龙",
                    "乌龙、ＡＺ９３８",
                    "龙",
                    "az938",
                    "develops",
                    "乌龙\x00develops",
                ):
                    hits = await reader.search_lexical(
                        query, 2, filters=filters, reference_time=20.0
                    )
                    assert [item for item, _ in hits] == [a.id, b.id]
                    threshold = hits[0][1]
                    assert threshold > 0.0
                    assert (
                        await reader.search_lexical(
                            query,
                            1,
                            filters=filters,
                            reference_time=20.0,
                            min_score=threshold,
                        )
                        == hits[:1]
                    )
                    assert (
                        await reader.search_lexical(
                            query,
                            2,
                            filters=filters,
                            reference_time=20.0,
                            min_score=nextafter(threshold, inf),
                        )
                        == ()
                    )
                for query in ("|&！", "entityonly"):
                    hits = await reader.search_lexical(
                        query, 3, filters=filters, reference_time=20.0
                    )
                    assert hits == (), query
                literal = await reader.search_lexical(
                    '"develops" -PostgreSQL', 3, filters=filters, reference_time=20.0
                )
                assert [item for item, _ in literal] == [a.id, b.id]

    run(exercise())


def test_lexical_plan_materializes_only_eligible_facts(database: PgDatabase) -> None:
    """正文广泛命中时，只物化通过可见性筛选的事实得分。"""

    async def exercise() -> None:
        scope = space()
        subject = Entity(scope.id, "合成实体")
        visible = fact(subject, "visible", text="common term")
        hidden = tuple(
            replace(visible, id=FactId(f"hidden-{index}"), sensitive=True)
            for index in range(300)
        )
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id=scope.owner_id)
            await storage.create_space(scope)
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((visible, *hidden), changed_at=20.0)

        conditions = fact_conditions(
            scope.id, FactFilter(exclude_sensitive=True), reference_time=20.0
        )
        statement = (
            sql.SQL("EXPLAIN (ANALYZE, BUFFERS, VERBOSE, FORMAT JSON) ")
            + postgres_search._LEXICAL_SEARCH.format(conditions.where())
            + postgres_search._RANK_HITS
        )
        async with await AsyncConnection.connect(database.runtime) as conn:
            await conn.execute("SET LOCAL enable_seqscan = off")
            cursor = await conn.execute(
                statement,
                {**conditions.params, "query": "common", "min_score": None, "limit": 3},
                prepare=False,
            )
            row = await cursor.fetchone()
            assert row is not None
        (scoring_plan,) = (
            node
            for node in row[0][0]["Plan"]["Plans"]
            if node.get("Subplan Name", "").startswith("CTE ")
            and any("pgroonga_score" in output for output in node.get("Output", ()))
        )
        assert scoring_plan["Actual Rows"] == 1

    run(exercise())


def test_dual_search_and_fact_load_share_snapshot_with_concurrent_writer(
    database: PgDatabase,
) -> None:
    """两路检索和候选加载都看到授权读事务开始时的事实。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "甲")
            old, new = fact(subject, "old"), fact(subject, "new")
            async with storage.session(scope.id, write=True) as writer:
                await writer.upsert_entity(subject)
                await writer.save_facts((old,), changed_at=20.0)
                await writer.upsert_vectors(((old.id, (1.0,)),), embedding_space="v1")
            filters = FactFilter(exclude_sensitive=True)
            async with storage.session(scope.id) as snapshot:
                assert await snapshot.search_vectors(
                    (1.0,),
                    3,
                    filters=filters,
                    reference_time=20.0,
                    embedding_space="v1",
                ) == ((old.id, 1.0),)
                async with storage.session(scope.id, write=True) as writer:
                    await writer.save_facts(
                        (replace(old, sensitive=True), new), changed_at=30.0
                    )
                    await writer.upsert_vectors(
                        ((new.id, (1.0,)),), embedding_space="v1"
                    )
                hits = await snapshot.search_lexical(
                    "乌龙", 3, filters=filters, reference_time=20.0
                )
                assert [item for item, _ in hits] == [old.id]
                assert await snapshot.get_facts(
                    (old.id, new.id), exclude_sensitive=True
                ) == {
                    old.id: old,
                }
            async with storage.session(scope.id) as fresh:
                assert await fresh.search_vectors(
                    (1.0,),
                    3,
                    filters=filters,
                    reference_time=20.0,
                    embedding_space="v1",
                ) == ((new.id, 1.0),)
                hits = await fresh.search_lexical(
                    "乌龙", 3, filters=filters, reference_time=20.0
                )
                assert [item for item, _ in hits] == [new.id]

    run(exercise())


@pytest.mark.parametrize(
    "vector_failure", (False, True), ids=("after-index", "vector-error")
)
def test_fact_and_both_indexes_roll_back_together(
    database: PgDatabase, vector_failure: bool
) -> None:
    """发布异常一起回滚消息、事实、变更记录、嵌入登记和索引。"""

    async def exercise() -> None:
        async with pool(database.runtime) as connections:
            storage = PostgresStorage(connections, owner_id="owner")
            scope = space()
            await storage.create_space(scope)
            subject = Entity(scope.id, "甲")
            source = message(scope, "unpublished-source")
            candidate = fact(subject, "unpublished", provenance=(source.id,))
            filters = FactFilter()
            async with storage.session(scope.id, write=True) as writer:
                await writer.register_session(source.session_id)
            expected = ValueError if vector_failure else RuntimeError
            match = "范数" if vector_failure else "发布中断"
            with pytest.raises(expected, match=match):
                async with storage.session(scope.id, write=True) as writer:
                    await writer.append_messages((source,))
                    await writer.upsert_entity(subject)
                    await writer.save_facts((candidate,), changed_at=20.0)
                    vector = (0.0,) if vector_failure else (1.0,)
                    await writer.upsert_vectors(
                        ((candidate.id, vector),), embedding_space="v1"
                    )
                    assert await writer.search_lexical(
                        "乌龙", 1, filters=filters, reference_time=20.0
                    )
                    raise RuntimeError("发布中断")
            async with storage.session(scope.id) as reader:
                assert await reader.get_messages((source.id,)) == {}
                assert await reader.get_fact(candidate.id) is None
                assert await reader.list_fact_changes(candidate.id) == ()
                assert (
                    await reader.search_lexical(
                        "乌龙", 1, filters=filters, reference_time=20.0
                    )
                    == ()
                )
                assert (
                    await reader.search_vectors(
                        (1.0, 0.0),
                        1,
                        filters=filters,
                        reference_time=20.0,
                        embedding_space="v1",
                    )
                    == ()
                )

    run(exercise())
