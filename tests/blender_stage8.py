"""Регистрация аддона, две сцены, замена подложки, масштаб и поворот.

Запуск не открывает файл пользователя и не вызывает операторы 3D-вида.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import bpy
from mathutils import Euler, Vector

ADDON = Path(__file__).resolve().parents[1] / "blender_addon"
sys.path.insert(0, str(ADDON))

import dwgreader_underlay
from dwgreader_underlay import build_scene, scene_changes


def fail(message: str) -> None:
    raise SystemExit(message)


def main() -> None:
    registered = False
    try:
        dwgreader_underlay.register()
        registered = True
        if not hasattr(bpy.types, "DWGREADER_OT_chat_stop"):
            fail("register did not expose the chat stop operator")
        scene_a = bpy.context.scene
        scene_a.name = "StageA"
        scene_b = bpy.data.scenes.new("StageB")
        shared = bpy.data.collections.new("SHARED_KEEP")
        shared_object = bpy.data.objects.new("SharedObject", None)
        shared.objects.link(shared_object)
        scene_a.collection.children.link(shared)
        scene_b.collection.children.link(shared)
        note = bpy.data.objects.new("UserNote", None)
        note["dxf_layer"] = "manual"
        scene_a.collection.objects.link(note)

        folder = Path(tempfile.mkdtemp(prefix="dwgreader-stage8-"))
        good = folder / "underlay.json"
        good.write_text(
            json.dumps({"root_collection": "SITE_UNDERLAY", "layers": []}),
            encoding="utf-8",
        )
        count = build_scene.commit_underlay(good, scene=scene_a)
        if count != 0:
            fail(f"empty import count {count}")
        roots = [child.name for child in scene_a.collection.children]
        if not any(name == "SITE_UNDERLAY" or name.startswith("SITE_UNDERLAY.") for name in roots):
            fail(f"successful replace left no underlay: {roots}")
        if note.name not in {obj.name for obj in scene_a.objects}:
            fail("manual object was removed")
        if shared.name not in {child.name for child in scene_b.collection.children}:
            fail("shared collection left scene B")
        if shared.name not in {child.name for child in scene_a.collection.children}:
            fail("shared collection was unlinked from scene A")

        before_names = [child.name for child in scene_a.collection.children]
        bad = folder / "broken.json"
        bad.write_text("{", encoding="utf-8")
        try:
            build_scene.stage_underlay(bad, scene=scene_a)
        except json.JSONDecodeError:
            pass
        else:
            fail("broken JSON was accepted")
        after_names = [child.name for child in scene_a.collection.children]
        if before_names != after_names:
            fail(f"failed replace changed scene A: {before_names} -> {after_names}")

        mesh = bpy.data.meshes.new("Probe")
        mesh.from_pydata([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [], [(0, 1, 2)])
        probe = bpy.data.objects.new("Probe", mesh)
        scene_a.collection.objects.link(probe)
        bpy.context.view_layer.update()
        before = scene_changes.capture_scene(scene_a)
        scene_changes.arm(scene_a)
        probe.rotation_euler = Euler((0.0, 0.0, 1.2))
        probe.scale = Vector((2.0, 1.0, 1.0))
        probe.location = Vector((1.0, 0.0, 0.0))
        bpy.context.view_layer.update()
        changed = scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene_a))
        if scene_changes.is_empty(changed):
            fail("translation, rotation and scale were invisible")
        card = scene_changes.take_result(scene_a)
        if card is None:
            fail("transform answer produced no change card")
        restored = scene_changes.revert(card["checkpoint"], scene_a)
        if restored.status != "ok":
            fail(f"revert status {restored.status}: {restored.note}")
        bpy.context.view_layer.update()
        if not scene_changes.is_empty(scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene_a))):
            fail("revert left a visible difference")

        scene_changes.arm(scene_a)
        probe.location = Vector((3.0, 0.0, 0.0))
        bpy.context.view_layer.update()
        scene_changes.mark_user_conflict()
        card = scene_changes.take_result(scene_a)
        if card is None:
            fail("manual edit produced no card")
        conflicted = scene_changes.revert(card["checkpoint"], scene_a)
        if conflicted.status != "partial" or bool(conflicted):
            fail("manual conflict was treated as a successful undo")
        if abs(probe.location.x - 3.0) > 1e-4:
            fail("conflict revert moved the object")

        root = next(
            child for child in scene_a.collection.children
            if child.name == "SITE_UNDERLAY" or child.name.startswith("SITE_UNDERLAY.")
        )
        root["keep_marker"] = "old"
        captured: list = []
        previous_register = bpy.app.timers.register

        def grab(function, first_interval: float = 0.05, **_kwargs):
            captured.append(function)

        bpy.app.timers.register = grab
        try:
            dwgreader_underlay._schedule_underlay_replace(scene_a.name, str(good))
            if len(captured) != 1:
                fail("replace timer was not registered")
            if captured[0]() != 0.01:
                fail("underlay build did not return control before placement")
            dwgreader_underlay._REPLACE["cancel"] = True
            if captured[0]() is not None:
                fail("cancelled replace did not stop")
        finally:
            bpy.app.timers.register = previous_register
        restored = [
            child for child in scene_a.collection.children
            if child.name == "SITE_UNDERLAY" or child.name.startswith("SITE_UNDERLAY.")
        ]
        if not any(str(child.get("keep_marker") or "") == "old" for child in restored):
            fail("cancel removed the previous underlay")
        if "Прежняя подложка" not in scene_a.dwgreader_status:
            fail(f"cancel status: {scene_a.dwgreader_status}")
    finally:
        scene_changes.clear_checkpoints()
        if registered:
            dwgreader_underlay.unregister()
    if hasattr(bpy.types, "DWGREADER_OT_chat_stop"):
        fail("unregister left the chat stop operator")
    print("BLENDER_STAGE8_OK")


if __name__ == "__main__":
    main()
