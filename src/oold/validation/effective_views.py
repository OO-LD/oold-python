"""Proving that every mapping set reads one instance losslessly.

Selecting a mapping set promotes its synonyms into the context, so the same instance document
exports as a different graph. The claim that makes that useful is that nothing is lost:
projecting the instance to RDF and reading it back under the same context must return the
document it started from. A mapping that drops a term, coerces a number into a string or turns
a set into a scalar fails here rather than shipping quietly.

The rest of the validation subsystem only ever exercises the context a schema declares, which
is the reading an instance has with nothing selected. A defect confined to one mapping set is
invisible to it, because no check ever promotes that set. This module is the one that does.

The sets are read out of the schemas, so a set nobody declares any more stops being proved
instead of being reported as passing.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pyld import jsonld

from oold.utils.mappings import ScopeSource, declared_context, inline_scoped, mapping_sets, promote, set_name

from .report import FAIL, OK, Check

#: Metadata keys that identify the document rather than saying anything the graph holds.
_METADATA_KEYS = ("@context", "$schema")

#: Containers whose map keys are data (a language tag, an index, an IRI) rather than terms.
_MAP_CONTAINERS = frozenset({"@language", "@index", "@id", "@type", "@graph", "@list"})

#: Namespace for the per-term IRIs of :func:`_term_tagged`. Never written to any output.
_TERM_TAG = "urn:oold:term:"


def undefined_terms(node: Any, context: dict[str, Any]) -> set[str]:
    """Keys an instance uses that the context does not define.

    The round trip cannot see these on its own: an undefined term produces no triple on the way
    out and is missing on the way back, so both sides agree on a graph that lost the data.

    A term scoped to a property is in force for that property's values, so descending into them
    descends into the scope as well. Reading the top level alone would call an embedded object's
    keys undefined while a processor resolves them perfectly well.
    """
    missing: set[str] = set()
    if isinstance(node, list):
        for item in node:
            missing |= undefined_terms(item, context)
    elif isinstance(node, dict):
        for key, value in node.items():
            if not key.startswith(("@", "$")) and key not in context:
                missing.add(key)
            missing |= undefined_terms(value, _scoped_under(context, key))
    return missing


def _scoped_under(context: dict[str, Any], term: str) -> dict[str, Any]:
    """The context in force inside ``term``'s values: the active one, plus what the term scopes.

    A property-scoped context extends rather than replaces, and propagates into further nesting,
    which is the JSON-LD 1.1 default for a property scope.
    """
    definition = context.get(term)
    scoped = definition.get("@context") if isinstance(definition, dict) else None
    return {**context, **scoped} if isinstance(scoped, dict) else context


def _keyword_aliases(context: dict[str, Any]) -> dict[str, str]:
    """Terms aliased to ``@id`` or ``@type``, mapped to the keyword, so two spellings compare equal."""
    aliases: dict[str, str] = {}
    for term, definition in context.items():
        keyword = definition.get("@id") if isinstance(definition, dict) else definition
        if keyword in ("@id", "@type"):
            aliases[term] = keyword
    return aliases


def _containers(context: dict[str, Any], term: str) -> set[str]:
    definition = context.get(term)
    container = definition.get("@container") if isinstance(definition, dict) else None
    if isinstance(container, str):
        return {container}
    return set(container) if isinstance(container, list) else set()


def _is_node(value: Any) -> bool:
    return isinstance(value, dict) and not ({"@value", "@list", "@set"} & value.keys())


#: ``{key: (holds nodes, subtree)}``: the keys a document uses at each position.
Shape = dict[str, tuple[bool, "Shape"]]


def _shape(node: Any, context: dict[str, Any], aliases: dict[str, str]) -> Shape:
    """The keys ``node`` uses, nested where a value is an embedded node.

    The items of a list share one subtree, the union of their keys. A container map is a value
    rather than a node, since its keys are tags and indexes rather than terms.
    """
    shape: Shape = {}
    for item in node if isinstance(node, list) else [node]:
        if not _is_node(item):
            continue
        for key, value in item.items():
            if key in _METADATA_KEYS:
                continue
            nodes = [v for v in (value if isinstance(value, list) else [value]) if _is_node(v)]
            key = aliases.get(key, key)
            if nodes and not _containers(context, key) & _MAP_CONTAINERS:
                inherited = shape.get(key, (True, {}))[1]
                shape[key] = (True, {**_shape(nodes, _scoped_under(context, key), aliases), **inherited})
            else:
                shape.setdefault(key, (False, {}))
    return shape


def _frame_for(shape: Shape) -> dict[str, Any]:
    """Subframes for the node-valued keys of ``shape``, so every embedded node is re-nested."""
    return {
        key: _frame_for(subtree)
        for key, (holds_nodes, subtree) in shape.items()
        if holds_nodes and key not in ("@id", "@type")
    }


def _project(value: Any, shape: Shape, aliases: dict[str, str]) -> Any:
    """``value`` restricted to the keys ``shape`` names, keyword aliases spelled as keywords.

    A key the instance does not use at that position cannot hide a loss: the graph is the same
    on both sides, so a value that went missing from one key is still missing from it. What it
    removes is what framing adds, such as the back edge of a reversed relation.
    """
    if isinstance(value, list):
        return [_project(item, shape, aliases) for item in value]
    if not (_is_node(value) and shape):
        return value
    projected = {}
    for key, item in value.items():
        key = aliases.get(key, key)
        if key in shape:
            projected[key] = _project(item, shape[key][1], aliases)
    return projected


def _list_paths(value: Any, shape: Shape, aliases: dict[str, str], path: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """The key paths holding an array, which expansion would otherwise hide."""
    found: set[tuple[str, ...]] = set()
    for item in value if isinstance(value, list) else [value]:
        if _is_node(item) and shape:
            for key, child in item.items():
                key = aliases.get(key, key)
                if key in shape:
                    found |= _list_paths(child, shape[key][1], aliases, (*path, key))
    if isinstance(value, list):
        found.add(path)
    return found


def _term_tagged(context: dict[str, Any]) -> dict[str, Any]:
    """``context`` with every term mapped to an IRI of its own, coercion and scope kept.

    Expansion forgets which term a value was written under, and that is exactly what a term
    collision loses: two terms on one IRI give one graph, so a graph comparison passes while
    the document comes back with both values under one key. Expanded under this context the
    term survives as the IRI, and everything else expansion normalises still is.
    """
    tagged: dict[str, Any] = {}
    for term, definition in context.items():
        mapped = definition.get("@id") if isinstance(definition, dict) else definition
        keeps_its_meaning = (
            term.startswith("@")
            or ":" in term
            or definition is None
            or (isinstance(mapped, str) and (mapped.startswith("@") or mapped.endswith(("/", "#", ":"))))
        )
        if keeps_its_meaning:
            tagged[term] = definition
        elif isinstance(definition, dict):
            entry = {k: v for k, v in definition.items() if k not in ("@id", "@reverse", "@prefix")}
            if isinstance(definition.get("@context"), dict):
                entry["@context"] = _term_tagged(definition["@context"])
            entry["@reverse" if "@reverse" in definition else "@id"] = _TERM_TAG + term
            tagged[term] = entry
        else:
            tagged[term] = _TERM_TAG + term
    return tagged


def _unordered(value: Any) -> Any:
    """Expanded JSON-LD with set order and blank node labels removed, ``@list`` order kept."""
    if isinstance(value, list):
        return sorted((_unordered(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, dict):
        return {
            key: [_unordered(item) for item in item_list] if key == "@list" else _unordered(item_list)
            for key, item_list in value.items()
            if not (key == "@id" and isinstance(item_list, str) and item_list.startswith("_:"))
        }
    return value


def _same_document(instance: dict[str, Any], candidate: Any, context: dict[str, Any]) -> bool:
    """Whether ``candidate`` says what ``instance`` says, under the same keys and cardinality."""
    aliases = _keyword_aliases(context)
    shape = _shape(instance, context, aliases)
    projected = _project(candidate, shape, aliases)
    if _list_paths(instance, shape, aliases) != _list_paths(projected, shape, aliases):
        return False
    tagged = _term_tagged(context)
    expanded = [jsonld.expand({**document, "@context": tagged}) for document in (instance, projected)]
    return _unordered(expanded[0]) == _unordered(expanded[1])


@dataclass
class View:
    """One instance read under one mapping set."""

    set_id: str | None
    #: Short name for the reading: the set's name, or ``consensus`` for the declared context.
    label: str
    lossless: bool
    #: Triples the export produced, which is how a reading that says almost nothing shows up.
    triples: int = 0
    #: Keys the effective context does not define. Non-empty always means lossy.
    undefined: list[str] = field(default_factory=list)
    #: The effective context, scoped references resolved.
    context: dict[str, Any] = field(default_factory=dict)
    #: The document the round trip produced, for a failure to print.
    restored: Any = None
    #: Set when the reading could not be run at all, e.g. an invalid promoted context.
    error: str | None = None


def effective_context(
    schemas: Sequence[dict[str, Any]],
    set_id: str | None = None,
    origin: str | None = None,
    source: ScopeSource | None = None,
) -> dict[str, Any]:
    """The context one mapping set gives a schema chain, scoped references resolved.

    Without a ``source`` a scoped ``@context`` is left as the reference it is written as, which
    means the processor has to dereference it; pass one to keep the reading self-contained.
    """
    context = promote(declared_context(schemas), schemas, set_id)
    if source is None:
        return context
    return inline_scoped(context, origin, source, set_id)


def effective_views(
    instance: dict[str, Any],
    schemas: Sequence[dict[str, Any]],
    origin: str | None = None,
    source: ScopeSource | None = None,
    set_ids: Iterable[str | None] | None = None,
) -> list[View]:
    """Read one instance under every mapping set its schemas declare.

    ``schemas`` is the chain whose terms the instance may use, base first. The consensus
    reading, with nothing selected, is always included and comes first, so the alternatives are
    reported against the reading the document has by default.
    """
    schemas = list(schemas)
    sets = list(set_ids) if set_ids is not None else [None, *mapping_sets(schemas)]
    return [_view(instance, schemas, set_id, origin, source) for set_id in sets]


def _view(
    instance: dict[str, Any],
    schemas: Sequence[dict[str, Any]],
    set_id: str | None,
    origin: str | None,
    source: ScopeSource | None,
) -> View:
    label = "consensus" if set_id is None else set_name(set_id)
    try:
        context = effective_context(schemas, set_id, origin, source)
    except Exception as exc:
        return View(set_id=set_id, label=label, lossless=False, error=str(exc))

    document = {k: v for k, v in instance.items() if k not in _METADATA_KEYS}
    document["@context"] = context

    aliases = _keyword_aliases(context)
    shape = _shape(instance, context, aliases)
    # The instance is its own frame: its keys re-nest the graph the way it was written, which
    # also follows a reversed edge, since a reverse term in a frame embeds along @reverse. A
    # frame derived from the schema's root type cannot, because a reading that states an edge
    # the other way hangs the tree off another node.
    frame: dict[str, Any] = {"@context": context, **_frame_for(shape)}
    for key, keyword in [*aliases.items(), ("@id", "@id"), ("@type", "@type")]:
        if key in instance and keyword not in frame:
            frame[keyword] = instance[key]

    try:
        quads = jsonld.to_rdf(document, {"format": "application/n-quads"})
        back = jsonld.from_rdf(quads, {"format": "application/n-quads", "useNativeTypes": True})
        restored = jsonld.frame(back, frame, {"embed": "@always", "omitDefault": True})
        candidates = restored.get("@graph", [restored]) if isinstance(restored, dict) else [restored]
        source = {k: v for k, v in document.items() if k != "@context"}
        lossless = any(_same_document(source, candidate, context) for candidate in candidates)
    except Exception as exc:
        return View(set_id=set_id, label=label, lossless=False, context=context, error=str(exc))

    missing = sorted(undefined_terms(instance, context))
    lossless = lossless and not missing
    return View(
        set_id=set_id,
        label=label,
        lossless=lossless,
        triples=len([quad for quad in quads.strip().split("\n") if quad]),
        undefined=missing,
        context=context,
        restored=restored,
    )


#: Check id for one mapping set's round trip, alongside ``roundtrip.instance``.
CHECK_ID = "roundtrip.mapping_set"


def view_checks(target: str, views: Sequence[View]) -> list[Check]:
    """The views as validation records, one per reading."""
    checks = []
    for view in views:
        detail: dict[str, Any] = {"set": view.set_id, "triples": view.triples}
        if view.undefined:
            detail["undefined_terms"] = view.undefined
        if view.error:
            detail["error"] = view.error
        if view.lossless:
            message = f"{view.label}: lossless round-trip, {view.triples} triples"
        elif view.error:
            message = f"{view.label}: could not be read ({view.error})"
        elif view.undefined:
            message = f"{view.label}: terms not defined in the context: {', '.join(view.undefined)}"
        else:
            message = f"{view.label}: lossy round-trip, {view.triples} triples"
        checks.append(
            Check(
                id=CHECK_ID,
                target=target,
                status=OK if view.lossless else FAIL,
                message=message,
                detail=detail,
            )
        )
    return checks
