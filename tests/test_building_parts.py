"""Стена режется на внутреннюю и наружную части. Конфликт хозяев не решается площадью."""

from __future__ import annotations

import unittest

from dxf_read.config import PipelineSettings, use_settings
from dxf_read.dxf import HatchPiece, _assign_orphan_rings, _building_polygon_roles

from tests.test_semantic_footprints import _arranged, _rect, _ring, _role_parts


class BuildingPartTests(unittest.TestCase):
    def test_wall_across_two_sections_of_one_house_is_detail(self) -> None:
        sections = [
            _rect("Здания", "house", 0, 0, 10, 6),
            _rect("Здания", "house", 10, 0, 10, 6),
        ]
        wall = HatchPiece(
            "building", "A-HATCH-WALL",
            _ring((8, 1), (12, 1), (12, 2), (8, 2)),
            host_id="house",
        )
        with use_settings(PipelineSettings()):
            _building_polygon_roles([*sections, wall])
            conflicts = list(_building_polygon_roles.conflicts)
        arranged = _arranged([*sections, wall])
        self.assertFalse(any(item[2] == "A-HATCH-WALL" and item[3] == "footprint" for item in arranged))
        self.assertEqual(conflicts, [])
        footprints = _role_parts(arranged, "footprint")
        self.assertAlmostEqual(sum(polygon.area for polygon in footprints), 120.0, places=2)

    def test_sticking_out_wall_keeps_an_exterior_part(self) -> None:
        house = _rect("Здания", "house", 0, 0, 10, 10)
        wall = HatchPiece(
            "building", "A-HATCH-WALL",
            _ring((1, 0), (12, 0), (12, 1), (1, 1)),
            host_id="house",
        )
        arranged = _arranged([house, wall])
        self.assertFalse(any(item[2] == "A-HATCH-WALL" and item[3] == "footprint" for item in arranged))
        parts = _role_parts(arranged, "part")
        self.assertTrue(parts)
        self.assertAlmostEqual(max(polygon.area for polygon in _role_parts(arranged, "footprint")), 100.0, places=2)

    def test_canopy_is_not_a_second_footprint(self) -> None:
        house = _rect("Здания", "house", 0, 0, 10, 10)
        canopy = HatchPiece(
            "building", "Козырёк",
            _ring((2, 10), (6, 10), (6, 12), (2, 12)),
            host_id="house",
        )
        arranged = _arranged([house, canopy])
        self.assertTrue(any(item[2] == "Козырёк" and item[3] == "part" for item in arranged))
        self.assertFalse(any(item[2] == "Козырёк" and item[3] == "footprint" for item in arranged))
        self.assertAlmostEqual(max(polygon.area for polygon in _role_parts(arranged, "footprint")), 100.0, places=2)

    def test_small_protrusion_on_the_footprint_layer_stays(self) -> None:
        house = _rect("Здания", "house", 0, 0, 10, 10)
        wing = _rect("Здания", "house", 10, 4, 1, 2)
        footprints = _role_parts(_arranged([house, wing]), "footprint")
        self.assertAlmostEqual(sum(polygon.area for polygon in footprints), 102.0, places=2)

    def test_orphan_mostly_outside_is_not_claimed_by_its_center(self) -> None:
        house = HatchPiece(
            "building", "Здания",
            _ring((0, 0), (10, 0), (10, 10), (0, 10)),
            host_id="house",
        )
        pieces = [house]
        sticking = ([(6.0, 4.0), (12.0, 4.0), (12.0, 6.0), (6.0, 6.0)], [], "fill", ())
        _assign_orphan_rings(pieces, [sticking])
        self.assertEqual(len(pieces), 1)
        inside = ([(1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0)], [], "in", ())
        _assign_orphan_rings(pieces, [inside])
        self.assertEqual(len(pieces), 2)

    def test_overlap_is_a_conflict_not_awarded_by_area(self) -> None:
        houses = [
            _rect("Здания", "left", 0, 0, 10, 10),
            _rect("Здания", "right", 8, 0, 10, 10),
        ]
        with use_settings(PipelineSettings()):
            arranged = _arranged(houses)
            reasons = [item["reason"] for item in _building_polygon_roles.diagnostics.decisions]
        self.assertIn("overlapping_footprints", reasons)
        self.assertAlmostEqual(sum(polygon.area for polygon in _role_parts(arranged, "footprint")), 160.0, places=1)
        self.assertAlmostEqual(sum(polygon.area for polygon in _role_parts(arranged, "part")), 20.0, places=1)

    def test_courtyard_hole_with_a_fill_stays_open(self) -> None:
        house = HatchPiece(
            "building", "Здания",
            _ring((0, 0), (12, 0), (12, 12), (0, 12)),
            [_ring((4, 4), (8, 4), (8, 8), (4, 8))],
            host_id="house",
        )
        fill = _rect("A-HATCH-WALL", "house", 5, 5, 2, 2)
        footprints = _role_parts(_arranged([house, fill]), "footprint")
        self.assertEqual(len(footprints), 1)
        self.assertEqual(len(list(footprints[0].interiors)), 1)
        self.assertAlmostEqual(footprints[0].area, 144.0 - 16.0, places=2)


if __name__ == "__main__":
    unittest.main()
