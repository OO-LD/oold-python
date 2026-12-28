"""Pins the observable behaviour of LocalSparqlBackend, so its internals can be optimized."""

import json

import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.compare import isomorphic

from oold.backend.sparql import LocalSparqlBackend, _construct_node

EX = "https://example.com/"
NAME = URIRef("https://schema.org/name")
KNOWS = URIRef("https://schema.org/knows")


def _doc(name, knows=(), label=None):
    doc = {"@id": EX + name, str(NAME): [{"@value": label or name}]}
    if knows:
        doc[str(KNOWS)] = [{"@id": EX + other} for other in knows]
    return doc


def _backend(*docs):
    backend = LocalSparqlBackend()
    for doc in docs:
        backend.store_jsonld_dicts({doc["@id"]: doc})
    return backend


def _as_graph(jsonld_dict) -> Graph:
    graph = Graph()
    graph.parse(data=json.dumps(jsonld_dict), format="json-ld")
    return graph


def test_store_replaces_the_previous_triples_of_a_subject():
    backend = _backend(_doc("a", knows=["b"]))
    backend.store_jsonld_dicts({EX + "a": _doc("a", label="renamed")})
    assert set(backend.graph.predicate_objects(URIRef(EX + "a"))) == {(NAME, Literal("renamed"))}


def test_store_leaves_other_subjects_alone():
    backend = _backend(_doc("a"), _doc("b", knows=["a"]))
    backend.store_jsonld_dicts({EX + "a": _doc("a")})
    assert len(backend.graph) == 3


def test_store_twice_is_idempotent():
    backend = _backend(_doc("a", knows=["b"]))
    before = len(backend.graph)
    backend.store_jsonld_dicts({EX + "a": _doc("a", knows=["b"])})
    assert len(backend.graph) == before


def test_resolve_accepts_full_iris_and_the_ex_prefix():
    backend = _backend(_doc("a"))
    by_iri = backend.resolve_iris([EX + "a"])[EX + "a"]
    assert backend.resolve_iris(["ex:a"])["ex:a"] == by_iri
    assert by_iri["@id"] == EX + "a"


def test_resolve_returns_one_entry_per_requested_iri():
    backend = _backend(_doc("a"), _doc("b"), _doc("c"))
    assert list(backend.resolve_iris([EX + "c", EX + "a"])) == [EX + "c", EX + "a"]


def test_resolve_matches_the_sparql_construct_it_replaces():
    backend = _backend(_doc("a", knows=["b", "c"]), _doc("b", knows=["a"]), _doc("c"))
    for name in "abc":
        iri = EX + name
        expected = backend.graph.query(_construct_node(f"FILTER (?s = <{iri}>)")).graph
        assert isomorphic(_as_graph(backend.resolve_iris([iri])[iri]), expected)


def test_an_unknown_prefix_still_fails_loudly():
    with pytest.raises(Exception, match="Unknown namespace prefix"):
        LocalSparqlBackend().resolve_iris(["foo:a"])


def test_resolving_a_missing_iri_gives_none():
    backend = _backend(_doc("a"))
    assert backend.resolve_iris([EX + "missing"]) == {EX + "missing": None}
    assert backend.resolve_iris(["ex:missing"]) == {"ex:missing": None}


def test_resolving_found_and_missing_iris_together():
    backend = _backend(_doc("a"))
    result = backend.resolve_iris([EX + "missing", EX + "a"])
    assert list(result) == [EX + "missing", EX + "a"]
    assert result[EX + "missing"] is None
    assert result[EX + "a"]["@id"] == EX + "a"


def test_storing_none_deletes_the_subject_only():
    backend = _backend(_doc("a", knows=["b"]), _doc("b"))
    assert backend.store_jsonld_dicts({EX + "a": None}).success
    assert (URIRef(EX + "a"), None, None) not in backend.graph
    assert backend.resolve_iris([EX + "a"]) == {EX + "a": None}
    assert backend.resolve_iris([EX + "b"])[EX + "b"]["@id"] == EX + "b"


def test_storing_none_for_an_unknown_subject_is_a_no_op():
    backend = _backend(_doc("a"))
    before = len(backend.graph)
    assert backend.store_jsonld_dicts({EX + "unknown": None}).success
    assert len(backend.graph) == before


def test_store_through_the_backend_interface_deletes_on_none():
    from oold.backend.interface import StoreParam

    backend = _backend(_doc("a"))
    backend.store(StoreParam(nodes={EX + "a": None}))
    assert len(backend.graph) == 0


_HALF_VALID = {
    "@graph": [
        {"@id": EX + "a", str(NAME): "new"},
        # an invalid literal: the JSON-LD parser raises on this node, after the first
        {"@id": EX + "b", str(NAME): {"@value": "x", "@type": 5}},
    ]
}


def test_a_batch_that_fails_to_parse_leaves_the_graph_untouched():
    """Staged (the default): every document is parsed before anything is written."""
    backend = _backend(_doc("a", label="old"))
    with pytest.raises(TypeError):
        backend.store_jsonld_dicts({EX + "c": _doc("c"), EX + "a": _HALF_VALID})
    assert set(backend.graph.objects(URIRef(EX + "a"), NAME)) == {Literal("old")}
    assert not set(backend.graph.subjects(NAME, Literal("c")))


def test_streaming_trades_atomicity_for_speed():
    """The documented cost of streaming=True: a half-parsed document stays half-written."""
    backend = LocalSparqlBackend(streaming=True)
    backend.store_jsonld_dicts({EX + "a": _doc("a", label="old")})
    with pytest.raises(TypeError):
        backend.store_jsonld_dicts({EX + "a": _HALF_VALID})
    assert set(backend.graph.objects(URIRef(EX + "a"), NAME)) == {Literal("new")}


@pytest.mark.parametrize("streaming", [False, True], ids=["staged", "streaming"])
def test_document_prefixes_reach_the_namespace_table_only_when_streaming(streaming):
    backend = LocalSparqlBackend(graph=Graph(bind_namespaces="none"), streaming=streaming)
    doc = {"@context": {"zz": "https://zz.example/"}, "@id": EX + "c", "zz:name": "c"}
    backend.store_jsonld_dicts({EX + "c": doc})
    assert ("zz" in {prefix for prefix, _ in backend.graph.namespaces()}) is streaming


def test_one_document_carrying_another_subjects_triples_keeps_the_replace_order():
    """Applied in order, so b's own document replaces what a's document said about b."""
    staged = _backend()
    streamed = LocalSparqlBackend(streaming=True)
    batch = {
        EX + "a": {"@id": EX + "a", str(KNOWS): {"@id": EX + "b", str(NAME): "from-a"}},
        EX + "b": _doc("b", label="own"),
    }
    for backend in (staged, streamed):
        backend.store_jsonld_dicts(batch)
    assert set(staged.graph.objects(URIRef(EX + "b"), NAME)) == {Literal("own")}
    assert isomorphic(staged.graph, streamed.graph)


@pytest.mark.filterwarnings("ignore:ConjunctiveGraph is deprecated:DeprecationWarning")
@pytest.mark.parametrize("kind", ["Dataset", "ConjunctiveGraph"])
def test_a_named_graph_survives_staging_like_streaming(kind):
    import rdflib

    doc = {"@id": EX + "g", "@graph": [{"@id": EX + "n", str(NAME): "named"}]}
    quads = []
    for streaming in (False, True):
        graph = getattr(rdflib, kind)()
        LocalSparqlBackend(graph=graph, streaming=streaming).store_jsonld_dicts({EX + "g": doc})
        quads.append({(s, p, o, getattr(c, "identifier", c)) for s, p, o, c in graph.quads((None, None, None, None))})
    assert quads[0] == quads[1]
    assert any(o == Literal("named") for _, _, o, _ in quads[0])
