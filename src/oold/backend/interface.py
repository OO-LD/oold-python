import operator as _op
from abc import abstractmethod
from enum import Enum
from typing import Union

from pydantic import BaseModel, field_validator

from oold.static import GenericLinkedBaseModel


class ComparisonOperator(str, Enum):
    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LE = "le"
    GT = "gt"
    GE = "ge"


_COMPARISON_FNS = {
    ComparisonOperator.EQ: _op.eq,
    ComparisonOperator.NE: _op.ne,
    ComparisonOperator.LT: _op.lt,
    ComparisonOperator.LE: _op.le,
    ComparisonOperator.GT: _op.gt,
    ComparisonOperator.GE: _op.ge,
}


def apply_operator(operator: ComparisonOperator, a, b) -> bool:
    return _COMPARISON_FNS[operator](a, b)


class SetResolverParam(BaseModel):
    iri: str
    resolver: "Resolver"


class GetResolverParam(BaseModel):
    iri: str


class GetResolverResult(BaseModel):
    resolver: "Resolver"


class ResolveParam(BaseModel):
    iris: list[str]
    model_cls: type[GenericLinkedBaseModel] | None = None


class ResolveResult(BaseModel):
    model_config = {
        "arbitrary_types_allowed": True,
    }
    nodes: dict[str, None | GenericLinkedBaseModel]


def field_path(field: str) -> list[str]:
    """Split a condition field into path segments: ``"address.city"`` -> ``["address", "city"]``.

    Every segment is a Python identifier, which is exactly what attribute
    chaining (``Person.address.city``) produces. A segment like ``0`` or
    ``2024`` is rejected rather than read as either a key or a list index: the
    stores disagreed on that, and JSONPath, the reference here, rejects a digit
    after a dot too.
    """
    segments = field.split(".")
    for segment in segments:
        if not segment.isidentifier():
            raise ValueError(f"Invalid field path {field!r}: segment {segment!r} is not a Python identifier")
    return segments


class Query(BaseModel):
    op1: Union["Query", "Condition"]
    operator: str
    op2: Union["Query", "Condition"]

    # override the & operator
    def __and__(self, other):
        return Query(op1=self, operator="and", op2=other)

    # override the | operator
    def __or__(self, other):
        return Query(op1=self, operator="or", op2=other)


class Condition(BaseModel):
    field: str
    # A condition without an operator means equality, in every store: the
    # in-memory store used to raise on it while Postgres and SPARQL compared.
    operator: ComparisonOperator | None = ComparisonOperator.EQ
    # bool first: pydantic would otherwise coerce True to the int 1, and in JSON
    # and SPARQL 1 is not true, so a bool field could never match
    value: bool | str | int | float | None = None

    @field_validator("field")
    @classmethod
    def _path_of_identifiers(cls, field: str) -> str:
        field_path(field)
        return field

    @field_validator("operator")
    @classmethod
    def _none_is_equality(cls, operator: ComparisonOperator | None) -> ComparisonOperator:
        return operator or ComparisonOperator.EQ

    # override the == operator
    def __eq__(self, other):
        self.operator = "eq"
        self.value = other
        return self

    # override the & operator
    def __and__(self, other):
        return Query(op1=self, operator="and", op2=other)

    # override the | operator
    def __or__(self, other):
        return Query(op1=self, operator="or", op2=other)


class QueryParam(BaseModel):
    query: Query | Condition
    model_cls: type[GenericLinkedBaseModel] | None = None


class LinkedDataFormat(str, Enum):
    JSON_LD = "JSON-LD"
    JSON = "JSON"


class Resolver(BaseModel):
    model_cls: type[GenericLinkedBaseModel] | None = None
    # Never None: both read sites raise on any value but the two formats, so an
    # optional type only made every narrower subclass default an invalid override.
    format: LinkedDataFormat = LinkedDataFormat.JSON_LD

    @abstractmethod
    def resolve_iris(self, iris: list[str]) -> dict[str, dict]:
        pass

    def _model_cls_for(self, model_cls: type[GenericLinkedBaseModel] | None) -> type[GenericLinkedBaseModel]:
        model_cls = model_cls or self.model_cls
        if model_cls is None:
            raise ValueError("No model_cls provided in request or resolver")
        return model_cls

    def resolve(self, request: ResolveParam):
        model_cls = self._model_cls_for(request.model_cls)
        return self._to_nodes(self.resolve_iris(request.iris), model_cls)

    def _to_nodes(self, jsonld_dicts: dict[str, dict], model_cls: type[GenericLinkedBaseModel]) -> "ResolveResult":
        nodes = {}
        for iri, jsonld_dict in jsonld_dicts.items():
            if jsonld_dict is None:
                nodes[iri] = None
            else:
                if self.format == LinkedDataFormat.JSON_LD:
                    node = model_cls.from_jsonld(jsonld_dict)
                elif self.format == LinkedDataFormat.JSON:
                    node = model_cls.from_json(jsonld_dict)
                else:
                    raise ValueError(f"Unsupported format {self.format}")
                nodes[iri] = node

        return ResolveResult(nodes=nodes)

    def query(self, param: QueryParam) -> ResolveResult:
        """Query the backend and return a ResolveResult."""
        raise NotImplementedError("Query method not implemented in Resolver subclass")


global _resolvers
_resolvers = {}


def set_resolver(param: SetResolverParam) -> None:
    _resolvers[param.iri] = param.resolver


def get_resolver(param: GetResolverParam) -> GetResolverResult:
    # ToDo: Handle prefixes (ex:) as well as full IRIs (http://example.com/)
    # ToDo: Handle list of IRIs with mixed domains
    iri = param.iri.split(":")[0]
    if iri not in _resolvers:
        raise ValueError(f"No resolvers found for {iri}")
    return GetResolverResult(resolver=_resolvers[iri])


class SetBackendParam(BaseModel):
    iri: str
    backend: "Backend"


class GetBackendParam(BaseModel):
    iri: str


class GetBackendResult(BaseModel):
    backend: "Backend"


class StoreParam(BaseModel):
    model_config = {
        "arbitrary_types_allowed": True,
    }
    nodes: dict[str, None | GenericLinkedBaseModel]


class StoreResult(BaseModel):
    success: bool


class Backend(Resolver):
    def store(self, param: StoreParam) -> StoreResult:
        jsonld_dicts = {}
        for iri, node in param.nodes.items():
            if node is None:
                jsonld_dicts[iri] = None
            else:
                if self.format == LinkedDataFormat.JSON_LD:
                    jsonld_dicts[iri] = node.to_jsonld()
                elif self.format == LinkedDataFormat.JSON:
                    jsonld_dicts[iri] = node.to_json()
                else:
                    raise ValueError(f"Unsupported format {self.format}")
        if self.format == LinkedDataFormat.JSON:
            return self.store_json_dicts(jsonld_dicts)
        else:
            return self.store_jsonld_dicts(jsonld_dicts)

    def store_jsonld_dicts(self, jsonld_dicts: dict[str, dict]) -> StoreResult:
        raise NotImplementedError("store_jsonld_dicts method not implemented in Backend subclass")

    def store_json_dicts(self, json_dicts: dict[str, dict]) -> StoreResult:
        raise NotImplementedError("store_json_dicts method not implemented in Backend subclass")


global _backends
_backends = {}


def set_backend(param: SetBackendParam) -> None:
    _resolvers[param.iri] = param.backend
    _backends[param.iri] = param.backend


def get_backend(param: GetBackendParam) -> GetBackendResult:
    iri = param.iri.split(":")[0]
    if iri not in _backends:
        raise ValueError(f"No backends found for {iri}")
    return GetBackendResult(backend=_backends[iri])
