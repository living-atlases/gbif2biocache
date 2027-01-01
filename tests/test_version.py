import re
import tomllib
from pathlib import Path

import gbif2biocache

ROOT = Path(__file__).resolve().parent.parent


def test_the_package_and_pyproject_give_the_same_version():
    # A release is tagged v<version>; the LA Toolkit and the docker image take it from the tag.
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", project["version"])
    assert gbif2biocache.__version__ == project["version"]
