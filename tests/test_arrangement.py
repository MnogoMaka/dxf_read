from __future__ import annotations

import unittest

from dxf_read.arrangement import _snapped_endpoints, bounded_faces
from dxf_read.config import PipelineSettings, use_settings
from dxf_read.dxf import (
    HatchPiece,
    _curve_pieces_from_segments,
    _keep_compact_copies,
    _layer_by_boundary,
    arrange_hatch_faces_by_layer,
    pieces_from_cache,
    refine_layer_groups,
)


Segment = tuple[tuple[float, float], tuple[float, float], str]


def square(layer: str = "A") -> list[Segment]:
    return [
        ((0.0, 0.0), (1.0, 0.0), layer),
        ((1.0, 0.0), (1.0, 1.0), layer),
        ((1.0, 1.0), (0.0, 1.0), layer),
        ((0.0, 1.0), (0.0, 0.0), layer),
    ]


class BoundedFacesTests(unittest.TestCase):
    def test_closed_square_becomes_one_face(self) -> None:
        faces = bounded_faces(square(), 0.02)
        self.assertEqual(len(faces), 1)
        outer, holes, lengths = faces[0]
        self.assertEqual(len(outer), 4)
        self.assertEqual(holes, [])
        self.assertAlmostEqual(lengths["A"], 4.0)

    def test_crossing_line_splits_face(self) -> None:
        segments = square() + [((0.5, 0.0), (0.5, 1.0), "A")]
        faces = bounded_faces(segments, 0.02)
        self.assertEqual(len(faces), 2)

    def test_near_endpoints_join_by_distance_across_grid_boundary(self) -> None:
        segments: list[Segment] = [
            ((0.0, 0.0), (1.0, 0.0), "A"),
            ((1.0, 0.0), (1.0, 1.0), "A"),
            ((0.989, 1.0), (0.0, 1.0), "A"),
            ((0.0, 1.0), (0.0, 0.0), "A"),
        ]
        self.assertEqual(len(bounded_faces(segments, 0.02)), 1)

    def test_gap_larger_than_tolerance_stays_open(self) -> None:
        segments: list[Segment] = [
            ((0.0, 0.0), (1.0, 0.0), "A"),
            ((1.0, 0.0), (1.0, 1.0), "A"),
            ((0.97, 1.0), (0.0, 1.0), "A"),
            ((0.0, 1.0), (0.0, 0.0), "A"),
        ]
        self.assertEqual(bounded_faces(segments, 0.02), [])

    def test_coincident_boundaries_keep_all_layer_candidates(self) -> None:
        faces = bounded_faces(square("A") + square("B"), 0.02)
        self.assertEqual(len(faces), 1)
        lengths = faces[0][2]
        self.assertAlmostEqual(lengths["A"], 4.0)
        self.assertAlmostEqual(lengths["B"], 4.0)

    def test_coincident_boundary_tie_uses_category_priority(self) -> None:
        lengths = bounded_faces(square("A") + square("B"), 0.02)[0][2]
        chosen = _layer_by_boundary(lengths, {"A": "green", "B": "building"})
        self.assertEqual(chosen, "B")

    def test_hole_boundary_contributes_to_layer_candidates(self) -> None:
        inner: list[Segment] = [
            ((0.25, 0.25), (0.75, 0.25), "B"),
            ((0.75, 0.25), (0.75, 0.75), "B"),
            ((0.75, 0.75), (0.25, 0.75), "B"),
            ((0.25, 0.75), (0.25, 0.25), "B"),
        ]
        faces = bounded_faces(square("A") + inner, 0.02)
        face_with_hole = next(face for face in faces if face[1])
        self.assertAlmostEqual(face_with_hole[2]["A"], 4.0)
        self.assertAlmostEqual(face_with_hole[2]["B"], 2.0)


class ContourArrangementModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.category_by_layer = {"A": "green", "B": "pavement"}

    def category_of(self, layer: str) -> str | None:
        return self.category_by_layer.get(layer)

    def pieces(self, segments: list[Segment], mode: str):
        settings = PipelineSettings(
            contour_snap_tolerance_m=0.02,
            contour_arrangement_mode=mode,
        )
        with use_settings(settings):
            return _curve_pieces_from_segments(
                segments,
                self.category_of,
                self.category_by_layer,
            )[0]

    def test_layer_mode_does_not_close_shape_with_another_layer(self) -> None:
        segments: list[Segment] = [
            ((0.0, 0.0), (1.0, 0.0), "A"),
            ((1.0, 0.0), (1.0, 1.0), "A"),
            ((0.0, 1.0), (0.0, 0.0), "A"),
            ((1.0, 1.0), (0.0, 1.0), "B"),
        ]
        self.assertEqual(self.pieces(segments, "layer"), [])

    def test_combined_mode_can_close_shape_across_layers(self) -> None:
        segments: list[Segment] = [
            ((0.0, 0.0), (1.0, 0.0), "A"),
            ((1.0, 0.0), (1.0, 1.0), "A"),
            ((0.0, 1.0), (0.0, 0.0), "A"),
            ((1.0, 1.0), (0.0, 1.0), "B"),
        ]
        pieces = self.pieces(segments, "combined")
        self.assertEqual(len(pieces), 1)
        self.assertEqual(pieces[0].layer, "A")

    def test_layer_mode_builds_each_closed_layer_independently(self) -> None:
        shifted = [
            ((start[0] + 2.0, start[1]), (end[0] + 2.0, end[1]), "B")
            for start, end, _layer in square("B")
        ]
        pieces = self.pieces(square("A") + shifted, "layer")
        self.assertEqual({piece.layer for piece in pieces}, {"A", "B"})

    def test_cached_segments_use_the_same_layer_mode(self) -> None:
        segments = square("A")
        payload = {
            "layers": ["A"],
            "fills": [],
            "curves": [
                [layer, "", start[0], start[1], end[0], end[1]]
                for start, end, layer in segments
            ],
        }
        settings = PipelineSettings(
            contour_snap_tolerance_m=0.02,
            contour_arrangement_mode="layer",
        )
        with use_settings(settings):
            cached = pieces_from_cache(
                payload,
                {"green": ["A"]},
                "curves",
                {"A": "curves"},
            )
        direct = self.pieces(segments, "layer")
        self.assertEqual([(piece.layer, piece.category) for piece in cached], [
            (piece.layer, piece.category) for piece in direct
        ])


class EndpointSnapTests(unittest.TestCase):
    def test_tolerance_chain_does_not_collapse_to_one_point(self) -> None:
        segments: list[Segment] = [
            ((0.0, 0.0), (0.5, 0.0), "A"),
            ((0.019, 0.0), (0.519, 0.0), "A"),
            ((0.038, 0.0), (0.538, 0.0), "A"),
        ]
        snapped = _snapped_endpoints(segments, 0.02)
        starts = [segment[0][0] for segment in snapped]
        self.assertEqual(len(set(starts)), 2)
        self.assertNotEqual(starts[-1], 0.0)
        for original, result in zip(segments, snapped):
            self.assertGreater(result[1][0] - result[0][0], 0.49)
            self.assertNotEqual(result[0], result[1])


class FenceContourTests(unittest.TestCase):
    def test_open_fence_becomes_a_narrow_obstacle(self) -> None:
        categories = {"F": "fence"}
        with use_settings(PipelineSettings(fence_width_m=0.2)):
            pieces, _skipped = _curve_pieces_from_segments(
                [((0.0, 0.0), (2.0, 0.0), "F")], categories.get, categories,
            )
        self.assertEqual(len(pieces), 1)
        self.assertEqual(pieces[0].category, "fence")
        self.assertAlmostEqual(sum(
            abs(a[0] * b[1] - b[0] * a[1])
            for a, b in zip(pieces[0].vertices, pieces[0].vertices[1:] + pieces[0].vertices[:1])
        ) * 0.5, 0.4)

    def test_closed_fence_is_not_replaced_by_a_filled_face(self) -> None:
        categories = {"F": "fence"}
        with use_settings(PipelineSettings(fence_width_m=0.2)):
            pieces, _skipped = _curve_pieces_from_segments(square("F"), categories.get, categories)
        self.assertEqual(len(pieces), 4)
        self.assertTrue(all(piece.category == "fence" for piece in pieces))

    def test_enabled_omit_does_not_build_a_fence_strip(self) -> None:
        categories = {"Ограды": "fence"}
        with use_settings(PipelineSettings(fence_width_m=0.2, omit_fences=True)):
            pieces, _skipped = _curve_pieces_from_segments(
                [((0.0, 0.0), (2.0, 0.0), "Ограды")], categories.get, categories,
            )
        self.assertEqual(pieces, [])


class SpatialCopyTests(unittest.TestCase):
    def test_independent_distant_clusters_are_preserved(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0.0, 0.0, 10.0)),
            HatchPiece("green", "Газон", _ring(10000.0, 0.0, 10.0)),
        ]
        kept = _keep_compact_copies(pieces, radius=100.0)
        self.assertEqual(len(kept), 2)
        self.assertEqual({piece.vertices[0][0] for piece in kept}, {0.0, 10000.0})

    def test_only_an_exact_duplicate_is_removed(self) -> None:
        first = HatchPiece("green", "Газон", _ring(0.0, 0.0, 10.0))
        duplicate = HatchPiece("green", "Газон", _ring(0.0, 0.0, 10.0), handle="other")
        self.assertEqual(_keep_compact_copies([first, duplicate], radius=100.0), [first])


def _hatch_cache(outer, holes=None) -> dict:
    return {
        "layers": ["Газон"],
        "fills": [["h", "Газон", "", 1, "AB", outer, holes or []]],
        "curves": [],
    }


class HatchContourTests(unittest.TestCase):
    def _pieces(self, payload: dict, source: str, use_fills: bool):
        settings = PipelineSettings(contour_from_fills=use_fills, contour_snap_tolerance_m=0.02)
        with use_settings(settings):
            return pieces_from_cache(payload, {"green": ["Газон"]}, source, {"Газон": source})

    def test_hatch_boundary_is_ignored_until_the_option_is_on(self) -> None:
        payload = _hatch_cache([[0, 0], [10, 0], [10, 10], [0, 10]])
        self.assertEqual(self._pieces(payload, "curves", False), [])

    def test_hatch_boundary_closes_a_contour_face(self) -> None:
        payload = _hatch_cache(
            [[0, 0], [10, 0], [10, 10], [0, 10]],
            [[[4, 4], [6, 4], [6, 6], [4, 6]]],
        )
        pieces = self._pieces(payload, "curves", True)
        self.assertEqual([(piece.layer, piece.category) for piece in pieces], [("Газон", "green")])
        self.assertEqual(len(pieces[0].holes), 1)
        from shapely.geometry import Polygon

        area = Polygon(
            [(point[0], point[1]) for point in pieces[0].vertices],
            [[(point[0], point[1]) for point in hole] for hole in pieces[0].holes],
        ).area
        self.assertAlmostEqual(area, 96.0, places=3)

    def test_fill_mode_stays_a_single_hatch_when_the_option_is_on(self) -> None:
        payload = _hatch_cache([[0, 0], [10, 0], [10, 10], [0, 10]])
        pieces = self._pieces(payload, "fills", True)
        self.assertEqual(len(pieces), 1)
        self.assertEqual(pieces[0].layer, "Газон")


def _ring(x: float, y: float, size: float) -> list[tuple[float, float, float]]:
    return [
        (x, y, 0.0),
        (x + size, y, 0.0),
        (x + size, y + size, 0.0),
        (x, y + size, 0.0),
    ]


def _areas(pieces: list[HatchPiece], cut: bool, omit: bool = False) -> dict[str, float]:
    settings = PipelineSettings(cut_vegetation=cut, omit_symbols=omit)
    with use_settings(settings):
        arranged = arrange_hatch_faces_by_layer(pieces)
        areas: dict[str, float] = {}
        for item in arranged:
            areas[item[2]] = areas.get(item[2], 0.0) + float(item[0].area)
        return areas


class SymbolCutoutTests(unittest.TestCase):
    def test_maf_type_stays_on_top_of_whole_ground(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10), [_ring(4, 4, 2)]),
            HatchPiece("furniture", "Площадки", _ring(4, 4, 2)),
            HatchPiece("pavement", "Дорога", _ring(20, 0, 10)),
            HatchPiece("furniture", "Лавки", _ring(22, 2, 2)),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Газон"], 100.0, places=3)
        self.assertAlmostEqual(areas["Площадки"], 4.0, places=3)
        self.assertAlmostEqual(areas["Дорога"], 100.0, places=3)
        self.assertAlmostEqual(areas["Лавки"], 4.0, places=3)

    def test_overlay_follows_type_not_layer_name(self) -> None:
        named = "Детские площадки"
        as_pavement = _areas([
            HatchPiece("green", "Газон", _ring(0, 0, 10)),
            HatchPiece("pavement", named, _ring(4, 4, 2)),
        ], cut=False)
        as_maf = _areas([
            HatchPiece("green", "Газон", _ring(0, 0, 10), [_ring(4, 4, 2)]),
            HatchPiece("furniture", named, _ring(4, 4, 2)),
        ], cut=False)
        self.assertAlmostEqual(as_pavement["Газон"], 96.0, places=3)
        self.assertAlmostEqual(as_maf["Газон"], 100.0, places=3)
        self.assertAlmostEqual(as_maf[named], 4.0, places=3)

    def test_plain_pavement_still_cuts_ground(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10)),
            HatchPiece("pavement", "Тротуар", _ring(4, 4, 2)),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Газон"], 96.0, places=3)

    def test_plantings_stay_on_top_of_whole_ground(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10), [_ring(4, 4, 2)]),
            HatchPiece("vegetation", "Посадки", _ring(4, 4, 2)),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Газон"], 100.0, places=3)
        self.assertAlmostEqual(areas["Посадки"], 4.0, places=3)

    def test_plantings_cut_ground_when_cutout_is_on(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10)),
            HatchPiece("vegetation", "Посадки", _ring(4, 4, 2)),
        ]
        areas = _areas(pieces, cut=True)
        self.assertAlmostEqual(areas["Газон"], 96.0, places=3)

    def test_ai_maf_type_is_kept_when_layer_name_looks_like_pavement(self) -> None:
        groups = refine_layer_groups(
            {"furniture": ["1 ГП_Площадки МАФ"]},
            ["1 ГП_Площадки МАФ"],
        )
        self.assertEqual(groups["furniture"], ["1 ГП_Площадки МАФ"])
        self.assertNotIn("pavement", groups)

    def test_enabled_cutout_removes_symbol_area_from_ground(self) -> None:
        pieces = [
            HatchPiece("pavement", "Дорога", _ring(0, 0, 10)),
            HatchPiece("furniture", "Лавки", _ring(2, 2, 2)),
        ]
        areas = _areas(pieces, cut=True)
        self.assertAlmostEqual(areas["Дорога"], 96.0, places=3)
        self.assertAlmostEqual(areas["Лавки"], 4.0, places=3)

    def test_omitted_marks_leave_the_drawing_whole(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10), [_ring(4, 4, 2)]),
            HatchPiece("furniture", "Лавки", _ring(4, 4, 2)),
            HatchPiece("vegetation", "Посадки", _ring(1, 1, 1)),
            HatchPiece("pavement", "Площадка", _ring(20, 0, 8)),
            HatchPiece("building", "Здание", _ring(30, 0, 4)),
        ]
        areas = _areas(pieces, cut=True, omit=True)
        self.assertAlmostEqual(areas["Газон"], 100.0, places=3)
        self.assertAlmostEqual(areas["Площадка"], 64.0, places=3)
        self.assertAlmostEqual(areas["Здание"], 16.0, places=3)
        self.assertNotIn("Лавки", areas)
        self.assertNotIn("Посадки", areas)

    def test_omitted_marks_keep_a_playground_typed_as_furniture(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10)),
            HatchPiece("furniture", "Детская площадка", _ring(4, 4, 2)),
            HatchPiece("furniture", "Лавки", _ring(1, 1, 1)),
            HatchPiece("furniture", "Площадка ТБО", _ring(7, 7, 1)),
        ]
        areas = _areas(pieces, cut=False, omit=True)
        self.assertAlmostEqual(areas["Газон"], 100.0, places=3)
        self.assertAlmostEqual(areas["Детская площадка"], 4.0, places=3)
        self.assertNotIn("Лавки", areas)
        self.assertNotIn("Площадка ТБО", areas)

    def test_omitted_marks_still_let_pavement_cut_ground(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10)),
            HatchPiece("pavement", "Тротуар", _ring(4, 4, 2)),
            HatchPiece("furniture", "Лавки", _ring(1, 1, 1)),
        ]
        areas = _areas(pieces, cut=False, omit=True)
        self.assertAlmostEqual(areas["Газон"], 96.0, places=3)
        self.assertAlmostEqual(areas["Тротуар"], 4.0, places=3)
        self.assertNotIn("Лавки", areas)

    def test_half_covered_hole_is_not_filled_completely(self) -> None:
        half_symbol = [(4.0, 4.0, 0.0), (8.0, 4.0, 0.0), (8.0, 6.0, 0.0), (4.0, 6.0, 0.0)]
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10), [_ring(4, 4, 4)]),
            HatchPiece("furniture", "Лавки", half_symbol),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Газон"], 84.0, places=3)

    def test_flower_bed_recorded_as_lawn_does_not_cut_the_ground(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10)),
            HatchPiece("green", "Б_цветники", _ring(4, 4, 2)),
        ]
        from dxf_read.dxf import _prepare_ground_pieces
        prepared = _prepare_ground_pieces(pieces)
        self.assertTrue(all(piece.category == "green" for piece in prepared))
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Газон"], 100.0, places=3)

    def test_small_green_islands_stay_with_the_large_lawn(self) -> None:
        pieces = [
            HatchPiece("green", "Леса и газоны", _ring(0, 0, 10)),
            HatchPiece("green", "Леса и газоны", _ring(20, 0, 2)),
            HatchPiece("green", "Леса и газоны", _ring(40, 0, 20.0 ** 0.5)),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Леса и газоны"], 124.0, places=3)

    def test_equal_green_islands_all_stay(self) -> None:
        pieces = [
            HatchPiece("green", "Леса и газоны", _ring(0, 0, 10)),
            HatchPiece("green", "Леса и газоны", _ring(20, 0, 10)),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Леса и газоны"], 200.0, places=3)

    def test_building_hole_stays_when_symbol_cutout_is_off(self) -> None:
        pieces = [
            HatchPiece("green", "Газон", _ring(0, 0, 10), [_ring(4, 4, 2)]),
            HatchPiece("building", "Здание", _ring(4, 4, 2)),
        ]
        areas = _areas(pieces, cut=False)
        self.assertAlmostEqual(areas["Газон"], 96.0, places=3)
        self.assertAlmostEqual(areas["Здание"], 4.0, places=3)


if __name__ == "__main__":
    unittest.main()
