"""Checks on the integration manifest."""

import json
import re
from pathlib import Path

_PATH = Path(__file__).parent.parent / "custom_components" / "idotmatrix" / "manifest.json"


def test_requirements_leave_out_packages_home_assistant_bundles():
    """Hassfest rejects a custom integration that lists a Home Assistant dependency."""
    requirements = json.loads(_PATH.read_text())["requirements"]
    names = {re.split(r"[<>=!~\[; ]", item, maxsplit=1)[0].lower() for item in requirements}

    assert "pillow" not in names
