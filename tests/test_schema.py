"""The metadata schema accepts the design's example and rejects invalid fields."""

import pytest
from jsonschema import Draft202012Validator

DELETE = object()  # in INVALID, means "remove the field"


def change(meta, path, value):
    """Set the field at path to value, or remove it if value is DELETE."""
    *parents, key = path
    target = meta
    for part in parents:
        target = target[part]
    if value is DELETE:
        del target[key]
    else:
        target[key] = value


def assert_valid(validator, meta):
    assert [error.message for error in validator.iter_errors(meta)] == []


def assert_rejected(validator, meta, field):
    """Assert that meta is invalid, and that an error is about field.

    An error is about field if field is on its path, or if its message quotes
    field, as messages for missing, unexpected and dependent fields do.
    """
    errors = list(validator.iter_errors(meta))
    assert errors, f"expected a rejection about {field!r}"
    assert any(
        field in error.absolute_path or f"'{field}'" in error.message for error in errors
    ), [error.message for error in errors]


# A copy of the AI-disclosure definitions and rule in the Community Library:
# QuantEcon/community-library, schemas/solution-metadata.schema.json,
# commit 4e6faab02b1a40f9d2d9da6c5743032c11340e4f.
COMMUNITY_LIBRARY_AI_LEVEL = {
    "description": (
        "How the text and code were produced: 0 No AI, 1 AI-edited, 2 AI-assisted, "
        "3 AI-generated. Report the highest category that applies to any substantial part."
    ),
    "type": "integer",
    "minimum": 0,
    "maximum": 3,
    "x-categories": [
        {"level": 0, "word": "No AI", "summary": "No AI was used."},
        {"level": 1, "word": "AI-edited", "summary": "People wrote it; AI suggested edits."},
        {
            "level": 2,
            "word": "AI-assisted",
            "summary": "AI drafted some or most of it; people edited it throughout.",
        },
        {"level": 3, "word": "AI-generated", "summary": "AI drafted it; people edited it lightly."},
    ],
}
COMMUNITY_LIBRARY_AI_USED_FOR = {
    "description": (
        "What AI was used for, comma-separated, from: drafting, editing, code, "
        "derivation checks, literature, figures. Required when ai_level is above 0."
    ),
    "type": "string",
    "pattern": (
        "^(drafting|editing|code|derivation checks|literature|figures)"
        "(, (drafting|editing|code|derivation checks|literature|figures))*$"
    ),
}
COMMUNITY_LIBRARY_AI_RULE = {
    "if": {"properties": {"ai_level": {"minimum": 1}}, "required": ["ai_level"]},
    "then": {"required": ["ai_used_for"]},
}

# Each case changes one field of the design's example: (path, value, field the error is about).
INVALID = [
    (("slug",), DELETE, "slug"),
    (("slug",), "McCall-search-model", "slug"),
    (("slug",), "mccall_search_model", "slug"),
    (("slug",), "mccall--search", "slug"),
    (("slug",), "-mccall", "slug"),
    (("slug",), "a" * 81, "slug"),
    (("title",), DELETE, "title"),
    (("title",), "", "title"),
    (("title",), "   ", "title"),
    (("title",), 42, "title"),
    (("authors",), DELETE, "authors"),
    (("authors",), [], "authors"),
    (("authors",), "A. Author", "authors"),
    (("authors", 0, "name"), DELETE, "name"),
    (("authors", 0, "name"), "", "name"),
    (("authors", 0, "github"), "@aauthor", "github"),
    (("authors", 0, "github"), "a" * 40, "github"),
    (("authors", 0, "orcid"), "0000-0000-0000", "orcid"),
    (("authors", 0, "orcid"), "https://orcid.org/0000-0000-0000-0000", "orcid"),
    (("authors", 0, "email"), "a.author@example.org", "email"),
    (("summary",), DELETE, "summary"),
    (("summary",), "", "summary"),
    (("level",), DELETE, "level"),
    (("level",), "phd", "level"),
    (("level",), "Undergraduate", "level"),
    (("topics",), DELETE, "topics"),
    (("topics",), [], "topics"),
    (("topics",), "labour", "topics"),
    (("topics",), ["Labor Economics"], "topics"),
    (("topics",), ["labour", "labour"], "topics"),
    (("language",), DELETE, "language"),
    (("language",), "Python", "language"),
    (("language",), "matlab", "language"),
    (("license",), DELETE, "license"),
    (("license",), "", "license"),
    (("license",), "CC BY 4.0", "license"),
    (("license",), "CC-BY-4.0 and MIT", "license"),
    (("license",), "CC-BY-4.0 AND", "license"),
    (("license",), "MIT AND AND", "license"),
    (("license",), "not-stated AND MIT", "license"),
    (("license",), "MIT\n", "license"),
    (("published",), "2027-2-1", "published"),
    (("published",), "01/02/2027", "published"),
    (("published",), "2027-13-01", "published"),
    (("published",), 20270201, "published"),
    (("updated",), "2027-02-32", "updated"),
    (("ai_level",), DELETE, "ai_level"),
    (("ai_level",), 4, "ai_level"),
    (("ai_level",), -1, "ai_level"),
    (("ai_level",), "1", "ai_level"),
    (("ai_level",), 1.5, "ai_level"),
    (("ai_used_for",), DELETE, "ai_used_for"),  # ai_level is 1 in the example
    (("ai_used_for",), "writing", "ai_used_for"),
    (("ai_used_for",), "editing,code", "ai_used_for"),
    (("ai_used_for",), ["editing"], "ai_used_for"),
    (("discussion",), 0, "discussion"),
    (("discussion",), "42", "discussion"),
    (("discussion",), "https://github.com/QuantEcon/notes/discussions/42", "discussion"),
    (("pick",), "false", "pick"),
    (("pick",), 0, "pick"),
    (("status",), "draft", "status"),
    (("status",), "Archived", "status"),
    (("source",), "aauthor/macro-notebooks", "source"),
    (("source", "repo"), DELETE, "repo"),
    (("source", "repo"), "macro-notebooks", "repo"),
    (("source", "repo"), "https://github.com/aauthor/macro-notebooks", "repo"),
    (("source", "path"), DELETE, "path"),
    (("source", "path"), "search/mccall.py", "path"),
    (("source", "path"), "/search/mccall.ipynb", "path"),
    (("source", "path"), "search/../mccall.ipynb", "path"),
    (("source", "ref"), DELETE, "ref"),
    (("source", "ref"), "3f2c9e1", "ref"),
    (("source", "ref"), "main", "ref"),
    (("source", "ref"), "3F2C9E10A4B5C6D7E8F90123456789ABCDEF0123", "ref"),
    (("source", "ref"), "3f2c9e10a4b5c6d7e8f90123456789abcdef01234", "ref"),
    (("source", "branch"), "main", "branch"),
    (("legacy",), {}, "legacy"),
    (("legacy", "id"), "5c3f", "id"),
    (("legacy", "id"), 123, "id"),
    (("legacy", "url"), "https://notes.quantecon.org/submission/5c3f", "url"),
    (("legacy",), {"date": "2018-03-14"}, "id"),
    (("legacy", "date"), "2018-3-14", "date"),
    (("legacy", "date"), "14/03/2018", "date"),
    (("legacy", "date"), "2018-03-14T09:00:00", "date"),
    (("legacy", "date"), 20180314, "date"),
    (("legacy", "submitted"), "2018-03-14", "submitted"),  # unknown, beside date
    (("licence",), "MIT", "licence"),
    (("email",), "a.author@example.org", "email"),
    # A newline: Python's re lets $ match before a final one.
    (("slug",), "mccall-search-model\n", "slug"),
    (("source", "ref"), "3f2c9e10a4b5c6d7e8f90123456789abcdef0123\n", "ref"),
    (("legacy", "id"), "5c3f8a2e9b1d4c6f7a0e3b21\n", "id"),
    (("published",), "2027-02-01\n", "published"),
    (("legacy", "date"), "2018-03-14\n", "date"),
    (("topics",), ["labour\n"], "topics"),
    (("source", "path"), "search/\nmccall.ipynb", "path"),
    (("authors", 0, "github"), "aauthor\n", "github"),
    (("ai_used_for",), "editing\n", "ai_used_for"),
    (("authors", 0, "orcid"), "0000-0000-0000-0000\n", "orcid"),
    (("source", "repo"), "aauthor/macro-notebooks\n", "repo"),
    # More rules, each with a case that fails if the rule is removed.
    (("authors", 0, "name"), "   ", "name"),
    (("source", "repo"), "aauthor/..", "repo"),
    (("source", "repo"), "aauthor/.", "repo"),
    (("license",), "CC-BY-4.0AND MIT", "license"),  # operator needs white space or ( ) before
    (("license",), "MIT ORApache-2.0", "license"),  # and after
]


def case_id(case):
    path, value, _ = case
    shown = "<missing>" if value is DELETE else repr(value)
    return ".".join(map(str, path)) + "=" + shown[:30]


def test_schema_is_valid_draft_2020_12(schema):
    Draft202012Validator.check_schema(schema)


def test_design_example_is_valid(validator, example):
    assert_valid(validator, example)


def test_new_submission_is_valid(validator, example):
    """An upload before publication: no publication fields, pick, status, source or legacy."""
    for field in ("published", "updated", "discussion", "pick", "status", "source", "legacy"):
        del example[field]
    assert_valid(validator, example)


@pytest.mark.parametrize("case", INVALID, ids=[case_id(case) for case in INVALID])
def test_invalid_field_is_rejected(validator, example, case):
    path, value, field = case
    change(example, path, value)
    assert_rejected(validator, example, field)


# Text: title, summary and author names need a visible character, in Python as in ECMA-262.

TEXT_FIELDS = [("title",), ("summary",), ("authors", 0, "name")]
INVISIBLE = ["﻿", "\x1c", "\x85", "​", "\x00", "　 "]


@pytest.mark.parametrize("path", TEXT_FIELDS, ids=[".".join(map(str, path)) for path in TEXT_FIELDS])
@pytest.mark.parametrize("value", INVISIBLE, ids=[ascii(value) for value in INVISIBLE])
def test_text_without_a_visible_character_is_rejected(validator, example, path, value):
    change(example, path, value)
    assert_rejected(validator, example, path[-1])


@pytest.mark.parametrize("value", ["Recherche d'emploi", "\U0001f4c8 Growth", "経済学"])
def test_text_in_any_script_is_accepted(validator, example, value):
    example["title"] = value
    assert_valid(validator, example)


# Licence


@pytest.mark.parametrize(
    "expression",
    [
        "MIT",
        "CC-BY-4.0",
        "(MIT OR Apache-2.0) AND CC-BY-4.0",
        "GPL-2.0-or-later WITH Classpath-exception-2.0",
        "GPL-2.0+",
        "LicenseRef-author-terms",
        "((MIT OR Apache-2.0) AND CC-BY-4.0)",
        "MIT OR (Apache-2.0 AND (BSD-2-Clause OR BSD-3-Clause))",
        "DocumentRef-x:LicenseRef-y",
    ],
)
def test_spdx_expression_is_accepted(validator, example, expression):
    example["license"] = expression
    assert_valid(validator, example)


@pytest.mark.parametrize(
    "value",
    [
        "NONE",
        "NOASSERTION",
        "none",
        "MIT OR NONE",
        "Not-stated",
        "NOT-STATED",
        "not-stated+",
        "LicenseRef-not-stated",
    ],
)
@pytest.mark.parametrize("has_legacy", [False, True], ids=["new", "legacy"])
def test_licence_stand_in_is_rejected(validator, example, value, has_legacy):
    """Only the exact value not-stated, with a legacy id, stands for no licence."""
    if not has_legacy:
        del example["legacy"]
    example["license"] = value
    assert_rejected(validator, example, "license")


def test_not_stated_is_rejected_without_a_legacy_id(validator, example):
    example["license"] = "not-stated"
    del example["legacy"]
    assert_rejected(validator, example, "legacy")


def test_not_stated_is_accepted_with_a_legacy_id(validator, example):
    example["license"] = "not-stated"
    assert_valid(validator, example)


# Legacy: id, and optionally the original date; published stays the date on Notes.


def test_legacy_date_is_optional(validator, example):
    del example["legacy"]["date"]
    assert_valid(validator, example)


# Discussion: written at publication with published and updated.

PUBLICATION = ["published", "updated", "discussion"]


@pytest.mark.parametrize("removed", PUBLICATION)
def test_publication_field_is_required_after_publication(validator, example, removed):
    """Removing one of the three from a published notebook is rejected, and named."""
    del example[removed]
    assert_rejected(validator, example, removed)


def test_discussion_is_optional_before_publication(validator, example):
    for field in PUBLICATION:
        del example[field]
    assert_valid(validator, example)


@pytest.mark.parametrize("kept", PUBLICATION)
def test_publication_fields_come_together(validator, example, kept):
    """Keeping one of the three is rejected, and each missing one is named."""
    missing = [field for field in PUBLICATION if field != kept]
    for field in missing:
        del example[field]
    for field in missing:
        assert_rejected(validator, example, field)


# AI disclosure


@pytest.mark.parametrize("level", [1, 2, 3])
def test_ai_used_for_is_required_above_level_0(validator, example, level):
    example["ai_level"] = level
    del example["ai_used_for"]
    assert_rejected(validator, example, "ai_used_for")


def test_ai_used_for_is_optional_at_level_0(validator, example):
    example["ai_level"] = 0
    del example["ai_used_for"]
    assert_valid(validator, example)


def test_ai_used_for_takes_several_uses(validator, example):
    example["ai_used_for"] = "drafting, code, derivation checks"
    assert_valid(validator, example)


def without(definition, *keys):
    return {key: value for key, value in definition.items() if key not in keys}


def test_ai_fields_unchanged_from_community_library_copy(schema):
    """Guards against local edits only.

    It compares ai_level, ai_used_for and the rule that ties them, in full, with the
    copy of the Community Library's definitions above, taken at commit
    4e6faab02b1a40f9d2d9da6c5743032c11340e4f. Only the $comment fields and the newline
    guard on ai_used_for are local. It cannot notice a later change in the library.
    """
    properties = schema["properties"]
    assert without(properties["ai_level"], "$comment") == COMMUNITY_LIBRARY_AI_LEVEL
    assert without(properties["ai_used_for"], "$comment", "not") == COMMUNITY_LIBRARY_AI_USED_FOR
    rules = [without(rule, "$comment") for rule in schema["allOf"]]
    assert COMMUNITY_LIBRARY_AI_RULE in rules
