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


# The pattern for ai_used_for in the Community Library: QuantEcon/community-library,
# schemas/solution-metadata.schema.json, commit 4e6faab02b1a40f9d2d9da6c5743032c11340e4f.
COMMUNITY_LIBRARY_AI_USED_FOR = (
    "^(drafting|editing|code|derivation checks|literature|figures)"
    "(, (drafting|editing|code|derivation checks|literature|figures))*$"
)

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
    (("licence",), "MIT", "licence"),
    (("email",), "a.author@example.org", "email"),
    # A newline: Python's re lets $ match before a final one.
    (("slug",), "mccall-search-model\n", "slug"),
    (("source", "ref"), "3f2c9e10a4b5c6d7e8f90123456789abcdef0123\n", "ref"),
    (("legacy", "id"), "5c3f8a2e9b1d4c6f7a0e3b21\n", "id"),
    (("published",), "2027-02-01\n", "published"),
    (("topics",), ["labour\n"], "topics"),
    (("source", "path"), "search/\nmccall.ipynb", "path"),
    (("authors", 0, "github"), "aauthor\n", "github"),
    (("ai_used_for",), "editing\n", "ai_used_for"),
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


# Discussion: written at publication with published and updated.


def test_discussion_is_required_after_publication(validator, example):
    del example["discussion"]
    assert_rejected(validator, example, "discussion")


def test_discussion_is_optional_before_publication(validator, example):
    for field in ("published", "updated", "discussion"):
        del example[field]
    assert_valid(validator, example)


@pytest.mark.parametrize("kept", ["published", "updated", "discussion"])
def test_publication_fields_come_together(validator, example, kept):
    for field in {"published", "updated", "discussion"} - {kept}:
        del example[field]
    assert_rejected(validator, example, kept)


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


def test_ai_fields_unchanged_from_community_library_copy(schema):
    """Guards against local edits only.

    It compares the schema with a copy of the Community Library's definitions taken
    at commit 4e6faab02b1a40f9d2d9da6c5743032c11340e4f, kept in this file. It cannot
    notice a later change in the library itself.
    """
    ai_level = schema["properties"]["ai_level"]
    assert (ai_level["type"], ai_level["minimum"], ai_level["maximum"]) == ("integer", 0, 3)
    assert [category["word"] for category in ai_level["x-categories"]] == [
        "No AI",
        "AI-edited",
        "AI-assisted",
        "AI-generated",
    ]
    ai_used_for = schema["properties"]["ai_used_for"]
    assert (ai_used_for["type"], ai_used_for["pattern"]) == ("string", COMMUNITY_LIBRARY_AI_USED_FOR)
