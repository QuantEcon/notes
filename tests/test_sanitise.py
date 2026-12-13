"""The sanitiser: each notebook in tests/hostile is neutralised or rejected, the clean
notebook is unchanged, sanitising is idempotent and the report lists every change.

Results are checked by scan, which is written apart from the sanitiser: it looks for
script vectors as a browser parses HTML, with Python's HTML parser, and for the markdown
extensions and metadata through which Quarto 1.11 and mystmd 1.15 load or run anything.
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
# What each notebook in tests/hostile attacks. Those in REJECTED are rejected; the rest are
# neutralised.
INDEX = {
    "base-href": "<base href> in markdown and in a text/html output",
    "bokeh": "a Bokeh output: JavaScript, BokehJS bundles and their HTML",
    "comment-trick": "an img with onerror after the comment endings --!> and <!-->, and in <?",
    "css-url": "CSS that loads a URL: a style attribute, <style>@import, <link>",
    "data-html-url": "data:text/html links, and an SVG data URL as an img src",
    "form": "a form, an input and a button with formaction",
    "iframe-srcdoc": "an iframe with srcdoc in an output, and an iframe in markdown",
    "image-not-base64": "PNG outputs and a PNG attachment that are not base64 data",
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
    "pandoc-attributes": "Pandoc {onclick=...} on an image, span, code, heading, div, fence, link",
    "front-matter": "Quarto front matter in a raw cell and in a quote: includes, execution",
    "shortcodes": "Quarto {{< include >}} and {{% %}} in markdown, a stream and text/plain",
    "link-whitespace": "Unicode spaces before javascript:, lenient <javascript: links, a bare one",
    "tex-href": "\\href and \\url in maths, in markdown and in text/latex and text/markdown",
    "myst-syntax": "MyST anywidget, iframe, card :link:, include, and button and eval roles",
    "json-output": "JSON outputs whose values are a list and an integer",
    "fence-break": "a line of ``` that ends Quarto's fence in a stream, text/plain, HTML, an error",
    "quarto-metadata": "metadata Quarto or mystmd read, a stream name, an attachment path",
    "nested-forever": "tags nested so that each pass uncovers another <script>",
    "not-a-notebook": "a file that is not a valid notebook",
    "cell-option": "a Quarto #| output: asis option, which makes a stream raw HTML",
    "shortcode-in-code": "a Quarto shortcode in code, which Quarto expands",
    "language-name": "a kernel language that Quarto writes into code fences",
}
REJECTED = {"nested-forever", "not-a-notebook", "cell-option", "shortcode-in-code",
            "language-name"}
NEUTRALISED = sorted(INDEX.keys() - REJECTED)

ALLOWED = {"text/plain", "text/html", "text/markdown", "text/latex", "image/png", "image/jpeg",
           "image/gif"}
BAD_TAGS = set("""applet audio base body button embed foreignobject form frame frameset head
    html iframe image input link math meta noembed noframes noscript object option plaintext
    portal script select source style svg template textarea track use video xmp""".split())
BAD_ATTRIBUTES = {"action", "background", "formaction", "srcdoc", "style", "xmlns"}
URL_ATTRIBUTES = {"href", "src", "action", "formaction", "poster", "data", "xlink:href"}
CELL_KEYS = {"collapsed", "scrolled", "jupyter", "tags", "editable", "deletable", "slideshow",
             "execution", "ExecuteTime", "raw_mimetype", "format"}  # Quarto ignores them
MARKS = r"^(?:[ \t>]|[-*+][ \t]|\d+[.)][ \t])*"  # quote and list marks before a block
EXTENSIONS = re.compile(rf"""
    {MARKS}(?:`{{3,}}|~{{3,}}).*\{{     # a fence with attributes, a raw format or a directive
  | {MARKS}:::                       # a fenced div or MyST colon fence
  | (?<!\\)\{{[^}}]+\}}`               # a MyST role
  | (?<!\\)(?:\\\\)*\\(?:href|url|style|class|cssId|data|bbox|require|mmlToken)(?![A-Za-z])
  | (?<![A-Za-z0-9])(?i:(?:java|vb|live)script):  # a bare URL, which Pandoc may link
""", re.M | re.X)
ATTRIBUTES = re.compile(r"\{\s*(?:[#.][^\W\d_]|=[\w-]|-[\s}]|[^\W\d_][\w:.-]*\s*=)")
SHORTCODE = re.compile(r"\{\{[<%]")
SPACES = "".join(char for char in map(chr, range(0x3001)) if char.isspace() or char <= " ")


def join(value):
    return value if isinstance(value, str) else "".join(value)


def unsafe_url(url):
    url = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", html.unescape(url))
    url = re.sub("[\t\n\r]", "", url).lstrip(SPACES)  # as browsers, and Pandoc for Unicode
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
    for target in re.findall(r"<([A-Za-z][A-Za-z0-9+.-]+:[^ \t\n\r][^ \t\n\r<>]*)", text):
        found += [f"autolink to {target}"] if unsafe_url(target) else []  # Pandoc needs no ">"
    return found


def scan_markdown(text):
    """Markdown extensions in text that Quarto or mystmd read, which can load or run anything."""
    found = [match.group() for match in EXTENSIONS.finditer(text)] + SHORTCODE.findall(text)
    for match in ATTRIBUTES.finditer(text):  # after whitespace, "]", ")", "`" or a "\\" pair
        before = text[:match.start()]
        slashes = len(before) - len(before.rstrip("\\"))
        if slashes % 2 == 0 and (slashes or before[-1:] in ("", "]", ")", "`")
                                 or before[-1].isspace()):
            found.append(match.group())
    lines = [line.strip(" \t\r>") for line in text.split("\n")]
    found += [f"front matter on line {number}" for number, line in enumerate(lines[:-1])
              if line == "---" and not (number and lines[number - 1]) and lines[number + 1]]
    return found


def strings(value):
    """Every string in a JSON value, keys included."""
    if isinstance(value, dict):
        yield from (text for pair in value.items() for item in pair for text in strings(item))
    elif isinstance(value, list):
        yield from (text for item in value for text in strings(item))
    elif isinstance(value, str):
        yield value


def scan_metadata(metadata, keys):
    """Keys that Quarto or mystmd read, and strings they could break out of as attributes."""
    found = [f"metadata.{key}" for key in metadata.keys() - keys]
    return found + [text for text in strings(metadata) if re.search(r"[\\'\"{}<>\0-\x1f]", text)]


def scan(nb):
    """Script vectors left in a notebook: in HTML and markdown as browsers, Quarto and mystmd
    read them, and in what Quarto reads from code, outputs, metadata and attachment names."""
    found = scan_metadata(nb["metadata"], {"kernelspec", "language_info"})
    names = [nb["metadata"].get(key, {}).get(name) for key, name in [
        ("kernelspec", "name"), ("kernelspec", "language"), ("language_info", "name")]]
    found += [name for name in names if name and re.search(r"[^\w+#.-]", name)]
    for cell in nb["cells"]:
        found += scan_metadata(cell["metadata"], CELL_KEYS)
        source, html_texts, texts, plain, fenced = join(cell["source"]), [], [], [], []
        if cell["cell_type"] == "code":
            found += re.findall(r"^[ \t]*(?:#|//|--|%%?|!|\*|/\*?|\(\*|;)[ \t]*\|.*", source, re.M)
            found += SHORTCODE.findall(source)  # Quarto fences code safely
        elif cell["metadata"].get("raw_mimetype") == "text/html":
            html_texts.append(source)
        else:
            texts.append(source)
        for name, bundle in cell.get("attachments", {}).items():
            if "/" in name or "\\" in name or name.startswith(".") or re.search(r"[^\w .-]", name) \
                    or not name.lower().endswith((".png", ".jpg", ".jpeg", ".gif")):
                found.append(f"attachment {name}")
            found += [mime for mime in bundle if not mime.startswith("image/")]
        for output in cell.get("outputs", []):
            if output["output_type"] == "stream":
                plain.append(join(output["text"]))
                found += [] if output["name"] in ("stdout", "stderr") else [output["name"]]
            elif output["output_type"] == "error":  # as Quarto writes it in a ``` fence
                fenced.append(f"{output['ename']}: {output['evalue']}\n" +
                              "\n".join(output["traceback"]))  # shortcodes are not expanded
            for mime, value in output.get("metadata", {}).items():
                if "/" in mime and not (isinstance(value, dict) and all(
                        type(item) in (int, float, bool) for item in value.values())):
                    found.append(f"output metadata {mime}")
            found += [text for text in strings(output.get("metadata", {}))
                      if re.search(r"[\\'\"{}<>\0-\x1f]", text)]
        bundles = list(cell.get("attachments", {}).values())
        bundles += [output["data"] for output in cell.get("outputs", []) if "data" in output]
        for bundle in bundles:
            for mime, value in bundle.items():
                if mime not in ALLOWED:
                    found.append(mime)
                elif mime.startswith("image/"):
                    found += [] if re.fullmatch(r"[A-Za-z0-9+/=\s]*", join(value)) else [mime]
                else:
                    {"text/html": html_texts, "text/plain": plain}.get(mime, texts).append(
                        join(value))
        found += [vector for text in html_texts + texts for vector in scan_text(text)]
        found += [vector for text in texts for vector in scan_markdown(text)]
        found += [code for text in plain for code in SHORTCODE.findall(text)]
        found += [code for text in html_texts for code in re.findall(r"\{\{<", text)]
        fenced += [join(output["data"]["text/latex"]) for output in cell.get("outputs", [])
                   if "text/latex" in output.get("data", {})]
        fenced += [source] if cell["cell_type"] == "raw" else []
        found += [end for text in plain + html_texts + fenced  # in a fence, Quarto's or not
                  for end in re.findall(r"(?:^|\r)[ \t]*`{3}", text, re.M)]
    return found


def unreported(before, after, changes):
    """Assert that only the parts the sanitiser may change differ, and return the
    differences that no change reports and the changes that report none."""
    metadata = before["metadata"]
    gone = metadata.keys() - after["metadata"].keys()
    assert after["metadata"] == {key: metadata[key] for key in metadata.keys() - gone}
    found = {(None, None, f"metadata.{key}") for key in gone}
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
                found |= {(index, number, mime) for mime in [*output.get("data", {}), "output"]}
        kept = [pair for pair in outputs if pair[0] not in removed]
        for (number, output), result in zip(kept, new.get("outputs", []), strict=True):
            fields = {"text", "ename", "evalue", "traceback"}
            gone = same_except(output, result, {"data", "metadata", *fields})
            found |= {(index, number, f"metadata.{key}") for key in gone}
            found |= {(index, number, "text" if key == "text" else "error") for key in fields
                      if output.get(key) != result.get(key)}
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

    data = dict.fromkeys(["text/html", "text/markdown", "text/latex", "text/plain"], text)
    return {"cells": [
        cell("markdown"), cell("raw"), {**cell("raw"), "metadata": {"format": "text/html"}},
        {**cell("raw"), "metadata": {"raw_mimetype": "text/html"}},
        cell("code", execution_count=1, source="x", outputs=[
            {"output_type": "display_data", "metadata": {}, "data": data},
            {"output_type": "stream", "name": "stdout", "text": text},
            {"output_type": "error", "ename": text, "evalue": text, "traceback": [text]}]),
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
    ("[a](javascript:alert(1)) and <script>", "[a](#javascript\\:alert(1)) and "),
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
          "<svg onload=alert(1)>", "<a href=javascript:alert(1)>", "[a](javascript:alert(1))",
          "{", "}", "{#a}", "{.b}", "{onclick=alert(1)}", "{=html}", "{{<", "{{%", "---", ":::",
          "```{", "{x}`", "\\href", "\u00a0", "<javascript:alert(1)//", "#| ", "-", ">"]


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


@pytest.mark.parametrize("pattern", ["{", "{a=", "<a ", '<a b="', "<!--", "`", "$", "<b>", "<x$ ",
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
