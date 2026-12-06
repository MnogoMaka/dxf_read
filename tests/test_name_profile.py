"""Профиль имён не подменяет сохранённое назначение и не склеивает разные Xref."""

from __future__ import annotations

import unittest

import ezdxf

from dxf_read.dxf import (
    _fuzzy_layer,
    _resolved_block_layer,
    broad_name_candidates,
    extract_classified_hatches,
    infer_layer_category,
    is_junk_layer,
    normalize_name,
    refine_layer_groups,
    resolve_ground_category,
)


def _category_of(names: dict[str, str]):
    def category_of(layer: str) -> str | None:
        return names.get(layer)
    return category_of


class NameProfileTests(unittest.TestCase):
    def test_two_xrefs_with_one_tail_stay_distinct(self) -> None:
        allowed = {
            normalize_name("ПроектА|Газон"): "ПроектА|Газон",
            normalize_name("ПроектБ|Газон"): "ПроектБ|Газон",
        }
        self.assertIsNone(_fuzzy_layer("Газон", allowed))

    def test_one_xref_tail_still_matches(self) -> None:
        allowed = {normalize_name("ПроектА|Газон"): "ПроектА|Газон"}
        self.assertEqual(_fuzzy_layer("Газон", allowed), "ПроектА|Газон")

    def test_saved_category_beats_a_flower_or_fence_word(self) -> None:
        self.assertEqual(resolve_ground_category("Цветники у дома", "green"), "green")
        self.assertEqual(resolve_ground_category("Ограждение двора", "pavement"), "pavement")

    def test_several_materials_do_not_pick_the_first_word(self) -> None:
        self.assertIsNone(infer_layer_category("Газон асфальт"))

    def test_unknown_name_stays_unassigned(self) -> None:
        self.assertIsNone(infer_layer_category("XYZ-12"))
        self.assertEqual(broad_name_candidates("Заливка GRID"), ["ЗАЛИВ", "GRID"])
        self.assertFalse(is_junk_layer("C-ROAD-ось"))

    def test_renaming_does_not_drop_a_saved_category(self) -> None:
        groups = refine_layer_groups({"green": ["Новый газон"]}, ["Новый газон"])
        self.assertEqual(groups["green"], ["Новый газон"])

    def test_neutral_polyline_is_not_a_building_and_explicit_role_is(self) -> None:
        document = ezdxf.new()
        document.header["$INSUNITS"] = 6
        model = document.modelspace()
        model.add_lwpolyline(
            [(0, 0), (10, 0), (10, 4), (0, 4)],
            close=True,
            dxfattribs={"layer": "Заливка пятна"},
        )
        model.add_lwpolyline(
            [(20, 0), (30, 0), (30, 4), (20, 4)],
            close=True,
            dxfattribs={"layer": "Дорожка"},
        )
        untouched = extract_classified_hatches(
            document, {"building": ["Заливка пятна"]}, lock_groups=True,
        )
        self.assertEqual(untouched, [])
        assigned = extract_classified_hatches(
            document, {"pavement": ["Дорожка"]}, lock_groups=True,
        )
        self.assertEqual(assigned, [])

    def test_named_block_child_does_not_inherit_the_insert(self) -> None:
        category_of = _category_of({"Здания": "building", "0": None})
        self.assertEqual(_resolved_block_layer("Газон", "Здания", category_of)[1], None)
        self.assertEqual(_resolved_block_layer("0", "Здания", category_of)[1], "building")
