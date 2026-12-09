import tomllib
from pathlib import Path

import dynamic_dns_route53


def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert dynamic_dns_route53.__version__ == pyproject["project"]["version"]
