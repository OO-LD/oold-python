"""Per-provider schema preparation.

Each assertion pins a documented provider limit. If a provider widens its
subset, the test that says so should be the thing that fails.
"""

import pytest

from oold.agent import prepare, profile_for, schema_hash

RECURSIVE = {
    "type": "object",
    "$defs": {
        "Node": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                "children": {
                    "type": "array",
                    "items": {"$ref": "#/$defs/Node"},
                },
            },
            "required": ["label"],
        }
    },
    "properties": {"root": {"$ref": "#/$defs/Node"}},
    "required": ["root"],
}

CONSTRAINED = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 200},
        "count": {"type": "integer", "minimum": 0, "maximum": 10},
    },
    "required": ["name"],
}

INHERITED = {
    "@context": ["Thing.schema.json", {}],
    "x-oold-iri": "https://schema.org/Person",
    "allOf": [{"$ref": "#/$defs/Thing"}],
    "$defs": {
        "Thing": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        }
    },
    "type": "object",
    "properties": {"email": {"type": "string", "format": "email"}},
}


def keywords(node, found=None):
    found = set() if found is None else found
    if isinstance(node, dict):
        found.update(node)
        for value in node.values():
            keywords(value, found)
    elif isinstance(node, list):
        for value in node:
            keywords(value, found)
    return found


class TestCombinators:
    @pytest.mark.parametrize("provider", ["openai", "anthropic", "google"])
    def test_all_of_never_survives(self, provider):
        """allOf is rejected in strict mode by all three."""
        prepared, report = prepare(INHERITED, profile_for(provider))
        assert "allOf" not in keywords(prepared)
        assert report.dropped.get("allOf") == 1

    def test_all_of_merges_the_parent_in(self):
        prepared, _ = prepare(INHERITED, profile_for("openai"))
        assert set(prepared["properties"]) == {"name", "email"}

    def test_native_keeps_the_schema_intact(self):
        prepared, report = prepare(INHERITED, profile_for("native"))
        assert "allOf" in keywords(prepared)
        assert report.dropped == {}
        assert report.semantics_dropped == 0


class TestRecursion:
    def test_openai_keeps_a_recursive_ref(self):
        prepared, report = prepare(RECURSIVE, profile_for("openai"))
        assert "$ref" in keywords(prepared)
        assert report.recursion_cut == 0

    def test_anthropic_cuts_the_cycle(self):
        """Anthropic does not support recursive $ref, so it has to end."""
        prepared, report = prepare(RECURSIVE, profile_for("anthropic"))
        assert "$ref" not in keywords(prepared)
        assert report.recursion_cut >= 1

    def test_a_cut_schema_is_still_a_schema(self):
        prepared, _ = prepare(RECURSIVE, profile_for("anthropic"))
        assert prepared["type"] == "object"
        assert "root" in prepared["properties"]


class TestConstraints:
    def test_anthropic_moves_constraints_into_the_description(self):
        """Anthropic rejects minimum and maxLength; the SDKs describe them."""
        prepared, report = prepare(CONSTRAINED, profile_for("anthropic"))
        assert "maxLength" not in keywords(prepared)
        assert "minimum" not in keywords(prepared)
        assert "maxLength: 200" in prepared["properties"]["name"]["description"]
        assert report.constraints_described == 3

    def test_openai_keeps_constraints(self):
        prepared, report = prepare(CONSTRAINED, profile_for("openai"))
        assert "maxLength" in keywords(prepared)
        assert report.constraints_described == 0


class TestRequiredAndAdditional:
    def test_openai_requires_every_property(self):
        prepared, report = prepare(CONSTRAINED, profile_for("openai"))
        assert set(prepared["required"]) == {"name", "count"}
        assert report.made_required == 1

    def test_a_property_made_required_becomes_nullable(self):
        prepared, _ = prepare(CONSTRAINED, profile_for("openai"))
        assert "null" in prepared["properties"]["count"]["type"]

    def test_google_leaves_optional_properties_optional(self):
        prepared, report = prepare(CONSTRAINED, profile_for("google"))
        assert prepared["required"] == ["name"]
        assert report.made_required == 0

    @pytest.mark.parametrize("provider", ["openai", "anthropic"])
    def test_additional_properties_is_closed(self, provider):
        prepared, _ = prepare(CONSTRAINED, profile_for(provider))
        assert prepared["additionalProperties"] is False

    def test_google_does_not_require_a_closed_object(self):
        prepared, _ = prepare(CONSTRAINED, profile_for("google"))
        assert "additionalProperties" not in prepared

    def test_anthropic_caps_optional_properties(self):
        """Measured at 16: 72 required plus one optional compiles, none
        required plus seventeen does not. An optional property compiles as a
        choice and a required one does not, so the two have separate
        ceilings and this is the far lower of them."""
        wide = {
            "type": "object",
            "properties": {f"p{i}": {"type": "string"} for i in range(40)},
            "required": [],
        }
        prepared, report = prepare(wide, profile_for("anthropic"))
        assert len(prepared["properties"]) == 16
        assert report.dropped["optional-property-overflow"] == 24


class TestGrounding:
    def test_grounding_keeps_the_context_and_the_iris(self):
        prepared, report = prepare(INHERITED, profile_for("openai"), grounding=True)
        assert "@context" in prepared
        assert prepared["x-oold-iri"] == "https://schema.org/Person"
        assert report.semantics_dropped == 0

    def test_flattening_removes_them_and_counts_it(self):
        prepared, report = prepare(INHERITED, profile_for("openai"), grounding=False)
        assert "@context" not in prepared
        assert "x-oold-iri" not in prepared
        assert report.semantics_dropped == 2

    def test_grounding_is_the_only_difference_between_the_two(self):
        grounded, _ = prepare(INHERITED, profile_for("openai"), grounding=True)
        flat, _ = prepare(INHERITED, profile_for("openai"), grounding=False)
        for keyword in ("@context", "x-oold-iri"):
            grounded.pop(keyword, None)
        assert grounded == flat


class TestDegradation:
    def test_native_loses_nothing(self):
        _, report = prepare(INHERITED, profile_for("native"))
        assert report.fidelity == pytest.approx(1.0)

    def test_anthropic_loses_more_than_openai(self):
        _, strict = prepare(CONSTRAINED, profile_for("anthropic"))
        _, lenient = prepare(CONSTRAINED, profile_for("openai"))
        assert len(strict.dropped) > len(lenient.dropped)

    def test_the_report_is_serialisable(self):
        _, report = prepare(INHERITED, profile_for("anthropic"))
        described = report.describe()
        assert set(described) >= {"fidelity", "dropped", "semantics_dropped"}

    def test_fidelity_is_one_when_nothing_was_there_to_lose(self):
        _, report = prepare({}, profile_for("anthropic"))
        assert report.fidelity == 1.0


class TestReproducibility:
    def test_preparation_is_deterministic(self):
        first, _ = prepare(INHERITED, profile_for("anthropic"))
        second, _ = prepare(INHERITED, profile_for("anthropic"))
        assert schema_hash(first) == schema_hash(second)

    def test_different_providers_give_different_hashes(self):
        a, _ = prepare(CONSTRAINED, profile_for("anthropic"))
        b, _ = prepare(CONSTRAINED, profile_for("openai"))
        assert schema_hash(a) != schema_hash(b)

    def test_the_input_is_not_mutated(self):
        before = dict(CONSTRAINED)
        prepare(CONSTRAINED, profile_for("openai"))
        assert before == CONSTRAINED

    def test_an_unknown_profile_is_refused_rather_than_guessed(self):
        """A model name must never select a profile by substring."""
        with pytest.raises(KeyError, match="unknown provider profile"):
            profile_for("gpt-oss-120b")


class TestAChainOfReferences:
    """A cycle has to be cut. A chain does not, and cutting it lost data.

    The depth bound exists to end a cycle. It was also counting combinator
    nesting and plain composition, so an inheritance chain three classes long
    arrived without its grandparent's properties and the loss was reported as
    a recursion cut.
    """

    def chain(self, length):
        defs = {"C0": {"type": "object", "properties": {"p0": {"type": "string"}}}}
        for i in range(1, length):
            defs[f"C{i}"] = {
                "type": "object",
                "properties": {f"p{i}": {"type": "string"}},
                "allOf": [{"$ref": f"#/$defs/C{i - 1}"}],
            }
        return {
            "$defs": defs,
            "anyOf": [
                {
                    "type": "object",
                    "properties": {"type": {"const": f"C{length - 1}"}},
                    "allOf": [{"$ref": f"#/$defs/C{length - 1}"}],
                }
            ],
        }

    def test_a_three_deep_chain_keeps_every_property(self):
        prepared, _ = prepare(self.chain(3), profile_for("openai"))
        assert {"p0", "p1", "p2"} <= set(prepared["anyOf"][0]["properties"])

    def test_a_chain_deeper_than_the_bound_keeps_every_property(self):
        """Six is past max_recursion_depth, and none of it is a cycle."""
        prepared, degradation = prepare(self.chain(6), profile_for("openai"))
        assert {f"p{i}" for i in range(6)} <= set(prepared["anyOf"][0]["properties"])
        assert degradation.recursion_cut == 0

    def test_a_cycle_is_still_cut_where_it_cannot_be_expressed(self):
        cycle = {
            "$defs": {
                "Node": {
                    "type": "object",
                    "properties": {"label": {"type": "string"}, "child": {"$ref": "#/$defs/Node"}},
                }
            },
            "$ref": "#/$defs/Node",
        }
        prepared, degradation = prepare(cycle, profile_for("anthropic"))
        assert degradation.recursion_cut == 1
        assert prepared["properties"]["child"]["type"] == "string"

    def test_a_cycle_survives_where_it_can_be_expressed(self):
        cycle = {
            "$defs": {"Node": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Node"}}}},
            "$ref": "#/$defs/Node",
        }
        prepared, degradation = prepare(cycle, profile_for("openai"))
        assert prepared["properties"]["child"] == {"$ref": "#/$defs/Node"}
        assert degradation.recursion_cut == 0

    def test_an_unresolvable_reference_is_still_cut(self):
        prepared, degradation = prepare({"$ref": "#/$defs/Missing"}, profile_for("openai"))
        assert degradation.recursion_cut == 1
        assert prepared["type"] == "string"
