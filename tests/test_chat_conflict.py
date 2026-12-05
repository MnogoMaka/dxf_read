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
        scene_chat._OBSERVED["at"] = 0.0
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


class _Point:
    def __init__(self, x: float, y: float = 0.0, z: float = 0.0) -> None:
        self.x = x
        self.y = y
        self.z = z

    def __iter__(self):
        yield self.x
        yield self.y
        yield self.z


class _World:
    def __init__(self, x: float = 0.0) -> None:
        self.translation = _Point(x)
        self.rows = ((x, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0), (0.0, 0.0, 1.0, 0.0), (0.0, 0.0, 0.0, 1.0))

    def __iter__(self):
        return iter(self.rows)

    def to_euler(self):
        return (0.0, 0.0, 0.0)

    def to_scale(self):
        return (1.0, 1.0, 1.0)


class _Co:
    def __init__(self, point: tuple) -> None:
        self.co = point


class _Board:
    def __init__(self, objects: list) -> None:
        self.objects = objects
        self.camera = None
        self._props: dict = {}

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __setitem__(self, key, value) -> None:
        self._props[key] = value

    def keys(self):
        return self._props.keys()

    def __contains__(self, key) -> bool:
        return key in self._props


def _body(uid: int, name: str, coords: list[tuple], materials=None) -> _Obj:
    mesh = _Mesh(coords)
    mesh.vertices = [_Co(point) for point in coords]
    mesh.materials = list(materials or [])
    obj = _Obj(uid, name, mesh=mesh)
    obj.matrix_world = _World()
    obj.matrix_basis = _World()
    obj.matrix_parent_inverse = _World()
    obj.parent = None
    obj.animation_data = None
    obj.constraints = []
    obj.rotation_mode = "XYZ"
    return obj


class RestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        scene_changes.clear_checkpoints()

    def test_manual_vertex_edit_is_not_rolled_back(self) -> None:
        obj = _body(7, "Куб", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)])
        scene = _Board([obj])
        scene_changes.arm(scene)
        obj.matrix_world = _World(1.0)
        obj.data.vertices[0].co = (0.5, 0.2, 0.0)
        scene_changes.mark_user_conflict([7])
        card = scene_changes.take_result(scene)
        self.assertIn("Ручные правки сохранены: 1 объектов", card["text"])
        result = scene_changes.revert(card["checkpoint"], scene)
        self.assertEqual(result.status, "partial")
        self.assertIn("ручная правка сохранена", result.note)
        self.assertEqual(obj.data.vertices[0].co, (0.5, 0.2, 0.0))

    def test_manual_material_change_is_kept(self) -> None:
        material = types.SimpleNamespace(name="Краска", diffuse_color=(1.0, 0.0, 0.0, 1.0), node_tree=None)
        obj = _body(7, "Куб", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [material])
        scene = _Board([obj])
        scene_changes.arm(scene)
        obj.matrix_world = _World(1.0)
        material.diffuse_color = (0.0, 1.0, 0.0, 1.0)
        scene_changes.mark_user_conflict([7])
        card = scene_changes.take_result(scene)
        result = scene_changes.revert(card["checkpoint"], scene)
        self.assertEqual(result.status, "partial")
        self.assertEqual(material.diffuse_color, (0.0, 1.0, 0.0, 1.0))
        self.assertIn("ручная правка сохранена", result.note)

    def test_added_object_touched_by_user_is_kept(self) -> None:
        scene = _Board([])
        scene_changes.arm(scene)
        obj = _body(9, "Новый", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)])
        scene.objects.append(obj)
        scene_changes.mark_user_conflict([9])
        card = scene_changes.take_result(scene)
        result = scene_changes.revert(card["checkpoint"], scene)
        self.assertIn(obj, scene.objects)
        self.assertEqual(result.status, "partial")
        self.assertIn("добавлен вручную, оставлен", result.note)

    def test_large_mesh_reports_partial(self) -> None:
        coords = [(0.0, 0.0, 0.0)] * (scene_changes._MAX_MESH_COORDS + 1)
        obj = _body(3, "Город", coords)
        scene = _Board([obj])
        scene_changes.arm(scene)
        obj.matrix_world = _World(1.0)
        obj.data.vertices[0].co = (1.0, 0.0, 0.0)
        card = scene_changes.take_result(scene)
        self.assertTrue(any("координаты меша > 2000 вершин не откатываются" in line for line in card["lines"]))
        result = scene_changes.revert(card["checkpoint"], scene)
        self.assertEqual(result.status, "partial")
        self.assertIn("координаты меша > 2000 вершин не откатываются", result.note)
        self.assertEqual(obj.data.vertices[0].co, (1.0, 0.0, 0.0))

    def test_edit_after_reply_is_not_rolled_back(self) -> None:
        obj = _body(4, "Стена", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)])
        scene = _Board([obj])
        scene_changes.arm(scene)
        obj.matrix_world = _World(1.0)
        card = scene_changes.take_result(scene)
        obj.matrix_world = _World(5.0)
        result = scene_changes.revert(card["checkpoint"], scene)
        self.assertEqual(result.status, "partial")
        self.assertIn("изменён после ответа", result.note)
        self.assertEqual(obj.matrix_world.translation.x, 5.0)

    def test_closed_scene_is_reported(self) -> None:
        class _Dead:
            @property
            def objects(self):
                raise ReferenceError("closed")

            camera = None

            def get(self, *_args, **_kwargs):
                raise ReferenceError("closed")

        obj = _body(4, "Стена", [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)])
        scene = _Board([obj])
        scene_changes.arm(scene)
        obj.matrix_world = _World(1.0)
        card = scene_changes.take_result(scene)
        result = scene_changes.revert(card["checkpoint"], _Dead())
        self.assertEqual(result.status, "missing")
        self.assertEqual(result.note, "Сцена закрыта")


if __name__ == "__main__":
    unittest.main()
