"""Кэш чертежей и замена подложки без живого Blender."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path


ADDON = Path(__file__).resolve().parents[1] / "blender_addon" / "dwgreader_underlay"


class Links:
    def __init__(self) -> None:
        self._items: list = []

    def link(self, item) -> None:
        if item not in self._items:
            self._items.append(item)

    def unlink(self, item) -> None:
        if item in self._items:
            self._items.remove(item)

    def __contains__(self, item) -> bool:
        if isinstance(item, str):
            return any(getattr(entry, "name", None) == item for entry in self._items)
        return item in self._items

    def __iter__(self):
        return iter(list(self._items))


class Block:
    def __init__(self, library, name: str) -> None:
        self.library = library
        self._name = name
        self._props: dict = {}
        self.data = None
        self.users = 1
        self.marker = ""
        self.node_tree = None
        self.diffuse_color = (1.0, 1.0, 1.0, 1.0)
        self.type = "MESH"

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, value: str) -> None:
        if value == self._name:
            return
        unique = value
        index = 1
        while True:
            owner = self.library.get(unique) if self.library is not None else None
            if owner is None or owner is self:
                break
            unique = f"{value}.{index:03d}"
            index += 1
        self._name = unique

    def as_pointer(self) -> int:
        return id(self)

    def keys(self):
        return self._props.keys()

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __getitem__(self, key):
        return self._props[key]

    def __setitem__(self, key, value) -> None:
        self._props[key] = value

    def __delitem__(self, key) -> None:
        del self._props[key]


class Mesh(Block):
    def __init__(self, library, name: str) -> None:
        super().__init__(library, name)
        self.materials: list = []

    def from_pydata(self, vertices, _edges, faces) -> None:
        self.vertices = vertices
        self.faces = faces

    def update(self) -> None:
        return None


class CollectionBlock(Block):
    def __init__(self, library, name: str) -> None:
        super().__init__(library, name)
        self.children = Links()
        self.objects = Links()

    @property
    def all_objects(self):
        found = list(self.objects)
        for child in self.children:
            found.extend(child.all_objects)
        return found


class Scene:
    def __init__(self, name: str) -> None:
        self.name = name
        self.collection = CollectionBlock(None, name)
        self._props: dict = {}

    def get(self, key, default=None):
        return self._props.get(key, default)

    def __getitem__(self, key):
        return self._props[key]

    def __setitem__(self, key, value) -> None:
        self._props[key] = value


class Library:
    def __init__(self, kind: str, factory) -> None:
        self.kind = kind
        self.factory = factory
        self._items: list = []

    def get(self, name: str):
        for item in self._items:
            if item.name == name:
                return item
        return None

    def new(self, name: str, data=None):
        unique = name
        index = 1
        while self.get(unique) is not None:
            unique = f"{name}.{index:03d}"
            index += 1
        item = self.factory(self, unique)
        if data is not None:
            item.data = data
        self._items.append(item)
        return item

    def remove(self, item, do_unlink: bool = False) -> None:
        if item in self._items:
            self._items.remove(item)
        data = getattr(item, "data", None)
        if self.kind == "object" and data is not None and hasattr(data, "users"):
            data.users = max(0, data.users - 1)
        if do_unlink and self.kind == "object":
            for collection in list(bpy.data.collections):
                collection.objects.unlink(item)

    def __iter__(self):
        return iter(list(self._items))


def _load_build_scene():
    bpy = types.ModuleType("bpy")
    bpy_types = types.ModuleType("bpy.types")
    bpy_types.Mesh = Mesh
    bpy_types.Object = Block
    bpy_types.Collection = CollectionBlock
    bpy_types.Material = Block
    bpy.types = bpy_types
    bpy.data = types.SimpleNamespace()
    bpy.context = types.SimpleNamespace(view_layer=types.SimpleNamespace(update=lambda: None), scene=None)
    sys.modules["bpy"] = bpy
    sys.modules["bpy.types"] = bpy_types

    mathutils = types.ModuleType("mathutils")

    class Vector:
        def __init__(self, coords=(0.0, 0.0, 0.0)) -> None:
            values = list(coords)
            self.x = float(values[0])
            self.y = float(values[1])
            self.z = float(values[2]) if len(values) > 2 else 0.0

    mathutils.Vector = Vector
    mathutils.Quaternion = lambda *_args, **_kwargs: None
    sys.modules["mathutils"] = mathutils

    package = sys.modules.get("dwgreader_underlay")
    if package is None:
        package = types.ModuleType("dwgreader_underlay")
        package.__path__ = [str(ADDON)]
        package.__package__ = "dwgreader_underlay"
        sys.modules["dwgreader_underlay"] = package

    def load(name: str):
        existing = sys.modules.get(f"dwgreader_underlay.{name}")
        if existing is not None and name != "build_scene":
            return existing
        spec = importlib.util.spec_from_file_location(
            f"dwgreader_underlay.{name}",
            ADDON / f"{name}.py",
        )
        module = importlib.util.module_from_spec(spec)
        module.__package__ = "dwgreader_underlay"
        sys.modules[spec.name] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module

    load("placement_math")
    return bpy, load("build_scene")


bpy, build_scene = _load_build_scene()


def _reset_data() -> None:
    bpy.data.objects = Library("object", Block)
    bpy.data.meshes = Library("mesh", Mesh)
    bpy.data.collections = Library("collection", CollectionBlock)
    bpy.data.materials = Library("material", Block)
    bpy.data.scenes = []
    bpy.context.scene = None
    bpy.context.view_layer = types.SimpleNamespace(update=lambda: None)


class Sheet:
    def __init__(self, name: str, x: float, y: float) -> None:
        self.name = name
        self.type = "MESH"
        self.bound_box = None
        self.matrix_world = types.SimpleNamespace(translation=types.SimpleNamespace(x=x, y=y, z=0.0))

    def as_pointer(self) -> int:
        return id(self)


class DeadSheet(Sheet):
    def as_pointer(self) -> int:
        raise ReferenceError("removed")


class SheetCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_data()
        build_scene.clear_sheet_cache()

    def test_rebuild_with_the_same_names_uses_the_new_objects(self) -> None:
        first_a, first_b = Sheet("A", 0.0, 0.0), Sheet("B", 5000.0, 0.0)
        root = types.SimpleNamespace(all_objects=[first_a, first_b])
        first = build_scene.sheet_groups(root, 200.0)
        self.assertIs(build_scene.sheet_groups(root, 200.0), first)
        self.assertEqual([[item.name for item in group] for group in first], [["A"], ["B"]])

        wide = build_scene.sheet_groups(root, 6000.0)
        self.assertEqual(len(wide), 1)
        self.assertEqual({item.name for item in wide[0]}, {"A", "B"})

        new_a, new_b = Sheet("A", 0.0, 0.0), Sheet("B", 5000.0, 0.0)
        root.all_objects = [new_a, new_b]
        fresh = build_scene.sheet_groups(root, 200.0)
        self.assertIs(fresh[0][0], new_a)
        self.assertIs(fresh[1][0], new_b)

    def test_dead_cached_objects_are_regrouped(self) -> None:
        live_a, live_b = Sheet("A", 0.0, 0.0), Sheet("B", 5000.0, 0.0)
        root = types.SimpleNamespace(all_objects=[live_a, live_b])
        build_scene.sheet_groups(root, 200.0)
        build_scene._SHEET_CACHE["groups"] = [[DeadSheet("A", 0.0, 0.0)]]
        fresh = build_scene.sheet_groups(root, 200.0)
        self.assertIs(fresh[0][0], live_a)
        self.assertIs(fresh[1][0], live_b)


class ReplaceTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_data()
        build_scene.clear_sheet_cache()
        self._build = build_scene.build
        self.directory = tempfile.TemporaryDirectory()
        self.json_path = Path(self.directory.name) / "underlay.json"
        self.json_path.write_text(
            json.dumps({"root_collection": "SITE_UNDERLAY", "layers": []}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        build_scene.build = self._build
        self.directory.cleanup()

    def _scene(self, name: str = "Scene") -> Scene:
        scene = Scene(name)
        bpy.data.scenes.append(scene)
        bpy.context.scene = scene
        return scene

    def _seed(self, scene: Scene | None = None):
        root = bpy.data.collections.new("SITE_UNDERLAY")
        root["dxf_source"] = "old-drawing"
        root.marker = "old"
        child = bpy.data.collections.new("Газон")
        child.marker = "old-child"
        root.children.link(child)
        mesh = bpy.data.meshes.new("HATCH_Road")
        mesh.marker = "old-mesh"
        obj = bpy.data.objects.new("Road")
        obj["dxf_layer"] = "Road"
        obj.marker = "old"
        obj.data = mesh
        child.objects.link(obj)
        stray = bpy.data.objects.new("Stray")
        stray["dxf_layer"] = "notes"
        stray.marker = "stray"
        material = bpy.data.materials.new("MAT_old")
        material.users = 1
        material.diffuse_color = (0.2, 0.3, 0.4, 1.0)
        base = types.SimpleNamespace(default_value=(0.2, 0.3, 0.4, 1.0))
        rough = types.SimpleNamespace(default_value=0.2)
        material.node_tree = types.SimpleNamespace(
            nodes=[types.SimpleNamespace(type="BSDF_PRINCIPLED", inputs={"Base Color": base, "Roughness": rough})],
        )
        self.base = base
        if scene is not None:
            scene.collection.children.link(root)
        return root, child, obj, mesh, stray, material

    def _assert_no_parked_names(self) -> None:
        for library in (bpy.data.objects, bpy.data.meshes, bpy.data.collections):
            for block in library:
                self.assertNotIn(build_scene._PARK_KEY, block.keys())
                self.assertFalse(str(block.name).startswith("~p~"))

    def test_invalid_json_does_not_touch_the_current_underlay(self) -> None:
        scene = self._scene()
        root, _child, obj, _mesh, stray, _material = self._seed(scene)
        self.json_path.write_text("{", encoding="utf-8")
        called = []

        def boom(*_args, **_kwargs):
            called.append(True)
            raise AssertionError("сборка не должна стартовать")

        build_scene.build = boom
        with self.assertRaises(json.JSONDecodeError):
            build_scene.commit_underlay(self.json_path, scene=scene)
        self.assertEqual(called, [])
        self.assertEqual(root.name, "SITE_UNDERLAY")
        self.assertEqual(obj.name, "Road")
        self.assertEqual(stray.name, "Stray")
        self._assert_no_parked_names()

    def test_failed_replace_restores_the_previous_underlay(self) -> None:
        scene = self._scene()
        root, child, obj, mesh, stray, material = self._seed(scene)
        seen = {}

        def fail_build(*_args, **kwargs):
            seen.update(kwargs)
            fresh = bpy.data.collections.new("SITE_UNDERLAY")
            fresh[build_scene._BUILD_ROOT_KEY] = "SITE_UNDERLAY"
            fresh.marker = "new"
            new_obj = bpy.data.objects.new("Road")
            new_obj["dxf_layer"] = "Road"
            new_obj.marker = "new"
            fresh.objects.link(new_obj)
            material.diffuse_color = (0.0, 1.0, 0.0, 1.0)
            self.base.default_value = (0.0, 1.0, 0.0, 1.0)
            extra = bpy.data.materials.new("MAT_NEW")
            extra.users = 0
            raise RuntimeError("mesh failed")

        build_scene.build = fail_build
        with self.assertRaisesRegex(RuntimeError, "mesh failed"):
            build_scene.commit_underlay(self.json_path, scene=scene)

        self.assertFalse(seen["clear_existing"])
        self.assertEqual(seen["root_name"], "SITE_UNDERLAY")
        self.assertIs(bpy.data.collections.get("SITE_UNDERLAY"), root)
        self.assertIs(bpy.data.collections.get("Газон"), child)
        self.assertIs(bpy.data.objects.get("Road"), obj)
        self.assertIs(bpy.data.objects.get("Stray"), stray)
        self.assertIs(bpy.data.meshes.get("HATCH_Road"), mesh)
        self.assertIsNone(bpy.data.materials.get("MAT_NEW"))
        self.assertEqual(material.diffuse_color, (0.2, 0.3, 0.4, 1.0))
        self.assertEqual(self.base.default_value, (0.2, 0.3, 0.4, 1.0))
        self.assertEqual(sorted(block.marker for block in bpy.data.collections), ["old", "old-child"])
        self._assert_no_parked_names()

    def test_failed_first_import_removes_the_partial_underlay(self) -> None:
        def fail_build(*_args, **_kwargs):
            fresh = bpy.data.collections.new("SITE_UNDERLAY")
            fresh[build_scene._BUILD_ROOT_KEY] = "SITE_UNDERLAY"
            new_obj = bpy.data.objects.new("Road")
            new_obj["dxf_layer"] = "Road"
            fresh.objects.link(new_obj)
            raise RuntimeError("mesh failed")

        build_scene.build = fail_build
        with self.assertRaisesRegex(RuntimeError, "mesh failed"):
            build_scene.commit_underlay(self.json_path)
        self.assertEqual(list(bpy.data.collections), [])
        self.assertEqual(list(bpy.data.objects), [])

    def test_successful_replace_drops_the_previous_underlay(self) -> None:
        scene = self._scene()
        _root, child, obj, mesh, stray, _material = self._seed(scene)

        def ok_build(*_args, **kwargs):
            self.assertFalse(kwargs["clear_existing"])
            fresh = bpy.data.collections.new("SITE_UNDERLAY")
            fresh[build_scene._BUILD_ROOT_KEY] = "SITE_UNDERLAY"
            fresh["dxf_source"] = "new-drawing"
            fresh.marker = "new"
            new_obj = bpy.data.objects.new("Road")
            new_obj["dxf_layer"] = "Road"
            new_obj.marker = "new"
            fresh.objects.link(new_obj)
            return 4

        build_scene.build = ok_build
        count = build_scene.commit_underlay(self.json_path, scene=scene)
        self.assertEqual(count, 4)
        imported = [block.name for block in bpy.data.collections if block.marker != ""]
        self.assertEqual(imported, ["SITE_UNDERLAY"])
        current = bpy.data.collections.get("SITE_UNDERLAY")
        self.assertEqual(current.marker, "new")
        self.assertNotIn(build_scene._BUILD_ROOT_KEY, current.keys())
        self.assertEqual(current.get(build_scene._OWNER_KEY), scene[build_scene._OWNER_KEY])
        self.assertIs(bpy.data.objects.get("Road").marker, "new")
        self.assertNotIn(obj, list(bpy.data.objects))
        self.assertIn(stray, list(bpy.data.objects))
        self.assertEqual(stray.marker, "stray")
        self.assertNotIn(mesh, list(bpy.data.meshes))
        self.assertNotIn(child, list(bpy.data.collections))
        self._assert_no_parked_names()

    def test_import_in_one_scene_keeps_the_other(self) -> None:
        scene_a = self._scene("A")
        scene_b = self._scene("B")
        root_a, _child, obj_a, _mesh, stray, material = self._seed(scene_a)
        root_b = bpy.data.collections.new("SITE_UNDERLAY")
        root_b["dxf_source"] = "drawing-b"
        root_b.marker = "b"
        mesh_b = bpy.data.meshes.new("HATCH_B")
        mesh_b.marker = "b-mesh"
        obj_b = bpy.data.objects.new("RoadB")
        obj_b["dxf_layer"] = "Road"
        obj_b.marker = "b"
        obj_b.data = mesh_b
        root_b.objects.link(obj_b)
        scene_b.collection.children.link(root_b)
        material_b = bpy.data.materials.new("MAT_b")
        material_b.diffuse_color = (0.2, 0.4, 0.6, 1.0)
        mesh_b.materials = [material_b]

        def ok_build(*_args, **_kwargs):
            fresh = bpy.data.collections.new("SITE_UNDERLAY")
            fresh[build_scene._BUILD_ROOT_KEY] = "SITE_UNDERLAY"
            fresh.marker = "new-a"
            return 1

        build_scene.build = ok_build
        build_scene.commit_underlay(self.json_path, scene=scene_a)
        self.assertNotIn(root_a, list(bpy.data.collections))
        self.assertNotIn(obj_a, list(bpy.data.objects))
        self.assertIn(stray, list(bpy.data.objects))
        self.assertIn(root_b, list(scene_b.collection.children))
        self.assertNotIn(root_b, list(scene_a.collection.children))
        self.assertEqual(obj_b.marker, "b")
        self.assertEqual(mesh_b.marker, "b-mesh")
        self.assertEqual(material_b.diffuse_color, (0.2, 0.4, 0.6, 1.0))
        self.assertIn(root_b, list(bpy.data.collections))

    def test_clearing_a_shared_collection_keeps_the_other_scene(self) -> None:
        scene_a = self._scene("A")
        scene_b = self._scene("B")
        root = bpy.data.collections.new("SITE_UNDERLAY")
        root["dxf_source"] = "shared"
        root.marker = "shared"
        obj = bpy.data.objects.new("SharedRoad")
        obj["dxf_layer"] = "Road"
        obj.marker = "shared"
        mesh = bpy.data.meshes.new("HATCH_SHARED")
        obj.data = mesh
        root.objects.link(obj)
        scene_a.collection.children.link(root)
        scene_b.collection.children.link(root)
        notes = bpy.data.collections.new("Notes")
        note = bpy.data.objects.new("Note")
        note["dxf_layer"] = "custom"
        note.marker = "user"
        notes.objects.link(note)
        scene_a.collection.children.link(notes)

        build_scene.remove_root("SITE_UNDERLAY", scene_a)
        self.assertNotIn(root, list(scene_a.collection.children))
        self.assertIn(root, list(scene_b.collection.children))
        self.assertIn(obj, list(root.objects))
        self.assertIn(obj, list(bpy.data.objects))
        self.assertEqual(mesh.name, "HATCH_SHARED")
        self.assertIn(note, list(bpy.data.objects))
        self.assertIn(notes, list(scene_a.collection.children))

    def test_failed_replace_restores_parked_placement(self) -> None:
        scene = self._scene()
        self._seed(scene)
        placement = bpy.data.collections.new("SITE_PLACEMENT")
        placement.marker = "placed"
        tree = bpy.data.objects.new("Tree")
        tree.marker = "tree"
        placement.objects.link(tree)
        scene.collection.children.link(placement)
        parked: list = []
        build_scene.park_named_roots(scene, "SITE_PLACEMENT", parked)
        self.assertFalse(any(child.name == "SITE_PLACEMENT" for child in scene.collection.children))

        def fail_build(*_args, **_kwargs):
            raise RuntimeError("mesh failed")

        build_scene.build = fail_build
        with self.assertRaisesRegex(RuntimeError, "mesh failed"):
            build_scene.commit_underlay(self.json_path, scene=scene)
        build_scene.restore_parked(parked, scene)
        restored = next(child for child in scene.collection.children if child.marker == "placed")
        self.assertEqual(restored.name, "SITE_PLACEMENT")
        self.assertEqual(tree.name, "Tree")
        self.assertIn(tree, list(restored.objects))

    def test_material_edit_does_not_touch_another_scene(self) -> None:
        scene_a = self._scene("A")
        scene_b = self._scene("B")
        material = bpy.data.materials.new("MAT_green")
        material.diffuse_color = (0.1, 0.2, 0.3, 1.0)
        material.use_nodes = True
        base = types.SimpleNamespace(default_value=(0.1, 0.2, 0.3, 1.0))
        material.node_tree = types.SimpleNamespace(
            nodes=[types.SimpleNamespace(type="BSDF_PRINCIPLED", inputs={"Base Color": base})],
        )
        mesh = bpy.data.meshes.new("Lawn")
        mesh.materials = [material]
        obj = bpy.data.objects.new("Lawn")
        obj.data = mesh
        keep = bpy.data.collections.new("Keep")
        keep.objects.link(obj)
        scene_b.collection.children.link(keep)
        edited = build_scene.ensure_material("green", [0.9, 0.1, 0.1], scene=scene_a)
        self.assertIsNot(edited, material)
        self.assertEqual(tuple(material.diffuse_color), (0.1, 0.2, 0.3, 1.0))
        self.assertEqual(base.default_value, (0.1, 0.2, 0.3, 1.0))

    def test_detail_and_part_json_do_not_become_meshes(self) -> None:
        scene = self._scene()
        triangle = [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [0.0, 2.0, 0.0]]
        self.json_path.write_text(json.dumps({
            "root_collection": "SITE_UNDERLAY",
            "layers": [
                {"dxf_layer": "1 ГП_Штриховки_АР", "category": "building", "building_role": "footprint", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "A-HATCH-WALL", "category": "building", "building_role": "detail", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "Внутреннее заполнение", "category": "building", "building_role": "part", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "Крыльца", "category": "building", "building_role": "part", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "Газон", "category": "green", "vertices": triangle, "faces": [[0, 1, 2]]},
            ],
        }), encoding="utf-8")
        bpy.app = types.SimpleNamespace(background=True)
        build_scene.build(self.json_path, scene=scene)
        layers = {str(obj.get("dxf_layer")) for obj in bpy.data.objects}
        self.assertIn("1 ГП_Штриховки_АР", layers)
        self.assertIn("Газон", layers)
        self.assertNotIn("A-HATCH-WALL", layers)
        self.assertNotIn("Внутреннее заполнение", layers)
        self.assertIn("Крыльца", layers)
        porch = next(obj for obj in bpy.data.objects if obj.get("dxf_layer") == "Крыльца")
        self.assertEqual(porch.get("building_role"), "part")

    def test_split_modes_keep_details_out_and_counts_match(self) -> None:
        scene = self._scene()
        triangle = [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [0.0, 2.0, 0.0]]
        self.json_path.write_text(json.dumps({
            "root_collection": "SITE_UNDERLAY",
            "layers": [
                {
                    "dxf_layer": "Здание", "category": "building", "building_role": "footprint",
                    "vertices": triangle, "faces": [[0, 1, 2]],
                    "polygon_faces": [1], "polygon_areas": [2.0],
                },
                {"dxf_layer": "A-HATCH-WALL", "category": "building", "building_role": "detail", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "Внутреннее заполнение", "category": "building", "building_role": "part", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "Старый дом", "category": "building", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "Газон", "category": "green", "vertices": triangle, "faces": [[0, 1, 2]]},
            ],
        }), encoding="utf-8")
        bpy.app = types.SimpleNamespace(background=True)
        for mode in ("layer", "polygon", "gap"):
            build_scene.build(self.json_path, split_mode=mode, scene=scene)
            by_layer = {str(obj.get("dxf_layer")): obj for obj in bpy.data.objects}
            self.assertEqual(set(by_layer), {"Здание", "Старый дом", "Газон"})
            house = by_layer["Здание"]
            self.assertEqual(house.get("building_role"), "footprint")
            self.assertEqual(sum(house["polygon_face_counts"]), len(house.data.faces))
            self.assertAlmostEqual(sum(house["polygon_areas"]), 2.0, places=3)
            legacy = by_layer["Старый дом"]
            self.assertEqual(legacy.get("building_role"), "legacy")
            self.assertIn("Перестройте подложку", str(legacy.get("dwgreader_rebuild_hint")))

    def test_repeat_import_keeps_a_user_wall_and_the_other_scene(self) -> None:
        scene = self._scene("A")
        other = self._scene("B")
        other_root = bpy.data.collections.new("SITE_UNDERLAY")
        other_root.marker = "other"
        other_house = bpy.data.objects.new("OtherHouse")
        other_house.marker = "other"
        other_root.objects.link(other_house)
        other.collection.children.link(other_root)
        notes = bpy.data.collections.new("Notes")
        user_wall = bpy.data.objects.new("Стена")
        user_wall["dxf_layer"] = "стена"
        user_wall.marker = "user"
        notes.objects.link(user_wall)
        scene.collection.children.link(notes)
        triangle = [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [0.0, 2.0, 0.0]]
        self.json_path.write_text(json.dumps({
            "root_collection": "SITE_UNDERLAY",
            "layers": [
                {"dxf_layer": "Здание", "category": "building", "building_role": "footprint", "vertices": triangle, "faces": [[0, 1, 2]]},
                {"dxf_layer": "A-HATCH-WALL", "category": "building", "building_role": "detail", "vertices": triangle, "faces": [[0, 1, 2]]},
            ],
        }), encoding="utf-8")
        bpy.app = types.SimpleNamespace(background=True)
        build_scene.commit_underlay(self.json_path, scene=scene)
        build_scene.commit_underlay(self.json_path, scene=scene)
        self.assertIn(user_wall, list(bpy.data.objects))
        self.assertEqual(user_wall.marker, "user")
        self.assertIn(other_root, list(other.collection.children))
        self.assertEqual(other_house.marker, "other")
        self.assertFalse(any(str(obj.get("dxf_layer")) == "A-HATCH-WALL" for obj in bpy.data.objects))
        self.assertTrue(any(str(obj.get("dxf_layer")) == "Здание" for obj in bpy.data.objects))

    def test_playground_spots_take_their_own_colors(self) -> None:
        scene = self._scene()
        triangle = [[0.0, 0.0, 0.0], [4.0, 0.0, 0.0], [0.0, 4.0, 0.0]]
        self.json_path.write_text(json.dumps({
            "root_collection": "SITE_UNDERLAY",
            "layers": [
                {
                    "dxf_layer": "Детская площадка", "category": "pavement",
                    "color": [0.5, 0.5, 0.5], "texture": "tile",
                    "vertices": triangle, "faces": [[0, 1, 2]],
                },
                {
                    "dxf_layer": "Спортивная площадка", "category": "pavement",
                    "color": [0.5, 0.5, 0.5], "texture": "asphalt",
                    "vertices": triangle, "faces": [[0, 1, 2]],
                },
                {
                    "dxf_layer": "Площадка отдыха", "category": "pavement",
                    "color": [0.4, 0.4, 0.4],
                    "vertices": triangle, "faces": [[0, 1, 2]],
                },
                {
                    "dxf_layer": "Техническая площадка", "category": "pavement",
                    "color": [0.3, 0.3, 0.3],
                    "vertices": triangle, "faces": [[0, 1, 2]],
                },
            ],
        }), encoding="utf-8")
        bpy.app = types.SimpleNamespace(background=True)
        build_scene.build(self.json_path, scene=scene)
        by_layer = {str(obj.get("dxf_layer")): obj for obj in bpy.data.objects}
        children = by_layer["Детская площадка"]
        sports = by_layer["Спортивная площадка"]
        rest = by_layer["Площадка отдыха"]
        technical = by_layer["Техническая площадка"]
        self.assertEqual(children.data.materials[0].name, "MAT_playground_children")
        self.assertEqual(sports.data.materials[0].name, "MAT_playground_sports")
        self.assertEqual(tuple(children.color), (1.0, 0.85, 0.1, 1.0))
        self.assertEqual(tuple(sports.color), (0.25, 0.55, 0.95, 1.0))
        self.assertIsNone(children.get("texture"))
        self.assertIsNone(sports.get("texture"))
        self.assertNotEqual(children.data.materials[0].name, rest.data.materials[0].name)
        self.assertEqual(tuple(rest.color), (0.4, 0.4, 0.4, 1.0))
        self.assertEqual(tuple(technical.color), (0.3, 0.3, 0.3, 1.0))
        self.assertIsNone(rest.get("building_role"))
        self.assertIsNone(children.get("building_role"))

    def test_playground_kind_paints_its_own_material(self) -> None:
        scene = self._scene()
        child = bpy.data.objects.new("ChildPad")
        child.data = bpy.data.meshes.new("ChildMesh")
        sport = bpy.data.objects.new("SportPad")
        sport.data = bpy.data.meshes.new("SportMesh")
        shared = build_scene.ensure_material("playground_children", [1.0, 0.85, 0.1], scene=scene)
        child.data.materials.append(shared)
        sport.data.materials.append(shared)
        build_scene.paint_playground_object(child, "children", scene)
        build_scene.paint_playground_object(sport, "sports", scene)
        self.assertEqual(child.data.materials[0].name, "MAT_playground_children")
        self.assertEqual(sport.data.materials[0].name, "MAT_playground_sports")
        self.assertIsNot(child.data.materials[0], sport.data.materials[0])
        self.assertEqual(tuple(child.color), (1.0, 0.85, 0.1, 1.0))
        self.assertEqual(tuple(sport.color), (0.25, 0.55, 0.95, 1.0))
        self.assertEqual(child.get("playground_kind"), "children")
        self.assertEqual(sport.get("playground_kind"), "sports")
        self.assertEqual(tuple(shared.diffuse_color)[:3], (1.0, 0.85, 0.1))


if __name__ == "__main__":
    unittest.main()
