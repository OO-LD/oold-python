"""Resolve the embedded model behind a field, so queries can follow nested paths.

Duck-typed over pydantic v1 and v2 so neither has to be imported here. No imports
from ``oold``: the legacy bindings use this too, and a cycle would break them.
"""

import types
from functools import lru_cache
from typing import Any, Union, get_args, get_origin

_UNION_ORIGINS = {Union, types.UnionType}

_V1_SINGLETON_SHAPE = 1


def model_fields(model: type) -> dict[str, Any] | None:
    """The fields of a pydantic model class, or None if it is not one.

    v2 first: ``__fields__`` is deprecated there and warns when read.
    """
    fields = getattr(model, "__pydantic_fields__", None)
    if fields is None:
        fields = getattr(model, "__fields__", None)
    return fields if isinstance(fields, dict) else None


def _strip_optional(annotation: Any) -> Any:
    if get_origin(annotation) in _UNION_ORIGINS:
        arms = [arm for arm in get_args(annotation) if arm is not type(None)]
        return arms[0] if len(arms) == 1 else None
    return annotation


@lru_cache(maxsize=1024)
def _model_of(annotation: Any) -> type | None:
    """The model an annotation embeds as a single object. Bounded: models can be generated at runtime."""
    candidate = _strip_optional(annotation)
    # a parametrised alias (list[X], Link[X]) is not a class on every supported Python
    if isinstance(candidate, type) and get_origin(candidate) is None and model_fields(candidate) is not None:
        return candidate
    return None


def embedded_model(field: Any) -> type | None:
    """The model a field embeds as a single object, None for scalars, containers and links."""
    if field is None:
        return None
    if hasattr(field, "shape"):  # pydantic v1 ModelField
        candidate = field.type_ if field.shape == _V1_SINGLETON_SHAPE else None
        return candidate if isinstance(candidate, type) and model_fields(candidate) is not None else None
    annotation = getattr(field, "annotation", None)
    try:
        return _model_of(annotation)
    except TypeError:  # an unhashable annotation cannot be cached
        return _model_of.__wrapped__(annotation)


def is_model_container(field: Any) -> bool:
    """Whether a field holds a list, set or tuple of embedded models."""
    if field is None:
        return False
    if hasattr(field, "shape"):  # pydantic v1 ModelField
        item = field.type_
        return field.shape != _V1_SINGLETON_SHAPE and isinstance(item, type) and model_fields(item) is not None
    annotation = _strip_optional(getattr(field, "annotation", None))
    if get_origin(annotation) in (list, set, frozenset, tuple):
        return any(isinstance(arg, type) and model_fields(arg) is not None for arg in get_args(annotation))
    return False


def nested_field(parent: type, name: str, item: str) -> Any:
    """The field behind ``Parent.name.item`` when ``name`` embeds a model that has ``item``."""
    model = embedded_model((model_fields(parent) or {}).get(name))
    fields = model_fields(model) if model is not None else None
    return fields.get(item) if fields else None


def nested_default(parent_default: Any, has_default: bool, item: str, field: Any) -> Any:
    """The default seen through ``Parent.name.item``.

    The parent's default instance wins over the nested class's own field
    default: with ``cfg: Cfg = Cfg(timeout=60)``, ``Svc.cfg.timeout`` is 60, not
    whatever ``Cfg.timeout`` defaults to.
    """
    if has_default and hasattr(parent_default, item):
        return getattr(parent_default, item)
    return getattr(field, "default", None)


class NestedReadOnlyField:
    """``Parent.name.item`` under a legacy binding.

    Reads forward to the default, as a top-level proxy does. Comparisons raise:
    only the descriptor binding builds nested query paths, and answering a plain
    bool instead would turn ``Model[Model.a.b == x]`` into ``Model[True]``.
    """

    __slots__ = ("_default", "_field", "_has_default", "_path")

    def __init__(self, path: str, default: Any, has_default: bool, field: Any = None):
        object.__setattr__(self, "_path", path)
        object.__setattr__(self, "_field", field)
        object.__setattr__(self, "_default", default)
        object.__setattr__(self, "_has_default", has_default)

    def _refuse(self, other: Any) -> Any:
        raise NotImplementedError(
            f"Nested field paths ({object.__getattribute__(self, '_path')}) need the descriptor binding, "
            "which is the default. OOLD_DESCRIPTOR_BINDING=0 selects the legacy binding."
        )

    __eq__ = __ne__ = __lt__ = __le__ = __gt__ = __ge__ = _refuse  # type: ignore[assignment]

    def __hash__(self) -> int:
        return id(self)

    def __bool__(self) -> bool:
        return (
            bool(object.__getattribute__(self, "_default")) if object.__getattribute__(self, "_has_default") else False
        )

    def __getattr__(self, item: str) -> Any:
        # chain deeper, so Model.a.b.c == x still refuses with the clear message
        model = embedded_model(object.__getattribute__(self, "_field"))
        fields = model_fields(model) if model is not None else None
        if fields and item in fields:
            parent = object.__getattribute__(self, "_default")
            default = nested_default(parent, object.__getattribute__(self, "_has_default"), item, fields[item])
            path = f"{object.__getattribute__(self, '_path')}.{item}"
            return NestedReadOnlyField(path, default, default is not None, fields[item])
        if object.__getattribute__(self, "_has_default"):
            return getattr(object.__getattribute__(self, "_default"), item)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {item!r}")
