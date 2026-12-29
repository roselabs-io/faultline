"""The Python project: the `faultline_core` package installs and imports in the test environment."""

import faultline_core


def test_package_is_importable() -> None:
    assert faultline_core.__name__ == "faultline_core"
