"""Диагностика одного запуска и переносимые проверки этапа 1."""

from __future__ import annotations

import json
import unittest

from dxf_read.config import PipelineSettings, use_settings
from dxf_read.building_contract import building_admission, visible_in_underlay
from dxf_read.dxf import HatchPiece, _arrange_piece_polygons, _building_polygon_roles, pieces_from_cache

from tests.corpus import require_corpus_file
from tests.test_semantic_footprints import _rect, _ring


class RunDiagnosticsTests(unittest.TestCase):
    def test_empty_second_run_does_not_keep_previous_conflicts(self) -> None:
        wall = _rect("A-HATCH-WALL", "nested", 1, 1, 1, 1)
        houses = [
            _rect("Здания", "left", 0, 0, 5, 5),
            _rect("Здания", "right", 0, 0, 5, 5),
        ]
        with use_settings(PipelineSettings()):
            _building_polygon_roles([wall, *houses])
            first = _building_polygon_roles.diagnostics
            self.assertTrue(first.conflicts)
            _building_polygon_roles([])
            second = _building_polygon_roles.diagnostics
        self.assertIsNot(first, second)
        self.assertEqual(second.conflicts, [])
        self.assertEqual(second.decisions, [])
        self.assertTrue(first.conflicts)
        self.assertTrue(any(item["status"] == "conflict" for item in first.decisions))

    def test_two_sequential_runs_keep_their_own_notes(self) -> None:
        overlap = [
            HatchPiece("green", "Газон", _ring((0, 0), (10, 0), (10, 10), (0, 10))),
            HatchPiece("pavement", "Площадка", _ring((5, 0), (15, 0), (15, 10), (5, 10))),
        ]
        with use_settings(PipelineSettings()):
            _arrange_piece_polygons(overlap)
            first = _arrange_piece_polygons.diagnostics
            _arrange_piece_polygons([])
            second = _arrange_piece_polygons.diagnostics
        self.assertTrue(first.ground_notes)
        self.assertEqual(second.ground_notes, [])

    def test_incompatible_cache_is_not_read_as_a_role(self) -> None:
        payload = {"version": 2, "fills": [["h", "Здания", "", 1, "AB", [[0, 0], [2, 0], [2, 2], [0, 2]], [], "footprint"]]}
        pieces = pieces_from_cache(payload, {"building": ["Здания"]}, "fills")
        self.assertEqual(pieces, [])
        reasons = [item["reason"] for item in pieces_from_cache.diagnostics.decisions]
        self.assertIn("incompatible_cache", reasons)

    def test_metadata_round_trip_keeps_legacy_role(self) -> None:
        record = json.loads(json.dumps({
            "category": "building",
            "building_role": "",
            "dxf_layer": "Старый дом",
        }))
        self.assertEqual(building_admission(record["building_role"], record["category"]), "legacy")
        self.assertTrue(visible_in_underlay(record))
        detail = json.loads(json.dumps({"category": "building", "building_role": "detail"}))
        self.assertFalse(visible_in_underlay(detail))

    def test_missing_required_fixture_fails(self) -> None:
        with self.assertRaises(AssertionError):
            require_corpus_file("tests/fixtures/missing-control.json")

    def test_saved_category_beats_a_wall_word(self) -> None:
        payload = {
            "version": 3,
            "layers": ["Стена газон"],
            "fills": [["h", "Стена газон", "", 1, "G", [[0, 0], [4, 0], [4, 3], [0, 3]], [], ""]],
            "curves": [],
        }
        pieces = pieces_from_cache(payload, {"green": ["Стена газон"]}, "fills")
        self.assertEqual([piece.category for piece in pieces], ["green"])

    def test_junk_token_is_excluded_and_unknown_layer_is_unrecognized(self) -> None:
        payload = {
            "version": 3,
            "layers": ["DEFPOINTS", "Неизвестный"],
            "fills": [
                ["h", "DEFPOINTS", "", 1, "D", [[0, 0], [1, 0], [1, 1], [0, 1]], [], ""],
                ["h", "Неизвестный", "", 1, "U", [[2, 0], [3, 0], [3, 1], [2, 1]], [], ""],
            ],
            "curves": [],
        }
        settings = PipelineSettings(junk_layer_tokens=("DEFPOINTS",))
        with use_settings(settings):
            pieces = pieces_from_cache(payload, {"building": ["Здания"]}, "fills")
        self.assertEqual(pieces, [])
        statuses = {item["status"] for item in pieces_from_cache.diagnostics.decisions}
        self.assertIn("excluded_by_user", statuses)
        self.assertIn("unrecognized", statuses)

    def test_duplicate_fill_is_not_a_second_house(self) -> None:
        ring = _ring((0, 0), (10, 0), (10, 6), (0, 6))
        house = HatchPiece("building", "Здания", ring, handle="A", host_id="insert-a")
        copy = HatchPiece("building", "Здания", ring, handle="B", host_id="insert-a")
        with use_settings(PipelineSettings()):
            _building_polygon_roles([house, copy])
            decisions = list(_building_polygon_roles.diagnostics.decisions)
        self.assertTrue(any(item["status"] == "dropped_duplicate" for item in decisions))

    def test_required_control_fixture_is_present(self) -> None:
        path = require_corpus_file("tests/fixtures/kasimovskaya_control.json")
        self.assertGreater(path.stat().st_size, 1000)
        require_corpus_file("output_dxf/ПЗУ Касимовская 33 (1).dxf")


if __name__ == "__main__":
    unittest.main()
