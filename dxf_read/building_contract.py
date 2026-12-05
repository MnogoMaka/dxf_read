"""Кто в обычной подложке считается опорным пятном здания.

Один предикат для экспорта JSON, сборки сцены и автопостановки.
«Всё, кроме detail» основанием не является.
"""

from __future__ import annotations


def building_admission(role: str | None, category: str | None = "building") -> str:
    """foundation, diagnostic, legacy или other.

    foundation — видимое пятно, на него можно ставить дом.
    diagnostic — detail или part: в сцену и в генерацию не идут.
    legacy — у старого JSON нет роли: меш не удаляем, дом сам не ставим.
    other — не категория building.
    """
    if str(category or "") != "building":
        return "other"
    value = str(role or "")
    if value == "footprint":
        return "foundation"
    if value in {"detail", "part"}:
        return "diagnostic"
    return "legacy"


def visible_in_underlay(record: dict) -> bool:
    return building_admission(record.get("building_role"), record.get("category")) != "diagnostic"


def auto_building_foundation(role: str | None, category: str | None = "building") -> bool:
    return building_admission(role, category) == "foundation"
