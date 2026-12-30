from enum import Enum

import panel as pn
from pydantic import ConfigDict, Field

from oold.model import LinkedBaseModel
from oold.ui.panel.demo import OoldDemoEditor


class Entity(LinkedBaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "@context": {
                # aliases
                "id": "@id",
                "type": "@type",
                # prefixes
                "schema": "https://schema.org/",
                "ex": "https://example.com/",
                # literal property
                "name": "schema:name",
            },
            "$id": "https://example.com/Entity.json",  # where the schema lives
        }
    )
    type: str | None = Field(
        "ex:Entity.json",
        json_schema_extra={"options": {"hidden": "true"}},
    )
    name: str

    def get_iri(self):
        return "ex:" + self.name


class Hobby(str, Enum):
    """Various hobbies as an enum."""

    SPORTS = "ex:sports"
    """Sports hobby, e.g. football, basketball, etc."""
    MUSIC = "ex:music"
    """Music hobby, e.g. playing instruments, singing, etc."""
    ART = "ex:art"
    """Art hobby, e.g. painting, drawing, etc."""


class Person(Entity):
    """A simple Person schema"""

    model_config = ConfigDict(
        json_schema_extra={
            "@context": [
                "https://example.com/Entity.json",  # import the context of the parent class
                {
                    # object property definition
                    "hobbies": {
                        "@id": "ex:hobbies",
                        "@type": "@id",
                    },
                    "knows": {
                        "@id": "schema:knows",
                        "@type": "@id",
                        "@container": "@set",
                    },
                },
            ],
            "$id": "https://example.com/Person.json",
            "defaultProperties": ["type", "name", "hobbies"],
        }
    )
    type: str | None = "ex:Person.json"
    hobbies: list[Hobby] | None = None
    """interests of the person, e.g. sports, music, art"""
    knows: list["Person"] | None = Field(
        None,
        # object property pointing to another Person
        json_schema_extra={"range": "https://example.com/Person.json"},
    )


editor = OoldDemoEditor(Person)
pn.serve(editor.servable())
