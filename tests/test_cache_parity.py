"""Прямое чтение и кэш дают одну геометрию. Старая схема кэша не используется."""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path

import ezdxf

from dxf_read.config import PipelineSettings, use_settings
from dxf_read.dxf import (
    GEOMETRY_CACHE_VERSION,
    _cache_settings,
    _file_stamp,
    arrange_hatch_faces_by_layer,
    collect_geometry_cache,
    extract_classified_hatches,
    load_geometry_cache,
    pieces_from_cache,
)


def _polygons(geometry) -> list:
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


def _signature(arranged) -> list[tuple]:
    rows = []
    for item in arranged:
        for polygon in _polygons(item[0]):
            rows.append((
                item[1], item[2], item[3],
                round(polygon.area, 4),
                len(list(polygon.interiors)),
                tuple(round(value, 3) for value in polygon.bounds),
            ))
    return sorted(rows)


def _rect(owner, layer: str, x: float, y: float, width: float, height: float) -> None:
    hatch = owner.add_hatch(dxfattribs={"layer": layer})
    hatch.paths.add_polyline_path(
        [(x, y), (x + width, y), (x + width, y + height), (x, y + height)],
        is_closed=True,
    )


def _saved(document, folder: Path) -> Path:
    source = folder / "sample.dxf"
    document.saveas(source)
    return source


def _sample_drawing():
    document = ezdxf.new("R2010")
    document.header["$INSUNITS"] = 0
    house = document.blocks.new("HOUSE")
    _rect(house, "Здание", 0, 0, 10, 6)
    _rect(house, "A-HATCH-WALL", 1, 1, 3, 1)
    model = document.modelspace()
    model.add_blockref("HOUSE", (0, 0), dxfattribs={"layer": "Дома"})
    model.add_blockref("HOUSE", (30, 0), dxfattribs={"layer": "Дома"})
    _rect(model, "Тротуар", 0, 20, 20, 20)
    _rect(model, "Газон", 4, 24, 4, 4)
    _rect(model, "Дорожка", 0, 40, 12, 1)
    _rect(model, "Газон", 0, 38, 12, 6)
    return document


GROUPS = {
    "building": ["Здание", "A-HATCH-WALL", "Дома"],
    "pavement": ["Тротуар", "Дорожка"],
    "green": ["Газон"],
}


class CacheParityTests(unittest.TestCase):
    def test_direct_read_and_cache_match(self) -> None:
        document = _sample_drawing()
        with tempfile.TemporaryDirectory() as raw, use_settings(PipelineSettings()):
            cached = collect_geometry_cache(document, _saved(document, Path(raw)))
            from_cache = arrange_hatch_faces_by_layer(pieces_from_cache(cached, GROUPS, "fills"))
            from_file = arrange_hatch_faces_by_layer(extract_classified_hatches(document, GROUPS, lock_groups=True))
        self.assertEqual(cached["version"], 3)
        self.assertEqual(cached["version"], GEOMETRY_CACHE_VERSION)
        self.assertTrue(all(len(row) == 8 for row in cached["fills"]))
        self.assertEqual(_signature(from_cache), _signature(from_file))
        for arranged in (from_cache, from_file):
            roles = {item[3] for item in arranged if item[2] == "A-HATCH-WALL"}
            self.assertEqual(roles, {"detail"})
            footprints = [
                polygon for item in arranged if item[1] == "building" and item[3] == "footprint"
                for polygon in _polygons(item[0])
            ]
            self.assertEqual(len(footprints), 2)
            self.assertTrue(all(abs(polygon.area - 60.0) < 0.1 for polygon in footprints))
        for category in ("building", "green", "pavement"):
            left = [polygon for item in from_cache if item[1] == category for polygon in _polygons(item[0])]
            right = [polygon for item in from_file if item[1] == category for polygon in _polygons(item[0])]
            if not left and not right:
                continue
            from shapely.ops import unary_union
            gap = unary_union(left).symmetric_difference(unary_union(right)).area
            self.assertLess(gap, 1e-6)

    def test_old_cache_is_rejected_before_use(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            source = folder / "probe.dxf"
            source.write_text("probe", encoding="utf-8")
            payload = {
                "version": 2,
                "stamp": _file_stamp(source),
                "settings": _cache_settings(),
                "layers": [],
                "fills": [],
                "curves": [],
            }
            path = folder / f"{source.stem}_geometry_cache.json.gz"
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with use_settings(PipelineSettings()):
                self.assertIsNone(load_geometry_cache(folder, source))
            payload["version"] = GEOMETRY_CACHE_VERSION
            payload["stamp"] = _file_stamp(source)
            with gzip.open(path, "wt", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with use_settings(PipelineSettings()):
                self.assertIsNotNone(load_geometry_cache(folder, source))
                payload["settings"] = {"flattening_distance_m": 9.0, "max_contour_span_m": 1.0}
                with gzip.open(path, "wt", encoding="utf-8") as handle:
                    json.dump(payload, handle)
                self.assertIsNone(load_geometry_cache(folder, source))

    def test_blank_cached_host_is_not_replaced_by_the_layer(self) -> None:
        payload = {
            "version": GEOMETRY_CACHE_VERSION,
            "layers": ["Здания", "A-HATCH-WALL"],
            "fills": [
                ["h", "Здания", "Дома", 1, "h1", [[0, 0], [10, 0], [10, 6], [0, 6]], [], ""],
                ["h", "A-HATCH-WALL", "Дома", 1, "h2", [[1, 1], [4, 1], [4, 2], [1, 2]], [], ""],
            ],
            "curves": [],
        }
        pieces = pieces_from_cache(payload, {"building": ["Здания", "A-HATCH-WALL", "Дома"]}, "fills")
        self.assertTrue(pieces)
        self.assertTrue(all(piece.host_id == "" for piece in pieces))

    def test_versioned_payload_with_the_old_schema_is_not_read(self) -> None:
        payload = {"version": 2, "layers": ["Газон"], "fills": [["h", "Газон", "", 1, "AB", [[0, 0], [2, 0], [2, 2], [0, 2]], []]]}
        self.assertEqual(pieces_from_cache(payload, {"green": ["Газон"]}, "fills"), [])

    def test_layer_mode_does_not_reuse_the_other_geometry(self) -> None:
        document = _sample_drawing()
        with tempfile.TemporaryDirectory() as raw, use_settings(PipelineSettings()):
            cached = collect_geometry_cache(document, _saved(document, Path(raw)))
            fills = pieces_from_cache(cached, GROUPS, "fills", {"Дорожка": "curves"})
            curves = pieces_from_cache(cached, GROUPS, "curves", {"Тротуар": "fills"})
        self.assertTrue(any(piece.layer == "Газон" for piece in fills))
        self.assertFalse(any(piece.layer == "Дорожка" for piece in fills))
        self.assertTrue(any(piece.layer == "Тротуар" for piece in curves))
        self.assertFalse(any(piece.layer == "Газон" for piece in curves))

    def test_geometry_modes_do_not_let_walls_become_foundations(self) -> None:
        from dxf_read.building_contract import visible_in_underlay

        document = _sample_drawing()
        with tempfile.TemporaryDirectory() as raw, use_settings(PipelineSettings()):
            cached = collect_geometry_cache(document, _saved(document, Path(raw)))
            for mode in ("fills", "curves", "both"):
                arranged = arrange_hatch_faces_by_layer(pieces_from_cache(cached, GROUPS, mode))
                for item in arranged:
                    if item[1] != "building":
                        continue
                    record = {"category": item[1], "building_role": item[3]}
                    if item[2] == "A-HATCH-WALL":
                        self.assertFalse(visible_in_underlay(record))
                    elif visible_in_underlay(record):
                        self.assertEqual(item[3], "footprint")
        with tempfile.TemporaryDirectory() as raw, use_settings(PipelineSettings(contour_from_fills=True)):
            cached = collect_geometry_cache(document, _saved(document, Path(raw)))
            arranged = arrange_hatch_faces_by_layer(pieces_from_cache(cached, GROUPS, "curves"))
            visible = [
                item for item in arranged
                if item[1] == "building" and visible_in_underlay({"category": item[1], "building_role": item[3]})
            ]
            self.assertTrue(visible)
            self.assertTrue(all(item[3] == "footprint" and item[2] != "A-HATCH-WALL" for item in visible))

    def test_exported_json_keeps_walls_out_of_the_mesh(self) -> None:
        from dxf_read.dxf import export_blender_underlay

        document = _sample_drawing()
        with tempfile.TemporaryDirectory() as raw, use_settings(PipelineSettings()):
            folder = Path(raw)
            cached = collect_geometry_cache(document, _saved(document, folder))
            pieces = pieces_from_cache(cached, GROUPS, "fills")
            export_blender_underlay(
                None, GROUPS, json_path=folder / "underlay.json", run_blender=False,
                prepared_pieces=pieces, source_label="sample.dxf",
            )
            payload = json.loads((folder / "underlay.json").read_text(encoding="utf-8"))
        visible = {item["dxf_layer"]: item for item in payload["layers"]}
        hidden = {item["dxf_layer"]: item for item in payload["diagnostic_buildings"]}
        self.assertIn("Здание", visible)
        self.assertNotIn("A-HATCH-WALL", visible)
        self.assertEqual(hidden["A-HATCH-WALL"]["building_role"], "detail")
        self.assertNotIn("vertices", hidden["A-HATCH-WALL"])
        house = visible["Здание"]
        self.assertEqual(sum(house["polygon_faces"]), len(house["faces"]))
        self.assertAlmostEqual(sum(house["polygon_areas"]), 120.0, places=2)


if __name__ == "__main__":
    unittest.main()
