"""版本号一致性：pyproject / 包内 __version__ / 前端 package.json 必须同步。"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import subangler

ROOT = Path(__file__).resolve().parent.parent


def test_version_sources_in_sync():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg = json.loads((ROOT / "web" / "package.json").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == subangler.__version__ == pkg["version"]
