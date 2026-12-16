"""Check notebook folders: ``notes-validate notebooks`` or ``notes-validate notebooks/<slug>``.

A folder notebooks/<slug>/ holds exactly meta.yml and notebook.ipynb, both regular files.
meta.yml is at most 100 kB of YAML, without anchors, aliases, nesting deeper than 5, more
than 100 items in a list or mapping, or bare values that YAML 1.1 and 1.2 read differently.
It passes the schema, with integers as ints, updated is not before published, its slug is the
folder name, its topics are in topics.yml and its licence is an SPDX expression.
notebook.ipynb is at most 10 MB and a valid nbformat 4 notebook. Neither file holds a lone
surrogate. Across notebooks/, no two folders share a slug, ignoring case, or the SHA-256
of their notebook.ipynb. The command prints at most 10 problems for each file.

Given the folders on main, a folder there has published, updated and discussion, and a
folder not there has none of them. One there that is missing has been deleted or renamed,
which a pull request from a fork may not do; one from a branch of this repository may delete
it. Such a rename fails if the folder keeps its publication fields; one that strips them
looks like a deletion and a new folder, and is left to the maintainer who reviews it. Given
the paths a pull request changes, it may not change notebooks/ together with anything else,
such as the checks, and only folders whose paths it changes are checked for deletion and
for publication fields before publication.

Both files are read as data. A notebook is parsed as JSON and checked against the
nbformat schema; its code is never executed, imported or evaluated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import nbformat.v4
import yaml
from jsonschema import Draft202012Validator
from jsonschema.validators import extend
from nbformat.validator import ValidationError, get_validator
from packaging.licenses import InvalidLicenseExpression, canonicalize_license_expression

FILES = ("meta.yml", "notebook.ipynb")
SCHEMA = Path("schema", "meta.schema.json")
TOPICS = Path("topics.yml")
MAX_NOTEBOOK_BYTES = 10_000_000  # 10 MB in SI units (design, section 4.3)
MAX_META_BYTES = 100_000  # 100 kB; the design's example is under 2 kB
MAX_META_DEPTH = 5  # nested mappings and lists; the schema needs 3
MAX_META_ITEMS = 100  # in a list or mapping, so that uniqueItems stays quick
PUBLICATION_FIELDS = ("published", "updated", "discussion")
MAX_PROBLEMS = 10  # printed for each file
MAX_OTHERS = 3  # folders named in a "unique" or "duplicate" problem, before "and N more"
SCALARS = (bool, int, float)  # the types YAML 1.2 gives a bare value other than null
DATE = re.compile("[0-9]{4}-[0-9]{2}-[0-9]{2}")
# What comparing tags misses: 0123, octal in YAML 1.1, and y, n, yes, no, on and off in any
# case, some of which YAML 1.1 lists as booleans and PyYAML does not.
AMBIGUOUS = re.compile("[-+]?0[0-9]+|(?i:y|n|yes|no|on|off)")


class MetaLoader(yaml.SafeLoader):
    """PyYAML's safe loader, typing plain scalars by the YAML 1.2 core schema.

    PyYAML follows YAML 1.1, which reads 2027-02-01 as a date, on and yes as true and
    0123 as an octal number. Here only null, true, false and numbers are typed, as in
    YAML 1.2 readers; everything else, dates included, stays a string. A bare value that
    a YAML 1.1 reader would read otherwise, other than a date, is an error, as is a
    duplicate key. Anchors and aliases are refused.
    """

    yaml_implicit_resolvers: dict = {}

    def fetch_alias(self):
        mark = self.get_mark()
        raise yaml.scanner.ScannerError(None, None, "anchors and aliases are not allowed", mark)

    fetch_anchor = fetch_alias

    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        if kind is yaml.ScalarNode and implicit[0]:  # a bare value
            yaml11 = yaml.resolver.Resolver.yaml_implicit_resolvers.get(value[:1], [])
            old = next((t for t, regexp in yaml11 if regexp.match(value)), "tag:yaml.org,2002:str")
            if AMBIGUOUS.fullmatch(value) or old not in (tag, "tag:yaml.org,2002:timestamp"):
                return "!ambiguous"
        return tag

    def construct_ambiguous(self, node):
        message = f"YAML 1.1 and 1.2 read {node.value!r} differently: put it in quotes"
        raise yaml.constructor.ConstructorError(None, None, message, node.start_mark)

    def construct_yaml_int(self, node):
        value = self.construct_scalar(node)
        if value[:2] in ("0o", "0x"):
            return int(value[2:], 8 if value[1] == "o" else 16)
        return int(value)

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) < len(node.value):
            seen = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key {key!r}", key_node.start_mark
                    )
                seen.add(key)
        return mapping


MetaLoader.add_constructor("tag:yaml.org,2002:int", MetaLoader.construct_yaml_int)
MetaLoader.add_constructor("!ambiguous", MetaLoader.construct_ambiguous)
# The YAML 1.2 core schema (YAML 1.2.2, section 10.3.2). int comes before float, as there.
for _tag, _pattern, _first in [
    ("null", r"~|null|Null|NULL|", ["~", "n", "N", ""]),
    ("bool", r"true|True|TRUE|false|False|FALSE", list("tTfF")),
    ("int", r"[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+", list("-+0123456789")),
    ("float", r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
     r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)", list("-+.0123456789")),
]:
    _regexp = re.compile(f"^(?:{_pattern})$")
    MetaLoader.add_implicit_resolver(f"tag:yaml.org,2002:{_tag}", _regexp, _first)


def load_meta(text):
    """Load the text of a meta.yml."""
    return yaml.load(text, Loader=MetaLoader)


@dataclass(frozen=True)
class Problem:
    rule: str  # such as folder, read, schema, license, format or duplicate
    path: str  # relative to the repository, such as notebooks/<slug>/meta.yml
    message: str  # starts with the field, if there is one

    def __str__(self):
        # Escape control characters, so that a value cannot start a line of its own.
        path, message = ("".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
                         for text in (self.path, self.message))
        return f"{path}: {_short(message)}"


def _regular(path):
    return path.is_file() and not path.is_symlink()


def _unreadable(where, error):
    """The problem for a file that exists and cannot be read, such as one without permission."""
    return Problem("read", where, f"could not be read: {error.strerror or type(error).__name__}")


def _short(text, limit=300):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _field(path, message):
    """Prefix message with the field at path, such as authors[0].github."""
    field = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path)
    return f"{field.lstrip('.')}: {message}" if field else message


def _check_contents(folder, where):
    problems = []
    for entry in sorted(folder.iterdir()):
        if entry.name not in FILES:
            message = "not allowed: a notebook folder holds only meta.yml and notebook.ipynb"
            problems.append(Problem("folder", f"{where}/{entry.name}", message))
    for name in FILES:
        path = folder / name
        if not path.exists() and not path.is_symlink():
            problems.append(Problem("folder", f"{where}/{name}", "missing"))
        elif not _regular(path):
            problems.append(Problem("folder", f"{where}/{name}", "not a regular file"))
    return problems


def _check_data(value, max_depth=None):
    """Describe what is wrong with loaded data, if anything: nesting deeper than max_depth,
    or a lone surrogate (U+D800 to U+DFFF), which an escape can write but UTF-8 cannot."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if max_depth and depth > max_depth:
                return f"nested more than {max_depth} levels deep"
            if max_depth and len(item) > MAX_META_ITEMS:
                return f"a list or mapping holds more than {MAX_META_ITEMS} items"
            items = [*item.keys(), *item.values()] if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in items)
        elif isinstance(item, str) and (lone := re.search("[\ud800-\udfff]", item)):
            return f"a string holds U+{ord(lone.group()):04X}, a lone surrogate, not text"
    return None


def _load_meta_file(path, where):
    """Return (meta, problems); meta is None when the file cannot be loaded."""
    if not _regular(path):
        return None, []
    try:
        size = path.stat().st_size
        data = b"" if size > MAX_META_BYTES else path.read_bytes()
    except OSError as error:
        return None, [_unreadable(where, error)]
    if size > MAX_META_BYTES:
        message = f"{size:,} bytes; the limit is {MAX_META_BYTES:,} bytes"
        return None, [Problem("size", where, message)]
    try:
        meta = load_meta(data.decode("utf-8"))
    except UnicodeDecodeError as error:
        message = f"not UTF-8 text: {error.reason} at byte {error.start}"
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        at = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        text = ", ".join(part for part in (error.context, error.problem) if part)
        message = f"not valid YAML: {text}{at}"
    except Exception as error:  # such as !!bool maybe, or nesting too deep
        message = f"not valid YAML: {type(error).__name__}: {' '.join(str(error).split())}"
    else:
        if (message := _check_data(meta, MAX_META_DEPTH)) is None:
            return meta, []
    return None, [Problem("yaml", where, message)]


def _schema_message(error):
    message, expected = error.message, error.validator_value
    expected = expected if isinstance(expected, list) else [expected]
    if error.validator == "type" and "string" in expected and type(error.instance) in SCALARS:
        kind = "true or false" if isinstance(error.instance, bool) else "a number"
        message += f"; YAML reads the bare value as {kind}: put it in quotes"
    return _field(error.absolute_path, message)


def _check_meta(meta, name, where, rules, published, touched=True):
    validator, topics = rules
    # Each not: {pattern: ...} in the schema guards a string. A value of another type
    # matches no pattern, so fails the not, and its type error already reports it.
    try:
        problems = [
            Problem("schema", where, _schema_message(error))
            for error in validator.iter_errors(meta)
            if error.validator != "not" or isinstance(error.instance, str)
        ]
    except RecursionError:  # a backstop: the loader refuses deep nesting
        return [Problem("schema", where, "could not be checked: nested too deep")]
    if not isinstance(meta, dict):
        return problems
    slug = meta.get("slug")
    if isinstance(slug, str) and slug != name:
        problems.append(Problem("slug", where, f"slug: {slug!r} is not the folder name {name!r}"))
    for index, topic in enumerate(meta["topics"] if isinstance(meta.get("topics"), list) else []):
        if isinstance(topic, str) and topic not in topics:
            message = f"topics[{index}]: {topic!r} is not in topics.yml"
            problems.append(Problem("topics", where, message))
    licence = meta.get("license")
    if isinstance(licence, str) and licence != "not-stated":  # the schema checks not-stated
        try:
            canonicalize_license_expression(licence)
        except InvalidLicenseExpression as error:
            message = f"license: {error}; identifiers come from the SPDX list, or LicenseRef-…"
            problems.append(Problem("license", where, message))
    first, last = meta.get("published"), meta.get("updated")
    dates = [value for value in (first, last) if isinstance(value, str) and DATE.fullmatch(value)]
    if len(dates) == 2 and last < first:
        message = f"updated: {last!r} is earlier than published, {first!r}"
        problems.append(Problem("dates", where, message))
    fields = ", ".join(PUBLICATION_FIELDS)
    for field in PUBLICATION_FIELDS if published is not None else ():
        if name in published and field not in meta:
            message = f"{field}: missing; a published notebook has {fields}"
            problems.append(Problem("published", where, message))
        elif name not in published and field in meta and touched:
            message = f"{field}: not allowed before publication; the publish action writes {fields}"
            problems.append(Problem("unpublished", where, message))
    return problems


def _check_changes(changed):
    """A pull request that changes notebooks/ changes nothing else."""
    inside = [path for path in changed if path.split("/")[0] == "notebooks"]
    outside = sorted(path for path in changed if path.split("/")[0] != "notebooks")
    if not inside or not outside:
        return []
    message = ("a pull request that changes notebooks/ may change nothing else, so that it "
               "cannot change the checks too; move these to their own pull request: "
               + ", ".join(outside))
    return [Problem("guard", "notebooks", message)]


def _no_duplicate_keys(pairs):
    for key, count in Counter(key for key, _ in pairs).items():
        if count > 1:
            raise ValueError(f"duplicate key {key!r}")
    return dict(pairs)


def _finite(text):  # a JSON number, or NaN or Infinity, which JSON does not have
    if math.isfinite(number := float(text)):
        return number
    raise ValueError(f"{text} is not a finite number")


def _check_format(data, where):
    def problem(message):
        return Problem("format", where, message)

    try:
        text = data.decode("utf-8")
        nb = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_finite,
                        parse_float=_finite)
    except UnicodeDecodeError as error:
        return [problem(f"not UTF-8 text: {error.reason} at byte {error.start}")]
    except json.JSONDecodeError as error:
        return [problem(f"not valid JSON: {error.msg} (line {error.lineno}, column {error.colno})")]
    except Exception as error:  # such as NaN, 1e400, a duplicate key or nesting too deep
        return [problem(f"not valid JSON: {error}")]
    if not isinstance(nb, dict):
        return [problem("not a notebook: the top level is not a JSON object")]
    if message := _check_data(nb):
        return [problem(message)]
    # The nbformat 4 schema requires nbformat: 4. A minor version newer than the schemas
    # nbformat knows would be checked against a relaxed schema, so it is refused.
    minor, known = nb.get("nbformat_minor"), nbformat.v4.nbformat_minor
    if type(minor) is not int or not 0 <= minor <= known:
        return [problem(f"nbformat_minor: {minor!r}; the known versions are 4.0 to 4.{known}")]
    # fastjsonschema stops at the first error, in time that grows with the size of the
    # notebook; jsonschema can take minutes and gigabytes on a 10 MB notebook.
    try:
        get_validator(version=4, version_minor=minor, name="fastjsonschema").validate(nb)
    except ValidationError as error:
        return [problem(f"not a valid nbformat 4.{minor} notebook: {error.message}")]
    except Exception as error:  # a backstop, such as RecursionError on tags nested deep
        return [problem(f"could not be checked against nbformat 4: {type(error).__name__}")]
    ids = Counter(cell["id"] for cell in nb["cells"]) if minor >= 5 else Counter()
    message = "cells: the cell id {!r} is used more than once"
    return [problem(message.format(cell_id)) for cell_id, n in sorted(ids.items()) if n > 1]


def load_notebook(data, where):
    """Parse and check the bytes of a notebook as notes-validate does: return (notebook,
    problems), where notebook is None if there is a problem."""
    problems = _check_format(data, where)
    return (None if problems else json.loads(data)), problems


def _check_notebook(path, where):
    if not _regular(path):
        return []
    try:
        size = path.stat().st_size
        data = b"" if size > MAX_NOTEBOOK_BYTES else path.read_bytes()
    except OSError as error:
        return [_unreadable(where, error)]
    if size > MAX_NOTEBOOK_BYTES:
        message = f"{size:,} bytes; the limit is {MAX_NOTEBOOK_BYTES:,} bytes (10 MB)"
        return [Problem("size", where, message)]
    return _check_format(data, where)


def _digest(path):
    """The SHA-256 of a notebook, or None for one that is not compared with the others.

    A file over the size limit is not read: it fails on its size. A file that cannot be
    read is reported by _check_notebook when its folder is checked.
    """
    if not _regular(path):
        return None
    try:
        if path.stat().st_size > MAX_NOTEBOOK_BYTES:
            return None
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()
    except OSError:
        return None


def _others(names, name, form):
    """The other folders in a sorted group, at most MAX_OTHERS of them, then how many more.

    A group of n folders gives n problems. Naming every other folder in each would take
    space that grows with n squared.
    """
    shown = [form.format(other) for other in names if other != name][:MAX_OTHERS]
    more = len(names) - 1 - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")


def _check_across(seen, only):
    """Slugs, ignoring case, and notebook hashes that two folders share."""
    owners, hashes, problems = defaultdict(set), defaultdict(set), []
    for name, slug, digest in seen:
        owners[name.casefold()].add(name)
        if isinstance(slug, str):
            owners[slug.casefold()].add(name)
        if digest:
            hashes[digest].add(name)
    for key, group in sorted(owners.items()):
        names = sorted(group) if len(group) > 1 else ()
        for name in names:
            if only in (None, name):
                others = _others(names, name, "notebooks/{}")
                message = f"the slug {key!r}, ignoring case, is also used by {others}"
                problems.append(Problem("unique", f"notebooks/{name}", message))
    for digest, group in sorted(hashes.items()):
        names = sorted(group) if len(group) > 1 else ()
        for name in names:
            if only in (None, name):
                others = _others(names, name, "notebooks/{}/notebook.ipynb")
                message = f"the same file (SHA-256 {digest[:12]}…) as {others}"
                problems.append(Problem("duplicate", f"notebooks/{name}/notebook.ipynb", message))
    return problems


# JSON Schema counts 42.0 as an integer. Here an integer is an int, so that 42.0 and 1e1,
# which YAML 1.2 reads as floats, fail.
_INTEGER = Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, v: type(v) is int)
Validator = extend(Draft202012Validator, type_checker=_INTEGER)


def load_rules(root):
    """The schema validator, with date formats checked, and the topic slugs."""
    schema = json.loads((root / SCHEMA).read_text(encoding="utf-8"))
    validator = Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    topics = load_meta((root / TOPICS).read_text(encoding="utf-8"))["topics"]
    return validator, {topic["slug"] for topic in topics}


def check(root, only=None, published=None, changed=None, same_repository=False):
    """Check the folders in root/notebooks, or only the folder named only.

    published, if given, holds the names of the folders on main. They must have published,
    updated and discussion, and other folders must not. One that is missing, and whose paths
    are in changed if that is given, has been deleted, which is a problem unless
    same_repository: the pull request comes from a branch of this repository. changed holds
    the paths a pull request changes.
    Return (problems, number of folders checked).
    """
    rules = load_rules(root)
    notebooks = root / "notebooks"
    guard = _check_changes(changed or ())
    if notebooks.is_symlink() or (notebooks.exists() and not notebooks.is_dir()):
        return guard + [Problem("folder", "notebooks", "not a folder (a file or a link)")], 0
    problems, seen, checked = guard, [], 0
    # The folders the pull request touches. One it does not touch can differ from main only
    # because main changed after the merge commit was made: a folder was added or taken down.
    touched = {path.split("/")[1] for path in changed or () if path.startswith("notebooks/")}
    for entry in sorted(notebooks.iterdir()) if notebooks.is_dir() else []:
        where = f"notebooks/{entry.name}"
        if entry.is_symlink() or not entry.is_dir():
            if only in (None, entry.name):
                message = "not a folder: notebooks/ holds only notebook folders"
                problems.append(Problem("folder", where, message))
            continue
        meta, meta_problems = _load_meta_file(entry / "meta.yml", f"{where}/meta.yml")
        slug = meta.get("slug") if isinstance(meta, dict) else None
        seen.append((entry.name, slug, _digest(entry / "notebook.ipynb")))
        if only not in (None, entry.name):
            continue
        checked += 1
        problems += _check_contents(entry, where) + meta_problems
        if _regular(entry / "meta.yml") and not meta_problems:
            problems += _check_meta(meta, entry.name, f"{where}/meta.yml", rules, published,
                                    changed is None or entry.name in touched)
        problems += _check_notebook(entry / "notebook.ipynb", f"{where}/notebook.ipynb")
    for name in sorted(published or ()) if not same_repository else ():
        if (only in (None, name) and not os.path.lexists(notebooks / name)
                and (changed is None or name in touched)):
            message = ("on main, and deleted or renamed here: only a pull request from a branch "
                       "of QuantEcon/notes, where only maintainers can push, may delete it")
            problems.append(Problem("removed", f"notebooks/{name}", message))
    return problems + _check_across(seen, only), checked


def _cap(problems):
    """Keep MAX_PROBLEMS problems for each file, then say how many more it has."""
    total, shown, kept = Counter(problem.path for problem in problems), Counter(), []
    for problem in problems:
        shown[problem.path] += 1
        if (count := shown[problem.path]) <= MAX_PROBLEMS:
            kept.append(problem)
        elif count == MAX_PROBLEMS + 1:
            more = total[problem.path] - MAX_PROBLEMS
            kept.append(Problem(problem.rule, problem.path, f"and {more} more problem(s)"))
    return kept


def _paths(parser, file):
    """The paths in file, separated by NUL characters or one per line."""
    try:
        text = os.fsdecode(Path(file).read_bytes())  # names as iterdir gives them
    except OSError as error:
        parser.error(f"{file}: {error}")
    entries = text.split("\0") if "\0" in text else [line.strip() for line in text.splitlines()]
    return [entry for entry in entries if entry]


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="notes-validate",
        description="Check notebook folders. Exit status: 0 no problems, 1 problems, 2 misuse.",
    )
    parser.add_argument("path", help="notebooks, to check every folder, or notebooks/<slug>")
    parser.add_argument("--published", metavar="FILE", help="a file of the folders on main, "
                        "such as notebooks/<slug>, one per line or as git ls-tree -z lists them; "
                        "they must have published, updated and discussion, other folders must "
                        "not, and none may be deleted")
    parser.add_argument("--changed", metavar="FILE", help="a file of the paths a pull request "
                        "changes, as git diff --name-only --no-renames -z lists them; it may "
                        "not change notebooks/ together with anything else")
    parser.add_argument("--same-repository", action="store_true", help="the pull request comes "
                        "from a branch of this repository, where only maintainers can push: it "
                        "may delete folders on main")
    args = parser.parse_args(argv)

    path = Path(os.path.abspath(args.path))
    if path.name == "notebooks" and (path.parent / SCHEMA).is_file():
        root, only = path.parent, None
    elif path.parent.name == "notebooks" and (path.parent.parent / SCHEMA).is_file():
        root, only = path.parent.parent, path.name
        if not path.exists() and not path.is_symlink():
            parser.error(f"{args.path}: no such folder")
    else:
        parser.error(f"{args.path}: not a notebooks folder beside {SCHEMA}, or a folder in one")
    published = changed = None
    if args.published:
        published = {entry.removeprefix("notebooks/") for entry in _paths(parser, args.published)}
    if args.changed:
        changed = _paths(parser, args.changed)

    problems, checked = check(root, only, published, changed, args.same_repository)
    for problem in _cap(problems):
        print(problem)
    if problems:
        print(f"{len(problems)} problem(s) found.")
    elif checked:
        print(f"{checked} notebook folder(s) checked: no problems.")
    else:
        print("No notebooks in notebooks/: nothing to check.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
