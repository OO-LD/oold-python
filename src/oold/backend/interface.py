import operator as _op
from abc import abstractmethod
from enum import Enum
from typing import Union

from pydantic import BaseModel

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
    """Split a condition field into path segments: ``"address.city"`` -> ``["address", "city"]``."""
    segments = field.split(".")
    if not all(segments):
        raise ValueError(f"Invalid field path {field!r}: empty segment")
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
    operator: ComparisonOperator | None = None
    # bool first: pydantic would otherwise coerce True to the int 1, and in JSON
    # and SPARQL 1 is not true, so a bool field could never match
    value: bool | str | int | float | None = None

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
