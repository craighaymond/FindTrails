"""Version parsing used by the in-app update check."""
from app.version import is_newer_version, parse_version


def test_parse_version():
    assert parse_version("v1.0.30") == (1, 0, 30)
    assert parse_version("1.2") == (1, 2, 0)
    assert parse_version("") == (0, 0, 0)


def test_is_newer_version():
    assert is_newer_version("v1.0.31", current="1.0.30") is True
    assert is_newer_version("v1.0.30", current="1.0.30") is False
    assert is_newer_version("v1.0.29", current="1.0.30") is False
    assert is_newer_version("v1.1.0", current="1.0.99") is True
