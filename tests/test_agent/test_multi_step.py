"""Detect, choose properties per entity, extract, link.

Segmented with one call inserted between the plan and the fill. The plan closes
the class slot, the property step closes which slots exist at all, and the
extract step fills what is left against ids both ends agree on.

The question the arm exists to answer is whether closing the property slot per
entity buys anything, given that segmented already loses to single shot because
a wrong plan is unrecoverable. This adds a second step that binds, so it
inherits that risk and doubles it. What it does not inherit is the plan call
that answers with the schema instead of a plan, which is asked again here.
"""

import copy
import json
import threading
from dataclasses import replace

import pytest

from oold.agent.client import ChatResponse, TokenUsage
from oold.agent.enforcement import Orchestration, arm
from oold.agent.extraction import Edge, ExtractionAgent, PlannedEntity
from oold.agent.prompts import ExtractionRequest, property_schema
from oold.agent.provider import profile_for

CATALOGUE = ("Person", "Organization", "LocalBusiness", "Book")

BRANCHES = {
    "Thing": {"name": {"type": "string"}},
    "Person": {"jobTitle": {"type": "string"}, "worksFor": {"type": "object"}},
    "Organization": {"legalName": {"type": "string"}},
    "LocalBusiness": {"openingHours": {"type": "string"}},
    "Book": {"isbn": {"type": "string"}, "author": {"type": "object"}},
}

PARENTS = {
    "Person": ("Thing",),
    "Organization": ("Thing",),
    "LocalBusiness": ("Organization",),
    "Book": ("Thing",),
}

RANGES = {"worksFor": ("Organization",), "author": ("Person",)}

SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Entities",
    "type": "object",
    "properties": {
        "entities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "name": {"type": "string"},
                    "jobTitle": {"type": "string"},
                    "legalName": {"type": "string"},
                    "openingHours": {"type": "string"},
                    "isbn": {"type": "string"},
                    "worksFor": {"type": "object"},
                    "author": {"type": "object"},
                },
                "required": ["type"],
            },
        }
    },
    "required": ["entities"],
}

DOCUMENT = "Ada works for Acme. Acme is a company. The Ada Book was written by Ada."

PLAN = [
    {"candidates": ["Person"], "mention": "Ada"},
    {"candidates": ["Organization"], "mention": "Acme"},
]

FILLABLE = {
    "fillable": {
        "e1": [
            {"property": "name", "stated": "Ada"},
            {"property": "worksFor", "stated": "Acme"},
        ],
        "e2": [{"property": "name", "stated": "Acme"}],
    }
}

EXTRACTED = [
    [{"id": "e1", "type": "Person", "name": "Ada", "worksFor": "e2"}],
    [{"id": "e2", "type": "Organization", "name": "Acme"}],
]

SCHEMA_ECHO = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "EntityCandidates",
    "type": "object",
    "properties": {"entities": {"type": "array", "items": {"type": "object"}}},
    "required": ["entities"],
}
"""What gpt-5-nano answered on 37 of 120 plan calls: the schema it was asked
for, rather than an instance of it."""

UNION_PLAN = [
    {"candidates": ["Person", "Book"], "mention": "Ada"},
    {"candidates": ["Organization", "LocalBusiness"], "mention": "Acme"},
]
"""Two classes per entity, so every extract call is sent a union of two
branches and a profile that refuses ``anyOf`` has something to lose."""


def extract_format(client):
    """The response format of the one extract call, whichever call it was."""
    return next(fmt for fmt in client.formats if _is_keyed(fmt))


def extract_system(client):
    """The system message the extract call was sent."""
    where = next(i for i, fmt in enumerate(client.formats) if _is_keyed(fmt))
    return client.messages[where][0].content


def fillable_formats(client):
    """Every property call's response format, one per class the plan placed."""
    return [fmt for fmt in client.formats if _is_fillable(fmt)]


def fillable_user(client, where=0):
    """The document as one property call received it."""
    found = [i for i, fmt in enumerate(client.formats) if _is_fillable(fmt)]
    return client.messages[found[where]][1].content


def extract_user(client):
    """The document as the extract call received it."""
    where = next(i for i, fmt in enumerate(client.formats) if _is_keyed(fmt))
    return client.messages[where][1].content


def offered_properties(client):
    """What every property call offered, merged. One call per class now, so
    a test asking what the step was offered means all of them."""
    merged = {}
    for fmt in fillable_formats(client):
        merged.update(enums_of(fmt))
    return merged


def fillable_system(client, where=0):
    """The system message one property call was sent.

    Found by the prompt, not the schema: an unconstrained run sends none."""
    found = [i for i, turns in enumerate(client.messages) if _asks_for_properties(turns)]
    return client.messages[found[where]][0].content


def _is_fillable(response_format) -> bool:
    """Whether this call is the property step asking about some entities."""
    return "fillable" in ((response_format or {}).get("properties") or {})


def _asks_for_properties(messages) -> bool:
    """Whether this is the property step, read from the prompt.

    Needed because an unconstrained run sends no schema to recognise it by."""
    return bool(messages) and "which of its own properties" in messages[0].content


def _only_asked(fillable, response_format, messages=None) -> dict:
    """The fixture's answer narrowed to the entities one call asks about."""
    inner = fillable.get("fillable", fillable)
    if response_format is not None:
        asked = set(response_format["properties"]["fillable"].get("properties") or {})
    else:
        listed = messages[0].content if messages else ""
        asked = {key for key in inner if f"\n{key} (" in listed}
    return {"fillable": {key: value for key, value in inner.items() if key in asked}}


def _is_keyed(response_format) -> bool:
    """Whether the extract call asked for one key per planned entity."""
    properties = (response_format or {}).get("properties") or {}
    return bool(properties) and not {"entities", "fillable"} & set(properties)


def _keyed(group) -> dict:
    """An entity list rewritten as the keyed answer the schema asks for."""
    answer = {}
    for entity in group:
        body = {key: value for key, value in entity.items() if key not in ("id", "@id", "entity_id", "key")}
        answer[entity.get("id")] = body
    return answer


class MultiStepClient:
    """Answers the detect step, the property step, then the extract call."""

    model = "stepper"

    def __init__(self, plan=None, fillable=None, answers=None, detects=None) -> None:
        self.detects = list(detects) if detects is not None else [{"entities": list(PLAN if plan is None else plan)}]
        self.fillable = FILLABLE if fillable is None else fillable
        self.answers = [list(group) for group in (EXTRACTED if answers is None else answers)]
        self.asked_properties = False
        self.formats: list = []
        self.messages: list = []
        self.calls = 0
        self._lock = threading.Lock()

    def invoke(self, messages, *, response_format=None, strict=False) -> ChatResponse:
        # Locked because the property step fans out one call per class and
        # runs them together.
        with self._lock:
            self.calls += 1
            self.formats.append(response_format)
            self.messages.append(list(messages))
        if self.detects:
            with self._lock:
                payload = self.detects.pop(0)
        elif _is_fillable(response_format) or _asks_for_properties(messages):
            self.asked_properties = True
            payload = _only_asked(self.fillable, response_format, messages)
        elif _is_keyed(response_format):
            # One extract call for the whole plan, so every group answers at
            # once rather than a call each. Narrowed to the keys this call
            # carries, because a provider that will not compile the batch
            # gets it split and each half must answer only its own.
            asked = set((response_format or {}).get("properties") or {})
            everything = [entity for group in self.answers for entity in group]
            payload = _keyed([e for e in everything if not asked or e.get("id") in asked])
            if not asked:
                self.answers = []
        else:
            payload = {"entities": self.answers.pop(0) if self.answers else []}
        return ChatResponse(
            text=json.dumps(payload),
            parsed=None,
            usage=TokenUsage(input_tokens=100, output_tokens=10),
        )


def agent(client, name="schema-dump-catalog-flat-enforced", profile="openai", k=2, catalogue=CATALOGUE, **kwargs):
    return ExtractionAgent(
        client,
        arm(name, catalogue),
        profile_for(profile),
        Orchestration.MULTI_STEP,
        shortlist_k=k,
        **kwargs,
    )


def request(ranges=RANGES):
    return ExtractionRequest(
        document=DOCUMENT,
        schema=SCHEMA,
        branches=BRANCHES,
        parents=PARENTS,
        ranges=ranges,
    )


def items_of(response_format, key=None):
    """The entity shape an extract call was sent.

    The keyed shape holds one definition per class, reached from the key the
    entity was planned under, so there is no single shape to return and the
    first definition is the one a test asking for "the" shape means.
    """
    properties = response_format["properties"]
    if "entities" in properties:
        return properties["entities"]["items"]
    defs = response_format["$defs"]
    if key is not None:
        reference = properties[key]
        reference = reference["anyOf"][0] if "anyOf" in reference else reference
        return defs[reference["$ref"].rsplit("/", 1)[-1]]
    return next(iter(defs.values()))


def targets_of(slot):
    """The ids a pinned slot offers, without the null that lets it decline."""
    return [value for value in slot["enum"] if value is not None]


def items_for(response_format, key="e1", cls=None):
    """The answer shape one entity was offered, through its shared definition.

    The step asks per class, so an entity with two candidates holds one shape
    per class. ``cls`` picks one; without it the first is the one a test
    asking for "the" shape means.
    """

    def resolve(slot):
        if "$ref" in slot:
            return response_format["$defs"][slot["$ref"].rsplit("/", 1)[-1]]
        return slot

    slot = resolve(response_format["properties"]["fillable"]["properties"][key])
    if "items" not in slot and "properties" in slot:
        held = slot["properties"]
        slot = resolve(held[cls] if cls is not None else next(iter(held.values())))
    return slot["items"]


def enums_of(response_format, cls=None):
    """The property enumeration each entity was offered, per entity."""
    offered = response_format["properties"]["fillable"]["properties"]
    return {key: items_for(response_format, key, cls)["enum"] for key in offered}


def _sentence_about_several_values(content):
    """The one sentence of an extract prompt that allows several values."""
    import re

    for part in re.split(r"(?<=\.)\s", content):
        if "more than one value" in part:
            return part
    raise AssertionError("the prompt says nothing about several values")


class TestTheCallsItMakes:
    def test_one_detect_then_a_call_per_class_for_the_last_two_steps(self):
        """Two classes on the plan, so the property step and the extract step
        each fan out once per class. Entities of a class share its
        definitions and entities of different classes do not, so one request
        for the whole plan carries every class's grammar at once."""
        client = MultiStepClient()
        agent(client).run(request())
        assert client.calls == 5

    def test_the_steps_are_named_apart_in_the_log(self):
        """Per-step tokens are the only way to cost the orchestration, and the
        property step is the one thing this has that segmented does not."""
        result = agent(MultiStepClient()).run(request())
        assert [c["step"] for c in result.calls.describe()["calls"]] == [
            "detect",
            "properties",
            "properties",
            "extract",
            "extract",
        ]

    def test_tokens_are_attributed_to_the_step_that_spent_them(self):
        by_step = agent(MultiStepClient()).run(request()).calls.by_step()
        assert by_step["detect"].input_tokens == 100
        assert by_step["properties"].input_tokens == 200
        assert by_step["extract"].input_tokens == 200

    def test_entities_that_agree_on_class_and_properties_share_an_extract_call(self):
        client = MultiStepClient(
            plan=[
                {"candidates": ["Person"], "mention": "Ada"},
                {"candidates": ["Person"], "mention": "Grace"},
            ],
            fillable={"fillable": {"e1": ["name"], "e2": ["name"]}},
            answers=[[{"id": "e1", "type": "Person"}, {"id": "e2", "type": "Person"}]],
        )
        agent(client).run(request())
        assert client.calls == 3

    def test_entities_that_chose_different_properties_get_their_own_definition(self):
        """They still cannot share a schema, and they no longer need their
        own call to avoid it: the key reaches a definition holding exactly
        what that entity was asked for."""
        client = MultiStepClient(
            plan=[
                {"candidates": ["Person"], "mention": "Ada"},
                {"candidates": ["Person"], "mention": "Grace"},
            ],
            fillable={"fillable": {"e1": ["name"], "e2": ["name", "jobTitle"]}},
            answers=[[{"id": "e1", "type": "Person"}], [{"id": "e2", "type": "Person"}]],
        )
        agent(client).run(request())
        assert client.calls == 3
        shape = extract_format(client)
        assert set(items_of(shape, "e1")["properties"]) == {"type", "name"}
        assert set(items_of(shape, "e2")["properties"]) == {"type", "name", "jobTitle"}

    def test_a_plan_that_placed_nothing_stops_before_the_property_call(self):
        client = MultiStepClient(plan=[{"candidates": [], "mention": "Ada"}])
        result = agent(client).run(request())
        assert client.calls == 1
        assert result.payload is None

    def test_the_detect_step_asks_the_selection_question(self):
        client = MultiStepClient()
        agent(client).run(request())
        assert client.formats[0]["title"] == "EntityCandidates"


class TestThePerEntityPropertyEnum:
    def sent(self, client=None):
        client = client or MultiStepClient()
        agent(client).run(request())
        return client

    def test_the_property_schema_carries_one_array_per_entity(self):
        assert sorted(offered_properties(self.sent())) == ["e1", "e2"]

    def test_the_enum_holds_only_that_entity_s_own_properties(self):
        """The direct analogue of closing the class slot. Pooling every
        entity's properties into one enumeration would let one entity be given
        another's property, which is the thing a per-entity enumeration is
        for."""
        offered = offered_properties(self.sent())
        assert offered["e1"] == ["name", "jobTitle", "worksFor"]
        assert offered["e2"] == ["name", "legalName"]

    def test_a_property_another_entity_s_class_declares_is_absent(self):
        offered = offered_properties(self.sent())
        assert "jobTitle" not in offered["e2"]
        assert "legalName" not in offered["e1"]

    def test_an_inherited_property_is_offered(self):
        """`name` is declared on Thing, and Person and Organization both carry
        it, so a union over the shortlist has to walk the ancestry."""
        assert "name" in offered_properties(self.sent())["e1"]

    def test_a_shortlist_offers_the_union_of_its_classes_properties(self):
        """The extract step has not committed to one class yet, and offering
        only the first would rule out a value the second may well state."""
        client = MultiStepClient(plan=UNION_PLAN, fillable={"fillable": {"e1": ["name"], "e2": ["name"]}})
        agent(client).run(request())
        # Per class now: the union is what the two lists are between them.
        held = fillable_formats(client)[0]
        assert enums_of(held, "Person")["e1"] == ["name", "jobTitle", "worksFor"]
        assert enums_of(held, "Book")["e1"] == ["name", "isbn", "author"]

    def test_the_property_schema_carries_a_title(self):
        """LangChain rejects a response format without one, and every cell of
        the arm then fails without saying why."""
        assert fillable_formats(self.sent())[0]["title"] == "FillableProperties"

    def test_the_prompt_names_each_entity_with_its_class_and_its_properties(self):
        content = fillable_system(self.sent())
        assert 'e1 ("Ada"), Person, as Person:' in content
        for name in ("name", "jobTitle", "worksFor"):
            assert f"\n  {name}" in content, name

    def test_a_link_says_which_planned_entities_its_range_admits(self):
        """Chosen on the name alone, the step picks the property that reads
        like the document rather than the one whose range holds the plan, and
        the fill step then pins it to entities the page never meant."""
        content = fillable_system(self.sent())
        assert "worksFor (points at e2)" in content

    def test_a_literal_says_its_type(self):
        content = fillable_system(self.sent())
        assert "name (string)" in content
        assert "name (points at" not in content

    def test_the_property_step_reads_the_whole_document(self):
        assert fillable_user(self.sent()) == DOCUMENT

    def test_the_chosen_properties_are_recorded_per_entity(self):
        """So a failure stays attributable to a step. Without it, never
        offering the property and leaving it empty are the same missing
        value."""
        result = agent(MultiStepClient()).run(request())
        assert result.properties_chosen == {"e1": ("name", "worksFor"), "e2": ("name",)}

    def test_a_name_outside_the_entity_s_enumeration_is_dropped(self):
        client = MultiStepClient(fillable={"fillable": {"e1": ["name", "legalName"], "e2": ["name"]}})
        result = agent(client).run(request())
        assert result.properties_chosen["e1"] == ("name",)

    def test_an_entity_with_no_properties_is_refused_rather_than_enumerated_empty(self):
        """An empty enum is unsatisfiable rather than tight: the strict subsets
        reject it, and one that accepted it would leave a required array with
        no legal member."""
        with pytest.raises(ValueError, match="admit nothing"):
            property_schema({"e1": ()})

    def test_the_record_is_serialisable(self):
        described = agent(MultiStepClient()).run(request()).describe()
        assert json.dumps(described)
        assert described["properties_chosen"] == {"e1": ["name", "worksFor"], "e2": ["name"]}


class TestWhatTheExtractStepIsGiven:
    def sent(self, client=None, **kwargs):
        client = client or MultiStepClient()
        agent(client, **kwargs).run(request())
        return client

    def test_the_extract_step_sees_the_whole_document_again(self):
        assert extract_user(self.sent()) == DOCUMENT

    def test_the_prompt_names_the_entities_it_is_for_by_id(self):
        assert 'e1 ("Ada")' in extract_system(self.sent())

    def test_the_prompt_names_the_properties_to_fill(self):
        """Named even though the schema already carries only them, as the ids
        are named even though the id slot is already enumerated."""
        assert 'e1 ("Ada"): name, worksFor' in extract_system(self.sent())

    def test_the_schema_carries_the_chosen_properties(self):
        assert "worksFor" in items_of(extract_format(self.sent()))["properties"]

    def test_a_property_the_step_left_out_is_gone_from_the_schema(self):
        """Closing the property slot, which is what the step is for."""
        offered = items_of(extract_format(self.sent()))["properties"]
        assert "jobTitle" not in offered
        assert "legalName" not in offered

    def test_a_required_property_survives_the_trim(self):
        """Dropping it leaves a name in `required` with nothing to satisfy it,
        and a subset that rewrites `required` from `properties` would instead
        make the answer legal without it."""
        assert "type" in items_of(extract_format(self.sent()))["properties"]

    def test_an_entity_the_step_left_empty_is_asked_for_its_class_alone(self):
        """What the step said. Restoring the slots behind its back would hide a
        step-two failure inside step three.

        The plan read no mention for this one, so nothing outside the step has
        anything to say about the name slot either."""
        client = MultiStepClient(
            plan=[{"candidates": ["Person"], "mention": ""}],
            fillable={"fillable": {"e1": []}},
            answers=[[{"id": "e1", "type": "Person"}]],
        )
        agent(client).run(request())
        assert sorted(items_of(extract_format(client))["properties"]) == ["type"]
        assert "no property value" in extract_system(client)

    def test_an_open_condition_keeps_the_schema_whole(self):
        """The same two calls, with the answer advisory instead of binding. A
        property the step missed can still be answered, which is the claim the
        closed condition is measured against."""
        client = self.sent(close_properties=False)
        assert "jobTitle" in items_of(extract_format(client))["properties"]

    def test_an_open_condition_still_names_the_properties(self):
        assert "Report only these properties" in extract_system(self.sent(close_properties=False))

    def test_the_prompt_says_a_property_may_hold_more_than_one_value(self):
        """The answer shape declares every slot as an array, so the shape
        permits several and only the wording was silent. Told nothing, models
        answer with the first value alone."""
        content = extract_system(self.sent())
        assert "Where the document states more than one value for a property, give every one of them." in content

    def test_it_says_neither_which_property_nor_how_many_values(self):
        """How many values a document states is part of what is being
        measured, and a count named for one property would answer it."""
        sentence = _sentence_about_several_values(extract_system(self.sent()))
        assert not any(character.isdigit() for character in sentence)
        assert not any(name in sentence for name in ("name", "worksFor", "jobTitle", "isbn"))


class TestTheIdSlot:
    def sent(self):
        client = MultiStepClient()
        agent(client).run(request())
        return client

    def test_the_answer_is_keyed_by_the_ids_the_plan_issued(self):
        """There is no id slot to pin. The key is the id, so an answer cannot
        be filed under one the plan never handed out, and the shape that had
        an id slot was answering under six it had not been asked about."""
        shapes = [fmt for fmt in self.sent().formats if _is_keyed(fmt)]
        assert sorted(key for shape in shapes for key in shape["properties"]) == ["e1", "e2"]
        assert all(shape["required"] == list(shape["properties"]) for shape in shapes)

    def test_no_definition_carries_an_id_slot(self):
        shape = extract_format(self.sent())
        assert all("id" not in definition["properties"] for definition in shape["$defs"].values())

    def test_each_key_reaches_its_own_class(self):
        shapes = [fmt for fmt in self.sent().formats if _is_keyed(fmt)]
        found = {
            key: items_of(shape, key)["properties"]["type"]["const"] for shape in shapes for key in shape["properties"]
        }
        assert found == {"e1": "Person", "e2": "Organization"}


class TestPinningAReference:
    def sent(self, client=None):
        client = client or MultiStepClient()
        agent(client).run(request())
        return client

    def test_only_a_compatible_entity_is_offered(self):
        assert targets_of(items_of(extract_format(self.sent()))["properties"]["worksFor"]) == ["e2"]

    def test_an_entity_whose_class_is_not_in_the_range_is_absent(self):
        assert "e1" not in targets_of(items_of(extract_format(self.sent()))["properties"]["worksFor"])

    def test_a_reference_the_property_step_left_out_is_not_reported_as_left_open(self):
        """A slot that is not offered is not a slot left open. The property
        step removing it is the same case as a provider's optional-property
        limit removing it."""
        client = MultiStepClient(fillable={"fillable": {"e1": ["name"], "e2": ["name"]}})
        result = agent(client).run(request())
        assert "worksFor" not in items_of(extract_format(client))["properties"]
        assert result.unpinned == []

    def test_a_range_no_planned_entity_fits_is_recorded_as_left_open(self):
        client = MultiStepClient(
            plan=[{"candidates": ["Person"], "mention": "Ada"}],
            fillable={"fillable": {"e1": ["name", "worksFor"]}},
            answers=[[{"id": "e1", "type": "Person", "name": "Ada"}]],
        )
        result = agent(client).run(request())
        assert result.unpinned == ["worksFor"]

    def test_an_unconstrained_arm_pins_no_reference(self):
        client = MultiStepClient()
        agent(client, name="schema-dump-catalog-not-enforced-gated").run(request())
        assert all(fmt is None for fmt in client.formats)


class TestTheLinkSurvives:
    def test_the_payload_carries_the_link(self):
        result = agent(MultiStepClient()).run(request())
        by_id = {entity["id"]: entity for entity in result.payload["entities"]}
        assert by_id["e1"]["worksFor"] == "e2"

    def test_every_planned_entity_is_merged_into_one_answer(self):
        result = agent(MultiStepClient()).run(request())
        assert sorted(e["id"] for e in result.payload["entities"]) == ["e1", "e2"]

    def test_the_link_is_recorded_as_an_edge(self):
        assert agent(MultiStepClient()).run(request()).links == [Edge(source="e1", prop="worksFor", target="e2")]

    def test_a_resolved_link_is_not_dangling(self):
        assert agent(MultiStepClient()).run(request()).dangling == []

    def test_an_unreported_target_leaves_the_edge_dangling(self):
        """The edge is kept and flagged. An answer pointing at an entity it
        never reported is a different failure from an answer reporting no edge,
        and dropping it would make the two the same number."""
        result = agent(MultiStepClient(answers=[EXTRACTED[0], []])).run(request())
        assert result.dangling == [Edge(source="e1", prop="worksFor", target="e2")]
        assert result.payload["entities"][0]["worksFor"] == "e2"


class TestWhatEachProviderGets:
    """The trimmed and pinned schema under two subsets, with what it cost.

    The trim happens before the provider transform and the pins after, as they
    do for segmented, so the fidelity figure is the transform's alone. What it
    says is that the same condition costs different amounts on different
    providers, which is why cells of differing fidelity are never averaged.
    """

    def sent(self, profile):
        client = MultiStepClient(
            plan=UNION_PLAN,
            fillable={"fillable": {"e1": ["name", "worksFor"], "e2": ["name"]}},
            answers=[[{"id": "e1", "type": "Person", "worksFor": "e2"}], [{"id": "e2", "type": "Organization"}]],
        )
        result = agent(client, name="schema-dump-catalog-enforced", profile=profile).run(request())
        return items_of(extract_format(client)), result.degradation

    def test_the_definition_keeps_the_pin(self):
        items, degradation = self.sent("openai")
        assert targets_of(items["properties"]["worksFor"]) == ["e2"]
        assert degradation.dropped.get("anyOf") is None

    def test_the_definition_is_trimmed_with_the_answer_shape(self):
        """A definition still declaring a property the shape no longer
        carries would ask for something the step did not choose."""
        items, _ = self.sent("openai")
        assert "isbn" not in items["properties"]

    def test_every_definition_names_the_class_it_is_for(self):
        """What the union's discriminator did, done by the key instead."""
        items, _ = self.sent("openai")
        assert items["properties"]["type"]["const"]

    def test_a_profile_that_refuses_anyof_loses_nothing_here(self):
        """The union was the one thing this step asked that profile for and
        could not have. The key settles the class, so there is no choice to
        flatten and the two profiles are sent the same shape."""
        items, degradation = self.sent("anthropic")
        assert "anyOf" not in items
        assert targets_of(items["properties"]["worksFor"]) == ["e2"]
        assert degradation.dropped.get("anyOf") is None

    def test_the_two_profiles_now_report_the_same_fidelity(self):
        _, openai = self.sent("openai")
        _, anthropic = self.sent("anthropic")
        assert anthropic.fidelity == openai.fidelity == 1.0


class TestAskingAgain:
    """The first call that answered with the schema instead of an answer.

    gpt-5-nano returned the selection schema on 37 of 120 plan calls under a
    segmented flat-enforced arm and on none at all under the same arm single
    shot, because a single-shot arm has no call whose answer is a structure.
    It costs the whole cell: the
    classes the plan did not choose are the classes the later steps may not
    answer with.
    """

    def test_a_schema_answer_is_asked_again(self):
        client = MultiStepClient(detects=[SCHEMA_ECHO, {"entities": PLAN}])
        result = agent(client).run(request())
        assert result.selected == {"e1": ("Person",), "e2": ("Organization",)}

    def test_the_second_ask_is_logged_under_the_same_step(self):
        """One extra call on the calls that failed, and countable, because an
        arm that spends a call more than another and does not say so is
        reported as cheaper than it was."""
        client = MultiStepClient(detects=[SCHEMA_ECHO, {"entities": PLAN}])
        result = agent(client).run(request())
        logged = [(c["step"], c["attempt"]) for c in result.calls.describe()["calls"]]
        assert logged[:2] == [("detect", 1), ("detect", 2)]

    def test_it_hands_the_validator_s_reasons_back_verbatim(self):
        """As an invalid extraction already does, so the retry rate stays a
        measure of the model and not of how the advice was worded."""
        client = MultiStepClient(detects=[SCHEMA_ECHO, {"entities": PLAN}])
        agent(client).run(request())
        assert "does not satisfy the schema" in client.messages[1][-1].content

    def test_a_usable_answer_is_not_asked_again(self):
        client = MultiStepClient()
        agent(client).run(request())
        assert client.calls == 5

    def test_an_answer_under_an_undeclared_wrapper_is_left_alone(self):
        """Naming a schema stopped one provider rejecting it and started
        another answering under that title. Those entities are usable, and
        asking again would spend a call to replace a good answer."""
        client = MultiStepClient(detects=[{"EntityCandidates": PLAN}])
        result = agent(client).run(request())
        assert result.selected == {"e1": ("Person",), "e2": ("Organization",)}
        assert client.calls == 5

    def test_a_document_with_nothing_in_it_is_not_asked_again(self):
        """An answer that validates and names no entity is a document with
        nothing in it, not a failed call."""
        client = MultiStepClient(detects=[{"entities": []}])
        result = agent(client).run(request())
        assert client.calls == 1
        assert result.payload is None

    def test_an_answer_that_is_still_wrong_is_kept_as_it_came(self):
        client = MultiStepClient(detects=[SCHEMA_ECHO, SCHEMA_ECHO])
        result = agent(client).run(request())
        assert client.calls == 2
        assert result.payload is None


class TestTheOtherOrchestrationsAreUnchanged:
    def test_segmented_does_not_ask_again_by_default(self):
        """There are grids depending on the three orchestrations already
        measured, and a retry added to one of them would make the stored
        numbers and the new ones different arms under one name."""
        client = MultiStepClient(detects=[SCHEMA_ECHO])
        ExtractionAgent(
            client,
            arm("schema-dump-catalog-flat-enforced", CATALOGUE),
            profile_for("openai"),
            Orchestration.SEGMENTED,
            shortlist_k=2,
        ).run(request())
        assert client.calls == 1

    def test_segmented_asks_again_when_it_is_told_to(self):
        """So the mitigation can be run on the orchestration it was not written
        for. Without that, a multi-step arm beating a segmented one on a model
        that echoes schemas would be reporting the retry as a property of the
        pipeline."""
        client = MultiStepClient(detects=[SCHEMA_ECHO, {"entities": PLAN}])
        result = ExtractionAgent(
            client,
            arm("schema-dump-catalog-flat-enforced", CATALOGUE),
            profile_for("openai"),
            Orchestration.SEGMENTED,
            shortlist_k=2,
            plan_retry=True,
        ).run(request())
        assert result.selected == {"e1": ("Person",), "e2": ("Organization",)}

    @pytest.mark.parametrize(
        "orchestration",
        [Orchestration.SINGLE_SHOT, Orchestration.SELECT_THEN_FILL, Orchestration.SEGMENTED],
    )
    def test_only_multi_step_asks_again_unasked(self, orchestration):
        built = ExtractionAgent(
            MultiStepClient(), arm("schema-dump-catalog-flat-enforced", CATALOGUE), profile_for("openai"), orchestration
        )
        assert built.plan_retry is False

    def test_multi_step_asks_again_unasked(self):
        assert agent(MultiStepClient()).plan_retry is True


class TestWhatItShares:
    def test_a_missing_catalogue_is_refused(self):
        bare = ExtractionAgent(
            MultiStepClient(),
            arm("no-catalog-not-enforced"),
            profile_for("openai"),
            Orchestration.MULTI_STEP,
        )
        with pytest.raises(ValueError, match="needs a catalogue"):
            bare.run(request())

    def test_a_candidate_outside_the_catalogue_is_dropped(self):
        client = MultiStepClient(
            plan=[{"candidates": ["Invented", "Person"], "mention": "Ada"}],
            fillable={"fillable": {"e1": ["name"]}},
            answers=[[{"id": "e1", "type": "Person"}]],
        )
        result = agent(client).run(request())
        assert result.selected == {"e1": ("Person",)}

    def test_a_request_without_ranges_says_nothing_about_links(self):
        client = MultiStepClient()
        agent(client).run(request(ranges=None))
        assert "points at" not in extract_system(client)


class TestWhatTheDocumentCalledIt:
    """The mention the plan read, carried out of the whole run.

    ``identify`` returns it to a caller running one step. A caller running the
    orchestration had no way to the same answer, and it is the only one there
    is where the property step declines the slot that would hold the name:
    asked about "Jane works at ExampleCorp", claude-haiku-4-5 chooses
    ``worksFor`` and ``employee`` on 8 of 8 runs and ``name`` on none of them,
    which is defensible, since the sentence states an employment relation and
    not anybody's name.
    """

    def test_the_plan_step_mention_survives_the_run(self):
        client = MultiStepClient()
        result = agent(client).run(request())
        assert result.mentions == {"e1": "Ada", "e2": "Acme"}

    def test_it_survives_a_property_step_that_declines_the_name(self):
        client = MultiStepClient(
            fillable={"fillable": {"e1": ["worksFor"], "e2": []}},
            answers=[[{"id": "e1", "type": "Person", "worksFor": "e2"}], [{"id": "e2", "type": "Organization"}]],
        )
        result = agent(client).run(request())
        assert all("name" not in entity for entity in result.payload["entities"])
        assert result.mentions == {"e1": "Ada", "e2": "Acme"}

    def test_a_plan_placing_nothing_still_reports_what_it_read(self):
        client = MultiStepClient(plan=[{"candidates": [], "mention": "Ada"}])
        result = agent(client).run(request())
        assert result.payload is None
        assert result.mentions == {"e1": "Ada"}

    def test_the_record_says_it(self):
        client = MultiStepClient()
        assert agent(client).run(request()).describe()["mentions"] == {"e1": "Ada", "e2": "Acme"}


class TestTheNameSlotAMentionKeeps:
    """The property step declines the name and the plan puts the slot back.

    The step is asked which properties the document states, and ``name`` loses
    that question even where the first clause answers it: over 60
    Wikidata-lead cells it is the most missed expected property, absent 59
    times. A mention is the plan saying the document calls the entity
    something, which is evidence the step's answer does not carry.

    The slot is kept, never filled. Which is the point of keeping it in the
    schema rather than writing the mention into the answer.
    """

    DECLINED = {"fillable": {"e1": ["worksFor"], "e2": []}}

    ANSWERS = [[{"id": "e1", "type": "Person", "worksFor": "e2"}], [{"id": "e2", "type": "Organization"}]]

    def sent(self, client=None, **kwargs):
        client = client or MultiStepClient(fillable=self.DECLINED, answers=self.ANSWERS)
        agent(client, **kwargs).run(request())
        return client

    def test_a_mention_keeps_the_slot_the_property_step_left_out(self):
        assert "name" in items_of(extract_format(self.sent()))["properties"]

    def test_it_keeps_nothing_else_the_step_left_out(self):
        """Closing the property slot is what the arm is measuring, so the rule
        reaches one slot and the step still decides the rest."""
        offered = items_of(extract_format(self.sent()))["properties"]
        assert "jobTitle" not in offered

    def test_the_result_names_the_entities_it_kept_it_for(self):
        """A slot that survives a declared enforcement axis against the step's
        answer is recorded rather than silent."""
        result = agent(MultiStepClient(fillable=self.DECLINED, answers=self.ANSWERS)).run(request())
        assert result.named == ["e1", "e2"]

    def test_the_property_step_s_own_answer_is_reported_as_it_came(self):
        """The complement of the record above. A name in one was the step's
        answer, a key in the other was the plan's, and folding the two would
        report the step as having chosen what it declined."""
        result = agent(MultiStepClient(fillable=self.DECLINED, answers=self.ANSWERS)).run(request())
        assert result.properties_chosen == {"e1": ("worksFor",), "e2": ()}

    def test_an_entity_that_chose_the_name_itself_is_not_named_by_the_rule(self):
        assert agent(MultiStepClient()).run(request()).named == []

    def test_the_plan_reading_no_mention_keeps_nothing(self):
        """An orchestration with no plan step has nothing to justify it, and
        neither has a plan entry that designates nothing."""
        client = MultiStepClient(
            plan=[{"candidates": ["Person"], "mention": ""}],
            fillable={"fillable": {"e1": ["worksFor"]}},
            answers=[[{"id": "e1", "type": "Person", "worksFor": "e2"}]],
        )
        result = agent(client).run(request())
        assert "name" not in items_of(extract_format(client))["properties"]
        assert result.named == []

    def test_a_shortlist_that_admits_no_name_keeps_nothing(self):
        """For the reason the property step drops a name the entity cannot
        carry: the slot would be one no class on the shortlist declares."""
        client = MultiStepClient(fillable={"fillable": {"e1": ["worksFor"], "e2": ["legalName"]}})
        result = agent(client).run(replace(request(), parents=None))
        assert result.named == []

    def test_the_kept_slot_is_required_like_every_other(self):
        """Whatever reaches the fill grammar is required, the mention-kept
        slot included. The plan recorded what the document calls the entity,
        so the slot has an answer, and a grammar that lets it be skipped is
        the one the model takes: with only the class and id required,
        claude-haiku-4-5 answered `{"type": "Recipe", "id": "e1"}` to a call
        naming five properties."""
        assert "name" in items_of(extract_format(self.sent(profile="anthropic")))["required"]

    def test_nothing_the_step_left_out_is_demanded(self):
        """Required follows the grammar, and the grammar follows the property
        step. A slot neither chosen nor kept is in neither."""
        shape = items_of(extract_format(self.sent(profile="anthropic")))
        assert "jobTitle" not in shape["required"]
        assert "jobTitle" not in shape["properties"]

    def test_an_answer_that_declines_it_is_kept_as_it_came(self):
        result = agent(MultiStepClient(fillable=self.DECLINED, answers=self.ANSWERS)).run(request())
        assert all("name" not in entity for entity in result.payload["entities"])

    def test_the_prompt_names_it_among_the_properties_to_fill(self):
        """Named as every kept property is, because an arm that shows no
        schema still has to be told the slot is there."""
        assert 'e1 ("Ada"): name, worksFor' in extract_system(self.sent())

    def test_two_entities_the_rule_separates_do_not_share_a_call(self):
        """Entities sharing a call share the schema that call is sent, so the
        kept slot splits a group the step alone would have pooled."""
        client = MultiStepClient(
            plan=[
                {"candidates": ["Person"], "mention": "Ada"},
                {"candidates": ["Person"], "mention": ""},
            ],
            fillable={"fillable": {"e1": ["jobTitle"], "e2": ["jobTitle"]}},
            answers=[[{"id": "e1", "type": "Person"}], [{"id": "e2", "type": "Person"}]],
        )
        agent(client).run(request())
        assert client.calls == 3
        shape = extract_format(client)
        assert "name" in items_of(shape, "e1")["properties"]

    def test_the_record_is_serialisable(self):
        described = agent(MultiStepClient(fillable=self.DECLINED, answers=self.ANSWERS)).run(request()).describe()
        assert json.dumps(described)
        assert described["named"] == ["e1", "e2"]


class TestAskingForWhatTheDocumentDoesNotSay:
    """A required property the property step left out is a question, not a guess."""

    @staticmethod
    def _schema_requiring(name):
        return {
            "type": "object",
            "properties": {
                "entities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string"},
                            "id": {"type": "string"},
                            "value": {"type": "number"},
                            name: {"type": "string"},
                        },
                        "required": ["type", name],
                    },
                }
            },
        }

    def test_an_unfillable_required_property_is_asked_for_and_left_out(self):
        """Inventing a value is the one answer that is always wrong.

        Under a strict grammar over a subset that makes every property
        required, the model has no way to decline, so the agent has to decline
        on its behalf. Left out of the fill schema is the honest shape of
        "this document does not say".
        """
        client = MultiStepClient()
        built = agent(client)
        built.run(replace(request(), schema=self._schema_requiring("serial")))

        assert [a["property"] for a in built.asked] == ["serial"] * len(built.asked)
        assert built.asked, "a required property the property step omitted was never asked for"
        assert "serial" not in json.dumps(client.formats[-1])

    def test_an_answered_question_puts_the_property_back(self):
        """A caller that can supply it gets it filled rather than dropped.

        A benchmark answers mechanically from the corpus and a playground asks
        the person in front of it; the agent only has to ask.
        """
        client = MultiStepClient()
        built = agent(client, information=lambda key, name: "SN-1")
        built.run(replace(request(), schema=self._schema_requiring("serial")))

        assert built.asked
        assert "serial" in json.dumps(client.formats[-1])
        assert built.supplied and all("serial" in v for v in built.supplied.values())

    def test_nothing_is_asked_when_the_document_fills_what_is_required(self):
        """`name` is in the fixture's fillable set, so there is no question."""
        client = MultiStepClient()
        built = agent(client)
        built.run(replace(request(), schema=self._schema_requiring("name")))
        assert built.asked == []


class TestEachStepAlone:
    """A pipeline whose steps cannot be run apart cannot be attributed.

    The four steps already exist inside the orchestrations. These are the
    public doors onto them, so a benchmark can hand one step known-correct
    input and score it on its own question rather than on the one before it.
    """

    def test_identify_returns_the_shortlist_and_the_mention(self):
        client = MultiStepClient()
        selected, mentions = agent(client).identify(request())
        assert selected == {"e1": ("Person",), "e2": ("Organization",)}
        assert mentions == {"e1": "Ada", "e2": "Acme"}
        assert client.calls == 1, "identify is one call and nothing after it"

    def test_identify_does_not_carry_a_mention_between_documents(self):
        """An agent reused across documents would otherwise answer with a
        mention read from the one before."""
        one = agent(MultiStepClient())
        one.identify(request())
        one.client = MultiStepClient(detects=[{"entities": [{"candidates": ["Book"], "mention": "Ulysses"}]}])
        _, mentions = one.identify(request())
        assert mentions == {"e1": "Ulysses"}

    def test_fillable_properties_takes_the_plan_it_is_given(self):
        client = MultiStepClient(detects=[])
        plan = (
            PlannedEntity(key="e1", classes=("Person",), mention="Ada"),
            PlannedEntity(key="e2", classes=("Organization",), mention="Acme"),
        )
        assert agent(client).fillable_properties(request(), plan) == {
            "e1": {"Person": ("name", "worksFor")},
            "e2": {"Organization": ("name",)},
        }

    def test_available_properties_is_what_the_step_may_choose_from(self):
        """The union over the shortlist, so a step scored on its choice is
        scored against what it was actually offered."""
        plan = (PlannedEntity(key="e1", classes=("Person",), mention="Ada"),)
        available = agent(MultiStepClient()).available_properties(request(), plan)
        assert set(available["e1"]["Person"]) == {"name", "jobTitle", "worksFor"}

    def test_extract_pins_the_id_to_the_entities_the_call_is_for(self):
        """Without this the answer cannot be joined back to the plan, and
        every edge reads as dangling."""
        client = MultiStepClient(detects=[])
        plan = (
            PlannedEntity(key="e1", classes=("Person",), mention="Ada"),
            PlannedEntity(key="e2", classes=("Organization",), mention="Acme"),
        )
        agent(client).extract(request(), plan=plan, filling=("e1",))
        assert _id_slot(client.formats[-1])["enum"] == ["e1"]

    def test_extract_without_a_plan_is_the_single_shot_arm(self):
        client = MultiStepClient(detects=[])
        result = agent(client).extract(request())
        assert result.payload is not None
        # An id, required and with no enum: there is no plan to draw
        # admissible ids from, and an entity that names itself nothing cannot
        # be pointed at by anything.
        slot = _id_slot(client.formats[-1])
        assert slot is not None
        assert "enum" not in slot


def _id_slot(schema):
    """The id property of whichever entity shape the request carried."""
    if not isinstance(schema, dict):
        return None
    if "id" in (schema.get("properties") or {}) and schema.get("type") == "object":
        return schema["properties"]["id"]
    for value in list((schema.get("properties") or {}).values()) + schema.get("anyOf", []) + [schema.get("items")]:
        found = _id_slot(value)
        if found is not None:
            return found
    return None


class TestReadingTheAnswer:
    """Names alone, and an answer that carries more is still read.

    A quotation was required for a while, to make the step point at the text.
    It did not reduce invention and it cost the cautious models their recall,
    so the schema asks for names; the reader stays tolerant because a model
    may volunteer more than it was asked for.
    """

    def test_the_answer_is_names_alone(self):
        from oold.agent.prompts import property_schema

        assert items_for(property_schema({"e1": ("name",)})) == {"type": "string", "enum": ["name"]}

    def test_an_answer_carrying_a_quotation_is_still_read(self):
        client = MultiStepClient(detects=[])
        plan = (PlannedEntity(key="e1", classes=("Person",), mention="Ada"),)
        assert agent(client).fillable_properties(request(), plan) == {"e1": {"Person": ("name", "worksFor")}}

    def test_a_bare_name_is_still_read(self):
        """A model answering the older shape has answered the question."""
        client = MultiStepClient(detects=[], fillable={"fillable": {"e1": ["name"]}})
        plan = (PlannedEntity(key="e1", classes=("Person",), mention="Ada"),)
        assert agent(client).fillable_properties(request(), plan) == {"e1": {"Person": ("name",)}}

    def test_an_item_naming_no_property_is_dropped(self):
        client = MultiStepClient(detects=[], fillable={"fillable": {"e1": [{"stated": "Ada"}]}})
        plan = (PlannedEntity(key="e1", classes=("Person",), mention="Ada"),)
        assert agent(client).fillable_properties(request(), plan) == {"e1": {"Person": ()}}


class TestAskingForTheWordsThatStateIt:
    """Off by default, because it costs more than it buys.

    What a model writes there says what it thought it was reading, which is
    worth being able to ask for even though requiring it lowers the score.
    """

    def test_the_default_answer_is_names_alone(self):
        from oold.agent.prompts import property_schema

        assert items_for(property_schema({"e1": ("name",)})) == {"type": "string", "enum": ["name"]}

    def test_asked_for_it_the_answer_carries_both(self):
        from oold.agent.prompts import property_schema

        item = items_for(property_schema({"e1": ("name",)}, evidence=True))
        assert item["required"] == ["property", "stated"]
        assert item["properties"]["property"]["enum"] == ["name"]

    def test_the_request_decides(self):
        client = MultiStepClient(detects=[])
        plan = (PlannedEntity(key="e1", classes=("Person",), mention="Ada"),)
        agent(client).fillable_properties(request(), plan)
        assert items_for(client.formats[-1])["type"] == "string"

    def test_what_the_model_wrote_is_kept_for_the_caller(self):
        """The answer is the names; this is the working behind them."""
        client = MultiStepClient(detects=[])
        plan = (PlannedEntity(key="e1", classes=("Person",), mention="Ada"),)
        one = agent(client)
        one.fillable_properties(request(), plan)
        assert one.fillable_answer["e1"]["Person"][0] == {"property": "name", "stated": "Ada"}


class TestACallReportsOnlyWhatItWasAskedFor:
    """A grouped call is told which ids it fills and which others exist.

    The others are named so an edge has a name to point at. A model reads
    both lists and sometimes reports both, and the entity then arrives twice:
    once from the call that owns it, once from a call that was only told
    about it. Two entities in the answer where the document holds one.
    """

    def test_an_entity_another_call_owns_is_dropped(self):
        from oold.agent.extraction import _owned_by

        answered = [
            {"id": "e5", "type": "Recipe", "name": "Pancakes"},
            {"id": "e1", "type": "Person", "name": "Andrea"},
        ]
        assert _owned_by(answered, ["e5", "e6"]) == [answered[0]]

    def test_an_entity_with_no_id_is_kept(self):
        """No call can claim it, so dropping it in every group loses it."""
        from oold.agent.extraction import _owned_by

        answered = [{"type": "Recipe", "name": "Pancakes"}]
        assert _owned_by(answered, ["e5"]) == answered

    def test_the_id_is_read_under_any_of_the_names_an_answer_uses(self):
        from oold.agent.extraction import _owned_by

        assert _owned_by([{"@id": "e9", "type": "Review"}], ["e5"]) == []
        assert _owned_by([{"entity_id": "e5", "type": "Review"}], ["e5"]) != []


class TestAnEmbeddedEntityIsConstrainedToo:
    """A schema may put an entity where a value goes.

    That is how a value object is written: the address belongs to the person
    and is serialised inside it. It carries an id and may point at others, so
    it needs the same two constraints the top-level shape gets, or its id is
    one the plan never issued and nothing can be joined to it.
    """

    def _schema(self):
        return {
            "type": "object",
            "properties": {
                "entities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string"},
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "address": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "type": {"type": "string"},
                                        "id": {"type": "string"},
                                        "streetAddress": {"type": "string"},
                                    },
                                },
                            },
                        },
                    },
                }
            },
        }

    def test_the_walk_reaches_the_entity_inside_the_entity(self):
        from oold.agent.extraction import _entity_shapes

        shapes = _entity_shapes(self._schema())
        assert [sorted(shape["properties"]) for shape in shapes] == [
            ["address", "id", "name", "type"],
            ["id", "streetAddress", "type"],
        ]

    def test_the_holder_is_found_before_the_entity_it_holds(self):
        """So an embedded entity is pinned after it and never instead of it."""
        from oold.agent.extraction import _entity_shapes

        shapes = _entity_shapes(self._schema())
        assert "address" in shapes[0]["properties"]

    def test_a_schema_that_nests_nothing_is_unchanged(self):
        from oold.agent.extraction import _entity_shapes

        flat = {
            "type": "object",
            "properties": {
                "entities": {
                    "type": "array",
                    "items": {"type": "object", "properties": {"type": {"type": "string"}, "name": {"type": "string"}}},
                }
            },
        }
        assert len(_entity_shapes(flat)) == 1


EMBEDDED_ADDRESS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "type": {"type": "string"},
            "id": {"type": "string"},
            "streetAddress": {"type": "string"},
        },
    },
}
"""An embedding: an object with keys to write the entity into.

What `worksFor` and `author` in the fixture above are not. A link is declared
`{"type": "object"}` and nothing more, which carries the edge and leaves the
target's own properties to the branch the catalogue holds for its class."""

EMBEDDING_CATALOGUE = (*CATALOGUE, "PostalAddress")

EMBEDDING_BRANCHES = {
    **BRANCHES,
    "Person": {**BRANCHES["Person"], "address": EMBEDDED_ADDRESS},
    "PostalAddress": {"streetAddress": {"type": "string"}},
}

EMBEDDING_PARENTS = {**PARENTS, "PostalAddress": ("Thing",)}

EMBEDDING_RANGES = {**RANGES, "address": ("PostalAddress",)}

EMBEDDING_SCHEMA = {
    **SCHEMA,
    "properties": {
        "entities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    **SCHEMA["properties"]["entities"]["items"]["properties"],
                    "address": EMBEDDED_ADDRESS,
                },
                "required": ["type"],
            },
        }
    },
}

EMBEDDING_DOCUMENT = "Andrea lives at Hauptstrasse 1, Berlin."

EMBEDDING_PLAN = [
    {"candidates": ["Person"], "mention": "Andrea"},
    {"candidates": ["PostalAddress"], "mention": "Hauptstrasse 1"},
]

EMBEDDING_ANSWER = [
    [
        {
            "id": "e1",
            "type": "Person",
            "name": "Andrea",
            "address": [{"id": "e2", "type": "PostalAddress", "streetAddress": "Hauptstrasse 1"}],
        }
    ]
]


def embedding_request():
    return ExtractionRequest(
        document=EMBEDDING_DOCUMENT,
        schema=EMBEDDING_SCHEMA,
        branches=EMBEDDING_BRANCHES,
        parents=EMBEDDING_PARENTS,
        ranges=EMBEDDING_RANGES,
    )


def embedded_in(response_format, name="address"):
    """The entity shape an embedding slot carries, inside the holder's."""
    return items_of(response_format)["properties"][name]["items"]


class TestAnEmbeddingAbsorbsThePlannedEntity:
    """Choosing an embedding is choosing not to have that thing as a sibling.

    The property step is offered the object-valued slots beside the link ones
    and does not take them. On "Andrea lives at Hauptstrasse 1, Berlin" with
    claude-haiku-4-5 and a catalogue holding `PostalAddress`, the step chooses
    `homeLocation`, `workLocation` and `worksFor` out of 59 properties and
    never `address`, because the plan has already made the address an entity
    with an id of its own and the fill step is told to report every planned
    entity under the id given. Choosing the embedding would mean reporting the
    same thing twice. Offered a catalogue in which no separate address can be
    planned, the same model fills `address` with a nested object first time.
    """

    def run(self, fillable=None, plan=None, answers=None):
        client = MultiStepClient(
            plan=EMBEDDING_PLAN if plan is None else plan,
            fillable=fillable or {"fillable": {"e1": ["name", "address.streetAddress"], "e2": ["streetAddress"]}},
            answers=EMBEDDING_ANSWER if answers is None else answers,
        )
        result = agent(client, catalogue=EMBEDDING_CATALOGUE).run(embedding_request())
        return client, result

    def test_an_entity_a_chosen_embedding_absorbs_leaves_the_top_level_plan(self):
        client, result = self.run()
        assert result.absorbed == {"e2": "e1"}
        # It is still asked which properties it fills, because that answer is
        # what the holder writes inside itself. What it no longer has is a
        # place of its own in the extract call.
        assert len([fmt for fmt in client.formats if _is_keyed(fmt)]) == 1

    def test_the_holder_is_the_only_entity_the_extract_call_is_asked_to_report(self):
        client, _ = self.run()
        content = extract_system(client)
        assert 'e1 ("Andrea"):' in content
        assert 'e2 ("Hauptstrasse 1"):' not in content

    def test_the_absorbed_entity_keeps_what_the_plan_read_of_it(self):
        """It is written inside its holder rather than under a key of its
        own, so the plan's record of it is the only place its class and its
        mention survive."""
        _, result = self.run()
        assert result.selected["e2"] == ("PostalAddress",)
        assert result.mentions["e2"] == "Hauptstrasse 1"

    def test_the_call_that_holds_it_is_given_the_properties_it_fills(self):
        """The trim reaches every shape in the answer, the embedded one
        included, so a call keeping the holder's properties alone would leave
        the absorbed entity with a class and an id and nowhere to put its
        value."""
        client, _ = self.run()
        assert "streetAddress" in embedded_in(extract_format(client))["properties"]
        assert "streetAddress" not in items_of(extract_format(client))["properties"]

    def test_the_absorbed_entity_is_reported_inside_its_holder(self):
        _, result = self.run()
        assert [entity["id"] for entity in result.payload["entities"]] == ["e1"]
        assert result.payload["entities"][0]["address"][0]["id"] == "e2"

    def test_an_entity_no_chosen_embedding_can_absorb_stays_at_the_top_level(self):
        """The step declining the embedding leaves the plan as it was. What it
        chose is the measurement, and a pipeline that absorbed on its own
        behalf would be answering the question the step was asked."""
        client, result = self.run(
            fillable={"fillable": {"e1": ["name"], "e2": ["streetAddress"]}},
            answers=[
                [{"id": "e1", "type": "Person", "name": "Andrea"}],
                [{"id": "e2", "type": "PostalAddress", "streetAddress": "Hauptstrasse 1"}],
            ],
        )
        assert result.absorbed == {}
        # Detect, three property calls and one extract call per entity. The
        # third property call is the object standing in `address`, which is
        # asked about whether or not the slot holding it is chosen.
        assert client.calls == 5
        assert sorted(entity["id"] for entity in result.payload["entities"]) == ["e1", "e2"]

    def test_an_entity_two_holders_could_absorb_stays_at_the_top_level(self):
        """Which of them the document put it inside is a question the document
        already answered, and picking one would be inventing an answer."""
        _, result = self.run(
            plan=[
                {"candidates": ["Person"], "mention": "Andrea"},
                {"candidates": ["Person"], "mention": "Bert"},
                {"candidates": ["PostalAddress"], "mention": "Hauptstrasse 1"},
            ],
            fillable={"fillable": {"e1": ["address"], "e2": ["address"], "e3": ["streetAddress"]}},
            answers=[
                [{"id": "e1", "type": "Person"}, {"id": "e2", "type": "Person"}],
                [{"id": "e3", "type": "PostalAddress", "streetAddress": "Hauptstrasse 1"}],
            ],
        )
        assert result.absorbed == {}
        assert sorted(entity["id"] for entity in result.payload["entities"]) == ["e1", "e2", "e3"]

    def test_two_entities_that_could_absorb_each_other_both_stay(self):
        """Two embeddings pointing at each other is not a chain. Written out,
        each would sit inside the other and the answer would have nothing at
        the top level at all."""
        from oold.agent.extraction import _absorbed_by

        colleague = {
            "type": "object",
            "properties": {"type": {"type": "string"}, "id": {"type": "string"}, "name": {"type": "string"}},
        }
        schema = {
            "type": "object",
            "properties": {
                "entities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"type": {"type": "string"}, "id": {"type": "string"}, "colleague": colleague},
                    },
                }
            },
        }
        plan = (
            PlannedEntity(key="e1", classes=("Person",), mention="Ada"),
            PlannedEntity(key="e2", classes=("Person",), mention="Grace"),
        )
        chosen = {"e1": ("colleague",), "e2": ("colleague",)}
        assert _absorbed_by(schema, plan, chosen, {"colleague": ("Person",)}, PARENTS) == {}

    def test_an_edge_reaching_an_entity_written_inside_another_is_not_dangling(self):
        """It was reported, under the id it was planned under. Reading the top
        level alone would count every edge into an absorbed entity a miss."""
        from oold.agent.extraction import _edges_of

        answered = [
            {"id": "e1", "type": "Person", "address": [{"id": "e3", "type": "PostalAddress"}]},
            {"id": "e2", "type": "Person", "worksFor": "e3"},
        ]
        links, dangling = _edges_of(answered, {"worksFor": ("PostalAddress",)})
        assert links == [Edge(source="e2", prop="worksFor", target="e3")]
        assert dangling == []

    def test_an_edge_an_embedded_object_states_is_read_from_where_it_stands(self):
        """The object is where an entity is written, and an entity written in
        place points at others. Reading the top level alone leaves the thing
        it names with nothing pointing at it in the record while the answer
        points at it."""
        from oold.agent.extraction import _edges_of

        answered = [
            {"id": "e1", "type": "Recipe", "supply": [{"id": "s1", "type": "HowToSupply", "item": ["e2"]}]},
            {"id": "e2", "type": "Product", "name": "Sugar"},
        ]
        links, dangling = _edges_of(answered, {"item": ("Thing",)})
        assert links == [Edge(source="s1", prop="item", target="e2")]
        assert dangling == []

    def test_an_embedded_object_with_no_id_still_states_its_edge(self):
        """The fill step mints no id for an embedded object, so this is the
        shape a real answer takes and the one above is not.

        Dropped, the record could not tell a model that asserted three correct
        links from one that asserted none: both came back with no links at
        all. The id is the one the reader reifies the object under, so the
        edge and the node it starts at are the same node."""
        from oold.agent.extraction import _edges_of

        answered = [
            {
                "id": "e1",
                "type": "HowTo",
                "supply": [
                    {"type": "HowToSupply", "item": "e2"},
                    {"type": "HowToSupply", "item": "e3"},
                ],
            },
            {"id": "e2", "type": "Product", "name": "Milk"},
            {"id": "e3", "type": "Product", "name": "Sugar"},
        ]
        links, dangling = _edges_of(answered, {"item": ("Thing",)})
        assert links == [
            Edge(source="e1-supply-1", prop="item", target="e2"),
            Edge(source="e1-supply-2", prop="item", target="e3"),
        ]
        assert dangling == []

    def test_a_lone_embedded_object_counts_as_the_first(self):
        """The reader numbers from one and numbers a bare object as one, so a
        property holding a single object and one holding a list of one name
        the same node."""
        from oold.agent.extraction import _edges_of

        answered = [
            {"id": "e1", "type": "HowTo", "supply": {"type": "HowToSupply", "item": "e2"}},
            {"id": "e2", "type": "Product", "name": "Milk"},
        ]
        links, _ = _edges_of(answered, {"item": ("Thing",)})
        assert links == [Edge(source="e1-supply-1", prop="item", target="e2")]

    def test_the_holder_states_no_edge_its_object_stated(self):
        """`supply.item` is the supply's, and a `HowTo` has no `item`. Read
        the other way every link inside an embedded object was asserted twice,
        once from a class whose branch does not declare it, and a supply
        naming its own procedure became a self-loop on that procedure."""
        from oold.agent.extraction import _edges_of

        answered = [
            {"id": "e1", "type": "HowTo", "supply": [{"type": "HowToSupply", "item": "e1"}]},
        ]
        links, dangling = _edges_of(answered, {"item": ("Thing",)})
        assert [edge.source for edge in links] == ["e1-supply-1"]
        assert not any(edge.source == edge.target for edge in [*links, *dangling])

    def test_the_record_is_serialisable(self):
        _, result = self.run()
        described = result.describe()
        assert json.dumps(described)
        assert described["absorbed"] == {"e2": "e1"}


EMBEDDED_QUANTITY = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "type": {"type": "string"},
            "id": {"type": "string"},
            "unitText": {"type": "string"},
            "unitCode": {"type": "string"},
            "name": {"type": "string"},
        },
        "required": ["type"],
    },
}
"""An embedded object with more than one slot, one of them named as the holder
names one of its own.

``name`` is the collision the property step has to survive. The holder choosing
it says the document names the person, and it says nothing about whether the
quantity written inside the person is named."""

QUANTITY_SCHEMA = {
    **SCHEMA,
    "properties": {
        "entities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    **SCHEMA["properties"]["entities"]["items"]["properties"],
                    "quantity": EMBEDDED_QUANTITY,
                },
                "required": ["type"],
            },
        }
    },
}

QUANTITY_BRANCHES = {**BRANCHES, "Person": {**BRANCHES["Person"], "quantity": EMBEDDED_QUANTITY}}


def quantity_request():
    return ExtractionRequest(
        document="Ada carries 3 g.",
        schema=QUANTITY_SCHEMA,
        branches=QUANTITY_BRANCHES,
        parents=PARENTS,
        ranges=RANGES,
    )


class TestAPropertyInsideAnObjectIsOfferedByItsPath:
    """A slot holding an object is not a thing a document states; what it
    holds is.

    Offering the holder left the step choosing a container, and a second
    round asking what went into it asked about every object the class could
    hold rather than the ones anything chose. A leaf path says both at once:
    choosing `quantity.unitText` says the document gives a unit, and that a
    quantity is therefore stated.
    """

    def run(self, fillable=None):
        client = MultiStepClient(
            plan=[{"candidates": ["Person"], "mention": "Ada"}],
            fillable=fillable or {"fillable": {"e1": ["name", "quantity.unitText"]}},
            answers=[[{"id": "e1", "type": "Person", "name": "Ada", "quantity": [{"type": "QuantitativeValue"}]}]],
        )
        result = agent(client).run(quantity_request())
        return client, result

    def test_the_holder_is_not_offered_on_its_own(self):
        """Picking it would say a quantity is stated without saying what of
        it, which is the question the second round existed to ask."""
        offered = offered_properties(self.run()[0])["e1"]
        assert "quantity" not in offered

    def test_its_leaves_are_offered_instead(self):
        offered = offered_properties(self.run()[0])["e1"]
        assert "quantity.unitText" in offered and "quantity.unitCode" in offered

    def test_choosing_a_leaf_chooses_the_slot_that_holds_it(self):
        _, result = self.run()
        assert "quantity" in result.properties_chosen["e1"]

    def test_the_object_carries_what_was_chosen_under_it(self):
        client, _ = self.run()
        inside = embedded_in(extract_format(client), "quantity")
        assert sorted(inside["properties"]) == ["id", "type", "unitText"]

    def test_every_object_can_decline_what_was_chosen_inside(self):
        """Whether a document states a property of an object is a claim about
        one of them, and the objects do not exist until the answer does: a
        page giving a unit for one quantity and not the next would have to
        invent the second. Each subset leaves its own way out, so the test is
        that there is one rather than which."""
        for profile, declines in (("openai", "null"), ("anthropic", "absent")):
            client = MultiStepClient(
                plan=[{"candidates": ["Person"], "mention": "Ada"}],
                fillable={"fillable": {"e1": ["name", "quantity.unitText"]}},
                answers=[[{"id": "e1", "type": "Person", "name": "Ada", "quantity": [{"type": "QuantitativeValue"}]}]],
            )
            agent(client, profile=profile).run(quantity_request())
            inside = embedded_in(extract_format(client), "quantity")
            slot = inside["properties"]["unitText"]
            if declines == "null":
                assert "null" in slot["type"], profile
            else:
                assert "unitText" not in (inside.get("required") or []), profile

    def test_the_holder_still_requires_the_slot(self):
        """The rule that a chosen property is required holds where it fixed
        something: an entity that came back carrying its class and nothing
        else."""
        client, _ = self.run()
        shape = items_of(extract_format(client), "e1")
        assert "quantity" in shape["required"]

    def test_the_class_slot_survives_beside_what_was_chosen(self):
        """It is what the embedded object's class is graded against, and no
        step was ever asked about it."""
        client, _ = self.run()
        assert "type" in embedded_in(extract_format(client), "quantity")["properties"]

    def test_a_slot_nothing_was_chosen_under_is_not_offered(self):
        """A container cannot be chosen on its own, so an object nothing
        states anything about has no reason to be in the call."""
        client, _ = self.run(fillable={"fillable": {"e1": ["name"]}})
        assert "quantity" not in items_of(extract_format(client), "e1")["properties"]

    def test_the_object_is_not_an_entity_anywhere(self):
        """It has no id of its own to be planned under, nothing points at it,
        and the extract call answers under the plan's keys alone."""
        client, result = self.run()
        assert sorted(result.selected) == ["e1"]
        assert sorted(result.properties_chosen) == ["e1"]
        assert sorted(key for fmt in client.formats if _is_keyed(fmt) for key in fmt["properties"]) == ["e1"]

    def test_one_call_asks_about_the_entity_and_everything_in_it(self):
        """The round that asked separately is gone, so a page holding a dozen
        objects costs no more calls than one holding none."""
        client, _ = self.run()
        assert len(fillable_formats(client)) == 1


class TestASchemaThatOffersNoObjectSlot:
    """Nothing about the existing behaviour may change where there is no
    embedding to choose, which is every corpus that declares its node-valued
    properties as plain links."""

    def test_a_link_declared_as_a_bare_object_is_not_an_embedding(self):
        """`{"type": "object"}` is what a plain link is declared as. It holds
        no key to write a value under, so an entity absorbed into it would
        have nowhere to go."""
        from oold.agent.extraction import _embedded_properties

        assert _embedded_properties(SCHEMA) == set()

    def test_an_object_with_properties_of_its_own_is_one(self):
        from oold.agent.extraction import _embedded_properties

        assert _embedded_properties(EMBEDDING_SCHEMA) == {"address"}

    def test_the_run_makes_the_calls_it_made_before_and_absorbs_nothing(self):
        client = MultiStepClient()
        result = agent(client).run(request())
        assert result.absorbed == {}
        assert client.calls == 5
        assert sorted(key for fmt in client.formats if _is_keyed(fmt) for key in fmt["properties"]) == ["e1", "e2"]
        assert sorted(entity["id"] for entity in result.payload["entities"]) == ["e1", "e2"]
        assert result.properties_chosen == {"e1": ("name", "worksFor"), "e2": ("name",)}
        assert result.links == [Edge(source="e1", prop="worksFor", target="e2")]


class TestAListEncodedAsAString:
    """claude-sonnet-5 answers the plan step with the array inside a string.

    The entities are right and doubly encoded, so a reader taking the declared
    type at its word plans nothing and the chain stops after its first call.
    """

    def _entities(self, payload):
        from oold.agent.extraction import _entities_of

        return _entities_of(payload)

    def test_the_entities_are_read_out_of_the_string(self):
        payload = {"entities": '[{"mention": "Ada", "candidates": ["Person"]}]'}
        assert self._entities(payload) == [{"mention": "Ada", "candidates": ["Person"]}]

    def test_the_object_brace_the_model_put_inside_the_quotes_is_dropped(self):
        """The answer seen in the wild is not a quoted array: it is a quoted
        object whose opening brace was eaten, so the string ends one brace
        past the array."""
        payload = {"entities": '[{"mention": "Ada", "candidates": ["Person"]}]}'}
        assert self._entities(payload) == [{"mention": "Ada", "candidates": ["Person"]}]

    def test_a_lone_wrapper_is_unwrapped_too(self):
        payload = {"EntityCandidates": '[{"mention": "Ada", "candidates": ["Person"]}]'}
        assert self._entities(payload) == [{"mention": "Ada", "candidates": ["Person"]}]

    def test_prose_is_still_the_failure_it_is(self):
        assert self._entities({"entities": "I could not find any entities."}) == []

    def test_a_string_holding_something_other_than_objects_is_refused(self):
        assert self._entities({"entities": '["Ada", "Acme"]'}) == []

    def test_a_plain_list_is_unaffected(self):
        assert self._entities({"entities": [{"mention": "Ada"}]}) == [{"mention": "Ada"}]


class TestTheCatalogueEntryFollowsTheGrammar:
    """The entry describes the class the call is being asked about.

    A recipe extract was shown `cookingMethod`, `cookTime`, `recipeCategory`
    and `recipeCuisine`, none of them in its grammar, and not shown `name`,
    `author` or `hasPart`, all three of which were.
    """

    ENTRY = (
        "- Person\n"
        "  A person, alive or dead.\n"
        "  extends: Thing\n"
        "  name (text)\n"
        "  jobTitle (text)\n"
        "  worksFor (link: Organization)\n"
        "  reached by: Organization.employee"
    )

    def _narrowed(self, keep):
        from dataclasses import replace

        from oold.agent.enforcement import ARMS

        enforcement = replace(ARMS["schema-dump-catalog-enforced"], catalogue=("Person",), catalogue_text=(self.ENTRY,))
        return enforcement.with_properties(keep).catalogue_text[0]

    def test_a_property_outside_the_grammar_is_dropped(self):
        assert "jobTitle" not in self._narrowed({"name", "worksFor"})

    def test_a_property_inside_it_stays(self):
        entry = self._narrowed({"name", "worksFor"})
        assert "name (text)" in entry
        assert "worksFor (link: Organization)" in entry

    def test_what_the_class_is_survives_the_narrowing(self):
        """The heading, the gloss and what it extends say what the class is,
        not what this call may write."""
        entry = self._narrowed(set())
        for line in ("- Person", "A person, alive or dead.", "extends: Thing"):
            assert line in entry

    def test_an_entry_with_no_rendering_is_left_alone(self):
        from dataclasses import replace

        from oold.agent.enforcement import ARMS

        bare = replace(ARMS["schema-dump-catalog-enforced"], catalogue=("Person",), catalogue_text=None)
        assert bare.with_properties({"name"}).catalogue_text is None


class TestTheFillableStepIsShownItsClasses:
    """The step is asked which of a class's properties the document fills.

    Shown names alone it files values under the wrong slot: `contentLocation`
    and `provider` both read like the gallery holding a painting, and the
    entry is where they are told apart.
    """

    def _system(self, **kwargs):
        client = MultiStepClient()
        agent(client, **kwargs).run(request())
        return fillable_system(client)

    def test_the_entries_are_shown(self):
        assert "The classes these entities were placed in:" in self._system()

    def test_only_the_classes_the_plan_settled_on(self):
        """The rest of the catalogue describes classes nothing on the plan
        can be."""
        shown = self._system()
        assert "- Person" in shown
        assert "- Movie" not in shown


class TestEntitiesOfOneClassShareAnEnumeration:
    """Nineteen entities over four classes wrote the enumeration nineteen
    times, and Anthropic refused the grammar as too complex to compile."""

    def _schema(self):
        from oold.agent.prompts import property_schema

        return property_schema({"e1": ("name", "author"), "e2": ("name", "author"), "e3": ("name",)})

    def test_one_definition_per_distinct_set(self):
        assert len(self._schema()["$defs"]) == 2

    def test_entities_offered_the_same_names_reach_the_same_one(self):
        offered = self._schema()["properties"]["fillable"]["properties"]
        assert offered["e1"] == offered["e2"]
        assert offered["e1"] != offered["e3"]

    def test_every_entity_still_gets_its_own_names(self):
        from oold.agent.prompts import property_schema

        built = property_schema({"e1": ("name", "author"), "e3": ("name",)})
        assert enums_of(built) == {"e1": ["name", "author"], "e3": ["name"]}


class TestTheFlagFormOfTheFillableStep:
    """The same question asked as a boolean per property.

    A provider refuses an enumeration of a hundred and thirty-three strings
    as too complex to compile, however short the array is bounded. A fixed
    object of booleans carries no enumeration.
    """

    def _schema(self, **kwargs):
        from oold.agent.prompts import property_schema

        return property_schema({"e1": ("name", "author")}, flags=True, **kwargs)

    def _definition(self):
        built = self._schema()
        reference = built["properties"]["fillable"]["properties"]["e1"]
        return built["$defs"][reference["$ref"].rsplit("/", 1)[-1]]

    def test_every_property_is_a_boolean(self):
        properties = self._definition()["properties"]
        assert {name: slot["type"] for name, slot in properties.items()} == {
            "name": "boolean",
            "author": "boolean",
        }

    def test_nothing_is_enumerated(self):
        import json

        assert '"enum"' not in json.dumps(self._schema())

    def test_every_property_is_required_so_none_is_skipped(self):
        """A property left out is the recall failure the form exists to fix,
        and optional keys are the shape the provider charges for."""
        assert self._definition()["required"] == ["name", "author"]

    def test_the_answer_is_read_as_the_names_marked_true(self):
        from oold.agent.extraction import _stated_properties

        assert _stated_properties({"name": True, "author": False}) == ["name"]

    def test_the_name_form_is_still_read(self):
        from oold.agent.extraction import _stated_properties

        assert _stated_properties(["name"]) == ["name"]

    def test_a_run_in_the_flag_form_reaches_the_same_answer(self):
        client = MultiStepClient(
            fillable={
                "fillable": {
                    "e1": {"name": True, "worksFor": True, "jobTitle": False},
                    "e2": {"name": True, "legalName": False},
                }
            }
        )
        result = agent(client, property_flags=True).run(request())
        assert result.properties_chosen == {"e1": ("name", "worksFor"), "e2": ("name",)}


class TestWhatTheEnumerationIsBuying:
    """The property step can be asked the same question with no grammar.

    What the enumeration prevents is only countable by taking it away: a name
    the step answers that it was never offered is dropped either way, so the
    constrained run cannot tell you whether the model would have invented one.
    """

    OFFERED = {"fillable": {"e1": ["name", "worksFor", "sparkle"], "e2": ["name", "glow"]}}

    def test_a_name_outside_the_offer_is_recorded(self):
        client = MultiStepClient(fillable=self.OFFERED)
        result = agent(client, constrain_properties=False).run(request())
        assert result.properties_invented == {"e1": ("sparkle",), "e2": ("glow",)}

    def test_it_is_still_dropped_from_the_answer(self):
        client = MultiStepClient(fillable=self.OFFERED)
        result = agent(client, constrain_properties=False).run(request())
        assert result.properties_chosen["e1"] == ("name", "worksFor")

    def test_the_property_call_is_sent_no_grammar(self):
        client = MultiStepClient()
        agent(client, constrain_properties=False).run(request())
        assert all(fmt is None for fmt in fillable_formats(client)) or not fillable_formats(client)

    def test_the_extract_call_still_has_one(self):
        """The axis is the property step alone, so a run stays comparable on
        everything else."""
        client = MultiStepClient()
        agent(client, constrain_properties=False).run(request())
        assert extract_format(client) is not None

    def test_an_answer_inside_the_offer_records_nothing(self):
        """Which is what a bound grammar guarantees. The record counts what
        the model wrote, not what the arm asked for, so a run under a real
        decoder comes back empty by construction."""
        client = MultiStepClient()
        assert agent(client).run(request()).properties_invented == {}


class TestAnAnswerKeyedByAClassNobodyOffered:
    """The other way the step's answer is lost whole.

    A property outside the offer is dropped and counted. A class outside it
    takes everything under it, because the reader finds no offered class in
    the object and falls back to reading the object itself as a list, which a
    dict never is. Nothing moved, so nothing said so.
    """

    MISFILED = {"fillable": {"e1": {"Sparkle": ["name", "worksFor"]}, "e2": {"Organization": ["name"]}}}

    def test_the_class_is_recorded(self):
        client = MultiStepClient(fillable=self.MISFILED)
        result = agent(client, constrain_properties=False).run(request())
        assert result.classes_misfiled == {"e1": ("Sparkle",)}

    def test_the_entity_states_nothing(self):
        """Pinned so the diagnostic is read beside the loss it explains."""
        client = MultiStepClient(fillable=self.MISFILED)
        result = agent(client, constrain_properties=False).run(request())
        assert result.properties_chosen.get("e1", ()) == ()

    def test_an_answer_under_an_offered_class_records_nothing(self):
        client = MultiStepClient()
        assert agent(client).run(request()).classes_misfiled == {}


class TestWhatOneEntityCostsTheCompiler:
    """A name two candidate classes share is one slot, not two.

    Summed per class, an entity offered the same properties as either of two
    classes was charged twice for each, which halves the budget and splits a
    request that would have compiled.
    """

    def test_a_name_both_classes_offer_is_counted_once(self):
        from oold.agent.extraction import _offered_names

        assert _offered_names({"Person": ("name", "jobTitle"), "Thing": ("name",)}) == ("name", "jobTitle")

    def test_an_offer_with_no_classes_costs_nothing(self):
        from oold.agent.extraction import _offered_names

        assert _offered_names({}) == ()


class TestTheAnswerFormIsSaidInWords:
    """A condition that sends no schema leaves the words the only place the
    form is stated. Asked for flags with the grammar off, the property step
    was sent a request byte-identical to the one asking for names."""

    def _system(self, **kwargs):
        client = MultiStepClient()
        agent(client, **kwargs).run(request())
        return fillable_system(client)

    def test_the_names_form_asks_for_a_list(self):
        assert "one list of property names per entity" in self._system()

    def test_the_flag_form_asks_for_true_and_false(self):
        said = self._system(property_flags=True)
        assert "true where the document states a value" in said
        assert "one list of property names per entity" not in said

    def test_it_is_said_even_with_no_grammar(self):
        said = self._system(property_flags=True, constrain_properties=False)
        assert "true where the document states a value" in said

    def test_the_two_forms_send_different_requests(self):
        names = self._system(constrain_properties=False)
        flags = self._system(property_flags=True, constrain_properties=False)
        assert names != flags


class TestTheRequestIsSizedToWhatCompiles:
    """The compiler charges for entities times names, not for either alone.

    Measured on claude-haiku-4-5: 5 names per entity fits 64 entities, 20
    names fits 35, 62 names fits 12, 133 names fits 7. Over the budget the
    request is refused outright, so the step has to size itself.
    """

    def _calls(self, names, profile="anthropic"):
        built = agent(MultiStepClient(detects=[]), profile=profile)
        return built._per_call(tuple(f"p{j}" for j in range(names)))

    def test_a_narrow_class_goes_in_one_call(self):
        assert self._calls(5) >= 40

    def test_a_wide_class_is_split(self):
        assert 1 < self._calls(62) < 20

    def test_the_split_follows_the_names_not_a_fixed_count(self):
        assert self._calls(5) > self._calls(62) > self._calls(133)

    def test_a_provider_declaring_no_budget_is_not_split(self):
        assert self._calls(62, profile="openai") >= 62

    def test_every_entity_still_reaches_a_call(self):
        client = MultiStepClient()
        result = agent(client).run(request())
        assert set(result.properties_chosen) == {"e1", "e2"}


class TestAnObjectTwoClassesHoldIsWrittenOnce:
    """The class definitions are shared through ``$defs`` and what they hold
    is not, so the grammar repeats an embedded object once per class able to
    hold it."""

    def _defs(self, **extra):
        from oold.agent.extraction import _hoisted

        quantity = {"type": "object", "properties": {"unitText": {"type": "string"}}}
        return _hoisted({
            "Person": {"type": "object", "properties": {"height": quantity}},
            "Book": {"type": "object", "properties": {"weight": quantity}},
            **extra,
        })

    def test_the_repeated_body_is_written_once_and_referenced(self):
        hoisted = self._defs()
        assert hoisted["Person"]["properties"]["height"] == {"$ref": "#/$defs/shared1"}
        assert hoisted["Book"]["properties"]["weight"] == {"$ref": "#/$defs/shared1"}
        assert hoisted["shared1"] == {"type": "object", "properties": {"unitText": {"type": "string"}}}

    def test_a_body_only_one_definition_holds_stays_where_it_is(self):
        from oold.agent.extraction import _hoisted

        only = {"Person": {"type": "object", "properties": {"height": {"type": "object", "properties": {}}}}}
        assert _hoisted(only) == only

    def test_a_definition_is_never_hoisted_into_a_reference_to_another(self):
        """A class definition is an object with properties like any other, so
        hoisting on shape alone leaves a ``$defs`` entry that is nothing but a
        ``$ref``, which OpenAI rejects as not a valid JSON Schema."""
        from oold.agent.extraction import _hoisted

        body = {"type": "object", "properties": {"name": {"type": "string"}}}
        hoisted = _hoisted({"Person": body, "Author": dict(body)})
        assert hoisted == {"Person": body, "Author": body}

    def test_two_bodies_differing_anywhere_stay_apart(self):
        """The same slot pinned to different ids is a different grammar, and
        sharing it would offer one entity's slot the targets of another's."""
        from oold.agent.extraction import _hoisted

        left = {"type": "object", "properties": {"of": {"enum": ["e1"]}}}
        right = {"type": "object", "properties": {"of": {"enum": ["e2"]}}}
        hoisted = _hoisted({
            "Person": {"type": "object", "properties": {"a": left, "b": left}},
            "Book": {"type": "object", "properties": {"a": right, "b": right}},
        })
        assert len([name for name in hoisted if name.startswith("shared")]) == 2

    def test_a_batch_keeps_the_body_its_definitions_reach(self):
        """It is referenced from inside a definition and not from a key, so
        narrowing a batch by its keys alone drops it and the provider refuses
        the batch for a reference to something not in the schema."""
        from oold.agent.extraction import _reachable_defs

        hoisted = self._defs()
        assert _reachable_defs({"Person"}, hoisted) == {"Person", "shared1"}


class TestAProviderThatWillNotCompileTheBatch:
    """A budget predicts the boundary and does not find it.

    The measured budget put nineteen keys one over, and the same schema with
    eighteen compiled. Halving costs a wasted request and needs no model of
    the provider, so it survives the catalogue or the plan moving.
    """

    class _Picky(MultiStepClient):
        """Refuses any extract call carrying more than one entity."""

        def invoke(self, messages, *, response_format=None, strict=False):
            properties = (response_format or {}).get("properties") or {}
            if _is_keyed(response_format) and len(properties) > 1:
                raise RuntimeError("The compiled grammar is too large, which would cause performance issues.")
            return super().invoke(messages, response_format=response_format, strict=strict)

    def test_the_run_still_reports_every_entity(self):
        result = agent(self._Picky()).run(request())
        assert sorted(entity["id"] for entity in result.payload["entities"]) == ["e1", "e2"]

    def test_it_asked_one_entity_at_a_time(self):
        client = self._Picky()
        agent(client).run(request())
        assert all(len(fmt["properties"]) == 1 for fmt in client.formats if _is_keyed(fmt) and fmt)

    def test_another_failure_is_not_retried_away(self):
        import pytest

        class Broken(MultiStepClient):
            def invoke(self, messages, *, response_format=None, strict=False):
                if _is_keyed(response_format):
                    raise RuntimeError("the deployment is on fire")
                return super().invoke(messages, response_format=response_format, strict=strict)

        with pytest.raises(RuntimeError, match="on fire"):
            agent(Broken()).run(request())

    def test_the_refusal_is_recognised_by_what_it_says(self):
        from oold.agent.extraction import _refused_to_compile

        assert _refused_to_compile(RuntimeError("Schema is too complex for compilation."))
        assert _refused_to_compile(RuntimeError("Expected at most 1000 enum values"))
        assert not _refused_to_compile(RuntimeError("rate limit exceeded"))


class TestAHostThatRefusesByAnsweringNothing:
    """Two backends signal a refused schema with HTTP 200 and no choices.

    There is no error to read, so it reaches the agent as "answered with no
    choices" and reads like a dead deployment. llama-3.3-70b-instruct was
    written off on that reading and answers a 600-property schema fine.
    """

    class _Silent(MultiStepClient):
        def invoke(self, messages, *, response_format=None, strict=False):
            properties = (response_format or {}).get("properties") or {}
            if _is_keyed(response_format) and len(properties) > 1:
                raise ValueError("llama-3.3-70b-instruct answered with no choices, so there is nothing to read")
            return super().invoke(messages, response_format=response_format, strict=strict)

    def test_the_batch_is_split_rather_than_failed(self):
        result = agent(self._Silent()).run(request())
        assert sorted(entity["id"] for entity in result.payload["entities"]) == ["e1", "e2"]

    def test_the_refusal_is_recognised(self):
        from oold.agent.extraction import _refused_to_compile

        assert _refused_to_compile(ValueError("m answered with no choices, so there is nothing to read"))


class TestWhatAnOfferedPathSaysItHolds:
    """Every offered path says what it reaches, holds or is. One that said
    nothing was being compared against one that advertised the entities it
    would reach, and the step took the fuller reading.
    """

    SCHEMA = {
        "type": "object",
        "properties": {
            "entities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "id": {"type": "string"},
                        "name": {"type": "array", "items": {"type": "string"}},
                        "supply": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "type": {"type": "string"},
                                    "item": {"type": "string"},
                                    "requiredQuantity": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            }
        },
    }

    PLAN = (
        PlannedEntity(key="e1", classes=("Organization",), mention="Initech"),
        PlannedEntity(key="e2", classes=("Organization",), mention="Acme"),
    )

    def _read(self, **asked):
        from oold.agent.extraction import _readings

        asked_for = replace(request(), schema=self.SCHEMA, branches={}, **asked)
        offered = agent(MultiStepClient()).available_properties(asked_for, self.PLAN)
        return _readings(asked_for, self.PLAN, dict(offered))["e1"]

    def test_a_path_into_an_object_is_what_is_offered(self):
        """Not the container: picking `supply.item` implies `supply`."""
        read = self._read()
        assert "supply.item" in read
        assert "supply" not in read

    def test_each_path_says_how_it_reads(self):
        """Inside is not a lesser place for a property to be: a name alone
        is not comparable with one that says what it reaches."""
        read = self._read()
        assert read["supply.item"] == "string"
        assert read["supply.requiredQuantity"] == "string"

    def test_a_reference_inside_says_what_it_reaches(self):
        assert self._read(ranges={"item": ("Organization",)})["supply.item"] == "points at e1, e2"

    def test_the_class_and_id_slots_are_not_offered(self):
        """They are bookkeeping, not something the document states."""
        assert not {"supply.id", "supply.type"} & set(self._read())

    def test_a_property_taking_a_literal_says_its_type(self):
        assert self._read()["name"] == "string"

    def test_the_prompt_says_it(self):
        from oold.agent.prompts import build_property_messages

        messages = build_property_messages(
            replace(request(), schema=self.SCHEMA),
            {"e1": ("name", "supply.item")},
            readings={"e1": {"name": "string", "supply.item": "points at e2"}},
        )
        said = messages[0].content
        assert "supply.item (points at e2)" in said
        assert "name (string)" in said

    def test_an_entity_is_told_it_is_not_its_own_target(self):
        """Offered `mentions (points at e1 ... e12)`, e1 read its own key in
        the list and pointed the property at itself. Said once rather than
        cut from each list: the targets come off the range and are the same
        for every entity in the group, so cutting one key per entity means
        no two of them can share a block."""
        from oold.agent.prompts import build_property_messages

        said = build_property_messages(request(), {"e1": ("name",)}, readings={"e1": {"name": "string"}})
        assert "No property points an entity at itself." in said[0].content
        # Still listed, which is what the sentence is there to correct.
        assert self._read(ranges={"item": ("Organization",)})["supply.item"] == "points at e1, e2"

    def test_two_entities_do_not_share_one_table(self):
        """The same name is not the same declaration for both: read from one
        table over the whole plan, whichever was walked last decided how it
        read for the other."""
        from oold.agent.extraction import _readings

        asked = replace(request(), schema=self.SCHEMA, branches={})
        plan = (*self.PLAN, PlannedEntity(key="e3", classes=("Person",), mention="Ada"))
        offered = agent(MultiStepClient()).available_properties(asked, plan)
        read = _readings(asked, plan, dict(offered))
        assert set(read) == {"e1", "e2", "e3"}


class TestAPathIntoAnObjectSurvivesToTheExtractCall:
    """Chosen at the fillable step and then dropped from the shape it was
    chosen for. The keep set holds `requiredQuantity.value` and the slot is
    named `requiredQuantity`, so one flat set matched at every depth kept
    neither, and the step was sent a supply with nowhere to put the amount.
    """

    SLOT = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "type": {"type": "string"},
                "item": {"type": "string"},
                "estimatedCost": {"type": "string"},
                "requiredQuantity": {
                    "type": "object",
                    "properties": {
                        "value": {"type": "number"},
                        "unitText": {"type": "string"},
                        "minValue": {"type": "number"},
                    },
                },
            },
        },
    }

    def _narrowed(self, *keep):
        from oold.agent.extraction import _narrowed_slot

        return _narrowed_slot(copy.deepcopy(self.SLOT), set(keep))["items"]["properties"]

    def test_the_object_a_path_runs_through_is_kept(self):
        assert "requiredQuantity" in self._narrowed("item", "requiredQuantity.value")

    def test_only_the_properties_under_it_that_were_chosen_survive(self):
        held = self._narrowed("item", "requiredQuantity.value")["requiredQuantity"]
        assert set(held["properties"]) == {"value"}

    def test_a_slot_no_path_names_is_still_dropped(self):
        assert "estimatedCost" not in self._narrowed("item", "requiredQuantity.value")

    def test_the_first_segment_alone_keeps_the_whole_object(self):
        """Nothing said which of its properties to keep, so none is dropped."""
        held = self._narrowed("requiredQuantity")["requiredQuantity"]
        assert set(held["properties"]) == {"value", "unitText", "minValue"}


class TestEntitiesOfferedTheSameThingShareOneBlock:
    """Written out per entity, twenty-one ingredients were sent the same two
    hundred lines twenty-one times to collect twenty-one answers of one word.
    """

    def _said(self, offered, readings):
        from oold.agent.prompts import build_property_messages

        return build_property_messages(request(), offered, readings=readings).__getitem__(0).content

    def test_one_list_carries_both_headers(self):
        said = self._said(
            {"e1": ("name", "url"), "e2": ("name", "url")},
            {"e1": {"name": "string", "url": "string"}, "e2": {"name": "string", "url": "string"}},
        )
        assert "e1:\ne2:\n  name (string)\n  url (string)" in said
        assert said.count("  name (string)") == 1

    def test_a_different_list_is_a_different_block(self):
        said = self._said(
            {"e1": ("name",), "e2": ("url",)},
            {"e1": {"name": "string"}, "e2": {"url": "string"}},
        )
        assert said.count("e1:") == 1 and said.count("e2:") == 1
        assert "  name (string)" in said and "  url (string)" in said

    def test_the_same_names_reading_differently_do_not_share(self):
        """The same path is not the same declaration for two entities, which
        is why the readings are per entity in the first place."""
        said = self._said(
            {"e1": ("item",), "e2": ("item",)},
            {"e1": {"item": "points at e2"}, "e2": {"item": "string"}},
        )
        assert "  item (points at e2)" in said
        assert "  item (string)" in said


class TestTheCatalogueIsScopedToTheCall:
    """Scoped to the plan rather than to the call, every batch carried every
    class on the plan and the block was byte-identical across the lot: one
    call paid twelve thousand characters of catalogue to print seventy-nine
    characters of offers for twenty-four entities that are all Thing.
    """

    PLAN = (
        PlannedEntity(key="e1", classes=("Person",), mention="Ada"),
        PlannedEntity(key="e2", classes=("Organization",), mention="Acme"),
    )

    def _system(self, *keys):
        from oold.agent.client import CallLog as _log

        client = MultiStepClient()
        held = agent(client, name="schema-dump-catalog-enforced")
        held.enforcement = held.enforcement.with_catalogue(("Person", "Organization")).with_catalogue_text((
            "- Person\n  a human",
            "- Organization\n  a body",
        ))
        asked = request()
        offered = held.available_properties(asked, self.PLAN)
        held._ask_fillable(asked, _log(), self.PLAN, {key: offered[key] for key in keys})
        return fillable_system(client)

    def test_only_the_class_this_call_asks_about_is_described(self):
        said = self._system("e1")
        assert "a human" in said
        assert "a body" not in said

    def test_the_other_call_gets_the_other_class(self):
        said = self._system("e2")
        assert "a body" in said
        assert "a human" not in said

    def test_a_call_over_both_describes_both(self):
        said = self._system("e1", "e2")
        assert "a human" in said and "a body" in said


class TestAnObjectsLinkComesWithWhatIsChosenInside:
    """A reified relation says nothing without the end it is about. The step
    chose how much and not what of, the fill schema was narrowed to exactly
    that, and the slot that could have carried the pairing was not in the
    grammar at all.
    """

    def _implied(self, answered, offered, ranges=None, classes=("Organization",)):
        """The step answers per class, so the fixtures name one."""
        from oold.agent.extraction import _with_implied_links

        asked = replace(request(), ranges=ranges or {"item": ("Organization",)})
        plan = (PlannedEntity(key="e2", classes=classes, mention="Acme"),)
        held = {key: {"Thing": tuple(names)} for key, names in answered.items()}
        shown = {key: {"Thing": tuple(names)} for key, names in offered.items()}
        return _with_implied_links(held, shown, asked, plan)["e1"]["Thing"]

    def test_the_link_is_added_beside_what_was_chosen(self):
        held = self._implied(
            {"e1": ("supply.requiredQuantity.value",)},
            {"e1": ("supply.item", "supply.requiredQuantity.value")},
        )
        assert "supply.item" in held

    def test_what_was_chosen_is_kept(self):
        held = self._implied(
            {"e1": ("supply.requiredQuantity.value",)},
            {"e1": ("supply.item", "supply.requiredQuantity.value")},
        )
        assert "supply.requiredQuantity.value" in held

    def test_a_link_already_chosen_is_not_repeated(self):
        held = self._implied(
            {"e1": ("supply.item", "supply.requiredQuantity.value")},
            {"e1": ("supply.item", "supply.requiredQuantity.value")},
        )
        assert held.count("supply.item") == 1

    def test_a_link_reaching_nothing_on_this_page_is_not_added(self):
        """What the amount is about cannot be something the plan does not
        hold."""
        held = self._implied(
            {"e1": ("supply.requiredQuantity.value",)},
            {"e1": ("supply.item", "supply.requiredQuantity.value")},
            classes=("Person",),
        )
        assert "supply.item" not in held

    def test_a_link_outside_the_object_is_left_alone(self):
        held = self._implied(
            {"e1": ("supply.requiredQuantity.value",)},
            {"e1": ("supply.item", "supply.requiredQuantity.value", "tool.item")},
        )
        assert "tool.item" not in held

    def test_a_top_level_choice_implies_nothing(self):
        held = self._implied({"e1": ("name",)}, {"e1": ("name", "supply.item")})
        assert held == ("name",)

    def test_every_object_on_the_path_contributes(self):
        """A path chosen three deep was chosen inside two objects."""
        from oold.agent.extraction import _prefixes

        assert _prefixes("supply.requiredQuantity.value") == ("supply", "supply.requiredQuantity")


class TestAPathIsDescribedByThePropertyItNames:
    """The text is keyed by property name and the offer is a dotted path, so
    every path inside an object arrived bare. Of 526 paths offered for one
    entity, 445 said nothing about themselves, and the step chose from the 81
    that did.
    """

    def _said(self, offered, text):
        from oold.agent.prompts import build_property_messages

        asked = replace(request(), property_text=text)
        return build_property_messages(asked, offered, readings={"e1": {}})[0].content

    def test_a_path_takes_the_description_of_its_last_segment(self):
        said = self._said({"e1": ("supply.requiredQuantity",)}, {"requiredQuantity": "How much is needed."})
        assert "supply.requiredQuantity: How much is needed." in said

    def test_a_path_with_its_own_entry_prefers_it(self):
        """A corpus that describes the path itself has said something more
        specific than the property's own gloss."""
        said = self._said(
            {"e1": ("supply.item",)},
            {"item": "An entry in a list.", "supply.item": "What the supply is for."},
        )
        assert "supply.item: What the supply is for." in said
        assert "An entry in a list" not in said

    def test_a_top_level_property_is_unaffected(self):
        said = self._said({"e1": ("name",)}, {"name": "A name."})
        assert "name: A name." in said

    def test_a_path_whose_property_is_undescribed_stays_bare(self):
        said = self._said({"e1": ("supply.position",)}, {"name": "A name."})
        assert "  supply.position\n" in said or said.rstrip().endswith("  supply.position")


class TestAClassIsAskedOnlyForWhatItHas:
    """The union is what the step was offered; it is not what each class
    declares. Merged into every arm, a property chosen against one candidate
    became required on the other: a material offered `Substance` or `Product`
    had `size` chosen and the grammar then demanded `size` of `Substance`,
    which declares no such thing. The same prompt printed the class with no
    properties above and a schema demanding one below.
    """

    def _arms(self, chosen):
        client = MultiStepClient(
            plan=UNION_PLAN,
            fillable={"fillable": {"e1": list(chosen), "e2": ["name"]}},
        )
        agent(client, k=2).run(request())
        held = next(fmt for fmt in reversed(client.formats) if fmt and "jobTitle" in json.dumps(fmt))
        return {
            name: sorted(body.get("properties") or {}) for name, body in ((held.get("$defs") or {}) or {}).items()
        } or {"inline": sorted(_properties_in(held))}

    def test_a_property_the_class_does_not_declare_is_not_on_its_arm(self):
        """`jobTitle` is Person's; `Book` is the other candidate for e1."""
        arms = self._arms(["name", "jobTitle"])
        for name, props in arms.items():
            if name.startswith("Book"):
                assert "jobTitle" not in props, (name, props)

    def test_the_class_that_declares_it_keeps_it(self):
        arms = self._arms(["name", "jobTitle"])
        held = [props for name, props in arms.items() if name.startswith("Person")]
        assert held and all("jobTitle" in props for props in held), arms

    def test_an_inherited_property_survives_on_every_arm(self):
        """`name` is Thing's, so every class below it has one."""
        arms = self._arms(["name", "jobTitle"])
        assert all("name" in props for props in arms.values()), arms


def _properties_in(schema):
    """Every property name anywhere in a schema, for an inlined union."""
    found = set()
    if isinstance(schema, dict):
        found |= set(schema.get("properties") or {})
        for value in schema.values():
            found |= _properties_in(value)
    elif isinstance(schema, list):
        for value in schema:
            found |= _properties_in(value)
    return found


class TestTheWordsAndTheGrammarAgree:
    """The prose names the properties to report and the grammar requires
    them. Taken off the last arm built, the words quoted whichever class was
    processed last: the prose asked for one property while the other branch
    required six, and the one way to obey both was to answer as the narrower
    class, losing what the wider one carried.
    """

    def _sent(self, chosen):
        client = MultiStepClient(
            plan=UNION_PLAN,
            fillable={"fillable": {"e1": list(chosen), "e2": ["name"]}},
        )
        agent(client, k=2).run(request())
        listed = [
            m.content.split("Report only these properties for them:")[1].split("Another call")[0]
            for turns in client.messages
            for m in turns
            if m.role == "system" and "Report only these properties" in m.content
        ]
        return next(one for one in listed if 'e1 ("Ada")' in one)

    def test_a_property_only_one_arm_carries_is_still_asked_for(self):
        listed = self._sent(["name", "jobTitle"])
        assert "jobTitle" in listed, listed

    def test_what_every_arm_carries_is_asked_for_too(self):
        assert "name" in self._sent(["name", "jobTitle"])


class TestTwoEntitiesThatChoseForDifferentClasses:
    """A group shares one pair of branches, so two entities in it share the
    arms. Grouped on the union alone, the arms were built from whichever
    entity came first: one that said "as a Book the document states its name"
    was sent arms requiring `name` on Person and nothing on Book, which is
    the steering the per-class answer exists to remove.
    """

    def _arms(self, first, second):
        client = MultiStepClient(
            plan=[
                {"candidates": ["Person", "Book"], "mention": "Ada"},
                {"candidates": ["Person", "Book"], "mention": "Grace"},
            ],
            fillable={"fillable": {"e1": first, "e2": second}},
            answers=[[{"id": "e1", "type": "Person"}, {"id": "e2", "type": "Book"}]],
        )
        agent(client, k=2, profile="google").run(request())
        fmt = next(f for f in client.formats if f and any(n.startswith("Person") for n in (f.get("$defs") or {})))
        defs = fmt["$defs"]

        def arms(key):
            held = fmt["properties"][key]
            refs = held.get("anyOf") or [held]
            return {
                defs[one["$ref"].rsplit("/", 1)[-1]]["properties"]["type"]["const"]: defs[
                    one["$ref"].rsplit("/", 1)[-1]
                ].get("required")
                for one in refs
            }

        return arms("e1"), arms("e2")

    def test_each_entity_gets_the_arms_it_chose_for(self):
        first, second = self._arms({"Person": ["name"], "Book": []}, {"Person": [], "Book": ["name"]})
        assert "name" in (first.get("Person") or []), first
        assert "name" in (second.get("Book") or []), second

    def test_neither_is_pushed_toward_the_class_it_did_not_choose(self):
        first, second = self._arms({"Person": ["name"], "Book": []}, {"Person": [], "Book": ["name"]})
        assert "name" not in (first.get("Book") or []), first
        assert "name" not in (second.get("Person") or []), second

    def test_the_same_attribution_shares_one_definition(self):
        """The split is not a reason to stop sharing what agrees."""
        client = MultiStepClient(
            plan=[
                {"candidates": ["Person", "Book"], "mention": "Ada"},
                {"candidates": ["Person", "Book"], "mention": "Grace"},
            ],
            fillable={"fillable": {"e1": {"Person": ["name"], "Book": []}, "e2": {"Person": ["name"], "Book": []}}},
            answers=[[{"id": "e1", "type": "Person"}, {"id": "e2", "type": "Person"}]],
        )
        agent(client, k=2, profile="google").run(request())
        fmt = next(f for f in client.formats if f and any(n.startswith("Person") for n in (f.get("$defs") or {})))
        assert len(fmt["$defs"]) == 2, sorted(fmt["$defs"])
