"""Самостоятельный газон внутри фона покрытия не исчезает. Дорожка через газон остаётся."""

from __future__ import annotations

import gzip
import json
import unittest
from pathlib import Path

from shapely.geometry import Polygon

from dxf_read.config import PipelineSettings, use_settings
from dxf_read.dxf import HatchPiece, _arrange_piece_polygons, arrange_hatch_faces_by_layer, pieces_from_cache


def _ring(*points: tuple[float, float]) -> list[tuple[float, float, float]]:
    return [(x, y, 0.0) for x, y in points]


def _rect(category: str, layer: str, x: float, y: float, width: float, height: float) -> HatchPiece:
    return HatchPiece(
        category, layer, _ring((x, y), (x + width, y), (x + width, y + height), (x, y + height)),
        host_id=layer,
    )


def _polygons(geometry) -> list[Polygon]:
    if geometry is None or geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry]
    if geometry.geom_type in {"MultiPolygon", "GeometryCollection"}:
        found = []
        for part in geometry.geoms:
            found.extend(_polygons(part))
        return found
    return []


def _areas(pieces: list[HatchPiece]) -> dict[str, float]:
    with use_settings(PipelineSettings()):
        arranged = arrange_hatch_faces_by_layer(pieces)
    areas: dict[str, float] = {}
    for item in arranged:
        areas[item[2]] = areas.get(item[2], 0.0) + sum(polygon.area for polygon in _polygons(item[0]))
    return areas


class GroundOverlapTests(unittest.TestCase):
    def test_nested_lawn_is_kept_and_cut_out_of_the_background(self) -> None:
        pieces = [
            _rect("pavement", "Тротуар", 0, 0, 30, 30),
            _rect("green", "Газон", 5, 5, 4, 4),
        ]
        areas = _areas(pieces)
        self.assertAlmostEqual(areas["Газон"], 16.0, places=3)
        self.assertAlmostEqual(areas["Тротуар"], 900.0 - 16.0, places=3)

    def test_path_through_a_lawn_stays(self) -> None:
        pieces = [
            _rect("green", "Газон", 0, 0, 20, 20),
            _rect("pavement", "Дорожка", 0, 9, 20, 2),
        ]
        areas = _areas(pieces)
        self.assertAlmostEqual(areas["Дорожка"], 40.0, places=3)
        self.assertAlmostEqual(areas["Газон"], 400.0 - 40.0, places=3)

    def test_partial_overlap_keeps_pavement_and_records_the_conflict(self) -> None:
        pieces = [
            _rect("green", "Газон", 0, 0, 10, 10),
            _rect("pavement", "Площадка", 5, 0, 10, 10),
        ]
        with use_settings(PipelineSettings()):
            _arrange_piece_polygons([])
            areas = _areas(pieces)
            notes = list(getattr(_arrange_piece_polygons, "ground_notes", []))
        self.assertAlmostEqual(areas["Площадка"], 100.0, places=3)
        self.assertAlmostEqual(areas["Газон"], 50.0, places=3)
        self.assertTrue(any(note["green_layer"] == "Газон" and note["pavement_layer"] == "Площадка" for note in notes))

    def test_touch_does_not_change_area(self) -> None:
        pieces = [
            _rect("green", "Газон", 0, 0, 10, 10),
            _rect("pavement", "Тротуар", 10, 0, 10, 10),
        ]
        areas = _areas(pieces)
        self.assertAlmostEqual(areas["Газон"], 100.0, places=3)
        self.assertAlmostEqual(areas["Тротуар"], 100.0, places=3)

    def test_narrow_path_and_small_lawn_both_remain(self) -> None:
        pieces = [
            _rect("green", "Газон", 0, 0, 6, 6),
            _rect("pavement", "Дорожка", 0, 2.5, 6, 0.4),
            _rect("green", "Островок", 8, 0, 1.2, 1.2),
        ]
        areas = _areas(pieces)
        self.assertAlmostEqual(areas["Дорожка"], 6 * 0.4, places=3)
        self.assertAlmostEqual(areas["Газон"], 36.0 - 2.4, places=3)
        self.assertAlmostEqual(areas["Островок"], 1.44, places=3)

    def test_smaller_polygon_does_not_win_without_containment(self) -> None:
        pieces = [
            _rect("pavement", "Площадка", 0, 0, 4, 4),
            _rect("green", "Газон", 2, 0, 6, 4),
        ]
        areas = _areas(list(reversed(pieces)))
        self.assertAlmostEqual(areas["Площадка"], 16.0, places=3)
        self.assertAlmostEqual(areas["Газон"], 16.0, places=3)

    def test_same_geometry_is_stable_when_input_order_changes(self) -> None:
        first = [
            _rect("pavement", "Тротуар", 0, 0, 20, 20),
            _rect("green", "Газон", 4, 4, 3, 3),
        ]
        self.assertEqual(_areas(first), _areas(list(reversed(first))))


class ControlLawnTests(unittest.TestCase):
    cache = Path(r"C:\Users\user\Documents\converter\ПЗУ Касимовская 33 (1)_geometry_cache.json.gz")
    confirmed = Path(r"C:\Users\user\Documents\converter\_confirmed_layers.json")

    def test_contained_lawn_next_to_the_court_stays_green(self) -> None:
        if not self.cache.is_file() or not self.confirmed.is_file():
            self.skipTest("контрольный кэш не лежит в Documents\\converter")
        with gzip.open(self.cache, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        from dxf_read.dxf import GEOMETRY_CACHE_VERSION
        if payload.get("version") != GEOMETRY_CACHE_VERSION:
            self.skipTest("сохранённый кэш старой схемы отклоняется и строится заново при следующем чтении")
        by_category = json.loads(self.confirmed.read_text(encoding="utf-8"))["by_category"]
        with use_settings(PipelineSettings()):
            pieces = pieces_from_cache(payload, by_category, "fills")
            arranged = arrange_hatch_faces_by_layer(pieces)
        original = None
        for piece in pieces:
            if piece.layer != "1 ГП_Штриховки_за ГПЗУ_газон":
                continue
            polygon = Polygon([(point[0], point[1]) for point in piece.vertices])
            if abs(polygon.area - 93.5439) < 0.1:
                original = polygon
                break
        self.assertIsNotNone(original)
        green = [
            polygon
            for item in arranged
            if item[1] == "green"
            for polygon in _polygons(item[0])
            if polygon.covers(original.representative_point())
        ]
        self.assertTrue(green)
        self.assertAlmostEqual(max(polygon.intersection(original).area for polygon in green), original.area, delta=0.5)
        pavement_hit = [
            polygon
            for item in arranged
            if item[1] == "pavement"
            for polygon in _polygons(item[0])
            if polygon.covers(original.representative_point())
        ]
        self.assertEqual(pavement_hit, [])
        rubber = sum(
            polygon.area
            for item in arranged
            if "резиновая" in item[2].lower()
            for polygon in _polygons(item[0])
        )
        self.assertGreater(rubber, 50.0)
        folder = Path(__file__).resolve().parents[1] / "audit_artifacts" / "building_green_2026_12_03"
        if folder.is_dir():
            (folder / "stage_d_control.json").write_text(json.dumps({
                "decision": "отдельный газон лежит внутри фонового тротуара, отверстие при извлечении не терялось",
                "lawn_layer": "1 ГП_Штриховки_за ГПЗУ_газон",
                "original_area_m2": round(original.area, 4),
                "green_covers_seed_point": True,
                "pavement_covers_seed_point": False,
                "rubber_area_m2": round(rubber, 4),
            }, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
