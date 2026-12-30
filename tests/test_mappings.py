"""Reading synonyms out of a schema chain.

The behaviour these pin down is the one the generators in oold-reference-schemas rely on, so
a change here shows up as a different published mapping set rather than as a subtle difference
in what an instance is taken to mean.
"""

import copy

import pytest

from oold.utils.mappings import (
    chain,
    context_of,
    declared_context,
    inline_scoped,
    is_exact_match,
    mapping_resolver,
    mapping_sets,
    merged_synonyms,
    promote,
    set_name,
    synonym_entries,
    synonyms_of,
)

SET_A = "https://example.org/sets/a"
SET_B = "https://example.org/sets/b"


def _schema(context, synonyms=None, **extra):
    schema = {"@context": context}
    if synonyms is not None:
        schema["x-oold-context"] = synonyms
    schema.update(extra)
    return schema


def test_context_of_merges_a_list_in_order():
    """A later entry wins, which is what makes a subschema able to override a base term."""
    schema = _schema(["ignored-remote-reference", {"a": "ex:a"}, {"a": "ex:override", "b": "ex:b"}])
    assert context_of(schema) == {"a": "ex:override", "b": "ex:b"}


def test_context_of_tolerates_a_missing_or_scalar_context():
    assert context_of({}) == {}
    assert context_of({"@context": "Remote.schema.json"}) == {}


def test_declared_context_is_base_first():
    base = _schema({"name": "ex:base_name", "shared": "ex:base"})
    derived = _schema({"name": "ex:derived_name"})
    assert declared_context([base, derived]) == {"name": "ex:derived_name", "shared": "ex:base"}


def test_mapping_sets_are_collected_over_the_whole_chain():
    """A subschema inherits its base's mappings, so a reading exists for a set it never names."""
    base = _schema(
        {"name": "ex:name"},
        {"name": {"other:name": {"x-oold-sssom": {"mapping_set_id": SET_A}}}},
    )
    derived = _schema(
        {"age": "ex:age"},
        {"age": {"other:age": {"x-oold-sssom": {"mapping_set_id": SET_B}}}},
    )
    assert mapping_sets([base, derived]) == sorted([SET_A, SET_B])


def test_an_entry_may_belong_to_several_sets():
    """The specification allows a list; the upstream generator only ever saw a string."""
    schema = _schema(
        {"name": "ex:name"},
        {"name": {"other:name": {"x-oold-sssom": {"mapping_set_id": [SET_A, SET_B]}}}},
    )
    assert mapping_sets([schema]) == sorted([SET_A, SET_B])
    assert promote(declared_context([schema]), [schema], SET_A)["name"] == "other:name"
    assert promote(declared_context([schema]), [schema], SET_B)["name"] == "other:name"


def test_promote_without_a_set_is_the_consensus_context():
    schema = _schema(
        {"name": "ex:name"},
        {"name": {"other:name": {"x-oold-sssom": {"mapping_set_id": SET_A}}}},
    )
    assert promote(declared_context([schema]), [schema], None) == {"name": "ex:name"}


def test_promote_keeps_the_primary_type_coercion():
    """Only the IRI moves; a promoted term still coerces its values the same way."""
    schema = _schema(
        {"works_for": {"@id": "ex:worksFor", "@type": "@id"}},
        {"works_for": {"other:memberOf": {"x-oold-sssom": {"mapping_set_id": SET_A}}}},
    )
    promoted = promote(declared_context([schema]), [schema], SET_A)
    assert promoted["works_for"] == {"@id": "other:memberOf", "@type": "@id"}


def test_promote_uses_reverse_rather_than_id_for_an_inverted_synonym():
    """A term definition carrying both @id and @reverse is not valid JSON-LD."""
    schema = _schema(
        {"employs": {"@id": "ex:employs", "@type": "@id"}},
        {
            "employs": {
                "other:worksFor": {
                    "@reverse": "other:worksFor",
                    "@type": "@id",
                    "x-oold-sssom": {"mapping_set_id": SET_A},
                }
            }
        },
    )
    promoted = promote(declared_context([schema]), [schema], SET_A)
    assert promoted["employs"]["@reverse"] == "other:worksFor"
    assert "@id" not in promoted["employs"]


def test_a_null_entry_is_not_a_synonym():
    """`null` removes an inherited mapping under composition; it does not add one."""
    schema = _schema({"name": "ex:name"}, {"name": {"other:name": None}})
    assert synonyms_of(schema) == {}
    assert mapping_sets([schema]) == []


def test_exact_match_is_the_default_and_others_are_excluded():
    assert is_exact_match({}) is True
    assert is_exact_match({"x-oold-sssom": {"predicate_id": "skos:exactMatch"}}) is True
    assert is_exact_match({"x-oold-sssom": {"predicate_id": "http://www.w3.org/2004/02/skos/core#exactMatch"}}) is True
    assert is_exact_match({"x-oold-sssom": {"predicate_id": "skos:closeMatch"}}) is False

    schema = _schema(
        {"name": "ex:name", "nick": "ex:nick"},
        {
            "name": {"other:name": {}},
            "nick": {"other:nick": {"x-oold-sssom": {"predicate_id": "skos:broadMatch"}}},
        },
    )
    assert [iri for iri, _, _ in synonym_entries([schema])] == ["other:name"]


@pytest.mark.parametrize(
    ("iri", "expected"),
    [
        ("https://example.org/sets/emmo", "emmo"),
        ("https://example.org/sets/emmo/", "emmo"),
        ("https://example.org/sets/emmo.sssom.tsv", "emmo"),
    ],
)
def test_set_name(iri, expected):
    assert set_name(iri) == expected


def test_chain_follows_allof_refs_base_first():
    base = {"title": "Base", "@context": {"a": "ex:a"}}
    middle = {"title": "Middle", "allOf": [{"$ref": "Base.schema.json"}]}
    derived = {"title": "Derived", "allOf": [{"$ref": "Middle.schema.json"}]}
    documents = {"Base.schema.json": base, "Middle.schema.json": middle}

    result = chain(derived, mapping_resolver(documents))

    assert [s["title"] for s in result] == ["Base", "Middle", "Derived"]


def test_chain_skips_a_reference_it_cannot_resolve():
    """A playground holds half-written input; an unreachable base must not fail the render."""
    derived = {"title": "Derived", "allOf": [{"$ref": "https://example.invalid/Nope.json"}]}
    assert [s["title"] for s in chain(derived, lambda _ref, _origin: None)] == ["Derived"]


def test_chain_reads_an_inline_allof_branch():
    derived = {"title": "Derived", "allOf": [{"@context": {"b": "ex:b"}}]}
    assert declared_context(chain(derived, None)) == {"b": "ex:b"}


def test_promote_keeps_a_scoped_context_under_a_reverse_synonym():
    """The direction of an edge does not change which terms the object at its end may use."""
    schema = _schema(
        {"part": {"@id": "ex:part", "@context": "Leaf.schema.json"}},
        {"part": {"other:hasPart": {"@reverse": "other:hasPart", "x-oold-sssom": {"mapping_set_id": SET_A}}}},
    )

    promoted = promote(declared_context([schema]), [schema], SET_A)

    assert promoted["part"] == {"@context": "Leaf.schema.json", "@reverse": "other:hasPart"}


def test_promote_keeps_a_scoped_context_under_a_synonym_that_carries_coercion():
    schema = _schema(
        {"part": {"@id": "ex:part", "@type": "@id", "@context": "Leaf.schema.json"}},
        {"part": {"other:part": {"@type": "@id", "x-oold-sssom": {"mapping_set_id": SET_A}}}},
    )

    promoted = promote(declared_context([schema]), [schema], SET_A)

    assert promoted["part"] == {"@id": "other:part", "@context": "Leaf.schema.json", "@type": "@id"}


class _Source:
    """A :class:`~oold.utils.mappings.ScopeSource` over a dict of documents.

    Stands in for a working tree, which is the point of the protocol: nothing in
    ``inline_scoped`` knows where a schema is kept.
    """

    def __init__(self, documents, chains=None):
        self.documents = documents
        self.chains = chains or {}

    def locate(self, target, origin=None):
        return target if target in self.documents else None

    def applicable_schemas(self, key):
        return [self.documents[member] for member in self.chains.get(key, [key])]


def test_inline_scoped_replaces_a_reference_by_the_context_it_names():
    source = _Source({"Leaf.schema.json": _schema({"leaf": "ex:leaf"})})
    context = {"part": {"@id": "ex:part", "@context": "Leaf.schema.json"}}

    result = inline_scoped(context, "Root.schema.json", source)

    assert result == {"part": {"@id": "ex:part", "@context": {"leaf": "ex:leaf"}}}


def test_inline_scoped_promotes_inside_the_scope_too():
    """A community reads the whole document, so an embedded object speaks the same vocabulary."""
    leaf = _schema(
        {"leaf": "ex:leaf"},
        {"leaf": {"other:leaf": {"x-oold-sssom": {"mapping_set_id": SET_A}}}},
    )
    source = _Source({"Leaf.schema.json": leaf})
    context = {"part": {"@id": "ex:part", "@context": "Leaf.schema.json"}}

    result = inline_scoped(context, "Root.schema.json", source, SET_A)

    assert result["part"]["@context"] == {"leaf": "other:leaf"}


def test_inline_scoped_reads_the_whole_chain_of_the_scoped_schema():
    base = _schema({"shared": "ex:shared"})
    leaf = _schema({"leaf": "ex:leaf"})
    source = _Source(
        {"Base.schema.json": base, "Leaf.schema.json": leaf},
        {"Leaf.schema.json": ["Base.schema.json", "Leaf.schema.json"]},
    )
    context = {"part": {"@context": "Leaf.schema.json"}}

    result = inline_scoped(context, "Root.schema.json", source)

    assert result["part"]["@context"] == {"shared": "ex:shared", "leaf": "ex:leaf"}


def test_inline_scoped_leaves_an_unreachable_reference_as_written():
    """It is the consumer's to dereference; rewriting it would invent a context."""
    context = {"part": {"@context": "https://elsewhere.example/Leaf.schema.json"}}
    assert inline_scoped(context, "Root.schema.json", _Source({})) == context


def test_inline_scoped_drops_the_scoping_on_a_cycle():
    """The scoped document's terms are already active, so flattening says the same thing."""
    source = _Source({"Root.schema.json": _schema({"a": "ex:a"})})
    context = {"part": {"@id": "ex:part", "@context": "Root.schema.json"}}

    result = inline_scoped(context, "Root.schema.json", source)

    assert result == {"part": {"@id": "ex:part"}}


def test_inline_scoped_leaves_a_term_with_no_scoped_context_alone():
    context = {"plain": "ex:plain", "typed": {"@id": "ex:typed", "@type": "@id"}}
    assert inline_scoped(context, None, _Source({})) == context


def test_inline_scoped_rejects_a_fragment_only_scoped_context():
    """A processor ignores the fragment and applies the referenced document's top-level context.

    So an embedded object silently takes the outer vocabulary. Normalising the reference away
    would hide that, and passing it through would ship it.
    """
    source = _Source({"Root.schema.json": _schema({"a": "ex:a"})})
    context = {"part": {"@id": "ex:part", "@context": "#/$defs/Leaf"}}

    with pytest.raises(ValueError, match="part"):
        inline_scoped(context, "Root.schema.json", source)


def test_inline_scoped_still_drops_the_scoping_for_a_document_naming_itself():
    """A real self-reference is a cycle, not the fragment-only spelling, and still flattens."""
    source = _Source({"Root.schema.json": _schema({"a": "ex:a"})})
    context = {"part": {"@id": "ex:part", "@context": "Root.schema.json"}}

    assert inline_scoped(context, "Root.schema.json", source) == {"part": {"@id": "ex:part"}}


def test_chain_visits_a_diamond_base_once():
    """Membership is node identity, so a base reached two ways contributes its terms once.

    `build_docs.inherited` re-reads the file per branch and lists it twice. Harmless for a
    merged context, and the reason the docstring records the difference rather than the
    corpus, which has no diamond.
    """
    base = {"title": "Base", "@context": {"a": "ex:a"}}
    left = {"title": "Left", "allOf": [{"$ref": "Base.schema.json"}]}
    right = {"title": "Right", "allOf": [{"$ref": "Base.schema.json"}]}
    documents = {"Base.schema.json": base, "Left.schema.json": left, "Right.schema.json": right}
    derived = {"title": "Derived", "allOf": [{"$ref": "Left.schema.json"}, {"$ref": "Right.schema.json"}]}

    assert [s["title"] for s in chain(derived, mapping_resolver(documents))] == ["Base", "Left", "Right", "Derived"]


def test_a_synonym_with_no_mapping_set_belongs_to_none():
    """The entry still records a correspondence; it is simply not selectable."""
    schema = _schema(
        {"name": "ex:name"},
        {"name": {"other:label": {"x-oold-sssom": {"predicate_id": "skos:exactMatch"}}}},
    )
    assert mapping_sets([schema]) == []
    assert promote(declared_context([schema]), [schema], SET_A) == {"name": "ex:name"}


def test_a_mapping_set_id_that_is_neither_a_name_nor_a_list_selects_nothing():
    schema = _schema({"name": "ex:name"}, {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": 7}}}})
    assert mapping_sets([schema]) == []


def test_chain_skips_a_malformed_allof_entry():
    """A half-written schema holds a bare string where a subschema belongs."""
    derived = {"title": "Derived", "allOf": ["Base.schema.json", {"@context": {"b": "ex:b"}}]}
    result = chain(derived, lambda _ref, _origin: None)
    assert [s["title"] for s in result if "title" in s] == ["Derived"]
    assert declared_context(result) == {"b": "ex:b"}


def test_chain_reads_an_inline_branch_and_a_ref_branch_side_by_side():
    base = {"title": "Base", "@context": {"a": "ex:a"}}
    derived = {
        "title": "Derived",
        "allOf": [{"@context": {"inline": "ex:inline"}}, {"$ref": "Base.schema.json"}],
    }
    result = chain(derived, mapping_resolver({"Base.schema.json": base}))
    assert declared_context(result) == {"inline": "ex:inline", "a": "ex:a"}


def test_chain_without_a_resolver_cannot_follow_a_ref_base():
    """The terms of a base named only by $ref are out of reach, so the branch is left alone."""
    derived = {"title": "Derived", "@context": {"own": "ex:own"}, "allOf": [{"$ref": "Base.schema.json"}]}
    result = chain(derived, None)
    assert [s["title"] for s in result] == ["Derived"]
    assert declared_context(result) == {"own": "ex:own"}


def test_a_null_entry_removes_the_inherited_synonym():
    base = _schema({"name": "ex:name"}, {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": SET_A}}}})
    derived = _schema({}, {"name": {"other:label": None}})
    assert mapping_sets([base, derived]) == []
    assert promote(declared_context([base, derived]), [base, derived], SET_A) == {"name": "ex:name"}
    assert synonym_entries([base, derived]) == []


def test_a_null_term_removes_every_synonym_it_inherited():
    base = _schema(
        {"name": "ex:name"},
        {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": SET_A}}, "other:title": {}}},
    )
    derived = _schema({}, {"name": None})
    assert merged_synonyms([base, derived]) == {}


def test_a_derived_entry_is_merged_onto_the_inherited_one():
    """Moving an entry to another set takes it out of the first one; untouched slots stay."""
    base = _schema(
        {"name": "ex:name"},
        {
            "name": {
                "other:label": {
                    "@language": "en",
                    "x-oold-sssom": {"mapping_set_id": SET_A, "predicate_id": "skos:closeMatch"},
                }
            }
        },
    )
    derived = _schema({}, {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": SET_B}}}})
    chain_ = [base, derived]
    assert mapping_sets(chain_) == [SET_B]
    assert promote(declared_context(chain_), chain_, SET_A) == {"name": "ex:name"}
    assert promote(declared_context(chain_), chain_, SET_B) == {"name": {"@id": "other:label", "@language": "en"}}
    assert not is_exact_match(merged_synonyms(chain_)["name"]["other:label"][1])


def test_the_most_derived_synonym_wins_within_one_set():
    base = _schema({"name": "ex:name"}, {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": SET_A}}}})
    derived = _schema({}, {"name": {"third:label": {"x-oold-sssom": {"mapping_set_id": SET_A}}}})
    assert promote(declared_context([base, derived]), [base, derived], SET_A) == {"name": "third:label"}


def test_keys_and_slots_compare_by_expansion_over_the_well_known_prefixes():
    """OOLD-EXT-557e: a compact and a full IRI are one key, one predicate and one set."""
    full = "http://www.w3.org/2004/02/skos/core#prefLabel"
    base = _schema({"name": "ex:name"}, {"name": {"skos:prefLabel": {"x-oold-sssom": {"mapping_set_id": SET_A}}}})
    derived = _schema({}, {"name": {full: None}})
    assert merged_synonyms([base, derived]) == {}

    exact = {"x-oold-sssom": {"predicate_id": "http://www.w3.org/2004/02/skos/core#exactMatch"}}
    assert is_exact_match(exact)
    assert not is_exact_match({"x-oold-sssom": {"predicate_id": "exactMatch"}})

    in_set = _schema({"name": "ex:name"}, {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": "sssom:a"}}}})
    assert mapping_sets([in_set]) == ["https://w3id.org/sssom/a"]
    assert promote(declared_context([in_set]), [in_set], "https://w3id.org/sssom/a") == {"name": "other:label"}


def test_a_close_match_in_the_selected_set_is_promoted():
    """Selection has no predicate filter (OOLD-EXT-4966); co-emission does (OOLD-EXT-7256)."""
    schema = _schema(
        {"name": "ex:name"},
        {"name": {"other:label": {"x-oold-sssom": {"mapping_set_id": SET_A, "predicate_id": "skos:closeMatch"}}}},
    )
    assert promote(declared_context([schema]), [schema], SET_A) == {"name": "other:label"}
    assert synonym_entries([schema]) == []


def test_chain_terminates_on_a_cycle_when_the_resolver_returns_fresh_copies():
    documents = {
        "A.json": {"title": "A", "allOf": [{"$ref": "B.json"}]},
        "B.json": {"title": "B", "allOf": [{"$ref": "A.json"}]},
    }

    def fresh(ref, _origin):
        return (ref, copy.deepcopy(documents[ref])) if ref in documents else None

    result = chain(copy.deepcopy(documents["A.json"]), fresh, "A.json")
    assert [s["title"] for s in result] == ["B", "A"]


def test_chain_hands_the_resolver_the_document_a_reference_sits_in():
    seen = []
    documents = {"m/Mid.json": {"allOf": [{"$ref": "Base.json"}]}, "m/Base.json": {"title": "Base"}}

    def resolve(ref, origin):
        seen.append((ref, origin))
        key = ref if origin is None else f"{origin.rpartition('/')[0]}/{ref}".lstrip("/")
        return (key, documents[key]) if key in documents else None

    leaf = {"allOf": [{"allOf": [{"$ref": "m/Mid.json"}]}]}
    assert chain(leaf, resolve)[0].get("title") == "Base"
    assert seen == [("m/Mid.json", None), ("Base.json", "m/Mid.json")]
