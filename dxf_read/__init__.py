"""Чтение DWG/DXF и сборка плоской подложки площадки.

Тяжёлый разбор (ezdxf) не загружается вместе с пакетом: сборка сцены
импортирует только building_contract и не должна падать без библиотек.
"""

from __future__ import annotations

__all__ = [
    "HatchPiece",
    "LayerSelection",
    "LayerStat",
    "Shape",
    "convert_dwg_to_dxf",
    "draw_classified_hatches",
    "export_blender_underlay",
    "extract_classified_hatches",
    "find_oda_converter",
    "infer_layer_category",
    "list_layers",
    "open_drawing",
    "read_layer_geometry",
    "refine_layer_groups",
    "run_pipeline",
    "select_target_layers",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import dxf

    value = getattr(dxf, name)
    globals()[name] = value
    return value
