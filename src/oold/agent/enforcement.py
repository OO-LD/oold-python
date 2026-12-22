"""Where structure is enforced, as data instead of as separate code paths.

Orchestration and enforcement are independent. The agent that walks a document
recursively and the agent that runs a five-step pipeline can both be given a
schema in the prompt, a decode-time constraint, a commit-time gate, all three,
or none. Entangling the two makes a comparison of typed against untyped
extraction impossible to interpret, because every measured difference has two
candidate causes.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from enum import Enum
from typing import Literal

__all__ = [
    "ARMS",
    "DecodeConstraint",
    "Enforcement",
    "Orchestration",
    "OutputForm",
    "arm",
]


class Orchestration(str, Enum):
    """How the work is broken up, held constant while enforcement varies."""

    SINGLE_SHOT = "single_shot"
    """One call. The right shape when a document yields a flat list of
    instances, and the baseline the others have to beat."""

    RECURSIVE = "recursive"
    """Depth first. Resolve each entity, recursing into its linked entities."""

    SEGMENTED = "segmented"
    """Plan the whole document in one call, then fill the plan.

    The plan gives every entity an id, a class shortlist and the words it was
    read from, and the fill step is told those ids. That is what makes an edge
    expressible: a link can name a target only once both ends have a name both
    steps agree on. Select-then-fill shares the two calls and stops short of
    this, because its unit of work is one entity's shortlist and an edge
    belongs to no single entity."""

    MULTI_STEP = "multi_step"
    """Detect, choose properties per entity, extract, link.

    Segmented with a property step in the middle. The plan closes the class
    slot, the property step closes which slots exist at all, and the extract
    step fills what is left against ids both steps agree on.

    Four steps and not the predecessor's five. Its construct step sent the
    hints and the schema and no document, so it asked a model to reformat
    values it had already produced against a schema it had already matched,
    which is the failure :meth:`~oold.agent.extraction.ExtractionAgent._validate_and_repair`
    already covers with the validator's own reasons. Its deduplication step is
    a question about identity across documents, measured against its own
    corpus, and an identity judge inside an orchestration cannot be scored
    apart from the extraction it sits in."""

    SELECT_THEN_FILL = "select_then_fill"
    """Shortlist the class, then fill the schema that shortlist implies.

    The general answer to a corpus whose subclasses add properties. A flat
    schema there is the union of every property any class might carry, which
    admits an answer no class allows. Selecting first makes the second call
    carry only what the chosen classes actually define."""


class DecodeConstraint(str, Enum):
    """What the model is prevented from emitting in the first place."""

    NONE = "none"
    """Free generation. Conformance is whatever the model volunteers."""

    JSON_SCHEMA = "json_schema"
    """Structured output against the schema, without a class enumeration."""

    JSON_SCHEMA_ENUM = "json_schema+enum"
    """Structured output with the class slot pinned to the catalogue.

    Every slot is pinned independently, so nothing stops a model choosing a
    class and a unit that cannot occur together."""

    JSON_SCHEMA_UNION = "json_schema+union"
    """Structured output over a discriminated union of the offered classes.

    One branch per class, so choosing the class chooses what the other slots
    may hold. The difference from the enum form is the pairing, which is the
    thing the enum form cannot express."""


class OutputForm(str, Enum):
    """The shape the model is asked to answer in."""

    PROSE = "prose"
    JSON = "json"


_HEADERS = frozenset({"extends", "reached by"})
"""Lines at the property indent that say what the class is, not what it has."""

_PROPERTY_LINE = re.compile(r"^ {2}([A-Za-z_][A-Za-z0-9_]*)(?: \(|: )")
"""A property line in a rendered entry, glossed or bare.

Written for the bare form alone, a line carrying its description went
unmatched, and an unmatched line at this indent ends the block being dropped,
so the property was kept. The entry then advertised properties the call's
grammar no longer had, which is the disagreement this narrowing exists to
prevent.
"""


def _entry_limited_to(entry: str, keep: set[str]) -> str:
    """One catalogue entry with the property lines outside ``keep`` removed.

    A dropped property takes its own block with it. An entry writes what a
    nested object carries as deeper-indented lines under the property holding
    it, and leaving those behind describes an object the call can no longer
    write anywhere.
    """
    lines: list[str] = []
    dropping = False
    for line in entry.splitlines():
        found = _PROPERTY_LINE.match(line)
        if found is not None and found.group(1) not in _HEADERS:
            dropping = found.group(1) not in keep
        elif not line.startswith("   ") and (found is None or found.group(1) in _HEADERS):
            dropping = False
        if not dropping:
            lines.append(line)
    return "\n".join(lines)


@dataclass(frozen=True)
class Enforcement:
    """One point in the enforcement space.

    Every field is a separate question a reviewer can ask, and every field is
    set independently, so a result can be attributed to one of them.
    """

    schema_in_prompt: bool
    """Whether the target schema is shown to the model at all."""

    catalogue: tuple[str, ...] | None
    """Class paths offered for selection. ``None`` offers no catalogue, which
    is a different condition from offering an empty one. The length is the
    variable a catalogue-weight sweep moves."""

    decode_constraint: DecodeConstraint
    commit_gate: bool
    """Whether a produced class path is checked against the catalogue after
    generation, and the instance dropped when it cannot be resolved."""

    grounding: bool
    """Whether the schema keeps its ``@context`` and IRIs, or is flattened to
    a structured-output subset that carries the semantics in ``title`` and
    ``description`` instead."""

    output_form: OutputForm = OutputForm.JSON

    decode_strict: bool = False
    """Whether the decode constraint is a grammar or a hint.

    This is the difference between a schema the provider enforces and a schema
    it is merely shown, and until it existed the benchmark could not tell them
    apart. ``with_structured_output`` defaults to ``strict=False``, which sends
    the schema in the request body and applies no grammar, so every arm named
    for a decode-time constraint was measuring **schema in the prompt against
    schema in the request body**, both of them presentation.

    It was not silent. Over 24,763 recorded cells, 589 answered with a value
    outside an enum the arm had pinned, which a grammar makes impossible. The
    leak is register-dependent: on generated quantity documents the enum
    escaped 0.0 to 0.6 per cent of the time, and on Wikipedia sentences 13.1
    per cent, so the arms behaved almost exactly like enforcement where the
    vocabulary was easy and noticeably less like it where it was not.

    A field rather than a change to the arms it qualifies, so a result
    measured without a grammar keeps its own name and stays interpretable.
    The rungs carrying it are suffixed ``-strict``.

    The cost is output volume, and it is the reason an orchestration exists.
    :func:`~oold.agent.provider.prepare` makes every property required under a
    strict subset, so a grammar forces a value for all of them: measured on one
    schema.org document at gpt-5-nano, the whole catalogue emits **333 keys per
    entity of which 25 are not null**, 5,456 output tokens, where the same
    document through a narrowed fill schema emits 5 keys and 2,948. Schema
    breadth stops predicting output volume and becomes it.
    """

    validate_output: bool = False
    """Whether the answer is validated against the schema the arm declared.

    Separate from :attr:`commit_gate`, which only checks a class name against a
    list. Calling that validation would be the predecessor's construct failure
    one level in: a string filter reported as a conformance check. Turning this
    on is what makes a commit-time arm a commit-time arm."""

    repair_attempts: int = 0
    """How many times an invalid answer may be sent back with its errors.

    Zero validates and reports, which measures conformance. Above zero also
    repairs, which measures conformance after help, and those are different
    claims, so the number is part of the condition."""

    catalogue_in_prompt: bool = True
    """Whether the prompt names the classes at all.

    :attr:`catalogue` does two jobs: it is the answer space the decode-time
    enum and the commit gate are built from, and it is what the prompt prints.
    Dropping it to withhold the list also empties the grammar, so a condition
    that wanted an enforced answer space and a silent prompt could not be
    expressed.

    Off is that condition. The grammar still admits one branch per class with
    that class's units, so nothing invalid can be produced; the prompt names
    none of them. It asks whether a model needs to be told what it is choosing
    among when it could not produce anything else.
    """

    catalogue_text: tuple[str, ...] | None = None
    """What the catalogue looks like in the prompt, one rendered entry per
    class.

    Kept apart from :attr:`catalogue`, which stays a list of bare identifiers
    because that is what the decode-time enum and the commit gate need. A
    catalogue shown as identifiers alone asks a model to choose between names
    it has been told nothing about, which measures whether the names happen to
    be self-describing. Falls back to the identifiers when unset."""

    unit_catalogue: tuple[str, ...] | None = None
    """Units offered for selection, when the corpus closes that slot too.

    A quantity corpus enumerates the units each kind admits, so leaving the
    unit a free string constrains half of what the schema actually says. Kept
    separate from ``catalogue`` because the two are closed by different facts
    and a study may want to close one without the other."""

    def __post_init__(self) -> None:
        if self.grounding and not self.schema_in_prompt:
            raise ValueError("grounding needs a schema to ground, so set schema_in_prompt when grounding is on")
        if self.output_form is OutputForm.PROSE:
            if self.decode_constraint is not DecodeConstraint.NONE:
                raise ValueError("prose output cannot carry a decode-time constraint")
            if self.commit_gate:
                raise ValueError("prose output has no class path to gate")

    @property
    def catalogue_size(self) -> int:
        """How many classes were offered. Zero when none were."""
        return 0 if self.catalogue is None else len(self.catalogue)

    def with_catalogue(self, paths: tuple[str, ...] | None) -> Enforcement:
        """The same condition over a different catalogue.

        This is the one knob a catalogue-weight sweep moves, so it gets a
        method instead of being reconstructed by hand at each size.

        The rendered entries are narrowed with it. ``catalogue_text[i]``
        describes ``catalogue[i]``, which is the pairing
        :meth:`with_catalogue_text` refuses to let drift, and a narrowing that
        moved one without the other would describe a class as another or
        describe classes the enum no longer admits. An extract call for one
        group was sent all 63 entries beside an enum of three, six times over
        a single document.
        """
        if paths is None or self.catalogue is None or self.catalogue_text is None:
            return replace(self, catalogue=paths)
        described = dict(zip(self.catalogue, self.catalogue_text, strict=False))
        kept = tuple(described[path] for path in paths if path in described)
        return replace(self, catalogue=paths, catalogue_text=kept or None)

    def with_properties(self, names: Collection[str]) -> Enforcement:
        """The rendered entries narrowed to the properties a call may fill.

        The fill call's grammar carries what the property step chose and
        nothing else. An entry still listing the rest describes the class the
        model is not being asked about: a recipe extract was shown
        ``cookingMethod``, ``cookTime``, ``recipeCategory`` and
        ``recipeCuisine``, none of them in its grammar, and not shown
        ``name``, ``author`` or ``hasPart``, all three of which were. The
        entry and the schema disagreed in both directions at once.

        A property line is a name at the entry's own indent followed by a
        parenthesised reading. Anything indented further belongs to the
        property above it, which is how an entry writes what a nested object
        carries, and goes or stays with it. Everything else, the heading, the
        description, what the class extends, stays: those say what the class
        is, not what this call may write.
        """
        if self.catalogue_text is None:
            return self
        keep = set(names)
        return replace(
            self,
            catalogue_text=tuple(_entry_limited_to(entry, keep) for entry in self.catalogue_text),
        )

    def with_units(self, units: tuple[str, ...] | None) -> Enforcement:
        """The same condition over a different unit enumeration."""
        return replace(self, unit_catalogue=units)

    def with_catalogue_text(self, entries: tuple[str, ...] | None) -> Enforcement:
        """The same condition with the catalogue rendered for the prompt."""
        if entries is not None and self.catalogue is not None and len(entries) != len(self.catalogue):
            raise ValueError(
                f"catalogue_text has {len(entries)} entries but the catalogue has "
                f"{len(self.catalogue)}, so one class would be described as another"
            )
        return replace(self, catalogue_text=entries)

    def describe(self) -> dict[str, object]:
        """The condition, for the result record.

        Catalogue contents are not included, because they are large and belong
        in a hash alongside the record. The size is here because it is the
        variable a sweep moves.
        """
        return {
            "schema_in_prompt": self.schema_in_prompt,
            "catalogue_size": self.catalogue_size,
            "unit_catalogue_size": (len(self.unit_catalogue) if self.unit_catalogue else 0),
            "catalogue_described": self.catalogue_text is not None,
            "catalogue_offered": self.catalogue is not None,
            "decode_constraint": self.decode_constraint.value,
            "decode_strict": self.decode_strict,
            "commit_gate": self.commit_gate,
            "validate_output": self.validate_output,
            "repair_attempts": self.repair_attempts,
            "grounding": self.grounding,
            "output_form": self.output_form.value,
        }


ArmName = Literal[
    "no-catalog-not-enforced-prose",
    "no-catalog-not-enforced",
    "schema-dump-catalog-not-enforced-gated",
    "schema-dump-catalog-flat-enforced",
    "schema-dump-catalog-flat-enforced-strict",
    "schema-dump-catalog-flat-enforced-grounded",
    "catalog-flat-enforced",
    "schema-dump-catalog-enforced",
    "schema-dump-catalog-enforced-strict",
]

ARMS: dict[str, Enforcement] = {
    "no-catalog-not-enforced-prose": Enforcement(
        schema_in_prompt=False,
        catalogue=None,
        decode_constraint=DecodeConstraint.NONE,
        commit_gate=False,
        grounding=False,
        output_form=OutputForm.PROSE,
    ),
    "no-catalog-not-enforced": Enforcement(
        schema_in_prompt=False,
        catalogue=None,
        decode_constraint=DecodeConstraint.NONE,
        commit_gate=False,
        grounding=False,
        output_form=OutputForm.JSON,
    ),
    "schema-dump-catalog-not-enforced-gated": Enforcement(
        schema_in_prompt=True,
        catalogue=(),
        decode_constraint=DecodeConstraint.NONE,
        commit_gate=True,
        validate_output=True,
        grounding=False,
    ),
    "schema-dump-catalog-flat-enforced": Enforcement(
        schema_in_prompt=True,
        catalogue=(),
        decode_constraint=DecodeConstraint.JSON_SCHEMA_ENUM,
        commit_gate=True,
        validate_output=True,
        grounding=False,
    ),
    "schema-dump-catalog-flat-enforced-strict": Enforcement(
        schema_in_prompt=True,
        catalogue=(),
        decode_constraint=DecodeConstraint.JSON_SCHEMA_ENUM,
        decode_strict=True,
        commit_gate=True,
        validate_output=True,
        grounding=False,
    ),
    "schema-dump-catalog-enforced-strict": Enforcement(
        schema_in_prompt=True,
        catalogue=(),
        decode_constraint=DecodeConstraint.JSON_SCHEMA_UNION,
        decode_strict=True,
        commit_gate=True,
        validate_output=True,
        grounding=False,
    ),
    "catalog-flat-enforced": Enforcement(
        schema_in_prompt=False,
        catalogue=(),
        decode_constraint=DecodeConstraint.JSON_SCHEMA_ENUM,
        commit_gate=True,
        validate_output=True,
        grounding=False,
    ),
    "schema-dump-catalog-enforced": Enforcement(
        schema_in_prompt=True,
        catalogue=(),
        decode_constraint=DecodeConstraint.JSON_SCHEMA_UNION,
        commit_gate=True,
        validate_output=True,
        grounding=False,
    ),
    "schema-dump-catalog-flat-enforced-grounded": Enforcement(
        schema_in_prompt=True,
        catalogue=(),
        decode_constraint=DecodeConstraint.JSON_SCHEMA_ENUM,
        commit_gate=True,
        validate_output=True,
        grounding=True,
    ),
}
"""The enforcement ladder, with an empty catalogue that a run fills in.

A name is composed of what varies, so a table can be read without a legend::

    <what the prompt carries>-<what the decoder accepts>[-qualifiers]

The first half is ``no-catalog``, ``catalog`` or ``schema-dump-catalog``: the
document alone, the document and the class list, or both plus the schema
printed out. ``catalog`` says only that the catalogue is in the prompt; how
much it says about each class is a property of the run and not of the arm, so
a report refines ``catalog`` to ``schema-prose-catalog`` or
``schema-prose-full-catalog`` from the condition that produced the cell.

The second half is ``not-enforced``, ``flat-enforced`` or ``enforced``.
``flat-enforced`` pins each slot against its own enumeration, so a class and a
unit that cannot occur together are still both producible. ``enforced`` is an
``anyOf`` over one branch per class, where choosing the class chooses what the
other slots may hold.

The qualifiers name the one further thing that arm fixes: ``-prose`` asks for
free text rather than JSON, ``-gated`` validates the answer and repairs it
without constraining generation, ``-strict`` sends the schema as a grammar
rather than as a request-body field, ``-grounded`` requires each value to be
traceable to the document.

Two unenforced arms rather than one. ``no-catalog-not-enforced`` is the
headline comparison, because its output reduces to triples by the same path as
every other arm and needs no judge. ``no-catalog-not-enforced-prose`` is
reported beside it with the parse loss of its extractor stated, so the
objection that JSON is already a form of structure has an answer in the
results and not in the discussion.
"""


def arm(name: str, catalogue: tuple[str, ...] | None = None) -> Enforcement:
    """One rung of the ladder, over a given catalogue."""
    if name not in ARMS:
        raise KeyError(f"unknown arm {name!r}, expected one of {sorted(ARMS)}")
    base = ARMS[name]
    if catalogue is None:
        return base
    if base.catalogue is None:
        raise ValueError(f"arm {name} offers no catalogue")
    return base.with_catalogue(catalogue)
