"""Число объектов и расстояние не удаляют участок. Точный дубликат требует происхождения."""

from __future__ import annotations

import unittest

from dxf_read.dxf import HatchPiece, _begin_run, _keep_compact_copies, hidden_sheet_copies, sheet_copy_candidates


def _ring(x: float, y: float, size: float) -> list[tuple[float, float, float]]:
    return [
        (x, y, 0.0),
        (x + size, y, 0.0),
        (x + size, y + size, 0.0),
        (x, y + size, 0.0),
    ]


class SheetRetentionTests(unittest.TestCase):
    def test_small_independent_site_is_not_dropped_by_count(self) -> None:
        names = ["Основной", "Малый участок"]
        self.assertEqual(hidden_sheet_copies(names, {"Основной": 100, "Малый участок": 4}), set())

    def test_moved_identical_houses_both_stay(self) -> None:
        pieces = [
            HatchPiece("building", "Здания", _ring(0, 0, 10), host_id="a"),
            HatchPiece("building", "Здания", _ring(500, 0, 10), host_id="b"),
        ]
        self.assertEqual(len(_keep_compact_copies(pieces, radius=200.0)), 2)

    def test_distance_threshold_does_not_drop_either_side(self) -> None:
        near = [
            HatchPiece("green", "Газон", _ring(0, 0, 5)),
            HatchPiece("green", "Газон", _ring(199, 0, 5)),
        ]
        far = [
            HatchPiece("green", "Газон", _ring(0, 0, 5)),
            HatchPiece("green", "Газон", _ring(201, 0, 5)),
        ]
        self.assertEqual(len(_keep_compact_copies(near, 200.0)), 2)
        self.assertEqual(len(_keep_compact_copies(far, 200.0)), 2)

    def test_suffix_with_different_geometry_stays(self) -> None:
        names = ["Газон", "Газон_Ном._пера__2"]
        self.assertEqual(hidden_sheet_copies(names), set())
        self.assertTrue(any(item["reason"] == "sheet_suffix_beside_plain" for item in sheet_copy_candidates(names)))

    def test_exact_duplicate_keeps_both_handles(self) -> None:
        first = HatchPiece("green", "Газон", _ring(0, 0, 10), handle="A", host_id="same")
        copy = HatchPiece("green", "Газон", _ring(0, 0, 10), handle="B", host_id="same")
        _begin_run()
        kept = _keep_compact_copies([first, copy], 50.0)
        self.assertEqual(kept, [first])
        self.assertEqual(first.source_handles, ["A", "B"])

    def test_same_contour_from_another_origin_is_a_conflict(self) -> None:
        first = HatchPiece("building", "Здания", _ring(0, 0, 10), handle="A", host_id="stage-1")
        other = HatchPiece("building", "Здания", _ring(0, 0, 10), handle="B", host_id="stage-2")
        _begin_run()
        kept = _keep_compact_copies([first, other], 50.0)
        self.assertEqual(len(kept), 2)
        from dxf_read.dxf import _building_polygon_roles
        reasons = [item["reason"] for item in _building_polygon_roles.diagnostics.decisions]
        self.assertIn("same_contour_different_origin", reasons)

    def test_repeated_run_is_stable(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 8), host_id="a"),
            HatchPiece("green", "Газон", _ring(300, 0, 3), host_id="b"),
        ]
        first = [(piece.host_id, piece.vertices[0]) for piece in _keep_compact_copies(pieces, 200.0)]
        second = [(piece.host_id, piece.vertices[0]) for piece in _keep_compact_copies(pieces, 200.0)]
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
