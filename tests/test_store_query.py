"""One query contract for every store that implements ``query``.

Conditions come from the DSL, so chaining and the store are exercised together.
Every store must answer the same, including for documents that lack the path:
a missing path never matches, not even for ``!=``.
"""

import pytest
from pydantic import BaseModel

from oold.backend.document_store import SimpleDictDocumentStore
from oold.backend.interface import ComparisonOperator, Condition, QueryParam

# The descriptor binding directly: nested paths are built only there, and the
# binding-dependent name would make these fail under OOLD_DESCRIPTOR_BINDING=0.
from oold.model._descriptor import LinkedBaseModel


class Geo(BaseModel):
    lat: float | None = None


class Address(BaseModel):
    city: str | None = None
    geo: Geo | None = None


class Person(LinkedBaseModel):
    id: str
    type: str | None = "qstore:Person"
    name: str | None = None
    age: int | None = None
    active: bool | None = None
    tags: list[str] | None = None
    address: Address | None = None


DOCS = {
    "ex:ada": {
        "id": "ex:ada",
        "type": "qstore:Person",
        "name": "Ada",
        "age": 36,
        "active": True,
        "tags": ["a", "b"],
        "address": {"city": "Berlin", "geo": {"lat": 52.5}},
    },
    "ex:bob": {
        "id": "ex:bob",
        "type": "qstore:Person",
        "name": "Bob",
        "age": 41,
        "active": False,
        "address": {"city": "Paris", "geo": {"lat": 48.9}},
    },
    "ex:cy": {"id": "ex:cy", "type": "qstore:Person", "name": "Cy", "age": 29},
    "ex:dee": {
        "id": "ex:dee",
        "type": "qstore:Person",
        "name": "Dee",
        "age": 41,
        "address": {"city": "Berlin"},
    },
}


@pytest.fixture(params=["dict", pytest.param("postgres", marks=pytest.mark.postgres)])
def query_store(request):
    store = request.getfixturevalue("postgres_store") if request.param == "postgres" else SimpleDictDocumentStore()
    store.store_json_dicts(DOCS)
    return store


def _matches(store, condition) -> set[str]:
    return set(store.query(QueryParam(query=condition, model_cls=Person)).nodes)


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        (lambda: Person.name == "Ada", {"ex:ada"}),
        (lambda: Person.age != 41, {"ex:ada", "ex:cy"}),
        (lambda: Person.age < 36, {"ex:cy"}),
        (lambda: Person.age <= 36, {"ex:ada", "ex:cy"}),
        (lambda: Person.age > 36, {"ex:bob", "ex:dee"}),
        (lambda: Person.age >= 41, {"ex:bob", "ex:dee"}),
        (lambda: (Person.name == "Bob") & (Person.age == 41), {"ex:bob"}),
        (lambda: (Person.name == "Ada") | (Person.name == "Cy"), {"ex:ada", "ex:cy"}),
        (lambda: Person.name == "Nobody", set()),
        # a list is not equal to one of its items
        (lambda: Person.tags == "a", set()),
        # a bool must stay a bool: coerced to 1, it never matches JSON true
        (lambda: Person.active == True, {"ex:ada"}),  # noqa: E712
        (lambda: Person.active == False, {"ex:bob"}),  # noqa: E712
    ],
    ids=[
        "eq",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "and",
        "or",
        "no-match",
        "list-is-not-its-item",
        "bool-true",
        "bool-false",
    ],
)
def test_top_level_conditions(query_store, build, expected):
    assert _matches(query_store, build()) == expected


@pytest.mark.parametrize(
    ("build", "expected"),
    [
        (lambda: Person.address.city == "Berlin", {"ex:ada", "ex:dee"}),
        (lambda: Person.address.geo.lat > 50, {"ex:ada"}),
        (lambda: Person.address.geo.lat <= 52.5, {"ex:ada", "ex:bob"}),
        # a missing path never matches, also not for !=
        (lambda: Person.address.city != "Berlin", {"ex:bob"}),
        (lambda: Person.address.geo.lat == 99, set()),
        (lambda: (Person.address.city == "Berlin") & (Person.age > 36), {"ex:dee"}),
        (lambda: (Person.address.city == "Paris") | (Person.address.geo.lat > 52), {"ex:ada", "ex:bob"}),
        (lambda: (Person.address.city == "Berlin") & (Person.age == 41) | (Person.name == "Cy"), {"ex:dee", "ex:cy"}),
    ],
    ids=["eq", "deeper", "le", "ne-skips-missing", "no-match", "and", "or", "and-or"],
)
def test_nested_path_conditions(query_store, build, expected):
    assert _matches(query_store, build()) == expected


def test_a_path_into_a_scalar_does_not_match(query_store):
    condition = Condition(field="name.first", operator=ComparisonOperator.EQ, value="Ada")

    assert _matches(query_store, condition) == set()


@pytest.mark.parametrize(
    "field",
    ["address..city", ".address", "address.", "tags.0", "meta.2024", "http://example.org/p", "address.city-name"],
    ids=["empty-inner", "empty-head", "empty-tail", "digit-index", "digit-key", "iri", "hyphen"],
)
def test_a_path_that_is_not_identifiers_is_rejected_at_construction(field):
    """A path is what attribute chaining produces: Python identifiers only.

    Rejected before any store sees it, so no store can read it differently -
    Postgres used to take a digit segment as an array index for != and ranges.
    """
    with pytest.raises(ValueError, match="not a Python identifier"):
        Condition(field=field, operator=ComparisonOperator.EQ, value="x")


def test_a_document_that_is_none_never_matches():
    store = SimpleDictDocumentStore()
    store.store_json_dicts({"ex:gone": None})

    assert store._query(Condition(field="name", operator=ComparisonOperator.EQ, value="x")) == set()


def test_a_condition_keeps_a_bool_a_bool():
    """Every backend renders the value by its Python type; True must not arrive as 1."""
    assert Condition(field="active", operator=ComparisonOperator.EQ, value=True).value is True


def test_a_condition_without_an_operator_means_equality(query_store):
    """The in-memory store used to raise KeyError on it while Postgres compared."""
    assert Condition(field="name", value="Ada").operator == ComparisonOperator.EQ
    assert Condition(field="name", operator=None, value="Ada").operator == ComparisonOperator.EQ
    assert _matches(query_store, Condition(field="name", operator=None, value="Ada")) == {"ex:ada"}
