"""constraints.txt pins every runtime and test dependency, direct or not, exactly."""

import tomllib
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parent.parent


def test_constraints_pin_every_dependency_exactly():
    lines = (ROOT / "constraints.txt").read_text(encoding="utf-8").splitlines()
    pins = [Requirement(line) for line in lines if line and not line.startswith("#")]
    versions = {}
    for pin in pins:
        (spec,) = pin.specifier
        assert spec.operator == "==" and not pin.marker and not pin.extras, str(pin)
        versions[canonicalize_name(pin.name)] = spec.version
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wanted = project["project"]["dependencies"] + project["dependency-groups"]["test"]
    queue, seen = [Requirement(text) for text in wanted], set()
    while queue:  # the dependencies, then theirs, as installed
        requirement = queue.pop()
        name = canonicalize_name(requirement.name)
        if name in seen or (requirement.marker and not requirement.marker.evaluate({"extra": ""})):
            continue
        seen.add(name)
        assert name in versions, f"{requirement.name} is not pinned"
        assert requirement.specifier.contains(versions[name], prereleases=True), str(requirement)
        assert metadata.version(name) == versions[name], f"{name}: install with -c"
        queue += [Requirement(text) for text in metadata.requires(name) or []]
    assert seen == set(versions), "pinned but not a dependency"
