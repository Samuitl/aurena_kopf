from __future__ import annotations


class Source:
    name = "quelle"
    label = "Quelle"

    def __init__(self, cfg: dict, entry: dict):
        self.cfg, self.entry = cfg, entry
        self.name = entry.get("name", self.name)
        self.label = entry.get("label", self.label)

    def health(self) -> tuple[bool, str]:
        return True, "ok"

    def stats(self) -> list[tuple[str, object]]:
        return []
