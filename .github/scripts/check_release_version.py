"""Fail unless every version in the repository equals the expected version.

- release.yml, before anything is pushed: check_release_version.py 1.2.3 (the release tag)
- pre-commit / CI on every change: check_release_version.py (expects the pyproject.toml version)
"""

import re
import sys
import tomllib
from pathlib import Path

CHART = Path("helm/dynamic-dns-route53/Chart.yaml")


def chart_field(field: str) -> str:
    match = re.search(rf'^{field}:\s*"?([^"\s#]+)', CHART.read_text(), re.MULTILINE)
    return match.group(1) if match else "<missing>"


def main(expected: str) -> int:
    lock = tomllib.loads(Path("uv.lock").read_text())
    found = {
        "pyproject.toml": tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"],
        "uv.lock": next(
            p["version"] for p in lock["package"] if p["name"] == "dynamic-dns-route53"
        ),
        f"{CHART} version": chart_field("version"),
        f"{CHART} appVersion": chart_field("appVersion"),
    }
    failed = False
    for source, version in found.items():
        ok = version == expected
        failed |= not ok
        print(
            f"{'ok  ' if ok else 'FAIL'} {source}: {version}"
            + ("" if ok else f", expected {expected}")
        )
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sys.exit(main(sys.argv[1].removeprefix("v")))
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    sys.exit(main(pyproject["project"]["version"]))
