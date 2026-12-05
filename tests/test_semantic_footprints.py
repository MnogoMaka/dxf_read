"""Опорное пятно здания не дробится внутренними стенами."""

from __future__ import annotations

import gzip
import json
import unittest
from pathlib import Path

from shapely.geometry import Polygon

from dxf_read.config import use_settings, PipelineSettings
from dxf_read.dxf import HatchPiece, arrange_hatch_faces_by_layer, pieces_from_cache


def _ring(*points: tuple[float, float]) -> list[tuple[float, float, float]]:
    return [(x, y, 0.0) for x, y in points]


def _rect(layer: str, host: str, x: float, y: float, width: float, height: float) -> HatchPiece:
    return HatchPiece(
        "building", layer, _ring((x, y), (x + width, y), (x + width, y + height), (x, y + height)),
        host_id=host,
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


def _arranged(pieces: list[HatchPiece]) -> list[tuple]:
    with use_settings(PipelineSettings()):
        return list(arrange_hatch_faces_by_layer(pieces))


def _role_parts(arranged: list[tuple], role: str) -> list[Polygon]:
    found = []
    for item in arranged:
        if item[3] != role:
            continue
        found.extend(_polygons(item[0]))
    return found


class SemanticFootprintTests(unittest.TestCase):
    def test_internal_wall_does_not_cut_the_footprint(self) -> None:
        house = _rect("1 ГП_Штриховки_АР", "insert-a", 0, 0, 20, 10)
        wall = _rect("A-HATCH-WALL", "insert-a", 2, 2, 4, 2)
        arranged = _arranged([wall, house])
        footprints = _role_parts(arranged, "footprint")
        details = _role_parts(arranged, "detail")
        self.assertEqual(len(footprints), 1)
        self.assertAlmostEqual(footprints[0].area, 200.0, places=3)
        self.assertEqual(len(list(footprints[0].interiors)), 0)
        self.assertAlmostEqual(footprints[0].symmetric_difference(Polygon([(0, 0), (20, 0), (20, 10), (0, 10)])).area, 0.0, places=3)
        self.assertEqual(len(details), 1)
        self.assertAlmostEqual(details[0].area, 8.0, places=3)
        self.assertTrue(all(item[3] != "footprint" or item[2] != "A-HATCH-WALL" for item in arranged))

    def test_order_does_not_change_owners(self) -> None:
        pieces = [
            _rect("A-HATCH-WALL", "insert-a", 1, 1, 3, 1),
            _rect("1 ГП_Штриховки_АР", "insert-a", 0, 0, 12, 8),
            _rect("A-HATCH-WALL", "insert-a", 6, 3, 2, 2),
        ]
        forward = _arranged(pieces)
        backward = _arranged(list(reversed(pieces)))

        def signature(arranged: list[tuple]) -> list[tuple]:
            rows = []
            for item in arranged:
                for polygon in _polygons(item[0]):
                    rows.append((item[2], item[3], round(polygon.area, 4), tuple(round(value, 4) for value in polygon.bounds)))
            return sorted(rows)

        self.assertEqual(signature(forward), signature(backward))

    def test_house_inside_another_house_is_not_swallowed(self) -> None:
        outer = _rect("Здания", "outer", 0, 0, 20, 20)
        inner = _rect("Здания", "inner", 5, 5, 4, 4)
        footprints = _role_parts(_arranged([outer, inner]), "footprint")
        areas = sorted(polygon.area for polygon in footprints)
        self.assertEqual(len(areas), 2)
        self.assertAlmostEqual(areas[0], 16.0, places=3)
        self.assertAlmostEqual(areas[1], 384.0, places=3)
        outer_part = max(footprints, key=lambda polygon: polygon.area)
        self.assertEqual(len(list(outer_part.interiors)), 1)

    def test_two_houses_on_one_layer_stay_separate(self) -> None:
        pieces = [
            _rect("Здания", "insert-a", 0, 0, 10, 6),
            _rect("Здания", "insert-b", 30, 0, 8, 5),
        ]
        footprints = _role_parts(_arranged(pieces), "footprint")
        self.assertEqual(len(footprints), 2)
        self.assertAlmostEqual(sum(polygon.area for polygon in footprints), 10 * 6 + 8 * 5, places=3)

    def test_touching_houses_do_not_merge(self) -> None:
        corner = [
            _rect("Здания", "insert-a", 0, 0, 4, 4),
            _rect("Здания", "insert-b", 4, 4, 4, 4),
        ]
        edge = [
            _rect("Здания", "insert-a", 0, 0, 4, 4),
            _rect("Здания", "insert-b", 4, 0, 4, 4),
        ]
        self.assertEqual(len(_role_parts(_arranged(corner), "footprint")), 2)
        self.assertEqual(len(_role_parts(_arranged(edge), "footprint")), 2)

    def test_notch_is_not_replaced_by_a_convex_hull(self) -> None:
        piece = HatchPiece(
            "building", "Здания",
            _ring((0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10)),
            host_id="insert-a",
        )
        footprints = _role_parts(_arranged([piece]), "footprint")
        self.assertEqual(len(footprints), 1)
        self.assertAlmostEqual(footprints[0].area, 64.0, places=3)
        self.assertLess(footprints[0].area, footprints[0].envelope.area - 1.0)

    def test_courtyard_hole_remains(self) -> None:
        piece = HatchPiece(
            "building", "Здания",
            _ring((0, 0), (10, 0), (10, 10), (0, 10)),
            [_ring((3, 3), (7, 3), (7, 7), (3, 7))],
            host_id="insert-a",
        )
        footprints = _role_parts(_arranged([piece]), "footprint")
        self.assertEqual(len(footprints), 1)
        self.assertEqual(len(list(footprints[0].interiors)), 1)
        self.assertAlmostEqual(footprints[0].area, 84.0, places=3)

    def test_protruding_part_does_not_inflate_the_house(self) -> None:
        house = _rect("Здания", "insert-a", 0, 0, 10, 10)
        porch = _rect("Крыльца", "insert-a", 8, 3, 6, 4)
        stairs = _rect("Лестницы", "insert-a", 0, 10, 3, 2)
        canopy = _rect("Навесы", "insert-a", 10, 6, 2, 2)
        arranged = _arranged([house, porch, stairs, canopy])
        footprints = _role_parts(arranged, "footprint")
        self.assertEqual(len(footprints), 1)
        self.assertAlmostEqual(footprints[0].area, 100.0, places=3)
        kept = {item[2] for item in arranged if item[3] == "part"}
        self.assertEqual(kept, {"Крыльца", "Лестницы", "Навесы"})

    def test_wall_inside_a_courtyard_does_not_fill_it(self) -> None:
        house = HatchPiece(
            "building", "Здания",
            _ring((0, 0), (10, 0), (10, 10), (0, 10)),
            [_ring((3, 3), (7, 3), (7, 7), (3, 7))],
            host_id="insert-a",
        )
        wall = _rect("A-HATCH-WALL", "insert-a", 4, 4, 2, 0.4)
        footprints = _role_parts(_arranged([house, wall]), "footprint")
        self.assertEqual(len(footprints), 1)
        self.assertEqual(len(list(footprints[0].interiors)), 1)
        self.assertAlmostEqual(footprints[0].area, 84.0, places=3)

    def test_notch_fill_is_not_closed_by_a_convex_hull(self) -> None:
        from dxf_read.dxf import _assign_orphan_rings
        piece = HatchPiece(
            "building", "Здания",
            _ring((0, 0), (10, 0), (10, 4), (4, 4), (4, 10), (0, 10)),
            host_id="insert-a",
        )
        pieces = [piece]
        notch = ([(5.0, 5.0), (9.0, 5.0), (9.0, 9.0), (5.0, 9.0)], [], "notch", ())
        inside = ([(1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0)], [], "inside", ())
        _assign_orphan_rings(pieces, [notch])
        self.assertEqual(len(pieces), 1)
        _assign_orphan_rings(pieces, [inside])
        self.assertEqual(len(pieces), 2)

    def test_part_geometry_does_not_cut_the_footprint(self) -> None:
        house = _rect("Здания", "insert-a", 0, 0, 10, 10)
        porch = _rect("Крыльца", "insert-a", 8, 3, 6, 4)
        alone = _role_parts(_arranged([house]), "footprint")[0]
        combined = _role_parts(_arranged([house, porch]), "footprint")[0]
        self.assertLess(alone.symmetric_difference(combined).area, 1e-6)
        self.assertTrue(any(item[2] == "Крыльца" and item[3] == "part" for item in _arranged([house, porch])))

    def test_blank_host_does_not_glue_two_inserts(self) -> None:
        pieces = [
            _rect("Здания", "", 0, 0, 10, 6),
            HatchPiece("building", "A-HATCH-WALL", _ring((8, 1), (10.2, 1), (10.2, 2), (8, 2)), host_id=""),
            _rect("Здания", "", 10, 0, 8, 6),
        ]
        from dxf_read.dxf import _building_polygon_roles
        with use_settings(PipelineSettings()):
            resolved = _building_polygon_roles(pieces)
            conflicts = list(getattr(_building_polygon_roles, "conflicts", []))
        wall = [row for row in resolved if row[1].layer == "A-HATCH-WALL"]
        self.assertEqual([row[3] for row in wall], ["detail"])
        self.assertEqual(conflicts, [])
        footprints = _role_parts(_arranged(pieces), "footprint")
        self.assertEqual(len(footprints), 2)

    def test_walls_without_a_footprint_do_not_invent_a_house(self) -> None:
        from dxf_read.dxf import _building_polygon_roles
        wall = _rect("A-HATCH-WALL", "insert-a", 0, 0, 8, 0.4)
        with use_settings(PipelineSettings()):
            _building_polygon_roles([wall])
            undefined = list(getattr(_building_polygon_roles, "undefined", []))
        arranged = _arranged([wall])
        self.assertEqual(_role_parts(arranged, "footprint"), [])
        self.assertAlmostEqual(sum(polygon.area for polygon in _role_parts(arranged, "part")), 3.2, places=3)
        self.assertTrue(any(item["message"] == "Опорный контур не определён" for item in undefined))

    def test_partial_wall_is_not_promoted_to_a_house(self) -> None:
        house = _rect("Здания", "insert-a", 0, 0, 10, 10)
        almost = HatchPiece(
            "building", "A-HATCH-WALL",
            _ring((1.01, 0), (11.01, 0), (11.01, 1), (1.01, 1)),
            host_id="insert-a",
        )
        exact = HatchPiece(
            "building", "A-HATCH-WALL",
            _ring((1, 2), (11, 2), (11, 3), (1, 3)),
            host_id="insert-a",
        )
        over = HatchPiece(
            "building", "A-HATCH-WALL",
            _ring((0.99, 4), (10.99, 4), (10.99, 5), (0.99, 5)),
            host_id="insert-a",
        )
        arranged = _arranged([house, almost, exact, over])
        roles = {item[3] for item in arranged if item[2] == "A-HATCH-WALL"}
        self.assertNotIn("footprint", roles)
        footprints = _role_parts(arranged, "footprint")
        self.assertAlmostEqual(max(polygon.area for polygon in footprints), 100.0, places=3)

    def test_overhang_of_the_same_insert_is_not_a_second_footprint(self) -> None:
        house = _rect("1 ГП_Штриховки_АР", "insert-a", 0, 0, 10, 10)
        overhang = HatchPiece(
            "building", "1 ГП_Штриховки_АР_Нависающая",
            _ring((2, 10), (5, 10), (5, 11), (2, 11)),
            host_id="insert-a",
        )
        arranged = _arranged([overhang, house])
        self.assertTrue(any(item[2] == "1 ГП_Штриховки_АР_Нависающая" and item[3] == "part" for item in arranged))
        self.assertAlmostEqual(max(polygon.area for polygon in _role_parts(arranged, "footprint")), 100.0, places=3)

    def test_two_host_candidates_do_not_take_the_first_match(self) -> None:
        wall = _rect("A-HATCH-WALL", "nested", 1, 1, 1, 1)
        houses = [
            _rect("Здания", "left", 0, 0, 5, 5),
            _rect("Здания", "right", 0, 0, 5, 5),
        ]
        from dxf_read.dxf import _building_polygon_roles
        with use_settings(PipelineSettings()):
            resolved = _building_polygon_roles([wall, *houses])
            conflicts = list(getattr(_building_polygon_roles, "conflicts", []))
        self.assertTrue(any(row[1].layer == "A-HATCH-WALL" and row[3] == "part" for row in resolved))
        arranged = _arranged([*reversed(houses), wall])
        self.assertFalse(any(item[2] == "A-HATCH-WALL" and item[3] == "footprint" for item in arranged))
        self.assertTrue(conflicts)

    def test_unique_other_host_can_keep_a_nested_detail(self) -> None:
        wall = _rect("A-HATCH-WALL", "nested-block", 1, 1, 2, 1)
        house = _rect("Здания", "outer-insert", 0, 0, 10, 6)
        arranged = _arranged([wall, house])
        self.assertTrue(any(item[2] == "A-HATCH-WALL" and item[3] == "detail" for item in arranged))

    def test_footprint_inside_a_pavement_stays_a_footprint(self) -> None:
        pavement = HatchPiece("pavement", "Тротуар", _ring((0, 0), (30, 0), (30, 30), (0, 30)))
        house = _rect("Здания", "insert-a", 5, 5, 8, 4)
        footprints = _role_parts(_arranged([pavement, house]), "footprint")
        self.assertEqual(len(footprints), 1)
        self.assertAlmostEqual(footprints[0].area, 32.0, places=3)

    def test_repeated_inserts_stay_separate(self) -> None:
        pieces = [
            _rect("Здания", "insert-1", 0, 0, 5, 4),
            _rect("Здания", "insert-2", 12, 1, 5, 4),
        ]
        footprints = _role_parts(_arranged(pieces), "footprint")
        self.assertEqual(len(footprints), 2)
        self.assertTrue(all(abs(polygon.area - 20.0) < 1e-3 for polygon in footprints))


class ControlFootprintTests(unittest.TestCase):
    cache = Path(r"C:\Users\user\Documents\converter\ПЗУ Касимовская 33 (1)_geometry_cache.json.gz")
    confirmed = Path(r"C:\Users\user\Documents\converter\_confirmed_layers.json")

    def test_control_house_stays_one_footprint(self) -> None:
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
            if piece.layer != "1 ГП_Штриховки_АР":
                continue
            for polygon in _polygons(Polygon([(point[0], point[1]) for point in piece.vertices])):
                if abs(polygon.area - 1388.4081) < 1.0:
                    original = polygon
        self.assertIsNotNone(original)
        footprints = [
            polygon
            for item in arranged
            if item[2] == "1 ГП_Штриховки_АР" and item[3] == "footprint"
            for polygon in _polygons(item[0])
            if polygon.intersects(original)
        ]
        self.assertEqual(len(footprints), 1)
        self.assertEqual(len(list(footprints[0].interiors)), 0)
        difference = footprints[0].symmetric_difference(original).area
        self.assertLess(difference, 1.0)
        self.assertAlmostEqual(footprints[0].area, original.area, delta=1.0)
        wall_foundations = [
            polygon
            for item in arranged
            if item[3] == "footprint" and "WALL" in item[2].upper()
            for polygon in _polygons(item[0])
            if original.buffer(0.05).covers(polygon.representative_point())
        ]
        self.assertEqual(wall_foundations, [])
        report = {
            "original_area_m2": round(original.area, 4),
            "footprint_area_m2": round(footprints[0].area, 4),
            "symmetric_difference_m2": round(difference, 6),
            "holes": len(list(footprints[0].interiors)),
            "wall_foundations_inside": len(wall_foundations),
        }
        folder = Path(__file__).resolve().parents[1] / "audit_artifacts" / "building_green_2026_12_03"
        if folder.is_dir():
            (folder / "stage_c_control.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
