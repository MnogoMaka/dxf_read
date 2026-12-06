"""Опорное пятно — только роль footprint. Detail, part и пустая роль дом не порождают."""

from __future__ import annotations

import unittest

from dxf_read.building_contract import auto_building_foundation, building_admission, visible_in_underlay


class BuildingContractTests(unittest.TestCase):
    def test_only_footprint_is_a_foundation(self) -> None:
        self.assertEqual(building_admission("footprint"), "foundation")
        self.assertTrue(auto_building_foundation("footprint"))
        self.assertTrue(visible_in_underlay({"category": "building", "building_role": "footprint"}))

    def test_porch_part_stays_visible_but_is_not_a_house(self) -> None:
        record = {"category": "building", "building_role": "part", "dxf_layer": "Крыльца"}
        self.assertEqual(building_admission("part", "building", "Крыльца"), "volume")
        self.assertTrue(visible_in_underlay(record))
        self.assertFalse(auto_building_foundation("part", "building", "Крыльца"))
        canopy = {"category": "building", "building_role": "part", "dxf_layer": "Козырёк"}
        self.assertTrue(visible_in_underlay(canopy))
        self.assertFalse(auto_building_foundation("part", "building", "Козырёк"))

    def test_detail_and_part_stay_diagnostic(self) -> None:
        for role in ("detail", "part"):
            self.assertEqual(building_admission(role), "diagnostic")
            self.assertFalse(auto_building_foundation(role))
            self.assertFalse(visible_in_underlay({"category": "building", "building_role": role}))

    def test_missing_role_is_legacy_not_a_silent_house(self) -> None:
        for role in ("", None, "unknown"):
            self.assertEqual(building_admission(role), "legacy")
            self.assertFalse(auto_building_foundation(role))
            self.assertTrue(visible_in_underlay({"category": "building", "building_role": role}))

    def test_lawn_and_path_are_not_filtered_as_buildings(self) -> None:
        for category in ("green", "pavement", "furniture"):
            record = {"category": category}
            self.assertEqual(building_admission(None, category), "other")
            self.assertTrue(visible_in_underlay(record))
            self.assertFalse(auto_building_foundation(None, category))


if __name__ == "__main__":
    unittest.main()
