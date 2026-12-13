"""The sanitiser: each notebook in tests/hostile is neutralised or rejected, the clean
notebook is unchanged, sanitising is idempotent and the report lists every change.

Results are checked by scan, which is written apart from the sanitiser: it looks for
script vectors as a browser parses HTML, with Python's HTML parser.
"""

import html
import json
import random
import re
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import nbformat
import pytest

from notes_tools.sanitise import Rejected, main, sanitise, sanitise_file

TESTS = Path(__file__).resolve().parent
CLEAN = TESTS / "data" / "clean.ipynb"
# What each notebook in tests/hostile attacks. The last two are rejected; the rest are
# neutralised.
INDEX = {
    "base-href": "<base href> in markdown and in a text/html output",
    "bokeh": "a Bokeh output: JavaScript, BokehJS bundles and their HTML",
    "comment-trick": "an img with onerror after the comment endings --!> and <!-->, and in <?",
    "css-url": "CSS that loads a URL: a style attribute, <style>@import, <link>",
    "data-html-url": "data:text/html links, and an SVG data URL as an img src",
    "form": "a form, an input and a button with formaction",
    "iframe-srcdoc": "an iframe with srcdoc in an output, and an iframe in markdown",
    "image-not-base64": "a PNG output and a PNG attachment that are not base64 data",
    "javascript-link-html": "javascript: and vbscript: links in HTML",
    "javascript-link-markdown": "javascript: in a markdown link, image, definition and autolink",
    "javascript-output": "an application/javascript output, with nothing else",
    "markdown-output-html": "a text/markdown output carrying script and onerror",
    "meta-refresh": "<meta http-equiv=refresh> in markdown and in an output",
    "obfuscated-case": "<ScRiPt>, OnErRoR and JaVaScRiPt:",
    "obfuscated-entities": "javascript: spelled with character references, and &colon;",
    "obfuscated-whitespace": "a tab, newline or control in javascript:, and / or newlines in tags",
    "onerror-img": "<img onerror> in markdown and in an output",
    "onload-svg-body": "onload on svg and body in markdown, and on SVG in an output",
    "plotly": "a Plotly output, with its script in text/html",
    "raw-html": "a raw cell marked text/html, with script and onerror",
    "raw-rst": "a raw cell in reStructuredText with a raw html directive",
    "script-html-output": "<script> in a text/html output",
    "script-markdown": "<script> in a markdown cell",
    "split-tags": "tags split by other tags: <<script>script>, <scr<b>ipt>, <im<i>g",
    "svg-attachment": "an SVG cell attachment with onload",
    "svg-foreignobject": "SVG with foreignObject in an output and in markdown",
    "svg-script-output": "an image/svg+xml output with <script>",
    "unknown-mime": "unknown output types, one output with nothing else",
    "widget": "a widget view output and widget state in the notebook metadata",
    "nested-forever": "tags nested so that each pass uncovers another <script>",
    "not-a-notebook": "a file that is not a valid notebook",
}
REJECTED = {"nested-forever", "not-a-notebook"}
NEUTRALISED = sorted(INDEX.keys() - REJECTED)

ALLOWED = {"text/plain", "text/html", "text/markdown", "text/latex", "image/png", "image/jpeg",
           "image/gif"}
BAD_TAGS = set("""applet audio base body button embed foreignobject form frame frameset head
    html iframe image input link math meta noembed noframes noscript object option plaintext
    portal script select source style svg template textarea track use video xmp""".split())
BAD_ATTRIBUTES = {"action", "background", "formaction", "srcdoc", "style", "xmlns"}
URL_ATTRIBUTES = {"href", "src", "action", "formaction", "poster", "data", "xlink:href"}


def join(value):
    return value if isinstance(value, str) else "".join(value)


def unsafe_url(url):
    url = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", html.unescape(url))
    url = re.sub("[\t\n\r]", "", url).lstrip("".join(map(chr, range(33))))
    return (re.match(r"(javascript|vbscript|livescript|data):", url, re.I) is not None
            and re.match(r"data:image/(png|jpeg|gif)[;,]", url, re.I) is None)


class Tags(HTMLParser):
    """Collect the script vectors in the start tags of HTML."""

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.found = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in BAD_TAGS:
            self.found.append(f"<{tag}>")
        for name, value in attrs:  # an attribute with no value can do nothing
            if value and (re.fullmatch("on[a-z]+", name) or name in BAD_ATTRIBUTES):
                self.found.append(f"{name}=")
            if value and name in URL_ATTRIBUTES and unsafe_url(value):
                self.found.append(f"{name}={value}")

    handle_startendtag = handle_starttag


def scan_text(text):
    """Script vectors in text read as HTML (comments read as comments, and not) or markdown."""
    found = Tags(text).found + Tags(re.sub("<(?=[!?])", "&lt;", text)).found
    found += [f"<{name}" for name in re.findall(r"</?([A-Za-z][^\t\n\f\r />]*)", text)
              if name.lower() in BAD_TAGS]
    for target in re.findall(r"\][(:]\s*<?\s*([^ <>]*)", text):
        found += [f"link to {target}"] if unsafe_url(target) else []
    for target in re.findall(r"<([A-Za-z][A-Za-z0-9+.-]*:[^\s<>]*)>", text):
        found += [f"autolink to {target}"] if unsafe_url(target) else []
    return found


def scan(nb):
    """Script vectors left in a notebook, other than in code, streams and errors."""
    found = ["metadata.widgets"] if "widgets" in nb["metadata"] else []
    for cell in nb["cells"]:
        texts = [] if cell["cell_type"] == "code" else [join(cell["source"])]
        bundles = list(cell.get("attachments", {}).values())
        bundles += [output["data"] for output in cell.get("outputs", []) if "data" in output]
        for bundle in bundles:
            for mime, value in bundle.items():
                if mime not in ALLOWED:
                    found.append(mime)
                elif mime.startswith("image/"):
                    found += [] if re.fullmatch(r"[A-Za-z0-9+/=\s]*", join(value)) else [mime]
                else:
                    texts.append(join(value))
        found += [vector for text in texts for vector in scan_text(text)]
    return found


def unreported(before, after, changes):
    """Assert that only the parts the sanitiser may change differ, and return the
    differences that no change reports and the changes that report none."""
    found, metadata = set(), before["metadata"]
    if after["metadata"] != metadata:
        assert after["metadata"] == {key: metadata[key] for key in metadata if key != "widgets"}
        found.add((None, None, "metadata.widgets"))
    reported = {(change.cell, change.output, change.what) for change in changes}

    def same_except(old, new, keys):
        assert {key: old[key] for key in old.keys() - keys} == \
            {key: new[key] for key in new.keys() - keys}
        assert new.get("metadata", {}).items() <= old.get("metadata", {}).items()
        return {key for key in old.get("metadata", {}).keys() - new.get("metadata", {}).keys()}

    for index, (old, new) in enumerate(zip(before["cells"], after["cells"], strict=True)):
        gone = same_except(old, new, {"source", "attachments", "metadata", "outputs"})
        found |= {(index, None, f"metadata.{key}") for key in gone}
        found |= {(index, None, key) for key in ("source", "attachments")
                  if old.get(key) != new.get(key)}
        removed = {output for cell, output, what in reported if cell == index and what == "output"}
        outputs = list(enumerate(old.get("outputs", [])))
        for number, output in outputs:
            if number in removed:
                found |= {(index, number, mime) for mime in [*output["data"], "output"]}
        kept = [pair for pair in outputs if pair[0] not in removed]
        for (number, output), result in zip(kept, new.get("outputs", []), strict=True):
            same_except(output, result, {"data", "metadata"})
            data = result.get("data", {})
            found |= {(index, number, mime) for mime, value in output.get("data", {}).items()
                      if value != data.get(mime)}
    return found ^ reported


def load(name):
    return json.loads((TESTS / "hostile" / f"{name}.ipynb").read_text(encoding="utf-8"))


def notebook(text):
    """A notebook with text in each place where the sanitiser cleans text."""
    def cell(kind, **fields):
        return {"cell_type": kind, "id": kind + str(len(fields)), "metadata": {}, "source": text,
                **fields}

    data = dict.fromkeys(["text/html", "text/markdown", "text/latex"], text)
    return {"cells": [
        cell("markdown"), cell("raw"), {**cell("raw"), "metadata": {"format": "text/html"}},
        cell("code", execution_count=1, outputs=[
            {"output_type": "display_data", "metadata": {}, "data": data}]),
    ], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}


def test_the_index_lists_every_hostile_notebook():
    assert {path.stem for path in (TESTS / "hostile").glob("*.ipynb")} == set(INDEX)


@pytest.mark.parametrize("name", NEUTRALISED)
def test_hostile_notebook_is_neutralised(name):
    nb = load(name)
    assert scan(nb), "the scan finds no attack in the notebook"
    clean, changes = sanitise(nb)
    assert scan(clean) == []
    assert unreported(nb, clean, changes) == set()
    assert sanitise(clean) == (clean, [])  # idempotent


@pytest.mark.parametrize("name", sorted(REJECTED))
def test_hostile_notebook_is_rejected(name):
    clean, problems = sanitise_file(TESTS / "hostile" / f"{name}.ipynb")
    assert clean is None
    assert [problem.message.split(":")[0] for problem in problems] == ["rejected"]


def test_clean_notebook_is_unchanged(tmp_path, capsys):
    nb = json.loads(CLEAN.read_text(encoding="utf-8"))
    assert scan(nb) == []
    assert sanitise(nb) == (nb, [])
    # Written back, a notebook that nbformat (and so Jupyter) wrote is the same bytes.
    original, copy = tmp_path / "clean.ipynb", tmp_path / "copy.ipynb"
    nbformat.write(nbformat.reads(CLEAN.read_text(encoding="utf-8"), as_version=4), original)
    assert main([str(original), "--write", str(copy)]) == 0
    assert copy.read_bytes() == original.read_bytes()
    assert main([str(CLEAN)]) == 0
    assert capsys.readouterr().out.endswith("1 notebook(s) checked: nothing to change.\n")


@pytest.mark.parametrize(("text", "result"), [
    ("$x<y$, $0<\\beta<1$ and $f'(x)>0$", None),
    ("<b>bold</b>, H<sub>2</sub>O, <br> and <!-- a comment -->", None),
    ("[a](https://example.org) [b](#c) <https://example.org> <a@example.org>", None),
    ("`a < b` and\n\n```\nif a<b:\n```", None),
    # A "<" that might open a tag gets a space in code, which cannot be told from HTML.
    ("`cd notebooks/<slug>`", "`cd notebooks/< slug>`"),
    ("<td colspan=2>", '<td colspan="2">'),  # rewritten by nh3
    ("<img src=x onerror=alert(1)>", '<img src="x">'),
    ("[a](javascript:alert(1)) and <script>", "[a](#javascript:alert(1)) and "),
])
def test_markdown_is_changed_only_where_needed(text, result):
    nb = {"cells": [{"cell_type": "markdown", "id": "a", "metadata": {}, "source": text}],
          "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    assert sanitise(nb)[0]["cells"][0]["source"] == (text if result is None else result)


TOKENS = ["<", ">", "</", "<!--", "-->", "--!>", "<?", "<!", "script", "img", "a", "b", "td",
          "svg", "x$", " ", "\t", "\n", "=", '"', "'", "/", "on", "onerror=alert(1)",
          "src=x", "href=", "style=", "javascript:", "jav&#x61;script:", "&#9;", "&#x3c;",
          "](", "]:", "[x]", "`", "```", "$", "$$", "\\", "\\(", "\\begin{a}", "\\end{a}", ":",
          "@", "data:text/html,", "\\:", "-", "<script>", "<img src=x onerror=alert(1)>",
          "<svg onload=alert(1)>", "<a href=javascript:alert(1)>", "[a](javascript:alert(1))"]


def test_random_markup_is_neutralised():
    rng = random.Random(33)
    for _ in range(400):
        text = "".join(rng.choices(TOKENS, k=rng.randint(1, 30)))
        nb = notebook(text)
        try:
            clean, changes = sanitise(nb)
        except Rejected:
            continue
        assert scan(clean) == [], text
        assert unreported(nb, clean, changes) == set(), text
        assert sanitise(clean) == (clean, []), text


@pytest.mark.parametrize("pattern", ["<a ", '<a b="', "<!--", "`", "$", "<b>", "<x$ ",
                                     "<img src=x onerror=alert(1)>", "](", "](&#9;", "<<b>"])
def test_large_hostile_text_is_sanitised_in_time(pattern):
    nb = notebook(pattern * (300_000 // len(pattern)))
    start = time.perf_counter()
    try:
        sanitise(nb)
    except Rejected:
        pass
    assert time.perf_counter() - start < 15


@pytest.mark.parametrize("name", sorted(INDEX))
def test_check_mode_fails_on_each_hostile_notebook(name, capsys):
    assert main([str(TESTS / "hostile" / f"{name}.ipynb")]) == 1
    output = capsys.readouterr().out
    assert f"{name}.ipynb: " in output and "would be changed or are rejected" in output


def test_check_mode_on_folders(tmp_path, capsys):
    assert main([str(TESTS / "hostile")]) == 1
    assert capsys.readouterr().out.endswith(
        f"{len(INDEX)} of {len(INDEX)} notebook(s) would be changed or are rejected.\n")
    assert main([str(tmp_path)]) == 0
    assert "nothing to check" in capsys.readouterr().out
    with pytest.raises(SystemExit) as raised:
        main([str(tmp_path / "missing")])
    assert raised.value.code == 2


def test_write_mode(tmp_path, capsys):
    source, output = TESTS / "hostile" / "script-markdown.ipynb", tmp_path / "out.ipynb"
    assert main([str(source), "--write", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == sanitise(load("script-markdown"))[0]
    assert "Wrote" in capsys.readouterr().out
    for argv in ([str(source), "--write", str(output)],  # it exists
                 [str(source), str(CLEAN), "--write", str(tmp_path / "two.ipynb")],
                 [str(tmp_path), "--write", str(tmp_path / "folder.ipynb")]):
        with pytest.raises(SystemExit) as raised:
            main(argv)
        assert raised.value.code == 2
    rejected = tmp_path / "rejected.ipynb"
    assert main([str(TESTS / "hostile" / "nested-forever.ipynb"), "--write", str(rejected)]) == 1
    assert not rejected.exists()


def test_symlink_is_rejected(tmp_path):
    (tmp_path / "link.ipynb").symlink_to(CLEAN)
    clean, problems = sanitise_file(tmp_path / "link.ipynb")
    assert clean is None and "not a regular file" in str(problems[0])


def test_runs_as_a_module():
    result = subprocess.run(
        [sys.executable, "-m", "notes_tools.sanitise", str(TESTS / "hostile" / "form.ipynb")],
        capture_output=True, text=True, check=False)
    assert result.returncode == 1 and "<form>" in result.stdout
