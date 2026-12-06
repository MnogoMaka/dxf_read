"""Кто в обычной подложке считается опорным пятном здания.

Один предикат для экспорта JSON, сборки сцены и автопостановки.
«Всё, кроме detail» основанием не является.
"""

from __future__ import annotations


_VOLUME_HINTS = ("крыльц", "лестниц", "навес", "нависающ", "ступен", "козыр")


def confirmed_volume(layer: str | None) -> bool:
    """Крыльцо, лестница, навес и нависание — свой объём, не внутренний обрывок стены."""
    folded = str(layer or "").casefold()
    return any(token in folded for token in _VOLUME_HINTS)


def building_admission(
    role: str | None,
    category: str | None = "building",
    layer: str | None = None,
) -> str:
    """foundation, volume, diagnostic, legacy или other.

    foundation — видимое пятно, на него можно ставить дом.
    volume — подтверждённый выступ: виден, дом на него не ставится.
    diagnostic — внутренняя деталь или неподтверждённая часть.
    legacy — у старого JSON нет роли: меш не удаляем, дом сам не ставим.
    other — не категория building.
    """
    if str(category or "") != "building":
        return "other"
    value = str(role or "")
    if value == "footprint":
        return "foundation"
    if value == "part" and confirmed_volume(layer):
        return "volume"
    if value in {"detail", "part"}:
        return "diagnostic"
    return "legacy"


def visible_in_underlay(record: dict) -> bool:
    decision = building_admission(
        record.get("building_role"),
        record.get("category"),
        record.get("dxf_layer"),
    )
    return decision != "diagnostic"


def auto_building_foundation(
    role: str | None,
    category: str | None = "building",
    layer: str | None = None,
) -> bool:
    return building_admission(role, category, layer) == "foundation"
