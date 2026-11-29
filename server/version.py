"""Single source of the application version: the `[project] version` in pyproject.toml."""

import tomllib
from pathlib import Path

PYPROJECT_PATH = Path(__file__).resolve().parent.parent / "pyproject.toml"


def read_version(pyproject_path: Path = PYPROJECT_PATH) -> str:
    # StreamDL runs from the source tree and is never installed (`package = false`),
    # so importlib.metadata has no distribution to read; parse pyproject.toml instead.
    with pyproject_path.open("rb") as f:
        return str(tomllib.load(f)["project"]["version"])


APP_VERSION = read_version()
