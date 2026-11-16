"""Изоляция подложки двух сцен в отдельном процессе Blender.

Запуск: blender --background --factory-startup --python-exit-code 1 --python tests/blender_scene_scope.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import bpy

ADDON = Path(__file__).resolve().parents[1] / "blender_addon"
if str(ADDON) not in sys.path:
    sys.path.insert(0, str(ADDON))

from dwgreader_underlay import build_scene


def fail(message: str) -> None:
    raise SystemExit(message)


def alive(block) -> bool:
    try:
        block.name
    except ReferenceError:
        return False
    return True


def linked(child, parent) -> bool:
    if not alive(child):
        return False
    return child.name in parent.children


def make_underlay(scene, marker: str):
    root = bpy.data.collections.new("SITE_UNDERLAY")
    root["dxf_source"] = marker
    mesh = bpy.data.meshes.new(f"Hatch_{marker}")
    mesh.from_pydata([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [], [(0, 1, 2)])
    obj = bpy.data.objects.new(f"Road_{marker}", mesh)
    obj["dxf_layer"] = "Road"
    obj.location = (float(len(marker)), 2.0, 3.0)
    material = bpy.data.materials.new(f"MAT_{marker}")
    material.diffuse_color = (0.2, 0.3, 0.4, 1.0)
    mesh.materials.append(material)
    root.objects.link(obj)
    scene.collection.children.link(root)
    placement = bpy.data.collections.new("SITE_PLACEMENT")
    tree = bpy.data.objects.new(f"Tree_{marker}", None)
    tree.location = (4.0, 5.0, 6.0)
    placement.objects.link(tree)
    scene.collection.children.link(placement)
    return root, obj, material, tree


def snapshot(obj, material):
    return (
        obj.name,
        tuple(round(value, 5) for value in obj.location),
        tuple(round(value, 5) for value in material.diffuse_color),
        material.name,
    )


scene_a = bpy.context.scene
scene_a.name = "SceneA"
scene_b = bpy.data.scenes.new("SceneB")
root_a, obj_a, mat_a, tree_a = make_underlay(scene_a, "A")
root_b, obj_b, mat_b, tree_b = make_underlay(scene_b, "B")
before_b = snapshot(obj_b, mat_b)
before_tree = tree_b.name, tuple(tree_b.location)

notes = bpy.data.collections.new("Notes")
note = bpy.data.objects.new("UserNote", None)
note["dxf_layer"] = "custom-layer"
notes.objects.link(note)
scene_a.collection.children.link(notes)

shared = bpy.data.collections.new("SITE_UNDERLAY")
shared["dxf_source"] = "shared"
shared_mesh = bpy.data.meshes.new("Hatch_shared")
shared_obj = bpy.data.objects.new("SharedRoad", shared_mesh)
shared_obj["dxf_layer"] = "Road"
shared.objects.link(shared_obj)
scene_a.collection.children.link(shared)
scene_b.collection.children.link(shared)

build_scene.remove_root("SITE_UNDERLAY", scene_a)
if linked(root_a, scene_a.collection) or alive(obj_a):
    fail("подложка A осталась после очистки")
if not linked(root_b, scene_b.collection):
    fail("очистка A убрала подложку B")
if not linked(shared, scene_b.collection) or not alive(shared_obj):
    fail("общая коллекция не сохранилась в B")
if linked(shared, scene_a.collection):
    fail("общая коллекция осталась связанной с A")
if not alive(note) or not linked(notes, scene_a.collection):
    fail("объект с пользовательским dxf_layer удалён")
if snapshot(obj_b, mat_b) != before_b or (tree_b.name, tuple(tree_b.location)) != before_tree:
    fail("свойства сцены B изменились")
if not alive(tree_a):
    fail("расстановка A не должна удаляться вместе с подложкой этим вызовом")

root_a2, obj_a2, mat_a2, _tree = make_underlay(scene_a, "A2")
parked: list = []
materials = build_scene._snapshot_materials()
build_scene._park_underlay("SITE_UNDERLAY", parked, scene_a)
fresh = build_scene._link_new_root("SITE_UNDERLAY", scene_a)
fresh["dxf_source"] = "failed"
bad = bpy.data.objects.new("Road_failed", bpy.data.meshes.new("Hatch_failed"))
bad["dxf_layer"] = "Road"
fresh.objects.link(bad)
build_scene._rollback_underlay("SITE_UNDERLAY", parked, materials, scene_a)
if alive(fresh) or alive(bad):
    fail("неудачная подложка не удалена")
if not linked(root_a2, scene_a.collection) or not alive(obj_a2):
    fail("откат не вернул подложку A")
if not linked(root_b, scene_b.collection) or snapshot(obj_b, mat_b) != before_b:
    fail("откат A затронул сцену B")

print("BLENDER_SCENE_SCOPE_OK")
