"""Регрессии повторного аудита Q1-Q9 в реальном Blender (background, factory-startup).

Запуск:
blender --background --factory-startup --python-exit-code 1 --python tests/blender_reaudit.py
Каждый сценарий использует временные данные; пользовательские .blend не открываются.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import bpy
from mathutils import Euler, Matrix, Quaternion, Vector

ADDON = Path(__file__).resolve().parents[1] / "blender_addon"
sys.path.insert(0, str(ADDON))

import dwgreader_underlay
from dwgreader_underlay import build_scene, placement, scene_changes, scene_chat

FOLDER = Path(tempfile.mkdtemp(prefix="dwgreader-reaudit-"))
FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def section(name: str, fn) -> None:
    try:
        fn()
        print(f"REAUDIT_SECTION_OK {name}")
    except Exception as exc:
        FAILURES.append(f"{name}: {exc}")
        print(f"REAUDIT_SECTION_FAIL {name}: {exc}")


def write_json(name: str, payload) -> Path:
    path = FOLDER / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def triangle_layer(color, category="green", layer="Lawn"):
    return {
        "dxf_layer": layer,
        "category": category,
        "color": list(color),
        "vertices": [(0.0, 0.0, 0.0), (4.0, 0.0, 0.0), (0.0, 4.0, 0.0)],
        "faces": [(0, 1, 2)],
    }


def run_replace(scene, json_path: str | None, phases: int = 2, between=None):
    captured: list = []
    previous = bpy.app.timers.register

    def grab(function, first_interval: float = 0.05, **_kwargs):
        captured.append(function)

    bpy.app.timers.register = grab
    try:
        dwgreader_underlay._schedule_underlay_replace(scene.name, json_path)
        check(len(captured) == 1, "replace timer was not registered")
        result = captured[0]()
        if phases == 2 and result is not None:
            if between is not None:
                between()
            result = captured[0]()
        check(result is None, "replace did not finish")
    finally:
        bpy.app.timers.register = previous


def mesh_object(name: str, scene, location=(0.0, 0.0, 0.0)):
    mesh = bpy.data.meshes.new(name + "_mesh")
    mesh.from_pydata([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [], [(0, 1, 2)])
    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    obj.location = Vector(location)
    scene.collection.objects.link(obj)
    return obj


def close_matrix(left: Matrix, right: Matrix, tol: float = 1e-3) -> bool:
    return all(abs(left[i][j] - right[i][j]) <= tol for i in range(4) for j in range(4))


def q1_early_errors():
    scene = bpy.data.scenes.new("Q1Early")
    bpy.context.window.scene = scene
    manual = bpy.data.collections.new("UserCollection")
    scene.collection.children.link(manual)
    precious = mesh_object("PreciousObject", scene)
    manual.objects.link(precious)
    good = write_json("q1_good.json", {"root_collection": "SITE_UNDERLAY", "layers": [triangle_layer((0.2, 0.6, 0.2))]})
    build_scene.commit_underlay(good, scene=scene)
    roots_before = sorted(child.name for child in scene.collection.children)
    objects_before = sorted(obj.name for obj in scene.objects)

    broken = FOLDER / "q1_broken.json"
    broken.write_text("{", encoding="utf-8")
    wrong_shape = write_json("q1_shape.json", [1, 2, 3])
    for label, path in (("missing", str(FOLDER / "absent.json")), ("broken", str(broken)), ("shape", str(wrong_shape))):
        run_replace(scene, path, phases=1)
        check(precious.name in {obj.name for obj in scene.objects}, f"{label}: PreciousObject removed")
        check("UserCollection" in {child.name for child in scene.collection.children}, f"{label}: user collection removed")
        check(sorted(child.name for child in scene.collection.children) == roots_before, f"{label}: roots changed")
        check(sorted(obj.name for obj in scene.objects) == objects_before, f"{label}: objects changed")
        check(not dwgreader_underlay._REPLACE["active"], f"{label}: active flag stuck")
        check("Ошибка" in scene.dwgreader_status, f"{label}: status hides the error: {scene.dwgreader_status}")


def q1_staging_and_place_errors():
    scene = bpy.data.scenes.new("Q1Late")
    bpy.context.window.scene = scene
    good = write_json("q1_late.json", {"root_collection": "SITE_UNDERLAY", "layers": [triangle_layer((0.2, 0.6, 0.2))]})
    build_scene.commit_underlay(good, scene=scene)
    old_root = next(child for child in scene.collection.children if child.name.startswith("SITE_UNDERLAY"))
    old_root["keep_marker"] = "old"
    precious = mesh_object("PreciousLate", scene)

    original_build = build_scene.build

    def broken_build(*args, **kwargs):
        raise RuntimeError("сбой в середине сборки")

    build_scene.build = broken_build
    try:
        run_replace(scene, str(good), phases=1)
    finally:
        build_scene.build = original_build
    check(precious.name in {obj.name for obj in scene.objects}, "staging error removed user object")
    check(any(str(child.get("keep_marker") or "") == "old" for child in scene.collection.children), "staging error lost old underlay")
    check(not any(child.name.startswith("~p~") for child in bpy.data.collections), "staging error left parked data")
    check(not dwgreader_underlay._REPLACE["active"], "staging error left active flag")

    original_furnish = placement.furnish_underlay
    placement.furnish_underlay = lambda holder, should_cancel=None: ("сбой расстановки", False)
    manual_between = bpy.data.collections.new("ManualBetweenPhases")
    try:
        run_replace(scene, str(good), phases=2, between=lambda: scene.collection.children.link(manual_between))
    finally:
        placement.furnish_underlay = original_furnish
    check("ManualBetweenPhases" in {child.name for child in scene.collection.children}, "manual collection between phases removed")
    check(any(str(child.get("keep_marker") or "") == "old" for child in scene.collection.children), "place error lost old underlay")
    check(not any(child.name.startswith("~p~") for child in bpy.data.collections), "place error left parked data")
    check(not dwgreader_underlay._REPLACE["active"], "place error left active flag")
    check(precious.name in {obj.name for obj in scene.objects}, "place error removed user object")


def q7_rename_delete_second():
    scene = bpy.data.scenes.new("Q7Rename")
    bpy.context.window.scene = scene
    scene.dwgreader_auto_trees = False
    scene.dwgreader_auto_maf = False
    good = write_json("q7.json", {"root_collection": "SITE_UNDERLAY", "layers": [triangle_layer((0.3, 0.3, 0.7))]})
    captured: list = []
    previous = bpy.app.timers.register
    bpy.app.timers.register = lambda fn, first_interval=0.05, **kw: captured.append(fn)
    try:
        dwgreader_underlay._schedule_underlay_replace(scene.name, str(good))
        check(captured[0]() == 0.01, "first phase did not yield")
        scene.name = "Q7Renamed"
        second: list = []
        bpy.app.timers.register = lambda fn, first_interval=0.05, **kw: second.append(fn)
        dwgreader_underlay._schedule_underlay_replace("Q7Renamed", str(good))
        check(not second, "second concurrent job was accepted")
        bpy.app.timers.register = lambda fn, first_interval=0.05, **kw: captured.append(fn)
        check(captured[0]() is None, "renamed scene did not finish")
    finally:
        bpy.app.timers.register = previous
    check(any(child.name.startswith("SITE_UNDERLAY") for child in scene.collection.children), "rename lost new underlay")
    check(not any(child.name.startswith("~p~") for child in bpy.data.collections), "rename left parked data")
    check(not dwgreader_underlay._REPLACE["active"], "rename left active flag")

    doomed = bpy.data.scenes.new("Q7Doomed")
    bpy.context.window.scene = doomed
    captured = []
    bpy.app.timers.register = lambda fn, first_interval=0.05, **kw: captured.append(fn)
    try:
        dwgreader_underlay._schedule_underlay_replace(doomed.name, str(good))
        check(captured[0]() == 0.01, "doomed first phase did not yield")
        bpy.context.window.scene = scene
        bpy.data.scenes.remove(doomed)
        check(captured[0]() is None, "deleted scene phase did not exit")
    finally:
        bpy.app.timers.register = previous
    check(not dwgreader_underlay._REPLACE["active"], "deleted scene left active flag")


def q2_material_isolation():
    scene_a = bpy.data.scenes.new("Q2A")
    scene_b = bpy.data.scenes.new("Q2B")
    green = write_json("q2_green.json", {"root_collection": "SITE_UNDERLAY", "layers": [triangle_layer((0.1, 0.8, 0.1))]})
    red = write_json("q2_red.json", {"root_collection": "SITE_UNDERLAY", "layers": [triangle_layer((0.9, 0.1, 0.1))]})
    build_scene.commit_underlay(green, scene=scene_a)
    obj_a = next(obj for obj in scene_a.objects if obj.type == "MESH")
    mat_a = obj_a.data.materials[0]
    build_scene.commit_underlay(red, scene=scene_b)
    obj_b = next(obj for obj in scene_b.objects if obj.type == "MESH")
    mat_b = obj_b.data.materials[0]
    check(mat_a != mat_b, "scenes share one material datablock")
    check(abs(mat_a.diffuse_color[0] - 0.1) < 1e-4 and abs(mat_a.diffuse_color[1] - 0.8) < 1e-4, f"material A recolored: {tuple(mat_a.diffuse_color)}")
    principled_a = next(node for node in mat_a.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
    base = principled_a.inputs["Base Color"].default_value
    check(abs(base[0] - 0.1) < 1e-4 and abs(base[1] - 0.8) < 1e-4, f"shader A recolored: {tuple(base)}")
    build_scene.commit_underlay(green, scene=scene_a)
    principled_a = next(node for node in mat_a.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
    base = principled_a.inputs["Base Color"].default_value
    check(abs(base[1] - 0.8) < 1e-4, "reimport A changed material A")
    broken = FOLDER / "q2_broken.json"
    broken.write_text("{", encoding="utf-8")
    try:
        build_scene.stage_underlay(broken, scene=scene_b)
    except json.JSONDecodeError:
        pass
    check(abs(mat_a.diffuse_color[1] - 0.8) < 1e-4, "failed import B changed material A")
    check(abs(mat_b.diffuse_color[0] - 0.9) < 1e-4, "material B lost its color")


def q3_safe_revert():
    scene_a = bpy.data.scenes.new("Q3A")
    scene_b = bpy.data.scenes.new("Q3B")
    bpy.context.window.scene = scene_a

    scene_changes.arm(scene_a)
    shared = mesh_object("SharedAnswer", scene_a)
    scene_b.collection.objects.link(shared)
    card = scene_changes.take_result(scene_a)
    check(card is not None, "shared object answer produced no card")
    result = scene_changes.revert(card["checkpoint"], scene_a)
    check(result.status == "ok", f"shared revert status {result.status}: {result.note}")
    check(shared.name in {obj.name for obj in scene_b.objects}, "revert removed object from scene B")
    check(shared.name not in {obj.name for obj in scene_a.objects}, "revert left answer object in scene A")

    probe = mesh_object("Q3Probe", scene_a)
    bpy.context.view_layer.update()
    scene_changes.arm(scene_a)
    probe.location.x = 1.0
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene_a)
    check(card is not None, "move answer produced no card")
    manual = mesh_object("ManualLater", scene_a, location=(5.0, 5.0, 0.0))
    result = scene_changes.revert(card["checkpoint"], scene_a)
    check(manual.name in {obj.name for obj in scene_a.objects}, "revert removed manual object created after answer")
    check(result.status == "ok", f"manual-later revert status {result.status}: {result.note}")
    check(abs(probe.location.x) < 1e-4, "probe not restored")

    scene_changes.arm(scene_a)
    probe.location.x = 2.0
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene_a)
    probe.location.x = 7.0
    bpy.context.view_layer.update()
    result = scene_changes.revert(card["checkpoint"], scene_a)
    check(result.status == "partial", "user edit after answer was silently overwritten")
    check(abs(probe.location.x - 7.0) < 1e-4, "user edit after answer was overwritten")

    scene_changes.arm(scene_a)
    probe.location.x = 3.0
    bpy.context.view_layer.update()
    card1 = scene_changes.take_result(scene_a)
    scene_changes.arm(scene_a)
    probe.location.x = 4.0
    bpy.context.view_layer.update()
    card2 = scene_changes.take_result(scene_a)
    result = scene_changes.revert(card1["checkpoint"], scene_a)
    check(result.status == "partial", "old card revert claimed full success")
    check(abs(probe.location.x - 4.0) < 1e-4, "old card revert clobbered newer answer")
    scene_changes.keep(card2["checkpoint"])

    twin_a = mesh_object("TwinA", scene_a)
    twin_b = bpy.data.objects.new("TwinB", twin_a.data)
    scene_a.collection.objects.link(twin_b)
    bpy.context.view_layer.update()
    scene_changes.arm(scene_a)
    twin_a.data.vertices[0].co = (9.0, 9.0, 9.0)
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene_a)
    check(card is not None, "shared mesh edit invisible")
    result = scene_changes.revert(card["checkpoint"], scene_a)
    check(result.status == "partial", "shared mesh revert claimed success")
    check(tuple(twin_a.data.vertices[0].co) == (9.0, 9.0, 9.0), "shared mesh was mutated by revert")


def q4_parent_transforms():
    scene = bpy.data.scenes.new("Q4")
    bpy.context.window.scene = scene
    parent = bpy.data.objects.new("Q4Parent", None)
    parent.location = Vector((10.0, 0.0, 0.0))
    scene.collection.objects.link(parent)
    child = mesh_object("Q4Child", scene, location=(1.0, 0.0, 0.0))
    child.parent = parent
    bpy.context.view_layer.update()
    world_before = child.matrix_world.copy()
    check(abs(world_before.translation.x - 11.0) < 1e-4, "setup world position wrong")
    scene_changes.arm(scene)
    child.location.x = 2.0
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene)
    result = scene_changes.revert(card["checkpoint"], scene)
    bpy.context.view_layer.update()
    check(result.status == "ok", f"parent translation revert {result.status}: {result.note}")
    check(abs(child.matrix_world.translation.x - 11.0) < 1e-3, f"double parent transform: {child.matrix_world.translation.x}")
    check(abs(child.location.x - 1.0) < 1e-4, "local transform not restored")

    parent.rotation_euler = Euler((0.0, 0.0, 1.5707963))
    parent.scale = Vector((2.0, 3.0, 1.0))
    bpy.context.view_layer.update()
    world_before = child.matrix_world.copy()
    scene_changes.arm(scene)
    child.location = Vector((3.0, 1.0, 0.0))
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene)
    result = scene_changes.revert(card["checkpoint"], scene)
    bpy.context.view_layer.update()
    check(result.status == "ok", f"rotated parent revert {result.status}: {result.note}")
    check(close_matrix(child.matrix_world, world_before), "rotated+scaled parent restore wrong")

    grand = bpy.data.objects.new("Q4Grand", None)
    grand.location = Vector((0.0, 5.0, 0.0))
    scene.collection.objects.link(grand)
    parent.parent = grand
    child.rotation_mode = "QUATERNION"
    child.rotation_quaternion = Quaternion((0.9238795, 0.0, 0.0, 0.3826834))
    child.scale = Vector((-1.0, 2.0, 0.5))
    bpy.context.view_layer.update()
    world_before = child.matrix_world.copy()
    basis_before = child.matrix_basis.copy()
    scene_changes.arm(scene)
    child.location = Vector((4.0, 2.0, 1.0))
    child.rotation_quaternion = Quaternion((1.0, 0.0, 0.0, 0.0))
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene)
    result = scene_changes.revert(card["checkpoint"], scene)
    bpy.context.view_layer.update()
    check(result.status == "ok", f"hierarchy/quaternion revert {result.status}: {result.note}")
    check(close_matrix(child.matrix_world, world_before), "hierarchy restore wrong")
    check(close_matrix(child.matrix_basis, basis_before), "basis restore wrong")
    check(child.rotation_mode == "QUATERNION", "rotation mode lost")

    other = bpy.data.objects.new("Q4Other", None)
    other.location = Vector((100.0, 0.0, 0.0))
    scene.collection.objects.link(other)
    bpy.context.view_layer.update()
    world_before = child.matrix_world.copy()
    scene_changes.arm(scene)
    child.parent = other
    child.matrix_parent_inverse = Matrix.Identity(4)
    bpy.context.view_layer.update()
    card = scene_changes.take_result(scene)
    result = scene_changes.revert(card["checkpoint"], scene)
    bpy.context.view_layer.update()
    check(result.status == "ok", f"reparent revert {result.status}: {result.note}")
    check(child.parent == parent, "parent not restored")
    check(close_matrix(child.matrix_world, world_before), "reparent restore wrong")


def q5_real_changes():
    scene = bpy.data.scenes.new("Q5")
    bpy.context.window.scene = scene
    obj = mesh_object("Q5Bevel", scene)
    bevel = obj.modifiers.new("Bevel", "BEVEL")
    bevel.width = 0.1
    bpy.context.view_layer.update()
    before = scene_changes.capture_scene(scene)
    bevel.width = 0.5
    changes = scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene))
    check(not scene_changes.is_empty(changes), "Bevel.width change invisible")

    material = bpy.data.materials.new("Q5Mat")
    material.use_nodes = True
    principled = next(node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
    principled.inputs["Roughness"].default_value = 0.5
    obj.data.materials.append(material)
    bpy.context.view_layer.update()
    before = scene_changes.capture_scene(scene)
    principled.inputs["Roughness"].default_value = 0.9
    changes = scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene))
    check(not scene_changes.is_empty(changes), "Roughness change invisible")
    scene_changes.arm(scene)
    principled.inputs["Roughness"].default_value = 0.2
    card = scene_changes.take_result(scene)
    result = scene_changes.revert(card["checkpoint"], scene)
    check(result.status == "ok", f"roughness revert {result.status}: {result.note}")
    check(abs(principled.inputs["Roughness"].default_value - 0.9) < 1e-4, "roughness not restored")

    topo = mesh_object("Q5Topo", scene)
    topo.data.clear_geometry()
    topo.data.from_pydata(
        [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0)],
        [],
        [(0, 1, 2), (0, 2, 3)],
    )
    topo.data.update()
    bpy.context.view_layer.update()
    before = scene_changes.capture_scene(scene)
    topo.data.clear_geometry()
    topo.data.from_pydata(
        [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), (0.0, 1.0, 0.0)],
        [],
        [(0, 1, 2, 3)],
    )
    topo.data.update()
    bpy.context.view_layer.update()
    changes = scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene))
    check(not scene_changes.is_empty(changes), "topology change invisible")

    camera_data = bpy.data.cameras.new("Q5Cam")
    camera = bpy.data.objects.new("Q5Cam", camera_data)
    scene.collection.objects.link(camera)
    scene.camera = camera
    bpy.context.view_layer.update()
    before = scene_changes.capture_scene(scene)
    scene.camera = None
    changes = scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene))
    check(not scene_changes.is_empty(changes), "camera removal invisible")
    check(bool(changes["camera"]), "camera removal has no card entry")
    scene.camera = camera
    scene_changes.arm(scene)
    scene.camera = None
    card = scene_changes.take_result(scene)
    check(card is not None, "camera removal produced no card")
    result = scene_changes.revert(card["checkpoint"], scene)
    check(result.status == "ok", f"camera revert {result.status}: {result.note}")
    check(scene.camera == camera, "camera not restored")


def q8b_shared_mesh_capture():
    scene = bpy.data.scenes.new("Q8B")
    bpy.context.window.scene = scene
    mesh = bpy.data.meshes.new("Q8Shared")
    coords = [(float(i), float(i % 7), 0.0) for i in range(2000)]
    mesh.from_pydata(coords, [], [])
    mesh.update()
    for index in range(300):
        obj = bpy.data.objects.new(f"Q8Inst{index}", mesh)
        scene.collection.objects.link(obj)
    bpy.context.view_layer.update()
    cache: dict = {}
    before = scene_changes.capture_scene(scene, cache)
    check(cache.get("mesh_walks") == 1, f"shared mesh walked {cache.get('mesh_walks')} times for 300 instances")
    mesh.vertices[0].co = (500.0, 500.0, 500.0)
    bpy.context.view_layer.update()
    changes = scene_changes.diff_snapshots(before, scene_changes.capture_scene(scene))
    check(not scene_changes.is_empty(changes), "shared mesh edit invisible on recapture")


def q6_context_and_baseline():
    scene_a = bpy.data.scenes.new("Q6A")
    scene_b = bpy.data.scenes.new("Q6B")
    bpy.context.window.scene = scene_a
    key_a = scene_chat.scene_key(scene_a)
    scene_chat.scene_key(scene_b)
    uid_a = int(scene_a.session_uid)

    spec = importlib.util.spec_from_file_location(
        "dwg_mcp_addon_probe", ADDON / "dwgreader_underlay" / "mcp_for_blender" / "addon.py"
    )
    mcp_addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcp_addon)
    guard = {"scene_key": key_a, "scene_uid": uid_a, "job_id": 1}
    check(mcp_addon._dwg_guard_refusal(guard) is None, "matching guard refused")
    bpy.context.window.scene = scene_b
    check(mcp_addon._dwg_guard_refusal(guard) is not None, "scene switch before timer was allowed")
    bpy.context.window.scene = scene_a
    copied = scene_a.copy()
    check(mcp_addon._dwg_guard_refusal({"scene_key": key_a, "scene_uid": uid_a, "job_id": 1}) is None, "original refused after copy")
    bpy.context.window.scene = copied
    check(mcp_addon._dwg_guard_refusal(guard) is not None, "copied scene with same key was allowed")
    bpy.context.window.scene = scene_a
    bpy.data.scenes.remove(copied)

    probe = mesh_object("Q6Probe", scene_a)
    bpy.context.view_layer.update()
    scene_changes.arm(scene_a)
    job_id = scene_chat.begin_job(scene_a)
    check(job_id > 0, "begin_job failed")
    scene_chat._observe_scene()
    check(not scene_changes._PENDING.get("conflict"), "baseline observation flagged conflict")
    scene_chat._note_tool_start(job_id)
    probe.location.x = 3.0
    bpy.context.view_layer.update()
    scene_chat._note_tool_done(job_id)
    scene_chat._observe_scene()
    check(not scene_changes._PENDING.get("conflict"), "own tool flagged as manual conflict")
    probe.location.x = 9.0
    bpy.context.view_layer.update()
    scene_chat._OBSERVED["at"] = 0.0
    scene_chat._observe_scene()
    check(bool(scene_changes._PENDING.get("conflict")), "manual edit after tool not detected")

    scene_changes._PENDING["conflict"] = False
    probe.location.x = 12.0
    bpy.context.view_layer.update()
    scene_chat._note_tool_start(job_id)
    check(bool(scene_changes._PENDING.get("conflict")), "manual edit before tool not detected")
    scene_chat._note_tool_done(job_id)

    scene_chat._FILE_GEN["value"] += 1
    check(not scene_chat._job_scene_current(), "file reload with same path did not invalidate job")
    scene_chat._FILE_GEN["value"] -= 1
    check(scene_chat._job_scene_current(), "job wrongly invalidated after generation restore")

    scene_chat._TLS.job_id = job_id + 999
    try:
        scene_chat._run_tool("get_scene_info", {})
        raise AssertionError("stale worker tool was allowed")
    except scene_chat.ChatError as exc:
        check("устарело" in str(exc), f"stale refusal wording: {exc}")
    finally:
        scene_chat._TLS.job_id = job_id
    scene_chat.release_job(job_id)
    scene_changes.clear_checkpoints()


def main() -> None:
    registered = False
    try:
        dwgreader_underlay.register()
        registered = True
        section("q1_early_errors", q1_early_errors)
        section("q1_staging_and_place_errors", q1_staging_and_place_errors)
        section("q7_rename_delete_second", q7_rename_delete_second)
        section("q2_material_isolation", q2_material_isolation)
        section("q3_safe_revert", q3_safe_revert)
        section("q4_parent_transforms", q4_parent_transforms)
        section("q5_real_changes", q5_real_changes)
        section("q8b_shared_mesh_capture", q8b_shared_mesh_capture)
        section("q6_context_and_baseline", q6_context_and_baseline)
    finally:
        scene_changes.clear_checkpoints()
        if registered:
            dwgreader_underlay.unregister()
    if FAILURES:
        print("BLENDER_REAUDIT_FAIL")
        for item in FAILURES:
            print(f"  {item}")
        raise SystemExit(1)
    print("BLENDER_REAUDIT_OK")


if __name__ == "__main__":
    main()