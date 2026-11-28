"""Settings from a local .env file, read as plain text.

Only the names below are read, the file is never executed, and anything already set in the
environment wins. Keys stay on this machine; .env is ignored by git.
"""
from __future__ import annotations

import os
from pathlib import Path

from lrisk.agent.llm import PROVIDERS

SETTINGS = {"LRISK_PROVIDER", "LRISK_MODEL", "LRISK_LLM_BASE_URL", "LRISK_LLM_API_VERSION", "LRISK_APPROVAL_BRANCH"}
KEYS = {p["key_env"] for p in PROVIDERS.values() if p.get("key_env")}
ALLOWED = SETTINGS | KEYS


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Load allowed names from `path` into os.environ if not already set. Returns the names loaded."""
    p = Path(path)
    if not p.is_file():
        return []
    loaded = []
    for line in p.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name in ALLOWED and value and not os.environ.get(name):
            os.environ[name] = value
            loaded.append(name)
    return loaded
