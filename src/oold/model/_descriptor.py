"""The descriptor graph-object binding, with no declaration syntax change.

Models are declared exactly as they are today - standard annotations, including
plain ``List[...]`` for to-many links:

    class Person(LinkedBaseModel):
        id: str
        name: Optional[str] = None
        knows: Optional[List["Person"]] = Field(
            None, json_schema_extra={"x-oold-range": "Person"}
        )

so the code ``datamodel-code-generator`` already emits keeps working untouched.
``Link[T]`` / ``LinkList[T]`` are available on top for declarations that should
also be typed in both directions - see ``docs/design/graph-object-binding.md``.

After pydantic finishes building the class, ``__pydantic_init_subclass__`` scans
``model_fields`` for a ``x-oold-range`` (or legacy ``range``) annotation and
installs a descriptor for each such field. Because attribute lookup consults the
type before the instance ``__dict__``, the descriptor handles link reads while
every other field keeps native pydantic access: the "is this a range field?"
test is performed by the interpreter's C-level attribute lookup rather than a
Python ``__getattribute__``, so plain fields cost nothing.

The descriptor is deliberately **non-data** - it defines ``__get__`` but no
runtime ``__set__`` - and caches the resolved value in the instance ``__dict__``,
which then shadows it. Warm link reads are therefore a plain dict lookup that
never re-enters Python (the ``functools.cached_property`` pattern, worth 32x);
writes are intercepted by ``__setattr__`` instead, which drops the cache entry.

Semantics match the shipped binding: reading a link returns the **real** resolved
object (``isinstance`` holds), resolution is lazy, and references serialise back
to IRIs. Resolution is additionally **batched** - a list resolves in one backend
call.

Selected with ``OOLD_DESCRIPTOR_BINDING=1``; ``OOLD_LINKS=0`` turns link
behaviour off entirely and leaves plain pydantic.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import os
import re
import sys
import types
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Generic,
    SupportsIndex,
    TypeVar,
    Union,
    get_args,
    get_origin,
    overload,
)

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SerializationInfo, model_serializer
from pydantic._internal._model_construction import ModelMetaclass
from pydantic_core import PydanticUndefined
from typing_extensions import Self

from oold.backend import interface
from oold.backend.interface import (
    Condition,
    GetResolverParam,
    QueryParam,
    ResolveParam,
    apply_operator,
    get_resolver,
)
from oold.model._compat import LinkedApiMixin
from oold.model._paths import embedded_model, is_model_container, model_fields, nested_default
from oold.model._ref import Ref, _construct

T = TypeVar("T")
_M = TypeVar("_M")


class _Constructing:
    """Whether a model class is being built, for either pydantic version.

    One flag, not one per version: the descriptor's ``__get__`` consults it, and
    that descriptor is shared, so two flags would mean v1 class construction set
    one while the guard read the other. Pydantic probes the bases for
    same-named attributes while building a class, and an installed descriptor is
    exactly such an attribute - without this the probe finds it and rejects the
    field (v2 warns and mis-assigns, v1 raises NameError).

    A **counter**, not a boolean: class bodies nest. A model defined while
    another is being built - a lazy import, ``create_model`` from a metaclass
    hook, a forward reference resolved mid-build - would otherwise clear the
    flag on its way out and leave the enclosing build unguarded.
    """

    depth: int = 0

    @classmethod
    def enter(cls) -> None:
        cls.depth += 1

    @classmethod
    def leave(cls) -> None:
        cls.depth = max(0, cls.depth - 1)

    @classmethod
    def is_active(cls) -> bool:
        return cls.depth > 0


class LinkNotResolved(LookupError):
    """A mandatory link did not yield an object.

    Raised only for links whose annotation promises a ``T`` - a bare ``Link[T]``
    rather than ``Optional[Link[T]]`` - so handing back a ``None`` the type
    denies would be the real error. Declare ``Optional`` where absence is data.

    The two failure modes raise distinct subclasses; catching this base covers
    both.
    """


class LinkNotSet(LinkNotResolved):
    """Nothing is stored for the link: the document never carried it."""


class LinkUnresolvable(LinkNotResolved):
    """A reference is stored, but the backend did not return the object."""


def links_enabled() -> bool:
    """Whether OO-LD link behaviour is active.

    ``OOLD_LINKS=0`` turns it off: no descriptors are installed, nothing is
    routed out of the payload, and serialisation is pydantic's own. Useful to
    check whether a problem is OO-LD's or the model's, and to run a code base
    as plain pydantic without editing it.
    """
    return os.environ.get("OOLD_LINKS", "1") != "0"


def _neutralise_link_defaults(namespace: dict) -> dict[str, Any]:
    """Make link fields optional and defaultless at the pydantic level.

    Link values are routed around pydantic - the descriptor holds them - so the
    field is always absent from the payload pydantic validates, and a default
    left in place would be evaluated on every construction. Generated models
    spell a default IRI as ``T.model_validate("<iri>")``, which resolves through
    the backend, so leaving it would also turn every construction into a
    synchronous fetch.

    The IRI itself is not dead weight, though - dropping it outright lost the
    declared default. It is recorded in ``__link_defaults__`` and handed to the
    descriptor on construction, so the link resolves lazily, like any other.

    This runs on the class namespace rather than on ``model_fields``, because by
    the time ``__pydantic_init_subclass__`` sees the fields the core schema -
    defaults included - has already been built.
    """
    defaults: dict[str, Any] = {}

    def _is_link_field_info(info: Any) -> bool:
        extra = getattr(info, "json_schema_extra", None)
        if not isinstance(extra, dict):
            return False
        return bool(extra.get("x-oold-range") or extra.get("range") or extra.get("x-oold-link"))

    def _record_default(field_name: str, info: Any) -> None:
        iris = _default_iris(info)
        if iris is not None:
            defaults[field_name] = iris

    def _neutralised(info: Any) -> Any:
        # Copy first: a FieldInfo can be shared between models (a module-level
        # SHARED = Field(...) assigned to several classes), and mutating it in
        # place stripped that default process-wide, including from plain
        # BaseModels that have nothing to do with links.
        info = copy.copy(info)
        info.default = None
        info.default_factory = None
        # FieldInfo.from_annotated_attribute rebuilds the field from
        # _attributes_set, so clearing the live attributes alone has no effect
        attributes_set = getattr(info, "_attributes_set", None)
        if isinstance(attributes_set, dict):
            attributes_set = dict(attributes_set)
            attributes_set.pop("default_factory", None)
            attributes_set["default"] = None
            info._attributes_set = attributes_set
        return info

    annotations = _namespace_annotations(namespace)
    for field_name, annotation in annotations.items():
        info = namespace.get(field_name)
        if _is_link_field_info(info):
            _record_default(field_name, info)
            namespace[field_name] = _neutralised(info)
            continue
        if field_name not in namespace and (_is_link_annotation(annotation) or _is_link_annotation_string(annotation)):
            # `manager: Link[Org]` with nothing assigned. It still needs a field
            # carrying default=None - a link cannot be required at the pydantic
            # level, because its value never reaches validation, and left alone
            # every construction failed with a misleading "Field required" about
            # a value that had in fact been supplied.
            #
            # Requiredness is NOT decided here: the install site derives it from
            # the annotation, so a bare Link[T] is required exactly as a bare
            # `x: int` is, and Optional[Link[T]] is not. This injection only
            # keeps pydantic out of the way.
            namespace[field_name] = OoldField()
            continue
        # A Field() living in Annotated metadata rather than as the assigned
        # value was never seen here, so its default survived and was evaluated
        # on every construction - the very failure this function exists to stop.
        if get_origin(annotation) is not Annotated:
            continue
        args = get_args(annotation)
        for meta in args[1:]:
            if _is_link_field_info(meta):
                _record_default(field_name, meta)
        rebuilt = [_neutralised(m) if _is_link_field_info(m) else m for m in args[1:]]
        if rebuilt != list(args[1:]):
            # materialise the dict before writing: under PEP 649 the namespace
            # has only __annotate__, and an explicit __annotations__ takes
            # precedence over it
            if "__annotations__" not in namespace:
                namespace["__annotations__"] = dict(annotations)
            namespace["__annotations__"][field_name] = Annotated[(args[0], *rebuilt)]
            if field_name not in namespace:
                # Annotated-only declarations are required at the pydantic
                # level; the value is routed to the descriptor, so give it the
                # same absent default the assigned form gets.
                namespace[field_name] = None
    return defaults


def _permits_a_string(prop: dict) -> bool:
    """Whether the property already allows a bare IRI."""
    if prop.get("type") == "string":
        return True
    for arms in ("anyOf", "oneOf"):
        for arm in prop.get(arms) or []:
            if isinstance(arm, dict) and arm.get("type") == "string":
                return True
    return False


def _as_reference(prop: dict, many: bool) -> None:
    """Rewrite a link property to the shape its instances actually take.

    A link serialises to an IRI - ``{"employer": "ex:acme"}`` - and a published
    OO-LD schema says so: ``{"type": "string", "x-oold-range": …}``. The
    ``$ref`` / ``allOf`` form is a *code generation* shape, produced by
    ``generator.preprocess`` so that datamodel-code-generator emits
    ``Optional[Bar]`` rather than a string field. Emitting it describes a
    document the library never writes, and the JSON-LD round trip fails on it:
    with ``"@type": "@id"`` on the term, an embedded object loses its
    properties.

    Union arms are left alone. ``str | Location | None`` genuinely accepts a
    literal, a reference or an inline object, and its schema already says so.
    """
    if _permits_a_string(prop):
        return
    # "range" is the legacy spelling of x-oold-range and is still what generated
    # packages declare; dropping it here would silently delete the only thing
    # marking the property a link in those schemas.
    keep = ("title", "description", "default", "range", "format")
    kept = {k: v for k, v in prop.items() if k in keep or k.startswith("x-")}
    prop.clear()
    prop.update(kept)
    # OOLD-EXT-6ea3 (SHOULD): an IRI-valued property constrains its lexical form
    # with an IRI-family format, and OOLD-EXT-1f92 recommends iri-reference - it
    # admits absolute IRIs, compact IRIs and context-relative references alike,
    # which is what instances actually carry. It is also the second of the three
    # reference signals a frame derivation looks for (OOLD-EXT-68fa, see
    # `oold.validation.frame.reference_properties`). A format the declaration
    # already states is left alone.
    reference: dict[str, Any] = {"type": "string"}
    if "format" not in kept:
        reference["format"] = "iri-reference"
    if many:
        prop.pop("format", None)
        prop["type"] = "array"
        prop["items"] = reference
    else:
        prop.update(reference)


def _namespace_annotations(namespace: dict) -> dict:
    """The annotations of a class body being built, on any Python version.

    Python 3.14 defers them (PEP 649): the namespace carries an ``__annotate__``
    function instead of an ``__annotations__`` dict, so reading the dict found
    nothing and every link default was left in place - which on 3.14 meant the
    generated ``T.model_validate("<iri>")`` default was evaluated on every
    construction, exactly what stripping it exists to prevent.

    The dict is still there when the model's module uses ``from __future__
    import annotations``, so it wins when non-empty. Otherwise the annotate
    function is reached through ``annotationlib``, whose accessor hides the
    namespace key - which was spelled ``__annotate__`` early in 3.14 and
    ``__annotate_func__`` later, so reading it directly works on one and not the
    other.

    FORWARDREF format, because a link annotation names its target by string more
    often than not and VALUE would raise on the unresolved name.
    """
    annotations = namespace.get("__annotations__")
    if annotations:
        return annotations
    if sys.version_info < (3, 14):  # before PEP 649 the dict is the only source
        return annotations or {}
    import annotationlib

    getter = getattr(annotationlib, "get_annotate_from_class_namespace", None) or getattr(
        annotationlib, "get_annotate_function", None
    )
    annotate = getter(namespace) if getter is not None else None
    if annotate is None:
        annotate = namespace.get("__annotate_func__") or namespace.get("__annotate__")
    if annotate is None:
        return annotations or {}
    try:
        return annotationlib.call_annotate_function(annotate, format=annotationlib.Format.FORWARDREF) or {}
    except Exception:
        return annotations or {}


def _default_iris(info: Any) -> Any:
    """The IRI(s) a link field declares as its default, or ``None``.

    Two shapes reach here. A plain ``default="ex:b"`` is the IRI already.
    Generated code instead emits
    ``default_factory=lambda: Bar.model_validate("ex:b")``, where the IRI is a
    constant in the lambda body - calling it would resolve through the backend,
    which is exactly the eager fetch the binding exists to avoid, so the
    constant is read instead. Anything else contributes no default.
    """
    default = getattr(info, "default", None)
    if isinstance(default, str) and default:
        return default
    if isinstance(default, list) and default and all(isinstance(v, str) and v for v in default):
        return list(default)
    factory = getattr(info, "default_factory", None)
    code = getattr(factory, "__code__", None)
    if code is None or code.co_argcount:
        return None
    iris = [c for c in code.co_consts if isinstance(c, str) and c]
    if not iris:
        return None
    return iris[0] if len(iris) == 1 else iris


class OoldExtraModel(BaseModel):
    """Validated model behind :class:`OoldExtra` (constraints live here)."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    range: str = Field(alias="x-oold-range", min_length=1)
    required_iri: bool | None = Field(None, alias="x-oold-required-iri")


class OoldExtra(dict[str, Any]):
    """Typed, pydantic-validated replacement for a raw ``json_schema_extra`` dict.

    Must subclass ``dict``: pydantic merges ``json_schema_extra`` into the JSON
    schema only via ``isinstance(json_schema_extra, dict)``, so a plain
    ``BaseModel`` would be silently dropped from the schema.

    Validation is delegated to :class:`OoldExtraModel`, so real
    ``ValidationError`` s are raised at declaration time, while typed properties
    give checked read access instead of stringly-typed ``extra["x-oold-range"]``.
    """

    def __init__(
        self,
        *,
        range: str,
        required_iri: bool | None = None,
        **vendor: Any,
    ) -> None:
        data: dict[str, Any] = {"x-oold-range": range}
        if required_iri is not None:
            data["x-oold-required-iri"] = required_iri
        data.update(vendor)
        # model_validate (not kwargs) keeps aliased names out of the call
        # signature, which otherwise confuses type checkers.
        model = OoldExtraModel.model_validate(data)
        object.__setattr__(self, "_model", model)
        super().__init__(model.model_dump(by_alias=True, exclude_none=True))

    @property
    def model(self) -> OoldExtraModel:
        return self._model  # type: ignore[attr-defined]

    @property
    def range(self) -> str:
        return self.model.range

    @property
    def required_iri(self) -> bool | None:
        return self.model.required_iri


def OoldField(
    *,
    range: str | None = None,
    link: bool | None = None,
    required: bool | None = None,
    required_iri: bool | None = None,
    **kwargs: Any,
) -> Any:
    """``Field`` wrapper marking a property as a link.

    Keyword-only, and every argument is optional::

        OoldField(range=None, link=None, required=None, **field_kwargs)

    ``required``
        Override for what the annotation already says. Requiredness follows the
        annotation, as for every other pydantic field: a bare ``Link[T]`` is
        required - construction without it raises ``ValueError``, and the
        property lands in the schema's ``required`` array - while
        ``Optional[Link[T]] = None`` is not. Pass ``required=`` only to make the
        two axes differ: ``required=False`` on a non-optional annotation keeps
        the ``T`` read (a chain needs no guard, an unset read raises) without
        the schema demanding the property. That escape is not expressible in
        JSON Schema and is not recommended; sparse data wants
        ``Optional[Link[T]] = None``.
    ``range``
        Target schema IRI, written as ``x-oold-range``. **Do not pass it**: it
        is derived from the annotation, which already names the target, and
        stating it twice lets the two disagree.
    ``link``
        Marks the property a link where the annotation cannot, as in a union
        arm: ``str | Location | None = OoldField(link=True)``. Redundant with
        ``Link[T]`` / ``LinkList[T]``.
    ``required_iri``
        Deprecated spelling of ``required``, kept because generated packages
        pass it. The emitted keyword is unchanged.
    ``**field_kwargs``
        Passed to ``pydantic.Field`` (``alias``, ``description``,
        ``default_factory`` ...). ``default=None`` is supplied unless a
        ``default_factory`` is given: link values are routed out of the payload
        before pydantic validates, so a link field cannot be required *as a
        pydantic field* - which is what ``required`` exists to express.

    The recommended declaration pairs it with :class:`Link` / :class:`LinkList`,
    which are what give a type checker both the read and the write type::

        manager: Link[Organization]                         # required, chains guard-free
        father: Optional[Link["Person"]] = None             # optional, reads as None when absent
        extras: Link[Organization] = OoldField(description="...")  # required, plus field kwargs
    """
    if required is None:
        required = required_iri
    elif required_iri is not None and bool(required_iri) != bool(required):
        raise ValueError("OoldField: required and required_iri disagree; pass only required=")
    if range is not None:
        extra: dict[str, Any] = dict(OoldExtra(range=range, required_iri=required))
    else:
        extra = {"x-oold-link": True if link is None else bool(link)}
        if required is not None:
            extra["x-oold-required-iri"] = required
    # Link values are routed out of the payload before pydantic validates, so a
    # link field must not be required at the pydantic level. This also makes the
    # bare OoldField() form work with no arguments at all - but only when the
    # caller has not supplied a factory, since pydantic rejects both at once.
    if "default_factory" not in kwargs:
        kwargs.setdefault("default", None)
    return Field(**kwargs, json_schema_extra=extra)


def _has_default(value: Any) -> bool:
    """Whether a field default is a real value rather than a placeholder."""
    return value is not None and value is not ... and value is not PydanticUndefined


def _derive_required_iri(optional: bool, explicit: Any, has_default: bool) -> bool:
    """Requiredness, the way pydantic decides it for every other field.

    A bare non-optional annotation is required; a ``None`` arm or a declared
    default makes it not. An explicit ``OoldField(required=)`` is the override.
    One function, because two install sites derive this and drifting apart would
    desynchronise construction from the descriptors.
    """
    if explicit is not None:
        return bool(explicit)
    return not optional and not has_default


class FieldProxy:
    """Class-level field handle enabling ``Person.name == "John"``.

    Carries the field's default as well as its name, because the legacy proxy
    did: downstream writes ``if Model.field:`` and ``Model.type.startswith(...)``
    against class attributes, which resolve to a proxy rather than to the
    default. Without ``__bool__`` every such test is unconditionally true, and
    without ``__getattr__`` every such call raises.

    A field that embeds a model chains: ``Person.address.city`` is a proxy named
    ``"address.city"``. Chaining wins over the proxy's own ``name`` and
    ``default``, which is why internals read those through ``object``.
    """

    __slots__ = ("default", "field", "name")

    def __init__(self, name: str, default: Any = None, field: Any = None):
        self.name = name
        self.default = default
        self.field = field

    def __getattribute__(self, item: str) -> Any:
        if not item.startswith("_"):
            child = _child_proxy(self, item)
            if child is not None:
                return child
        return object.__getattribute__(self, item)

    def __bool__(self) -> bool:
        default = object.__getattribute__(self, "default")
        return bool(default) if _has_default(default) else False

    def __getattr__(self, item: str) -> Any:
        default = object.__getattribute__(self, "default")
        if _has_default(default):
            return getattr(default, item)
        name = object.__getattribute__(self, "name")
        if is_model_container(object.__getattribute__(self, "field")):
            raise AttributeError(f"{name!r} is a list of models; nested paths do not index into lists")
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {item!r}")

    def _condition(self, operator: str, other: Any) -> Condition:
        return Condition(field=object.__getattribute__(self, "name"), operator=operator, value=other)

    def __eq__(self, other: Any) -> Any:  # type: ignore[override]
        return self._condition("eq", other)

    def __ne__(self, other: Any) -> Any:  # type: ignore[override]
        return self._condition("ne", other)

    def __lt__(self, other: Any) -> Any:
        return self._condition("lt", other)

    def __le__(self, other: Any) -> Any:
        return self._condition("le", other)

    def __gt__(self, other: Any) -> Any:
        return self._condition("gt", other)

    def __ge__(self, other: Any) -> Any:
        return self._condition("ge", other)

    def __hash__(self) -> int:
        return id(self)


def _child_proxy(proxy: FieldProxy, item: str) -> FieldProxy | None:
    """The proxy for ``item`` when the field embeds a model that has it."""
    model = embedded_model(object.__getattribute__(proxy, "field"))
    fields = model_fields(model) if model is not None else None
    if not fields or item not in fields:
        return None
    path = object.__getattribute__(proxy, "name")
    # The child carries the value seen through the parent's default, so attribute
    # reads and truthiness behave as on a top-level proxy while == builds a query.
    parent_default = object.__getattribute__(proxy, "default")
    default = nested_default(parent_default, _has_default(parent_default), item, fields[item])
    return FieldProxy(f"{path}.{item}", default, fields[item])


class LinkedBaseModelMetaClass(ModelMetaclass):
    """Metaclass providing the query DSL without touching attribute reads.

    Uses ``__getattr__`` (a fallback, invoked only when normal lookup *fails*)
    rather than ``__getattribute__`` (invoked on *every* access). Pydantic v2
    removes field names from the class namespace, so ``Person.name`` fails
    naturally and lands here at no cost to any other attribute access.
    """

    _constructing = False
    """Deprecated alias. The state lives on :class:`_Constructing`; this stays a
    plain ``False`` so downstream ``if LinkedBaseModelMetaClass._constructing:``
    keeps meaning what it did, rather than becoming permanently true."""
    """Set while a class is being built.

    Pydantic probes ``getattr(base, field_name, None)`` during class
    construction to detect shadowed attributes and inherited defaults. Since
    field names are exactly what ``__getattr__`` answers with a FieldProxy, an
    unguarded proxy is mistaken for an inherited default and ends up as the
    field's value. Same reason the shipped metaclass carries this flag.
    """

    def __new__(mcs, name, bases, namespace, **kwargs):
        defaults: dict[str, Any] = {}
        if links_enabled():
            defaults = _neutralise_link_defaults(namespace)
        if defaults:
            # Into the namespace, not onto the finished class: the requiredness
            # derivation in __pydantic_init_subclass__ runs inside
            # super().__new__ and has to see the class's own defaults - a
            # defaulted link is not required, like any other defaulted field.
            # Merge the bases' defaults so a subclass may add without restating.
            inherited: dict[str, Any] = {}
            for base in bases:
                inherited.update(getattr(base, "__link_defaults__", {}) or {})
            namespace["__link_defaults__"] = {**inherited, **defaults}
        _Constructing.enter()
        try:
            cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        finally:
            _Constructing.leave()
        return cls

    def __getattr__(cls, name: str) -> Any:
        # Never call getattr(cls, ...) here: cls.model_fields is a property
        # that itself calls getattr, which would recurse until the stack blows.
        if _Constructing.is_active():
            raise AttributeError(name)
        if name.startswith("_"):
            raise AttributeError(name)
        for klass in cls.__mro__:
            fields = klass.__dict__.get("__pydantic_fields__")
            if fields and name in fields:
                return FieldProxy(name, getattr(fields[name], "default", None), fields[name])
        raise AttributeError(name)

    @overload
    def __getitem__(cls: type[_M], item: str) -> _M | None: ...

    @overload
    def __getitem__(cls: type[_M], item: Condition | bool) -> LinkResultList[_M] | None: ...

    @overload
    def __getitem__(cls: type[_M], item: list[str]) -> LinkResultList[_M] | None: ...

    def __getitem__(cls, item: Any) -> Any:
        return cls.oold_query(item)


_UNION_ORIGINS = {Union}
if hasattr(types, "UnionType"):  # PEP 604: X | None
    _UNION_ORIGINS.add(types.UnionType)


def _extract_target(annotation: Any) -> tuple[Any, bool, bool]:
    """Return (target_type, is_many, optional) for a link annotation.

    Understands ``Optional[List[X]]`` and the ``Link[X]`` / ``LinkList[X]`` form,
    where the to-many-ness comes from the class rather than a surrounding
    ``list``.

    ``optional`` says whether a missing value is a legitimate answer. Only the
    ``Link[...]`` form can say no: writing ``Link[Person]`` rather than
    ``Link[Person | None]`` declares the link mandatory, and the binding then
    keeps that promise instead of handing back a ``None`` the type denies. Every
    other spelling stays optional, so existing declarations are unaffected.
    """
    many = False
    seen_link_annotation = False
    saw_none_arm = False
    target = annotation
    changed = True
    while changed:
        changed = False
        origin = get_origin(target)
        if isinstance(origin, type) and issubclass(origin, _LinkAnnotation):
            args = get_args(target)
            if args:
                target, changed = args[0], True
                many = many or origin._many
                seen_link_annotation = True
        elif origin in _UNION_ORIGINS:
            # Order-independent: Optional[Link[T]] meets the union first and
            # Link[T | None] meets it second, and both mean the same thing. An
            # earlier version only looked once a Link had been seen, so the
            # outer-Optional spelling came out as its opposite - mandatory.
            if type(None) in get_args(target):
                saw_none_arm = True
            args = [a for a in get_args(target) if a is not type(None)]
            if len(args) == 1:
                target, changed = args[0], True
        elif origin is list:
            args = get_args(target)
            if args:
                target, many, changed = args[0], True, True
    # Only the Link[...] form can declare a link mandatory, and only when no
    # None arm appears anywhere in the annotation.
    optional = not seen_link_annotation or saw_none_arm
    return target, many, optional


_LINK_ANNOTATION_STRING = re.compile(r"(?:^|[^\w.])(?:Link|LinkList)\[")


def _is_link_annotation_string(annotation: Any) -> bool:
    """The stringized form of :func:`_is_link_annotation`.

    Under ``from __future__ import annotations`` the class namespace holds the
    annotation as source text, and the type-based walk sees nothing. The field
    cannot be resolved here - forward references are not importable yet - so
    the text is matched instead. Only the default injection consults this. A
    false positive takes a subscripted type that is literally named ``Link`` or
    ``LinkList`` but is not ours; the injected ``OoldField()`` then marks it a
    link. Accepted: without the match, every model under the future import
    fails construction with a misleading "Field required".
    """
    return isinstance(annotation, str) and bool(_LINK_ANNOTATION_STRING.search(annotation))


def _is_link_annotation(annotation: Any) -> bool:
    """Whether ``Link[...]`` / ``LinkList[...]`` appears anywhere in an annotation.

    Lets the annotation alone declare a link, so ``knows: LinkList["Person"]``
    needs no keyword in ``json_schema_extra``.
    """
    seen: list[Any] = [annotation]
    while seen:
        current = seen.pop()
        origin = get_origin(current)
        if isinstance(origin, type) and issubclass(origin, _LinkAnnotation):
            return True
        seen.extend(get_args(current))
    return False


_logger = logging.getLogger(__name__)

_TYPE_REGISTRY: dict[str, type] = {}
"""Maps a ``type`` field default (the class IRI) to its model class.

Identity matters, not just contents. Downstream imports the shipped registry
directly and **writes into it**::

    from oold.model import _types
    _types[SomeClass.get_cls_iri()] = SomeClass

so on integration this must *be* ``oold.model._types``, not a second dict -
otherwise those registrations are invisible here and polymorphic resolution
silently falls back to the declared target. Use :func:`use_type_registry`.
"""


def use_type_registry(registry: dict) -> None:
    """Adopt an existing registry mapping, sharing its identity.

    Call with ``oold.model._types`` when this binding replaces the shipped one,
    so registrations made through either name are seen by both.
    """
    global _TYPE_REGISTRY
    _TYPE_REGISTRY = registry


def _resolve_cls(data: dict[str, Any], target: Any) -> Any:
    """Pick the most specific class for a document, by its type IRI.

    A registered controller wins over the pure model, the same way
    ``from_json`` resolves it - otherwise the same document would come back as
    a controller when the link carries an IRI and as a plain model when it is
    inlined.
    """
    from oold.model import _controller_types

    type_iri = data.get("type")
    if isinstance(type_iri, list):
        type_iri = type_iri[0] if type_iri else None
    if isinstance(type_iri, str):
        controllers = _controller_types.get(type_iri)
        if controllers:
            return controllers[-1]
        found = _TYPE_REGISTRY.get(type_iri)
        if found is not None:
            return found
    return target


def _pure_cls(data: dict[str, Any]) -> Any:
    """The data model for a document's type IRI, ignoring controllers."""
    type_iri = data.get("type")
    if isinstance(type_iri, list):
        type_iri = type_iri[0] if type_iri else None
    return _TYPE_REGISTRY.get(type_iri) if isinstance(type_iri, str) else None


def _construct_resolved(data: dict[str, Any], target: Any) -> Any:
    """Build a linked document, falling back to its pure model.

    A controller may declare fields the document does not carry. Resolution
    prefers it, so without this a document that used to build as a plain model
    would start raising; ``import_json`` makes the same trade.
    """
    cls = _resolve_cls(data, target)
    if cls is None:
        raise ValueError(f"Cannot construct link from {data!r}: unknown target")
    try:
        return _construct(cls, data)
    except Exception:
        pure = _pure_cls(data)
        if pure is None or pure is cls:
            raise
        _logger.warning(
            "Controller %s could not be built from a linked document "
            "(e.g. missing mandatory fields), falling back to %s",
            cls.__name__,
            pure.__name__,
        )
        return _construct(pure, data)


class LinkResultList(list[T]):
    """List returned by a to-many link.

    Adds IRI lookup, filtering and attribute projection, and keeps mutations in
    sync with the owner's link storage: appending or removing an item updates
    the stored references too, so ``__iris__`` and serialisation stay correct
    without a second write.

    Generic in the item type, so ``Entity[cond][0]`` is an ``Entity`` to a type
    checker rather than ``Any``. Whether an element may be ``None`` is declared:
    ``LinkList[Person]`` promises every reference resolves and raises if one does
    not, ``LinkList[Person | None]`` keeps the slot as ``None``. The slot is kept
    either way, so the list stays aligned with the stored references.
    """

    _owner: Any = None
    _field: str | None = None
    _refs: list[Any] | None = None

    def _bind(self, owner: Any, field: str, refs: Any = None) -> LinkResultList:
        self._owner = owner
        self._field = field
        # the references this list was built from, so an entry that could not be
        # resolved can be written back as the reference it still is
        self._refs = list(refs) if refs else []
        return self

    def _sync(self) -> None:
        if self._owner is None or self._field is None:
            return
        # A slot that did not resolve reads as None, but dropping it would
        # delete the reference from storage - the list would shrink and the IRI
        # be lost. `_refs` is kept positionally aligned with this list by every
        # mutator below, so the reference for a None slot is the one at the same
        # index. Matching them up in order instead deleted the wrong element.
        refs = self._refs or []
        values = []
        for index, value in enumerate(self):
            if value is not None:
                values.append(value)
                continue
            ref = refs[index] if index < len(refs) else None
            if ref is not None:
                values.append(ref)
        descr = type(self._owner).__link_fields__[self._field]
        descr.set_value(self._owner, values)
        # keep the cached read pointing at this very list
        self._owner.__dict__[self._field] = self

    # Every mutating operation syncs, and applies the same structural change to
    # _refs so the two stay aligned. Covering only append/remove/extend left
    # `links[0] = x`, `pop()`, `insert()`, `clear()`, `del` and `+=` changing
    # what you see while storage kept the old references.
    def _refs_list(self) -> list:
        if self._refs is None:
            self._refs = []
        return self._refs

    def append(self, item: Any) -> None:
        super().append(item)
        self._refs_list().append(None)
        self._sync()

    def remove(self, item: Any) -> None:
        index = self.index(item)
        super().remove(item)
        refs = self._refs_list()
        if index < len(refs):
            refs.pop(index)
        self._sync()

    def extend(self, iterable: Any) -> None:
        items = list(iterable)
        super().extend(items)
        self._refs_list().extend([None] * len(items))
        self._sync()

    def insert(self, index: SupportsIndex, item: Any) -> None:
        super().insert(index, item)
        self._refs_list().insert(index, None)
        self._sync()

    def pop(self, index: SupportsIndex = -1) -> Any:
        item = super().pop(index)
        refs = self._refs_list()
        with contextlib.suppress(IndexError):
            refs.pop(index)
        self._sync()
        return item

    def clear(self) -> None:
        super().clear()
        self._refs_list().clear()
        self._sync()

    def sort(self, **kwargs: Any) -> None:
        # order becomes unknowable for unresolved slots, so drop their refs
        # rather than pair them with the wrong element
        super().sort(**kwargs)
        self._refs = [None] * len(self)
        self._sync()

    def reverse(self) -> None:
        super().reverse()
        self._refs_list().reverse()
        self._sync()

    def __setitem__(self, index: Any, value: Any) -> None:
        super().__setitem__(index, value)
        refs = self._refs_list()
        if isinstance(index, slice):
            refs[index] = [None] * len(self[index])
        elif index < len(refs):
            refs[index] = None
        self._sync()

    def __delitem__(self, index: Any) -> None:
        super().__delitem__(index)
        refs = self._refs_list()
        with contextlib.suppress(IndexError):
            del refs[index]
        self._sync()

    def __iadd__(self, other: Any) -> LinkResultList:
        items = list(other)
        super().__iadd__(items)
        self._refs_list().extend([None] * len(items))
        self._sync()
        return self

    def __copy__(self) -> LinkResultList[T]:
        # Return an unbound shallow copy: default list reconstruction copies
        # __dict__ (including _owner) and replays append(), which would call
        # _sync() and overwrite the original owner's cached list.
        return LinkResultList(list.__iter__(self))

    def __deepcopy__(self, memo: dict[int, Any]) -> LinkResultList[T]:
        # Build an unbound deep copy directly without calling append()/_sync():
        # neither copies the owner graph on standalone deepcopy(m.links) nor
        # writes to a half-built owner if a bound list is reached during copy.
        copied: LinkResultList[T] = LinkResultList()
        memo[id(self)] = copied
        list.extend(copied, (copy.deepcopy(item, memo) for item in list.__iter__(self)))
        return copied

    @overload
    def __getitem__(self, index: Condition | bool) -> LinkResultList[T]: ...

    @overload
    def __getitem__(self, index: SupportsIndex) -> T: ...

    @overload
    def __getitem__(self, index: slice) -> LinkResultList[T]: ...

    @overload
    def __getitem__(self, index: str) -> Any: ...

    def __getitem__(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, index: Any
    ) -> Any:
        if isinstance(index, str):
            if index.startswith("@"):
                # inline query form: links["@name=='Entity 2'"]
                key, _, raw = index[1:].partition("==")
                wanted = raw.strip().strip("'\"")
                return LinkResultList(
                    item for item in self if item is not None and getattr(item, key.strip(), None) == wanted
                )
            for item in self:
                if item is not None and getattr(item, "id", None) == index:
                    return item
            raise KeyError(index)
        if isinstance(index, Condition):
            return LinkResultList(
                item
                for item in self
                if item is not None and apply_operator(index.operator, getattr(item, index.field, None), index.value)
            )
        return list.__getitem__(self, index)

    def __getattr__(self, name: str) -> Any:
        # Only invoked when normal lookup fails, so list methods are unaffected.
        if name.startswith("_"):
            raise AttributeError(name)
        out = LinkResultList()
        for item in self:
            if item is None:
                continue
            value = getattr(item, name)
            if isinstance(value, list):
                out.extend(value)
            else:
                out.append(value)
        return out


def _batch_resolve(refs: list[Ref | None], target: Any) -> list[Any]:
    """Resolve all unresolved refs, one backend call per resolver prefix."""
    pending = [r for r in refs if r is not None and r._obj is None and r.iri]
    groups: dict[str, list[Ref]] = defaultdict(list)
    for r in pending:
        groups[r.iri.split(":")[0]].append(r)
    for group in groups.values():
        iris = [r.iri for r in group]
        resolver = get_resolver(GetResolverParam(iri=iris[0])).resolver
        # Go through resolve(), not resolve_iris(): it applies the backend's
        # format (a JSON-LD store hands back expanded JSON-LD, which cannot be
        # fed to the model directly) and dispatches on the document's type IRI,
        # so a stored subclass resolves to the subclass.
        #
        # A union target (LinkList["Person | Org"]) is not a class, so it cannot
        # be a model_cls. Hand over the root model instead and let the same type
        # dispatch pick the arm - passing the union made ResolveParam validation
        # fail, which used to drop into the fallback below and construct the raw
        # document, i.e. every union link was broken on every JSON-LD backend.
        model_cls = target if isinstance(target, type) else LinkedBaseModel
        try:
            nodes = resolver.resolve(ResolveParam(iris=iris, model_cls=model_cls)).nodes
        except NotImplementedError:
            # A backend that does not implement resolve() at all: fall back to
            # the raw documents. Deliberately narrow - catching everything here
            # turned a malformed document, or any error inside from_jsonld, into
            # a second request whose result was then built against the declared
            # target, losing the original error and silently mis-constructing.
            fetched = resolver.resolve_iris(iris)
            nodes = {iri: (_construct_resolved(d, target) if d is not None else None) for iri, d in fetched.items()}
        for r in group:
            r._obj = nodes.get(r.iri)
    return [None if r is None else r._obj for r in refs]


def _to_ref(value: Any, target: Any) -> Ref | None:
    if value is None:
        return None
    if isinstance(value, Ref):
        if value._target is None:
            value._target = target
        return value
    if isinstance(value, str):
        return Ref(iri=value, target=target)
    if isinstance(value, dict):
        # construct through the model so the linked object is validated
        return Ref(obj=_construct_resolved(value, target), target=target)
    return Ref(obj=value, target=target)


def _register_class(cls: type) -> None:
    """Register a class under the type IRIs it introduces.

    Mirrors the shipped metaclass: controllers are collected in a separate
    table so they never shadow the data model they extend, and a data model may
    only claim the IRIs it introduces itself - a subclass that merely narrows a
    field reports its parent's IRI and would otherwise replace it.
    """
    from oold.model import (
        _controller_types,
        _inherited_cls_iris,
        _put_controller,
        _put_type,
        registers_itself,
    )

    iri = cls.get_cls_iri() if hasattr(cls, "get_cls_iri") else None
    if iri is None or not registers_itself(cls):
        return
    is_ctrl = any(b.__module__ == "oold.model" and b.__name__ == "BaseController" for b in cls.__mro__)
    inherited = frozenset() if is_ctrl else _inherited_cls_iris(cls)
    for value in iri if isinstance(iri, list) else [iri]:
        if not isinstance(value, str):
            continue
        if is_ctrl:
            _put_controller(value, cls, _controller_types)
        elif value not in inherited:
            _put_type(value, cls, _TYPE_REGISTRY)


class _AutoLink:
    """Data descriptor backing a link field.

    Installed automatically for annotated ``x-oold-range`` fields (implicit
    form), or declared directly in a class body via :class:`Link` /
    :class:`LinkList` (explicit form). Both forms share this implementation, so
    runtime behaviour is identical.
    """

    def __init__(
        self,
        name: str | None = None,
        target: Any = None,
        many: bool = False,
        optional: bool = True,
        required_iri: bool = False,
    ):
        self.name = name
        self.target = target
        self.many = many
        # False only for the Link[T] / LinkList[T] form without a None arm
        self.optional = optional
        # x-oold-required-iri: the schema says this link must carry a reference
        self.required_iri = required_iri
        self.owner: Any = None

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)
        name = self.__dict__.get("name")
        raise AttributeError(f"{name!r} is a link; conditions cannot follow links, compare it with an IRI instead")

    def __set_name__(self, owner: type, name: str) -> None:
        # Only relevant for the explicit form (declared in the class body).
        if self.name is None:
            self.name = name
        self.owner = owner

    def _target_cls(self, owner: Any) -> Any:
        cached = self.__dict__.get("_resolved_target")
        if cached is not None:
            return cached
        target = self.target
        if target is None:
            # Explicit form declared as LinkList["Person"]() with no argument:
            # recover the type argument from __orig_class__, which typing sets
            # on the instance after __init__ (also inside a class body).
            orig = self.__dict__.get("__orig_class__")
            if orig is not None:
                args = get_args(orig)
                if args:
                    target = args[0]
        if hasattr(target, "__forward_arg__"):  # ForwardRef("Person")
            target = target.__forward_arg__
        if isinstance(target, str):
            import sys

            module = sys.modules.get(getattr(owner or self.owner, "__module__", ""), None)
            target = getattr(module, target, None) if module else None
        if target is not None:
            self.__dict__["_resolved_target"] = target
        return target

    def range_iri(self, owner: Any = None) -> Any:
        """Where the target's schema lives, for deriving ``x-oold-range``.

        ``Link[T]`` already names the target, so repeating it in
        ``OoldField(range=...)`` states the same thing twice and lets the two
        disagree. The schema is derived from the annotation instead.

        A **location**, not an identity. A consumer dereferences this: code
        generation fetches the target schema, and a form editor renders the
        targets it allows. ``get_cls_iri()`` answers identity - it merges the
        ``$id`` with the ``type`` field's default(s), which are the instances'
        rdf:type - so deriving the range from it published identities with
        nothing to fetch at them, such as a Wikidata class IRI. Where the two
        coincide nothing changes; where they differ, only ``$id`` is right.

        A class that does not say where its schema lives contributes no range.
        The property is still marked a reference by its ``format`` - the second
        signal in ``OOLD-EXT-68fa``.
        """
        target = self._target_cls(owner)
        extra = getattr(target, "model_config", {}).get("json_schema_extra") if target is not None else None
        if callable(extra) or not isinstance(extra, dict):
            return None
        return extra.get("$id") or None

    def __get__(self, obj: Any, objtype: Any = None) -> Any:
        if obj is None:
            if _Constructing.is_active():
                # A subclass may redeclare an inherited link field. Pydantic
                # checks the bases for a same-named attribute and rejects the
                # field if it finds one, so the descriptor has to stay invisible
                # while a class is being built - same reason the metaclass
                # carries the flag.
                raise AttributeError(self.name)
            # Class access returns the descriptor, so Person.knows == "x" can
            # build a Condition without any metaclass involvement.
            return self
        stored = obj._links.get(self.name)
        target = self._target_cls(objtype or type(obj))
        if self.many:
            if stored is None and not self.optional:
                # Never set, as opposed to explicitly empty - [] is a statement
                # about the elements, absence of the key is not. Same promise as
                # the to-one branch below, so the required=False escape keeps
                # its one-exception walk for lists too.
                raise LinkNotSet(
                    f"{self._subject(obj)}.{self.name} is declared mandatory but is "
                    f"not set. Declare it as Optional[LinkList[T]] if absence is data."
                )
            items = _batch_resolve(stored, target) if stored else []
            if not self.optional and any(item is None for item in items):
                # the declaration promised every element resolves
                missing = [r.iri for r, item in zip(stored, items, strict=False) if item is None]
                raise LinkUnresolvable(self._message(obj, missing))
            result = LinkResultList(items)._bind(obj, self.name, stored)
        elif stored is None:
            if not self.optional:
                # Raised on access, not at construction. The annotation says what
                # *reading* the link yields, not that every instance carries one:
                # graph data is routinely partial, and rejecting such objects when
                # they are built would make them unloadable. Declaring the link
                # mandatory states an intent to traverse it, so one try/except
                # around a whole chain replaces a guard at every hop.
                raise LinkNotSet(
                    f"{self._subject(obj)}.{self.name} is declared mandatory but is "
                    f"not set. Declare it as Optional[Link[T]] if absence is data."
                )
            result = None
        else:
            result = _batch_resolve([stored], target)[0]
            if result is None and not self.optional:
                raise LinkUnresolvable(self._message(obj, [stored.iri]))
        # Store the resolved value in the instance __dict__. This descriptor is
        # deliberately NON-data (no __set__), so from now on normal attribute
        # lookup finds the instance dict first and never calls back into Python:
        # warm link reads run at native speed (the functools.cached_property
        # pattern). Writes are still intercepted, by LinkedModel.__setattr__.
        obj.__dict__[self.name] = result
        return result

    @staticmethod
    def _subject(obj: Any) -> str:
        """``Person(ex:p3)``, or the class name alone when there is no IRI.

        In ``a.father.father.father`` every hop shares the class and attribute
        name, so only the subject identifies which hop failed.
        """
        get_iri = getattr(obj, "get_iri", None)
        iri = get_iri() if callable(get_iri) else None
        name = type(obj).__name__
        return f"{name}({iri})" if iri else name

    def _message(self, obj: Any, iris: list[Any]) -> str:
        listed = ", ".join(str(iri) for iri in iris if iri)
        return (
            f"{self._subject(obj)}.{self.name} is declared mandatory, but "
            f"{listed or 'the reference'} could not be resolved. The backend "
            f"answered without it - declare the link as optional if that is a "
            f"legitimate answer."
        )

    def set_value(self, obj: Any, value: Any) -> None:
        target = self._target_cls(type(obj))
        if self.many:
            obj._links[self.name] = [] if value is None else [_to_ref(v, target) for v in value]
        else:
            obj._links[self.name] = _to_ref(value, target)
        obj.__dict__.pop(self.name, None)  # invalidate the cached read

    def __eq__(self, other: Any) -> Any:  # type: ignore[override]
        return Condition(field=self.name, operator="eq", value=other)

    def __ne__(self, other: Any) -> Any:  # type: ignore[override]
        return Condition(field=self.name, operator="ne", value=other)

    def __hash__(self) -> int:
        return id(self)

    def iris(self, obj: Any) -> Any:
        stored = obj._links.get(self.name)
        if self.many:
            return [r.iri for r in (stored or []) if r is not None and r.iri]
        return stored.iri if stored is not None else None


class _LinkAnnotation:
    """Lets ``Link[T]`` / ``LinkList[T]`` stand in for the target annotation.

    A link has two types, and one annotation cannot state both: what you read is
    a resolved object, what you may write is that object *or* a reference to it
    (an IRI string, or a JSON object still to be constructed). Declaring the
    field as the descriptor type is what carries both - a type checker takes the
    ``__init__`` parameter and the assignment type from ``__set__`` and the
    attribute type from ``__get__`` (PEP 681).

    Pydantic is told to build the schema of the *target* instead, so the emitted
    JSON Schema is byte-identical to the plain annotation - ``$ref``, arrays and
    unions included - and forward references still resolve on ``model_rebuild``.
    """

    _many: ClassVar[bool] = False

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        args = get_args(source_type)
        target = args[0] if args else Any
        return handler(list[target] if cls._many else target)


class Link(_AutoLink, _LinkAnnotation, Generic[T]):
    """A to-one link. The recommended way to declare one.

    Two spellings, not equivalent to a type checker::

        employer: Link[Organization]                 # recommended
        employer = Link(Organization)                # not a pydantic field

    The annotation form types both directions: it reads as ``T`` and accepts a
    ``T``, an IRI or a JSON object on assignment. A bare ``Link[T]`` is
    required, like any other bare annotation, and promises a ``T`` - so a chain
    needs no guard per hop. ``Optional[Link[T]] = None`` declares the link
    optional, reading as ``T | None``. (``Link[T | None]`` says the same and
    keeps working, but is deprecated: optionality belongs outside, where every
    other pydantic field declares it.)
    """

    _many: ClassVar[bool] = False

    def __init__(self, target: type[T] | str | None = None):
        super().__init__(name=None, target=target, many=False)

    @overload
    def __get__(self, obj: None, objtype: Any = None) -> Link[T]: ...

    @overload
    def __get__(self, obj: object, objtype: Any = None) -> T: ...

    def __get__(self, obj: Any, objtype: Any = None) -> Any:
        return _AutoLink.__get__(self, obj, objtype)

    if TYPE_CHECKING:
        # Declared for the checker only. At runtime this stays a **non-data**
        # descriptor, so the instance __dict__ keeps shadowing it after the first
        # read - which is what makes a warm link read cost the same as a plain
        # field. Writes are intercepted by LinkedModel.__setattr__ instead, which
        # applies exactly the conversion declared here.
        def __set__(self, obj: object, value: T | str | Mapping[str, Any] | None) -> None: ...


class LinkList(_AutoLink, _LinkAnnotation, Generic[T]):
    """A to-many link. The recommended way to declare one.

    Two spellings, not equivalent to a type checker::

        knows: LinkList["Person"]                 # recommended
        knows = LinkList("Person")                # not a pydantic field

    The annotation form reads as ``LinkResultList[T]`` and accepts objects, IRIs
    or JSON objects on assignment. A bare ``LinkList[T]`` is required;
    ``Optional[LinkList[T]] = None`` says the list itself may be absent, while
    ``LinkList[T | None]`` says an element may not resolve - two different
    statements. Prefer either to ``list[Link[T]]``, which a checker reads as a
    list of descriptors.
    """

    _many: ClassVar[bool] = True

    def __init__(self, target: type[T] | str | None = None):
        super().__init__(name=None, target=target, many=True)

    @overload
    def __get__(self, obj: None, objtype: Any = None) -> LinkList[T]: ...

    @overload
    def __get__(self, obj: object, objtype: Any = None) -> LinkResultList[T]: ...

    def __get__(self, obj: Any, objtype: Any = None) -> Any:
        return _AutoLink.__get__(self, obj, objtype)

    if TYPE_CHECKING:
        # see Link.__set__ - checker-only, so the descriptor stays non-data
        def __set__(self, obj: object, value: Iterable[T | str | Mapping[str, Any]] | None) -> None: ...


def _excluded(info: Any, name: str) -> bool:
    """Whether the caller asked for an unset link to be left out."""
    if getattr(info, "exclude_none", False):
        return True
    if getattr(info, "exclude_unset", False) or getattr(info, "exclude_defaults", False):
        return True
    exclude = getattr(info, "exclude", None)
    return bool(exclude) and name in exclude


def _matches_link_default(cls: type, name: str, iris: Any) -> bool:
    """Whether a link still holds exactly the IRI(s) its field declares.

    A link value never reaches the field pydantic validates, so that field sits
    at ``None`` and pydantic's own ``exclude_defaults`` comparison always answers
    "not a default". The declared IRI lives in ``__link_defaults__`` instead, and
    is what a stored value has to be compared against.

    Both sides are read as lists: a to-one default seeded into a to-many link is
    stored as a one-element list, so the shapes differ while the value does not.
    """
    declared = getattr(cls, "__link_defaults__", {}).get(name)
    if declared is None:
        return False
    stored = iris if isinstance(iris, list) else [iris]
    return stored == (declared if isinstance(declared, list) else [declared])


def _alias_strings(alias: Any) -> list[str]:
    """Every name an alias can be given under.

    ``validation_alias`` is not always a string: ``AliasChoices`` holds several,
    and each may itself be an ``AliasPath``. Accepting only ``str`` left those
    payload keys for pydantic to validate against the *target* model.
    """
    if isinstance(alias, str):
        return [alias]
    choices = getattr(alias, "choices", None)
    if choices is not None:
        out = []
        for choice in choices:
            out.extend(_alias_strings(choice))
        return out
    path = getattr(alias, "path", None)
    if path and isinstance(path[0], str):
        return [path[0]]
    return []


def _link_aliases(cls: type) -> dict[str, str]:
    """alias -> field name, for link fields that declare one.

    Computed once per class in ``__pydantic_init_subclass__`` - it was rebuilt
    on every construction, which cost about a quarter of the time to build an
    object.
    """
    out: dict[str, str] = {}
    for name in getattr(cls, "__link_fields__", {}):
        field = cls.model_fields.get(name)
        for alias in (getattr(field, "validation_alias", None), getattr(field, "alias", None)):
            for text in _alias_strings(alias):
                out[text] = name
    return out


def _emit_inline(stored: Any) -> Any:
    """Serialise references that have no IRI, so they are not silently lost."""

    def one(ref: Any) -> Any:
        obj = getattr(ref, "_obj", None) if ref is not None else None
        if obj is None:
            return None
        return obj.model_dump(exclude_none=True) if hasattr(obj, "model_dump") else obj

    if isinstance(stored, list):
        return [one(r) for r in stored]
    return one(stored)


class LinkedBaseModel(BaseModel, LinkedApiMixin, metaclass=LinkedBaseModelMetaClass):
    """Base model supporting both implicit and explicit link declarations."""

    model_config = ConfigDict(ignored_types=(Link, LinkList, _AutoLink))

    _links: dict[str, Any] = PrivateAttr(default_factory=dict)
    # references assigned through __iris__ for names that are not link fields;
    # the shipped side-dict kept them, so reading them back has to work
    _extra_iris: dict[str, Any] = PrivateAttr(default_factory=dict)
    __link_fields__: ClassVar[dict[str, _AutoLink]] = {}
    __link_aliases__: ClassVar[dict[str, str]] = {}
    __required_links__: ClassVar[tuple[str, ...]] = ()
    __link_defaults__: ClassVar[dict[str, Any]] = {}

    @classmethod
    def oold_query(cls, item: Any) -> Any:
        """Resolve ``Model[...]`` against every registered resolver.

        A single IRI yields one instance, a list or a condition yields a list.
        Resolvers that cannot answer a structured query are skipped.
        """
        node_list: list = []
        for resolver in interface._resolvers.values():
            try:
                if isinstance(item, (str, list)):
                    nodes = resolver.resolve(
                        ResolveParam(
                            iris=[item] if isinstance(item, str) else item,
                            model_cls=cls,
                        )
                    ).nodes.values()
                else:
                    nodes = resolver.query(QueryParam(query=item, model_cls=cls)).nodes.values()
                node_list.extend(nodes)
            except NotImplementedError:
                continue
        # A query answers with what it found. An IRI the backend cannot place is
        # not a match, and keeping a None for it would contradict the element
        # type - unlike a to-many link, there is no declaration here promising
        # the result stays aligned with anything.
        node_list = [node for node in node_list if node is not None]
        if isinstance(item, str):
            return node_list[0] if node_list else None
        return LinkResultList(node_list) if node_list else None

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema_: Any, handler: Any) -> Any:
        """Write ``x-oold-range`` for links that only stated it in the annotation.

        Presence of ``x-oold-range`` is what makes a property a link, so a
        schema carrying only ``x-oold-link`` does not round-trip through code
        generation. ``Link[T]`` names the target already, so the keyword is
        derived from it rather than repeated in ``OoldField(range=...)``.

        Done here, not when the descriptor is installed: a forward reference is
        not resolvable at class-creation time, and a ``Field()`` object shared
        between models must not be mutated in place.
        """
        document = handler(core_schema_)
        try:
            schema = handler.resolve_ref_schema(document)
        except Exception:
            return document
        # A self-referential model comes back as {"$defs": …, "$ref": "#/$defs/X"},
        # which leaves the *document* without the $id the OO-LD document tier
        # requires - the $id sits on the definition instead. Carry it up, so the
        # emitted document identifies itself either way.
        if isinstance(document, dict) and isinstance(schema, dict) and document is not schema:
            identifier = schema.get("$id")
            if identifier and "$id" not in document:
                document["$id"] = identifier
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not properties:
            return document
        link_fields = cls.__link_fields__
        aliases = cls.__link_aliases__
        required = schema.get("required")
        for key, prop in properties.items():
            name = key if key in link_fields else aliases.get(key)
            descr = link_fields.get(name) if name else None
            if descr is None or not isinstance(prop, dict):
                continue
            if descr.required_iri:
                # A schema states requiredness through the standard `required`
                # array and nothing else. A link is never required at the
                # pydantic level - its value is routed out of the payload before
                # validation - so pydantic leaves it out and it is added here.
                if required is None:
                    required = schema["required"] = []
                if key not in required:
                    required.append(key)
                # ... and a required property may not also declare a default:
                # nothing satisfies both, and a consumer generating an instance
                # from this schema produces one its own schema rejects.
                prop.pop("default", None)
            # x-oold-required-iri and x-oold-link are oold-python annotations on
            # a *field*. The first carries requiredness across the point where
            # the property has to leave `required` so the generated field is
            # Optional (see generator.preprocess); the second marks a link whose
            # target comes from the annotation. Neither is in the OO-LD keyword
            # vocabulary, so neither belongs in a published document.
            prop.pop("x-oold-required-iri", None)
            if not (prop.get("x-oold-range") or prop.get("range")):
                iri = descr.range_iri(cls)
                if iri:
                    prop["x-oold-range"] = iri
            prop.pop("x-oold-link", None)
            _as_reference(prop, descr.many)
        return document

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        if not links_enabled():
            # Plain-pydantic mode: install nothing. Link fields keep the
            # semantics their annotation already states - a nested model, not
            # an IRI reference - so the class behaves exactly like a plain
            # BaseModel without touching the declaration.
            cls.__link_fields__ = {}
            return
        links: dict[str, _AutoLink] = dict(getattr(cls, "__link_fields__", {}))
        # Explicit form: descriptors declared directly in the class body.
        for klass in reversed(cls.__mro__):
            for key, value in vars(klass).items():
                if isinstance(value, _AutoLink):
                    links[key] = value
        # Implicit form: annotated fields carrying a range keyword.
        for name, field in cls.model_fields.items():
            extra = field.json_schema_extra
            extra = extra if isinstance(extra, dict) else {}
            rng = extra.get("x-oold-range", extra.get("range"))
            # x-oold-link marks a link whose target comes from the annotation;
            # a Link[...] / LinkList[...] annotation says the same on its own
            if not rng and not extra.get("x-oold-link") and not _is_link_annotation(field.annotation):
                continue
            target, many, optional = _extract_target(field.annotation)
            if isinstance(rng, str) and not isinstance(target, type):
                target = rng
            # Requiredness follows the annotation, as it does for every other
            # pydantic field: a bare Link[T] is required, Optional[Link[T]] or a
            # declared default is not. An explicit required= stays the
            # override - which is also what keeps the legacy keyword form
            # unchanged, since there the annotation never says Link[...] and
            # `optional` is always True.
            required_iri = _derive_required_iri(
                optional,
                extra.get("x-oold-required-iri"),
                name in getattr(cls, "__link_defaults__", {}),
            )
            descr = _AutoLink(name, target, many, optional, required_iri)
            setattr(cls, name, descr)
            links[name] = descr
        cls.__link_fields__ = links
        # per-class constants, so construction does not recompute them
        cls.__link_aliases__ = _link_aliases(cls)
        cls.__required_links__ = tuple(n for n, d in links.items() if d.required_iri)
        _register_class(cls)

    def __init__(self, *args: Any, **data: Any) -> None:
        # The shipped model accepts another model as the first positional
        # argument as a cast shorthand: Target(source, extra="value").
        if args and isinstance(args[0], BaseModel):
            source = args[0]
            base = source._raw_dict() if hasattr(source, "_raw_dict") else source.model_dump()
            base.pop("type", None)
            data = {**{k: v for k, v in base.items() if v is not None}, **data}
        elif args:
            raise TypeError(f"{type(self).__name__}() takes no positional arguments other than a source model")
        link_fields = type(self).__link_fields__
        # Route link values out of the payload before pydantic validates - by
        # field name and by alias, since a payload built with by_alias=True uses
        # the alias and would otherwise be validated against the target model.
        aliases = type(self).__link_aliases__
        link_data = {}
        for key in list(data):
            name = key if key in link_fields else aliases.get(key)
            if name is not None:
                link_data[name] = data.pop(key)
        super().__init__(**data)
        # Pydantic writes each field's default into __dict__, and an entry there
        # shadows a non-data descriptor - so an unset link would keep returning
        # that default (None) and never reach __get__. Dropping the entries hands
        # unset links back to the descriptor, which answers [] for to-many and
        # None for to-one. That is what makes a non-Optional list annotation
        # truthful rather than a lie about a value that is really None.
        for _name in link_fields:
            self.__dict__.pop(_name, None)
        # A link field's pydantic default is stripped, so seed the declared IRI
        # here - the link then resolves lazily like any other, instead of the
        # default being lost or fetched on every construction.
        for _name, _iris in type(self).__link_defaults__.items():
            if _name in link_fields and _name not in link_data:
                link_data[_name] = _iris
        for key, value in link_data.items():
            self._set_link(key, value)
        # Presence, not truthiness: JSON Schema `required` demands the key, and
        # an explicitly empty list satisfies it - the emitted schema accepts
        # {"f": []}, so construction must too, or stored documents with an
        # empty-but-present list become unconstructible during resolution.
        missing = [name for name in type(self).__required_links__ if name not in self._links]
        if missing:
            # x-oold-required-iri, enforced as the legacy binding did. It raised
            # on the mere presence of the keyword; this raises on a true value,
            # so required_iri=False no longer means "required".
            raise ValueError(f"{', '.join(sorted(missing))} is required but not set")

    def _set_link(self, name: str, value: Any) -> None:
        """Store one supplied link value.

        The hook a notation overrides to interpret the value - a union arm has
        to decide literal from reference. Doing it here rather than after
        ``__init__`` returns is what lets the required-link check see the links
        a subclass sets: it ran before them, and reported every required link of
        a notation model as missing.
        """
        type(self).__link_fields__[name].set_value(self, value)

    def __eq__(self, other: Any) -> bool:
        """Compare by data, not by what happens to be cached.

        Resolving a link stores the resolved object in ``__dict__`` (that is
        what makes warm reads native-speed), and pydantic's ``__eq__`` compares
        ``__dict__`` - so reading a link would otherwise change the result of a
        comparison. Links are compared by their stored references instead, and
        the remaining fields the normal way.
        """
        if other.__class__ is not self.__class__:
            return NotImplemented
        # Compare the same state pydantic does - extras and private attributes
        # included. Looking at __dict__ alone made two models with different
        # extra="allow" fields compare equal.
        if self.__pydantic_extra__ != other.__pydantic_extra__:
            return False
        if self.__pydantic_private__ != other.__pydantic_private__:
            return False
        links = type(self).__link_fields__
        if links:
            mine = {k: v for k, v in self.__dict__.items() if k not in links}
            theirs = {k: v for k, v in other.__dict__.items() if k not in links}
            if mine != theirs:
                return False
            return all(links[name].iris(self) == links[name].iris(other) for name in links)
        return self.__dict__ == other.__dict__

    __hash__ = None  # type: ignore[assignment]
    """Unhashable, as pydantic models are.

    An earlier ``__hash__ = id(self)`` made models hashable, so ``set(models)``
    deduplicated by identity instead of raising - silently different from both
    the legacy binding and plain pydantic.
    """

    def __copy__(self) -> Self:
        # Reading a link caches the resolved value (including a bound
        # LinkResultList) in __dict__ so warm reads bypass the descriptor.
        # Drop cached links during copy so the new instance never holds a list
        # still bound to self and re-binds cleanly on next read.
        cached = {name: self.__dict__.pop(name) for name in type(self).__link_fields__ if name in self.__dict__}
        try:
            copied = super().__copy__()
        finally:
            self.__dict__.update(cached)
        if copied.__pydantic_private__ is not None:
            if "_links" in copied.__pydantic_private__:
                copied.__pydantic_private__["_links"] = {
                    k: list(v) if isinstance(v, list) else v for k, v in self._links.items()
                }
            if "_extra_iris" in copied.__pydantic_private__:
                copied.__pydantic_private__["_extra_iris"] = dict(self._extra_iris)
        return copied

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        # Excluding cached link entries from __dict__ avoids copying a bound
        # LinkResultList while the new instance lacks __pydantic_private__, and
        # prevents an unbound copy from shadowing the descriptor on the copy.
        cached = {name: self.__dict__.pop(name) for name in type(self).__link_fields__ if name in self.__dict__}
        try:
            return super().__deepcopy__(memo)
        finally:
            self.__dict__.update(cached)

    def __getstate__(self) -> dict[Any, Any]:
        state = super().__getstate__()
        links = type(self).__link_fields__
        if links and state.get("__dict__"):
            state["__dict__"] = {k: v for k, v in state["__dict__"].items() if k not in links}
        return state

    def __setattr__(self, name: str, value: Any, internal: bool = False) -> None:
        # internal=True means "write the value as given": BaseController passes
        # it through to bypass link handling for controller-only state.
        if name == "__iris__":
            # a property with a setter on the mixin - pydantic would otherwise
            # reject it as "no field __iris__"
            LinkedApiMixin.__iris__.fset(self, value)
            return
        if internal:
            super().__setattr__(name, value)
            return
        # Targeted: only link names are routed to the descriptor. Needed because
        # pydantic's own __setattr__ writes model fields straight into __dict__,
        # bypassing a data descriptor's __set__ (which would leave the link
        # storage and its cache stale). Every other write stays native, and
        # BaseModel already defines __setattr__, so this adds no new slot cost.
        descr = type(self).__link_fields__.get(name)
        if descr is not None:
            descr.set_value(self, value)
        else:
            super().__setattr__(name, value)

    @model_serializer(mode="wrap")
    def _serialize_links(self, handler: Any, info: SerializationInfo) -> dict[str, Any]:
        # Reading a link caches the resolved object in __dict__, where pydantic's
        # own serializer then finds it and serialises it as the declared type.
        # For a to-many link that could not be fully resolved the cache holds a
        # None among the objects, and `list[Bar]` has no way to render it:
        # serialising after such a read died with "type object 'NoneType' has no
        # attribute 'model_fields'". The link keys are replaced below in any
        # case, so the cache is hidden from the handler rather than repaired.
        cached = {}
        for _name in type(self).__link_fields__:
            if _name in self.__dict__:
                cached[_name] = self.__dict__.pop(_name)
        try:
            d = handler(self)
        finally:
            self.__dict__.update(cached)
        fields = type(self).model_fields
        by_alias = bool(getattr(info, "by_alias", False))
        for name, descr in type(self).__link_fields__.items():
            # honour by_alias: every other key does, so writing the link under
            # its field name produced a payload mixing both spellings. The key
            # is never in `d` to compare against - link values are routed out of
            # __dict__ - so the decision comes from the serialisation context.
            name_out = name
            if by_alias:
                field = fields.get(name)
                alias = getattr(field, "serialization_alias", None) or getattr(field, "alias", None)
                if isinstance(alias, str):
                    name_out = alias
            iris = descr.iris(self)
            if iris:
                d.pop(name, None)
                # A link left at the IRI its field declares is a default like
                # any other. handler() cannot apply exclude_defaults to it,
                # because the field it compares was emptied by the binding.
                if getattr(info, "exclude_defaults", False) and _matches_link_default(type(self), name, iris):
                    continue
                d[name_out] = iris
                continue
            stored = self._links.get(name)
            if stored is None:
                # No value: never set, or explicitly cleared with `= None`.
                # Those are the same statement, and the legacy binding emits
                # neither - so distinguishing them left an explicit null behind
                # after a caller had cleared the link.
                #
                # The key holds None, as the legacy binding does, but only when
                # the caller has not asked for exactly this to be left out.
                # Writing it unconditionally runs *after* handler() has applied
                # the exclusions, which would leak an explicit null past
                # exclude_none, exclude_unset, exclude_defaults and
                # exclude={...} into every stored document.
                d.pop(name, None)
                if not _excluded(info, name):
                    d[name_out] = None
                continue
            # Set, but nothing to reference: either an explicit empty list - a
            # different statement from "unset" and one that must round-trip - or
            # an inline object with no IRI, which has to serialise nested rather
            # than vanish, since cast() is built on this.
            d.pop(name, None)
            d[name_out] = _emit_inline(stored)
        return d


# Downstream subclasses this metaclass by name, so the name is public API and
# must stay bound to whatever metaclass LinkedBaseModel actually uses.
LinkedQueryMeta = LinkedBaseModelMetaClass
