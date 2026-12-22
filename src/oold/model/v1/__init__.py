import json
import logging
import os
from collections.abc import Callable
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Optional,
    TypeVar,
    Union,
    get_args,
    overload,
)

import pydantic
from pydantic.v1 import BaseModel, PrivateAttr
from typing_extensions import Self

from oold.backend import interface
from oold.backend.interface import (
    Condition,
    GetBackendParam,
    GetResolverParam,
    Query,
    QueryParam,
    ResolveParam,
    Resolver,
    StoreParam,
    apply_operator,
    get_backend,
    get_resolver,
)
from oold.model._paths import NestedReadOnlyField, nested_default, nested_field
from oold.static import (
    GenericLinkedBaseModel,
    export_jsonld,
    import_json,
    import_jsonld,
)

if TYPE_CHECKING:
    from pydantic.v1.typing import AbstractSetIntStr, MappingIntStrAny

# monkey patching pydantic v1 FieldInfo
import builtins

import pydantic.v1.fields
from pydantic.v1.fields import FieldInfo


class OOFieldInfo(FieldInfo):
    """Extension of pydantic v1 FieldInfo that restores hashability.
    Pydantic v1's FieldInfo is hashable via object.__hash__, but subclassing
    with custom __eq__ would break that. We keep __hash__ = id(self) to
    prevent TypeError in typing.Union / Annotated metadata processing."""

    def __hash__(self):
        return id(self)


pydantic.v1.fields.FieldInfo = OOFieldInfo


class FieldProxy:
    """Returned by metaclass __getattribute__ for class-level field access.
    Supports comparison operators for query syntax (Entity.name == "test")
    and forwards attribute access / truthiness to the field's default value."""

    __slots__ = ("_default", "name", "parent")

    def __init__(self, default, name, parent):
        object.__setattr__(self, "_default", default)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "parent", parent)

    def __eq__(self, other):
        return Condition(field=self.name, operator="eq", value=other)

    def __ne__(self, other):
        return Condition(field=self.name, operator="ne", value=other)

    def __lt__(self, other):
        return Condition(field=self.name, operator="lt", value=other)

    def __le__(self, other):
        return Condition(field=self.name, operator="le", value=other)

    def __gt__(self, other):
        return Condition(field=self.name, operator="gt", value=other)

    def __ge__(self, other):
        return Condition(field=self.name, operator="ge", value=other)

    def __hash__(self):
        return id(self)

    def __bool__(self):
        d = object.__getattribute__(self, "_default")
        if d is None or d is ...:
            return False
        return bool(d)

    def __getattr__(self, name):
        d = object.__getattribute__(self, "_default")
        parent_name = object.__getattribute__(self, "name")
        nested = nested_field(object.__getattribute__(self, "parent"), parent_name, name)
        if nested is not None:
            has_default = d is not None and d is not ...
            default = nested_default(d, has_default, name, nested)
            has_nested = default is not None and default is not ...
            return NestedReadOnlyField(f"{parent_name}.{name}", default, has_nested, nested)
        if d is not None and d is not ...:
            return getattr(d, name)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")


# pydantic v1
_types: dict[str, pydantic.v1.main.ModelMetaclass] = {}
_controller_types: dict[str, list] = {}


M = TypeVar("M", bound="_LinkedBaseModelLegacy")

_logger = logging.getLogger(__name__)


def register_type(cls: type, iri=None) -> None:
    """Register a model class under the type IRI(s) it answers to.

    The v1 counterpart of ``oold.model.register_type``; the two versions keep
    separate registries, so a class registers in the one of its own flavour.

    A class may only claim the IRIs it introduces itself; pass ``iri``
    explicitly to override that.

    Parameters
    ----------
    cls
        The model class to register.
    iri
        The IRI(s) to register under. Defaults to ``cls.get_cls_iri()``.
    """
    from oold.model import _inherited_cls_iris, _put_type, _usable_iris

    explicit = iri is not None
    iris = _usable_iris(cls, iri)
    inherited = frozenset() if explicit else _inherited_cls_iris(cls)
    for value in iris:
        if value in inherited:
            _logger.info(
                "%s: %s is inherited, not registering it. Pass iri= to claim it anyway.",
                cls.__name__,
                value,
            )
            continue
        _put_type(value, cls, _types)


def get_registered_type(iri: str):
    """The model class registered for a type IRI, or ``None``."""
    return _types.get(iri)


def registered_types() -> dict:
    """The live type registry. Prefer :func:`register_type` over writing to it."""
    return _types


def register_controller_type(cls: type, iri=None) -> None:
    """Register a controller class under the type IRI(s) it can act on.

    Controllers register themselves on creation, so this is only needed for
    controllers built dynamically or registered under an extra IRI. Several
    controllers may answer to the same IRI; the one registered last wins.

    Parameters
    ----------
    cls
        The controller class to register.
    iri
        The IRI(s) to register under. Defaults to ``cls.get_cls_iri()``.
    """
    from oold.model import _put_controller, _usable_iris

    for value in _usable_iris(cls, iri):
        _put_controller(value, cls, _controller_types)


def get_registered_controller_types(iri: str) -> list:
    """The controller classes registered for a type IRI, last registered first.

    The order resolution uses: :func:`find_controller_type` and
    :func:`~oold.static.resolve_type` both take the most recent registration.
    """
    return list(reversed(_controller_types.get(iri, [])))


def registered_controller_types() -> dict:
    """The live controller registry.

    Prefer :func:`register_controller_type` over writing to it directly.
    """
    return _controller_types


def find_controller_type(type_iris, base: type | None = None):
    """A registered controller for any of ``type_iris``.

    The v1 counterpart of ``oold.model.find_controller_type``. The IRIs are
    tried in order; within one IRI the most recently registered controller
    wins, so a downstream package can override an implementation.

    Parameters
    ----------
    type_iris
        A type IRI or a list of them, tried in order.
    base
        If given, only controllers that are a subclass of it are considered.

    Returns
    -------
        The controller class, or ``None`` if nothing matches.
    """
    if isinstance(type_iris, str):
        type_iris = [type_iris]
    for iri in type_iris or []:
        for cls in reversed(_controller_types.get(iri, [])):
            if base is None or issubclass(cls, base):
                return cls
    return None


# pydantic v1
class _LinkedBaseModelMetaClassLegacy(pydantic.v1.main.ModelMetaclass):
    _constructing: bool = False
    """Guards against __getattribute__ intercepting field access during class
    construction. Pydantic checks ``getattr(base, field_name, None)`` in its
    metaclass __new__ to detect shadowed BaseModel attributes. Without this
    flag our __getattribute__ override would return a truthy FieldInfo instead
    of the default None, causing false-positive field-name collision errors."""

    def __new__(mcs, name, bases, namespace):
        _LinkedBaseModelMetaClassLegacy._constructing = True
        try:
            cls = super().__new__(mcs, name, bases, namespace)
        finally:
            _LinkedBaseModelMetaClassLegacy._constructing = False

        # Register type IRI mapping. Controllers go to _controller_types
        # (they extend data models but should not replace them in
        # the type lookup table).
        from oold.model import (
            _inherited_cls_iris,
            _put_controller,
            _put_type,
            registers_itself,
        )

        _is_ctrl = any(b.__module__ == "oold.model" and b.__name__ == "BaseController" for b in cls.__mro__)
        if hasattr(cls, "get_cls_iri") and registers_itself(cls):
            iri = cls.get_cls_iri()
            if iri is not None:
                iris = iri if isinstance(iri, list) else [iri]
                # Controllers are collected in a list and never shadow a data
                # model, so they may register under an inherited IRI. A data
                # model replaces whatever is there, so it may only claim the
                # IRIs it introduces itself.
                inherited = frozenset() if _is_ctrl else _inherited_cls_iris(cls)
                for i in iris:
                    if not isinstance(i, str):
                        continue
                    if _is_ctrl:
                        _put_controller(i, cls, _controller_types)
                    elif i not in inherited:
                        _put_type(i, cls, _types)
        return cls

    # override operators, see https://docs.python.org/3/library/operator.html

    if not TYPE_CHECKING:

        def __getattribute__(self, name):
            if type(self)._constructing:
                return super().__getattribute__(name)
            if name not in ["__bases__", "__fields__", "__dict__"]:
                if name not in self.__dict__ and hasattr(self, "__fields__") and name in self.__fields__:
                    field = self.__fields__[name]
                    return FieldProxy(field.default, name, self)
                else:
                    return super().__getattribute__(name)
            return super().__getattribute__(name)

    @overload
    def __getitem__(cls: type[M], item: str) -> M:
        """Get a class instance by its IRI."""
        ...

    @overload
    def __getitem__(cls: type[M], item: list[str]) -> Union[M, "LinkedBaseModelList[M]"]:
        """Get multiple class instances by their IRIs."""
        ...

    @overload
    def __getitem__(cls: type[M], item: Query | Condition | bool) -> Union[M, "LinkedBaseModelList[M]"]:
        """Get class instances matching a query."""
        ...

    def __getitem__(
        cls: type[M], item: str | list[str] | Query | Condition | bool
    ) -> Union[M, "LinkedBaseModelList[M]", Optional["LinkedBaseModelList[M]"]]:
        """Select instances of the class by IRI or by query."""
        return cls.oold_query(item)

    def __setitem__(cls: type[M], key, value: type[M]):
        value._store()


T = TypeVar("T")


class LinkedBaseModelList(Generic[T], list[T | None]):
    """Extension of list that tracks changes to the list
    by syncing every modification with the __iri__ field of the parent model."""

    def __init__(self, *args: T | None, _synced_iri_list: list[str] | None = None):
        super().__init__(*args)
        self._synced_iri_list = _synced_iri_list
        if self._synced_iri_list is not None:
            self._synced_list = args[0]
            self._synced_iri_list.extend(
                item.get_iri() for item in self if item is not None and item.get_iri() not in self._synced_iri_list
            )

    def append(self, item: T | None) -> None:
        if self._synced_iri_list is not None:
            self._synced_iri_list.append(item.get_iri())
            self._synced_list.append(item)
        super().append(item)

    def remove(self, item: T | None) -> None:
        if self._synced_iri_list is not None:
            self._synced_iri_list.remove(item.get_iri())
            self._synced_list.remove(item)
        super().remove(item)

    def extend(self, iterable):
        if self._synced_iri_list is not None:
            self._synced_iri_list.extend(item.get_iri() for item in iterable if item is not None)
            self._synced_list.extend(iterable)
        return super().extend(iterable)

    def get_item_type(self):
        if hasattr(self, "__orig_class__"):
            return get_args(self.__orig_class__)[0]
        return None

    # override [] operator to also support string indices

    @overload
    def __getitem__(self, index: str) -> Union[T, "LinkedBaseModelList[T]"] | None: ...

    @overload
    def __getitem__(self, index: bool) -> Union[T, "LinkedBaseModelList[T]"] | None: ...

    @overload
    def __getitem__(self, index: int) -> T | None: ...

    # allow pandas-style queries, e.g. l[Entity.name=='John']
    @overload
    def __getitem__(self, index: Query | Condition | bool) -> Union[T, "LinkedBaseModelList[T]"] | None: ...

    def __getitem__(self, index):
        if isinstance(index, str):
            if index.startswith("@"):
                # query, e.g. "@name=='John'"
                key = index[1:].split("==")[0].strip()
                value = index.split("==")[1].strip("'\"")
                return LinkedBaseModelList[self.get_item_type()](
                    [item for item in self if item and getattr(item, key, None) == value],
                    _synced_iri_list=self._synced_iri_list,
                )
            else:
                # IRI lookup
                for item in self:
                    if item and item.get_iri() == index:
                        return item
                raise KeyError(f"No item with IRI {index} found")
        elif isinstance(index, Condition):
            key = index.field
            op = index.operator
            value = index.value
            return LinkedBaseModelList[self.get_item_type()](
                [item for item in self if item and apply_operator(op, getattr(item, key, None), value)],
                _synced_iri_list=self._synced_iri_list,
            )
        elif isinstance(index, Query):
            raise NotImplementedError("Query-based indexing not implemented yet")
        else:
            return super().__getitem__(index)

    def __getattribute__(self, name):
        if name != "__orig_class__" and self is not None and hasattr(self, "__orig_class__"):
            _type = get_args(self.__orig_class__)[0]
            if name in _type.__fields__:
                result_list = LinkedBaseModelList[_type]([], _synced_iri_list=None)
                for item in self:
                    if item is not None and hasattr(item, name):
                        value = getattr(item, name)
                        if isinstance(value, list):
                            result_list.extend(value)
                        else:
                            result_list.append(value)
                return result_list
        return super().__getattribute__(name)


# the following switch ensures that autocomplete works in IDEs like VSCode
if TYPE_CHECKING:

    class _LinkedBaseModel(BaseModel, GenericLinkedBaseModel):
        pass

else:

    class _LinkedBaseModel(BaseModel, GenericLinkedBaseModel, metaclass=_LinkedBaseModelMetaClassLegacy):
        pass


class _LinkedBaseModelLegacy(_LinkedBaseModel):
    """The per-attribute-interception binding for pydantic v1.

    Exported as ``LinkedBaseModel`` unless ``OOLD_DESCRIPTOR_BINDING=0`` selects
    it, which is decided at the bottom of this module. It carries its own name
    so that the exported one has a single declaration a type checker can
    resolve - pyright keeps the first of two and would ignore the swap.
    """

    __iris__: dict[str, str | list[str]] | None = PrivateAttr()

    @classmethod
    def get_cls_iri(cls) -> str | list[str] | None:
        """Return the unique IRI of the class.
        Overwrite this method in the subclass."""
        schema = {}
        # pydantic v1
        if hasattr(cls, "__config__") and hasattr(cls.__config__, "schema_extra"):
            schema = cls.__config__.schema_extra

        cls_iri = []
        # schema annotation - should be expanded IRI
        if "$id" in schema:
            cls_iri.append(schema["$id"])
        elif "iri" in schema:
            cls_iri.append(schema["iri"])
        # default value of type field - may be compacted IRI
        type_field_name = cls.get_type_field()
        # pydantic v2
        type_field = cls.__fields__.get(type_field_name, None)
        if type_field is not None:
            cls_iri.append(type_field.default)
        if len(cls_iri) == 0:
            return None
        elif len(cls_iri) == 1:
            return cls_iri[0]
        else:
            return cls_iri

    def get_iri(self) -> str:
        """Return the unique IRI of the object.
        Overwrite this method in the subclass."""
        return self.id

    @classmethod
    def parse_obj(cls, obj: Any) -> "_LinkedBaseModelLegacy":
        """Parse the object and return a LinkedBaseModel instance.
        This method is called by pydantic when creating
        a new (default) instance of the model."""
        if isinstance(obj, str):
            # pydantic v1
            return cls._resolve([obj])[obj]
        if isinstance(obj, list):
            # pydantic v1
            # return cls._resolve(obj).nodes[obj[0]]
            node_dict = cls._resolve(obj)
            node_list = []
            for iri in obj:
                node = node_dict[iri]
                if node:
                    node_list.append(node)
            return node_list
        # everything else is pydantic's job; falling off the end answered None
        return super().parse_obj(obj)

    def __init__(self, *a, **kw):
        # Accept a model instance as first positional arg:
        # TargetModel(source_model, extra_field=value)
        if a and isinstance(a[0], BaseModel):
            source = a[0]
            result = source.cast(type(self), **kw)
            kw = result._raw_dict()
            kw["__iris__"] = getattr(result, "__iris__", {})
            a = ()

        if "__iris__" not in kw:
            kw["__iris__"] = {}

        for name in list(kw):  # force copy of keys for inline-delete
            # print(name)
            if name == "__iris__":
                continue
            # rewrite <attr> to <attr>_iri
            # pprint(self.__fields__)
            extra = None
            # pydantic v1
            if name in self.__fields__:
                if hasattr(self.__fields__[name].default, "json_schema_extra"):
                    extra = self.__fields__[name].default.json_schema_extra
                elif hasattr(self.__fields__[name].field_info, "extra"):
                    extra = self.__fields__[name].field_info.extra
            # pydantic v2
            # extra = self.model_fields[name].json_schema_extra

            if extra and "range" in extra:
                arg_is_list = isinstance(kw[name], list)

                # annotation_is_list = False
                # args = self.model_fields[name].annotation.__args__
                # if hasattr(args[0], "_name"):
                #    is_list = args[0]._name == "List"
                if arg_is_list:
                    kw["__iris__"][name] = []
                    for e in kw[name][:]:  # interate over copy of list
                        if isinstance(e, BaseModel):  # contructed with object ref
                            kw["__iris__"][name].append(e.get_iri())
                        elif isinstance(e, str):  # constructed from json
                            kw["__iris__"][name].append(e)
                            kw[name].remove(e)  # remove to construct valid instance
                    if len(kw[name]) == 0:
                        # pydantic v1
                        kw[name] = None  # else pydantic v1 will set a FieldInfo object
                        # pydantic v2
                        # del kw[name]
                else:
                    if isinstance(kw[name], BaseModel):  # contructed with object ref
                        # print(kw[name].id)
                        kw["__iris__"][name] = kw[name].get_iri()
                    elif isinstance(kw[name], str):  # constructed from json
                        kw["__iris__"][name] = kw[name]
                        # pydantic v1
                        kw[name] = None  # else pydantic v1 will set a FieldInfo object
                        # pydantic v2
                        # del kw[name]

        BaseModel.__init__(self, *a, **kw)
        # handle default values
        for name in list(self.__dict__.keys()):
            if self.__dict__[name] is None:
                continue
            extra = None
            # pydantic v1
            if name in self.__fields__:
                if hasattr(self.__fields__[name].default, "json_schema_extra"):
                    extra = self.__fields__[name].default.json_schema_extra
                elif hasattr(self.__fields__[name].field_info, "extra"):
                    extra = self.__fields__[name].field_info.extra
            if extra and "range" in extra and name not in kw["__iris__"]:
                arg_is_list = isinstance(self.__dict__[name], list)

                if arg_is_list:
                    kw["__iris__"][name] = []
                    for e in self.__dict__[name]:
                        if isinstance(e, BaseModel):  # contructed with object ref
                            kw["__iris__"][name].append(e.get_iri())
                else:
                    # contructed with object ref
                    if isinstance(self.__dict__[name], BaseModel):
                        kw["__iris__"][name] = self.__dict__[name].get_iri()

        self.__iris__ = kw["__iris__"]

        # iterate over all fields
        # if x-oold-required-iri occurs in extra and the field is not set in __iri__
        # throw an error
        for name in self.__fields__:
            extra = None
            # pydantic v1
            if name in self.__fields__:
                if hasattr(self.__fields__[name].default, "json_schema_extra"):
                    extra = self.__fields__[name].default.json_schema_extra
                elif hasattr(self.__fields__[name].field_info, "extra"):
                    extra = self.__fields__[name].field_info.extra
            # pydantic v2
            # extra = self.model_fields[name].json_schema_extra

            # the value decides, not the key: required=False states the opposite
            if extra and extra.get("x_oold_required_iri") and name not in self.__iris__:
                raise ValueError(f"{name} is required but not set")

    def _handle_value(self, name, value):
        extra = None
        # pydantic v1
        if name in self.__fields__:
            if hasattr(self.__fields__[name].default, "json_schema_extra"):
                extra = self.__fields__[name].default.json_schema_extra
            elif hasattr(self.__fields__[name].field_info, "extra"):
                extra = self.__fields__[name].field_info.extra
        # pydantic v2
        # extra = self.model_fields[name].json_schema_extra

        if extra and "range" in extra:
            arg_is_list = isinstance(value, list)

            if arg_is_list:
                self.__iris__[name] = []
                for e in value[:]:  # interate over copy of list
                    if isinstance(e, BaseModel):  # contructed with object ref
                        self.__iris__[name].append(e.get_iri())
                    elif isinstance(e, str):  # constructed from json
                        self.__iris__[name].append(e)
                        value.remove(e)  # remove to construct valid instance
                if len(value) == 0:
                    # pydantic v1
                    value = None  # else pydantic v1 will set a FieldInfo object
                    # pydantic v2
                    # del kw[name]
            else:
                if isinstance(value, BaseModel):  # contructed with object ref
                    # print(value.id)
                    self.__iris__[name] = value.get_iri()
                elif isinstance(value, str):  # constructed from json
                    self.__iris__[name] = value
                    # pydantic v1
                    value = None  # else pydantic v1 will set a FieldInfo object
                    # pydantic v2
                    # del kw[name]
                elif value is None:
                    del self.__iris__[name]
        return value

    def __setattr__(self, name, value, internal=False):
        # print("__setattr__", name, value)
        # Only apply range handling for declared model fields
        if not internal and name in self.__fields__:
            value = self._handle_value(name, value)

        return super().__setattr__(name, value)

    def __getattribute__(self, name):
        # print("__getattribute__ ", name)
        # async? https://stackoverflow.com/questions/33128325/
        # how-to-set-class-attribute-with-await-in-init

        if name in ["__dict__", "__pydantic_private__", "__iris__"]:
            return BaseModel.__getattribute__(self, name)  # prevent loop

        else:
            if (
                hasattr(self, "__iris__")
                and name in self.__iris__
                and len(self.__iris__[name]) > 0
                and (
                    self.__dict__[name] is None
                    or (isinstance(self.__dict__[name], list) and len(self.__dict__[name]) == 0)
                )
            ):
                iris = self.__iris__[name]
                is_list = isinstance(iris, list)
                if not is_list:
                    iris = [iris]

                node_dict = self._resolve(iris)
                if is_list:
                    node_list = []
                    for iri in iris:
                        node = node_dict[iri]
                        node_list.append(node)
                    self.__setattr__(name, node_list, True)
                else:
                    node = node_dict[iris[0]]
                    if node:
                        self.__setattr__(name, node, True)

        result = BaseModel.__getattribute__(self, name)
        if isinstance(result, list) and name in self.__iris__:
            result = LinkedBaseModelList[type(self)](result, _synced_iri_list=self.__iris__[name])
        return result

    def get_iri_ref(self, field_name: str):
        """Return the stored IRI reference string(s) for a field without
        triggering resolution.

        Parameters
        ----------
        field_name
            The name of the field to retrieve the IRI reference for.

        Returns
        -------
            A string IRI, a list of string IRIs, or ``None`` if no IRI is
            stored for the given field.
        """
        iris = self.__iris__.get(field_name)
        if iris is None:
            return None
        if isinstance(iris, list):
            return iris if iris else None
        return iris

    def get_raw(self, field_name: str):
        """Return the raw value of a field without triggering IRI resolution.

        Unlike normal attribute access which may trigger network calls to
        resolve IRI references, this returns the Python object as stored
        internally (``None`` for unresolved IRIs, the model instance if
        already resolved, or a plain value for non-IRI fields).

        Parameters
        ----------
        field_name
            The name of the field to retrieve.

        Returns
        -------
            The raw field value, or ``None`` if the field is unresolved or
            does not exist.
        """
        return self.__dict__.get(field_name)

    @staticmethod
    def _resolve(iris):
        resolver = get_resolver(GetResolverParam(iri=iris[0])).resolver
        node_dict = resolver.resolve(ResolveParam(iris=iris, model_cls=_LinkedBaseModelLegacy)).nodes
        return node_dict

    def _store(self):
        backend = get_backend(GetBackendParam(iri=self.get_iri())).backend
        backend.store(StoreParam(nodes={self.get_iri(): self}))

    def store_jsonld(self):
        """Store the model instance in a backend matching its IRI."""
        self._store()

    @classmethod
    def _oold_query(cls, query: str | list[str] | Query | Condition) -> "LinkedBaseModelList[Self]":
        # get all resolvers
        resolvers: list[Resolver] = interface._resolvers.values()
        node_list = []
        for r in resolvers:
            try:
                if isinstance(query, (str, list)):
                    _node_list = r.resolve(
                        ResolveParam(
                            iris=[query] if isinstance(query, str) else query,
                            model_cls=cls,
                        )
                    ).nodes.values()
                else:
                    _node_list = r.query(QueryParam(query=query, model_cls=cls)).nodes.values()
                node_list.extend(_node_list)
            except NotImplementedError:
                continue

        if isinstance(query, str):
            return node_list[0] if len(node_list) > 0 else None
        else:
            return LinkedBaseModelList[Self](node_list, _synced_iri_list=None) if len(node_list) > 0 else None

    @overload
    @classmethod
    def oold_query(cls, item: str) -> Self: ...

    @overload
    @classmethod
    def oold_query(cls, item: list[str]) -> "LinkedBaseModelList[Self]": ...

    @overload
    @classmethod
    def oold_query(cls, item: Query | Condition | bool) -> Optional["LinkedBaseModelList[Self]"]: ...

    @classmethod
    def oold_query(
        cls, item: str | list[str] | Query | bool
    ) -> Union[Self, "LinkedBaseModelList[Self]", Optional["LinkedBaseModelList[Self]"]]:
        """Allow access to the class by its IRI."""
        return cls._oold_query(item)

    @staticmethod
    @staticmethod
    def _recursive_object_to_iri(d: dict, model_obj):
        """Recursively apply __iris__ replacement for nested model objects."""
        for name, value in list(d.items()):
            if name not in model_obj.__fields__:
                continue
            model_value = model_obj.__dict__.get(name)
            if isinstance(value, list) and isinstance(model_value, list):
                for item, model_item in zip(value, model_value, strict=False):
                    if isinstance(item, dict) and hasattr(model_item, "__iris__"):
                        model_item._object_to_iri(item)
                        _LinkedBaseModelLegacy._recursive_object_to_iri(item, model_item)
            elif isinstance(value, dict) and hasattr(model_value, "__iris__"):
                model_value._object_to_iri(value)
                _LinkedBaseModelLegacy._recursive_object_to_iri(value, model_value)

    def _raw_dict(self):
        """Serialize to dict without _object_to_iri at any level.

        Used by cast() to preserve inline objects through reconstruction.
        IRI-only fields (value=None, IRI in __iris__) are included as
        IRI strings. Inline objects are recursively serialized as dicts.
        """
        d = {}
        fields = getattr(self, "__fields__", {})
        for name in fields:
            val = self.__dict__.get(name)
            if val is None:
                iri = self.__iris__.get(name) if hasattr(self, "__iris__") else None
                d[name] = iri if iri else None
            elif isinstance(val, list):
                items = []
                for item in val:
                    if hasattr(item, "_raw_dict"):
                        items.append(item._raw_dict())
                    elif hasattr(item, "dict"):
                        items.append(item.dict())
                    else:
                        items.append(item)
                d[name] = items
            elif hasattr(val, "_raw_dict"):
                d[name] = val._raw_dict()
            elif hasattr(val, "dict"):
                d[name] = val.dict()
            else:
                d[name] = val
        return d

    def dict(self, **kwargs):
        """Override Pydantic v1 dict() to include __iris__ values.

        Ensures IRI-only fields (value=None, IRI in __iris__) are included
        in the output, including for nested model objects.
        """
        exclude_none = kwargs.pop("exclude_none", False)
        kwargs["exclude_none"] = False
        d = super().dict(**kwargs)
        self._object_to_iri(d)
        self._recursive_object_to_iri(d, self)
        if exclude_none:
            d = self.remove_none(d)
        return d

    # pydantic v1
    def json(
        self,
        *,
        include: Union["AbstractSetIntStr", "MappingIntStrAny"] | None = None,
        exclude: Union["AbstractSetIntStr", "MappingIntStrAny"] | None = None,
        by_alias: bool = False,
        skip_defaults: bool | None = None,
        exclude_unset: bool = False,
        exclude_defaults: bool = False,
        exclude_none: bool = False,
        encoder: Callable[[Any], Any] | None = None,
        models_as_dict: bool = True,
        **dumps_kwargs: Any,
    ) -> str:
        """
        Generate a JSON representation of the model,
        `include` and `exclude` arguments as per `dict()`.

        `encoder` is an optional function to supply as `default` to json.dumps(),
        other arguments as per `json.dumps()`.
        """
        d = json.loads(
            BaseModel.json(
                self,
                include=include,
                exclude=exclude,
                by_alias=by_alias,
                skip_defaults=skip_defaults,
                exclude_unset=exclude_unset,
                exclude_defaults=exclude_defaults,
                exclude_none=False,  # handle None values separately
                encoder=encoder,
                models_as_dict=models_as_dict,
                **dumps_kwargs,
            )
        )  # ToDo directly use dict?
        # this may replace some None values with IRIs in case they were never resolved
        # thats why we handle exclude_none there
        self._object_to_iri(d)
        # Recursively apply _object_to_iri for nested models
        self._recursive_object_to_iri(d, self)
        if exclude_none:
            d = self.remove_none(d)
        return json.dumps(d, **dumps_kwargs)

    def cast(
        self,
        cls,
        none_to_default=False,
        remove_extra=False,
        silent=True,
        **kwargs,
    ):
        """Cast this instance to a different model class.

        Parameters
        ----------
        cls
            Target class to cast to.
        none_to_default
            If True, attributes that are None or empty lists are
            removed so the target class uses its defaults.
        remove_extra
            If True, drop fields not defined on the target class.
        silent
            If True, suppress warnings about dropped fields.
        kwargs
            Additional fields to set on the new instance.
        """
        # Use _raw_dict to preserve inline objects at all depths.
        # Unlike dict()/_object_to_iri, this keeps nested models as
        # dicts instead of replacing them with IRIs.
        raw = self._raw_dict()
        data = {**raw, **kwargs}
        none_args = []
        if none_to_default:
            reduced = {}
            for k, v in data.items():
                if v is None or (isinstance(v, list) and (len(v) == 0 or all(item is None for item in v))):
                    none_args.append(k)
                else:
                    reduced[k] = v
            data = reduced
        extra_args = []
        if remove_extra:
            target_fields = set()
            if hasattr(cls, "__fields__"):
                target_fields = set(cls.__fields__.keys())
            if target_fields:
                extra_args = [k for k in data if k not in target_fields]
                for k in extra_args:
                    del data[k]
        if not silent:
            if none_to_default and none_args:
                _logger.warning("Removed None/empty attributes: %s", none_args)
            if remove_extra and extra_args:
                _logger.warning("Removed extra attributes: %s", extra_args)
        if "type" in data:
            del data["type"]
        if hasattr(self, "__iris__"):
            iris = dict(self.__iris__)
            if "__iris__" in data:
                iris.update(data["__iris__"])
            data["__iris__"] = iris
        return cls(**data)

    def cast_none_to_default(self, cls, **kwargs):
        """Cast to target class, dropping None/empty list attributes."""
        return self.cast(cls, none_to_default=True, **kwargs)

    def to_jsonld(self) -> builtins.dict:
        """Return the RDF representation of the object as JSON-LD."""
        return export_jsonld(self, BaseModel)

    @classmethod
    def from_jsonld(cls, jsonld: builtins.dict) -> "_LinkedBaseModelLegacy":
        """Constructs a model instance from a JSON-LD representation."""
        return import_jsonld(BaseModel, _LinkedBaseModelLegacy, cls, jsonld, _types, _controller_types)

    def to_json(self, exclude_defaults: bool = False) -> builtins.dict:
        """Return the JSON representation of the object as dict.

        Parameters
        ----------
        exclude_defaults
            If True, fields with default values are excluded from the
            output. Useful for compact storage where defaults can be
            re-populated on deserialization via from_json().
        """
        result = json.loads(
            self.json(
                exclude_none=True,
                exclude_defaults=exclude_defaults,
            )
        )
        # Re-inject IRI-only fields from __iris__ that were excluded
        # because their model value is None (the IRI lives in __iris__)
        if hasattr(self, "__iris__"):
            for field_name, iri in self.__iris__.items():
                if iri is None:
                    continue
                existing = result.get(field_name)
                if existing is None or existing == [] or existing == {}:
                    result[field_name] = iri
        return result

    @classmethod
    def from_json(cls, data: builtins.dict) -> "_LinkedBaseModelLegacy":
        """Constructs a model instance from a JSON representation."""
        return import_json(BaseModel, _LinkedBaseModelLegacy, cls, data, _types, _controller_types)


# Re-export BaseController from v2 module (it's a plain class, no Pydantic dep)
from oold.model import BaseController  # noqa: E402, F401

# Opt-in descriptor binding, mirroring oold.model. The generated packages emit
# a v1 variant and the production entity models are v1, so the switch has to
# cover this module too or it never exercises the path that matters.
# The branch is taken at import time, which a type checker cannot follow: left
# to infer, it keeps the legacy types for every consumer of this module. Stating
# the default under TYPE_CHECKING is what carries the typed subscript and the
# link annotations over - the same reason as in `oold.model`.
if TYPE_CHECKING:
    from oold.model.v1._descriptor import LinkedBaseModel as LinkedBaseModel
    from oold.model.v1._descriptor import (
        LinkedBaseModelMetaClass as LinkedBaseModelMetaClass,
    )
elif os.environ.get("OOLD_DESCRIPTOR_BINDING", "1") != "0":
    from oold.model.v1 import _descriptor as _descriptor_module

    _descriptor_module.use_type_registry(_types, _controller_types)
    LinkedBaseModel = _descriptor_module.LinkedBaseModel
    LinkedBaseModelMetaClass = _descriptor_module.LinkedBaseModelMetaClass
else:
    LinkedBaseModel = _LinkedBaseModelLegacy
    LinkedBaseModelMetaClass = _LinkedBaseModelMetaClassLegacy
