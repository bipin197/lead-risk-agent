from pathlib import Path

from lrisk.packs.base import DomainPack

# Illustrative material upgrade paths. Real ones come from the project's piping material spec.
MATERIAL_UPGRADES = {
    "A105": ["A350 LF2"],        # carbon steel -> low-temp carbon steel
    "A350 LF2": [],
    "F316": ["F316L/F316"],
    "F316L/F316": [],
    "F51 DUPLEX": ["F53 SUPER DUPLEX"],
    "F53 SUPER DUPLEX": [],
}
VALVE_CLASSES = {"VALVE_GATE", "VALVE_BALL", "VALVE_CHECK"}


class PipingPack(DomainPack):
    name = "piping"
    extra_actions = ["USE_INVENTORY_SUBSTITUTE", "RESEQUENCE_WORK"]

    def __init__(self):
        super().__init__(Path(__file__).parent)

    def long_lead_adjustment(self, item_class: str, attrs: dict) -> int:
        extra = 0
        if item_class in VALVE_CLASSES and int(attrs.get("rating_class", 0)) >= 900:
            extra += 45
        if "DUPLEX" in str(attrs.get("material", "")).upper():
            extra += 60
        return extra

    def is_substitute(self, original: dict, candidate: dict) -> tuple[bool, str]:
        if original["item_class"] != candidate["item_class"]:
            return False, "different item class"
        a, b = original["attrs"], candidate["attrs"]
        if a.get("size_in") != b.get("size_in"):
            return False, "size mismatch"
        if a.get("end_conn") != b.get("end_conn"):
            return False, "end connection mismatch"
        if "rating_class" in a and int(b.get("rating_class", 0)) < int(a["rating_class"]):
            return False, "lower pressure rating"
        if a.get("material") == b.get("material"):
            note = "same material"
            if b.get("rating_class") != a.get("rating_class"):
                note += f"; higher rating ({b.get('rating_class')}# vs {a.get('rating_class')}#)"
            return True, note
        if b.get("material") in MATERIAL_UPGRADES.get(a.get("material"), []):
            return True, f"material upgrade {a.get('material')} -> {b.get('material')}: NEEDS ENGINEERING APPROVAL"
        return False, "material not an approved upgrade"
