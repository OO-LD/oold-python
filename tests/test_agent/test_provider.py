

class TestAFormatTheProviderDoesNotImplement:
    """Supporting `format` is not supporting its values.

    OpenAI rejects the whole request for one it does not implement, and
    `iri-reference` is how a schema.org link slot names another class, so the
    corpus was unrunnable under a decode constraint rather than degraded.
    """

    SCHEMA = {
        "type": "object",
        "properties": {
            "author": {"type": "string", "format": "iri-reference"},
            "published": {"type": "string", "format": "date-time"},
        },
    }

    def _prepared(self, name):
        from oold.agent.provider import prepare, profile_for

        return prepare(self.SCHEMA, profile_for(name), grounding=False)

    def test_an_unimplemented_value_is_dropped(self):
        prepared, _ = self._prepared("openai")
        assert "format" not in prepared["properties"]["author"]

    def test_an_implemented_one_survives(self):
        prepared, _ = self._prepared("openai")
        assert prepared["properties"]["published"]["format"] == "date-time"

    def test_what_was_dropped_is_said_rather_than_lost(self):
        prepared, report = self._prepared("openai")
        assert report.dropped.get("format-value")
        assert "iri-reference" in prepared["properties"]["author"].get("description", "")

    def test_a_profile_naming_no_set_keeps_every_value(self):
        prepared, _ = self._prepared("native")
        assert prepared["properties"]["author"]["format"] == "iri-reference"


class TestAPropertyNamedLikeAKeyword:
    """schema.org declares properties called `pattern`, `format` and
    `description`, and a walk that reads a `properties` map as a schema node
    takes them for the keywords they are named after.
    """

    SCHEMA = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "A design pattern."},
            "description": {"type": "string", "description": "What it is."},
            "format": {"type": "string", "description": "A file format."},
        },
    }

    def _prepared(self, name="anthropic"):
        from oold.agent.provider import prepare, profile_for

        return prepare(self.SCHEMA, profile_for(name), grounding=False)[0]

    def test_the_property_survives_as_a_property(self):
        prepared = self._prepared()
        assert prepared["properties"]["pattern"] == {"type": "string", "description": "A design pattern."}

    def test_the_description_property_is_not_overwritten(self):
        """It came out as the text of its own schema."""
        assert self._prepared()["properties"]["description"]["type"] == "string"

    def test_every_property_is_still_a_schema(self):
        assert all(isinstance(slot, dict) for slot in self._prepared()["properties"].values())

    def test_a_real_constraint_is_still_described_away(self):
        from oold.agent.provider import prepare, profile_for

        schema = {"type": "object", "properties": {"name": {"type": "string", "pattern": "^a"}}}
        prepared = prepare(schema, profile_for("anthropic"), grounding=False)[0]
        assert "pattern" not in prepared["properties"]["name"]
        assert "^a" in prepared["properties"]["name"]["description"]
