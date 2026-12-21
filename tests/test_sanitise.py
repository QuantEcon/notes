"""The sanitiser: each notebook in tests/hostile is neutralised or rejected, the clean
notebook is unchanged, sanitising is idempotent and the report lists every change.

Results are checked by scan, which is written apart from the sanitiser and shares none of
its rules: it parses HTML with Python's HTML parser and looks for script vectors, CSS that
loads anything, control characters, fields not stored as nbformat writes them, links to
attachments that the cell does not have (nbconvert stops at those), and, in markdown,
attribute values with line breaks (a CommonMark HTML block can end at one).

tests/hostile/render holds notebooks that only a renderer's own syntax makes dangerous
(Pandoc attributes, Quarto shortcodes and code fences, MyST roles, MathJax \\href). The
ingestion sanitiser does not escape that syntax, so these tests only check that they are
valid notebooks; the render-time sanitiser's tests judge them.
"""

import html
import json
import random
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from html.parser import HTMLParser
from pathlib import Path

import nbformat
import pytest

import notes_tools
from notes_tools.sanitise import (LONGEST, TOO_COMPLEX, Rejected, dumps, main, sanitise, sanitise_bounded,
                                  sanitise_file)
from notes_tools.validate import Problem, load_notebook

TESTS = Path(__file__).resolve().parent
CLEAN = TESTS / "data" / "clean.ipynb"
RENDER = "render-time (S2): "
# What each notebook in tests/hostile attacks. Those in REJECTED are rejected, those in
# render/ are left to the render-time sanitiser, and the rest are neutralised.
INDEX = {
    "base-href": "<base href> in markdown and in a text/html output",
    "bokeh": "a Bokeh output: JavaScript, BokehJS bundles and their HTML",
    "comment-trick": "an img with onerror after the comment endings --!> and <!-->, and in <?",
    "controls-in-output": "control characters and ANSI escapes other than colours in outputs",
    "css-url": "CSS that loads a URL: style attributes and elements, @import, <link>",
    "data-html-url": "data:text/html links, and an SVG data URL as an img src",
    "empty-attachment": "a cell attachment with no data",
    "form": "a form, an input and a button with formaction",
    "html-block-split": "attribute values with line breaks, which end CommonMark HTML blocks",
    "iframe-srcdoc": "an iframe with srcdoc in an output, and an iframe in markdown",
    "image-not-base64": "PNG outputs and a PNG attachment that are not base64 data",
    "javascript-link-html": "javascript: and vbscript: links in HTML",
    "javascript-link-markdown": "javascript: in a markdown link, image, definition and autolink",
    "javascript-output": "an application/javascript output, with nothing else",
    "json-output": "JSON outputs whose values are a list and an integer",
    "link-whitespace": "Unicode spaces before javascript:, and lenient <javascript: links",
    "markdown-output-html": "a text/markdown output carrying script and onerror",
    "meta-refresh": "<meta http-equiv=refresh> in markdown and in an output",
    "obfuscated-case": "<ScRiPt>, OnErRoR and JaVaScRiPt:",
    "obfuscated-entities": "javascript: spelled with character references, and &colon;",
    "obfuscated-whitespace": "a tab, newline or control in javascript:, and / or newlines in tags",
    "onerror-img": "<img onerror> in markdown and in an output",
    "onload-svg-body": "onload on svg and body in markdown, and on SVG in an output",
    "padded-link": "javascript: links after more than 100 characters of character references",
    "plotly": "a Plotly output, with its script in text/html",
    "raw-html": "a raw cell marked text/html, with script and onerror",
    "raw-rst": "a raw cell in reStructuredText with a raw html directive",
    "script-html-output": "<script> in a text/html output",
    "script-markdown": "<script> in a markdown cell",
    "split-tags": "tags split by other tags: <<script>script>, <scr<b>ipt>, <im<i>g",
    "string-sources": "sources and outputs as strings and as lists not split at newlines",
    "style-element": "a <style> that hides or covers the page, with no URL, in HTML",
    "svg-attachment": "an SVG cell attachment with onload, linked from markdown and HTML",
    "svg-foreignobject": "SVG with foreignObject in an output and in markdown",
    "svg-script-output": "an image/svg+xml output with <script>",
    "unknown-mime": "unknown output types, one output with nothing else",
    "widget": "a widget view output and widget state in the notebook metadata",
    "cell-option": "a Quarto #| output: asis option, which makes a stream raw HTML",
    "front-matter": "front matter in a raw cell and in a quote: includes, execution",
    "front-matter-raw-html": "front matter loading a MathJax URL, in a raw text/html cell",
    "nested-forever": "tags nested so that each pass uncovers another <script>",
    "not-a-notebook": "a file that is not a valid notebook",
    "shortcode-in-code": "a Quarto shortcode in code, which Quarto expands",
    "render/bare-url": RENDER + "a bare javascript: URL, which a renderer may make a link",
    "render/entity-shortcodes": RENDER + "Quarto shortcodes spelled with character references",
    "render/fence-ansi": RENDER + "ANSI colours before a ``` line, which Quarto's fence keeps",
    "render/ipython-input": RENDER + "``` made by Quarto's stream merging and <ipython-input>",
    "render/mathjax-href": RENDER + "MathJax \\( \\href \\) from escaped or entity backslashes",
    "render/plain-table": RENDER + "HTML in text/plain, which Quarto passes on as a table",
    "render/fence-break": RENDER + "a line of ``` ending Quarto's fence in outputs",
    "render/language-name": RENDER + "a kernel language that Quarto writes into code fences",
    "render/myst-syntax": RENDER + "MyST anywidget, iframe, card :link:, include and roles",
    "render/pandoc-attributes": RENDER + "Pandoc {onclick=...} on images, spans, code, divs",
    "render/quarto-metadata": RENDER + "metadata Quarto reads: output: asis, image sizes, names",
    "render/shortcodes": RENDER + "Quarto {{< include >}} in markdown, a stream and text/plain",
    "render/tex-href": RENDER + "\\href and \\url in maths, markdown, text/latex and text/markdown",
}
REJECTED = {"cell-option", "front-matter", "front-matter-raw-html", "nested-forever",
            "not-a-notebook", "shortcode-in-code"}
NEUTRALISED = sorted(name for name in INDEX.keys() - REJECTED if "/" not in name)

ALLOWED = {"text/plain", "text/html", "text/markdown", "text/latex", "image/png", "image/jpeg",
           "image/gif"}
BAD_TAGS = set("""applet audio base body button embed foreignobject form frame frameset head
    html iframe image input link math meta noembed noframes noscript object option plaintext
    portal script select source style svg template textarea track use video xmp""".split())
BAD_ATTRIBUTES = {"action", "background", "formaction", "srcdoc", "xmlns"}
URL_ATTRIBUTES = {"href", "src", "action", "formaction", "poster", "data", "xlink:href"}
SPACES = "".join(char for char in map(chr, range(0x3001)) if char.isspace() or char <= " ")


def join(value):
    return value if isinstance(value, str) else "".join(value)


def unsafe_url(url):
    url = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", html.unescape(url))
    url = re.sub("[\t\n\r]", "", url).lstrip(SPACES)  # as browsers, and Pandoc for Unicode
    return (re.match(r"(javascript|vbscript|livescript|data):", url, re.I) is not None
            and re.match(r"data:image/(png|jpeg|gif)[;,]", url, re.I) is None)


def unsafe_css(css):
    """Whether CSS, its escapes decoded and comments removed, can load or run anything."""
    css = re.sub(r"\\([0-9a-fA-F]{1,6})\s?",
                 lambda found: chr(min(int(found[1], 16), 0x10FFFF)), css)
    css = re.sub(r"/\*.*?\*/", "", re.sub(r"\\(.)", r"\1", css, flags=re.S), flags=re.S)
    return re.search(r"url\(|image(-set)?\(|src\(|@import|expression|javascript:|behavior|binding",
                     css.lower()) is not None


class Tags(HTMLParser):
    """Collect the script vectors in the start tags of HTML, <style> elements (their CSS
    applies to the whole page) and style attributes with CSS that loads anything."""

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.found, self.attributes = [], []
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
            if value and name == "style" and unsafe_css(value):
                self.found.append(f"style={value}")
        self.attributes += attrs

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


def dangling(text, names):
    """Link targets and img src in text, read as markdown or HTML, naming an attachment that
    is not in names."""
    targets = re.findall(r"\][(:]\s*<?([^\s<>]*)", text)
    targets += [value for name, value in Tags(text).attributes if name == "src" and value]
    targets = [re.sub("[\t\n\r\\\\]", "", html.unescape(url)).lstrip(SPACES) for url in targets]
    return [f"link to {url}" for url in targets if url[:11].lower() == "attachment:"
            and url[11:].split(")")[0] not in names]


def split_values(text):
    """Attribute values in text with line breaks: a CommonMark HTML block can end at one."""
    return [f"{name}= split by a line break" for name, value in Tags(text).attributes
            if value and re.search("[\r\n]", value)]


def controls(text):
    """Control characters in text other than tab, newlines and ANSI colours."""
    return [f"control {char!r}" for char in re.sub(r"\x1b\[[\d;]*m", "", text)
            if unicodedata.category(char) == "Cc" and char not in "\t\n\r"]


def not_lines(value):
    """value, a cell source or text output, if it is not stored as nbformat writes it."""
    return [] if isinstance(value, list) and value == join(value).splitlines(True) else [value]


def scan(nb):
    """What a sanitised notebook must not have: script vectors in HTML and markdown, unsafe
    CSS, widget state, outputs that are not static, controls and unsplit text."""
    found = ["metadata.widgets"] if "widgets" in nb["metadata"] else []
    for cell in nb["cells"]:
        names = set(cell.get("attachments", {}))
        if cell["cell_type"] != "code" and cell["metadata"].get("raw_mimetype") != "text/html":
            found += split_values(join(cell["source"]))
        texts = [] if cell["cell_type"] == "code" else [(join(cell["source"]), names)]
        found += not_lines(cell["source"])
        for name, bundle in cell.get("attachments", {}).items():
            found += [f"attachment {name}" for mime in bundle or [""]
                      if not mime.startswith("image/") or mime == "image/svg+xml"]
        for output in cell.get("outputs", []):
            if output["output_type"] == "stream":
                found += controls(join(output["text"])) + not_lines(output["text"])
            elif output["output_type"] == "error":
                found += controls(output["ename"] + output["evalue"] + "".join(output["traceback"]))
        bundles = list(cell.get("attachments", {}).values())
        bundles += [output["data"] for output in cell.get("outputs", []) if "data" in output]
        for bundle in bundles:
            for mime, value in bundle.items():
                if mime not in ALLOWED:
                    found.append(mime)
                elif mime.startswith("image/"):
                    found += [] if re.fullmatch(r"[A-Za-z0-9+/=\s]*", join(value)) else [mime]
                else:
                    found += controls(join(value)) + not_lines(value)
                    texts += [] if mime == "text/plain" else [(join(value), set())]
                    found += split_values(join(value)) if mime == "text/markdown" else []
        found += [vector for text, names in texts for vector in scan_text(text) + dangling(
            text, names)]
    return found


def unreported(before, after, changes):
    """Assert that only the parts the sanitiser may change differ, and return the
    differences that no change reports and the changes that report none."""
    reported = {(change.cell, change.output, change.what) for change in changes}
    found = set()
    if before["metadata"] != after["metadata"]:
        assert after["metadata"] == {k: v for k, v in before["metadata"].items() if k != "widgets"}
        found.add((None, None, "metadata.widgets"))

    def same_except(old, new, keys):
        assert {key: old[key] for key in old.keys() - keys} == \
            {key: new[key] for key in new.keys() - keys}

    for index, (old, new) in enumerate(zip(before["cells"], after["cells"], strict=True)):
        same_except(old, new, {"source", "attachments", "outputs"})
        found |= {(index, None, key) for key in ("source", "attachments")
                  if old.get(key) != new.get(key)}
        removed = {output for cell, output, what in reported if cell == index and what == "output"}
        outputs = list(enumerate(old.get("outputs", [])))
        for number, output in outputs:
            if number in removed:
                found |= {(index, number, mime) for mime in [*output.get("data", {}), "output"]}
        kept = [pair for pair in outputs if pair[0] not in removed]
        for (number, output), result in zip(kept, new.get("outputs", []), strict=True):
            same_except(output, result, {"data", "metadata", "text", "ename", "evalue",
                                         "traceback"})
            data = result.get("data", {})
            gone = output.get("data", {}).keys() - data.keys()  # their metadata goes too
            assert result.get("metadata", {}) == {key: value for key, value in output.get(
                "metadata", {}).items() if key not in gone}
            found |= {(index, number, "text" if key == "text" else "error")
                      for key in ("text", "ename", "evalue", "traceback")
                      if output.get(key) != result.get(key)}
            found |= {(index, number, mime) for mime, value in output.get("data", {}).items()
                      if value != data.get(mime)}
    return found ^ reported


def load(name):
    return json.loads((TESTS / "hostile" / f"{name}.ipynb").read_text(encoding="utf-8"))


def notebook(text, html=True):
    """A notebook with text in each place where the sanitiser cleans text, or each but HTML."""
    def cell(kind, **fields):
        return {"cell_type": kind, "id": kind + str(len(fields)), "metadata": {}, "source": text,
                **fields}

    data = dict.fromkeys(["text/html"] * html + ["text/markdown", "text/latex", "text/plain"], text)
    return {"cells": [
        cell("markdown", attachments={"a.png": {"image/png": "iVBORw0KGgo="}}),
        cell("raw"), *[{**cell("raw"), "metadata": {"raw_mimetype": "text/html"}}] * html,
        cell("code", execution_count=1, source="x", outputs=[
            {"output_type": "display_data", "metadata": {}, "data": data},
            {"output_type": "stream", "name": "stdout", "text": text},
            {"output_type": "error", "ename": text, "evalue": text, "traceback": [text]}]),
    ], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}


def test_the_index_lists_every_hostile_notebook():
    names = {path.relative_to(TESTS / "hostile").with_suffix("").as_posix()
             for path in (TESTS / "hostile").rglob("*.ipynb")}
    assert names == set(INDEX)
    assert all(INDEX[name].startswith(RENDER) == name.startswith("render/") for name in INDEX)


@pytest.mark.parametrize("name", NEUTRALISED)
def test_hostile_notebook_is_neutralised(name):
    nb = load(name)
    assert scan(nb), "the scan finds no attack in the notebook"
    clean, changes = sanitise(nb)
    assert scan(clean) == []
    assert unreported(nb, clean, changes) == set()
    assert sanitise(clean) == (clean, [])  # idempotent
    assert main([str(TESTS / "hostile" / f"{name}.ipynb")]) == 1  # the check fails


def test_neutralised_notebooks_render_safely_with_nbconvert():
    """Rendered by nbconvert and read by html5lib as a browser reads it, the cells of each
    neutralised notebook have no script vector. Both are in the test dependency group."""
    from html5lib import parse
    from nbconvert import HTMLExporter

    exporter = HTMLExporter()
    found = []
    for name in NEUTRALISED:
        nb = nbformat.reads(dumps(sanitise(load(name))[0]), as_version=4)
        page, _ = exporter.from_notebook_node(nb)
        for element in parse(page, namespaceHTMLElements=False).find(".//main").iter():
            tag = element.tag.rsplit("}", 1)[-1].lower() if isinstance(element.tag, str) else ""
            found += [f"{name}: <{tag}>"] if tag in BAD_TAGS else []
            found += [f"{name}: {tag} {key}={value}" for key, value in element.attrib.items()
                      if re.fullmatch("on[a-z]+", key) or key in BAD_ATTRIBUTES
                      or key in URL_ATTRIBUTES and unsafe_url(value)
                      or key == "style" and unsafe_css(value)]
    assert found == []


@pytest.mark.parametrize("name", sorted(REJECTED))
def test_hostile_notebook_is_rejected(name):
    clean, problems = sanitise_file(TESTS / "hostile" / f"{name}.ipynb")
    assert clean is None
    assert [problem.message.split(":")[0] for problem in problems] == ["rejected"]
    assert main([str(TESTS / "hostile" / f"{name}.ipynb")]) == 1


@pytest.mark.parametrize("name", sorted(name for name in INDEX if "/" in name))
def test_render_time_notebook_is_a_valid_notebook(name):
    assert load_notebook((TESTS / "hostile" / f"{name}.ipynb").read_bytes(), name)[1] == []


def test_clean_notebook_is_unchanged(tmp_path, capsys):
    nb = json.loads(CLEAN.read_text(encoding="utf-8"))
    assert scan(nb) == []
    assert sanitise(nb) == (nb, [])
    # Written by nbformat, as Jupyter writes it, and written back, it is the same bytes.
    original, copy = tmp_path / "clean.ipynb", tmp_path / "copy.ipynb"
    nbformat.write(nbformat.reads(CLEAN.read_text(encoding="utf-8"), as_version=4), original)
    assert json.loads(original.read_text(encoding="utf-8")) == nb  # stored as nbformat writes it
    assert main([str(original), "--write", str(copy)]) == 0
    assert copy.read_bytes() == original.read_bytes()
    assert main([str(CLEAN)]) == 0
    assert capsys.readouterr().out.endswith("1 notebook(s) checked: nothing to change.\n")


STYLE = "<style scoped>\n    .dataframe thead th {\n        text-align: right;\n    }\n</style>"
PANDAS = f"""<div>
{STYLE}
<table border="1" class="dataframe">
  <tbody>
    <tr style="text-align: right;">
      <th>1</th>
    </tr>
  </tbody>
</table>
</div>"""


def test_style_element_is_removed_and_table_style_kept():
    """A <style> element goes with its CSS, even CSS that loads nothing, from an HTML output
    and a raw HTML cell. The style attribute that pandas writes on a table element stays."""
    output = {"output_type": "execute_result", "execution_count": 1, "metadata": {},
              "data": {"text/html": PANDAS.splitlines(True)}}
    nb = {"cells": [
        {"cell_type": "raw", "id": "a", "metadata": {"raw_mimetype": "text/html"},
         "source": PANDAS.splitlines(True)},
        {"cell_type": "code", "id": "b", "execution_count": 1, "metadata": {}, "source": ["df"],
         "outputs": [output]},
    ], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    clean, changes = sanitise(nb)
    expected = PANDAS.replace(STYLE, "")
    assert join(clean["cells"][0]["source"]) == expected
    assert join(clean["cells"][1]["outputs"][0]["data"]["text/html"]) == expected
    assert [str(change) for change in changes] == [
        "cell 0, source: sanitised: removed or neutralised <style>",
        "cell 1, output 0, text/html: sanitised: removed or neutralised <style>"]
    assert scan(nb) and scan(clean) == []


@pytest.mark.parametrize(("text", "result"), [
    ("$x<y$, $0<\\beta<1$ and $f'(x)>0$", None),
    ("<b>bold</b>, H<sub>2</sub>O, <br> and <!-- a comment -->", None),
    ("[a](https://example.org) [b](#c) <https://example.org> <a@example.org>", None),
    ("`a < b`, `{1, 2, 3}`, `x::Vector{Float64}` and\n\n```\nif a<b:\n```", None),
    ("Heading\n---\nProse.\n\nA rule:\n\n---\n\nmore", None),
    # A "<" that might open a tag gets a space in code: in an HTML block it is not code.
    ("`cd notebooks/<slug>`", "`cd notebooks/< slug>`"),
    ("<td colspan=2>", '<td colspan="2">'),  # rewritten by nh3
    ("<https://example.org/watch?v=a> and <https://example.org/onclick=alert(1)>",
     "<https://example.org/watch?v=a> and "),  # "/onclick=" would be an attribute
    ("<img src=x onerror=alert(1)>", '<img src="x">'),
    ("[a](javascript:alert(1)) and <script>", "[a](#javascript:alert(1)) and "),
    # A long relative file name is not a scheme cut short.
    (f"[data]({'a' * 100}.csv) [b]({'a' * 99}.csv) [c](<{'a-b.' * 60}csv>)\n\n"
     f"[r]: {'a' * 300}.csv", None),
    # Plain links to attachments that the cell keeps stay; other attachment links do not.
    ('![a](attachment:a.png "t") <img src="attachment:a.png">\n\n[r]: attachment:a.png', None),
    ("![b](<attachment:my file.png>) ![c](attachment:a.png'x') <img src=attachment:b.png>",
     "![b](<#attachment:my file.png>) ![c](#attachment:a.png'x') <img src=\"#attachment:b.png\">"),
])
def test_markdown_is_changed_only_where_needed(text, result):
    attachments = dict.fromkeys(["a.png", "my file.png"], {"image/png": "iVBORw0KGgo="})
    nb = {"cells": [{"cell_type": "markdown", "id": "a", "metadata": {}, "source": [text],
                     "attachments": attachments}],
          "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    assert "".join(sanitise(nb)[0]["cells"][0]["source"]) == (text if result is None else result)


YAML = "html-math-method:\n  url: https://example.org/x.js\n"


@pytest.mark.parametrize(("text", "rejected"), [
    (f"---\n{YAML}---\n", True),
    (f"# Title\n\nSome text\n---\n{YAML}---\n", True),  # under a setext heading
    (f"\ufeff---\n{YAML}...\n", True),
    (f"<!-- a -->---\n<!-- b -->{YAML}", True),  # no closing line: it can be in another cell
    (f"> ---\n> {YAML}> ---\n", True),
    (f"---\n# a YAML comment\n\n{YAML}", True),
    ("---\n{url: x}\n---", True),
    ("Heading\n---\n\nText\n\n---\n\nText\n---\n", False),
    ("Heading\n---\nThe worker accepts.\n\nMore\n---\n", False),
    ("Heading\n---\n- a list: not a mapping\n", False),
    (f"----\n{YAML}", False),
])
def test_front_matter_is_rejected(text, rejected):
    for cell in notebook(text)["cells"]:  # markdown, raw, raw HTML and text/markdown
        nb = {"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
        if rejected:
            with pytest.raises(Rejected, match="front matter"):
                sanitise(nb)
        else:
            sanitise(nb)


@pytest.mark.parametrize("text", [
    f"An example:\n\n```yaml\n---\n{YAML}---\n```\n\nMore",
    f"~~~ {{.yaml}}\n---\n{YAML}...\n~~~",
    "  ````yaml\n  ---\n  url: x\n  ---\n  ````\n",
    f"> ```yaml\n> ---\n> {YAML}> ---\n> ```",
    f"```yaml\n---\n{YAML}---\n````",
    f"\ufeff```yaml\n---\n{YAML}---\n```",
    f"```yaml\n---\n{YAML}---\n```\x1c",
    f"    ```yaml\n\n---\n{YAML}---\n\n    ```",
    f"  ```yaml\n\n---\n{YAML}---\n\n  ```",
    f"``` yaml extra\n\n---\n{YAML}---\n```",
    f"```yaml\n-->\n---\n{YAML}---\n```",
    f"-->---\n{YAML}---\n",
    f"Text\u2028---\n{YAML}---\n",  # JavaScript's ^ matches after U+2028
])
def test_front_matter_in_a_fenced_example(text):
    """Front matter in a fenced code block is rejected too, in every kind of cell: whether
    Quarto and Pandoc both read it as code is for S2's render-time pass. The message says
    how to fix it."""
    for cell in notebook(text)["cells"]:
        nb = {"cells": [cell], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
        with pytest.raises(Rejected, match="front matter.*add a blank line after the ---"):
            sanitise(nb)


TOKENS = ["<", ">", "</", "<!--", "-->", "--!>", "<?", "<!", "script", "img", "a", "b", "td",
          "svg", "x$", " ", "\t", "\n", "=", '"', "'", "/", "on", "onerror=alert(1)",
          "src=x", "href=", "style=", "javascript:", "jav&#x61;script:", "&#9;", "&#x3c;",
          "](", "]:", "[x]", "`", "```", "$", "$$", "\\", "\\(", "\\begin{a}", "\\end{a}", ":",
          "@", "data:text/html,", "\\:", "-", "<script>", "<img src=x onerror=alert(1)>",
          "<svg onload=alert(1)>", "<a href=javascript:alert(1)>", "[a](javascript:alert(1))",
          "{", "}", "---", "\u00a0", "<javascript:alert(1)//", "#| ", "<style>", "</style>",
          "url(x)", "<td style=", "\x1b[", "\x1b[0m", "\x00", "\r", "key: ", "attachment:",
          "attachment:a.png", '<img src="', "%20"]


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


def html_notebook(*texts):
    """A notebook with each of texts in a text/html output, unchanged if they are clean."""
    outputs = [{"output_type": "display_data", "metadata": {},
                "data": {"text/html": text.splitlines(True)}} for text in texts]
    return {"cells": [{"cell_type": "code", "id": "a", "execution_count": None, "metadata": {},
                       "source": ["x"], "outputs": outputs}],
            "metadata": {}, "nbformat": 4, "nbformat_minor": 5}


def write(path, nb):
    path.write_text(json.dumps(nb), encoding="utf-8")
    return path


@pytest.mark.parametrize("pattern", ["<div>", "<details>", "<ol><li>", "<li><ol></li>"])
def test_html_nested_too_deep_is_rejected(pattern):
    with pytest.raises(Rejected, match="nested more than"):
        sanitise(html_notebook(pattern * 300))


# HTML that nests in ways that the depth estimate does not count, so that nh3 takes time in
# the square of its size or worse. In markdown it is quick.
NESTING = ["<dd><li>", "<rb>", "<optgroup>", "<option><optgroup>", "<b><div></b>", "<a><div></a>"]
# HTML that nh3 takes 10 s or more on, in one output: NESTING's and others. The depth estimate
# counts only "<li><ol></li>".
SLOW = {
    "q-ul": "<q><ul></q>" * 27272, "li-ol": "<li><ol></li>" * 23076,
    "form-ul": "<form><ul><ul></form>" * 14285, "ruby-rb": "<ruby><object>" + "<rb>" * 75000,
    "div-b-title": "".join(f"<div><b title={k}></div>" for k in range(2000)),  # 49 kB
    "dd-li": "<dd><li>" * 37500, "rb": "<rb>" * 75000, "optgroup": "<optgroup>" * 60000,
    "option-optgroup": "<option><optgroup>" * 50000, "b-div": "<b><div></b>" * 25000,
    "a-div": "<a><div></a>" * 25000,
}  # fmt: skip


@pytest.mark.parametrize("name", SLOW)
def test_html_too_complex_is_rejected_in_time(name, tmp_path, capsys):
    path = write(tmp_path / "slow.ipynb", html_notebook(SLOW[name]))
    start = time.perf_counter()
    assert main([str(path), "--time-limit", "2"]) == 1
    assert time.perf_counter() - start < 4  # with the child's start and end
    assert re.search(f"rejected: ({TOO_COMPLEX}|cell 0: HTML nested more than)",
                     capsys.readouterr().out)


def test_html_over_the_memory_limit_is_rejected(tmp_path, capsys):
    """A 2 MB table, which takes about 150 MB, is rejected under 100 MB rather than crashing
    the check, and passes the default limits. The 49 kB in SLOW that takes 1 GB is rejected
    under 300 MB."""
    row = "    <tr>\n      <th>0</th>\n" + "      <td>1.5</td>\n" * 10 + "    </tr>\n"
    table = write(tmp_path / "table.ipynb", html_notebook(
        f'<table border="1" class="dataframe">\n  <tbody>\n{row * 10_000}  </tbody>\n</table>'))
    slow = write(tmp_path / "slow.ipynb", html_notebook(SLOW["div-b-title"]))
    for path, limit in [(table, "100"), (slow, "300")]:
        start = time.perf_counter()
        assert main([str(path), "--memory-limit", limit, "--time-limit", "60"]) == 1
        assert time.perf_counter() - start < 10
        assert f"rejected: {TOO_COMPLEX}" in capsys.readouterr().out
    assert main([str(table)]) == 0


def test_limit_options(tmp_path, capsys):
    path, output = write(tmp_path / "slow.ipynb", html_notebook(SLOW["rb"])), tmp_path / "out"
    assert main([str(path), "--write", str(output), "--time-limit", "1"]) == 1
    assert not output.exists() and TOO_COMPLEX in capsys.readouterr().out
    for option, too_much in [("--time-limit", "1e7"), ("--memory-limit", "1e20")]:
        for value in ("0", "-1", "nan", "inf", "x", too_much):
            with pytest.raises(SystemExit) as raised:
                main([str(CLEAN), option, value])
            assert raised.value.code == 2


def test_memory_error_is_too_complex(tmp_path, capsys):
    """Python's MemoryError, here reading 2 MB under 1 MB, as much as nh3 aborting."""
    path = write(tmp_path / "big.ipynb", html_notebook("<p>x</p>\n" * 250_000))
    assert main([str(path), "--memory-limit", "1"]) == 1
    assert f"rejected: {TOO_COMPLEX}" in capsys.readouterr().out


def test_memory_limit_holds_under_a_low_cpu_hard_limit(tmp_path, capsys):
    """A lower CPU hard limit inherited by the child must not stop the memory limit."""
    path = write(tmp_path / "big.ipynb", html_notebook("<p>x</p>\n" * 250_000))
    code = ("import resource, sys; resource.setrlimit(resource.RLIMIT_CPU, (10, 10)); "
            "from notes_tools.sanitise import main; sys.exit(main(sys.argv[1:]))")
    result = subprocess.run([sys.executable, "-c", code, str(path), "--memory-limit", "1"],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 1 and f"rejected: {TOO_COMPLEX}" in result.stdout


def test_an_unreadable_result_is_an_internal_error(monkeypatch):
    """A result nested deeper than json can read is a bug to report, not a traceback."""
    done = subprocess.CompletedProcess([], 0, stdout=b"[" * 100_000)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: done)
    clean, problems = sanitise_bounded(CLEAN)
    assert clean is None and problems == [Problem(
        "sanitise", str(CLEAN), "rejected: could not be sanitised (internal error, "
        "unreadable result)")]


def run_copy(tmp_path, old, new, *argv):
    """Run notes-sanitise from a copy of notes_tools whose sanitise.py has new for old."""
    copy = tmp_path / "copy" / "notes_tools"
    shutil.copytree(Path(notes_tools.__file__).parent, copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    source = (copy / "sanitise.py").read_text(encoding="utf-8")
    assert old in source
    (copy / "sanitise.py").write_text(source.replace(old, new), encoding="utf-8")
    code = "import sys; sys.path.insert(0, sys.argv[1]); from notes_tools.sanitise import main; " \
           "sys.exit(main(sys.argv[2:]))"
    return subprocess.run([sys.executable, "-P", "-c", code, str(copy.parent), *argv],
                          capture_output=True, text=True, check=False)


def test_the_child_runs_the_parent_code(tmp_path):
    result = run_copy(tmp_path, '"removed: script"', '"removed: script (copy)"',
                      str(TESTS / "hostile" / "javascript-output.ipynb"))
    assert result.returncode == 1 and "removed: script (copy)" in result.stdout


def test_a_failing_child_is_an_internal_error(tmp_path):
    """A child that fails otherwise, here to import its code, shows a bug, not a notebook too
    complex."""
    result = run_copy(tmp_path, "from notes_tools.sanitise import _child",
                      "from notes_tools.missing import _child", str(CLEAN))
    assert result.returncode == 1 and TOO_COMPLEX not in result.stdout
    assert "rejected: could not be sanitised (internal error, exit code 1)" in result.stdout


@pytest.mark.parametrize("pattern", ["<a ", '<a b="', "<!--", "`", "$", "<b>", "<x$ ", "](",
                                     "<img src=x onerror=alert(1)>", "](&#9;", "<<b>", "---\n#\n",
                                     "\x1b[", "<style>", '<img a="<img src="attachment:',
                                     "<div>", "<details>", "<ol><li>", "<div><noscript></div>",
                                     *NESTING])
def test_large_hostile_text_is_sanitised_in_time(pattern):
    """Text is sanitised or rejected quickly, but HTML that nests as NESTING does, which only
    sanitise_bounded bounds (see SLOW)."""
    nb = notebook(pattern * (300_000 // len(pattern)), html=pattern not in NESTING)
    start = time.perf_counter()
    try:
        sanitise(nb)
    except Rejected:
        pass
    assert time.perf_counter() - start < 15


NOT_TOO_DEEP = [
    "<ul>" + "<li>a" * 1000 + "</ul>", "<dl>" + "<dt>a<dd>b" * 500 + "</dl>", "<p>a" * 1000,
    "<ruby>" + "<rb>a<rt>b<rp>(</rp><rtc>c" * 300 + "</ruby>",
    "<select>" + "<option>a" * 1000 + "</select>", "<b>a</b><div>b</div>" * 1000,
    "<a href=x><span>x</a>" * 300, "<ul>" + "<li><b>x" * 200, "<ul>" + "<li><div>x" * 200,
    "<ul>" + "<li><span>x" * 200, "<select>" + "<optgroup label=a><option>x" * 200,
]  # fmt: skip


@pytest.mark.parametrize("text", NOT_TOO_DEEP)
def test_long_html_without_end_tags_is_not_too_deep(text):
    sanitise(notebook(text))  # not rejected


def test_bounded_sanitising_is_sanitising(tmp_path):
    """In the child process, under the default limits, HTML that the depth estimate does not
    reject is sanitised as in this one, and its result comes back intact."""
    nb = html_notebook(*NOT_TOO_DEEP, PANDAS, "é \0 \U0001f600")
    clean, changes = sanitise(nb)
    assert sanitise_bounded(write(tmp_path / "a.ipynb", nb)) == (clean, [
        Problem("sanitise", str(tmp_path / "a.ipynb"), str(change)) for change in changes])


def test_check_mode_on_folders(tmp_path, capsys):
    assert main([str(TESTS / "hostile")]) == 1  # render/ included
    assert capsys.readouterr().out.endswith(
        f" of {len(INDEX)} notebook(s) would be changed or are rejected.\n")
    assert main([str(tmp_path)]) == 0
    assert "nothing to check" in capsys.readouterr().out
    with pytest.raises(SystemExit) as raised:
        main([str(tmp_path / "missing")])
    assert raised.value.code == 2


NOTHING = "No notebook in a folder that the pull request changes: nothing to check.\n"


@pytest.mark.parametrize(("changed", "code", "out"), [
    ("notebooks/bad/notebook.ipynb\0notebooks/good/meta.yml\0", 1,
     "1 of 2 notebook(s) would be changed or are rejected.\n"),
    ("notebooks/good/meta.yml\0", 0, "1 notebook(s) checked: nothing to change.\n"),
    ("notebooks/gone/notebook.ipynb\0", 0, NOTHING),  # a folder deleted
    ("src/notes_tools/sanitise.py\0README.md\0", 0, NOTHING),  # no notebook
    ("tests/bad/notebook.ipynb\0bad/notebook.ipynb\0notebooks\0", 0, NOTHING),  # not in notebooks/
    ("notebooks/loose.ipynb\0", 1, "1 of 1 notebook(s) would be changed or are rejected.\n"),
    ("", 0, NOTHING),
])
def test_changed_checks_only_the_folders_changed(tmp_path, monkeypatch, capsys, changed, code,
                                                 out):
    """With --changed, as on a pull request, only the notebook folders with a path in the list
    are checked: one that changes no notebook checks nothing and passes."""
    for slug, source in [("bad", TESTS / "hostile" / "script-markdown.ipynb"), ("good", CLEAN)]:
        (tmp_path / "notebooks" / slug).mkdir(parents=True)
        shutil.copy(source, tmp_path / "notebooks" / slug / "notebook.ipynb")
    shutil.copy(TESTS / "hostile" / "script-markdown.ipynb", tmp_path / "notebooks" / "loose.ipynb")
    (tmp_path / "changed").write_bytes(changed.encode("utf-8"))
    monkeypatch.chdir(tmp_path)
    assert main(["notebooks", "--changed", "changed"]) == code
    assert capsys.readouterr().out.endswith(out)
    assert main(["notebooks"]) == 1  # without --changed, every folder


def test_changed_misuse(tmp_path):
    for argv in ([str(CLEAN), "--changed", str(tmp_path / "missing")],
                 [str(CLEAN), "--changed", str(CLEAN), "--write", str(tmp_path / "out")]):
        with pytest.raises(SystemExit) as raised:
            main(argv)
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


@pytest.mark.parametrize("padding", [95, 100, 150, 1990, 1995, 2000, 2500])
@pytest.mark.parametrize("pad", ["\t", "\n", "&#9;", "&Tab;", "\\\n"])
@pytest.mark.parametrize("form", ["[a]({})", "[a](<{}>)", "[r]: {}"])
def test_scheme_after_long_padding_is_neutralised(padding, pad, form):
    """A scheme that starts after, or straddles, the first 100 characters of a target, or the
    LONGEST that are read, behind characters that a browser drops from a URL."""
    target = pad * padding + "javascript:alert(1)"
    nb = {"cells": [{"cell_type": "markdown", "id": "a", "metadata": {},
                     "source": [form.format(target)]}],
          "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    clean, changes = sanitise(nb)
    assert changes and scan(clean) == []
    result = "".join(clean["cells"][0]["source"])  # the target with a "#" put before it
    assert len(result) == len(form.format(target)) + 1 and result.replace("#", "").replace(
        "&9;", "&#9;") == form.format(target)


def test_scheme_chars_alone_up_to_the_longest_target_read_are_neutralised():
    text = f"[a]({'a' * LONGEST}:alert(1))"
    nb = {"cells": [{"cell_type": "markdown", "id": "a", "metadata": {}, "source": [text]}],
          "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    assert "".join(sanitise(nb)[0]["cells"][0]["source"]).startswith("[a](#a")
