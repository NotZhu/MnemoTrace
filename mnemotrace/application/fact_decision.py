"""将事实配对转换为三问，按问题编号还原关系判定。"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Literal, NamedTuple

from ..domain.fact import Fact
from ..domain.ids import EntityId, FactId
from ..domain.temporal import FactKind, Schedule, TemporalValue
from ..domain.values import EntityRef, LiteralValue, Predicate
from ..ports.inference import InvalidStructuredOutput
from .fact_matching import FactPair

type Verdict = Literal["duplicate", "coexists", "conflict", "unknown"]

_RULES = """1. Determine what each fact asserts

Use the text, participants, roles, and meaning of the relationship to check the
attributes, conditions, negation, scope, and key values. Distinguish plans, events
that have occurred, ongoing states, and who made each statement. Different predicates
or affirmative and negative phrasings can express the same relationship. If the
object types differ, you can still compare setting values that the text clearly states.

subject and object.entity share the same entity numbering. The same number refers
to the same bound entity. Interpret different numbers according to their respective
identities. A shared name alone is insufficient to establish that they are the same entity.

2. Choose one verdict

- Use duplicate when both facts express the same assertion, with matching participants,
  roles, conditions, scope, affirmation or negation, key values, and event instances.
  Confirmations of the same ongoing state at different times can be duplicates.
- Use coexists when the facts are clearly unrelated or can both hold. This includes
  different attributes, different scopes, multiple values that can coexist, and separate
  occurrences of an event.
- Use conflict only when one assertion necessarily invalidates the other.
  If both can be true within their respective scopes, use coexists.
  Examples include an explicit end, a handoff of a role, or incompatible values for a
  single-valued attribute, setting, or current state. A differing value for the same
  single-valued state in the same scope is still a conflict if invalid_at is null for
  the old fact, even without explicit switch wording.
- Use unknown when the facts may describe the same thing but identity, role, or scope
  is insufficient to determine their relationship.

3. Interpret time within the scope stated by each fact

A historical statement applies only to the period it describes.
Time values are UTC epoch seconds with evidence precision. Compare the actual
assertions; sharing a calendar unit, topic or location is not enough for a match.
Different kinds are never duplicates. A rescheduled PLAN replaces the same
commitment only if it is clearly a change, not a separate occurrence.
For EVENT versus PLAN, use conflict only for explicit cancellation of that
specific plan. Actual completion and a plan coexist. Separate EVENT instances
coexist; a later description of the same event can add details without replacing it.
An EVENT can terminate a STATE only if it explicitly ends that state.
Compare values within their stated scope and time range. Similar wording,
different dates, or recency alone are insufficient to establish a conflict. Determine
whether an old fact has ended from its own validity interval. The backend computes the
order of validity periods, evidence coverage, and the actual end time.

For example, if the old fact "The user mainly takes the subway to work" has no known
end time, pair it with "The user now mainly bikes to work" and return conflict.
If the second fact says only "The user now mainly bikes when going out on weekends,"
return coexists.
"""


class Question(Enum):
    """稳定的协议短编号，歧义问题沿用专项实验的 s。"""

    DUPLICATE = "d"
    CONFLICT = "c"
    AMBIGUITY = "s"

    def key(self, pair_index: int) -> str:
        return f"p{pair_index}{self.value}"


_QUESTIONS = (
    (Question.DUPLICATE, "Are they duplicates as defined?"),
    (Question.CONFLICT, "Do they conflict as defined?"),
    (
        Question.AMBIGUITY,
        (
            "Is essential information about identity, reference, roles, scope, "
            "conditions, or event instance missing, making the relationship "
            "indeterminate? Answer no if the facts are clearly unrelated or the "
            "relationship can be decided. Answer yes if there are multiple "
            "plausible referents and the relationship depends on which is meant."
        ),
    ),
)
_AMBIGUITY_THRESHOLD = 0.3
_DUPLICATE_THRESHOLD = 0.5
_CONFLICT_THRESHOLD = 0.5


@dataclass(frozen=True)
class FactComparison:
    """保存模型对单对事实的裁决。"""

    pair: FactPair
    verdict: Verdict


class _ComparisonInput(NamedTuple):
    text: str
    subject: EntityRef
    predicate: Predicate
    object: EntityRef | LiteralValue
    kind: FactKind
    schedule: Schedule | None
    valid_at: TemporalValue | None
    invalid_at: TemporalValue | None


@dataclass(frozen=True)
class ComparisonScores:
    duplicate: float
    conflict: float
    ambiguity: float

    def verdict(self) -> Verdict:
        """先排除歧义、平票和相互矛盾的判定。"""
        if self.ambiguity >= _AMBIGUITY_THRESHOLD:
            return "unknown"
        if (
            self.duplicate == _DUPLICATE_THRESHOLD
            or self.conflict == _CONFLICT_THRESHOLD
        ):
            return "unknown"
        if self.duplicate > _DUPLICATE_THRESHOLD:
            return "unknown" if self.conflict > _CONFLICT_THRESHOLD else "duplicate"
        return "conflict" if self.conflict > _CONFLICT_THRESHOLD else "coexists"


class DecisionBatch(NamedTuple):
    """保存单批配对顺序和发送给模型的共享状态与问题。"""

    pairs: tuple[FactPair, ...]
    state: dict[str, object]
    questions: dict[str, str]

    def resolve(self, answers: Mapping[str, float]) -> dict[FactPair, FactComparison]:
        if answers.keys() != self.questions.keys():
            raise InvalidStructuredOutput("裁决结果未精确覆盖问题")
        results = {}
        for index, pair in enumerate(self.pairs):
            scores = ComparisonScores(
                duplicate=answers[Question.DUPLICATE.key(index)],
                conflict=answers[Question.CONFLICT.key(index)],
                ambiguity=answers[Question.AMBIGUITY.key(index)],
            )
            results[pair] = FactComparison(pair, scores.verdict())
        return results


def comparison_input(fact: Fact) -> _ComparisonInput:
    # 只有送入模型的字段决定是否重判，提交时另用锁内最新证据和敏感标记。
    return _ComparisonInput(
        fact.text,
        fact.subject,
        fact.predicate,
        fact.object,
        fact.kind,
        fact.schedule,
        fact.valid_at,
        fact.invalid_at,
    )


def build_decision_batch(
    pairs: tuple[FactPair, ...], facts: Mapping[FactId, Fact]
) -> DecisionBatch:
    """按配对中首次出现的顺序为事实和实体分配批内编号。"""
    fact_ids = tuple(dict.fromkeys(fact_id for pair in pairs for fact_id in pair))
    fact_numbers = {fact_id: index for index, fact_id in enumerate(fact_ids, start=1)}
    entity_numbers: dict[EntityId, int] = {}
    rows = []
    for fact_id in fact_ids:
        fact = comparison_input(facts[fact_id])
        subject = entity_numbers.setdefault(
            fact.subject.entity_id, len(entity_numbers) + 1
        )
        if isinstance(fact.object, EntityRef):
            target: dict[str, object] = {
                "entity": entity_numbers.setdefault(
                    fact.object.entity_id, len(entity_numbers) + 1
                )
            }
        else:
            target = {"value": fact.object.value}
        rows.append(
            {
                "id": fact_numbers[fact_id],
                "subject": subject,
                "predicate": fact.predicate.value,
                "object": target,
                "text": fact.text,
                "kind": fact.kind.value,
                "schedule": asdict(fact.schedule) if fact.schedule else None,
                "valid_at": asdict(fact.valid_at) if fact.valid_at else None,
                "invalid_at": asdict(fact.invalid_at) if fact.invalid_at else None,
            }
        )
    questions = {}
    for pair_index, (left, right) in enumerate(pairs):
        prefix = (
            f"Independently compare fact id {fact_numbers[left]} with fact id "
            f"{fact_numbers[right]} under the rules. "
        )
        for question, instruction in _QUESTIONS:
            questions[question.key(pair_index)] = prefix + instruction
    return DecisionBatch(pairs, {"facts": rows, "rules": _RULES}, questions)
