# Working in notes

Instructions for people and coding agents. This repository holds the notebooks of
QuantEcon Notes and their metadata. The design is `docs/design.md` in
[QuantEcon/project-notes](https://github.com/QuantEcon/project-notes); read it before
changing the schema or the layout.

## Layout

- `notebooks/<slug>/`: one folder per notebook, holding only `meta.yml` and
  `notebook.ipynb`.
- `schema/meta.schema.json`: the JSON schema (draft 2020-12) that every `meta.yml`
  passes. Its descriptions explain each field.
- `topics.yml`: the fixed topic list. A notebook's `topics` are slugs from it.
- `src/notes_tools/`: the checks; `validate.py` is the `notes-validate` command and
  `sanitise.py` the `notes-sanitise` command. Code that reads `meta.yml` uses
  `notes_tools.validate.load_meta`, not `yaml.safe_load`, and code that sanitises a
  notebook, such as the ingestion step, uses `notes_tools.sanitise.sanitise_bounded`, not
  `sanitise`, so that it has the same time and memory limits.
- `tests/`: the pytest tests. `tests/hostile/` holds one hostile notebook per attack,
  listed in `tests/test_sanitise.py`; those in `tests/hostile/render/` are for the
  render-time sanitiser. `tests/data/clean.ipynb` must pass unchanged.
- `.github/workflows/checks.yml`: runs the tests, `notes-validate` and `notes-sanitise`
  on every pull request and on main, with no secrets.
- `constraints.txt`: the exact version of every runtime and test dependency, which the
  workflow installs. The README says how to update it.

## Tests and checks

```sh
python -m pip install -e . --group test -c constraints.txt   # pip 25.1 or later
python -m pytest
notes-validate notebooks                  # or one folder: notes-validate notebooks/<slug>
notes-sanitise notebooks                  # or notebooks/<slug>/notebook.ipynb
notes-sanitise --write OUT.ipynb notebooks/<slug>/notebook.ipynb
```

`notes-validate` prints one line per problem and exits non-zero if there is any. With
`--published FILE`, the folders listed in FILE (`notebooks/<slug>`, one per line or as
`git ls-tree -z --name-only` writes them) must also have `published`, `updated` and
`discussion`, and other folders must not. A listed folder that is missing has been deleted
or renamed, which fails unless `--same-repository` is given: a fork can do neither, and a
branch of this repository can delete a published folder. Its rename fails if the folder
keeps its publication fields; one that strips them looks like a deletion and a new folder,
and is left to the maintainer who reviews it. With `--changed FILE` (as
`git diff -z --name-only --no-renames` writes it), a change to `notebooks/` together with
anything else fails, and only folders whose paths are listed are checked for deletion and
for publication fields before publication. The workflow lists every folder on `main` (for
a push, in the commit pushed) and, for a pull request, the paths it changes, and passes
`--same-repository` when it comes from a branch of this repository.

`notes-sanitise` prints each output, widget state, tag, attribute, link or other change
it would make, and exits non-zero if there is any or if it rejects a notebook; the rules
are in the docstring of `sanitise.py`. With `--changed FILE`, in the same form as for
`notes-validate`, it checks only the `notebooks/<slug>/` folders that FILE lists a path in;
the workflow passes it on pull requests, and checks every folder on main. With
`--write OUT`, it writes the sanitised notebook to OUT, a new file. It never executes or
imports notebook content. It sanitises each notebook in a child process limited to 20 seconds and 1 GB (`--time-limit SECONDS`,
`--memory-limit MB`), and rejects a notebook over either limit as too complex to check:
nh3 can take minutes and gigabytes on some HTML of 100 kB.

## Rules

- **The plan is the tracker.** Tasks, their order and their state live in the
  QuantEcon/project-notes tracker. Do not add plan, roadmap, status, decision or log
  files (QEP-6).
- **The design comes first.** A change to a field of `meta.yml` is made in the design's
  section 4.2 as well, and `ai_level` and `ai_used_for` keep the names and values of
  the Community Library's schema.
- **Never execute a notebook in a build.** Notebooks are rendered from their stored
  outputs, and checks read them as data.
- **Workflows that build or check submissions hold no secrets.** Privileged steps
  (the AI screen, the preview upload, the publish action) run separately and treat the
  submission as data: they never check out or execute it (design, section 7).
- **Never commit personal data.** Submitter emails stay in the private intake
  repository. What may come from the Bookshelf backup is set out in section 8 of the
  design. The schema rejects unknown fields so that no personal data slips into
  `meta.yml`.
- **Never commit build products, caches or counts.**
- **A pull request that changes `notebooks/` changes nothing else,** so that a notebook
  and a change to the checks are reviewed apart. The checks fail it otherwise.
- **Every pull request carries an `Assisted-by:` line** (QEP-5).
