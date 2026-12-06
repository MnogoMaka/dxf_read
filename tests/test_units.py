from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import ezdxf

from dxf_read.config import PipelineSettings, use_settings
from dxf_read.dxf import (
    _flattened_paths,
    count_layer_objects,
    collect_geometry_cache,
    drawing_to_meters,
    drawing_unit_status,
    export_blender_underlay,
    header_insunits,
    unit_status_for_cache,
    extract_classified_hatches,
    extract_curve_pieces,
    hidden_sheet_copies,
    is_junk_layer,
    pieces_from_cache,
    refine_layer_groups,
    unit_interpretation,
    unit_scale,
    _path_span,
)


def _square(document, layer: str, origin: tuple[float, float], size: float):
    x, y = origin
    document.modelspace().add_lwpolyline(
        [(x, y), (x + size, y), (x + size, y + size), (x, y + size)],
        close=True,
        dxfattribs={"layer": layer},
    )


class UnitScaleTests(unittest.TestCase):
    def test_millimetre_header_scales_regardless_of_segment_lengths(self) -> None:
        self.assertEqual(unit_scale(4, 488.0), 0.001)
        self.assertEqual(unit_scale(4, 1.41), 0.001)
        self.assertEqual(unit_scale(6, 488.0), 1.0)
        self.assertEqual(unit_scale(0, 488.0), 1.0)

    def test_closed_millimetre_square_becomes_one_face(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 4
        _square(document, "Контур", (0.0, 0.0), 59000.0)
        self.assertEqual(drawing_to_meters(document), 0.001)
        pieces = extract_curve_pieces(
            document, {"pavement": ["Контур"]}, lock_groups=True,
        )
        self.assertEqual(len(pieces), 1)
        self.assertAlmostEqual(_path_span(pieces[0].vertices), 59.0, places=3)

    def test_short_millimetre_header_is_converted_to_metres(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 4
        _square(document, "Контур", (0.0, 0.0), 10.0)
        self.assertEqual(drawing_to_meters(document), 0.001)
        with use_settings(PipelineSettings(min_arrangement_area_m2=0.0)):
            pieces = extract_curve_pieces(
                document, {"pavement": ["Контур"]}, lock_groups=True,
            )
        self.assertEqual(len(pieces), 1)
        self.assertAlmostEqual(_path_span(pieces[0].vertices), 0.01, places=3)

    def test_hatch_only_millimetre_drawing_uses_header(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 4
        hatch = document.modelspace().add_hatch(dxfattribs={"layer": "Газон"})
        hatch.set_solid_fill()
        hatch.paths.add_polyline_path([(0, 0), (1000, 0), (1000, 1000), (0, 1000)], is_closed=True)
        self.assertEqual(drawing_to_meters(document), 0.001)
        pieces = extract_classified_hatches(document, {"green": ["Газон"]}, lock_groups=True)
        self.assertEqual(len(pieces), 1)
        self.assertAlmostEqual(_path_span(pieces[0].vertices), 1.0, places=3)

    def test_fill_request_ignores_closed_polyline(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 4
        _square(document, "Контур", (0.0, 0.0), 59000.0)
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "underlay.json"
            result = export_blender_underlay(
                document,
                {"pavement": ["Контур"]},
                json_path=target,
                run_blender=False,
                lock_groups=True,
                geometry_source="fills",
            )
        self.assertEqual(result["layers"], 0)

    def test_counts_use_metres(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 4
        _square(document, "A", (0.0, 0.0), 1000.0)
        _square(document, "B", (900000.0, 0.0), 1000.0)
        counts = count_layer_objects(document, {"pavement": ["A", "B"]})
        self.assertEqual(counts["A"]["curves"], 1)
        self.assertEqual(counts["B"]["curves"], 1)


class PhysicalUnitTests(unittest.TestCase):
    def _span(self, insunits: int, size: float) -> float:
        document = ezdxf.new()
        document.header["$INSUNITS"] = insunits
        _square(document, "Контур", (0.0, 0.0), size)
        pieces = extract_curve_pieces(document, {"pavement": ["Контур"]}, lock_groups=True)
        self.assertEqual(len(pieces), 1)
        return _path_span(pieces[0].vertices)

    def test_one_meter_square_is_the_same_in_four_unit_systems(self) -> None:
        self.assertAlmostEqual(self._span(6, 1.0), 1.0, places=3)
        self.assertAlmostEqual(self._span(4, 1000.0), 1.0, places=3)
        self.assertAlmostEqual(self._span(5, 100.0), 1.0, places=3)
        self.assertAlmostEqual(self._span(2, 1.0 / 0.3048), 1.0, places=3)

    def test_unknown_units_do_not_guess_from_size(self) -> None:
        scale, status = unit_interpretation(0)
        self.assertEqual(scale, 1.0)
        self.assertEqual(status, "unknown")
        self.assertEqual(unit_interpretation(99), (1.0, "unknown"))
        document = ezdxf.new()
        document.header["$INSUNITS"] = 0
        _square(document, "Контур", (0.0, 0.0), 10.0)
        self.assertEqual(drawing_unit_status(document), "unknown")
        self.assertAlmostEqual(self._span(0, 10.0), 10.0, places=3)
        self.assertAlmostEqual(self._span(0, 5000.0), 5000.0, places=3)

    def test_small_millimetre_object_and_large_metre_object(self) -> None:
        self.assertAlmostEqual(self._span(4, 300.0), 0.3, places=3)
        self.assertAlmostEqual(self._span(6, 3000.0), 3000.0, places=3)

    def test_scaled_mirrored_insert_is_converted_once(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 6
        block = document.blocks.new("HOUSE")
        block.add_lwpolyline(
            [(0, 0), (10, 0), (10, 10), (0, 10)],
            close=True,
            dxfattribs={"layer": "Здание"},
        )
        document.modelspace().add_blockref(
            "HOUSE", (100, 0), dxfattribs={"layer": "Здание", "xscale": -2, "yscale": 3},
        )
        pieces = extract_curve_pieces(document, {"building": ["Здание"]}, lock_groups=True)
        self.assertEqual(len(pieces), 1)
        xs = [point[0] for point in pieces[0].vertices]
        ys = [point[1] for point in pieces[0].vertices]
        self.assertAlmostEqual(max(xs) - min(xs), 20.0, places=3)
        self.assertAlmostEqual(max(ys) - min(ys), 30.0, places=3)

    def test_reimport_does_not_scale_meters_again(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 4
        _square(document, "Контур", (0.0, 0.0), 1000.0)
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "underlay.json"
            with use_settings(PipelineSettings(origin_mode="zero")):
                export_blender_underlay(
                    document, {"pavement": ["Контур"]}, json_path=target,
                    run_blender=False, lock_groups=True, geometry_source="curves",
                )
            payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload["units"], "meters")
        xs = [vertex[0] for vertex in payload["layers"][0]["vertices"]]
        self.assertAlmostEqual(max(xs) - min(xs), 1.0, places=3)

    def test_cached_export_keeps_header_units_without_the_drawing(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 6
        hatch = document.modelspace().add_hatch(dxfattribs={"layer": "Газон"})
        hatch.set_solid_fill()
        hatch.paths.add_polyline_path([(0, 0), (10, 0), (10, 10), (0, 10)], is_closed=True)
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            source = folder / "plan.dxf"
            document.saveas(source)
            cached = collect_geometry_cache(document, source)
            self.assertEqual(cached["unit_status"], "header")
            pieces = pieces_from_cache(cached, {"green": ["Газон"]}, "fills")
            target = folder / "underlay.json"
            export_blender_underlay(
                None, {"green": ["Газон"]}, json_path=target, run_blender=False,
                lock_groups=True, prepared_pieces=pieces,
                unit_status=cached["unit_status"], source_label=source,
            )
            payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload["units"], "meters")

    def test_old_cache_reads_units_from_the_dxf_header(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            dxf = folder / "plan.dxf"
            dxf.write_text(
                "0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n",
                encoding="utf-8",
            )
            self.assertEqual(header_insunits(dxf), 6)
            self.assertEqual(unit_status_for_cache({"version": 3}, dxf), "header")
            self.assertEqual(unit_status_for_cache({"unit_status": "unknown"}, dxf), "unknown")
            self.assertEqual(unit_status_for_cache({}, None), "unknown")

    def test_oversized_contour_is_refused_not_junk(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 6
        _square(document, "Контур", (0.0, 0.0), 9000.0)
        with use_settings(PipelineSettings(max_contour_span_m=8000.0)):
            pieces = extract_curve_pieces(document, {"pavement": ["Контур"]}, lock_groups=True)
        self.assertEqual(pieces, [])
        reasons = [item["reason"] for item in extract_curve_pieces.diagnostics.decisions]
        self.assertIn("contour_span_exceeded", reasons)
        self.assertFalse(is_junk_layer("Контур"))


class SheetCopyTests(unittest.TestCase):
    def test_plain_layer_hides_numbered_copies(self) -> None:
        names = ["Газон", "Газон_Ном._пера__2", "Газон_Ном._пера__6"]
        self.assertEqual(hidden_sheet_copies(names), set())
        groups = refine_layer_groups({"green": names[:2]}, names[:2])
        self.assertEqual(set(groups["green"]), set(names[:2]))

    def test_richest_copy_stays_when_no_plain_layer(self) -> None:
        names = ["Газон_Ном._пера__2", "Газон_Ном._пера__6"]
        counts = {"Газон_Ном._пера__2": 10, "Газон_Ном._пера__6": 40}
        self.assertEqual(hidden_sheet_copies(names, counts), set())
        groups = refine_layer_groups({}, names, counts)
        self.assertEqual(set(groups["green"]), set(names))

    def test_flower_beds_become_plantings_and_red_lines_drop(self) -> None:
        groups = refine_layer_groups(
            {
                "green": ["Б_цветники_1", "Леса и газоны", "3 Озел_цветники"],
                "site_boundary": ["Красные линии_4", "Граница участка", "ГПЗУ", "Красные линии ГПЗУ"],
            },
            [
                "Б_цветники_1", "Леса и газоны", "3 Озел_цветники",
                "Красные линии_4", "Граница участка", "ГПЗУ", "Красные линии ГПЗУ",
            ],
        )
        self.assertEqual(
            groups["green"],
            ["3 Озел_цветники", "Б_цветники_1", "Леса и газоны"],
        )
        self.assertNotIn("vegetation", groups)
        self.assertEqual(
            groups["site_boundary"],
            ["ГПЗУ", "Граница участка", "Красные линии ГПЗУ", "Красные линии_4"],
        )
        self.assertTrue(is_junk_layer("Красные линии_4"))
        self.assertFalse(is_junk_layer("Граница участка"))

    def test_safety_zone_drops_only_when_asked_and_rubber_stays(self) -> None:
        from dxf_read.dxf import is_safety_zone_layer, resolve_ground_category

        self.assertTrue(is_safety_zone_layer("Зона безопасности_1"))
        self.assertTrue(is_safety_zone_layer("Зоны безопасности"))
        self.assertFalse(is_safety_zone_layer("Безопасное покрытие"))
        with use_settings(PipelineSettings(omit_safety_zones=False)):
            self.assertEqual(resolve_ground_category("Зона безопасности_1", "pavement"), "pavement")
        with use_settings(PipelineSettings(omit_safety_zones=True)):
            self.assertIsNone(resolve_ground_category("Зона безопасности_1", "pavement"))
            self.assertEqual(resolve_ground_category("Безопасное покрытие", "pavement"), "pavement")

    def test_interior_copy_stays_out_of_automatic_groups(self) -> None:
        name = "Интерьер - Перегородка_Ном._пера__150"
        self.assertTrue(is_junk_layer(name))
        self.assertEqual(refine_layer_groups({"building": [name]})["building"], [name])
        self.assertEqual(refine_layer_groups({}, [name]), {})


def _solid_hatch(document, layer: str, origin: tuple[float, float], size: float):
    x, y = origin
    hatch = document.modelspace().add_hatch(dxfattribs={"layer": layer})
    hatch.set_solid_fill(color=7)
    hatch.paths.add_polyline_path(
        [(x, y), (x + size, y), (x + size, y + size), (x, y + size)],
        is_closed=True,
    )
    return hatch


class BuildSettingTests(unittest.TestCase):
    def test_saved_parse_attaches_layer_zero_fill_to_building(self) -> None:
        payload = {
            "layers": ["Стены", "0"],
            "fills": [
                ["h", "Стены", "", 1, "B", [[0, 0], [10, 0], [10, 10], [0, 10]], []],
                ["h", "0", "", 1, "Z", [[1, 1], [2, 1], [2, 2], [1, 2]], []],
            ],
            "curves": [],
        }
        pieces = pieces_from_cache(payload, {"building": ["Стены"]}, "fills")
        self.assertEqual(len(pieces), 2)
        self.assertTrue(all(piece.category == "building" for piece in pieces))

    def test_saved_parse_leaves_a_distant_layer_zero_fill(self) -> None:
        payload = {
            "layers": ["Стены", "0"],
            "fills": [
                ["h", "Стены", "", 1, "B", [[0, 0], [10, 0], [10, 10], [0, 10]], []],
                ["h", "0", "", 1, "Z", [[100, 100], [101, 100], [101, 101], [100, 101]], []],
            ],
            "curves": [],
        }
        pieces = pieces_from_cache(payload, {"building": ["Стены"]}, "fills")
        self.assertEqual(len(pieces), 1)

    def test_confirmed_layers_still_attach_layer_zero_fill(self) -> None:
        document = ezdxf.new()
        _solid_hatch(document, "Стены", (0.0, 0.0), 10.0)
        _solid_hatch(document, "0", (1.0, 1.0), 1.0)
        pieces = extract_classified_hatches(
            document, {"building": ["Стены"]}, lock_groups=True,
        )
        self.assertEqual(len(pieces), 2)

    def test_scene_scale_is_applied_when_the_underlay_is_written(self) -> None:
        document = ezdxf.new()
        _square(document, "Контур", (0.0, 0.0), 10.0)
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "underlay.json"
            with use_settings(PipelineSettings(scene_scale=2.0, origin_mode="zero")):
                export_blender_underlay(
                    document,
                    {"pavement": ["Контур"]},
                    json_path=target,
                    run_blender=False,
                    lock_groups=True,
                    geometry_source="curves",
                )
            payload = json.loads(target.read_text(encoding="utf-8"))
        xs = [vertex[0] for vertex in payload["layers"][0]["vertices"]]
        self.assertAlmostEqual(max(xs) - min(xs), 20.0, places=2)

    def test_flattening_distance_changes_an_arc(self) -> None:
        document = ezdxf.new()
        arc = document.modelspace().add_arc(
            (0.0, 0.0), radius=10.0, start_angle=0.0, end_angle=90.0,
            dxfattribs={"layer": "Дуга"},
        )
        with use_settings(PipelineSettings(flattening_distance_m=1.0)):
            coarse = _flattened_paths(arc, 1.0)
        with use_settings(PipelineSettings(flattening_distance_m=0.01)):
            fine = _flattened_paths(arc, 1.0)
        self.assertGreater(len(fine[0][0]), len(coarse[0][0]))

class CacheContourTests(unittest.TestCase):
    def test_fill_mode_skips_closed_polyline_without_hatch(self) -> None:
        payload = {
            "layers": ["Контур"],
            "fills": [["p", "Контур", "", 0, "AB", [[0, 0], [10, 0], [10, 10], [0, 10]], []]],
            "curves": [],
        }
        pieces = pieces_from_cache(payload, {"pavement": ["Контур"]}, "fills")
        self.assertEqual(pieces, [])

    def test_hatch_layer_does_not_add_its_polyline(self) -> None:
        payload = {
            "layers": ["Контур"],
            "fills": [
                ["h", "Контур", "", 1, "H1", [[0, 0], [4, 0], [4, 4], [0, 4]], []],
                ["p", "Контур", "", 0, "P1", [[0, 0], [4, 0], [4, 4], [0, 4]], []],
            ],
            "curves": [],
        }
        pieces = pieces_from_cache(payload, {"pavement": ["Контур"]}, "fills")
        self.assertEqual(len(pieces), 1)
        self.assertEqual(pieces[0].handle, "H1")


if __name__ == "__main__":
    unittest.main()
