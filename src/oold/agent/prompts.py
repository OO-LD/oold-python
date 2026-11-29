"""Building the prompt an enforcement condition implies.

Every difference between arms has to live here or in the request to the
provider, and nowhere else. If one arm also got a differently worded
instruction, a measured difference between arms would be partly a difference
in wording, the confound this whole design exists to remove.

So the instruction is one text with optional sections. The sections appear
exactly when the condition says they do, and the wording of the parts that
are shared is identical across arms, character for character.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from oold.agent.client import Message
from oold.agent.enforcement import Enforcement, OutputForm

__all__ = [
    "ExtractionRequest",
    "build_messages",
    "build_property_messages",
    "build_selection_messages",
    "property_schema",
    "selection_schema",
]

_TASK = "Read the document and report every entity it describes, with the values stated for each."

_JSON_FORM = "Answer with JSON only. No explanation, no markdown fence, no commentary."

_PROSE_FORM = "Answer in plain prose. State each entity and the values given for it."

_CATALOGUE = "Choose the class of each entity from this list, using one of these exactly:"

_SCHEMA = "Each entity must conform to this schema:"

_SELECT_TASK = (
    "Read the document and say, for every entity it describes, which classes it could be. "
    "An entity is a thing the document describes, not a statement about one. "
    "A document that gives four properties of one thing describes one entity, not four, "
    "so list a thing once however many times the document mentions it, and do not list "
    "a property, a value or a field name as an entity of its own. "
    "Where more than one class fits an entity, choose the one that can be attached to "
    "another entity in the document."
)
"""What to detect.

The second and third sentences were added after measurement: without them the
step returns roughly one entity per property mention. Over 120 two-entity
documents haiku planned 7.6 entities per document and gpt-5-nano 3.9, and a
traced case returned four ``LodgingBusiness`` for the four fields stated about
one hotel and three ``Rating`` for the three stated about one rating.

The last sentence decides between classes that fit, which is a choice the step
makes silently and a later step cannot revisit. A class nothing in the
catalogue points at leaves the entity standing on its own however well it
describes it: on one recipe page the step typed 17 ingredients ``Product``, no
offered property ranges over ``Product``, and all 17 arrived as isolated nodes.
Reading the same page in one call, the model chose ``HowToSupply`` 20 times,
which ``Recipe.supply`` holds.

It is a claim about which class, not about how many relations to assert. The
relations are what the later steps answer and what a graph is scored on, so a
step told to maximise them would be answering the question being asked of it.

It says what an entity is and never how many there are. A count would be the
answer, and the step is being asked to find it.
"""

_SELECT_FORM = (
    "Answer with JSON only. For each entity give the classes it could "
    "belong to, most likely first, and the words that identify it in the document."
)
"""How to answer.

"The words that identify it" rather than the earlier "the words in the document
you read it from", which asked for a span and so invited one entry per span.

No id is asked for. The key an entity is carried under is bookkeeping between
the steps, and nothing in this call refers to one entity from another, so there
is no question here the model needs it to answer. A model that mints one can
reuse a key for two entities or state the same key twice, which silently merges
them.
"""

_SELECT_SHORTLIST = (
    "List at most {k} classes per entity. Fewer is better when you are sure. "
    "A class you leave out cannot be chosen later."
)

_GATE_HINT = "An entity whose class is not in the list will be discarded, so leave out anything you cannot place."

_PROPERTY_TASK = (
    "Read the document and say, for each entity listed below, which of its own "
    "properties the document states a value for. A property is stated when the "
    "value itself appears in the text, in some spelling of it. Answer only "
    "from what the text in front of you says, never from what you know about "
    "the subject. A property the document makes likely, or that the entity "
    "would usually have, or that you could fill from memory, is not stated. "
    "An entity is listed among the targets of its own properties because the "
    "targets are read off the range; it is not one. No property points an "
    "entity at itself."
)
"""The rule the corpus actually applies, said out loud.

Ground truth here is a value whose spelling was found in the document. Six
models asked a looser question answered it six different ways, which is a
prompt that has not said what it wants rather than a disagreement between
models.

Memory is named because agreement showed it at work. Over six models in four
families, a property all six named was still rejected 29 per cent of the
time, and the clearest case is ``award`` on a film whose lead mentions no
award: six models agreeing is evidence about films, not about the document.
A model reading only the page cannot make that mistake.
"""

_PROPERTY_FORM = (
    "Answer with JSON only. Give one list of property names per entity, under that entity's id, "
    "using the names exactly as they are written here."
)

_PROPERTY_FORM_FLAGS = (
    "Answer with JSON only. Under each entity's id give an object with one entry per property "
    "listed for it, true where the document states a value for that property and false where it "
    "does not. Use the names exactly as they are written here and leave none of them out."
)

_PROPERTY_HONESTY = (
    "Both ways of being wrong cost something. A property you leave out will not be asked for again, "
    "so a value that is there is lost. A property you name will be asked for next, and if the "
    "document does not state it the answer has to be invented or left empty. Name the ones you "
    "could point at in the text."
)
"""Both costs, because naming one was the only one stated.

Measured on the Wikidata-schema.org corpus at gpt-5-nano: 21 properties
named that the document does not state against 6 missed, better than three
to one. A step told only that omission is irreversible has been told to
include when unsure, which is what it did.
"""

_PROPERTY_ENTITIES = "The entities, with the properties each one may carry:"
_PROPERTY_CLASSES = "The classes these entities were placed in:"


@dataclass(frozen=True)
class ExtractionRequest:
    """One document to read, and the schema material an arm may be shown."""

    document: str
    schema: dict[str, Any] | None = None
    property_evidence: bool = False
    """Whether the property step must quote the words it read each one from.

    Off, because it costs more than it buys: measured over six models, two
    invented *more* with a quotation required, gpt-oss-120b lost a third of
    its correct answers and claude-sonnet-5 over half. Raising the cost of
    answering is not the same as raising the cost of guessing.

    Kept as a condition because what a model writes there says what it
    thought it was reading, and that is worth being able to ask for."""
    property_text: Mapping[str, str] | None = None
    """What each property name means, for the step that chooses between them.

    Names alone do not say whether the gallery holding a painting is its
    ``contentLocation`` or its ``provider``. Measured over six models at
    n=100, the property step reaches a recall of 0.92 at a precision of 0.55:
    it finds the values and files them under the wrong slot, and no wording
    of the question fixes a vocabulary it was never shown.

    Read by that step alone, because it is the only one asked to tell two
    property names apart."""
    """The target schema. Shown only when the condition says so, and sent to
    the provider only when a decode-time constraint is in force."""
    branches: dict[str, dict[str, Any]] | None = None
    """What each offered class narrows, for a union constraint. Supplied per
    request and not per condition, because it is corpus material like the
    schema beside it, and this package never learns what a corpus is."""
    parents: dict[str, tuple[str, ...]] | None = None
    """Which classes each class inherits from.

    Supplied when the corpus has a hierarchy worth expressing. A union then
    states each property where it is declared instead of repeating every
    inherited one in every branch."""
    ranges: dict[str, tuple[str, ...]] | None = None
    """Which classes each node-valued property may point at.

    Supplied per request beside ``branches`` and ``parents``, and for the same
    reason: it is corpus material, and this package never learns what a corpus
    is. Keyed by property name alone. A reference slot is constrained by the
    classes the plan found on the page, not by the class that declares the
    property, so the declaring class adds nothing a second key could use."""
    instruction: str | None = None
    """Overrides the shared task sentence. For a study this stays unset, so
    every arm reads the same words."""


def build_messages(request: ExtractionRequest, enforcement: Enforcement) -> list[Message]:
    """The messages one arm sends for one document.

    The system message is assembled from sections, the user message is the
    document and nothing else. Keeping the document alone means the two are
    never confused for each other by a model that treats the last turn as the
    instruction.
    """
    sections: list[str] = [request.instruction or _TASK]

    sections.append(_PROSE_FORM if enforcement.output_form is OutputForm.PROSE else _JSON_FORM)

    if enforcement.catalogue and enforcement.catalogue_in_prompt:
        # Rendered entries when the condition supplies them, identifiers
        # otherwise. The identifier stays the answer either way, so a rendered
        # entry has to carry its own.
        entries = enforcement.catalogue_text or tuple(f"- {name}" for name in enforcement.catalogue)
        sections.append(f"{_CATALOGUE}\n" + "\n".join(entries))
        if enforcement.commit_gate:
            sections.append(_GATE_HINT)

    if enforcement.schema_in_prompt and request.schema is not None:
        sections.append(f"{_SCHEMA}\n{json.dumps(request.schema, indent=2)}")

    return [
        Message(role="system", content="\n\n".join(sections)),
        Message(role="user", content=request.document),
    ]


def selection_schema(catalogue: tuple[str, ...], k: int) -> dict[str, Any]:
    """The answer shape the select step asks for.

    ``candidates`` is ordered, most likely first, and capped at ``k``. The cap
    is in the schema and not only in the wording, because a shortlist that can
    grow to the whole catalogue does not narrow the choice and the second step would
    gain nothing.

    ``entities`` carries no ``maxItems``. How many entities a document describes
    is the question this step is asked, and capping it would answer it. The
    over-segmentation the cap would hide is addressed in the wording instead,
    at :data:`_SELECT_TASK`.

    No slot for an id. Each item already holds its own candidates beside its own
    mention, so the two are tied by the object carrying them and the key the
    pipeline files them under is its position in the list. Asking for the key
    instead buys nothing here, where no entity refers to another, and admits an
    answer that reuses one key for two entities or skips one entirely.
    """
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "EntityCandidates",
        "description": "Which classes each entity in the document could be.",
        "type": "object",
        "properties": {
            "entities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "candidates": {
                            "type": "array",
                            "maxItems": k,
                            "items": {"type": "string", "enum": list(catalogue)},
                            "description": "Classes this entity could be, most likely first.",
                        },
                        "mention": {
                            "type": "string",
                            "description": (
                                "The words that identify this entity, not the properties it carries. "
                                "Give the same entity one line however often the document mentions it."
                            ),
                        },
                    },
                    "required": ["candidates", "mention"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["entities"],
        "additionalProperties": False,
    }


def as_per_class(offered: Mapping[str, Any]) -> dict[str, dict[str, Sequence[str]]]:
    """An offer read as a list per class, whatever shape the caller holds.

    The step asks per class, because a property belongs to one and choosing
    it settles which class the entity is. A caller with nothing to say about
    classes gives a bare list and means "these, whatever it turns out to be":
    read as one unnamed class rather than refused, the way the answer side
    reads a bare list as the same list for every class it offered.
    """
    return {key: dict(value) if isinstance(value, Mapping) else {"": list(value)} for key, value in offered.items()}


def property_schema(
    offered: Mapping[str, Mapping[str, Sequence[str]]], evidence: bool = False, flags: bool = False
) -> dict[str, Any]:
    """The answer shape the property step asks for.

    One array per entity, whose items enumerate **that entity's own** property
    names.

    Names alone. Asking for the words that state each property as well does
    not reduce invention and costs recall: measured over six models,
    deepseek-v3.2 and gpt-5-nano invented *more* with a quotation required,
    while gpt-oss-120b lost a third of its correct answers and
    claude-sonnet-5 over half. Raising the cost of answering is not the same
    as raising the cost of guessing. Pooling every entity's properties into one enumeration would let one
    entity be given another's property, which is the thing a per-entity
    enumeration is for, and it is the same argument that makes the fill step
    group by shortlist rather than pool the candidate classes.

    Refuses an entity with no properties. An empty ``enum`` is unsatisfiable
    rather than tight: the strict subsets reject it outright, and one that
    accepted it would leave a required array with no legal member.
    """
    if not offered:
        raise ValueError("the property step needs at least one entity with properties, or there is nothing to ask")
    offered = as_per_class(offered)
    empty = [
        f"{key} as {cls}" for key, per_class in offered.items() for cls, names in per_class.items() if not names
    ] + [key for key, per_class in offered.items() if not per_class]
    if empty:
        raise ValueError(f"no property is available for {', '.join(empty)}, so the enumeration would admit nothing")
    # One enumeration per distinct property set, shared by every entity that
    # has it. Entities of one class are offered the same names, so writing the
    # enumeration per key repeats it as many times as the plan found that
    # class: nineteen entities over four classes compiled to a grammar
    # Anthropic refused as too complex, where four shared ones compile.
    shapes: dict[tuple[str, ...], str] = {}
    defs: dict[str, Any] = {}
    for per_class in offered.values():
        for names in per_class.values():
            shape = tuple(names)
            if shape in shapes:
                continue
            identifier = f"properties{len(shapes) + 1}"
            shapes[shape] = identifier
            defs[identifier] = _property_set(list(shape), evidence, flags)

    def _per_entity(per_class: Mapping[str, Sequence[str]]) -> dict[str, Any]:
        """One entity's answer: a list per class it could be.

        Not one list over the shortlist pooled. A property one candidate
        declares, chosen against an entity answered as the other, committed
        the extract call to a class nothing had asked for.
        """
        if list(per_class) == [""]:
            # One unnamed class: the caller said nothing about classes, so
            # the answer is the list it would have given before.
            return {"$ref": f"#/$defs/{shapes[tuple(per_class[''])]}"}
        return {
            "type": "object",
            "properties": {cls: {"$ref": f"#/$defs/{shapes[tuple(names)]}"} for cls, names in per_class.items()},
            "required": list(per_class),
            "additionalProperties": False,
        }

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "FillableProperties",
        "description": "Which properties of each entity the document gives a value for.",
        "type": "object",
        "$defs": defs,
        "properties": {
            "fillable": {
                "type": "object",
                "properties": {key: _per_entity(per_class) for key, per_class in offered.items()},
                "required": list(offered),
                "additionalProperties": False,
            }
        },
        "required": ["fillable"],
        "additionalProperties": False,
    }


def _property_set(names: list[str], evidence: bool, flags: bool) -> dict[str, Any]:
    """One entity's answer: the names it states, or a flag for every name.

    The flag form carries no enumeration. A provider compiles an enumeration
    of a hundred and thirty-three strings into an automaton it refuses as too
    complex however short the array is bounded, where the same question asked
    as a fixed object of booleans compiles at once.

    It costs the output instead: every property is written whether or not the
    document states it, which is roughly twenty times the answer. What it
    buys beyond compiling is a decision per property rather than a recall
    task, and one token per property whose probability a caller reading
    logprobs can take as the model's confidence without asking for it.
    """
    if not flags:
        return {
            "type": "array",
            "maxItems": len(names),
            "items": _property_item(names, evidence),
            "description": "The properties this entity states a value for.",
        }
    return {
        "type": "object",
        "properties": {
            name: {"type": "boolean", "description": f"Whether the document states a value for {name}."}
            for name in names
        },
        "required": list(names),
        "additionalProperties": False,
        "description": "For each property, whether the document states a value for it.",
    }


def _property_item(names: list[str], evidence: bool) -> dict[str, Any]:
    """One answered property, with or without the words that state it."""
    if not evidence:
        return {"type": "string", "enum": names}
    return {
        "type": "object",
        "properties": {
            "property": {"type": "string", "enum": names},
            "stated": {"type": "string", "description": "The words in the document that state it."},
        },
        "required": ["property", "stated"],
        "additionalProperties": False,
    }


_BARE_OFFER = "OOLD_BARE_OFFER"


def _bare() -> bool:
    """Whether the offer carries only names and readings, the catalogue being
    the place a property is defined.

    A measurement switch: the offer is 80 per cent of the fillable message and
    most of it is description the entry above already carries.

    Read per call and not at import. A switch read once at import is set by
    whichever process imported the module first, so a run that exports it and
    a test that monkeypatches it both see the value they did not set.
    """
    return bool(os.environ.get(_BARE_OFFER))


_BUDGET = 320
"""How much of a description an offer line may carry.

A budget and not a sentence count. Cut at the first sentence, a vocabulary
that states its own meaning first and a profile's refinement second loses the
refinement, which is the half that tells one property from another: `supply`
arrived as "A sub-property of instrument." Cut at nothing, schema.org's entry
for `value` spends four hundred characters on Unicode digits, once per path,
on hundreds of paths.
"""


def _described_as(path: str, described: Mapping[str, str]) -> str | None:
    """What a dotted path says about itself, read from the nearest statement.

    The text is keyed by property and the offer is a path, so a reading has to
    be looked up along the path rather than at one end of it. Four places, in
    this order: the whole path, then each object it was reached through from
    the innermost outward, by path and then by name, then the leaf's own name.

    The order is what makes a profile's refinement reach the model at all.
    `weight.value` and `supply.requiredQuantity.value` are both "The numeric
    value of the quantity" under the leaf's own entry, which is the vocabulary
    describing a number; the sentence that tells one from the other, that a
    weight is what the thing itself weighs and a required quantity is how much
    of it something else needs, is written against the object and not against
    its leaves. Looked up leaf first, the two paths carrying the whole point
    of a graph read identically, and the one profile refinement that did
    arrive was `supply.item`, because `item` happens to be a leaf.
    """
    if path in described:
        return described[path]
    parts = path.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:cut])
        if prefix in described:
            return described[prefix]
        if parts[cut - 1] in described:
            return described[parts[cut - 1]]
    return described.get(parts[-1])


def _gloss(text: str | None) -> str:
    """What a property is, from whatever the corpus holds, within the budget."""
    if not text:
        return ""
    flat = text.replace("\\n", " ").replace("\n", " ")
    held = " ".join(re.sub(r"\[\[([^\]]+)\]\]", lambda found: found.group(1), flat).split())
    kept: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s", held):
        if kept and sum(len(one) + 1 for one in kept) + len(sentence) > _BUDGET:
            break
        kept.append(sentence)
    return " ".join(kept)


def build_property_messages(
    request: ExtractionRequest,
    offered: Mapping[str, Mapping[str, Sequence[str]]],
    named: Mapping[str, str] | None = None,
    readings: Mapping[str, Mapping[str, str]] | None = None,
    enforcement: Enforcement | None = None,
    flags: bool = False,
) -> list[Message]:
    """The messages the property step sends.

    The document is the user message, as it is for every other step. The
    properties are listed in the system message as well as enumerated in the
    answer shape, because an arm that shows no schema still has to say what the
    names are before it can ask which of them the document fills.

    ``readings`` says, per planned entity, of each path it is offered what
    that path reaches, holds or takes. A name on its own is not comparable with one that says
    what it reaches: offered beside `material (points at e8 ... e28)`, a bare
    `supply.item` advertised nothing while admitting the same twenty-one
    ingredients, and the step took the one that read fuller. Neither inside nor
    further along a path is a lesser place for a property to be, so every
    offered path carries a reading and none is offered as a bare name.

    What a link admits is the plan filtered by its range, which is what decides
    whether a property can hold the entities at all. A recipe page with its
    ingredients planned as `HowToSupply` had `recipeIngredient` chosen over
    `supply.item`, and `recipeIngredient` ranges over `ItemList`, so the fill
    step pinned it to the sections and every ingredient came out isolated.
    """
    offered = as_per_class(offered)
    described = request.property_text or {}
    reads = readings or {}

    def _line(name: str, under: Mapping[str, str]) -> str:
        # The catalogue states every property; whether the offer restates it
        # is a question with an answer, so it is a switch and not a choice.
        gloss = "" if _bare() else _gloss(_described_as(name, described))
        text = f"  {name}: {gloss}" if gloss else f"  {name}"
        return f"{text} ({under[name]})" if name in under else text

    if described or reads:
        # One line per property, because a comment does not fit beside a name
        # and the step is choosing between them rather than scanning a list.
        # Entities offering the same paths with the same readings share one
        # block. Written out per entity, twenty-one ingredients were sent the
        # same two hundred lines twenty-one times, 211 KB of a 229 KB request,
        # to collect twenty-one answers of one word.
        blocks: dict[tuple[object, ...], list[tuple[str, str]]] = {}
        for key, per_class in offered.items():
            under = reads.get(key) or {}
            for cls, names in per_class.items():
                shape = (tuple(names), tuple(under.get(name, "") for name in names))
                blocks.setdefault(shape, []).append((key, cls))
        lines: list[str] = []
        for (names, _), held in blocks.items():
            lines += [
                f"{(named or {}).get(key) or key}, as {cls}:" if cls else f"{(named or {}).get(key) or key}:"
                for key, cls in held
            ]
            lines += [_line(name, reads.get(held[0][0]) or {}) for name in names]
        listed = "\n".join(lines)
    else:
        listed = "\n".join(
            f"{(named or {}).get(key) or key}{f', as {cls}' if cls else ''}: {', '.join(names)}"
            for key, held in offered.items()
            for cls, names in held.items()
        )
    # The form is said in words as well as declared in the schema, because a
    # condition that sends no schema leaves the words the only place it is
    # stated: asked for flags with the grammar off, the step was sent a
    # request byte-identical to the one asking for names.
    sections = [_PROPERTY_TASK, _PROPERTY_FORM_FLAGS if flags else _PROPERTY_FORM, _PROPERTY_HONESTY]
    if enforcement is not None and enforcement.catalogue and enforcement.catalogue_in_prompt:
        # The classes the plan settled on, described. The step is asked which
        # of a class's properties the document fills, and the name alone is
        # not the question: `contentLocation` and `provider` both read like
        # the gallery holding a painting, and the entry is where they are
        # told apart.
        entries = enforcement.catalogue_text or tuple(f"- {name}" for name in enforcement.catalogue)
        sections.append(f"{_PROPERTY_CLASSES}\n" + "\n".join(entries))
    sections.append(f"{_PROPERTY_ENTITIES}\n{listed}")
    return [
        Message(role="system", content="\n\n".join(sections)),
        Message(role="user", content=request.document),
    ]


def build_selection_messages(request: ExtractionRequest, enforcement: Enforcement, k: int) -> list[Message]:
    """The messages the select step sends.

    The catalogue section and the user message are identical to the ones the
    single-shot path sends, so the two orchestrations differ in what is asked
    and not in what is shown. Only the task sentence and the answer form
    change, because the question genuinely changed.
    """
    sections: list[str] = [_SELECT_TASK, _SELECT_FORM, _SELECT_SHORTLIST.format(k=k)]

    if enforcement.catalogue and enforcement.catalogue_in_prompt:
        entries = enforcement.catalogue_text or tuple(f"- {name}" for name in enforcement.catalogue)
        listed = "\n".join(entries)
        sections.append(f"{_CATALOGUE}\n{listed}")

    return [
        Message(role="system", content="\n\n".join(sections)),
        Message(role="user", content=request.document),
    ]
