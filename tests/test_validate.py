"""The validation script: a passing and at least one failing case for each rule.

Each failing case asserts the set of rules that fail, so that it fails for the stated
reason and no other.
"""

import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from notes_tools import validate
from notes_tools.validate import Problem, check, load_meta, main

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = (ROOT / "tests" / "data" / "design-example.yml").read_text(encoding="utf-8")
SLUG = "mccall-search-model"
VALID = EXAMPLE  # the design's example, published
# A new submission: the example without the fields written at publication.
NEW = re.sub(r"^(published|updated|discussion):.*\n", "", VALID, flags=re.M)
MISSING = object()  # a file the folder does not have


def edit(text, pattern, replacement):
    """Replace the one line of text that matches pattern with the literal replacement."""
    text, count = re.subn(pattern, lambda _: replacement, text, flags=re.M)
    assert count == 1, pattern
    return text


# The example with a topic that topics.yml does not list.
UNKNOWN_TOPIC = edit(EXAMPLE, r"^topics:.*$", "topics: [labour, dynamic-programming]")


def notebook(source="print('hello')", minor=5):
    cell = {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": []}
    cell |= {"source": source, "id": "cell-1"} if minor >= 5 else {"source": source}
    return {"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": minor}


def encode(nb, **options):
    return json.dumps(nb, **options).encode("utf-8")


@pytest.fixture
def root(tmp_path):
    """A repository with the real schema and topic list, and no notebooks yet."""
    (tmp_path / "schema").mkdir()
    shutil.copy(ROOT / "schema" / "meta.schema.json", tmp_path / "schema")
    shutil.copy(ROOT / "topics.yml", tmp_path)
    return tmp_path


def add(root, name=SLUG, meta=None, nb=None):
    """Add notebooks/<name>/: by default a valid new submission, with its own notebook."""
    folder = root / "notebooks" / name
    folder.mkdir(parents=True)
    if meta is None:
        meta = edit(NEW, r"^slug:.*$", f"slug: {name}")
    if meta is not MISSING:
        (folder / "meta.yml").write_text(meta, encoding="utf-8")
    if nb is None:
        nb = encode(notebook(f"print({name!r})"))
    if nb is not MISSING:
        (folder / "notebook.ipynb").write_bytes(nb)
    return folder


def rules(root, **options):
    problems, _ = check(root, **options)
    return {problem.rule for problem in problems}


# A valid folder


@pytest.mark.parametrize("meta, published", [(VALID, {SLUG}), (NEW, ())], ids=["published", "new"])
def test_valid_folder_passes(root, meta, published):
    add(root, meta=meta)
    assert check(root, published=published) == ([], 1)


def test_design_example_passes(root):
    add(root, meta=EXAMPLE)
    assert check(root, published={SLUG}) == ([], 1)


def test_topic_not_in_the_list_fails_with_its_name(root):
    add(root, meta=UNKNOWN_TOPIC)
    message = "topics[1]: 'dynamic-programming' is not in topics.yml"
    expected = [Problem("topics", f"notebooks/{SLUG}/meta.yml", message)]
    assert check(root, published={SLUG}) == (expected, 1)


# Folder: exactly meta.yml and notebook.ipynb, both regular files


@pytest.mark.parametrize("missing", ["meta", "nb"])
def test_missing_file_fails(root, missing):
    add(root, **{missing: MISSING})
    assert rules(root) == {"folder"}


@pytest.mark.parametrize("extra", ["data.csv", ".ipynb_checkpoints/notebook-checkpoint.ipynb"])
def test_other_file_in_folder_fails(root, extra):
    path = add(root) / extra
    path.parent.mkdir(exist_ok=True)
    path.write_text("x", encoding="utf-8")
    assert rules(root) == {"folder"}


def test_linked_notebook_fails(root, tmp_path):
    folder = add(root, nb=MISSING)
    (tmp_path / "elsewhere.ipynb").write_bytes(encode(notebook()))
    (folder / "notebook.ipynb").symlink_to(tmp_path / "elsewhere.ipynb")
    assert rules(root) == {"folder"}


def test_file_beside_folders_fails(root):
    add(root)
    (root / "notebooks" / "README.md").write_text("x", encoding="utf-8")
    assert rules(root) == {"folder"}


# Loading meta.yml: plain scalars are typed by the YAML 1.2 core schema, as YAML 1.1 types them


def test_loader_types_only_null_booleans_and_numbers():
    text = "a: 2027-02-01\ng: true\nh: 42\ni: 0x1F\nj: 1.5\nk: ~\nl: '0123'\n"
    expected = {"a": "2027-02-01", "g": True, "h": 42, "i": 31, "j": 1.5, "k": None, "l": "0123"}
    assert load_meta(text) == expected


@pytest.mark.parametrize("value", ["on", "No", "y", "0123", "08", "1_000", "1:30", "1e3", "0o17"])
def test_bare_value_that_yaml_1_1_reads_otherwise_fails(value):
    with pytest.raises(yaml.MarkedYAMLError, match="put it in quotes"):
        load_meta(f"a: [{value}]\n")


@pytest.mark.parametrize("value, rule", [("on", {"yaml"}), ('"on"', set())])
def test_github_on_must_be_quoted(root, value, rule):
    add(root, meta=edit(VALID, r"^    github:.*$", f"    github: {value}"))
    assert rules(root) == rule


DIGITS_ID = "123456789012345678901234"
DIGITS_REF = "1234567890123456789012345678901234567890"
BARE = [
    ("2024", r"^slug:.*$", "slug: {}", "2024"),
    (SLUG, r"^  id:.*$", "  id: {}", DIGITS_ID),
    (SLUG, r"^  ref:.*$", "  ref: {}", DIGITS_REF),
]
BARE_TRUE = (SLUG, r"^title:.*$", "title: {}", "true")


@pytest.mark.parametrize("name, pattern, line, value", [*BARE, BARE_TRUE])
def test_bare_number_or_boolean_for_a_string_fails(root, name, pattern, line, value):
    add(root, name, meta=edit(VALID, pattern, line.format(value)))
    problems, _ = check(root)
    assert {problem.rule for problem in problems} == {"schema"}
    assert all("put it in quotes" in problem.message for problem in problems)


@pytest.mark.parametrize("name, pattern, line, value", BARE)
def test_quoted_number_for_a_string_passes(root, name, pattern, line, value):
    add(root, name, meta=edit(VALID, pattern, line.format(f'"{value}"')))
    assert check(root) == ([], 1)


INVALID_YAML = {
    "syntax": "slug: [unclosed\n",
    "duplicate-key": VALID + "level: graduate\n",
    "two-documents": "a: 1\n---\n",
    "anchor": edit(NEW, r"^title:.*$", "title: &title Job search"),
    "bad-tag": edit(NEW, r"^pick:.*$", "pick: !!bool maybe"),
    "too-deep": edit(NEW, r"^topics:.*$", "topics: " + "[" * 5000 + "]" * 5000),  # PyYAML fails
    "deep": edit(NEW, r"^topics:.*$", "topics: [{0}, {0}]".format("[" * 400 + "]" * 400)),
    "lone-surrogate": edit(NEW, r"^title:.*$", 'title: "Job search \\uD800"'),
    "long-list": edit(NEW, r"^topics:.*$", f"topics: [{', '.join(['labour'] * 101)}]"),
}


@pytest.mark.parametrize("meta", INVALID_YAML.values(), ids=INVALID_YAML.keys())
def test_invalid_yaml_fails(root, meta):
    add(root, meta=meta)
    assert rules(root) == {"yaml"}


@pytest.mark.parametrize("size, rule", [(100_000, set()), (100_001, {"size"})])
def test_meta_size(root, size, rule):
    add(root, meta=NEW + "#" * (size - len(NEW.encode("utf-8")) - 1) + "\n")
    assert rules(root) == rule


# Schema, with dates checked as calendar dates


def test_missing_field_fails(root):
    add(root, meta=edit(NEW, r"^title:.*\n", ""))
    assert rules(root) == {"schema"}


@pytest.mark.parametrize("date", ["2027-02-30", "2027-02-29", "2027-04-31"])
def test_impossible_date_fails(root, date):
    add(root, meta=VALID.replace("2027-02-01", date))
    problems, _ = check(root)
    assert [problem.message for problem in problems] == [
        f"published: '{date}' is not a 'date'",
        f"updated: '{date}' is not a 'date'",
    ]


def test_impossible_legacy_date_fails(root):
    add(root, meta=VALID.replace("2018-03-14", "2018-02-30"))
    message = "legacy.date: '2018-02-30' is not a 'date'"
    assert check(root) == ([Problem("schema", f"notebooks/{SLUG}/meta.yml", message)], 1)


@pytest.mark.parametrize("field, value", [("discussion", "42.0"), ("ai_level", "1.0")])
def test_whole_number_float_for_an_integer_fails(root, field, value):
    add(root, meta=edit(VALID, rf"^{field}:.*$", f"{field}: {value}"))
    assert rules(root) == {"schema"}


def test_deep_meta_is_caught_by_the_schema_check_too(root, monkeypatch):
    monkeypatch.setattr(validate, "MAX_META_DEPTH", None)
    add(root, meta=INVALID_YAML["deep"])
    add(root, "job-search", meta="slug: [unclosed\n")  # still checked
    assert rules(root) == {"schema", "yaml"}


def test_updated_before_published_fails(root):
    add(root, meta=edit(VALID, r"^updated:.*$", "updated: 2026-01-01"))
    assert rules(root) == {"dates"}


def test_leap_day_passes(root):
    add(root, meta=VALID.replace("2027-02-01", "2028-02-29"))
    assert check(root) == ([], 1)


# Slug and folder name


def test_slug_other_than_folder_name_fails(root):
    add(root, "job-search", meta=NEW)
    assert rules(root) == {"slug"}


# Topics


def test_unknown_topic_fails(root):
    add(root, meta=edit(NEW, r"^topics:.*$", "topics: [labour, growth]"))
    assert rules(root) == {"topics"}


# Licence: the SPDX grammar and identifiers; not-stated as the schema says


# mit: identifiers match without regard to case. not-stated: the example has a legacy id.
@pytest.mark.parametrize("licence", [
    "MIT", "mit", "(MIT OR Apache-2.0) AND CC-BY-4.0", "GPL-2.0+", "LicenseRef-author-terms",
    "GPL-2.0-or-later WITH Classpath-exception-2.0", "not-stated",
])  # fmt: skip
def test_spdx_licence_passes(root, licence):
    add(root, meta=edit(VALID, r"^license:.*$", f"license: {licence}"))
    assert check(root) == ([], 1)


@pytest.mark.parametrize("licence", [
    "(MIT", "MIT)", "((MIT OR Apache-2.0) AND CC-BY-4.0",  # unbalanced
    "(MIT AND Apache-2.0) WITH Classpath-exception-2.0",  # WITH after a compound
    "MIT WITH Apache-2.0",  # WITH followed by a licence
    "Classpath-exception-2.0",  # an exception alone
    "CC-BY-4.0 AND MIT-ish",  # not on the SPDX licence list
    "LicenseRef-terms+", "DocumentRef-x:LicenseRef-y",  # no other SPDX document to refer to
])  # fmt: skip
def test_invalid_spdx_licence_fails(root, licence):
    add(root, meta=edit(NEW, r"^license:.*$", f"license: {licence}"))
    assert rules(root) == {"license"}


def test_not_stated_without_legacy_id_fails(root):
    meta = re.sub(r"^legacy:.*\n(?:  .*\n)*", "", NEW, flags=re.M)
    add(root, meta=edit(meta, r"^license:.*$", "license: not-stated"))
    assert rules(root) == {"schema"}


# Folders on main: published, updated and discussion are required there and refused elsewhere


def test_published_notebook_without_publication_fields_fails(root):
    add(root, meta=NEW)
    problems, _ = check(root, published={SLUG})
    assert [(problem.rule, problem.message.split(":")[0]) for problem in problems] == [
        ("published", "published"), ("published", "updated"), ("published", "discussion"),
    ]  # fmt: skip


def test_publication_fields_before_publication_fail(root):
    add(root, "job-search", meta=edit(VALID, r"^slug:.*$", "slug: job-search"))  # on main
    add(root, meta=VALID)
    problems, _ = check(root, published={"job-search"})
    assert [(problem.rule, problem.message.split(":")[0]) for problem in problems] == [
        ("unpublished", "published"), ("unpublished", "updated"), ("unpublished", "discussion"),
    ]  # fmt: skip


def test_publication_fields_are_not_checked_without_the_folders_on_main(root):
    add(root, meta=VALID)
    add(root, "job-search")
    assert check(root) == ([], 2)


# Deleting a folder on main: only from a branch of this repository. A slug never changes, so
# renaming one fails on its publication fields, from anywhere.

TAKEDOWN = "notebooks/job-search: on main, and deleted or renamed here"
JOB_SEARCH = ["notebooks/job-search/meta.yml", "notebooks/job-search/notebook.ipynb"]
SAME = pytest.mark.parametrize("same_repository", [False, True], ids=["fork", "same-repository"])


@SAME
def test_deleting_a_folder_on_main(root, same_repository):
    add(root, meta=VALID)
    found = rules(root, published={SLUG, "job-search"}, changed=JOB_SEARCH,
                  same_repository=same_repository)
    assert found == (set() if same_repository else {"removed"})


@SAME
def test_renaming_a_folder_on_main_fails(root, same_repository):
    add(root, "job-search", meta=edit(VALID, r"^slug:.*$", "slug: job-search"))  # was SLUG
    changed = [f"notebooks/{SLUG}/meta.yml", f"notebooks/{SLUG}/notebook.ipynb", *JOB_SEARCH]
    problems, _ = check(root, published={SLUG}, changed=changed, same_repository=same_repository)
    removed = [] if same_repository else ["removed"]
    assert [problem.rule for problem in problems] == ["unpublished"] * 3 + removed


def test_folder_taken_down_after_the_merge_commit_is_not_unpublished(root):
    """A re-run after a takedown on main: the older merge commit still has the folder."""
    add(root, meta=VALID)
    add(root, "job-search", meta=edit(VALID, r"^slug:.*$", "slug: job-search"))
    add(root, "new-folder")  # the pull request's own
    changed = ["notebooks/new-folder/meta.yml", "notebooks/new-folder/notebook.ipynb"]
    assert check(root, published={SLUG}, changed=changed) == ([], 3)
    assert rules(root, published={SLUG}) == {"unpublished"}  # without --changed, as before


def test_folder_main_gained_after_the_merge_commit_is_not_deleted(root):
    """A re-run after main gains notebooks/other: the merge commit checked is older."""
    add(root, "job-search")
    assert check(root, published={"other"}, changed=JOB_SEARCH) == ([], 1)


@pytest.mark.parametrize("option, code", [([], 1), (["--same-repository"], 0)])
def test_command_reads_same_repository(root, capsys, tmp_path, option, code):
    (tmp_path / "published").write_bytes(b"notebooks/job-search\0")
    options = ["--published", str(tmp_path / "published"), *option]
    assert main([str(root / "notebooks"), *options]) == code
    assert (TAKEDOWN in capsys.readouterr().out) == (code == 1)


# The guard: a pull request that changes notebooks/ changes nothing else

NOTEBOOK = f"notebooks/{SLUG}/notebook.ipynb"
OTHERS = ["src/notes_tools/validate.py", "schema/meta.schema.json", "topics.yml",
          ".github/workflows/checks.yml", "pyproject.toml", "constraints.txt",
          "tests/conftest.py", "conftest.py", "setup.py", "README.md"]  # fmt: skip


@pytest.mark.parametrize("other", OTHERS)
def test_notebook_changed_with_anything_else_fails(root, other):
    add(root)
    problems, _ = check(root, changed=[NOTEBOOK, f"notebooks/{SLUG}/meta.yml", other])
    assert [(problem.rule, problem.path) for problem in problems] == [("guard", "notebooks")]
    assert problems[0].message.endswith(f"own pull request: {other}")


@pytest.mark.parametrize("changed", [
    [NOTEBOOK, "notebooks/job-search/meta.yml"],  # notebooks only
    OTHERS,  # no notebook
    ["notebooks-old/a.ipynb", "src/notes_tools/validate.py"],  # notebooks-old is not notebooks
])  # fmt: skip
def test_notebooks_alone_or_no_notebook_passes(root, changed):
    assert rules(root, changed=changed) == set()


def test_command_reads_changed_paths(root, capsys, tmp_path):
    (tmp_path / "changed").write_bytes(f"{NOTEBOOK}\0src/a b.py\0".encode("utf-8"))
    assert main([str(root / "notebooks"), "--changed", str(tmp_path / "changed")]) == 1
    assert capsys.readouterr().out.splitlines()[0].endswith("own pull request: src/a b.py")


# Size: at most 10 MB, that is 10,000,000 bytes


@pytest.mark.parametrize("size, rule", [(10_000_000, set()), (10_000_001, {"size"})])
def test_notebook_size(root, size, rule):
    data = encode(notebook())
    add(root, nb=data + b" " * (size - len(data)))  # white space after JSON is valid
    assert rules(root) == rule


# Notebook format: strict JSON and a valid nbformat 4 notebook


def changed(change):
    nb = notebook()
    change(nb)
    return encode(nb)


def deep(depth):
    return json.loads("[" * depth + "]" * depth)


# Each is valid but for the one thing named.
TAGS = [f"tag-{number}" for number in range(8_000)]
EMPTY = b'{"cells": [], "metadata": {%s}, "nbformat": 4, "nbformat_minor": 4}'
INVALID_NOTEBOOKS = {
    "text": b"print('hello')",
    "utf-16": b"\xff\xfe{}",
    "nan": EMPTY % b'"x": NaN',
    "duplicate-key": EMPTY % b'"x": 1, "x": 2',
    "array": b"[]",
    "nbformat-3": changed(lambda nb: nb.update(nbformat=3)),
    "nbformat-4.9": changed(lambda nb: nb.update(nbformat_minor=9)),
    "no-cells": changed(lambda nb: nb.pop("cells")),
    "cell-type": changed(lambda nb: nb["cells"][0].update(cell_type="script")),
    "no-cell-id": changed(lambda nb: nb["cells"][0].pop("id")),  # required from 4.5
    "duplicate-cell-id": changed(lambda nb: nb["cells"].append(dict(nb["cells"][0]))),
    "extra-key": changed(lambda nb: nb.update(extra=1)),
    "too-deep": b"[" * 100_000 + b"]" * 100_000,
    "cell-type-number": changed(lambda nb: nb["cells"][0].update(cell_type=5)),
    "lone-surrogate": changed(lambda nb: nb["cells"][0].update(source="\udc00")),
    "lone-surrogate-key": changed(lambda nb: nb["metadata"].update({"\udc00": 1})),
    "infinity": EMPTY % b'"x": 1e400',
    "cell-id-newline": changed(lambda nb: nb["cells"][0].update(id="a\n")),
    "deep-cells": EMPTY.replace(b"[]", b"[" * 800 + b"]" * 800) % b"",
    "deep-tags": changed(lambda nb: nb["cells"][0]["metadata"].update(tags=[deep(500)])),
    "many-outputs": changed(lambda nb: nb["cells"][0].update(outputs=[{}] * 20_000)),
    "many-tags": changed(lambda nb: nb["cells"][0]["metadata"].update(tags=[*TAGS, None])),
}


@pytest.mark.parametrize("data", INVALID_NOTEBOOKS.values(), ids=INVALID_NOTEBOOKS.keys())
def test_invalid_notebook_fails_quickly(root, data):
    add(root, nb=data)
    start = time.monotonic()
    problems, _ = check(root)
    assert time.monotonic() - start < 2  # jsonschema took 6 s on many-outputs, 8 on many-tags
    assert {problem.rule for problem in problems} == {"format"}


def test_nbformat_4_4_without_cell_ids_passes(root):
    add(root, nb=encode(notebook(minor=4)))
    assert check(root) == ([], 1)


def test_notebook_code_is_never_run(root, tmp_path):
    marker = tmp_path / "ran"
    add(root, nb=encode(notebook(f"open({str(marker)!r}, 'w').close()")))
    assert check(root) == ([], 1)
    assert not marker.exists()


# Slug uniqueness across notebooks/, ignoring case


def test_slug_used_by_two_folders_fails(root):
    add(root, "job-search")
    add(root, "job-search-2", meta=edit(NEW, r"^slug:.*$", "slug: job-search"))
    problems, _ = check(root)
    assert {problem.rule for problem in problems} == {"slug", "unique"}
    unique = [problem.path for problem in problems if problem.rule == "unique"]
    assert unique == ["notebooks/job-search", "notebooks/job-search-2"]


@pytest.mark.parametrize("name, meta", [
    ("Job-Search", MISSING),  # folder names that differ only in case
    ("job-search-2", edit(NEW, r"^slug:.*$", "slug: Job-Search")),  # slugs that do
])  # fmt: skip
def test_slugs_that_differ_only_in_case_fail(root, name, meta):
    add(root, "job-search")
    if (root / "notebooks" / name).exists():
        pytest.skip("the file system ignores case")
    add(root, name, meta=meta)
    problems, _ = check(root)
    unique = {problem.path for problem in problems if problem.rule == "unique"}
    assert unique == {"notebooks/job-search", f"notebooks/{name}"}


def test_one_folder_is_checked_against_the_others(root):
    add(root, "job-search")
    add(root, "job-search-2", meta=edit(NEW, r"^slug:.*$", "slug: job-search"))
    problems, checked = check(root, only="job-search")
    where = "notebooks/job-search"
    assert checked == 1
    assert [(problem.rule, problem.path) for problem in problems] == [("unique", where)]


# Duplicates: the SHA-256 of the bytes of notebook.ipynb


def test_same_notebook_in_two_folders_fails(root):
    add(root, "job-search", nb=encode(notebook()))
    add(root, "job-search-2", nb=encode(notebook()))
    problems, _ = check(root)
    assert [(problem.rule, problem.path) for problem in problems] == [
        ("duplicate", "notebooks/job-search/notebook.ipynb"),
        ("duplicate", "notebooks/job-search-2/notebook.ipynb"),
    ]


def test_large_group_names_a_few_others_then_counts(root):
    """Each problem names at most MAX_OTHERS other folders, so output does not grow as n squared."""
    names = [f"copy-{i}" for i in range(6)]
    for name in names:
        add(root, name, meta=edit(NEW, r"^slug:.*$", "slug: copy-0"), nb=encode(notebook()))
    problems, _ = check(root)
    unique = [problem for problem in problems if problem.rule == "unique"]
    duplicate = [problem for problem in problems if problem.rule == "duplicate"]
    assert [problem.path for problem in unique] == [f"notebooks/{name}" for name in names]
    assert unique[0].message.endswith(
        "is also used by notebooks/copy-1, notebooks/copy-2, notebooks/copy-3 and 2 more"
    )
    assert unique[5].message.endswith(
        "is also used by notebooks/copy-0, notebooks/copy-1, notebooks/copy-2 and 2 more"
    )
    assert len(duplicate) == 6
    assert duplicate[0].message.endswith(
        "as notebooks/copy-1/notebook.ipynb, notebooks/copy-2/notebook.ipynb, "
        "notebooks/copy-3/notebook.ipynb and 2 more"
    )


def test_group_of_four_names_all_three_others(root):
    for i in range(4):
        add(root, f"copy-{i}", nb=encode(notebook()))
    problems, _ = check(root)
    assert problems[0].message.endswith(
        "as notebooks/copy-1/notebook.ipynb, notebooks/copy-2/notebook.ipynb, "
        "notebooks/copy-3/notebook.ipynb"
    )


def test_oversized_notebook_is_not_hashed(root, monkeypatch):
    """A file over the limit fails on its size without being read, even to compare hashes."""
    import notes_tools.validate as validate

    add(root, "job-search", nb=b" " * (validate.MAX_NOTEBOOK_BYTES + 1))
    add(root, "job-search-2", nb=b" " * (validate.MAX_NOTEBOOK_BYTES + 1))

    def refuse(*args, **kwargs):
        raise AssertionError("an oversized notebook was read")

    monkeypatch.setattr(validate.hashlib, "file_digest", refuse)
    monkeypatch.setattr(validate.Path, "read_bytes", refuse)
    (root / "notebooks" / "job-search" / "meta.yml").unlink()  # so that no meta.yml is read
    (root / "notebooks" / "job-search-2" / "meta.yml").unlink()
    problems, _ = check(root)
    assert [(problem.rule, problem.path) for problem in problems if problem.rule == "size"] == [
        ("size", "notebooks/job-search/notebook.ipynb"),
        ("size", "notebooks/job-search-2/notebook.ipynb"),
    ]
    assert not [problem for problem in problems if problem.rule == "duplicate"]


@pytest.mark.parametrize("file", ["notebook.ipynb", "meta.yml"])
def test_unreadable_file_is_a_problem_and_checking_continues(root, monkeypatch, file):
    """A file that cannot be opened is reported, and the folders after it are still checked."""
    import notes_tools.validate as validate

    add(root, "job-search")
    add(root, "job-search-2", meta=MISSING)
    target = root / "notebooks" / "job-search" / file
    read_bytes, open_ = validate.Path.read_bytes, validate.Path.open

    def deny(real):
        def wrapper(self, *args, **kwargs):
            if self == target:
                raise PermissionError(13, "Permission denied")
            return real(self, *args, **kwargs)
        return wrapper

    monkeypatch.setattr(validate.Path, "read_bytes", deny(read_bytes))
    monkeypatch.setattr(validate.Path, "open", deny(open_))
    problems, checked = check(root)
    assert checked == 2
    found = [(problem.rule, problem.path, problem.message) for problem in problems]
    assert ("read", f"notebooks/job-search/{file}", "could not be read: Permission denied") in found
    assert ("folder", "notebooks/job-search-2/meta.yml", "missing") in found


def test_command_reports_an_unreadable_notebook_without_a_traceback(root, monkeypatch, capsys):
    import notes_tools.validate as validate

    add(root, "job-search")
    target = root / "notebooks" / "job-search" / "notebook.ipynb"
    read_bytes, open_ = validate.Path.read_bytes, validate.Path.open

    def deny(real):
        def wrapper(self, *args, **kwargs):
            if self == target:
                raise PermissionError(13, "Permission denied")
            return real(self, *args, **kwargs)
        return wrapper

    monkeypatch.setattr(validate.Path, "read_bytes", deny(read_bytes))
    monkeypatch.setattr(validate.Path, "open", deny(open_))
    assert main([str(root / "notebooks")]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "notebooks/job-search/notebook.ipynb: could not be read: Permission denied",
        "1 problem(s) found.",
    ]


def test_same_notebook_saved_differently_passes(root):
    add(root, "job-search", nb=encode(notebook()))
    add(root, "job-search-2", nb=encode(notebook(), indent=1))
    assert check(root) == ([], 2)


# notebooks/ itself


@pytest.mark.parametrize("kind", ["file", "link", "dangling-link"])
def test_notebooks_that_is_not_a_folder_fails(root, kind):
    notebooks = root / "notebooks"
    if kind == "file":
        notebooks.write_text("x", encoding="utf-8")
    elif kind == "link":  # to a folder holding a valid notebook folder
        add(root)
        notebooks.rename(root / "elsewhere")
        notebooks.symlink_to(root / "elsewhere")
    else:
        notebooks.symlink_to(root / "nowhere")
    problem = Problem("folder", "notebooks", "not a folder (a file or a link)")
    assert check(root) == ([problem], 0)
    assert main([str(root / "notebooks")]) == 1


# The command

NO_NOTEBOOKS = "No notebooks in notebooks/: nothing to check.\n"


def test_command_with_no_notebooks_succeeds(root, capsys):
    assert main([str(root / "notebooks")]) == 0
    assert capsys.readouterr().out == NO_NOTEBOOKS


def test_command_prints_each_problem(root, capsys):
    add(root, meta=UNKNOWN_TOPIC)
    add(root, "job-search", meta=NEW)
    assert main([str(root / "notebooks")]) == 1
    also = "the slug 'mccall-search-model', ignoring case, is also used by notebooks/"
    assert capsys.readouterr().out.splitlines() == [
        "notebooks/job-search/meta.yml: slug: 'mccall-search-model' is not the folder name "
        "'job-search'",
        f"notebooks/{SLUG}/meta.yml: topics[1]: 'dynamic-programming' is not in topics.yml",
        f"notebooks/job-search: {also}{SLUG}",
        f"notebooks/{SLUG}: {also}job-search",
        "4 problem(s) found.",
    ]


def test_command_checks_one_folder(root, capsys):
    add(root)
    assert main([str(root / "notebooks" / SLUG)]) == 0
    assert capsys.readouterr().out == "1 notebook folder(s) checked: no problems.\n"


@pytest.mark.parametrize("listing", [f"notebooks/{SLUG}\0notebooks/other\0", f"{SLUG}\n"])
def test_command_reads_published_folders(root, capsys, tmp_path, listing):
    add(root)
    (tmp_path / "published").write_bytes(listing.encode("utf-8"))
    assert main([str(root / "notebooks"), "--published", str(tmp_path / "published")]) == 1
    assert "meta.yml: discussion: missing" in capsys.readouterr().out


@pytest.mark.parametrize("path", [".", "schema", "notebooks/no-such-folder"])
def test_command_rejects_other_paths(root, path):
    with pytest.raises(SystemExit) as raised:
        main([str(root / path)])
    assert raised.value.code == 2


def test_command_runs_as_a_module(root):
    command = [sys.executable, "-m", "notes_tools.validate", str(root / "notebooks")]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert (result.returncode, result.stdout) == (0, NO_NOTEBOOKS)


def test_messages_escape_control_characters_and_are_short():
    problem = Problem("folder", "notebooks/a\n::error::b", "c\x1b")
    assert str(problem) == "notebooks/a\\n::error::b: c\\x1b"
    assert str(Problem("slug", "a", "b" * 400)) == "a: " + "b" * 299 + "…"


def test_command_prints_at_most_10_problems_for_each_file(root, capsys):
    add(root, meta=edit(NEW, r"^topics:.*$", f"topics: [{', '.join(TAGS[:15])}]"))
    assert main([str(root / "notebooks")]) == 1
    assert capsys.readouterr().out.splitlines()[10:] == [
        f"notebooks/{SLUG}/meta.yml: and 5 more problem(s)", "15 problem(s) found."]
