# QuantEcon Notes

A public gallery where anyone, from a high-school student to a researcher, can share a
Jupyter notebook on economics and discuss it.

**Status:** under construction. Nothing is published here yet.

This repository will hold the notebooks, their metadata, the site build and the
discussion threads. Planning and design live in
[QuantEcon/project-notes](https://github.com/QuantEcon/project-notes): see its
[design](https://github.com/QuantEcon/project-notes/blob/main/docs/design.md) and its
[project tracker](https://github.com/QuantEcon/project-notes/issues/29).

## Checks

Every pull request runs the checks in `.github/workflows/checks.yml`. To run them locally,
with the versions the workflow uses (pip 25.1 or later):

```sh
python -m pip install -e . --group test -c constraints.txt
python -m pytest
notes-validate notebooks
```

`constraints.txt` pins the exact version of every runtime and test dependency, direct or
not, so that a new release cannot change a result without a commit. To update it, install
without `-c` in a new virtual environment, run the tests, and replace its pins with the
output of `python -m pip freeze --exclude-editable`. `AGENTS.md` describes the rest.

A pull request from a branch of this repository, which only maintainers can push to, may
delete a published notebook's folder, for a takedown; one from a fork may not. Renaming a
published folder is not supported, because a slug never changes once published.
