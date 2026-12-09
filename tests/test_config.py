from pathlib import Path

import pytest

from dynamic_dns_route53.config import load_config
from dynamic_dns_route53.errors import ConfigError

EXAMPLE = Path(__file__).parents[1] / "examples" / "records.yaml"


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "records.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_config_is_valid() -> None:
    config = load_config(EXAMPLE)
    assert config.domain == "example.com"
    assert len(config.records) > 0


def test_valid_file(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "domain: example.com\nhostedZoneId: Z0123\n"
        "records:\n  - {name: home.example.com, type: A}\n",
    )
    assert load_config(path).records[0].name == "home.example.com"


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path / "missing.yaml")


def test_invalid_yaml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write(tmp_path, "domain: [example.com\n"))


def test_duplicate_keys_are_rejected(tmp_path: Path) -> None:
    text = "domain: example.com\ndomain: example.org\nhostedZoneId: Z1\nrecords: []\n"
    with pytest.raises(ConfigError, match="duplicate key 'domain'"):
        load_config(write(tmp_path, text))


def test_duplicate_keys_in_records_are_rejected(tmp_path: Path) -> None:
    text = (
        "domain: example.com\nhostedZoneId: Z1\nrecords:\n"
        "  - name: a.example.com\n    type: A\n    type: AAAA\n"
    )
    with pytest.raises(ConfigError, match="duplicate key 'type'"):
        load_config(write(tmp_path, text))


@pytest.mark.parametrize("text", ["", "- a\n- b\n", "just a string\n"])
def test_top_level_must_be_a_mapping(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError, match="must contain a mapping"):
        load_config(write(tmp_path, text))


def test_unsafe_yaml_tags_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_config(write(tmp_path, "domain: !!python/object/apply:os.system ['true']\n"))


def test_errors_name_the_records_and_are_all_reported(tmp_path: Path) -> None:
    text = """\
domain: example.com
hostedZoneId: Z1
records:
  - name: home.example.com
    type: A
    values: ["192.0.2.1"]
  - name: www.example.com
    type: CNAME
    values: [a.example.net, b.example.net]
  - name: example.com
    type: TXT
"""
    with pytest.raises(ConfigError) as exc_info:
        load_config(write(tmp_path, text))
    error = exc_info.value
    assert error.details == [
        "records[0] (home.example.com/A) values: A records take no values, the value is always "
        "the current public IPv4 address",
        "records[1] (www.example.com/CNAME) values: a CNAME record has exactly one target",
        "records[2] (example.com/TXT): Input tag 'TXT' found using 'type' does not match any of "
        "the expected tags: 'A', 'AAAA', 'CNAME', 'MX', 'NS', 'SRV'",
    ]
    assert "invalid (3 error(s))" in str(error)


def test_cross_record_errors_are_listed_individually(tmp_path: Path) -> None:
    text = """\
domain: example.com
hostedZoneId: Z1
records:
  - {name: example.org, type: A}
  - {name: example.com, type: CNAME, values: [x.example.net]}
"""
    with pytest.raises(ConfigError) as exc_info:
        load_config(write(tmp_path, text))
    assert exc_info.value.details == [
        "example.org/A: the name is not inside the domain example.com",
        "example.com/CNAME: a CNAME is not allowed at the zone apex",
    ]


def test_top_level_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_config(write(tmp_path, "domain: example.com\nrecords: []\n"))
    assert exc_info.value.details == [
        "hostedZoneId: Field required",
        "records: List should have at least 1 item after validation, not 0",
    ]
