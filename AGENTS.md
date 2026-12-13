# Working in notes

Instructions for people and coding agents. This repository holds the notebooks of
QuantEcon Notes and their metadata. The design is `docs/design.md` in
[QuantEcon/project-notes](https://github.com/QuantEcon/project-notes); read it before
changing the schema or the layout.

## Layout

- `notebooks/<slug>/`: one folder per notebook, holding `meta.yml` and
  `notebook.ipynb`.
- `schema/meta.schema.json`: the JSON schema (draft 2020-12) that every `meta.yml`
  passes. Its descriptions explain each field.
- `topics.yml`: the fixed topic list. A notebook's `topics` are slugs from it.
- `tests/`: the pytest tests.

## Tests

```sh
python -m pip install --group test   # pip 25.1 or later
python -m pytest
```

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
- **Every pull request carries an `Assisted-by:` line** (QEP-5).
