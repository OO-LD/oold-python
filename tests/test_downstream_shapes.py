"""Declaration shapes that only appear in generated downstream packages.

Both are cases the shipped binding tolerates by accident and the descriptor
binding broke on the first real run against a generated package:

1. a subclass **redeclaring** an inherited link field - pydantic inspects the
   bases for a same-named attribute and rejects the field when it finds one, and
   the installed descriptor is exactly such an attribute;
2. a link field whose declared default is ``T.parse_obj("<iri>")`` - a default
   that can only ever raise, and which pydantic evaluates as soon as the link
   value is routed out of the payload.
"""

import contextlib

import pytest
from pydantic import Field
from pydantic.v1 import BaseModel as BaseModelV1
from pydantic.v1 import Field as FieldV1

from oold.model._descriptor import LinkedBaseModel, OoldField
from oold.model.v1._descriptor import LinkedBaseModel as LinkedBaseModelV1


class Target(LinkedBaseModel):
    id: str | None = None
    label: str | None = None


class TargetV1(BaseModelV1):
    id: str | None = None
    label: str | None = None


class _PickleChildV2(LinkedBaseModel):
    id: str
    label: str | None = None


class _PickleParentV2(LinkedBaseModel):
    id: str
    children: list[_PickleChildV2] | None = Field(None, json_schema_extra={"range": "_PickleChildV2"})


class _PickleChildV1(LinkedBaseModelV1):
    id: str
    label: str | None = None


class _PickleParentV1(LinkedBaseModelV1):
    id: str
    children: list[_PickleChildV1] | None = FieldV1(None, range="_PickleChildV1")


def test_subclass_may_redeclare_a_link_field():
    class Base(LinkedBaseModel):
        id: str
        ref: Target | None = Field(None, json_schema_extra={"range": "Target"})

    class Derived(Base):
        # narrowing or re-annotating an inherited link is what generated
        # packages do whenever a subschema restates a property
        ref: Target | None = Field(None, json_schema_extra={"range": "Target"})

    d = Derived(id="ex:d", ref="ex:t")
    assert d.link_iris("ref") == "ex:t"


def test_subclass_may_redeclare_a_link_field_v1():
    class Base(LinkedBaseModelV1):
        id: str
        ref: TargetV1 | None = FieldV1(None, range="Target")

    class Derived(Base):
        ref: TargetV1 | None = FieldV1(None, range="Target")

    d = Derived(id="ex:d", ref="ex:t")
    assert d.link_iris("ref") == "ex:t"


def _explode(_cls):
    raise ValueError("a model cannot be parsed from an IRI string")


def test_link_field_default_is_never_evaluated():
    """The declared default is dead weight - the descriptor owns the value."""

    class M(LinkedBaseModel):
        id: str
        ref: Target = Field(
            default_factory=lambda: _explode(Target),
            json_schema_extra={"range": "Target"},
        )

    assert M(id="ex:m").link_iris("ref") is None  # unset, default not evaluated
    assert M(id="ex:m", ref="ex:t").link_iris("ref") == "ex:t"


def test_link_field_default_is_never_evaluated_v1():
    class M(LinkedBaseModelV1):
        id: str
        ref: TargetV1 = FieldV1(default_factory=lambda: _explode(TargetV1), range="Target")

    assert M(id="ex:m").link_iris("ref") is None
    assert M(id="ex:m", ref="ex:t").link_iris("ref") == "ex:t"


@pytest.mark.parametrize("base", [LinkedBaseModel, LinkedBaseModelV1])
def test_setattr_accepts_the_internal_flag(base):
    """``BaseController.__setattr__`` forwards ``internal=`` to the model."""
    field = Field if base is LinkedBaseModel else FieldV1
    extra = {"json_schema_extra": {"range": "Target"}} if base is LinkedBaseModel else {"range": "Target"}
    target = Target if base is LinkedBaseModel else TargetV1

    class M(base):
        id: str
        ref: target | None = field(None, **extra)

    m = M(id="ex:m")
    # internal=True writes the value as given, bypassing link handling
    m.__setattr__("id", "ex:other", internal=True)
    assert m.id == "ex:other"


def test_v1_to_json_encodes_non_json_types():
    """dict() leaves UUID/datetime as objects; to_json() must not."""
    import json
    from datetime import datetime, timezone
    from uuid import UUID

    class Doc(LinkedBaseModelV1):
        uuid: UUID
        at: datetime
        ref: TargetV1 | None = FieldV1(None, range="Target")

    doc = Doc(
        uuid=UUID("6dd0a5aa-8b53-4b0f-8a1d-2b1b1a1f0c11"),
        at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        ref="ex:t",
    )
    out = doc.to_json()
    assert out["uuid"] == "6dd0a5aa-8b53-4b0f-8a1d-2b1b1a1f0c11"
    assert out["ref"] == "ex:t"
    json.dumps(out)  # the whole point: the result is JSON-serialisable


def test_unset_links_honour_the_exclude_flags():
    """The unset-key was written after handler(), so it survived every
    exclusion - putting an explicit null into every stored document."""

    class M(LinkedBaseModel):
        id: str
        one: Target | None = Field(None, json_schema_extra={"range": "Target"})
        links: list[Target] | None = Field(None, json_schema_extra={"range": "Target"})

    M.model_rebuild()
    m = M(id="ex:m", one="ex:1")
    assert "links" not in m.to_json()
    assert "links" not in m.model_dump(exclude_none=True)
    assert "links" not in m.model_dump(exclude={"links"})
    assert m.model_dump()["links"] is None  # still there when nothing is excluded


def test_deepcopy_keeps_links_as_references():
    """Ref.__getattr__ delegated dunders to resolve(), so copy.deepcopy asked
    for __deepcopy__ and got the target back - replacing every Ref with a copy
    of the object it pointed at."""
    import copy

    class M(LinkedBaseModel):
        id: str
        ref: Target | None = Field(None, json_schema_extra={"range": "Target"})

    m = M(id="ex:m", ref="ex:1")
    copied = copy.deepcopy(m)
    assert copied.link_iris("ref") == "ex:1"
    assert copied.to_json()["ref"] == "ex:1"


def test_optional_wrapping_a_link_is_optional():
    """Optional[Link[T]] and Link[T | None] mean the same thing; the union was
    only honoured when it came *after* the Link. A bare Link[T] is required,
    as a bare annotation is everywhere else in pydantic."""
    from typing import Optional

    from oold.model import Link, LinkNotResolved

    class M(LinkedBaseModel):
        id: str
        outer: Optional[Link[Target]] = OoldField()  # noqa: UP045 - the spelling under test
        inner: Link["Target | None"] = OoldField()
        mandatory: Link[Target] = OoldField()

    M.model_rebuild()
    with pytest.raises(ValueError, match="mandatory is required"):
        M(id="ex:m")
    m = M(id="ex:m", mandatory="ex:1")
    assert m.outer is None
    assert m.inner is None

    class Sparse(LinkedBaseModel):
        id: str
        # the escape hatch: reads as Target, but the schema does not demand it
        loose: Link[Target] = OoldField(required=False)

    Sparse.model_rebuild()
    s = Sparse(id="ex:s")
    with pytest.raises(LinkNotResolved):
        _ = s.loose


def test_a_shared_field_info_is_not_mutated():
    """Field() objects get reused across models; neutralising in place stripped
    the default process-wide, including from plain BaseModels."""
    from pydantic import BaseModel

    shared = Field(default_factory=list, json_schema_extra={"range": "Target"})

    class Linked(LinkedBaseModel):
        id: str
        links: list[Target] | None = shared

    class Plain(BaseModel):
        links: list[int] | None = shared

    assert Plain().links == []
    assert shared.default_factory is not None


def test_annotated_link_default_is_never_evaluated():
    """A Field() in Annotated metadata was not seen, so its default survived."""
    from typing import Annotated

    class M(LinkedBaseModel):
        id: str
        ref: Annotated[Target, Field(default_factory=lambda: _explode(Target), json_schema_extra={"range": "Target"})]

    assert M(id="ex:m").link_iris("ref") is None
    assert M(id="ex:m", ref="ex:t").link_iris("ref") == "ex:t"


def test_models_are_unhashable_like_pydantic():
    class M(LinkedBaseModel):
        id: str

    with pytest.raises(TypeError):
        hash(M(id="ex:m"))


def test_extras_take_part_in_equality():
    from pydantic import ConfigDict

    class E(LinkedBaseModel):
        model_config = ConfigDict(extra="allow")
        id: str

    assert E(id="ex:a", foo=1) != E(id="ex:a", foo=2)


def test_a_type_array_registers_under_every_iri():
    from pydantic import ConfigDict

    # the descriptor module's own registry: it is only the same object as
    # oold.model._types when the binding is active, and this file always
    # exercises the descriptor classes directly
    from oold.model._descriptor import _TYPE_REGISTRY

    class TA(LinkedBaseModel):
        model_config = ConfigDict(json_schema_extra={"$id": "ex:TAid"})
        type: list[str] | None = ["ex:TA1", "ex:TA2"]

    assert TA.get_cls_iri() == ["ex:TAid", "ex:TA1", "ex:TA2"]
    assert all(_TYPE_REGISTRY.get(i) is TA for i in ("ex:TAid", "ex:TA1", "ex:TA2"))
    assert TA().type == ["ex:TA1", "ex:TA2"]  # serialisation keeps the array


def test_v1_dict_does_not_depend_on_whether_a_link_was_read():
    class T1(LinkedBaseModelV1):
        id: str
        type: str | None = "v1s:T"

    class M1(LinkedBaseModelV1):
        id: str
        type: str | None = "v1s:M"
        links: list[T1] | None = FieldV1(None, range="v1s:T")

    M1.update_forward_refs()
    m = M1(id="v1s:m", links=["v1s:unresolvable"])
    before = m.dict()
    with contextlib.suppress(Exception):
        _ = m.links  # caches whatever resolution produced
    assert m.dict() == before, "reading a link changed the serialised output"


def test_link_fields_honour_aliases_in_both_directions():
    """Every other key honours by_alias, so a link under its field name made a
    payload that mixed both spellings - and a by_alias payload could not be read
    back, because the alias was left for pydantic to validate against the target."""

    class M(LinkedBaseModel):
        id: str
        one: Target | None = Field(None, alias="oneAlias", json_schema_extra={"range": "Target"})

    m = M(**{"id": "ex:m", "oneAlias": "ex:1"})
    assert m.link_iris("one") == "ex:1"
    assert m.model_dump(by_alias=True, exclude_none=True)["oneAlias"] == "ex:1"
    assert m.model_dump(exclude_none=True)["one"] == "ex:1"


def test_oold_field_accepts_a_default_factory():
    class M(LinkedBaseModel):
        id: str
        links: list[Target] = OoldField(default_factory=list, range="Target")

    assert M(id="ex:m").link_iris("links") == []


def test_a_declared_default_iri_survives(linked_store):
    """The pydantic-level default has to be stripped - it is evaluated on every
    construction and generated code spells it as a backend call - but the IRI it
    names is the declaration, not dead weight. Dropping it outright lost the
    default, and the field read back as None."""
    linked_store("ex", {"ex:dflt": {"id": "ex:dflt", "label": "default target"}})

    class M(LinkedBaseModel):
        id: str
        # exactly what datamodel-code-generator emits for `"default": "ex:dflt"`
        ref: Target | None = Field(
            default_factory=lambda: Target.model_validate("ex:dflt"),
            json_schema_extra={"range": "Target"},
        )

    M.model_rebuild()
    m = M(id="ex:m")
    assert m.link_iris("ref") == "ex:dflt"  # recorded without resolving
    assert m.ref is not None and m.ref.label == "default target"
    assert m.to_json()["ref"] == "ex:dflt"
    # an explicit value still wins over the default
    assert M(id="ex:m", ref="ex:other").link_iris("ref") == "ex:other"


def test_clearing_a_link_removes_it_from_the_payload():
    """`m.one = None` and "never set" are the same statement. Treating them
    differently left an explicit null behind after a caller had cleared it."""

    class M(LinkedBaseModel):
        id: str
        one: Target | None = Field(None, json_schema_extra={"range": "Target"})

    M.model_rebuild()
    m = M(id="ex:m", one="ex:1")
    m.one = None
    assert m.one is None
    assert "one" not in m.to_json()


def test_serialising_after_a_partial_resolution(linked_store):
    """Reading a to-many link caches the result in __dict__, where pydantic's
    own serializer finds it. When one entry could not be resolved the cache
    holds a None among the objects, and `list[Target]` cannot render it -
    to_json() died with "type object 'NoneType' has no attribute
    model_fields"."""
    linked_store("ex", {"ex:ok": {"id": "ex:ok", "label": "resolvable"}})

    class M(LinkedBaseModel):
        id: str
        refs: list[Target] | None = Field(None, json_schema_extra={"range": "Target"})

    M.model_rebuild()
    m = M(id="ex:m", refs=["ex:ok", "ex:missing"])
    assert [r.label if r else None for r in m.refs] == ["resolvable", None]
    assert m.to_json()["refs"] == ["ex:ok", "ex:missing"]


@pytest.mark.parametrize("base", [LinkedBaseModel, LinkedBaseModelV1], ids=["v2", "v1"])
def test_deepcopy_after_reading_to_many_link_rebinds_and_isolates(base):
    """Reading a to-many link caches a bound LinkResultList in __dict__.
    copy.deepcopy() used to replay LinkResultList.append() while the new owner
    had no _links yet, raising AttributeError. The copy must succeed, re-bind
    to itself on next read, and stay isolated from the original."""
    import copy

    field = Field if base is LinkedBaseModel else FieldV1
    extra = {"json_schema_extra": {"range": "Item"}} if base is LinkedBaseModel else {"range": "Item"}

    class Item(base):
        id: str | None = None
        name: str

    class Container(base):
        id: str
        items: list[Item] | None = field(None, **extra)

    if base is LinkedBaseModel:
        Container.model_rebuild()
    else:
        Container.update_forward_refs(Item=Item)

    orig = Container(id="ex:c", items=[Item(id="ex:i1", name="first")])
    # Reading caches the bound LinkResultList in orig.__dict__["items"].
    assert [x.name for x in orig.items] == ["first"]
    assert "items" in orig.__dict__

    copied = copy.deepcopy(orig)
    # Original keeps its cached list bound to itself; copy re-binds on read.
    assert orig.__dict__["items"]._owner is orig
    assert "items" not in copied.__dict__
    assert [x.name for x in copied.items] == ["first"]
    assert copied.items._owner is copied
    assert copied.items[0] is not orig.items[0]

    # Mutating the copied list syncs to copied._links without affecting orig.
    copied.items[0].name = "edited"
    copied.items.append(Item(id="ex:i2", name="second"))
    assert orig.items[0].name == "first"
    assert [x.name for x in orig.items] == ["first"]
    assert orig.to_json()["items"] == ["ex:i1"]
    assert copied.to_json()["items"] == ["ex:i1", "ex:i2"]


@pytest.mark.parametrize("base", [LinkedBaseModel, LinkedBaseModelV1], ids=["v2", "v1"])
def test_deepcopy_controller_reading_to_many_link_in_init(base):
    """Downstream controllers (e.g. DataToolMixin.__init__) read a to-many link
    during __init__ and later pass the instance to copy.deepcopy()."""
    import copy

    from oold.model import BaseController

    field = Field if base is LinkedBaseModel else FieldV1
    extra = {"json_schema_extra": {"range": "Storage"}} if base is LinkedBaseModel else {"range": "Storage"}

    class Storage(base):
        id: str | None = None
        name: str

    class ServerModel(base):
        id: str
        storage_locations: list[Storage] | None = field(None, **extra)

    class ServerController(BaseController, ServerModel):
        auto_archive: bool = True

        def __init__(self, **data):
            super().__init__(**data)
            if self.auto_archive:
                # Implicit read during init, matching DataToolMixin.__init__
                self.__setattr__("_archive_count", len(self.storage_locations), internal=True)

    if base is LinkedBaseModel:
        ServerModel.model_rebuild()
        ServerController.model_rebuild()
    else:
        ServerModel.update_forward_refs(Storage=Storage)
        ServerController.update_forward_refs(Storage=Storage)

    srv = ServerController(id="ex:srv", storage_locations=[Storage(id="ex:db1", name="db")])
    copied = copy.deepcopy(srv)
    assert copied._archive_count == 1
    assert [s.name for s in copied.storage_locations] == ["db"]
    assert copied.storage_locations._owner is copied
    assert copied.storage_locations[0] is not srv.storage_locations[0]


@pytest.mark.parametrize("base", [LinkedBaseModel, LinkedBaseModelV1], ids=["v2", "v1"])
def test_shallow_copy_and_model_copy_after_to_many_link_read(base):
    """copy.copy() and model_copy()/copy() must not leave the copy holding a
    LinkResultList still bound to the original, nor fail when deep-copying
    with update=..."""
    import copy

    field = Field if base is LinkedBaseModel else FieldV1
    extra = {"json_schema_extra": {"range": "Item"}} if base is LinkedBaseModel else {"range": "Item"}

    class Item(base):
        id: str
        name: str

    class Container(base):
        id: str
        items: list[Item] | None = field(None, **extra)

    if base is LinkedBaseModel:
        Container.model_rebuild()
    else:
        Container.update_forward_refs(Item=Item)

    orig = Container(id="ex:c", items=[Item(id="ex:i1", name="first")])
    _ = orig.items

    shallow = copy.copy(orig)
    assert shallow.items._owner is shallow
    shallow.items.append(Item(id="ex:i2", name="second"))
    assert orig.to_json()["items"] == ["ex:i1"]
    assert shallow.to_json()["items"] == ["ex:i1", "ex:i2"]

    if base is LinkedBaseModel:
        deep_mc = orig.model_copy(deep=True)
        deep_upd = orig.model_copy(deep=True, update={"id": "ex:c2"})
        shallow_mc = orig.model_copy(deep=False)
    else:
        deep_mc = orig.copy(deep=True)
        deep_upd = orig.copy(deep=True, update={"id": "ex:c2"})
        shallow_mc = orig.copy(deep=False)

    for variant in (deep_mc, deep_upd, shallow_mc):
        assert variant.items._owner is variant
    assert deep_mc.items[0] is not orig.items[0]
    assert deep_upd.id == "ex:c2"
    assert deep_upd.items[0] is not orig.items[0]
    shallow_mc.items.append(Item(id="ex:i3", name="third"))
    assert orig.to_json()["items"] == ["ex:i1"]
    assert shallow_mc.to_json()["items"] == ["ex:i1", "ex:i3"]


@pytest.mark.parametrize("base", [LinkedBaseModel, LinkedBaseModelV1], ids=["v2", "v1"])
def test_standalone_link_result_list_copy_and_deepcopy_are_unbound(base):
    """Copying a LinkResultList directly must return an unbound copy without
    copying the owner or mutating the owner's cached list."""
    import copy

    field = Field if base is LinkedBaseModel else FieldV1
    extra = {"json_schema_extra": {"range": "Item"}} if base is LinkedBaseModel else {"range": "Item"}

    class Item(base):
        id: str
        name: str

    class Container(base):
        id: str
        items: list[Item] | None = field(None, **extra)

    if base is LinkedBaseModel:
        Container.model_rebuild()
    else:
        Container.update_forward_refs(Item=Item)

    orig = Container(id="ex:c", items=[Item(id="ex:i1", name="first")])
    bound = orig.items

    shallow = copy.copy(bound)
    assert shallow._owner is None
    assert shallow._field is None
    assert orig.__dict__["items"] is bound
    shallow.append(Item(id="ex:i2", name="second"))
    assert [x.id for x in orig.items] == ["ex:i1"]
    assert orig.to_json()["items"] == ["ex:i1"]

    deep = copy.deepcopy(bound)
    assert deep._owner is None
    assert deep._field is None
    assert deep[0] is not bound[0]
    deep[0].name = "changed"
    deep.append(Item(id="ex:i3", name="third"))
    assert orig.items[0].name == "first"
    assert orig.to_json()["items"] == ["ex:i1"]


def test_deepcopy_after_resolved_to_many_link_skips_extra_fetches_and_keeps_unresolved(linked_store):
    """Resolved refs survive deepcopy without extra backend calls, and
    unresolved slots keep their IRIs across deepcopy and subsequent appends."""
    import copy

    from oold.backend.document_store import SimpleDictDocumentStore
    from oold.backend.interface import SetResolverParam, set_resolver

    calls = []

    class CountingStore(SimpleDictDocumentStore):
        def resolve_iris(self, iris):
            calls.append(list(iris))
            return super().resolve_iris(iris)

    store = CountingStore()
    store.store_json_dicts({"dc:ok": {"id": "dc:ok", "label": "resolved"}})
    set_resolver(SetResolverParam(iri="dc", resolver=store))

    class M(LinkedBaseModel):
        id: str
        refs: list[Target] | None = Field(None, json_schema_extra={"range": "Target"})

    M.model_rebuild()

    # Fully resolved: reading the copy should not hit the backend again.
    resolved_only = M(id="dc:m1", refs=["dc:ok"])
    assert [r.label for r in resolved_only.refs] == ["resolved"]
    fetches_before = len(calls)
    copied_ok = copy.deepcopy(resolved_only)
    assert [r.label for r in copied_ok.refs] == ["resolved"]
    assert len(calls) == fetches_before
    assert copied_ok.refs[0] is not resolved_only.refs[0]

    # Partial resolution: unresolved IRI must survive deepcopy + append.
    partial = M(id="dc:m2", refs=["dc:ok", "dc:missing"])
    assert [r.label if r else None for r in partial.refs] == ["resolved", None]
    copied_partial = copy.deepcopy(partial)
    assert copied_partial.to_json()["refs"] == ["dc:ok", "dc:missing"]
    assert [r.label if r else None for r in copied_partial.refs] == ["resolved", None]
    copied_partial.refs.append(Target(id="dc:new", label="added"))
    assert copied_partial.to_json()["refs"] == ["dc:ok", "dc:missing", "dc:new"]
    assert partial.to_json()["refs"] == ["dc:ok", "dc:missing"]


@pytest.mark.parametrize("base", [LinkedBaseModel, LinkedBaseModelV1], ids=["v2", "v1"])
def test_deepcopy_handles_cyclic_links_after_read(base):
    """A cyclic graph read through a to-many link must deepcopy cleanly
    without infinite recursion and preserve object identity inside the copy."""
    import copy

    field = Field if base is LinkedBaseModel else FieldV1
    extra = {"json_schema_extra": {"range": "Node"}} if base is LinkedBaseModel else {"range": "Node"}

    class Node(base):
        id: str
        parent: "Node | None" = field(None, **extra)
        children: "list[Node] | None" = field(None, **extra)

    if base is LinkedBaseModel:
        Node.model_rebuild()
    else:
        Node.update_forward_refs(Node=Node)

    root = Node(id="ex:root")
    child = Node(id="ex:child", parent=root)
    root.children = [child]
    assert root.children[0] is child
    assert child.parent is root

    copied_root = copy.deepcopy(root)
    assert copied_root is not root
    assert copied_root.children._owner is copied_root
    assert copied_root.children[0] is not child
    assert copied_root.children[0].parent is copied_root


@pytest.mark.parametrize(
    ("parent_cls", "child_cls"),
    [(_PickleParentV2, _PickleChildV2), (_PickleParentV1, _PickleChildV1)],
    ids=["v2", "v1"],
)
def test_pickle_roundtrip_after_to_many_link_read(parent_cls, child_cls):
    import pickle

    orig = parent_cls(id="ex:p", children=[child_cls(id="ex:c1", label="one")])
    assert [c.label for c in orig.children] == ["one"]

    restored = pickle.loads(pickle.dumps(orig))  # noqa: S301
    assert "children" not in restored.__dict__
    assert [c.label for c in restored.children] == ["one"]
    assert restored.children._owner is restored
    restored.children.append(child_cls(id="ex:c2", label="two"))
    assert restored.to_json()["children"] == ["ex:c1", "ex:c2"]
    assert orig.to_json()["children"] == ["ex:c1"]
