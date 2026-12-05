"""Наблюдение за ручными правками во время ответа. Откат — этап 5.2."""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat_harness import load_scene_chat


scene_chat = load_scene_chat()
scene_changes = sys.modules["dwgreader_underlay.scene_changes"]


class _Vec:
    def __init__(self, *values: float) -> None:
        self.values = values

    def __iter__(self):
        return iter(self.values)


class _Matrix:
    def __init__(self, x: float = 0.0) -> None:
        self.rows = (
            _Vec(x, 0.0, 0.0, 0.0),
            _Vec(0.0, 1.0, 0.0, 0.0),
            _Vec(0.0, 0.0, 1.0, 0.0),
            _Vec(0.0, 0.0, 0.0, 1.0),
        )

    def __iter__(self):
        return iter(self.rows)


class _Vertex:
    def __init__(self, point: tuple) -> None:
        self.co = _Vec(*point)


class _Mesh:
    def __init__(self, coords: list[tuple]) -> None:
        self.vertices = [_Vertex(point) for point in coords]
        self.edges = []
        self.polygons = []


class _Obj:
    def __init__(self, uid: int, name: str, x: float = 0.0, mesh: _Mesh | None = None) -> None:
        self.session_uid = uid
        self.name = name
        self.type = "MESH" if mesh is not None else "EMPTY"
        self.matrix_world = _Matrix(x)
        self.hide_viewport = False
        self.hide_render = False
        self.users_collection = []
        self.data = mesh
        self.material_slots = []
        self.modifiers = []


class _Scene:
    def __init__(self, objects: list) -> None:
        self.objects = objects
        self._props: dict = {}
        self.name = "A"

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __setitem__(self, key, value) -> None:
        self._props[key] = value

    def keys(self):
        return self._props.keys()


def _triangle() -> _Mesh:
    return _Mesh([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)])


class WatchTests(unittest.TestCase):
    def setUp(self) -> None:
        scene_chat._JOB["id"] = 7
        scene_chat._JOB["active"] = True
        scene_chat._JOB["done"] = False
        scene_chat._TOOL_ACTIVE = False
        scene_chat._OBSERVED["stamp"] = None
        scene_chat._OBSERVED["deep"] = {}
        scene_chat._OBSERVED["resync"] = False
        scene_chat._OBSERVED["partial"] = ""
        scene_changes._PENDING["conflict"] = False
        scene_changes._PENDING["manual"] = set()
        scene_changes._PENDING["partial"] = ""
        self.bpy = scene_chat.bpy
        self.bpy.data = types.SimpleNamespace(filepath="one.blend", scenes=[])

    def _show(self, scene: _Scene) -> None:
        self.bpy.context = types.SimpleNamespace(scene=scene)
        self.bpy.data.scenes = [scene]

    def test_cheap_map_ignores_a_vertex_slide(self) -> None:
        mesh = _triangle()
        obj = _Obj(7, "Куб", mesh=mesh)
        before = scene_chat._cheap_stamp(obj)
        mesh.vertices[0].co = _Vec(0.4, 0.2, 0.0)
        self.assertEqual(scene_chat._cheap_stamp(obj), before)
        obj.name = "Шар"
        self.assertNotEqual(scene_chat._cheap_stamp(obj), before)
        obj.name = "Куб"
        obj.hide_viewport = True
        self.assertNotEqual(scene_chat._cheap_stamp(obj), before)
        obj.hide_viewport = False
        obj.material_slots = [types.SimpleNamespace(material=types.SimpleNamespace(name="Красный"))]
        self.assertEqual(scene_chat._cheap_stamp(obj)[8], ("Красный",))
        obj.material_slots = []
        obj.modifiers = [types.SimpleNamespace(name="Subsurf", show_viewport=False, show_render=True)]
        self.assertEqual(scene_chat._cheap_stamp(obj)[9], (("Subsurf", False, True),))
        obj.modifiers = []
        mesh.polygons.append(types.SimpleNamespace(vertices=(0, 1, 2)))
        self.assertNotEqual(scene_chat._cheap_stamp(obj)[7], before[7])

    def test_observe_marks_only_the_changed_object(self) -> None:
        kept = _Obj(1, "Стена", mesh=_triangle())
        moved = _Obj(7, "Куб", mesh=_triangle())
        scene = _Scene([kept, moved])
        self._show(scene)
        scene_chat._observe_scene()
        moved.matrix_world = _Matrix(3.0)
        scene_chat._observe_scene()
        self.assertEqual(scene_changes._PENDING["manual"], {7})
        self.assertTrue(scene_changes._PENDING["conflict"])

    def test_mark_without_uids_stays_global(self) -> None:
        scene_changes.mark_user_conflict()
        self.assertTrue(scene_changes._PENDING["conflict"])
        self.assertEqual(scene_changes._PENDING["manual"], set())

    def test_own_command_is_not_a_user_edit(self) -> None:
        obj = _Obj(7, "Куб", mesh=_triangle())
        scene = _Scene([obj])
        self._show(scene)
        scene_chat._observe_scene()
        scene_chat._note_tool_start(7)
        obj.matrix_world = _Matrix(4.0)
        scene_chat._note_tool_done(7)
        self.assertEqual(scene_changes._PENDING["manual"], set())
        self.assertFalse(scene_changes._PENDING["conflict"])
        scene_chat._observe_scene()
        self.assertEqual(scene_changes._PENDING["manual"], set())

    def test_vertex_edit_during_command_is_marked(self) -> None:
        edited = _Obj(7, "Куб", mesh=_triangle())
        commanded = _Obj(8, "Стена", mesh=_triangle())
        scene = _Scene([edited, commanded])
        self._show(scene)
        scene_chat._note_tool_start(7)
        walked: list[int] = []
        real = scene_changes._mesh_stamp

        def spy(obj, cache=None):
            walked.append(int(obj.session_uid))
            return real(obj, cache)

        scene_changes._mesh_stamp = spy
        scene_chat_changes = scene_chat.scene_changes
        scene_chat_changes._mesh_stamp = spy
        try:
            edited.data.vertices[0].co = _Vec(0.5, 0.0, 0.0)
            commanded.matrix_world = _Matrix(2.0)
            scene_chat._note_tool_done(7)
        finally:
            scene_changes._mesh_stamp = real
            scene_chat_changes._mesh_stamp = real
        self.assertIn(7, scene_changes._PENDING["manual"])
        self.assertNotIn(8, scene_changes._PENDING["manual"])
        self.assertIn(7, walked)
        self.assertNotIn(8, walked)

    def test_large_scene_skips_deep_watch(self) -> None:
        scene = _Scene([_Obj(index, f"O{index}", mesh=_triangle()) for index in range(scene_chat.DEEP_OBJECTS + 1)])
        self._show(scene)
        walked: list[int] = []

        def spy(obj, cache=None):
            walked.append(int(obj.session_uid))
            return None

        real = scene_changes._mesh_stamp
        scene_changes._mesh_stamp = spy
        scene_chat.scene_changes._mesh_stamp = spy
        try:
            scene_chat._note_tool_start(7)
        finally:
            scene_changes._mesh_stamp = real
            scene_chat.scene_changes._mesh_stamp = real
        self.assertEqual(walked, [])
        self.assertEqual(scene_changes._PENDING["partial"], scene_chat._PARTIAL_WATCH)
        self.assertEqual(scene_chat._OBSERVED["deep"], {})

    def test_huge_mesh_is_not_walked(self) -> None:
        class _LongVerts:
            def __len__(self) -> int:
                return scene_chat.DEEP_VERTS + 1

        huge = _Obj(1, "Город", mesh=_triangle())
        huge.data.vertices = _LongVerts()
        small = _Obj(2, "Куб", mesh=_triangle())
        scene = _Scene([huge, small])
        self._show(scene)
        walked: list[int] = []
        real = scene_changes._mesh_stamp

        def spy(obj, cache=None):
            walked.append(int(obj.session_uid))
            return real(obj, cache)

        scene_changes._mesh_stamp = spy
        scene_chat.scene_changes._mesh_stamp = spy
        try:
            scene_chat._note_tool_start(7)
        finally:
            scene_changes._mesh_stamp = real
            scene_chat.scene_changes._mesh_stamp = real
        self.assertEqual(walked, [2])
        self.assertEqual(scene_changes._PENDING["partial"], scene_chat._PARTIAL_WATCH)


if __name__ == "__main__":
    unittest.main()
