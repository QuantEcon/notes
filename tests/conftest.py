"""Fixtures shared by the schema, topic-list and validation tests."""

import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from notes_tools.validate import load_meta

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "schema" / "meta.schema.json"
TOPICS_PATH = ROOT / "topics.yml"
EXAMPLE_PATH = Path(__file__).resolve().parent / "data" / "design-example.yml"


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
    return load_meta(EXAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def topics():
    return yaml.safe_load(TOPICS_PATH.read_text(encoding="utf-8"))
