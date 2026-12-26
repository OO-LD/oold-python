from oold.utils.json_tools import (
    AggregateGeneratedSchemasParam,
    AggregateGeneratedSchemasParamMode,
    aggregate_generated_schemas,
)


def test_definitions_section_accepts_an_inline_allof_entry():
    """An allOf entry may be an inline schema. The aggregation raised KeyError
    '$ref' on it, where the wiki form editor keeps it and appends the pointer."""
    inline = {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}

    schema = aggregate_generated_schemas(
        AggregateGeneratedSchemasParam(
            target_schema={"allOf": [inline]},
            generated_schemas={"Category:Category": {"title": "X", "type": "object"}},
            mode=AggregateGeneratedSchemasParamMode.DEFINITIONS_SECTION,
        )
    ).aggregated_schema

    assert schema["allOf"] == [inline, {"$ref": "#/$defs/generated"}]
    assert schema["$defs"]["generated"]["type"] == "object"


def test_definitions_section_does_not_repeat_the_pointer():
    schema = aggregate_generated_schemas(
        AggregateGeneratedSchemasParam(
            target_schema={"allOf": [{"type": "object"}, {"$ref": "#/$defs/generated"}]},
            generated_schemas={"Category:Category": {"type": "object"}},
            mode=AggregateGeneratedSchemasParamMode.DEFINITIONS_SECTION,
        )
    ).aggregated_schema

    assert schema["allOf"].count({"$ref": "#/$defs/generated"}) == 1
