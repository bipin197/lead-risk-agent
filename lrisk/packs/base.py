"""Domain pack interface.

A pack holds everything domain-specific, so the agent loop and the core tools never change
when you add a new domain:
- taxonomy.json : item classes, their key attributes and typical lead times
- guidance.md   : domain heuristics, loaded into the system prompt as plain text
- rules         : substitution logic and long-lead adjustments (Python, in the pack subclass)
- action types  : which mitigations make sense in this domain
- signals.json  : (optional) which market series are context for which item classes

Test of a good abstraction: adding a second pack should need no change to lrisk/agent or lrisk/core.
"""
import json
from pathlib import Path


class DomainPack:
    name: str = "base"
    # Mitigations every domain understands; packs may add their own.
    generic_actions = ["EXPEDITE", "ALTERNATE_SUPPLIER", "PLACE_PO_NOW", "SPLIT_ORDER"]
    extra_actions: list[str] = []

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._taxonomy = json.loads((self.folder / "taxonomy.json").read_text())
        self._guidance = (self.folder / "guidance.md").read_text()
        sig = self.folder / "signals.json"
        self._signals = json.loads(sig.read_text()) if sig.exists() else {"series": {}, "classes": {}}

    # ---- taxonomy -------------------------------------------------------
    def taxonomy(self) -> dict:
        return self._taxonomy["classes"]

    def class_info(self, item_class: str) -> dict | None:
        return self.taxonomy().get(item_class)

    def typical_lead_days(self, item_class: str, attrs: dict) -> int:
        info = self.class_info(item_class) or {}
        return int(info.get("typical_lead_days", 60)) + self.long_lead_adjustment(item_class, attrs)

    def signals_for(self, item_class: str | None) -> dict[str, dict]:
        """Market series relevant to an item class (all of them when item_class is None)."""
        ids = self._signals["series"] if item_class is None else self._signals["classes"].get(item_class, [])
        return {i: self._signals["series"][i] for i in ids if i in self._signals["series"]}

    # ---- domain rules (override in subclasses) ---------------------------
    def long_lead_adjustment(self, item_class: str, attrs: dict) -> int:
        return 0

    def is_substitute(self, original: dict, candidate: dict) -> tuple[bool, str]:
        """original/candidate: {'item_class':..., 'attrs': {...}}. Returns (ok, note)."""
        return False, "no substitution rules defined for this pack"

    # ---- prompt material ------------------------------------------------
    def guidance(self) -> str:
        return self._guidance

    @property
    def action_types(self) -> list[str]:
        return self.generic_actions + self.extra_actions


def load_pack(name: str) -> DomainPack:
    if name == "piping":
        from lrisk.packs.piping.pack import PipingPack
        return PipingPack()
    raise ValueError(f"Unknown pack '{name}'. Available: piping")
