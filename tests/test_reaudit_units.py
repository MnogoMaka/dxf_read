"""Юнит-регрессии повторного аудита: Q5 (diff), Q3 (legacy-точки), Q8A (cluster_boxes).

Запуск: .venv\\Scripts\\python.exe -m unittest tests.test_reaudit_units -v
Реальная геометрия Blender проверяется отдельно в tests/blender_reaudit.py.
"""

from __future__ import annotations

import importlib.util
import random
import sys
import tracemalloc
import types
import unittest
from pathlib import Path

ADDON = Path(__file__).resolve().parents[1] / "blender_addon" / "dwgreader_underlay"
sys.path.insert(0, str(ADDON))

from placement_math import cluster_boxes


def _load_scene_changes():
    if "bpy" not in sys.modules or not hasattr(sys.modules["bpy"], "types"):
        bpy = types.ModuleType("bpy")
        bpy.types = types.ModuleType("bpy.types")
        bpy.props = types.ModuleType("bpy.props")
        bpy.app = types.ModuleType("bpy.app")
        bpy.data = types.SimpleNamespace(objects=[])
        bpy.context = types.SimpleNamespace(scene=None, view_layer=None)
        sys.modules.setdefault("bpy", bpy)
        sys.modules.setdefault("bpy.types", bpy.types)
        sys.modules.setdefault("bpy.props", bpy.props)
        sys.modules.setdefault("bpy.app", bpy.app)
    package = sys.modules.get("dwgreader_underlay")
    if package is None:
        package = types.ModuleType("dwgreader_underlay")
        package.__path__ = [str(ADDON)]
        package.__package__ = "dwgreader_underlay"
        sys.modules["dwgreader_underlay"] = package
    name = "dwgreader_underlay.scene_changes"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ADDON / "scene_changes.py")
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "dwgreader_underlay"
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


scene_changes = _load_scene_changes()


def _groups(groups: list[list[int]]) -> list[tuple[int, ...]]:
    return sorted(tuple(group) for group in groups)


def _pairwise(boxes, gap):
    """Эталон O(n^2): точные расстояния между прямоугольниками, транзитивное объединение."""
    parent = list(range(len(boxes)))

    def find(item):
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    limit = gap * gap
    for left in range(len(boxes)):
        ax0, ay0, ax1, ay1 = boxes[left]
        for right in range(left + 1, len(boxes)):
            bx0, by0, bx1, by1 = boxes[right]
            dx = max(ax0 - bx1, bx0 - ax1, 0.0)
            dy = max(ay0 - by1, by0 - ay1, 0.0)
            if dx * dx + dy * dy <= limit:
                parent[find(right)] = find(left)
    groups: dict[int, list[int]] = {}
    for index in range(len(boxes)):
        groups.setdefault(find(index), []).append(index)
    return sorted(groups.values(), key=lambda group: min(boxes[index][0] for index in group))


class ClusterBoxesReference(unittest.TestCase):
    def test_random_small_sets_match_bruteforce(self):
        for seed in (1, 7, 42, 2026):
            rng = random.Random(seed)
            for gap in (0.0, 1.0, 200.0):
                boxes = []
                for _ in range(60):
                    x = rng.uniform(-500.0, 500.0)
                    y = rng.uniform(-500.0, 500.0)
                    w = rng.uniform(0.5, 40.0)
                    h = rng.uniform(0.5, 40.0)
                    boxes.append((x, y, x + w, y + h))
                self.assertEqual(
                    _groups(cluster_boxes(boxes, gap)),
                    _groups(_pairwise(boxes, gap)),
                    f"seed={seed} gap={gap}",
                )

    def test_mixed_large_and_small_match_bruteforce(self):
        rng = random.Random(5)
        boxes = [(0.0, 0.0, 300.0, 300.0), (-1000.0, -50.0, 1000.0, -45.0)]
        for _ in range(80):
            x = rng.uniform(-50.0, 350.0)
            y = rng.uniform(-50.0, 350.0)
            boxes.append((x, y, x + rng.uniform(1.0, 10.0), y + rng.uniform(1.0, 10.0)))
        for gap in (0.0, 1.0, 25.0):
            self.assertEqual(
                _groups(cluster_boxes(boxes, gap)),
                _groups(_pairwise(boxes, gap)),
                f"gap={gap}",
            )

    def test_dense_overlap_single_group(self):
        boxes = [(float(i) * 0.5, float(i) * 0.5, float(i) * 0.5 + 10.0, float(i) * 0.5 + 10.0) for i in range(120)]
        self.assertEqual(cluster_boxes(boxes, 1.0), [list(range(120))])

    def test_vertical_row_stays_one_group(self):
        boxes = [(0.0, float(i) * 3.0, 2.0, float(i) * 3.0 + 2.0) for i in range(800)]
        self.assertEqual(cluster_boxes(boxes, 1.0), [list(range(800))])
        self.assertEqual(_groups(cluster_boxes(boxes, 1.0)), _groups(_pairwise(boxes, 1.0)))

    def test_deterministic_order(self):
        rng = random.Random(11)
        boxes = []
        for _ in range(50):
            x = rng.uniform(-100.0, 100.0)
            y = rng.uniform(-100.0, 100.0)
            boxes.append((x, y, x + 5.0, y + 5.0))
        first = cluster_boxes(boxes, 2.0)
        reversed_boxes = list(reversed(boxes))
        second = cluster_boxes(reversed_boxes, 2.0)
        self.assertEqual(first, cluster_boxes(boxes, 2.0))
        partition_first = sorted((frozenset(boxes[i] for i in group) for group in first), key=lambda part: sorted(part))
        partition_second = sorted((frozenset(reversed_boxes[i] for i in group) for group in second), key=lambda part: sorted(part))
        self.assertEqual(partition_first, partition_second)

    def test_single_huge_box_memory_bounded(self):
        tracemalloc.start()
        try:
            groups = cluster_boxes([(0.0, 0.0, 300.0, 300.0)], 1.0)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(groups, [[0]])
        self.assertLess(peak, 4 * 1024 * 1024, f"пик памяти {peak / 1024 / 1024:.1f} МиБ на один bbox 300x300")

    def test_gap_zero_touching_only(self):
        boxes = [(0.0, 0.0, 1.0, 1.0), (1.0, 0.0, 2.0, 1.0), (2.5, 0.0, 3.5, 1.0)]
        self.assertEqual(_groups(cluster_boxes(boxes, 0.0)), [(0, 1), (2,)])


class SnapshotDiffRegression(unittest.TestCase):
    def test_camera_removed_detected(self):
        before = {"objects": {}, "camera": "Cam", "camera_uid": 1}
        after = {"objects": {}, "camera": "", "camera_uid": 0}
        changes = scene_changes.diff_snapshots(before, after)
        self.assertFalse(scene_changes.is_empty(changes))
        self.assertEqual(changes["camera"], scene_changes._CAMERA_REMOVED)
        self.assertIn("камера", scene_changes.headline(changes))

    def test_camera_assigned_detected(self):
        before = {"objects": {}, "camera": ""}
        after = {"objects": {}, "camera": "Cam"}
        changes = scene_changes.diff_snapshots(before, after)
        self.assertEqual(changes["camera"], "Cam")

    def test_topology_change_with_same_vertices_detected(self):
        coords = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0)]
        left = {"mesh": {"hash": 7, "verts": 4, "coords": coords, "topo": (4, 2, 111)}}
        right = {"mesh": {"hash": 7, "verts": 4, "coords": coords, "topo": (4, 1, 222)}}
        self.assertFalse(scene_changes._same_value("mesh", left["mesh"], right["mesh"]))

    def test_legacy_mesh_stamps_without_topo_compatible(self):
        left = {"hash": 7, "verts": 4, "coords": [(0.0, 0.0, 0.0)]}
        right = {"hash": 7, "verts": 4, "coords": [(0.0, 0.0, 0.0)]}
        self.assertTrue(scene_changes._same_value("mesh", left, right))


class RevertSafetyRegression(unittest.TestCase):
    def setUp(self):
        scene_changes._CHECKPOINTS.clear()

    def tearDown(self):
        scene_changes._CHECKPOINTS.clear()

    def test_legacy_checkpoint_without_after_refused(self):
        scene_changes._CHECKPOINTS["legacy"] = {
            "before": {"objects": {}},
            "token": "legacy",
            "scene": object(),
            "conflict": False,
        }
        result = scene_changes.revert("legacy", object())
        self.assertEqual(result.status, "partial")
        self.assertIn("legacy", scene_changes._CHECKPOINTS)

    def test_conflict_checkpoint_kept(self):
        scene_changes._CHECKPOINTS["busy"] = {
            "before": {"objects": {}},
            "after": {"objects": {}},
            "token": "busy",
            "scene": object(),
            "conflict": True,
        }
        result = scene_changes.revert("busy", object())
        self.assertEqual(result.status, "partial")
        self.assertIn("busy", scene_changes._CHECKPOINTS)

    def test_missing_checkpoint_reported(self):
        result = scene_changes.revert("absent", object())
        self.assertEqual(result.status, "missing")


class _FakeVertex:
    def __init__(self, co):
        self.co = co


class _FakeMesh:
    def __init__(self, coords):
        self.vertices = [_FakeVertex(co) for co in coords]
        self.edges = []
        self.polygons = []
        self.pointer = 12345

    def as_pointer(self):
        return self.pointer


class _FakeObject:
    type = "MESH"

    def __init__(self, mesh):
        self.data = mesh


class MeshCacheRegression(unittest.TestCase):
    def test_shared_mesh_walked_once_per_capture(self):
        mesh = _FakeMesh([(float(i), 0.0, 0.0) for i in range(50)])
        obj = _FakeObject(mesh)
        cache: dict = {}
        first = scene_changes._mesh_stamp(obj, cache)
        for _ in range(299):
            again = scene_changes._mesh_stamp(obj, cache)
            self.assertIs(again, first)
        self.assertEqual(cache.get("mesh_walks"), 1)

    def test_large_mesh_hashes_a_sample(self):
        class _Counted:
            def __init__(self) -> None:
                self.reads = 0
                self._items = [_FakeVertex((float(index), 0.0, 0.0)) for index in range(2001)]

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, index: int):
                self.reads += 1
                return self._items[index]

            def __iter__(self):
                raise AssertionError("полный обход вершин")

        mesh = _FakeMesh([])
        mesh.vertices = _Counted()
        stamp = scene_changes._mesh_stamp(_FakeObject(mesh), None)
        self.assertTrue(stamp["sampled"])
        self.assertIsNone(stamp["coords"])
        self.assertLessEqual(mesh.vertices.reads, scene_changes._MESH_SAMPLE)

    def test_new_capture_walks_again(self):
        mesh = _FakeMesh([(0.0, 0.0, 0.0)])
        obj = _FakeObject(mesh)
        scene_changes._mesh_stamp(obj, {})
        cache: dict = {}
        scene_changes._mesh_stamp(obj, cache)
        self.assertEqual(cache.get("mesh_walks"), 1)


if __name__ == "__main__":
    unittest.main()