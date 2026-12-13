# Working in notes

Instructions for people and coding agents. This repository is QuantEcon Notes: the
published notebooks, their metadata and, later, the site build and its workflows. The
design is `docs/design.md` in
[QuantEcon/project-notes](https://github.com/QuantEcon/project-notes); read it before
changing the schema or the layout.

## Layout

- `notebooks/<slug>/`: one folder per notebook, holding `meta.yml` and
  `notebook.ipynb`. None yet.
- `schema/meta.schema.json`: the JSON schema (draft 2020-12) that every `meta.yml`
  passes. Its descriptions explain each field.
- `topics.yml`: the fixed topic list. A notebook's `topics` are slugs from it.
- `tests/`: tests of the schema and the topic list.

## Tests

```sh
python -m pip install --group test   # pip 25.1 or later
python -m pytest
```

## Rules

- **The plan is the tracker.** Tasks, their order and their state live in the
  QuantEcon/project-notes tracker. Do not add plan, roadmap, status or log files
  (QEP-6).
- **The design comes first.** A change to a field of `meta.yml` is made in the design's
  section 4.2 as well, and `ai_level` and `ai_used_for` keep the names and values of
  the Community Library's schema.
- **Never execute a notebook in a build.** Notebooks are rendered from their stored
  outputs, and checks read them as data.
- **Workflows that touch submissions hold no secrets.** A workflow that builds or
  checks submitted content runs without secrets. Privileged steps run separately and
  never check out or execute the submission.
- **Never commit personal data.** Submitter emails stay in the private intake
  repository, and nothing from the Bookshelf backup enters this repository except
  notebook metadata an author has agreed to publish. The schema rejects unknown fields
  so that none slips into `meta.yml`.
- **Never commit build products, caches or counts.**
- **Every pull request carries an `Assisted-by:` line** (QEP-5).
