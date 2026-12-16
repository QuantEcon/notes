"""Fixtures shared by the schema and topic-list tests."""

import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schema" / "meta.schema.json"
TOPICS_PATH = ROOT / "topics.yml"
EXAMPLE_PATH = Path(__file__).resolve().parent / "data" / "design-example.yml"


class MetaLoader(yaml.SafeLoader):
    """PyYAML's safe loader, except that dates stay strings.

    PyYAML follows YAML 1.1 and reads 2027-02-01 as a date object. The schema
    checks dates as strings, so meta.yml is loaded without that conversion.
    """


MetaLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


@pytest.fixture(scope="session")
def schema():
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def validator(schema):
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@pytest.fixture
def example():
    """The design's example, loaded afresh for each test so that tests can change it."""
    return yaml.load(EXAMPLE_PATH.read_text(encoding="utf-8"), Loader=MetaLoader)


@pytest.fixture(scope="session")
def topics():
    return yaml.safe_load(TOPICS_PATH.read_text(encoding="utf-8"))
