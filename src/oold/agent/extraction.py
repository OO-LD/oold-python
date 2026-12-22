"""Running one extraction under one enforcement condition.

The agent is one skeleton with the enforcement supplied as data. Orchestration
is a separate axis, so a study can hold one fixed while varying the other,
the property the predecessor lacked: eight of ten differences between
its two arms were orchestration, so nothing it measured could be attributed to
typing.

What the agent returns is the model's answer and a record of how it was
obtained. Turning that answer into something scoreable belongs to whatever is
doing the scoring, so this package never learns what a benchmark is.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any

from oold.agent.client import CallLog, ChatClient, TokenUsage, prompt_hash
from oold.agent.enforcement import (
    DecodeConstraint,
    Enforcement,
    Orchestration,
    OutputForm,
)
from oold.agent.prompts import (
    ExtractionRequest,
    build_messages,
    build_property_messages,
    build_selection_messages,
    property_schema,
    selection_schema,
)
from oold.agent.provider import Degradation, ProviderProfile, prepare, schema_hash
from oold.agent.union import hierarchy_union, union_schema

__all__ = ["Edge", "ExtractionAgent", "ExtractionResult", "PlannedEntity", "parse_json_answer"]

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.MULTILINE)

_Group = tuple[
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[tuple[str, tuple[str, ...]], ...],
]
"""What makes two entities answerable by one call.

The shortlist, what the call fills, what an absorbed entity brings, what was
chosen inside an embedded object, and which class each property was chosen
for. The last is there because a call sends one grammar: two entities that
chose the same properties for different classes need different branches.
"""
"""What makes one extract call: a shortlist, the properties the step chose,
the ones an absorbed entity brings, and what it chose inside each embedded
object. Entities sharing a call share the schema it is sent, so two that
differ in any of the four cannot share one."""


def parse_json_answer(text: str) -> Any | None:
    """Read JSON out of an answer, tolerating a markdown fence.

    Models wrap JSON in a fence even when told not to, and refusing those
    would measure instruction-following dressed up as a parse rate. Anything
    beyond stripping a fence is left alone, because repairing malformed JSON
    would hide a real failure of the decode-time constraint.
    """
    if not text or not text.strip():
        return None
    candidate = _FENCE.sub("", text).strip()
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


@dataclass(frozen=True)
class PlannedEntity:
    """One entity the plan step found, as the fill step is told about it."""

    key: str
    """The id both steps use for this entity.

    Assigned by the plan step from the position of the entity in its answer,
    and offered back to the model in the fill step, where it is the name an
    edge points at. Whether two mentions are one entity is put to the model as
    the plan's own question, by asking it for one line per entity, rather than
    through a key it mints and may reuse."""
    classes: tuple[str, ...]
    """The shortlist, most likely first. Empty when the plan placed the entity
    in no class, which leaves it out of the fill step."""
    mention: str = ""
    """The words the plan read it from, used to name it in the fill prompt."""


@dataclass(frozen=True)
class Edge:
    """One link an answer asserted, by the ids the plan handed out."""

    source: str
    prop: str
    target: str

    def describe(self) -> dict[str, str]:
        return {"source": self.source, "prop": self.prop, "target": self.target}


@dataclass
class ExtractionResult:
    """One answer, and everything needed to say how it was produced."""

    text: str
    payload: Any | None
    calls: CallLog
    degradation: Degradation | None = None
    schema_sha256: str | None = None
    selected: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """The shortlist the select step produced, per entity.

    Recorded so a two-step failure can be attributed to a step. Without it,
    the true class never being offered and the fill step choosing wrongly from
    a shortlist that contained it look like the same failure."""
    mentions: dict[str, str] = field(default_factory=dict)
    """The words the plan step read each entity from, per entity.

    The same answer :meth:`ExtractionAgent.identify` returns, kept on the
    result so an orchestration run whole reports it too. It is the only record
    of what the document called an entity: a later step may decline to fill
    the property that would carry the name, and "Jane works at ExampleCorp"
    states an employment relation without stating that Jane's name is Jane, so
    both ``claude-haiku-4-5`` and ``gpt-5-nano`` choose ``worksFor`` and
    ``employee`` over ``name``. A caller that wants to show the entity to a
    reader has this and the local key, and only this one designates anything.

    Empty for an orchestration with no plan step, which has nowhere to read a
    mention from, rather than filled with a guess."""
    prompt_sha256: str | None = None
    """Hash of the turns actually sent, folding included. Hashing the document
    instead would say two models got the same prompt when one of them had the
    system message folded into its user turn."""
    dropped: list[str] = field(default_factory=list)
    """Classes the commit-time gate removed, so the gate's effect is visible
    instead of being folded into a lower score."""
    invalid: list[str] = field(default_factory=list)
    """Why the answer still fails the schema, after any repair. Empty when it
    conforms and when the condition did not ask."""
    repairs: int = 0
    """How many times the answer was sent back with its errors."""
    links: list[Edge] = field(default_factory=list)
    """Every edge the answer asserted between planned entities. Empty for an
    orchestration that hands out no ids, where a link has nothing to name."""
    dangling: list[Edge] = field(default_factory=list)
    """The links whose target was never emitted.

    A subset of :attr:`links` and not a removal. The edge stays in the payload,
    because an answer pointing at an entity it failed to report is a different
    failure from an answer reporting no edge, and dropping it would make the
    two the same number."""
    unpinned: list[str] = field(default_factory=list)
    """Reference properties left open because no planned entity fits their
    range. Those slots ran unconstrained, and the record says which."""
    properties_invented: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """Per entity, the property names the step answered that it was not
    offered.

    Always zero while a grammar binds the enumeration, which is the point: it
    is what the enumeration was buying, and it can only be counted by asking
    the same question without one."""
    classes_misfiled: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """The classes the property step keyed its answer by that were not offered.

    A property outside the offer is dropped and counted in
    :attr:`properties_invented`; a class outside it costs the entity its whole
    answer, because nothing under an unoffered key is read. Recorded so the
    two failures are told apart rather than both reading as an entity that
    said nothing."""
    properties_chosen: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """The properties the property step kept, per entity.

    Recorded for the reason :attr:`selected` is. An orchestration that closes
    the property slot can fail by never offering the property the document
    states, or by offering it and the extract step leaving it empty, and
    without this the two are the same missing value."""
    named: list[str] = field(default_factory=list)
    """The entities whose name slot the plan's mention kept, the step having
    left it out.

    Closing the property slot is a declared enforcement axis, so a slot that
    survives it against the step's answer is recorded rather than silent, the
    way :attr:`unpinned` records a slot the pin could not reach. It is the
    complement of :attr:`properties_chosen`: a name in one was the step's
    answer, a key in this one was the plan's."""
    absorbed: dict[str, str] = field(default_factory=dict)
    """The entities an embedding folded into another, and which one holds each.

    Planned and then written inside something else, which is a different thing
    from never having been planned and has to be readable as such: the id is in
    :attr:`selected` and in :attr:`mentions` and nothing at the top level
    answers under it. Recorded for the reason :attr:`named` and
    :attr:`unpinned` are, that a rule which moves a slot or an entity against
    a step's own answer says so rather than acting silently."""

    @property
    def parsed(self) -> bool:
        return self.payload is not None

    def describe(self) -> dict[str, Any]:
        return {
            "parsed": self.parsed,
            "schema_sha256": self.schema_sha256,
            "prompt_sha256": self.prompt_sha256,
            "selected": {k: list(v) for k, v in self.selected.items()},
            "mentions": dict(self.mentions),
            "properties_chosen": {k: list(v) for k, v in self.properties_chosen.items()},
            "classes_misfiled": {k: list(v) for k, v in self.classes_misfiled.items()},
            "named": list(self.named),
            "absorbed": dict(self.absorbed),
            "dropped": list(self.dropped),
            "invalid": list(self.invalid),
            "repairs": self.repairs,
            "links": [edge.describe() for edge in self.links],
            "dangling": [edge.describe() for edge in self.dangling],
            "unpinned": list(self.unpinned),
            "degradation": self.degradation.describe() if self.degradation else None,
            "calls": self.calls.describe(),
        }


class ExtractionAgent:
    """Turn a document into a model's answer under one condition."""

    def __init__(
        self,
        client: ChatClient,
        enforcement: Enforcement,
        profile: ProviderProfile,
        orchestration: Orchestration = Orchestration.SINGLE_SHOT,
        *,
        attempts: int = 1,
        shortlist_k: int = 1,
        close_properties: bool = True,
        keyed_extract: bool = True,
        property_flags: bool = False,
        constrain_properties: bool = True,
        plan_retry: bool | None = None,
        information: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.client = client
        self.information = information
        """Asked for a required property the document does not state.

        ``(entity_key, property_name) -> value or None``. ``None`` leaves the
        property out of the fill schema rather than forcing an invention, and
        a caller that supplies nothing gets that behaviour by default. See
        :meth:`_ask_for`."""
        self.asked: list[dict[str, str]] = []
        self.fillable_answer: dict[str, dict[str, list[Any]]] = {}
        """What the property step answered, per entity and per class.

        The working behind :attr:`ExtractionResult.properties_chosen`, which
        reports the union. Declared here because a caller reads it after a
        run and an attribute that only exists once a step has run is one a
        caller has to guess at."""
        self._chosen_per_class: dict[str, dict[str, tuple[str, ...]]] = {}
        self.properties_invented: dict[str, tuple[str, ...]] = {}
        """Properties the step named that were never offered to it, per entity."""
        self.classes_misfiled: dict[str, tuple[str, ...]] = {}
        """Classes the step keyed its answer by that were never offered, per entity.

        The other way an answer can be lost whole. A property outside the
        offer is dropped and counted; a class outside it takes the entity's
        whole answer with it, because nothing under an unoffered key is read
        and the fallback reading of a dict yields no names at all."""
        self.supplied: dict[str, dict[str, Any]] = {}
        """What the caller answered, per entity."""
        self.enforcement = enforcement
        self.profile = profile
        self.orchestration = orchestration
        self.attempts = attempts
        self._mentions: dict[str, str] = {}
        """What the select step read each entity from, used only to say which
        entity a fill call is for when a document holds several."""
        self.shortlist_k = shortlist_k
        """How many classes the select step may keep per entity. One is the
        commit case, where a wrong selection cannot be recovered."""
        self.close_properties = close_properties
        self.keyed_extract = keyed_extract
        self.property_flags = property_flags
        self.constrain_properties = constrain_properties
        """Whether the property step's answer removes the slots it left out.

        On, the extract schema carries the chosen properties, the required
        ones, the name slot of an entity the plan read a mention for, and
        nothing else, which is the direct analogue of closing the class slot.
        Off, the chosen properties are named in the extract prompt
        and the schema stays whole, so a property the step missed can still be
        answered. The two are different claims about what closing a slot buys,
        so which one ran is declared rather than assumed."""
        self.plan_retry = (orchestration is Orchestration.MULTI_STEP) if plan_retry is None else plan_retry
        """Whether a first call that answered with the schema is asked again.

        Defaulted from the orchestration rather than fixed, so the mitigation
        can be run on the orchestration it was not written for. Without that,
        a multi-step arm beating a segmented one on a model that echoes
        schemas would be reporting the retry as a property of the pipeline."""
        if orchestration is Orchestration.RECURSIVE:
            raise NotImplementedError(
                "orchestration recursive is not ported yet. It addresses "
                "the entity graph, which comes after class selection works"
            )
        if shortlist_k < 1:
            raise ValueError("a shortlist of nothing leaves the second step no class to fill")

    def run(self, request: ExtractionRequest) -> ExtractionResult:
        if self.orchestration is Orchestration.MULTI_STEP:
            return self._multi_step(request)
        if self.orchestration is Orchestration.SEGMENTED:
            return self._segmented(request)
        if self.orchestration is Orchestration.SELECT_THEN_FILL:
            return self._select_then_fill(request)
        return self._single_shot(request)

    def identify(
        self,
        request: ExtractionRequest,
        log: CallLog | None = None,
        *,
        step: str = "detect",
        insist: bool = False,
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, str]]:
        """One step: which classes each entity could be, and what it is called.

        The first of the four steps, reachable on its own so it can be scored
        on its own. An orchestration runs it and spends more calls on what
        follows; a benchmark wants the answer before anything was spent.

        Returns the shortlist per entity and the mention each was read from,
        which is the input the next step needs.
        """
        # Cleared first, because an agent reused across documents would
        # otherwise answer with a mention read from the one before.
        self._mentions = {}
        selected, _ = self._select(request, log if log is not None else CallLog(), step=step, insist=insist)
        return selected, dict(self._mentions)

    def available_properties(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...],
    ) -> dict[str, tuple[str, ...]]:
        """What each planned entity may carry, before the document is read."""
        return self._available_properties(request, plan)

    def fillable_properties(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...],
        log: CallLog | None = None,
    ) -> dict[str, dict[str, tuple[str, ...]]]:
        """Step two on its own: which of those properties the document fills.

        ``plan`` is whatever the caller has. A benchmark hands it the true
        classes so the step is scored on its own question rather than on the
        one before it.

        Keyed by entity and then by candidate class, because a shortlist of
        two offers two different property sets and an answer pooled across
        them cannot say which set it was answering. The names are dotted leaf
        paths wherever a slot holds an object, since that is what was offered.
        """
        return self._choose_properties(
            request,
            log if log is not None else CallLog(),
            plan,
            self._available_properties(request, plan),
        )

    def extract(
        self,
        request: ExtractionRequest,
        *,
        plan: tuple[PlannedEntity, ...] = (),
        filling: tuple[str, ...] = (),
    ) -> ExtractionResult:
        """Step three on its own: fill the schema the first two steps implied.

        With a plan, the id slot is pinned to ``filling`` and a reference slot
        to the planned entities whose class fits its range, which is what
        makes an edge nameable. Without one, this is the single-shot arm.

        Narrows nothing else. ``self.enforcement.catalogue`` is whatever the
        caller built the agent with, so a plan naming one true class still
        sends the whole catalogue's union unless that catalogue was already
        narrowed before this call. :meth:`extract_narrowed` is the door for a
        caller that knows the true class, the true properties, or both, and
        wants the request to say so instead of asking the model to rediscover
        what the plan already answers.
        """
        return self._single_shot(request, plan=plan, filling=filling)

    def extract_narrowed(
        self,
        request: ExtractionRequest,
        *,
        plan: tuple[PlannedEntity, ...],
        filling: tuple[str, ...],
        classes: tuple[str, ...],
        properties: tuple[str, ...] | None = None,
    ) -> ExtractionResult:
        """Step three, given the classes and (optionally) the properties a
        plan already settled, rather than left for this call to answer again.

        ``_multi_step`` narrows its own groups exactly this way, by
        ``(classes, chosen_properties)``, before ever calling the single-shot
        filler. A caller that already holds that pair from its own oracle, a
        corpus's expected classes and fields rather than another step's
        output, had no public way to send the same narrowed request: calling
        :meth:`extract` instead sends every class and every property the
        condition's catalogue carries, so a class the plan already settled is
        still something the model can get wrong, and a property the plan
        never named is still something the model can invent a value for.

        ``classes`` narrows the catalogue the union is built from, the same
        way :meth:`enforcement.Enforcement.with_catalogue` does for a
        catalogue-size sweep. ``properties`` is the stricter half: left
        ``None``, every property the narrowed classes admit stays offered;
        given, the answer shape is trimmed to exactly those, plus whatever
        ``_trim_properties`` keeps regardless (the class and id slots), the
        same trim :meth:`_multi_step` applies to its own groups.
        """
        narrowed = self.enforcement.with_catalogue(classes)
        filler = ExtractionAgent(
            self.client,
            narrowed,
            self.profile,
            attempts=self.attempts,
            close_properties=self.close_properties,
        )
        keep = set(properties) if properties is not None else None
        step = (
            request
            if keep is None
            else ExtractionRequest(
                document=request.document,
                schema=_trim_properties(request.schema, keep),
                branches=_trim_branches(request.branches, keep),
                parents=request.parents,
                ranges=request.ranges,
                instruction=request.instruction,
            )
        )
        return filler._single_shot(step, plan=plan, filling=filling)

    def _single_shot(
        self,
        request: ExtractionRequest,
        *,
        plan: tuple[PlannedEntity, ...] = (),
        filling: tuple[str, ...] = (),
    ) -> ExtractionResult:
        log = CallLog()
        prepared, degradation, digest, unpinned = self._schema_for(request, plan, filling)
        messages = build_messages(
            ExtractionRequest(
                document=request.document,
                schema=prepared if self.enforcement.schema_in_prompt else None,
                instruction=request.instruction,
            ),
            self.enforcement,
        )
        digest_prompt = prompt_hash(messages, fold_system=getattr(self.client, "fold_system", False))
        response_format = (
            prepared
            if prepared is not None and self.enforcement.decode_constraint is not DecodeConstraint.NONE
            else None
        )

        text = ""
        payload: Any | None = None
        for attempt in range(1, self.attempts + 1):
            with log.timed("extract", self.client.model, attempt=attempt, schema_sha256=digest) as sink:
                reply = self.client.invoke(
                    messages, response_format=response_format, strict=self.enforcement.decode_strict
                )
                sink.append(reply.usage or TokenUsage())
            text = reply.text
            payload = reply.parsed if reply.parsed is not None else parse_json_answer(text)
            if payload is not None or self.enforcement.output_form is OutputForm.PROSE:
                break

        dropped: list[str] = []
        if self.enforcement.commit_gate and payload is not None:
            payload, dropped = self._gate(payload)

        errors: list[str] = []
        repairs = 0
        if self.enforcement.validate_output and prepared is not None:
            payload, text, errors, repairs = self._validate_and_repair(
                payload, text, prepared, messages, response_format, log, digest
            )

        return ExtractionResult(
            text=text,
            payload=payload,
            calls=log,
            degradation=degradation,
            schema_sha256=digest,
            prompt_sha256=digest_prompt,
            dropped=dropped,
            invalid=errors,
            repairs=repairs,
            unpinned=unpinned,
        )

    def _validate_and_repair(
        self,
        payload: Any,
        text: str,
        schema: dict[str, Any],
        messages: list[Any],
        response_format: dict[str, Any] | None,
        log: CallLog,
        digest: str | None,
    ) -> tuple[Any, str, list[str], int]:
        """Check the answer against the schema, and offer it its errors back.

        The errors are handed over verbatim from the validator. Rewriting them
        into advice would make the repair rate a measure of how well the advice
        was worded, which is a different study.

        A repair that does not validate is kept anyway, with its errors
        recorded. Silently returning the last valid answer would report a
        conformance rate the arm did not achieve.
        """
        from oold.agent.repair import repair_message
        from oold.validation.instance_checks import validate_instance

        errors = [] if payload is None else validate_instance(payload, schema).errors
        repairs = 0
        while errors and repairs < self.enforcement.repair_attempts:
            repairs += 1
            turn = [*list(messages), repair_message(text, errors)]
            with log.timed("repair", self.client.model, attempt=repairs, schema_sha256=digest) as sink:
                reply = self.client.invoke(turn, response_format=response_format, strict=self.enforcement.decode_strict)
                sink.append(reply.usage or TokenUsage())
            text = reply.text
            candidate = reply.parsed if reply.parsed is not None else parse_json_answer(text)
            if candidate is None:
                break
            payload = candidate
            if self.enforcement.commit_gate:
                payload, _ = self._gate(payload)
            errors = validate_instance(payload, schema).errors
        return payload, text, errors, repairs

    def _select_then_fill(self, request: ExtractionRequest) -> ExtractionResult:
        """Shortlist the class, then fill the schema that shortlist implies.

        The fill step is sent the whole document again, not the mention the
        select step reported. A summary written by step one would be a
        bottleneck the grader cannot see past: an entity lost there would look
        like an extraction failure rather than a selection failure.
        """
        log = CallLog()
        self._mentions: dict[str, str] = {}
        selected, text = self._select(request, log)

        offered = tuple(dict.fromkeys(name for names in selected.values() for name in names))
        if not offered:
            return ExtractionResult(
                text=text,
                payload=None,
                calls=log,
                selected=selected,
                mentions=dict(self._mentions),
            )

        # One call per distinct shortlist, not one per document. Pooling every
        # entity's candidates into one constraint lets entity A be answered
        # with entity B's class, which is the thing the shortlist was for.
        # Entities that shortlisted the same classes share a call, so a
        # single-entity document still costs one.
        groups: dict[tuple[str, ...], list[str]] = {}
        for key, names in selected.items():
            if names:
                groups.setdefault(tuple(names), []).append(key)

        merged: list[Any] = []
        last: ExtractionResult | None = None
        for classes, keys in groups.items():
            narrowed = self.enforcement.with_catalogue(classes)
            filler = ExtractionAgent(self.client, narrowed, self.profile, attempts=self.attempts)
            step = ExtractionRequest(
                document=request.document,
                schema=request.schema,
                branches=request.branches,
                parents=request.parents,
                instruction=self._fill_instruction(request, selected, keys) if len(groups) > 1 else None,
            )
            outcome = filler._single_shot(step)
            for call in outcome.calls:
                log.append(replace(call, step="fill"))
            merged.extend(_entities_of(outcome.payload))
            last = outcome

        if last is None:
            return ExtractionResult(
                text=text, payload=None, calls=log, selected=selected, mentions=dict(self._mentions)
            )
        last.payload = {"entities": merged} if merged else None
        last.calls = log
        last.selected = selected
        last.mentions = dict(self._mentions)
        return last

    def _fill_instruction(
        self,
        request: ExtractionRequest,
        selected: dict[str, tuple[str, ...]],
        keys: list[str],
    ) -> str:
        """Which entities this call is for, when a document holds several.

        Named by the words the select step read them from, because the key the
        pipeline files them under means nothing to a model reading the document
        again. Omitted entirely when there is one group, so the single-entity
        case sends the same prompt the single-shot arm does.
        """
        mentions = [self._mentions.get(key) or key for key in keys]
        listed = ", ".join(f'"{mention}"' for mention in mentions)
        return (
            f"Read the document and report only the entities identified as {listed}, with the values stated for each."
        )

    def _segmented(self, request: ExtractionRequest) -> ExtractionResult:
        """Plan the whole document, then fill the plan.

        The plan is the unit of work, which is the difference from
        select-then-fill. Grouping by shortlist is enough while every answer is
        one entity's own values, and an edge is nobody's own value: the call
        holding a link has to know that the entity at the other end exists and
        what it is called, even when another call is filling it.

        The document is sent again in full, for the reason it is under
        select-then-fill: a summary written by step one would be a bottleneck
        the grader cannot see past, and an entity lost there would read as an
        extraction failure. What step two gains over that arm is the ids, so a
        link has a name to point at.
        """
        log = CallLog()
        self._mentions = {}
        selected, text = self._select(request, log, step="plan", insist=self.plan_retry)
        plan = tuple(
            PlannedEntity(key=key, classes=classes, mention=self._mentions.get(key, ""))
            for key, classes in selected.items()
        )

        # One call per distinct shortlist, as select-then-fill does, and for the
        # same reason: pooling the candidates lets one entity be answered with
        # another's class.
        groups: dict[tuple[str, ...], list[str]] = {}
        for entity in plan:
            if entity.classes:
                groups.setdefault(entity.classes, []).append(entity.key)
        if not groups:
            return ExtractionResult(
                text=text, payload=None, calls=log, selected=selected, mentions=dict(self._mentions)
            )

        merged: list[Any] = []
        unpinned: list[str] = []
        last: ExtractionResult | None = None
        for classes, keys in groups.items():
            narrowed = self.enforcement.with_catalogue(classes)
            filler = ExtractionAgent(self.client, narrowed, self.profile, attempts=self.attempts)
            step = ExtractionRequest(
                document=request.document,
                schema=request.schema,
                branches=request.branches,
                parents=request.parents,
                ranges=request.ranges,
                instruction=self._plan_instruction(request, plan, keys),
            )
            outcome = filler._single_shot(step, plan=plan, filling=tuple(keys))
            for call in outcome.calls:
                log.append(replace(call, step="fill"))
            merged.extend(_owned_by(_entities_of(outcome.payload), keys))
            unpinned.extend(name for name in outcome.unpinned if name not in unpinned)
            last = outcome

        if last is None:
            return ExtractionResult(
                text=text, payload=None, calls=log, selected=selected, mentions=dict(self._mentions)
            )
        links, dangling = _edges_of(merged, request.ranges)
        last.payload = {"entities": merged} if merged else None
        last.calls = log
        last.selected = selected
        last.mentions = dict(self._mentions)
        last.links = links
        last.dangling = dangling
        last.unpinned = unpinned
        return last

    def _plan_instruction(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...],
        keys: list[str],
    ) -> str:
        """Which planned entities this call reports, and under which ids.

        The ids are stated even when one call covers the whole plan, which is
        where this parts company with :meth:`_fill_instruction`. There an id is
        an internal label and naming it would only add words. Here it is the
        answer's own key and the thing a link points at.

        Entities another call is filling are named too, as targets and not as
        work. Without them, a document whose source and target shortlisted
        different classes could never state the edge between them, because the
        call holding the source would not know the target had a name.

        The last sentence says a property may take more than one value. The
        answer shape already declares every slot as an array, so the shape
        permits it and only the wording was silent, and models answer with the
        first value alone: over 60 Wikidata-lead cells at ``claude-haiku-4-5``,
        8.7 per cent of the expected values are lists and none of those lists
        came back whole. It sits here rather than in
        :meth:`_extract_instruction`, which composes this one, so every
        orchestration that fills a plan reads it in the same words.

        It says that several values may be stated and never how many, for the
        reason :data:`prompts._SELECT_TASK` gives no count: how many values a
        document states is part of what is being measured, and naming a number
        for one property would answer it.
        """
        wanted = set(keys)
        listed = "; ".join(_named(entity) for entity in plan if entity.key in wanted)
        sections = [
            f"Read the document and report these entities, each under the id given here: {listed}.",
            "Give that id as the value of the id property.",
        ]
        others = [entity for entity in plan if entity.key not in wanted]
        if others:
            sections.append("The document also describes " + "; ".join(_named(entity) for entity in others) + ".")
        if request.ranges:
            sections.append(
                "Where a property of an entity points at another of these entities, give that entity's id as the value."
            )
        sections.append("Where the document states more than one value for a property, give every one of them.")
        return " ".join(sections)

    def _multi_step(self, request: ExtractionRequest) -> ExtractionResult:
        """Detect, choose properties per entity, extract, link.

        Segmented with one call inserted between the plan and the fill. The
        plan says which classes an entity may be, the property step says which
        of those classes' slots the document fills at all, and the extract step
        answers what is left against ids both ends agree on.

        Four steps and not the predecessor's five. Its construct step sent the
        hints and the schema and no document, so it asked a model to reformat
        values it had already produced against a schema it had already matched;
        :meth:`_validate_and_repair` covers that failure and hands the
        validator's reasons back verbatim. Its deduplication step asks whether
        two entities are one, which is a question about identity across
        documents with a corpus of its own, and a judge sitting inside an
        orchestration cannot be scored apart from the extraction around it.

        Whether the property step binds is :attr:`close_properties` and not a
        fact about this pipeline. An entity the step leaves with nothing is
        extracted with its class and its id alone, because that is what the
        step said, and restoring the slots behind its back would hide a
        step-two failure inside step three. The one slot the plan can put back
        is the name, and it puts it back on its own evidence rather than the
        step's: see :meth:`_filling`.

        Choosing an embedding is choosing not to have that thing as a sibling,
        so an entity a chosen embedding absorbs is dropped from the groups and
        the call holding it is given its ids and its properties instead: see
        :func:`_absorbed_by`.
        """
        log = CallLog()
        self._mentions = {}
        selected, text = self._select(request, log, step="detect", insist=self.plan_retry)
        plan = tuple(
            PlannedEntity(key=key, classes=classes, mention=self._mentions.get(key, ""))
            for key, classes in selected.items()
        )
        placed = tuple(entity for entity in plan if entity.classes)
        if not placed:
            return ExtractionResult(
                text=text, payload=None, calls=log, selected=selected, mentions=dict(self._mentions)
            )

        available = self._available_properties(request, placed)
        answered = _with_implied_links(
            self._choose_properties(request, log, placed, available), available, request, placed
        )
        # A leaf path says what the document states and which slots hold it,
        # so the two are read off one answer: the slot a path starts at is
        # chosen, and what the object in it carries is the rest of the path.
        # The step answered per class; what the call fills is the union, and
        # which class may carry which is kept beside it. A branch asked for a
        # property its class does not have is the defect this split is for,
        # and the grouping is about what one call fills together.
        # Part of the group key below, so a group is entities that chose the
        # same properties for the same classes.
        self._chosen_per_class = {
            key: {
                cls: tuple(dict.fromkeys(path.split(".", 1)[0] for path in paths)) for cls, paths in per_class.items()
            }
            for key, per_class in answered.items()
        }
        chosen: dict[str, tuple[str, ...]] = {}
        within: dict[str, dict[str, tuple[str, ...]]] = {}
        for key, per_class in answered.items():
            paths = tuple(dict.fromkeys(name for names in per_class.values() for name in names))
            chosen[key] = tuple(dict.fromkeys(path.split(".", 1)[0] for path in paths))
            for path in paths:
                slot, _, rest = path.partition(".")
                if rest:
                    held = within.setdefault(key, {}).setdefault(slot, ())
                    within[key][slot] = (*held, rest)
        filling, named = self._filling(placed, available, chosen)
        absorbed = _absorbed_by(request.schema, placed, chosen, request.ranges, request.parents)
        inside = _inside(absorbed, filling)
        required = _required_properties(request.schema)

        # Grouped by shortlist and by the properties the call fills together,
        # where segmented groups by shortlist alone. The extra key is the same
        # argument one step on: entities sharing a call share the schema that
        # call is sent, so two that fill different properties can no more share
        # one than two that shortlisted different classes. The properties an
        # absorbed entity brings are a third key for that same reason, and what
        # the step chose inside an embedded object is a fourth.
        groups: dict[_Group, list[str]] = {}
        for entity in placed:
            if entity.key in absorbed:
                continue
            key = (
                entity.classes,
                filling.get(entity.key, ()),
                inside.get(entity.key, ()),
                tuple(sorted(within.get(entity.key, {}).items())),
                # Which class the step chose each property for, not only
                # which were chosen. Left out, two entities with the same
                # shortlist and the same union shared one pair of branches
                # built from whichever was first: an entity that said "as a
                # Book the document states its name" was sent a grammar
                # requiring `name` on the Person arm, which is the steering
                # the per-class answer exists to remove.
                tuple(sorted((self._chosen_per_class.get(entity.key) or {}).items())),
            )
            groups.setdefault(key, []).append(entity.key)

        if self.keyed_extract:
            return self._keyed_extract(request, log, plan, groups, absorbed, selected, chosen, named, text)

        merged: list[Any] = []
        unpinned: list[str] = []
        last: ExtractionResult | None = None
        holding = _holding_objects(request)
        for (classes, kept, held, chose, _per_class), keys in groups.items():
            wanted = self._ask_for(keys, frozenset(required).difference(kept))
            keep = set(kept) | set(held) | required.intersection(wanted)
            narrowing = _within(chose, held, holding)
            narrowed = self.enforcement.with_catalogue(classes).with_properties(keep)
            filler = ExtractionAgent(self.client, narrowed, self.profile, attempts=self.attempts)
            # The ids this call may state, which is the ones it reports plus
            # the ones it writes inside them. An absorbed entity still answers
            # under the id it was planned under, so the id slot has to offer it
            # and the ownership filter has to let it through.
            owned = set(keys)
            states = [*keys, *(one for one, holder in absorbed.items() if holder in owned)]
            step = ExtractionRequest(
                document=request.document,
                schema=_trim_properties(request.schema, keep, narrowing) if self.close_properties else request.schema,
                branches=(
                    _trim_branches(request.branches, keep, narrowing) if self.close_properties else request.branches
                ),
                parents=request.parents,
                ranges=request.ranges,
                instruction=self._extract_instruction(request, plan, keys, kept),
            )
            outcome = filler._single_shot(step, plan=plan, filling=tuple(states))
            for call in outcome.calls:
                log.append(replace(call, step="extract"))
            merged.extend(_owned_by(_entities_of(outcome.payload), states))
            unpinned.extend(name for name in outcome.unpinned if name not in unpinned)
            last = outcome

        if last is None:
            return ExtractionResult(
                text=text, payload=None, calls=log, selected=selected, mentions=dict(self._mentions)
            )
        links, dangling = _edges_of(merged, request.ranges)
        last.payload = {"entities": merged} if merged else None
        last.calls = log
        last.selected = selected
        last.mentions = dict(self._mentions)
        # Flat, whichever step produced it. What the step chose is a fair
        # question of a run however many classes it answered for, and the
        # per-class working is kept on `fillable_answer` for a caller that
        # wants it.
        last.properties_chosen = {
            key: tuple(dict.fromkeys(name for names in value.values() for name in names))
            if isinstance(value, dict)
            else value
            for key, value in chosen.items()
        }
        last.properties_invented = dict(self.properties_invented)
        last.classes_misfiled = dict(self.classes_misfiled)
        last.named = named
        last.absorbed = absorbed
        last.links = links
        last.dangling = dangling
        last.unpinned = unpinned
        return last

    def _filling(
        self,
        placed: tuple[PlannedEntity, ...],
        available: dict[str, dict[str, tuple[str, ...]]],
        chosen: dict[str, tuple[str, ...]],
    ) -> tuple[dict[str, tuple[str, ...]], list[str]]:
        """The properties each extract call asks for, and who kept a name.

        The property step's answer, plus the name slot for an entity the plan
        read a mention for. The step is asked which properties the document
        states and ``name`` loses that question even where the first clause
        answers it: over 60 Wikidata-lead cells it is the most missed expected
        property, absent 59 times. A mention is the plan saying the document
        calls the entity something, which is evidence the step's own answer
        does not carry, so it is the plan and not the step that puts the slot
        back.

        Only where there is a mention to justify it, so an orchestration with
        no plan step gains nothing here, and only where the shortlist admits
        the slot at all, for the reason :meth:`_choose_properties` drops a name
        the entity cannot carry.

        The slot is kept and never filled. Empty stays a legal answer, because
        "Jane works at ExampleCorp" states an employment relation and not that
        Jane's name is Jane, and a model declining it is right. The entities it
        applied to come back beside the properties so the result can say the
        slot was kept by this rule rather than chosen by the step, the way
        :attr:`ExtractionResult.unpinned` says which slots ran unconstrained.
        """
        filling: dict[str, tuple[str, ...]] = {}
        named: list[str] = []
        for entity in placed:
            # The slots the offered paths start at. What a call fills is a
            # slot of the entity, where what the step was asked is a leaf
            # inside one, so the two are not the same list of names.
            offered = tuple(
                dict.fromkeys(
                    path.split(".", 1)[0] for names in (available.get(entity.key) or {}).values() for path in names
                )
            )
            keep = set(chosen.get(entity.key, ()))
            if self._mentions.get(entity.key) and _NAME_KEY in offered and _NAME_KEY not in keep:
                keep.add(_NAME_KEY)
                named.append(entity.key)
            filling[entity.key] = tuple(name for name in offered if name in keep)
        return filling, named

    def _available_properties(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...],
    ) -> dict[str, dict[str, tuple[str, ...]]]:
        """What each planned entity may carry, per class it could be.

        Per class and not pooled over the shortlist. Pooled, a property one
        candidate declares was offered to an entity the step then answered as
        the other, and choosing it carried no commitment to the class that
        has it: a material offered `size` alongside a substance's properties
        was typed a product by the only branch that could hold what had been
        asked for. Measured over 150 entities, the pipeline's class was right
        less often than taking the first candidate unread.

        Intersected with the answer shape and in its order, so the step can
        only name a slot the extract call actually has. A corpus that declares
        no branches falls back to the whole shape, which asks the same question
        over every property the schema offers.
        """
        offered = _shape_properties(request.schema)
        if not offered:
            return {}
        lineage = {name: tuple(values) for name, values in (request.parents or {}).items()}
        available: dict[str, dict[str, tuple[str, ...]]] = {}
        for entity in plan:
            held: dict[str, tuple[str, ...]] = {}
            for cls in entity.classes:
                admitted = _admitted_properties((cls,), request.branches, lineage)
                slots = _declared_slots(request.schema, request.branches, (cls,), lineage)
                names: list[str] = []
                for name in offered:
                    if admitted and name not in admitted:
                        continue
                    names.extend(_paths_within(slots.get(name), name) or (name,))
                if names:
                    held[cls] = tuple(dict.fromkeys(names))
            if held:
                available[entity.key] = held
        return available

    def _ask_for(self, keys: list[str], missing: frozenset[str]) -> set[str]:
        """Resolve a required property the document does not fill.

        The schema insists on it and the property step said the document does
        not state it. Inventing a value is the one answer that is always
        wrong, and it is what a strict decoder forces: a grammar over a
        subset that makes every property required leaves the model no way to
        decline. Before :attr:`Enforcement.decode_strict` this surfaced as
        14,526 recorded ``None is not one of [...]`` messages, which is the
        same question arriving as a validation error instead of as a question.

        So the agent asks instead, through :attr:`information`. A caller that
        can answer supplies the value; a caller that cannot leaves the
        property out of the fill schema, which is the honest shape of "this
        document does not say". The asking is recorded either way, because
        whether an agent knew it needed to ask is the thing worth measuring
        and it is invisible in a final answer that guessed.

        A benchmark answers mechanically from the corpus and a playground
        asks the person sitting in front of it. Neither is the agent's
        business, which is why this takes a callback rather than a policy.
        """
        # The class slot and the id slot are required and are never the
        # document's to state: the plan assigns the id and the shortlist
        # decides the class, and _trim_properties keeps both regardless. A
        # question about them would be the pipeline asking for what it is
        # itself about to supply.
        missing = frozenset(name for name in missing if name not in _CLASS_KEYS and name not in _ID_KEYS)
        if not missing:
            return set()
        answered: set[str] = set()
        for key in keys:
            for name in sorted(missing):
                self.asked.append({"entity": key, "property": name})
                if self.information is None:
                    continue
                value = self.information(key, name)
                if value is not None:
                    self.supplied.setdefault(key, {})[name] = value
                    answered.add(name)
        return answered

    def _choose_properties(
        self,
        request: ExtractionRequest,
        log: CallLog,
        plan: tuple[PlannedEntity, ...],
        available: dict[str, dict[str, tuple[str, ...]]],
    ) -> dict[str, dict[str, tuple[str, ...]]]:
        """Ask which of each entity's own properties the document fills.

        One call per distinct property set, which is one per class the plan
        placed anything in, run together. Entities of one class are asked the
        same question and share a definition; entities of different classes
        do not, and putting them in one request sums their grammars: four
        classes over nineteen entities was refused as too complex to compile
        where each class on its own compiles. The calls do not depend on each
        other, so they go out at once and cost one round trip.

        A name the entity cannot carry is dropped rather than repaired, the way
        :meth:`_select` drops a candidate outside the catalogue. The
        enumeration already said what was legal, and keeping the name would put
        a slot in the extract schema that no class on the shortlist declares.

        An embedded object is packed rather than grouped. Two entities of a
        class ask the same question, so a call per class is a call per
        question; an object standing in a slot asks a question of its own, and
        one call each turns a recipe page into twenty property calls where
        three would do. They are packed to the same budget instead, which is a
        sum over the request and the quantity that budget was measured in.
        """
        if not available:
            return {}
        planned = {entity.key for entity in plan}
        # Grouped on the whole per-class offer, so two entities share a call
        # only where every class they could be offers the same thing.
        grouped: dict[tuple[tuple[str, tuple[str, ...]], ...], dict[str, dict[str, tuple[str, ...]]]] = {}
        for key, per_class in available.items():
            if key in planned:
                grouped.setdefault(tuple((cls, tuple(names)) for cls, names in per_class.items()), {})[key] = per_class
        batches = [
            part
            for shape, subset in grouped.items()
            for part in _batched(subset, self._per_call(_offered_names(dict(shape))))
        ]
        batches += _packed(
            {key: per_class for key, per_class in available.items() if key not in planned},
            self.profile.max_enumerated_slots,
        )
        if len(batches) == 1:
            return self._ask_fillable(request, log, plan, available)
        chosen: dict[str, dict[str, tuple[str, ...]]] = {}
        # The working is merged inside the call, so reading it back here would
        # race: every batch writes the same attribute and the loop would read
        # whichever one had finished rather than the one it just waited for.
        with ThreadPoolExecutor(max_workers=min(len(batches), 8)) as pool:
            running = [pool.submit(self._ask_fillable, request, log, plan, subset) for subset in batches]
            for finished in running:
                chosen.update(finished.result())
        return {key: chosen.get(key, {}) for key in available}

    def _per_call(self, names: tuple[str, ...]) -> int:
        """How many entities offering these names fit in one request.

        The compiler charges for the product of entities and names, so the
        budget divides by the names rather than capping the entities: twelve
        entities of sixty-two names compile and sixteen do not, where
        sixty-four entities of five names do.

        ``names`` is the distinct offer, from :func:`_offered_names`, since a
        name two candidate classes share is one slot in the enumeration.
        """
        budget = self.profile.max_enumerated_slots
        if budget is None or not names:
            # No budget is no reason to split. Returning the name count put a
            # count of properties where a count of entities goes, so twenty
            # entities offering four properties each went four to a call and
            # cost five round trips carrying the same catalogue to collect
            # twenty answers of one word.
            return sys.maxsize
        return max(1, budget // len(names))

    def _ask_fillable(
        self,
        request: ExtractionRequest,
        log: CallLog,
        plan: tuple[PlannedEntity, ...],
        available: dict[str, dict[str, tuple[str, ...]]],
    ) -> dict[str, dict[str, tuple[str, ...]]]:
        """One fillable call, over the entities sharing a property set."""
        schema = property_schema(available, evidence=request.property_evidence, flags=self.property_flags)
        # Definitions prepared on their own, wrapper assembled after, for the
        # reason the keyed extract does it: `prepare` inlines every `$ref` for
        # a provider that cannot express `allOf`, and inlined these are one
        # enumeration per entity again, which is the grammar Anthropic refused.
        prepared = dict(schema)
        prepared["$defs"] = {
            name: prepare(definition, self.profile, grounding=False)[0] for name, definition in schema["$defs"].items()
        }
        named = {entity.key: f"{_named(entity)}, {'/'.join(entity.classes)}" for entity in plan}
        # An embedded object is named by the entity and the slot it stands in,
        # because the key alone says neither and the step is being asked what
        # that object states rather than what its holder does.
        for key in available:
            holder, mark, slot = key.partition(_INSIDE_MARK)
            if key not in named and mark and holder in named:
                named[key] = f"the object written into {slot} of {named[holder]}"
        # The classes this call's own entities were placed in and no others.
        # The step is choosing between one class's properties, so the rest of
        # the catalogue describes classes nothing it is being asked about can
        # be. Scoped to the plan rather than to the call, every batch carried
        # every class on the plan: one call paid twelve thousand characters of
        # catalogue to print seventy-nine characters of offers for twenty-four
        # entities that are all Thing, and the block was byte-identical across
        # the lot. The plan stays whole for the readings, where the targets a
        # link admits are the plan's and not this call's.
        asked = tuple(entity for entity in plan if entity.key in available) or plan
        placed = tuple(dict.fromkeys(name for entity in asked for name in entity.classes))
        narrowed = self.enforcement.with_catalogue(placed or None) if placed else self.enforcement
        messages = build_property_messages(
            request,
            available,
            named,
            _readings(request, plan, available),
            enforcement=narrowed,
            flags=self.property_flags,
        )
        constrained = self.enforcement.decode_constraint is not DecodeConstraint.NONE and self.constrain_properties
        response_format = prepared if constrained else None

        with log.timed("properties", self.client.model, attempt=1, schema_sha256=schema_hash(prepared)) as sink:
            reply = self.client.invoke(messages, response_format=response_format, strict=self.enforcement.decode_strict)
            sink.append(reply.usage or TokenUsage())

        answered, misfiled = _fillable_of(
            reply.parsed if reply.parsed is not None else parse_json_answer(reply.text), available
        )
        # Kept so a caller can read what the step thought it was reading. The
        # answer is the names; this is the working behind them. Merged rather
        # than assigned, because the batches that call this run together and
        # the last one to finish would otherwise be the only one recorded.
        self.fillable_answer = {**(self.fillable_answer or {}), **answered}
        self.classes_misfiled.update(misfiled)
        for key, per_class in available.items():
            held = answered.get(key) or {}
            offered = {name for names in per_class.values() for name in names}
            loose = {name for stated in held.values() for name in _named_in(stated)} - offered
            if loose:
                self.properties_invented[key] = tuple(sorted(loose))
        return {
            key: {
                cls: tuple(name for name in names if name in _named_in((answered.get(key) or {}).get(cls) or ()))
                for cls, names in per_class.items()
            }
            for key, per_class in available.items()
        }

    def _keyed_extract(
        self,
        request: ExtractionRequest,
        log: CallLog,
        plan: tuple[PlannedEntity, ...],
        groups: dict[_Group, list[str]],
        absorbed: dict[str, str],
        selected: dict[str, tuple[str, ...]],
        chosen: dict[str, tuple[str, ...]],
        named: list[str],
        text: str,
    ) -> ExtractionResult:
        """Fill the whole plan in one call, each entity under its own key.

        The answer is an object whose keys are the ids the plan handed out and
        whose values are that entity's own shape, shared through ``$defs``
        where two entities were placed in the same class and asked for the
        same properties.

        This is what the array of entities under a union was doing badly. The
        key is the id, so there is no id slot to enumerate and no way to
        answer under an id the plan never issued, which the union shape did:
        a call asked for one entity returned seven, six of them bare stubs
        carrying a class it had not been asked about. There is no
        discriminator to pick either, because the key already settled which
        class the value takes.

        And it is one call rather than one per group. Each value stays narrow,
        which is the quantity Anthropic's constrained decoding is exponential
        in: the array shape asking for the same twenty-six entities compiled
        for six minutes and timed out, and this one answered in twenty-one
        seconds.
        """
        required = _required_properties(request.schema)
        lineage = {name: tuple(values) for name, values in (request.parents or {}).items()}
        asked: dict[str, tuple[str, ...]] = {}
        defs: dict[str, dict[str, Any]] = {}
        properties: dict[str, Any] = {}
        placed: list[str] = []
        shown: set[str] = set()
        holding = _holding_objects(request)
        for (classes, kept, held, chose, _per_class), keys in groups.items():
            # The properties the schema requires and the step did not choose,
            # which a caller may be able to supply where the document cannot.
            wanted = self._ask_for(keys, frozenset(required).difference(kept))
            keep = set(kept) | set(held) | required.intersection(wanted)
            narrowing = _within(chose, held, holding)
            placed.extend(classes)
            shown |= keep
            shape = _trim_properties(request.schema, keep, narrowing) if self.close_properties else request.schema
            base = (_entity_shapes(shape) or [{}])[0] if shape else {}
            branches = (
                _trim_branches(request.branches, keep, narrowing) if self.close_properties else request.branches
            ) or {}
            arms: list[dict[str, Any]] = []
            # Every class the key may take, which is one per entity unless
            # `shortlist_k` was raised. A key offered several becomes a union,
            # and a union is what a provider charges for: seven keys over two
            # or three candidates each compiled to a grammar Anthropic refused
            # as too large, where the same plan committed to one class per key
            # compiled at once. `prepare` would flatten the choice for that
            # provider in any case, so carrying it costs the grammar and buys
            # a discrimination the answer could not express.
            offered = classes if self.profile.supports_any_of else classes[:1]
            carried: list[str] = []
            for name in offered:
                # What this class declares, and not what the union was asked
                # for. Merged, a property chosen against one candidate landed
                # on every candidate: a material was offered `Substance` or
                # `Product`, `size` was chosen, and the grammar then required
                # `size` on `Substance`, which declares no such thing. The
                # same prompt printed the class with no properties above and
                # a schema demanding one below, and the model read the schema.
                admitted = _admitted_properties((name,), request.branches, lineage)
                # What the step chose for this class, where it answered per
                # class. A property chosen against one candidate is not asked
                # of the other: that is what made a material answer as a
                # product, because the only branch carrying what the prose
                # demanded was the one that declares it.
                per_class = self._chosen_per_class.get(keys[0]) or {}
                # A name the step chose for this class, or one no class
                # claimed: a mention kept as `name` and a property the schema
                # requires belong on each arm, where a property chosen against
                # one candidate belongs only on it.
                #
                # This narrows `required` and nothing else, so a profile that
                # requires every property puts the rest back and the arms end
                # up identical again. On such a provider the per-class answer
                # still decides which slots exist, and only the demand is lost.
                added = set(kept) - {held for names in per_class.values() for held in names}
                mine = [k for k in kept if k in set(per_class.get(name, ())) | added] if per_class else None
                held = {**(base.get("properties") or {}), **(branches.get(name) or {})}
                slots = {
                    key: value
                    for key, value in held.items()
                    if key not in _ID_KEYS
                    and key not in _CLASS_KEYS
                    # The schema's own demands survive the class filter: a
                    # property the answer shape requires is asked of every
                    # arm, whatever the catalogue says the class declares.
                    and (not admitted or key in admitted or key in required)
                }
                identifier = f"{name}__{len(defs)}" if name in defs else name
                defs[identifier] = {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {_CLASS_KEYS[0]: {"type": "string", "const": name}, **slots},
                    "required": list(
                        dict.fromkeys([
                            _CLASS_KEYS[0],
                            *(k for k in (mine if mine is not None else kept) if k in slots),
                        ])
                    ),
                }
                arms.append({"$ref": f"#/$defs/{identifier}"})
                carried += [key for key in defs[identifier]["required"] if key not in _CLASS_KEYS]
            # Across the arms and not off the last one. Once each class was
            # bound to what it declares, the arms stopped carrying the same
            # properties, and the words quoted whichever was built last: the
            # prose asked for `name` while the other branch required six,
            # and the one way to obey both was to answer as the narrower
            # class. A package was reported as a material and what it held
            # was lost with the branch.
            wrote = tuple(dict.fromkeys(carried))
            for key in keys:
                properties[key] = arms[0] if len(arms) == 1 else {"anyOf": list(arms)}
                asked[key] = wrote
        if not properties:
            return ExtractionResult(
                text=text, payload=None, calls=log, selected=selected, mentions=dict(self._mentions)
            )

        schema: dict[str, Any] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "title": "Entities",
            "description": "Each planned entity, under the id it was planned as.",
            "type": "object",
            "additionalProperties": False,
            "$defs": defs,
            "properties": properties,
            "required": list(properties),
        }
        schema, unpinned = self._pin_references(schema, plan, request.ranges, request.parents)
        # Each definition is prepared on its own and the wrapper assembled
        # after. `prepare` inlines every `$ref` for a provider that cannot
        # express `allOf`, which is right for an inheritance chain and wrong
        # here: these refs are what keeps twenty entities of one class from
        # being twenty copies of its object, and inlined they compiled into a
        # grammar Anthropic refused as too large.
        degradation = Degradation()
        for name, definition in list(schema["$defs"].items()):
            ready, cost = prepare(definition, self.profile, grounding=self.enforcement.grounding)
            schema["$defs"][name] = ready
            degradation = _added(degradation, cost)
        # After the preparation and not before it, because `prepare` inlines
        # every `$ref` for a provider that cannot express `allOf` and would
        # put back what this just took out.
        # Hoisting is off. Sharing a repeated body took a third off the
        # largest call, and a body shared across definitions is narrowed for
        # whichever group reached it first, so another group sees a shape it
        # did not choose. OpenAI refuses the result as invalid without saying
        # where, and it could not be reproduced from the parts: a reference
        # under an array, a reference reached through another reference and
        # the body on its own all compile. Measure it again behind
        # per-group bodies rather than per-schema ones.
        # schema["$defs"] = _hoisted(schema["$defs"])
        # Sized the way the property step is, and for the same budget: the
        # compiler charges for keys times the slots each one reaches, and a
        # link slot pinned to nineteen ids is nineteen of them. Nineteen keys
        # over four classes was refused where the same keys in batches
        # compile. The batches do not depend on each other, so they go
        # together.
        priced = {name: _grammar_cost(definition) for name, definition in schema["$defs"].items()}
        batches = [
            part
            for subset in _by_class(properties).values()
            for part in _within_budget(subset, priced, self.profile.max_enumerated_slots)
        ]
        narrowed = self.enforcement.with_catalogue(tuple(dict.fromkeys(placed)) or None).with_properties(shown)
        digest = schema_hash(schema)

        def ask(keys: list[str]) -> tuple[Any, list[Any], list[Any]]:
            # The definitions this batch reaches and no others. A definition
            # left behind is compiled whether or not anything references it,
            # so carrying all of them makes every batch the whole grammar.
            kept = _reachable_defs({name for key in keys for name in _referenced(properties[key])}, schema["$defs"])
            part = {
                **schema,
                "$defs": {name: body for name, body in schema["$defs"].items() if name in kept},
                "properties": {key: properties[key] for key in keys},
                "required": list(keys),
            }
            messages = build_messages(
                ExtractionRequest(
                    document=request.document,
                    schema=part if self.enforcement.schema_in_prompt else None,
                    instruction=self._keyed_instruction(
                        request, plan, {k: asked[k] for k in keys if k in asked}, absorbed
                    ),
                ),
                narrowed,
            )
            response_format = part if self.enforcement.decode_constraint is not DecodeConstraint.NONE else None
            answer: Any | None = None
            for attempt in range(1, self.attempts + 1):
                with log.timed("extract", self.client.model, attempt=attempt, schema_sha256=schema_hash(part)) as sink:
                    reply = self.client.invoke(
                        messages, response_format=response_format, strict=self.enforcement.decode_strict
                    )
                    sink.append(reply.usage or TokenUsage())
                answer = reply.parsed if reply.parsed is not None else parse_json_answer(reply.text)
                if answer is not None:
                    break
            return reply.text, _keyed_entities(answer, set(keys)), messages

        def ask_splitting(keys: list[str]) -> tuple[Any, list[Any], list[Any]]:
            """One batch, halved and retried where the provider will not
            compile it.

            A budget predicts the boundary and does not find it: the measured
            one put nineteen keys one over, and the same schema with eighteen
            compiled. Halving costs a wasted request and needs no model of
            the provider, so it holds when the catalogue or the plan moves.
            """
            try:
                return ask(keys)
            except Exception as error:
                if len(keys) < 2 or not _refused_to_compile(error):
                    raise
                half = len(keys) // 2
                left, found_left, sent = ask_splitting(keys[:half])
                _, found_right, _ = ask_splitting(keys[half:])
                return left, [*found_left, *found_right], sent

        merged: list[Any] = []
        messages: list[Any] = []
        if len(batches) == 1:
            text, merged, messages = ask_splitting(list(batches[0]))
        else:
            with ThreadPoolExecutor(max_workers=min(len(batches), 8)) as pool:
                for answered, found, sent in pool.map(lambda batch: ask_splitting(list(batch)), batches):
                    text, messages = answered, sent
                    merged.extend(found)
        links, dangling = _edges_of(merged, request.ranges)
        return ExtractionResult(
            text=text,
            payload={"entities": merged} if merged else None,
            calls=log,
            degradation=degradation,
            schema_sha256=digest,
            prompt_sha256=prompt_hash(messages, fold_system=getattr(self.client, "fold_system", False)),
            selected=selected,
            mentions=dict(self._mentions),
            properties_chosen=chosen,
            named=named,
            absorbed=absorbed,
            links=links,
            dangling=dangling,
            unpinned=unpinned,
            properties_invented=dict(self.properties_invented),
            classes_misfiled=dict(self.classes_misfiled),
        )

    def _keyed_instruction(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...],
        asked: dict[str, tuple[str, ...]],
        absorbed: dict[str, str] | None = None,
    ) -> str:
        """What the keyed call asks for, entity by entity.

        What each key's definition requires, which is what the property step
        chose plus whatever a rule outside it put back. Listing the step's own
        answer instead would name a slot the schema no longer carries, or
        carry one the instruction never named.

        Entities another call fills are named too, as targets and not as
        work. Splitting the plan puts an entity and the ones it points at in
        different calls, and a call told to fill a reference with an id has to
        know which id is which thing.
        """
        if request.instruction:
            return request.instruction
        lines: list[str] = []
        elsewhere: list[str] = []
        for entity in plan:
            if entity.key in (absorbed or {}):
                # Absorbed into a holder, so it is written inside that
                # entity's value and has no key of its own to answer under.
                continue
            if entity.key not in asked:
                elsewhere.append(_named(entity))
                continue
            properties = asked[entity.key]
            wanted = ", ".join(properties) if properties else "no property value, the class only"
            lines.append(f"{_named(entity)}: {wanted}")
        listed = "\n".join(lines)
        if elsewhere:
            listed += (
                "\n\nAnother call reports these. Point at them by id where a property takes one, "
                "and do not report them here:\n" + "\n".join(elsewhere)
            )
        links = (
            "Where a property points at another of these entities, give that entity's id as the value. "
            if request.ranges
            else ""
        )
        return (
            "Read the document and fill in each entity below, under the id it is listed with. "
            f"{links}"
            "Where the document states more than one value for a property, give every one "
            "of them.\n\nReport only these properties for them:\n" + listed
        )

    def _extract_instruction(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...],
        keys: list[str],
        kept: tuple[str, ...],
    ) -> str:
        """What :meth:`_plan_instruction` says, and which properties to fill.

        The properties are named even when the schema already carries only
        them, as the ids are named even when the id slot is already enumerated.
        An arm that shows no schema, and an arm whose schema a provider
        flattened, both still have to be told.
        """
        base = self._plan_instruction(request, plan, keys)
        if kept:
            return f"{base} Report only these properties for them: {', '.join(kept)}."
        return f"{base} The document gives no property value for them, so report the class and the id only."

    def _select(
        self,
        request: ExtractionRequest,
        log: CallLog,
        *,
        step: str = "select",
        insist: bool = False,
    ) -> tuple[dict[str, tuple[str, ...]], str]:
        """Ask which classes each entity could be, keeping at most k.

        ``step`` names the call in the log. Two orchestrations ask this same
        question and spend different amounts on what follows, so their first
        calls are attributed apart rather than pooled under one name.

        The key each entity is filed under is assigned here, in the order the
        answer lists them, and the step is not asked for one. It is how the
        later steps name an entity to each other and nothing the model decides:
        a key it mints can arrive twice, so two entities collapse into one, and
        the pipeline checks for none of that. What the answer is read for is the
        classes and the mention, which are tied together by the item holding
        them. An item that is not an object is passed over and takes no key, so
        a key is never issued for something no later step can fill.
        """
        catalogue = self.enforcement.catalogue or ()
        if not catalogue:
            raise ValueError(f"{self.orchestration.value} needs a catalogue to select from")

        schema = selection_schema(catalogue, self.shortlist_k)
        prepared, _ = prepare(schema, self.profile, grounding=False)
        messages = build_selection_messages(request, self.enforcement, self.shortlist_k)
        response_format = prepared if self.enforcement.decode_constraint is not DecodeConstraint.NONE else None

        with log.timed(step, self.client.model, attempt=1, schema_sha256=schema_hash(prepared)) as sink:
            reply = self.client.invoke(messages, response_format=response_format, strict=self.enforcement.decode_strict)
            sink.append(reply.usage or TokenUsage())

        payload = reply.parsed if reply.parsed is not None else parse_json_answer(reply.text)
        text = reply.text
        if insist:
            payload, text = self._insist(
                payload,
                text,
                schema,
                messages,
                response_format,
                log,
                step=step,
                digest=schema_hash(prepared),
            )
        allowed = set(catalogue)
        selected: dict[str, tuple[str, ...]] = {}
        for entity in _entities_of(payload):
            if not isinstance(entity, dict):
                continue
            key = f"e{len(selected) + 1}"
            names = [n for n in entity.get("candidates") or () if n in allowed]
            selected[key] = tuple(dict.fromkeys(names))[: self.shortlist_k]
            mention = entity.get("mention")
            if isinstance(mention, str) and mention.strip():
                self._mentions[key] = mention.strip()
        return selected, text

    def _insist(
        self,
        payload: Any,
        text: str,
        schema: dict[str, Any],
        messages: list[Any],
        response_format: dict[str, Any] | None,
        log: CallLog,
        *,
        step: str,
        digest: str | None,
    ) -> tuple[Any, str]:
        """Ask once more when the first answer was not an answer.

        gpt-5-nano returns the selection schema itself instead of an instance
        of it on about a third of plan calls, and on none at all when the first
        call asks for values: a single-shot arm has no call whose answer is a
        structure, so there is nothing to echo. Any orchestration whose first
        call asks for a structure inherits that, and it costs the whole cell,
        because the classes the plan did not choose are the classes the later
        steps may not answer with.

        The trigger is both conditions at once: the answer names no entity and
        it fails the schema it was asked for. An answer that names entities
        under a wrapper the schema does not declare is usable and is left
        alone, and an answer that validates and names none is a document with
        nothing in it rather than a failed call.

        The validator's reasons go back verbatim, as they do for an invalid
        extraction, so the retry rate stays a measure of the model and not of
        how the advice was worded.
        """
        from oold.agent.repair import repair_message
        from oold.validation.instance_checks import validate_instance

        if _entities_of(payload):
            return payload, text
        errors = validate_instance(payload, schema).errors
        if not errors:
            return payload, text

        turn = [*list(messages), repair_message(text, errors)]
        with log.timed(step, self.client.model, attempt=2, schema_sha256=digest) as sink:
            reply = self.client.invoke(turn, response_format=response_format, strict=self.enforcement.decode_strict)
            sink.append(reply.usage or TokenUsage())
        retried = reply.parsed if reply.parsed is not None else parse_json_answer(reply.text)
        if retried is None:
            return payload, text
        return retried, reply.text

    def _schema_for(
        self,
        request: ExtractionRequest,
        plan: tuple[PlannedEntity, ...] = (),
        filling: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any] | None, Degradation | None, str | None, list[str]]:
        """The schema this condition sends, and what preparing it cost."""
        needs_schema = (
            self.enforcement.schema_in_prompt or self.enforcement.decode_constraint is not DecodeConstraint.NONE
        )
        if request.schema is None or not needs_schema:
            return None, None, None, []

        # The union is built before the provider transform, not after. Building
        # it after would send an `anyOf` to a profile that rejects one, and the
        # degradation measure would report that nothing was lost because the
        # transform never saw it. An enum is pinned after, because pinning adds
        # values to a slot the transform has already shaped.
        source = request.schema
        if self.enforcement.decode_constraint is DecodeConstraint.JSON_SCHEMA_UNION:
            source = self._pin_union(copy.deepcopy(source), request.branches, request.parents)

        prepared, degradation = prepare(source, self.profile, grounding=self.enforcement.grounding)
        if self.enforcement.decode_constraint is DecodeConstraint.JSON_SCHEMA_ENUM:
            prepared = self._pin_class(prepared)
            prepared = self._pin_units(prepared)

        unpinned: list[str] = []
        # The id slot goes in whatever the decode constraint is, because it
        # belongs to the orchestration and not to the enforcement: an answer
        # stating no id cannot be joined back to the plan, and an arm that
        # only shows its schema still has to ask for one.
        #
        # Asked for with no plan as well, without an enum because there are no
        # planned keys to offer. An answer that names nothing cannot point at
        # anything, so a run with no plan could assert a class and a value and
        # never an edge: one recipe page came back from a single call with 43
        # entities, every one of them correctly typed, not one carrying an id
        # and not a single link between them. An id the schema leaves optional
        # is an id a long answer drops.
        if plan or _entity_shapes(prepared):
            prepared = self._pin_identity(prepared, filling)
        # The reference enums go in where the decoder is engaged and nowhere
        # else, so the decode axis keeps meaning what it means everywhere else,
        # and they need a plan to draw the admissible ids from.
        if plan and self.enforcement.decode_constraint is not DecodeConstraint.NONE:
            prepared, unpinned = self._pin_references(prepared, plan, request.ranges, request.parents)
        return prepared, degradation, schema_hash(prepared), unpinned

    def _pin_class(self, schema: dict[str, Any]) -> dict[str, Any]:
        """Constrain the class slot to the catalogue at decode time.

        Fails loudly when there is no slot to constrain. A silent no-op here
        would make an arm that was meant to be constrained run unconstrained,
        and the result would look like a finding about constraints.
        """
        if not self.enforcement.catalogue:
            return schema
        target = _find_class_property(schema)
        if target is None:
            raise ValueError("the schema has no class property to pin, so the decode-time constraint cannot be applied")
        target["enum"] = list(self.enforcement.catalogue)
        return schema

    def _pin_union(
        self,
        schema: dict[str, Any],
        branches: dict[str, dict[str, Any]] | None,
        parents: dict[str, tuple[str, ...]] | None = None,
    ) -> dict[str, Any]:
        """Replace the entity shape with a union over the offered classes.

        Fails loudly without branches, the same way :meth:`_pin_class` does.
        A union arm that quietly ran unconstrained would be reported as a
        finding about unions.
        """
        if not self.enforcement.catalogue:
            return schema
        if not branches:
            raise ValueError("a union constraint needs one branch per offered class, and the request carried none")
        offered = {name: branches[name] for name in self.enforcement.catalogue if name in branches}
        if not offered:
            raise ValueError("no offered class has a branch, so the union would admit nothing")
        target = _find_entity_items(schema)
        if target is None:
            raise ValueError("the schema has no entity shape to turn into a union")
        # Shared means what no branch defines. Copying every property into
        # every branch is harmless where a class narrows one slot out of three
        # and ruinous where it decides which of five hundred exist: the same
        # union came to 1.5 MB on a corpus whose flat schema is 60 kB.
        narrowed = {name for branch in offered.values() for name in branch}
        shared = {
            name: definition
            for name, definition in (target.get("properties") or {}).items()
            if name not in _CLASS_KEYS and name not in narrowed
        }
        if parents:
            # The offered classes and what they inherit from, and nothing else.
            # A catalogue carries a branch for every class it knows, so sending
            # all of them would ship the ancestry of a hundred classes to
            # constrain twenty-five. The choice stays the offered classes: an
            # ancestor carried only to hold shared properties is not an answer.
            lineage = {name: tuple(values) for name, values in parents.items()}
            needed = set(offered)
            queue = list(needed)
            while queue:
                current = queue.pop()
                for ancestor in lineage.get(current, ()):
                    if ancestor in branches and ancestor not in needed:
                        needed.add(ancestor)
                        queue.append(ancestor)
            union = hierarchy_union(
                {name: branches[name] for name in branches if name in needed},
                {name: values for name, values in lineage.items() if name in needed},
                concrete=tuple(offered),
                required=tuple(target.get("required") or ()),
            )
            if shared:
                union.setdefault("properties", {}).update(shared)
        else:
            union = union_schema(
                offered,
                shared=shared,
                required=tuple(name for name in (target.get("required") or ()) if name not in narrowed),
            )
        target.clear()
        target.update(union)
        return schema

    def _pin_units(self, schema: dict[str, Any]) -> dict[str, Any]:
        """Constrain the unit slot, when the corpus closes it.

        A quantity corpus enumerates the units each kind admits. Pinning the
        class and leaving the unit a free string enforces half of what the
        schema says, and the half left open is the one models get wrong.

        Silent when no unit enumeration was supplied, because a corpus that
        does not close the slot is a condition, not a mistake. That is the
        opposite of :meth:`_pin_class`, which raises: there the catalogue was
        asked for and the slot to put it in was missing.
        """
        if not self.enforcement.unit_catalogue:
            return schema
        target = _find_property(schema, _UNIT_KEYS)
        if target is None:
            raise ValueError("the schema has no unit property to pin, so the unit enumeration cannot be applied")
        target["enum"] = list(self.enforcement.unit_catalogue)
        return schema

    def _pin_identity(self, schema: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
        """Give the answer a slot for the id, required, enumerated where it can be.

        Pinned to the ids this call is for, so one call cannot answer with an
        entity another call is responsible for and have it counted twice. The
        ids are the plan's, so the answer states which planned entity it is
        filling rather than leaving that to be guessed from the order it
        happened to report them in.

        ``keys`` empty asks for an id and offers no enum, which is the case
        with no plan to draw admissible ids from. Required all the same: an
        entity that names itself nothing cannot be pointed at, so an answer
        could carry a class and a value for everything and an edge for
        nothing.

        Fails loudly when there is no entity shape to carry it, the way
        :meth:`_pin_class` does. A plan that cannot be joined to the answer
        would report every edge as dangling and read as a finding about links.
        """
        shapes = _entity_shapes(schema)
        if not shapes:
            raise ValueError("the schema has no entity shape to carry an id, so the plan cannot reach the answer")
        for shape in shapes:
            properties = shape.setdefault("properties", {})
            name = next((key for key in _ID_KEYS if key in properties), _ID_KEYS[0])
            slot = dict(properties.get(name) or {})
            slot["type"] = "string"
            told = (
                "The id this entity was planned under."
                if keys
                else "A short identifier for this entity, so another entity can point at it."
            )
            slot.setdefault("description", told)
            if keys:
                slot["enum"] = list(keys)
            properties[name] = slot
            required = shape.setdefault("required", [])
            if name not in required:
                required.append(name)
        return schema

    def _pin_references(
        self,
        schema: dict[str, Any],
        plan: tuple[PlannedEntity, ...],
        ranges: dict[str, tuple[str, ...]] | None,
        parents: dict[str, tuple[str, ...]] | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Constrain each reference slot to the entities that could fill it.

        A link left as a free string admits a target that is not on the page,
        which costs an invented entity on top of the wrong edge. The candidates
        are the planned entities whose shortlist holds the property's range or
        a class descended from it, so an edge can only reach something the plan
        found.

        A property whose range no planned entity fits is left as the schema
        declares it and named in the return. An empty ``enum`` is not a tighter
        constraint but an unsatisfiable one: the strict subsets reject it
        outright, and one that accepted it would leave a required slot with no
        legal value, so a document whose target went undetected would fail on
        the schema instead of on the edge. Left open, the failure stays where it
        happened, and the name makes it countable.

        A property the prepared schema does not carry is passed over. The
        answer surface can lose one legitimately, by a catalogue trim upstream
        or by a provider's optional-property limit, and a slot that is not
        offered is not a slot left open.

        So is a slot the schema declares as an object with properties of its
        own. That is where an entity is written, not where one is named, and
        an enum of ids would replace the shape holding it with a string: the
        same range read as a link. It is not reported as left open either,
        because a slot that was never a reference is not a reference the pin
        could not reach.
        """
        if not ranges:
            return schema, []
        shapes = _entity_shapes(schema)
        if not shapes:
            raise ValueError("the schema has no entity shape to pin a reference in")

        lineage = {name: tuple(values) for name, values in (parents or {}).items()}
        unpinned: list[str] = []
        for name, admitted in ranges.items():
            carrying = [
                shape
                for shape in shapes
                if name in (shape.get("properties") or {}) and not _holds_an_object(shape["properties"][name])
            ]
            if not carrying:
                continue
            targets = _compatible_ids(plan, admitted, lineage)
            if not targets:
                unpinned.append(name)
                continue
            for shape in carrying:
                properties = shape["properties"]
                declared = properties[name]
                # Null is how a model declines a property under a subset that
                # makes every property required. A pinned slot that dropped it
                # would force an edge out of every entity that has the slot.
                values: list[Any] = list(targets)
                if _accepts_null(declared):
                    values.append(None)
                    kind: Any = ["string", "null"]
                else:
                    kind = "string"
                described = declared.get("description") if isinstance(declared, dict) else None
                pinned: dict[str, Any] = {
                    "type": kind,
                    "enum": values,
                    "description": described or f"The id of the entity {name} points at.",
                }
                # Inside the array where the property takes several values.
                # Replacing the whole slot with a scalar leaves a model that
                # answers a list unconstrained by the enum and in breach of
                # the declared type at once: one recipe filled an array-valued
                # `recipeIngredient` with seventeen ids, none of them in the
                # enum the slot had been narrowed to, and the decode
                # constraint never engaged.
                if isinstance(declared, dict) and declared.get("type") == "array":
                    properties[name] = {**declared, "items": pinned}
                else:
                    properties[name] = pinned
        return schema, unpinned

    def _gate(self, payload: Any) -> tuple[Any, list[str]]:
        """Drop entities whose class is not in the catalogue.

        The filtered result is returned and used. Keeping the corrections and
        discarding the removals is the bug that inflated the predecessor's
        missing-entity count for months.
        """
        allowed = set(self.enforcement.catalogue or ())
        if not allowed:
            return payload, []
        dropped: list[str] = []

        def keep(entity: Any) -> bool:
            if not isinstance(entity, dict):
                return True
            name = _class_of(entity)
            if name is None or name in allowed:
                return True
            suffixed = [a for a in allowed if a.endswith("." + name)]
            if len(suffixed) == 1:
                _set_class(entity, suffixed[0])
                return True
            dropped.append(name)
            return False

        if isinstance(payload, list):
            return [e for e in payload if keep(e)], dropped
        if isinstance(payload, dict):
            for wrapper in ("entities", "instances", "items", "results"):
                if isinstance(payload.get(wrapper), list):
                    payload[wrapper] = [e for e in payload[wrapper] if keep(e)]
                    return payload, dropped
            return (payload if keep(payload) else None), dropped
        return payload, dropped


_CLASS_KEYS = ("type", "@type", "class", "class_path", "schema_path", "kind")

_UNIT_KEYS = ("unit", "units", "unit_symbol", "uom")

_ID_KEYS = ("id", "@id", "entity_id", "key")

_NAME_KEY = "name"

_INSIDE_MARK = "__"


def _named(entity: PlannedEntity) -> str:
    """One planned entity as the fill prompt names it."""
    return f'{entity.key} ("{entity.mention}")' if entity.mention else entity.key


def _is_entity_shape(node: Any) -> bool:
    """Whether this object describes one entity rather than the answer."""
    if not isinstance(node, dict):
        return False
    properties = node.get("properties")
    return isinstance(properties, dict) and any(key in properties for key in _CLASS_KEYS)


def _added(into: Degradation, other: Degradation) -> Degradation:
    """Two degradation reports summed, for a schema prepared in pieces."""
    dropped = dict(into.dropped)
    for keyword, count in other.dropped.items():
        dropped[keyword] = dropped.get(keyword, 0) + count
    return Degradation(
        dropped=dropped,
        refs_inlined=into.refs_inlined + other.refs_inlined,
        recursion_cut=into.recursion_cut + other.recursion_cut,
        made_required=into.made_required + other.made_required,
        constraints_described=into.constraints_described + other.constraints_described,
        semantics_dropped=into.semantics_dropped + other.semantics_dropped,
        keywords_before=into.keywords_before + other.keywords_before,
        keywords_after=into.keywords_after + other.keywords_after,
    )


def _keyed_entities(payload: Any, keys: set[str]) -> list[Any]:
    """The keyed answer read back as the entity list the rest of this expects.

    The key is the id, so it is written into the entity here rather than
    asked for and checked. A key the plan never issued is dropped, which is
    the ownership filter the grouped path runs after the fact.
    """
    if not isinstance(payload, dict):
        return []
    found: list[Any] = []
    for key, value in payload.items():
        if key not in keys or not isinstance(value, dict):
            continue
        found.append({_ID_KEYS[0]: key, **value})
    return found


def _entity_shapes(schema: Any, descend: bool = True) -> list[dict[str, Any]]:
    """Every object an entity may take, one per union branch.

    A union is recognised before the objects inside it, so pinning reaches all
    of its branches. Pinning the first branch alone would constrain one class
    and leave the others open, which reads as a finding about that class.

    An entity shape's own properties are searched too. A schema may put an
    entity where a value goes, which is how a value object is written: the
    address belongs to the person and is serialised inside it. That embedded
    entity carries an id and may point at others, so it needs the same two
    constraints the top-level shape gets. Stopping at the outermost match
    would leave its id unpinned and its reference slots open, and an id the
    plan never issued cannot be joined to anything.

    ``descend`` turns that last part off, for a caller that has to tell an
    outer shape from what is written inside it. A flat list cannot say which
    slot held which object, and the two are not asked the same question: the
    outer one is a planned entity and the inner one is an object standing in
    one of its slots.
    """
    found: list[dict[str, Any]] = []

    def visit(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return
        for combinator in ("anyOf", "oneOf"):
            branches = node.get(combinator)
            if isinstance(branches, list) and any(_is_entity_shape(branch) for branch in branches):
                found.extend(branch for branch in branches if _is_entity_shape(branch))
                for branch in branches:
                    if descend and _is_entity_shape(branch):
                        visit(branch.get("properties"))
                return
        if _is_entity_shape(node):
            found.append(node)
            # Its properties, because one of them may hold another entity.
            # The shape itself is recorded first, so an embedded entity is
            # pinned after the one holding it and never instead of it.
            if descend:
                visit(node.get("properties"))
            return
        for value in node.values():
            visit(value)

    visit(schema)
    return found


def _shape_properties(schema: Any) -> tuple[str, ...]:
    """The property names an entity may carry, in the schema's own order.

    The class slot and the id slot are left out. Neither was ever the property
    step's to choose: the first is what the plan decided and the second is how
    the answer is joined back to it.

    The objects written inside a shape are read too, because a schema may
    declare a class's slots only there: an address written inside a person is
    the one place ``streetAddress`` appears, and a planned address the step
    could not be asked about is one the fill step has nothing to ask for. A name
    inside an object is offered as a dotted path, so what it means is settled
    by where it sits rather than asked separately.
    """
    names: list[str] = []
    for shape in _entity_shapes(schema):
        for name in shape.get("properties") or {}:
            if name not in _CLASS_KEYS and name not in _ID_KEYS and name not in names:
                names.append(name)
    return tuple(names)


def _inner_properties(slot: Any) -> tuple[str, ...]:
    """The property names of the object written into this slot.

    Empty where the slot holds no object, which is how a caller tells a slot
    that carries an entity from one that names it.
    """
    names: list[str] = []
    for shape in _entity_shapes(slot, descend=False):
        for name in shape.get("properties") or {}:
            if name not in _CLASS_KEYS and name not in _ID_KEYS and name not in names:
                names.append(name)
    return tuple(names)


def _paths_within(slot: Any, under: str = "") -> tuple[str, ...]:
    """Every leaf this slot reaches, written as a dotted path.

    A slot holding an object is not a thing a document states; what it holds
    is. Offering the holder leaves the step choosing a container and a second
    round asking what went in it, and that round asked about every object the
    class could hold rather than the ones anything chose. A leaf path says
    both at once: choosing `supply.item` says the document names the thing
    supplied, and that a supply is therefore stated.
    """
    inner = _inner_properties(slot)
    if not inner:
        return (under,) if under else ()
    found: list[str] = []
    for shape in _entity_shapes(slot, descend=False):
        for name, body in (shape.get("properties") or {}).items():
            if name in _CLASS_KEYS or name in _ID_KEYS:
                continue
            path = f"{under}.{name}" if under else name
            for leaf in _paths_within(body, path) or (path,):
                if leaf not in found:
                    found.append(leaf)
    return tuple(found)


def _lineage_first(classes: tuple[str, ...], lineage: dict[str, tuple[str, ...]]) -> list[str]:
    """These classes and everything they inherit from, ancestors first.

    A class that redefines a property it inherits has to win over the class it
    inherits it from, so the ancestor is applied before it.
    """
    order: list[str] = []

    def walk(name: str, seen: frozenset[str]) -> None:
        if name in seen:
            return
        for parent in lineage.get(name, ()):
            walk(parent, seen | {name})
        if name not in order:
            order.append(name)

    for name in classes:
        walk(name, frozenset())
    return order


def _declared_slots(
    schema: Any,
    branches: dict[str, dict[str, Any]] | None,
    classes: tuple[str, ...],
    lineage: dict[str, tuple[str, ...]],
) -> dict[str, Any]:
    """Every slot these classes offer, assembled as the extract call assembles it.

    The flat answer shape first and the branch over it, which is the order
    :meth:`ExtractionAgent._keyed_extract` merges them in: the shape holds one
    definition per property name over every class at once, and the branch is
    what this class narrows that name to.
    """
    shapes = _entity_shapes(schema, descend=False)
    found: dict[str, Any] = dict(shapes[0].get("properties") or {}) if shapes else {}
    for name in _lineage_first(classes, lineage) if branches else ():
        found.update((branches or {}).get(name) or {})
    return found


def _required_properties(schema: Any) -> set[str]:
    """Every property an entity shape requires, which a trim keeps.

    A required property is not the property step's to remove. Dropping it
    leaves a name in ``required`` with nothing to satisfy it, and a provider
    subset that rewrites ``required`` from ``properties`` would instead make
    the answer legal without it, so the same trim would mean two things.
    """
    names: set[str] = set()
    for shape in _entity_shapes(schema):
        required = shape.get("required")
        if isinstance(required, list):
            names.update(name for name in required if isinstance(name, str))
    return names


def _admitted_properties(
    classes: tuple[str, ...],
    branches: dict[str, dict[str, Any]] | None,
    lineage: dict[str, tuple[str, ...]],
) -> set[str]:
    """Everything the classes on a shortlist declare or inherit.

    Empty when the corpus declares no branches, which the caller reads as no
    narrowing rather than as no properties.
    """
    if not branches:
        return set()
    found: set[str] = set()
    for name in classes:
        seen: set[str] = set()
        queue = [name]
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            found.update(branches.get(current) or {})
            queue.extend(lineage.get(current, ()))
    return found


def _trim_properties(
    schema: dict[str, Any] | None,
    keep: set[str],
    inside: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, Any] | None:
    """The answer shape with the slots the property step left out removed,
    and the ones it kept made required.

    Required because the property step has already answered the question the
    fill step would otherwise be left to decide again. It was asked which
    properties the document states a value for and it named these, so a fill
    call that may omit them asks the same question twice and takes the second
    answer. Under a grammar the second answer is the cheap one: with only the
    class and id slots required, the shortest valid entity is the empty one,
    and claude-haiku-4-5 answered `{"type": "Recipe", "id": "e1"}` to a call
    whose instruction named five properties and whose link slots were pinned
    to the right targets, then twenty supplies carrying neither the name it
    had chosen nor anything else.

    The cost is the one the property step's own instruction already states: a
    property named here and absent from the document has to be invented or
    left empty. That is the trade the step is told it is making, and it is
    the trade that makes a chosen property mean something.

    ``inside`` narrows the object standing in a slot the same way, under the
    names chosen for that object. Without it an embedded object keeps every
    slot its class declares, which no step ever chose.

    Keyed by the slot and never taken from ``keep``. A name the holder chose
    says nothing about what the object written inside it states, and the two
    vocabularies overlap: a Recipe choosing ``description`` would otherwise
    require a description of the quantity in its yield.

    Left out entirely, nothing inside is narrowed. A caller that names the
    top-level properties has said nothing about what an object written inside
    one carries, and reading that silence as "none of them" would empty the
    object rather than leave it alone. A slot absent from a supplied map is
    narrowed to nothing, because that map is an answer about every slot.
    """
    if schema is None:
        return None
    trimmed = copy.deepcopy(schema)
    for shape in _entity_shapes(trimmed, descend=False):
        properties = shape.get("properties") or {}
        kept: dict[str, Any] = {}
        for name, definition in properties.items():
            if name in _CLASS_KEYS or name in _ID_KEYS:
                kept[name] = definition
            elif name in keep:
                kept[name] = definition
                if inside is not None:
                    _narrow_embedded(definition, set(inside.get(name, ())))
        shape["properties"] = kept
        already = shape.get("required") or []
        shape["required"] = list(dict.fromkeys([*already, *(name for name in kept if name in keep)]))
    return trimmed


def _narrow_embedded(slot: Any, keep: set[str]) -> None:
    """Narrow every object written into this slot, in place.

    The class slot survives whatever is kept, because it is what the embedded
    object's class is graded against and no step was ever asked about it.

    ``keep`` holds what to keep under this slot, as paths: `item` and
    `requiredQuantity.value`. One flat set matched against every depth kept
    nothing at either: the slot is named `requiredQuantity` and the set holds
    `requiredQuantity.value`, so the quantity was dropped from the shape
    although the step had asked for it, and a recipe told to record how much
    of an ingredient it needs was sent a supply with nowhere to put it. Each
    level is matched against the segment belonging to it and re-based for the
    one below.
    """
    here = {path.split(".", 1)[0] for path in keep}
    below: dict[str, set[str]] = {}
    for path in keep:
        head, _, rest = path.partition(".")
        if rest:
            below.setdefault(head, set()).add(rest)
    for shape in _objects_at(slot):
        properties = shape.get("properties") or {}
        shape["properties"] = {
            name: (_narrowed_slot(definition, below[name]) if name in below else definition)
            for name, definition in properties.items()
            if name in here or name in _CLASS_KEYS or name in _ID_KEYS
        }


def _objects_at(slot: Any) -> list[dict[str, Any]]:
    """Every object this slot writes, through arrays and unions, one level.

    Not :func:`_entity_shapes`, which reads an object as an entity and so
    passes over one with no class slot: a `QuantitativeValue` written inside
    a supply carries a value and a unit and nothing that names a class, and
    narrowing has to reach it all the same.
    """
    if isinstance(slot, list):
        return [found for item in slot for found in _objects_at(item)]
    if not isinstance(slot, dict):
        return []
    if isinstance(slot.get("properties"), dict):
        return [slot]
    return [found for key in ("items", "anyOf", "oneOf") if key in slot for found in _objects_at(slot[key])]


def _narrowed_slot(definition: Any, keep: set[str]) -> Any:
    """One slot, with whatever object is written into it narrowed to ``keep``.

    A copy where there is something to narrow, because the branches belong to
    the request and every group narrows them again to its own answer.

    Nothing kept is made required. Whether a document states a property of an
    object is a claim about one of them, and the objects do not exist until
    the answer does: a page giving a quantity for one ingredient and not the
    next would have to invent the second. Both subsets leave a per-object way
    out, null where every property is made required and absence where they
    are not.
    """
    if not _holds_an_object(definition):
        return definition
    copied = copy.deepcopy(definition)
    _narrow_embedded(copied, keep)
    return copied


def _trim_branches(
    branches: dict[str, dict[str, Any]] | None,
    keep: set[str],
    inside: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """The union branches, narrowed the way the answer shape was.

    Trimmed together or not at all. A branch still declaring a property the
    answer shape no longer carries would put that property back on the union
    arm alone, and the difference between the arms would be a difference in
    what each was asked for.

    Which is why ``inside`` is here too, read as :func:`_trim_properties`
    reads it. The branch is what the extract call takes an embedded object's
    body from, so a branch narrowed at the top level and left whole underneath
    puts the full declared object back over the answer shape's trimmed one.
    """
    if not branches:
        return branches
    return {
        name: {
            prop: definition if inside is None else _narrowed_slot(definition, set(inside.get(prop, ())))
            for prop, definition in properties.items()
            if prop in keep
        }
        for name, properties in branches.items()
    }


def _misfiled(value: Any, offered: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """The classes an answer keyed itself by that were never offered.

    A dict naming only classes outside the offer reads as an answer to a
    question nobody asked, and :func:`_per_class` then falls back to reading
    the whole object as one list, which a dict never is. The entity ends up
    stating nothing, the extract call demands nothing of it, and no counter
    moves. Recorded so a trace can show it.
    """
    if not isinstance(value, dict) or any(cls in value for cls in offered):
        return ()
    return tuple(sorted(str(key) for key in value))


def _per_class(value: Any, offered: dict[str, tuple[str, ...]]) -> dict[str, list[Any]]:
    """One entity's answer, read as a list per class it could be."""
    if isinstance(value, dict) and any(cls in value for cls in offered):
        return {cls: _stated_properties(value.get(cls)) for cls in offered}
    stated = _stated_properties(value)
    return dict.fromkeys(offered, stated)


def _fillable_of(
    payload: Any, available: dict[str, dict[str, tuple[str, ...]]]
) -> tuple[dict[str, dict[str, list[Any]]], dict[str, tuple[str, ...]]]:
    """The property lists in an answer, whatever the model called the wrapper.

    One list per class the entity could be. An answer that gives a bare list
    under the entity, which is what a model asked the old way returns, is read
    as that list for every class it was offered: the step said what the
    document fills and did not say which class it meant, and reading it as
    nothing would lose an answer that is merely in the previous shape.

    The declared wrapper first, then a lone key holding an object, then the
    answer itself. The same allowance :func:`_entities_of` makes, and for the
    same observation: giving a schema a title stopped one provider rejecting it
    and started another answering under that title.

    Returns the answer and, beside it, the classes each entity keyed itself by
    that were never offered, which is the one reading that loses everything
    without moving a counter.
    """
    if not isinstance(payload, dict):
        return {}, {}
    candidates: list[dict[str, Any]] = []
    inner = payload.get("fillable")
    if isinstance(inner, dict):
        candidates.append(inner)
    elif len(payload) == 1:
        only = next(iter(payload.values()))
        if isinstance(only, dict):
            candidates.append(only)
    candidates.append(payload)
    for candidate in candidates:
        taken = {key: value for key, value in candidate.items() if key in available and isinstance(value, (list, dict))}
        found = {key: _per_class(value, available[key]) for key, value in taken.items()}
        found = {key: value for key, value in found.items() if value is not None}
        if found:
            misfiled = {key: names for key, value in taken.items() if (names := _misfiled(value, available[key]))}
            return found, misfiled
    return {}, {}


_REFUSALS = (
    "too large",
    "too complex",
    "too many",
    "exceeds the maximum",
    "expected at most",
    # Two hosts refuse a schema by answering HTTP 200 with an empty `choices`
    # array and a fabricated usage of one token each way. There is no error to
    # read, so the refusal arrives as whatever the client makes of an answer
    # that is not there, and a runner files it as a dead deployment:
    # llama-3.3-70b-instruct was written off here on exactly that reading and
    # answers a 600-property schema in 104 seconds.
    "no choices",
)


def _refused_to_compile(error: Exception) -> bool:
    """Whether a provider rejected the grammar rather than the request.

    Matched on the message because none of them carry a code for it. The
    strings seen so far: `The compiled grammar is too large`, `Schema is too
    complex for compilation`, `Schema is too complex.` and OpenAI's `Expected
    at most 1000 enum values`.
    """
    said = str(error).lower()
    return any(phrase in said for phrase in _REFUSALS)


def _reachable_defs(names: set[str], defs: dict[str, Any]) -> set[str]:
    """The definitions a batch needs, following references between them.

    A hoisted body is referenced from inside another definition rather than
    from a key, so narrowing a batch by its keys alone drops it and the
    provider refuses the batch for a reference to something not in the
    schema.
    """
    found = set(names)
    queue = list(found)
    while queue:
        current = queue.pop()
        body = defs.get(current)
        if body is None:
            continue
        for name in _refs_within(body):
            if name not in found:
                found.add(name)
                queue.append(name)
    return found


def _hoisted(defs: dict[str, Any]) -> dict[str, Any]:
    """Each object body several definitions repeat, written once and referenced.

    The class definitions are already shared through ``$defs`` and what they
    hold is not, so the grammar carries an embedded object once per class able
    to hold it: a quantity of a few hundred bytes cost over a kilobyte across
    three definitions of one recipe page.

    Only a body nested inside a definition, never a definition itself. A class
    definition is an object with properties like any other, so hoisting on
    shape alone leaves a ``$defs`` entry that is nothing but a ``$ref`` to
    another, which OpenAI rejects as not a valid JSON Schema.

    Compared as serialised text, so two bodies differing anywhere stay apart.
    The same slot pinned to different ids is a different grammar, and sharing
    it would offer one entity's slot the targets of another's.

    A body is replaced wherever it stands and never descended into, so the one
    copy in ``$defs`` keeps whatever it holds. The result is referenced from
    inside a definition rather than from a key, which is what
    :func:`_reachable_defs` is for.
    """
    counted: dict[str, int] = {}
    for body in defs.values():
        for node in _objects_within(body):
            text = json.dumps(node, sort_keys=True)
            counted[text] = counted.get(text, 0) + 1
    repeated = sorted(text for text, count in counted.items() if count > 1)
    if not repeated:
        return defs
    shared = {text: f"shared{number}" for number, text in enumerate(repeated, 1)}
    hoisted = {name: _referencing(body, shared) for name, body in defs.items()}
    for text, identifier in shared.items():
        hoisted[identifier] = json.loads(text)
    return hoisted


def _objects_within(node: Any, root: bool = True) -> list[Any]:
    """Every object body standing inside this one, at any depth.

    The node it is called on is never one of them: see :func:`_hoisted` for
    what happens to a definition that hoists itself.
    """
    found: list[Any] = []
    if isinstance(node, dict):
        if not root and node.get("type") == "object" and node.get("properties"):
            found.append(node)
        for value in node.values():
            found.extend(_objects_within(value, root=False))
    elif isinstance(node, list):
        for value in node:
            found.extend(_objects_within(value, root=False))
    return found


def _referencing(node: Any, shared: dict[str, str], root: bool = True) -> Any:
    """This definition with every hoisted body replaced by a reference to it."""
    if isinstance(node, dict):
        if not root:
            identifier = shared.get(json.dumps(node, sort_keys=True))
            if identifier is not None:
                return {"$ref": f"#/$defs/{identifier}"}
        return {key: _referencing(value, shared, root=False) for key, value in node.items()}
    if isinstance(node, list):
        return [_referencing(value, shared, root=False) for value in node]
    return node


def _refs_within(node: Any) -> set[str]:
    """Every definition a subschema names, at any depth."""
    if isinstance(node, dict):
        found = set()
        if isinstance(node.get("$ref"), str):
            found.add(node["$ref"].rsplit("/", 1)[-1])
        for value in node.values():
            found |= _refs_within(value)
        return found
    if isinstance(node, list):
        found = set()
        for value in node:
            found |= _refs_within(value)
        return found
    return set()


def _referenced(reference: Any) -> set[str]:
    """The definitions one key reaches, through a ref or a choice of them."""
    if not isinstance(reference, dict):
        return set()
    arms = reference.get("anyOf") or reference.get("oneOf") or [reference]
    return {str(arm["$ref"]).rsplit("/", 1)[-1] for arm in arms if isinstance(arm, dict) and "$ref" in arm}


def _by_class(properties: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The keys grouped by the class their definition is for.

    One call per class rather than one for the whole plan. Entities of a class
    share its cheap definitions and entities of different classes do not, so
    one request carries every class's grammar at once: on one recipe page that
    was seventeen definitions, nine of them one to three kilobytes and most
    serving a single key, where the largest class on its own is a third of the
    whole. The definitions differ within a class too, because each entity was
    asked for what it chose, and splitting distributes those rather than
    merging them: merging would offer an entity a property it did not choose.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for key, reference in properties.items():
        names = sorted(_referenced(reference))
        grouped.setdefault(names[0].split("__")[0] if names else "", {})[key] = reference
    return grouped


def _grammar_cost(definition: dict[str, Any]) -> int:
    """What one entity's shape costs the compiler, roughly.

    A slot pinned to nineteen ids is nineteen alternatives, not one property,
    so counting properties misses where the cost is: the definitions that
    broke a request were narrow and reached wide enumerations.
    """
    cost = 0
    for slot in (definition.get("properties") or {}).values():
        inner = slot.get("items", slot) if isinstance(slot, dict) else {}
        cost += max(1, len(inner.get("enum") or ())) if isinstance(inner, dict) else 1
    return max(1, cost)


def _within_budget(properties: dict[str, Any], priced: dict[str, int], budget: int | None) -> list[dict[str, Any]]:
    """The keys split into requests the provider will compile, greedily."""
    if budget is None:
        return [properties]
    batches: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    spent = 0
    for key, reference in properties.items():
        cost = max((priced.get(name, 1) for name in _referenced(reference)), default=1)
        if current and spent + cost > budget:
            batches.append(current)
            current, spent = {}, 0
        current[key] = reference
        spent += cost
    if current:
        batches.append(current)
    return batches or [properties]


def _offered_names(per_class: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """What one entity's offer costs the compiler, counted once per name.

    A name two candidate classes both declare is one slot in the enumeration
    and not two. Summed per class instead, an entity offered the same sixteen
    properties as either of two classes was charged thirty-two, which halves
    the budget and splits a request that would have compiled.
    """
    return tuple(dict.fromkeys(name for names in per_class.values() for name in names))


def _batched(subset: dict[str, dict[str, tuple[str, ...]]], size: int) -> list[dict[str, dict[str, tuple[str, ...]]]]:
    """One class's entities split into requests the provider will compile."""
    keys = list(subset)
    return [{key: subset[key] for key in keys[at : at + size]} for at in range(0, len(keys), size)] or [subset]


def _packed(
    subset: dict[str, dict[str, tuple[str, ...]]], budget: int | None
) -> list[dict[str, dict[str, tuple[str, ...]]]]:
    """Keys offering different property sets, filled into as few requests as fit.

    The compiler charges for the product of keys and the names each one
    offers, and that product is one sum over the whole request rather than one
    per set, which is what :attr:`ProviderProfile.max_enumerated_slots`
    measures. So keys that ask unrelated questions may still share a call as
    long as the sum stays under it.

    Ordered by the property set, so two keys offering the same names land
    together and share the one definition :func:`property_schema` writes for
    them.
    """
    if not subset:
        return []
    if budget is None:
        return [subset]
    batches: list[dict[str, dict[str, tuple[str, ...]]]] = []
    current: dict[str, dict[str, tuple[str, ...]]] = {}
    spent = 0
    for key, names in sorted(subset.items(), key=lambda item: (_offered_names(item[1]), item[0])):
        cost = len(_offered_names(names)) or 1
        if current and spent + cost > budget:
            batches.append(current)
            current, spent = {}, 0
        current[key] = names
        spent += cost
    if current:
        batches.append(current)
    return batches


def _stated_properties(answered: Any) -> list[Any] | None:
    """One entity's answer as a list of names, whichever form it came in.

    The flag form answers an object of booleans, one per property, so the
    names are the keys it marked true. Read here rather than at the call site
    so the rest of the step sees one shape and the form stays a question
    about what was asked, not about what the answer means.
    """
    if isinstance(answered, list):
        return answered
    if isinstance(answered, dict):
        return [name for name, stated in answered.items() if stated is True]
    return None


def _named_in(answered: Any) -> set[str]:
    """The property names in one entity's answer.

    Each item is the property and the words the document states it in. The
    quotation is not read: it is asked for so the step has to point at the
    text, and reading it would make an unvalidated string part of the answer.

    A bare name is still accepted, because a model that answers the older
    shape has answered the question.
    """
    found: set[str] = set()
    for item in answered if isinstance(answered, list) else ():
        if isinstance(item, str):
            found.add(item)
        elif isinstance(item, dict) and isinstance(item.get("property"), str):
            found.add(item["property"])
    return found


def _accepts_null(slot: Any) -> bool:
    """Whether a prepared slot was left able to say nothing."""
    if not isinstance(slot, dict):
        return False
    declared = slot.get("type")
    return "null" in (declared if isinstance(declared, list) else [declared])


def _entity_id(entity: Any) -> str | None:
    """The id an answered entity states, whatever key it put it under."""
    if not isinstance(entity, dict):
        return None
    for key in _ID_KEYS:
        value = entity.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _emitted_ids(node: Any) -> set[str]:
    """Every id the answer states, wherever in it the entity was written."""
    if isinstance(node, list):
        return {found for item in node for found in _emitted_ids(item)}
    if not isinstance(node, dict):
        return set()
    found = {stated} if (stated := _entity_id(node)) is not None else set()
    for value in node.values():
        found |= _emitted_ids(value)
    return found


def _descends(name: str, admitted: set[str], lineage: dict[str, tuple[str, ...]]) -> bool:
    """Whether a class is one of these or inherits from one."""
    seen: set[str] = set()
    queue = [name]
    while queue:
        current = queue.pop()
        if current in admitted:
            return True
        if current in seen:
            continue
        seen.add(current)
        queue.extend(lineage.get(current, ()))
    return False


def _with_implied_links(
    answered: dict[str, dict[str, tuple[str, ...]]],
    available: dict[str, dict[str, tuple[str, ...]]],
    request: ExtractionRequest,
    plan: tuple[PlannedEntity, ...],
) -> dict[str, dict[str, tuple[str, ...]]]:
    """An object's links come with anything chosen inside it.

    A reified relation says nothing without the end it is about. Asked which
    properties a recipe states, the step chose `supply.requiredQuantity.value`
    and `supply.requiredQuantity.unitText` and not `supply.item`: how much,
    with no word for what. The fill schema was then narrowed to exactly that,
    so the slot that could have carried the pairing was not in the grammar,
    and the step that had the pairing wrote it into whichever string slot was
    left, moving to the next one each time one was taken away. 72 of 120
    supplies over thirty documents, with 68 keys found in a name or a url.

    So it is settled here rather than asked. Every prefix of a chosen path
    names an object it was chosen inside, and a link that object declares is
    added, provided the plan holds something its range admits: a link that
    reaches nothing on this page is not what the amount is about either.
    """
    reach = _reachable_by(plan, request)
    found: dict[str, dict[str, tuple[str, ...]]] = {}
    for key, per_class in answered.items():
        held_classes: dict[str, tuple[str, ...]] = {}
        for cls, paths in per_class.items():
            held = list(paths)
            offered = (available.get(key) or {}).get(cls, ())
            # Ordered, not a set: the result is part of the key the extract
            # groups by, so a set's iteration order makes two identical runs
            # group differently and send a different number of calls.
            for under in dict.fromkeys(prefix for path in paths for prefix in _prefixes(path)):
                for other in offered:
                    if not other.startswith(f"{under}.") or "." in other[len(under) + 1 :]:
                        continue
                    if reach.get(other.rsplit(".", 1)[-1]) and other not in held:
                        held.append(other)
            held_classes[cls] = tuple(held)
        found[key] = held_classes
    return found


def _prefixes(path: str) -> tuple[str, ...]:
    """Every object a dotted path was chosen inside, outermost first."""
    parts = path.split(".")[:-1]
    return tuple(".".join(parts[: n + 1]) for n in range(len(parts)))


def _readings(
    request: ExtractionRequest,
    plan: tuple[PlannedEntity, ...],
    available: dict[str, dict[str, tuple[str, ...]]],
) -> dict[str, dict[str, str]]:
    """Per planned entity, how each path it is offered reads.

    Every path gets one. A path was given the entities it could reach only
    where the map happened to be keyed by its name, so `material` advertised
    twenty-one ingredients and `supply.item`, which reaches the same twenty
    one, advertised nothing. Inside is not a lesser place for a property to
    be, and neither is further along a path.

    Per entity, because the same name is not the same declaration for two of
    them. A recipe's `recipeInstructions` holds a list with an order and an
    element, and elsewhere in the same schema the name takes a string; read
    from one table built over the whole plan, whichever entity was walked
    last decided how it read for all of them, and the list was described as
    a string to the entity that had the list.
    """
    reach = _reachable_by(plan, request)
    lineage = {name: tuple(values) for name, values in (request.parents or {}).items()}
    found: dict[str, dict[str, str]] = {}
    for entity in plan:
        paths = tuple(dict.fromkeys(name for names in (available.get(entity.key) or {}).values() for name in names))
        if not paths:
            continue
        slots = _declared_slots(request.schema, request.branches, entity.classes, lineage)
        found[entity.key] = {path: _reads_as(_slot_at(slots, path), path.rsplit(".", 1)[-1], reach) for path in paths}
    return found


def _slot_at(slots: dict[str, Any], path: str) -> Any:
    """The declaration a dotted path arrives at, or None.

    Walked the way :func:`_paths_within` builds the path, through every branch
    of a union rather than through one object. An object a slot takes may be
    declared as a choice between classes, and reading only the first arm's
    properties made the walk end early: 326 of 6,292 offered paths arrived
    with no declaration and so were described as taking a `value`, among them
    `recipeInstructions.itemListOrder`, which declares an enum of three.
    """
    here: Any = slots.get(path.split(".", 1)[0])
    for step in path.split(".")[1:]:
        found = None
        for shape in _entity_shapes(here, descend=False):
            found = (shape.get("properties") or {}).get(step)
            if found is not None:
                break
        if found is None:
            return None
        here = found
    return here


def _object_within(slot: Any) -> dict[str, Any] | None:
    """The object a slot holds, through an array wrapper, or None."""
    if not isinstance(slot, dict):
        return None
    inner = slot.get("items", slot)
    return inner if isinstance(inner, dict) and isinstance(inner.get("properties"), dict) else None


def _reads_as(body: Any, name: str, reach: dict[str, tuple[str, ...]]) -> str:
    """How one property of an embedded object should be read."""
    held = _object_within(body)
    if held is not None:
        carried = [key for key in held["properties"] if key not in (*_CLASS_KEYS, *_ID_KEYS)]
        return f"holds an object with {', '.join(carried)}" if carried else "holds an object"
    if name in reach:
        targets = ", ".join(reach[name])
        return f"points at {targets}" if targets else "points at nothing in this plan"
    inner = body.get("items", body) if isinstance(body, dict) else {}
    kind = inner.get("type") if isinstance(inner, dict) else None
    if isinstance(kind, list):
        kind = next((one for one in kind if one != "null"), None)
    return str(kind or "value")


def _reachable_by(plan: tuple[PlannedEntity, ...], request: ExtractionRequest) -> dict[str, tuple[str, ...]]:
    """Per node-valued property, the planned entities its range admits.

    The same question :func:`_compatible_ids` answers for the fill step, asked
    one step earlier so the step choosing properties can see it. Keyed by
    property name alone, which is how ``request.ranges`` is keyed: what a
    reference slot may hold is settled by the range and the plan, not by the
    class that happens to declare the property.
    """
    if not plan or not request.ranges:
        return {}
    lineage = request.parents or {}
    return {name: _compatible_ids(plan, ranges, lineage) for name, ranges in request.ranges.items()}


def _compatible_ids(
    plan: tuple[PlannedEntity, ...],
    ranges: tuple[str, ...],
    lineage: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """The planned entities a property with this range may point at.

    A shortlist counts when any class on it fits, because the fill step has
    not committed to one yet and offering only the first would rule out a
    target the second call may well answer with.
    """
    admitted = set(ranges)
    return tuple(
        dict.fromkeys(
            entity.key for entity in plan if any(_descends(name, admitted, lineage) for name in entity.classes)
        )
    )


def _holds_an_object(slot: Any) -> bool:
    """Whether a slot is where an entity is written rather than named.

    An object with properties of its own is the one shape a value can be
    written into. A bare ``{"type": "object"}``, which is how a plain link is
    declared, carries no key to write anything under, and a string or an IRI
    names a thing written somewhere else. The array wrapper and a union of
    shapes are looked through, because a property that takes several values
    and one that takes one are the same property.
    """
    if isinstance(slot, list):
        return any(_holds_an_object(item) for item in slot)
    if not isinstance(slot, dict):
        return False
    properties = slot.get("properties")
    if isinstance(properties, dict) and properties:
        return True
    return any(_holds_an_object(slot[keyword]) for keyword in ("items", "anyOf", "oneOf") if keyword in slot)


def _embedded_properties(schema: Any) -> set[str]:
    """The slots the answer shape offers as an embedding.

    Read from the shape the call is answering and not from a second input, so
    a corpus that declares a property as an object gets the embedding rule and
    one that declares the same property as a link does not, without either
    having to say which it meant twice.
    """
    names: set[str] = set()
    for shape in _entity_shapes(schema):
        for name, slot in (shape.get("properties") or {}).items():
            if name not in _CLASS_KEYS and name not in _ID_KEYS and _holds_an_object(slot):
                names.add(name)
    return names


def _absorbed_by(
    schema: Any,
    plan: tuple[PlannedEntity, ...],
    chosen: dict[str, tuple[str, ...]],
    ranges: dict[str, tuple[str, ...]] | None,
    parents: dict[str, tuple[str, ...]] | None,
) -> dict[str, str]:
    """Which planned entities a chosen embedding writes inside another.

    The property step is offered the object-valued slots beside the link ones
    and does not take them: asked about "Andrea lives at Hauptstrasse 1,
    Berlin" with a catalogue holding ``PostalAddress``, claude-haiku-4-5
    chooses ``homeLocation``, ``workLocation`` and ``worksFor`` over
    ``address``. The plan has already made the address an entity of its own and
    the fill step is told to report every planned entity under the id given, so
    choosing ``address`` would mean reporting the same thing twice and the step
    takes the link. Offered a catalogue in which no separate address can be
    planned, the same model fills ``address`` with a nested object first time.

    So the choice is made to cost what it says: an entity a chosen embedding
    can absorb stops being a sibling and is written inside its holder. Which
    entities a property can absorb is the test :func:`_pin_references` applies
    to a link, because it is the same question asked of the same ranges, and a
    second version of that rule would be a second answer to it.

    An entity more than one holder could absorb, or none, stays where the plan
    put it. So does one whose holder it would itself absorb, which is two
    properties pointing at each other and not a chain: ``worksFor`` embedding
    an ``Organization`` while ``employee`` embeds a ``Person`` would otherwise
    put each inside the other and leave the answer with nothing at the top
    level. Which of two readings the document meant is a question the document
    already answered, and the pipeline would be inventing an answer to it.
    """
    embedding = _embedded_properties(schema)
    if not embedding or not ranges:
        return {}
    lineage = {name: tuple(values) for name, values in (parents or {}).items()}
    holders: dict[str, set[str]] = {}
    for entity in plan:
        for name in chosen.get(entity.key, ()):
            if name not in embedding:
                continue
            for target in _compatible_ids(plan, ranges.get(name, ()), lineage):
                if target != entity.key:
                    holders.setdefault(target, set()).add(entity.key)
    settled = {key: next(iter(owners)) for key, owners in holders.items() if len(owners) == 1}
    circular = _circular(settled)
    return {key: holder for key, holder in settled.items() if key not in circular}


def _circular(holders: dict[str, str]) -> set[str]:
    """The entities whose chain of holders arrives back where it started."""
    found: set[str] = set()
    for key in holders:
        walked: list[str] = []
        current: str | None = key
        while current is not None and current not in walked:
            walked.append(current)
            current = holders.get(current)
        if current is not None:
            found.update(walked[walked.index(current) :])
    return found


def _holding_objects(request: ExtractionRequest) -> set[str]:
    """Every slot an object may be written into, from the shape or a branch.

    Both, because a branch may narrow a property to an object the flat answer
    shape declares as something else, and a slot missed here is one nothing
    narrows.
    """
    found = _embedded_properties(request.schema)
    for branch in (request.branches or {}).values():
        found |= {
            name
            for name, slot in branch.items()
            if name not in _CLASS_KEYS and name not in _ID_KEYS and _holds_an_object(slot)
        }
    return found


def _within(
    chose: tuple[tuple[str, tuple[str, ...]], ...],
    held: tuple[str, ...],
    holding: set[str],
) -> dict[str, tuple[str, ...]]:
    """What each embedded slot keeps inside it, for one extract call.

    The names the property step chose for the object standing there, plus
    whatever an absorbed entity fills. Which slot absorbed it is not recorded,
    so those names go to every slot that can hold an object: see
    :func:`_absorbed_by` for why only one of them can have, and
    :func:`_inside` for why leaving them out empties the object the holder was
    told to write.

    Every such slot is in the answer, including the ones nothing was chosen
    for. The map is read as the step's answer about all of them, so a slot
    left out of it would be left alone rather than emptied.
    """
    chosen = dict(chose)
    return {slot: tuple(dict.fromkeys((*held, *chosen.get(slot, ())))) for slot in holding | set(chosen)}


def _inside(absorbed: dict[str, str], filling: dict[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    """The properties each holder's call fills on the entities it absorbs.

    The trim is applied to every shape in the answer, the embedded one
    included, so a holder's call that kept only the holder's own properties
    would leave the absorbed entity with an id and a class and no slot to
    write its value into, which is the state absorbing it was meant to end.
    """
    held: dict[str, tuple[str, ...]] = {}
    for key, holder in absorbed.items():
        held[holder] = tuple(dict.fromkeys(held.get(holder, ()) + filling.get(key, ())))
    return held


def _edges_of(
    entities: list[Any],
    ranges: dict[str, tuple[str, ...]] | None,
) -> tuple[list[Edge], list[Edge]]:
    """Every edge the answer asserted, and the ones reaching nothing.

    Read from the entities that state an id. One that states none is not in
    the plan and its links have no source to hang from; the id slot is
    required and enumerated, so an answer without one is a decode failure
    already and is reported as that rather than twice.

    What counts as emitted includes the ids written inside another entity. An
    entity an embedding absorbed was reported, under the id it was planned
    under, and reading the top level alone would call every edge reaching it a
    miss.

    So is what an embedded object states. The object is where an entity is
    written, and an entity written in place points at others: a supply names
    the product it is a quantity of. Reading the top level alone would leave
    that product with nothing pointing at it in the record while the answer
    points at it.
    """
    if not ranges:
        return [], []
    emitted = _emitted_ids(entities)
    links: list[Edge] = []
    dangling: list[Edge] = []
    for entity in entities:
        for source, node in _stated_objects(entity):
            for name in ranges:
                value = node.get(name)
                for item in value if isinstance(value, list) else [value]:
                    if not isinstance(item, str) or not item.strip():
                        continue
                    edge = Edge(source=source, prop=name, target=item.strip())
                    links.append(edge)
                    if edge.target not in emitted:
                        dangling.append(edge)
    return links, dangling


def _stated_objects(node: Any, source: str | None = None) -> list[tuple[str, dict[str, Any]]]:
    """Each object an answered entity holds, with the id an edge from it starts at.

    Its own id, and only its own. An object that states none states no edge
    either: whatever it points at, it points at from itself, and the holder
    is not where that arrow starts.

    Read the other way, as it was, every link inside an embedded object was
    asserted a second time from the entity holding it. A `HowToSupply` is
    written inside a `HowTo` and carries no id, because the fill step mints
    none for an embedded object, so `supply.item` came back as both
    `supply -> Flour`, which the answer says, and `HowTo -> Flour`, which it
    does not and which no branch of the schema admits. One recipe drew each
    `item` and each `required_quantity` twice, and where a supply named the
    procedure itself the second copy was a self-loop, `Cake -> item -> Cake`.

    An embedded object is given the id the reader will reify it under,
    ``<holder>-<property>-<index>``, counting from one and counting a lone
    object as the first. Dropping it entirely instead left the record unable
    to tell a model that asserted three correct links from one that asserted
    none: both came back with no links at all, because the only thing stating
    them was an object with no id.

    Only a string-valued property becomes an edge, so minting a name for an
    object the reader folds into a scalar rather than into an entity adds
    nothing: a quantity written in place is not a reference and is not read
    as one here either.
    """
    found: list[tuple[str, dict[str, Any]]] = []
    if not isinstance(node, dict):
        return found
    here = _entity_id(node) or source
    if here is None:
        return found
    found.append((here, node))
    for prop, value in node.items():
        items = value if isinstance(value, list) else [value]
        for index, item in enumerate(items, start=1):
            if isinstance(item, dict):
                found.extend(_stated_objects(item, f"{here}-{prop}-{index}"))
    return found


def _class_of(entity: dict[str, Any]) -> str | None:
    for key in _CLASS_KEYS:
        value = entity.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list) and value and isinstance(value[0], str):
            return value[0].strip()
    return None


def _set_class(entity: dict[str, Any], name: str) -> None:
    for key in _CLASS_KEYS:
        if key in entity:
            entity[key] = [name] if isinstance(entity[key], list) else name
            return


def _find_property(schema: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
    """The subschema for one of these property names, wherever it sits.

    Only names under a ``properties`` map count, so the ``type`` keyword of
    JSON Schema itself is never mistaken for a property called ``type``.
    """
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key in keys:
                target = properties.get(key)
                if isinstance(target, dict):
                    return target
        for value in schema.values():
            found = _find_property(value, keys)
            if found is not None:
                return found
    elif isinstance(schema, list):
        for item in schema:
            found = _find_property(item, keys)
            if found is not None:
                return found
    return None


def _owned_by(entities: list[Any], keys: list[str]) -> list[Any]:
    """The entities a grouped call was asked for, out of what it answered.

    A call is given the ids it fills and told the others exist, because an
    edge needs a name to point at. A model reads both lists and sometimes
    reports both, so the same entity arrives from the call that owns it and
    from one that was only told about it, and the two land in the answer as
    two entities.

    The id decides it, since that is what the plan assigned and what the id
    slot was pinned to. An entity whose id is not this call's is dropped here
    and reported by the call that holds it.

    An entity with no id is kept. It is a defect either way, and no call can
    claim it, so dropping it in every group would lose it from the answer
    entirely and report the model as having said nothing.
    """
    owned = set(keys)
    kept: list[Any] = []
    for entity in entities:
        if not isinstance(entity, dict):
            kept.append(entity)
            continue
        stated = next((entity[name] for name in _ID_KEYS if isinstance(entity.get(name), str)), None)
        if stated is None or stated in owned:
            kept.append(entity)
    return kept


def _entities_of(payload: Any) -> list[Any]:
    """The entity list in an answer, whatever the model called the wrapper.

    The named wrappers are tried first. After them comes the case the names
    cannot cover: a model that titles its answer after the schema. Naming the
    selection schema ``EntityCandidates`` stopped one provider rejecting it and
    started another answering ``{"EntityCandidates": [...]}``, correct entities
    under a key no list could hold. So a lone key whose value is a list of
    objects is read as the wrapper it plainly is.

    A list encoded as a string is read as a list. claude-sonnet-5 answers the
    plan step with ``{"entities": "[{\\"mention\\": ...}]"}`` often enough to
    end a run: the entities are right and the array is JSON inside a JSON
    string, so a reader taking the declared type at its word plans nothing and
    the chain stops after one call. Only where the string parses to a list of
    objects, so a model that genuinely answered with prose still reads as the
    failure it is.
    """
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for wrapper in ("entities", "instances", "items", "results"):
            found = _as_entity_list(payload.get(wrapper))
            if found is not None:
                return found
        if len(payload) == 1:
            only = _as_entity_list(next(iter(payload.values())))
            if only is not None and all(isinstance(item, dict) for item in only):
                return only
    return []


def _as_entity_list(value: Any) -> list[Any] | None:
    """``value`` as a list, unwrapping one level of JSON string encoding.

    The array is read and whatever follows it is dropped. The answer this is
    for is not a quoted array but a quoted object with the opening brace
    eaten: the string runs ``[{...}]}``, so a parser asked for the whole of it
    fails on the brace and the entities are lost over a character the model
    wrote on the wrong side of a quote.
    """
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed, _ = json.JSONDecoder().raw_decode(value.strip())
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
            return parsed
    return None


def _find_entity_items(schema: Any) -> dict[str, Any] | None:
    """The subschema describing one entity, which a union replaces.

    The object that carries the class slot. Replacing the array instead would
    make the union say the list is one of several kinds, not that each entry
    is.
    """
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict) and any(k in properties for k in _CLASS_KEYS):
            return schema
        for value in schema.values():
            found = _find_entity_items(value)
            if found is not None:
                return found
    elif isinstance(schema, list):
        for item in schema:
            found = _find_entity_items(item)
            if found is not None:
                return found
    return None


def _find_class_property(schema: Any) -> dict[str, Any] | None:
    """The subschema describing an entity's class, wherever it sits."""
    return _find_property(schema, _CLASS_KEYS)
