"""Сборка подложки в текущей сцене Blender. Файл .blend не сохраняет."""

from __future__ import annotations

import contextvars
import json
import sys
from pathlib import Path

import bpy
from mathutils import Quaternion, Vector

from .placement_math import cluster_boxes, is_playground_layer, playground_fill_kind, tagged_mesh_parts


ROOT_NAME = "SITE_UNDERLAY"
# Пятна ближе этого зазора остаются одним объектом. Рамка и соседний чертёж уходят в свой.
LAYER_PART_GAP_M = 10.0
# Имя файла в комплекте и размер одной клетки текстуры в метрах плана.
SURFACE_TEXTURES = {
    "grass": ("grass.jpg", 32.0),
    "tile": ("pavers.jpg", 16.0),
    "sidewalk": ("sidewalk.jpg", 16.0),
    "asphalt": ("asphalt.png", 16.0),
}


def surface_texture_key(assigned: str | None) -> str | None:
    """Ключ, который уже выбрала модель. Имя слоя здесь не разбирается."""
    key = str(assigned or "").strip().lower()
    if key in SURFACE_TEXTURES:
        return key
    return None


# Пятно площадки красится само, без текстуры покрытия. Отдых и техника сюда не входят.
PLAYGROUND_DRAW = {
    "children": (1.0, 0.85, 0.1),
    "sports": (0.25, 0.55, 0.95),
}


def playground_draw(layer_name: str) -> tuple[str, list[float]] | None:
    """Жёлтый для детской площадки, голубой для спортивной. Иначе цвет слоя не трогается."""
    if not is_playground_layer(layer_name):
        return None
    kind = playground_fill_kind(layer_name)
    red, green, blue = PLAYGROUND_DRAW[kind]
    return kind, [red, green, blue]


def paint_playground_object(obj, kind: str, scene=None) -> None:
    """Красит полигон цветом выбранного типа. Общий материал слоя не перекрашивается."""
    color = PLAYGROUND_DRAW.get(str(kind or ""))
    if color is None:
        return
    material = ensure_material(f"playground_{kind}", [color[0], color[1], color[2]], None, scene)
    data = getattr(obj, "data", None)
    slots = getattr(data, "materials", None)
    if slots is not None:
        try:
            slots.clear()
        except Exception:
            while len(slots):
                slots.pop()
        slots.append(material)
    obj.color = (color[0], color[1], color[2], 1.0)
    try:
        obj["playground_kind"] = str(kind)
    except Exception:
        pass


def safe_name(text: str, fallback: str = "NO_LAYER") -> str:
    value = str(text or "").replace("\n", " ").replace("/", "_").replace("\\", "_").strip()
    value = value.strip(".") or fallback
    return value[:63]


def part_object_name(base: str, index: int, count: int) -> str:
    if count <= 1:
        return safe_name(base)
    suffix = f"_{index}"
    stem = safe_name(base)[: 63 - len(suffix)]
    return f"{stem}{suffix}"


def ensure_collection(name: str, parent: bpy.types.Collection) -> bpy.types.Collection:
    for child in parent.children:
        if child.name == name:
            return child
    collection = bpy.data.collections.new(name)
    parent.children.link(collection)
    return collection


def _unlink_from_parents(collection: bpy.types.Collection) -> None:
    for scene in bpy.data.scenes:
        if collection.name in scene.collection.children:
            scene.collection.children.unlink(collection)
    for parent in list(bpy.data.collections):
        if parent == collection:
            continue
        if collection.name in parent.children:
            parent.children.unlink(collection)


def _remove_collection(collection: bpy.types.Collection, scene=None) -> None:
    if scene is not None and _linked_elsewhere(collection, scene):
        _unlink_collection_from_scene(collection, scene)
        return
    _unlink_from_parents(collection)
    try:
        bpy.data.collections.remove(collection, do_unlink=True)
    except TypeError:
        bpy.data.collections.remove(collection)


def unlink_tree(collection: bpy.types.Collection, scene=None) -> None:
    for child in list(collection.children):
        if scene is not None and _linked_elsewhere(child, scene):
            try:
                if child.name in collection.children:
                    collection.children.unlink(child)
            except ReferenceError:
                pass
            continue
        unlink_tree(child, scene)
        try:
            if child.name in collection.children:
                collection.children.unlink(child)
        except ReferenceError:
            pass
        _remove_collection(child, scene)
    for obj in list(collection.objects):
        _delete_object(obj, scene)


def _delete_object(obj: bpy.types.Object, scene=None) -> None:
    if scene is not None and _object_elsewhere(obj, scene):
        _unlink_object_from_exclusive(obj, scene)
        return
    mesh = getattr(obj, "data", None)
    shared_mesh = scene is not None and _mesh_used_elsewhere(mesh, obj, scene)
    bpy.data.objects.remove(obj, do_unlink=True)
    if shared_mesh:
        return
    if mesh is not None and getattr(mesh, "users", 1) == 0 and isinstance(mesh, bpy.types.Mesh):
        bpy.data.meshes.remove(mesh)


def _is_underlay_collection(collection: bpy.types.Collection, name: str) -> bool:
    return (
        collection.name == name
        or collection.name.startswith(f"{name}.")
        or collection.get("dxf_source") is not None
    )


def remove_root(name: str, scene=None) -> None:
    """Удаляет подложку только из целевой сцены.

    Имя SITE_UNDERLAY и свойство dxf_layer сами по себе объект не удаляют:
    он должен входить в дерево этой сцены и в этот импорт.
    """
    scene = resolve_scene(scene)
    clear_sheet_cache()
    for root in _underlay_roots(name, scene):
        try:
            release_tree(root, scene)
        except ReferenceError:
            continue
    layer = getattr(bpy.context, "view_layer", None)
    if layer is not None:
        try:
            layer.update()
        except Exception:
            return


def reset_root(name: str, scene: bpy.types.Scene | None = None) -> bpy.types.Collection:
    scene = resolve_scene(scene)
    remove_root(name, scene)
    root = bpy.data.collections.new(name)
    if scene is not None and getattr(scene, "collection", None) is not None:
        try:
            root[_OWNER_KEY] = _scene_token(scene)
        except Exception:
            pass
        scene.collection.children.link(root)
    return root


def _shader_node(tree: bpy.types.NodeTree | None, bl_type: str):
    if tree is None:
        return None
    return next((node for node in tree.nodes if node.type == bl_type), None)


def _rgba(color: list[float]) -> tuple[float, float, float, float]:
    rgb = [float(channel) for channel in (list(color) + [0.55, 0.55, 0.55])[:3]]
    return rgb[0], rgb[1], rgb[2], 1.0


def _surface_image(filename: str):
    path = Path(__file__).resolve().parent / "textures" / filename
    if not path.is_file():
        return None
    try:
        image = bpy.data.images.load(str(path), check_existing=True)
    except Exception:
        return None
    try:
        image.colorspace_settings.name = "sRGB"
    except Exception:
        pass
    try:
        if image.packed_file is None:
            image.pack()
    except Exception:
        pass
    return image


def _flat_material(name: str, rgba: tuple[float, float, float, float], scene=None) -> bpy.types.Material:
    material = _material_for_edit(name, scene)
    material.use_nodes = True
    material.diffuse_color = rgba
    principled = _shader_node(material.node_tree, "BSDF_PRINCIPLED")
    if principled is not None:
        principled.inputs["Base Color"].default_value = rgba
        principled.inputs["Roughness"].default_value = 1.0
        if "Specular IOR Level" in principled.inputs:
            principled.inputs["Specular IOR Level"].default_value = 0.0
        if "Emission Color" in principled.inputs:
            principled.inputs["Emission Color"].default_value = rgba
        if "Emission Strength" in principled.inputs:
            principled.inputs["Emission Strength"].default_value = 0.25
    return material


def _textured_material(name: str, rgba: tuple[float, float, float, float], image, scene=None) -> bpy.types.Material:
    material = _material_for_edit(name, scene)
    material.use_nodes = True
    material.diffuse_color = rgba
    tree = material.node_tree
    principled = _shader_node(tree, "BSDF_PRINCIPLED")
    image_node = _shader_node(tree, "TEX_IMAGE")
    if image_node is None and tree is not None:
        image_node = tree.nodes.new("ShaderNodeTexImage")
    if image_node is not None:
        image_node.image = image
        image_node.interpolation = "Linear"
        image_node.extension = "REPEAT"
    if principled is not None and image_node is not None and tree is not None:
        socket = principled.inputs["Base Color"]
        for link in list(socket.links):
            tree.links.remove(link)
        tree.links.new(image_node.outputs["Color"], socket)
        principled.inputs["Roughness"].default_value = 1.0
        if "Specular IOR Level" in principled.inputs:
            principled.inputs["Specular IOR Level"].default_value = 0.0
        if "Emission Strength" in principled.inputs:
            principled.inputs["Emission Strength"].default_value = 0.0
    return material


def ensure_material(
    category: str, color: list[float], texture_key: str | None = None, scene=None,
) -> bpy.types.Material:
    rgba = _rgba(color)
    spec = SURFACE_TEXTURES.get(texture_key or "")
    image = _surface_image(spec[0]) if spec else None
    if image is None:
        return _flat_material(f"MAT_{safe_name(category, 'fill')}", rgba, scene)
    material = _textured_material(f"MAT_{safe_name(texture_key, 'fill')}", rgba, image, scene)
    try:
        material["dwgreader_surface"] = str(texture_key)
    except Exception:
        pass
    return material


def assign_plan_uv(mesh, tile_m: float) -> None:
    """Клетка текстуры ложится на tile_m метров плана и повторяется."""
    layer = mesh.uv_layers.new(name="Plan") if not mesh.uv_layers else mesh.uv_layers[0]
    mesh.uv_layers.active = layer
    for polygon in mesh.polygons:
        for loop_index in polygon.loop_indices:
            vertex = mesh.vertices[mesh.loops[loop_index].vertex_index]
            layer.data[loop_index].uv = (vertex.co.x / tile_m, vertex.co.y / tile_m)


def relax_view_clip(context: bpy.types.Context, span: float = 0.0) -> None:
    """Дальняя плоскость вида по умолчанию 1000 м. Рамка участка в километрах иначе пустая."""
    clip_end = max(1_000_000.0, float(span) * 8.0)
    screen = context.screen
    screens = [screen] if screen is not None else list(bpy.data.screens)
    for item in screens:
        for area in item.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type != "VIEW_3D":
                    continue
                space.clip_start = 0.01
                space.clip_end = clip_end


def apply_plan_viewport() -> None:
    """Solid + плоский свет. Текстура видна на газоне и покрытиях, остальные группы остаются цветом материала."""
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type != "VIEW_3D":
                    continue
                space.shading.type = "SOLID"
                space.shading.light = "FLAT"
                space.shading.color_type = "TEXTURE"
                space.shading.show_object_outline = True
                space.shading.background_type = "THEME"
                if space.region_3d is not None:
                    space.region_3d.view_perspective = "ORTHO"


def frame_collection(context: bpy.types.Context, root: bpy.types.Collection) -> None:
    """Кадр вида без bpy.ops: вызов view_selected из модальной генерации оставлял скролл панели мёртвым."""
    if getattr(bpy.app, "background", False):
        return
    layer_objects = set(context.view_layer.objects)
    for obj in layer_objects:
        obj.select_set(False)

    mins: Vector | None = None
    maxs: Vector | None = None

    def walk(collection: bpy.types.Collection) -> None:
        nonlocal mins, maxs
        for obj in collection.objects:
            if obj.name in layer_objects:
                obj.select_set(True)
                context.view_layer.objects.active = obj
            if obj.bound_box is None:
                continue
            for corner in obj.bound_box:
                world = obj.matrix_world @ Vector(corner)
                if mins is None or maxs is None:
                    mins = Vector(world)
                    maxs = Vector(world)
                else:
                    mins.x, mins.y, mins.z = min(mins.x, world.x), min(mins.y, world.y), min(mins.z, world.z)
                    maxs.x, maxs.y, maxs.z = max(maxs.x, world.x), max(maxs.y, world.y), max(maxs.z, world.z)
        for child in collection.children:
            walk(child)

    walk(root)
    if mins is None or maxs is None or context.view_layer.objects.active is None:
        return
    size = maxs - mins
    span = max(size.x, size.y, size.z)
    relax_view_clip(context, span)
    screen = context.screen
    screens = [screen] if screen is not None else list(bpy.data.screens)
    center = (mins + maxs) * 0.5
    for item in screens:
        for area in item.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((region for region in area.regions if region.type == "WINDOW"), None)
            space = area.spaces.active
            region_3d = space.region_3d if space.type == "VIEW_3D" else None
            if region is None or region_3d is None or region.height <= 0:
                continue
            aspect = region.width / region.height
            half_height = max(size.y * 0.5, (size.x * 0.5) / aspect, 1.0)
            region_3d.view_location = center
            region_3d.view_distance = half_height * (2.4 if region_3d.view_perspective == "PERSP" else 1.15)
            region_3d.update()
            return


SHEET_GAP_M = 200.0
_SHEET_CACHE: dict[str, object] = {"key": None, "groups": []}
_PARK_KEY = "dwgreader_parked_name"
_BUILD_ROOT_KEY = "dwgreader_build_root"
_OWNER_KEY = "dwgreader_owner_scene"
_MATERIAL_INPUTS = ("Base Color", "Roughness", "Specular IOR Level", "Emission Color", "Emission Strength")
_ACTIVE_SCENE: contextvars.ContextVar = contextvars.ContextVar("dwgreader_active_scene", default=None)


def clear_sheet_cache() -> None:
    _SHEET_CACHE["key"] = None
    _SHEET_CACHE["groups"] = []


def world_box(obj: bpy.types.Object) -> tuple[float, float, float, float]:
    corners = []
    if obj.bound_box is not None:
        corners = [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]
    if corners:
        xs = [corner.x for corner in corners]
        ys = [corner.y for corner in corners]
        if max(xs) - min(xs) > 1e-6 or max(ys) - min(ys) > 1e-6:
            return (min(xs), min(ys), max(xs), max(ys))
    point = obj.matrix_world.translation
    return (point.x, point.y, point.x, point.y)


def _sheet_identity(objects: list[bpy.types.Object]) -> tuple[tuple[str, int], ...] | None:
    try:
        return tuple(sorted((obj.name, int(obj.as_pointer())) for obj in objects))
    except ReferenceError:
        return None


def _same_sheet_objects(cached: object, objects: list[bpy.types.Object]) -> bool:
    if not isinstance(cached, list):
        return False
    try:
        cached_ids = sorted(int(obj.as_pointer()) for group in cached for obj in group)
        live_ids = sorted(int(obj.as_pointer()) for obj in objects)
    except ReferenceError:
        return False
    return cached_ids == live_ids


def sheet_groups(root: bpy.types.Collection, gap: float) -> list[list[bpy.types.Object]]:
    """Отдельные чертежи на одном листе: объекты дальше gap друг от друга."""
    objects = [obj for obj in root.all_objects if obj.type != "EMPTY"]
    key = (_sheet_identity(objects), round(float(gap), 3))
    cached = _SHEET_CACHE["groups"]
    if key[0] is not None and _SHEET_CACHE["key"] == key and _same_sheet_objects(cached, objects):
        return cached
    boxes = [world_box(obj) for obj in objects]
    groups = [[objects[index] for index in members] for members in cluster_boxes(boxes, gap)]
    _SHEET_CACHE["key"] = key
    _SHEET_CACHE["groups"] = groups
    return groups


def sheet_size(objects: list[bpy.types.Object]) -> tuple[float, float]:
    boxes = [world_box(obj) for obj in objects]
    if not boxes:
        return (0.0, 0.0)
    return (
        max(box[2] for box in boxes) - min(box[0] for box in boxes),
        max(box[3] for box in boxes) - min(box[1] for box in boxes),
    )


def frame_objects(
    context: bpy.types.Context,
    objects: list[bpy.types.Object],
    others: list[bpy.types.Object] | None = None,
) -> None:
    """Кадр сверху на выбранный чертёж. Остальные чертежи листа скрываются в виде, не удаляются."""
    if getattr(bpy.app, "background", False):
        return
    layer = context.view_layer.objects
    for obj in list(layer):
        obj.select_set(False)
    for obj in others or []:
        if obj.name in layer:
            obj.hide_set(True)
            obj.select_set(False)
    mins: Vector | None = None
    maxs: Vector | None = None
    for obj in objects:
        if obj.name in layer:
            obj.hide_set(False)
            obj.select_set(True)
            context.view_layer.objects.active = obj
        if obj.bound_box is None:
            point = obj.matrix_world.translation
            corners = [point]
        else:
            corners = [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]
        for world in corners:
            if mins is None or maxs is None:
                mins = Vector(world)
                maxs = Vector(world)
            else:
                mins.x, mins.y, mins.z = min(mins.x, world.x), min(mins.y, world.y), min(mins.z, world.z)
                maxs.x, maxs.y, maxs.z = max(maxs.x, world.x), max(maxs.y, world.y), max(maxs.z, world.z)
    if mins is None or maxs is None:
        return
    size = maxs - mins
    span = max(size.x, size.y, size.z, 1.0)
    reach = max(span, abs(mins.x), abs(mins.y), abs(maxs.x), abs(maxs.y))
    relax_view_clip(context, reach)
    screen = context.screen
    screens = [screen] if screen is not None else list(bpy.data.screens)
    center = (mins + maxs) * 0.5
    for item in screens:
        for area in item.areas:
            if area.type != "VIEW_3D":
                continue
            region = next((region for region in area.regions if region.type == "WINDOW"), None)
            space = area.spaces.active
            region_3d = space.region_3d if space.type == "VIEW_3D" else None
            if region is None or region_3d is None or region.height <= 0:
                continue
            aspect = region.width / region.height
            half_height = max(size.y * 0.5, (size.x * 0.5) / aspect, 1.0)
            region_3d.view_perspective = "ORTHO"
            region_3d.view_rotation = Quaternion((1.0, 0.0, 0.0, 0.0))
            region_3d.view_location = center
            region_3d.view_distance = half_height * 1.35
            region_3d.update()
            return


def drop_objects(objects: list[bpy.types.Object], root: bpy.types.Collection | None = None) -> int:
    scene = resolve_scene()
    if root is not None and scene is not None and _linked_elsewhere(root, scene):
        root = cow_scene_collection(root, scene)
    removed = 0
    for obj in objects:
        try:
            _delete_object(obj, scene)
            removed += 1
        except ReferenceError:
            continue
    if root is not None:
        _prune_empty(root, scene)
    clear_sheet_cache()
    return removed


def _prune_empty(collection: bpy.types.Collection, scene=None) -> None:
    for child in list(collection.children):
        _prune_empty(child, scene)
        try:
            if not child.objects and not child.children:
                _remove_collection(child, scene)
        except ReferenceError:
            continue


SPLIT_MODES = ("layer", "polygon", "gap")


def layer_parts(layer: dict, vertices, faces, split_mode: str, part_gap_m: float):
    """Части слоя и пятна каждой части: число треугольников и площадь в м² сцены."""
    counts = [int(item) for item in (layer.get("polygon_faces") or [])]
    areas = [float(item) for item in (layer.get("polygon_areas") or [])]
    return tagged_mesh_parts(vertices, faces, split_mode, float(part_gap_m), counts, areas)


def _ensure_vendor_path() -> None:
    """Библиотеки появляются после включения аддона, поэтому путь ставим перед импортом."""
    vendor = Path(__file__).resolve().parent / "vendor"
    folder = str(vendor)
    if vendor.is_dir() and folder not in sys.path:
        sys.path.insert(0, folder)


def build(
    json_path: Path,
    part_gap_m: float = LAYER_PART_GAP_M,
    split_mode: str = "polygon",
    by_type: bool = True,
    scene: bpy.types.Scene | None = None,
    root_name: str | None = None,
    clear_existing: bool = True,
) -> int:
    _ensure_vendor_path()
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    root_name = str(root_name or payload.get("root_collection") or ROOT_NAME)
    origin = payload.get("origin") or [0.0, 0.0]
    _MATERIAL_CACHE.clear()
    root = reset_root(root_name, scene) if clear_existing else _link_new_root(root_name, scene)
    root["dxf_source"] = str(payload.get("source") or "")
    root["origin_x"] = float(origin[0])
    root["origin_y"] = float(origin[1])
    root["scale"] = float(payload.get("scale") or 1.0)
    root["units"] = str(payload.get("units") or "unknown")
    root["split_mode"] = split_mode
    if split_mode not in SPLIT_MODES:
        split_mode = "polygon"

    used_names: set[str] = set()
    built = 0
    from dxf_read.building_contract import building_admission, visible_in_underlay

    for index, layer in enumerate(payload.get("layers") or []):
        if not visible_in_underlay(layer):
            continue
        dxf_layer = str(layer.get("dxf_layer") or f"layer_{index}")
        category = str(layer.get("category") or "pavement")
        color = layer.get("color") or [0.55, 0.55, 0.55]
        parent = ensure_collection(safe_name(category, "type"), root) if by_type else root

        collection_name = safe_name(dxf_layer)
        if collection_name in used_names or bpy.data.collections.get(collection_name) is not None:
            collection_name = safe_name(f"{dxf_layer}_{index}")
        used_names.add(collection_name)
        collection = ensure_collection(collection_name, parent)

        vertices = [tuple(point) for point in layer.get("vertices") or []]
        faces = [tuple(int(index) for index in face) for face in layer.get("faces") or []]
        if len(vertices) < 3 or not faces:
            continue

        parts = layer_parts(layer, vertices, faces, split_mode, part_gap_m)
        paint = playground_draw(dxf_layer)
        texture_key = None if paint is not None else surface_texture_key(layer.get("texture"))
        if paint is not None:
            kind, color = paint
            material = ensure_material(f"playground_{kind}", color, None, scene)
        else:
            material = ensure_material(category, color, texture_key, scene)
        textured = texture_key is not None and str(material.get("dwgreader_surface") or "") == texture_key
        tile_m = SURFACE_TEXTURES[texture_key][1] if textured else None
        rgb = (list(color) + [0.55, 0.55, 0.55])[:3]
        color_rgba = (float(rgb[0]), float(rgb[1]), float(rgb[2]), 1.0)
        for part_index, (part_vertices, part_faces, part_counts, part_areas) in enumerate(parts, start=1):
            object_name = part_object_name(collection_name, part_index, len(parts))
            mesh = bpy.data.meshes.new(f"HATCH_{object_name}")
            mesh.from_pydata(part_vertices, [], part_faces)
            mesh.update()
            if tile_m:
                assign_plan_uv(mesh, tile_m)
            obj = bpy.data.objects.new(object_name, mesh)
            collection.objects.link(obj)
            obj.data.materials.append(material)
            obj.color = color_rgba
            obj["dxf_layer"] = dxf_layer
            obj["category"] = category
            decision = building_admission(layer.get("building_role"), category, layer.get("dxf_layer"))
            if decision == "foundation":
                obj["building_role"] = "footprint"
            elif decision == "volume":
                obj["building_role"] = "part"
            elif decision == "legacy":
                obj["building_role"] = "legacy"
                obj["dwgreader_rebuild_hint"] = "Перестройте подложку: роль пятна не указана"
            if texture_key:
                obj["texture"] = texture_key
            obj["part"] = part_index
            if part_counts and len(part_counts) == len(part_areas) and sum(part_counts) == len(part_faces):
                obj["polygon_face_counts"] = [int(item) for item in part_counts]
                obj["polygon_areas"] = [float(item) for item in part_areas]
            obj["geometry"] = str(layer.get("geometry") or "")
            obj.lock_location = (True, True, True)
            obj.lock_rotation = (True, True, True)
            obj.lock_scale = (True, True, True)
            built += 1

    if not getattr(bpy.app, "background", False):
        apply_plan_viewport()
        relax_view_clip(bpy.context)
        try:
            frame_collection(bpy.context, root)
        except Exception:
            pass
    _MATERIAL_CACHE.clear()
    return built


def _update_view() -> None:
    layer = getattr(bpy.context, "view_layer", None)
    if layer is None:
        return
    try:
        layer.update()
    except Exception:
        return


def _link_new_root(name: str, scene: bpy.types.Scene | None) -> bpy.types.Collection:
    root = bpy.data.collections.new(name)
    root[_BUILD_ROOT_KEY] = name
    target = resolve_scene(scene)
    if target is not None and getattr(target, "collection", None) is not None:
        try:
            root[_OWNER_KEY] = _scene_token(target)
        except Exception:
            pass
        target.collection.children.link(root)
    return root


def _collection_tree(root: bpy.types.Collection):
    stack = [root]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        try:
            pointer = int(current.as_pointer())
        except ReferenceError:
            continue
        if pointer in seen:
            continue
        seen.add(pointer)
        yield current
        try:
            stack.extend(current.children)
        except ReferenceError:
            continue


class bind_scene:
    """Фиксирует сцену на входе операции, чтобы вложенный код не брал context.scene повторно."""

    def __init__(self, scene) -> None:
        self.scene = scene
        self._token = None

    def __enter__(self):
        self._token = _ACTIVE_SCENE.set(self.scene)
        return self.scene

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._token is not None:
            _ACTIVE_SCENE.reset(self._token)
        return False


def resolve_scene(scene=None):
    if scene is not None:
        return scene
    active = _ACTIVE_SCENE.get()
    if active is not None:
        return active
    context = getattr(bpy, "context", None)
    return getattr(context, "scene", None)


def _scene_token(scene) -> str:
    if scene is None:
        return ""
    current = None
    try:
        current = scene[_OWNER_KEY]
    except Exception:
        current = None
    if not current:
        try:
            current = scene.get(_OWNER_KEY)
        except Exception:
            current = getattr(scene, _OWNER_KEY, None)
    if current:
        return str(current)
    token = f"dwg-{id(scene):x}"
    try:
        scene[_OWNER_KEY] = token
    except Exception:
        try:
            setattr(scene, _OWNER_KEY, token)
        except Exception:
            pass
    return token


def _scenes() -> list:
    raw = getattr(getattr(bpy, "data", None), "scenes", ()) or ()
    try:
        return list(raw)
    except TypeError:
        return []


def _collection_linked_in(collection, scene) -> bool:
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None or collection is None:
        return False
    try:
        for current in _collection_tree(master):
            if current == collection:
                return True
    except ReferenceError:
        return False
    return False


def _linked_elsewhere(collection, scene) -> bool:
    if collection is None or scene is None:
        return False
    for other in _scenes():
        if other is scene:
            continue
        if _collection_linked_in(collection, other):
            return True
    return False


def _object_linked_in_scene(obj, scene) -> bool:
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None or obj is None:
        return False
    for collection in _collection_tree(master):
        objects = getattr(collection, "objects", ())
        try:
            if any(item == obj for item in objects):
                return True
        except TypeError:
            continue
    return False


def _object_elsewhere(obj, scene) -> bool:
    if obj is None or scene is None:
        return False
    for other in _scenes():
        if other is scene:
            continue
        if _object_linked_in_scene(obj, other):
            return True
    return False


def _mesh_used_elsewhere(mesh, owner, scene) -> bool:
    if mesh is None or scene is None:
        return False
    for obj in list(bpy.data.objects):
        if obj is owner or getattr(obj, "data", None) is not mesh:
            continue
        if _object_elsewhere(obj, scene):
            return True
    return False


def _material_elsewhere(material, scene) -> bool:
    if material is None or scene is None:
        return False
    for other in _scenes():
        if other is scene:
            continue
        master = getattr(other, "collection", None)
        if master is None:
            continue
        for collection in _collection_tree(master):
            for obj in list(getattr(collection, "objects", ()) or ()):
                data = getattr(obj, "data", None)
                materials = getattr(data, "materials", None)
                if not materials:
                    continue
                for slot in materials:
                    try:
                        if slot is not None and slot == material:
                            return True
                    except (ReferenceError, TypeError):
                        continue
    return False


_MATERIAL_CACHE: dict = {}


def _material_for_edit(name: str, scene=None):
    scene = resolve_scene(scene)
    key = (name, id(scene))
    cached = _MATERIAL_CACHE.get(key)
    if cached is not None:
        try:
            _ = cached.name
            return cached
        except ReferenceError:
            _MATERIAL_CACHE.pop(key, None)
    material = bpy.data.materials.get(name)
    if material is None:
        material = bpy.data.materials.new(name)
    elif scene is not None and _material_elsewhere(material, scene):
        material = bpy.data.materials.new(name)
    _MATERIAL_CACHE[key] = material
    return material


def _unlink_collection_from_scene(collection, scene) -> None:
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None or collection is None:
        return
    try:
        if collection.name in master.children:
            master.children.unlink(collection)
    except ReferenceError:
        return
    for parent in list(_collection_tree(master)):
        if parent == collection:
            continue
        try:
            if collection.name in parent.children:
                parent.children.unlink(collection)
        except ReferenceError:
            continue


def _unlink_object_from_exclusive(obj, scene) -> None:
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return
    for collection in list(_collection_tree(master)):
        if _linked_elsewhere(collection, scene):
            continue
        try:
            if any(item == obj for item in collection.objects):
                collection.objects.unlink(obj)
        except (ReferenceError, TypeError):
            continue


def _copy_id_props(source, target) -> None:
    try:
        keys = list(source.keys())
    except Exception:
        return
    for key in keys:
        if key in {_PARK_KEY, _BUILD_ROOT_KEY, _OWNER_KEY}:
            continue
        try:
            target[key] = source[key]
        except Exception:
            continue


def _duplicate_collection_tree(collection):
    copy = bpy.data.collections.new(collection.name)
    _copy_id_props(collection, copy)
    for obj in list(collection.objects):
        try:
            copy.objects.link(obj)
        except RuntimeError:
            continue
    for child in list(collection.children):
        copy.children.link(_duplicate_collection_tree(child))
    return copy


def cow_scene_collection(collection, scene):
    """Сцена получает свою копию иерархии. Общие объекты другой сцены не переписываются."""
    scene = resolve_scene(scene)
    copy = _duplicate_collection_tree(collection)
    if scene is not None:
        try:
            copy[_OWNER_KEY] = _scene_token(scene)
        except Exception:
            pass
        _unlink_collection_from_scene(collection, scene)
        master = getattr(scene, "collection", None)
        if master is not None and copy.name not in master.children:
            master.children.link(copy)
    return copy


def release_tree(collection, scene=None) -> None:
    """Убирает дерево из целевой сцены. Общая коллекция другой сцены остаётся на месте."""
    scene = scene if scene is not None else resolve_scene()
    if scene is not None and _linked_elsewhere(collection, scene):
        _unlink_collection_from_scene(collection, scene)
        return
    unlink_tree(collection, scene)
    _remove_collection(collection, scene)


def _block_by_pointer(library, pointer: str):
    for block in list(library):
        try:
            if str(int(block.as_pointer())) == str(pointer):
                return block
        except ReferenceError:
            continue
    return None


def _in_any_scene(collection) -> bool:
    return any(_collection_linked_in(collection, scene) for scene in _scenes())


def _belongs_to_attempt(collection, scene) -> bool:
    if scene is None:
        return True
    if _collection_linked_in(collection, scene):
        return True
    return not _linked_elsewhere(collection, scene) and not _in_any_scene(collection)


def owned_collection(name: str, scene=None):
    """Коллекция целевой сцены. Глобальное имя без проверки дерева сцены не подходит."""
    scene = resolve_scene(scene)
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return None
    token = _scene_token(scene)
    exact = None
    prefixed = None
    foreign = None
    for collection in _collection_tree(master):
        if collection == master:
            continue
        try:
            child_name = collection.name
            owner = str(collection.get(_OWNER_KEY) or "")
        except ReferenceError:
            continue
        matches = child_name == name or child_name.startswith(f"{name}.")
        if not matches:
            continue
        if owner and owner != token:
            foreign = foreign or collection
            continue
        if child_name == name and exact is None:
            exact = collection
            break
        if prefixed is None:
            prefixed = collection
    return exact or prefixed or foreign


def _nested_under_match(collection, scene, predicate) -> bool:
    master = scene.collection
    for parent in _collection_tree(master):
        if parent == collection or parent == master:
            continue
        try:
            if not predicate(parent):
                continue
        except ReferenceError:
            continue
        if collection in list(_collection_tree(parent)) and collection != parent:
            return True
    return False


def _underlay_roots(name: str, scene=None) -> list:
    scene = resolve_scene(scene)
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return []
    found = []
    for collection in _collection_tree(master):
        if collection == master:
            continue
        try:
            if _PARK_KEY in collection.keys():
                continue
            matched = _is_underlay_collection(collection, name)
        except ReferenceError:
            continue
        if matched:
            found.append(collection)
    roots = []
    for collection in found:
        if _nested_under_match(collection, scene, lambda item: item in found):
            continue
        roots.append(collection)
    return roots


def _rename_parked(block, library, taken: set[str]) -> str:
    original = block.name
    block[_PARK_KEY] = original
    for index in range(10000):
        suffix = "" if index == 0 else f"~{index}"
        requested = f"~p~{original}"
        requested = f"{requested[: 63 - len(suffix)]}{suffix}"
        if requested in taken:
            continue
        try:
            owner = library.get(requested)
        except ReferenceError:
            owner = None
        if owner not in (None, block):
            taken.add(requested)
            continue
        block.name = requested
        taken.add(block.name)
        return block.name
    raise RuntimeError(f"Не удалось освободить имя {original}")


def _park_exclusive_tree(root, parked: list, taken: set[str], scene, rename_meshes: bool) -> None:
    objects = []
    seen: set[int] = set()
    try:
        found = list(root.all_objects)
    except ReferenceError:
        found = []
    for obj in found:
        try:
            pointer = int(obj.as_pointer())
        except ReferenceError:
            continue
        if pointer in seen or _object_elsewhere(obj, scene):
            continue
        seen.add(pointer)
        objects.append(obj)
    for obj in objects:
        parked.append(("object", _rename_parked(obj, bpy.data.objects, taken)))
        mesh = obj.data if isinstance(getattr(obj, "data", None), bpy.types.Mesh) else None
        if not rename_meshes or mesh is None or _PARK_KEY in mesh.keys():
            continue
        if _mesh_used_elsewhere(mesh, obj, scene):
            continue
        parked.append(("mesh", _rename_parked(mesh, bpy.data.meshes, taken)))
    for collection in _collection_tree(root):
        try:
            if _PARK_KEY in collection.keys():
                continue
        except ReferenceError:
            continue
        parked.append(("collection", _rename_parked(collection, bpy.data.collections, taken)))


def _park_underlay(name: str, parked: list, scene=None) -> None:
    """Прячет подложку целевой сцены, не трогая другую сцену и объекты вне импорта."""
    scene = resolve_scene(scene)
    taken: set[str] = set()
    for root in _underlay_roots(name, scene):
        if scene is not None and _linked_elsewhere(root, scene):
            parked.append(("scene-link", str(int(root.as_pointer()))))
            _unlink_collection_from_scene(root, scene)
            continue
        _park_exclusive_tree(root, parked, taken, scene, rename_meshes=True)


def park_named_roots(scene, name: str, parked: list) -> None:
    """Прячет корневую коллекцию сцены (расстановка), чтобы она не была препятствием."""
    scene = resolve_scene(scene)
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return
    taken: set[str] = set()
    for child in list(master.children):
        try:
            child_name = child.name
        except ReferenceError:
            continue
        if child_name != name and not child_name.startswith(f"{name}."):
            continue
        if _linked_elsewhere(child, scene):
            parked.append(("scene-link", str(int(child.as_pointer()))))
            _unlink_collection_from_scene(child, scene)
            continue
        _park_exclusive_tree(child, parked, taken, scene, rename_meshes=False)


def park_flagged_objects(scene, collection_name: str, flag: str, parked: list) -> None:
    """Снимает помеченные объекты со сцены до успешной замены. Ручные объекты остаются."""
    scene = resolve_scene(scene)
    collection = owned_collection(collection_name, scene)
    if collection is None or scene is None:
        return
    if _linked_elsewhere(collection, scene):
        collection = cow_scene_collection(collection, scene)
    objects = list(getattr(collection, "all_objects", ()) or collection.objects)
    for obj in objects:
        try:
            if not bool(obj.get(flag)):
                continue
            obj_ptr = str(int(obj.as_pointer()))
        except ReferenceError:
            continue
        shared = _object_elsewhere(obj, scene)
        holders = []
        for holder in _collection_tree(getattr(scene, "collection", collection)):
            try:
                if obj in holder.objects and not _linked_elsewhere(holder, scene):
                    holders.append(holder)
            except (ReferenceError, TypeError):
                continue
        if not holders:
            continue
        for holder in holders:
            try:
                holder.objects.unlink(obj)
            except (ReferenceError, RuntimeError):
                continue
            kind = "auto-keep" if shared else "auto-object"
            parked.append((kind, f"{obj_ptr}|{str(int(holder.as_pointer()))}"))


def scene_collection_pointers(scene) -> set[str]:
    found: set[str] = set()
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return found
    for collection in _collection_tree(master):
        try:
            found.add(str(int(collection.as_pointer())))
        except ReferenceError:
            continue
    return found


def drop_new_scene_roots(scene, keep: set[str]) -> None:
    """Удаляет коллекции, появившиеся в сцене после снимка. Общие данные не стирает."""
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return
    fresh = []
    for child in list(master.children):
        try:
            pointer = str(int(child.as_pointer()))
        except ReferenceError:
            continue
        if pointer not in keep:
            fresh.append(child)
    for child in fresh:
        try:
            release_tree(child, scene)
        except ReferenceError:
            continue


def flagged_pointers(scene, collection_name: str, flag: str) -> set[str]:
    collection = owned_collection(collection_name, scene)
    if collection is None:
        return set()
    found: set[str] = set()
    objects = list(getattr(collection, "all_objects", ()) or collection.objects)
    for obj in objects:
        try:
            if bool(obj.get(flag)):
                found.add(str(int(obj.as_pointer())))
        except ReferenceError:
            continue
    return found


def drop_new_flagged(scene, collection_name: str, flag: str, keep: set[str]) -> None:
    collection = owned_collection(collection_name, scene)
    if collection is None:
        return
    objects = list(getattr(collection, "all_objects", ()) or collection.objects)
    for obj in objects:
        try:
            if not bool(obj.get(flag)):
                continue
            pointer = str(int(obj.as_pointer()))
        except ReferenceError:
            continue
        if pointer in keep:
            continue
        try:
            _delete_object(obj, scene)
        except (ReferenceError, RuntimeError):
            continue


def _library(kind: str):
    if kind == "object":
        return bpy.data.objects
    if kind == "mesh":
        return bpy.data.meshes
    return bpy.data.collections


def _relink_pointer(payload: str) -> None:
    obj_ptr, col_ptr = payload.split("|", 1)
    obj = _block_by_pointer(bpy.data.objects, obj_ptr)
    collection = _block_by_pointer(bpy.data.collections, col_ptr)
    if obj is None or collection is None:
        return
    try:
        if obj not in collection.objects:
            collection.objects.link(obj)
    except (ReferenceError, RuntimeError):
        return


def _unpark(parked: list, scene=None) -> None:
    scene = resolve_scene(scene)
    for kind, name in reversed(parked):
        if kind == "scene-link":
            collection = _block_by_pointer(bpy.data.collections, name)
            master = getattr(scene, "collection", None) if scene is not None else None
            if collection is not None and master is not None and collection.name not in master.children:
                master.children.link(collection)
            continue
        if kind in {"auto-object", "auto-keep"}:
            _relink_pointer(name)
            continue
        try:
            block = _library(kind).get(name)
        except ReferenceError:
            continue
        if block is None:
            continue
        original = block.get(_PARK_KEY)
        if not original:
            continue
        block.name = str(original)
        try:
            del block[_PARK_KEY]
        except KeyError:
            pass


def restore_parked(parked: list, scene=None) -> None:
    _unpark(parked, scene)


def _discard_parked(parked: list, scene=None) -> None:
    scene = resolve_scene(scene)
    for kind, name in parked:
        if kind != "object":
            continue
        try:
            obj = bpy.data.objects.get(name)
        except ReferenceError:
            continue
        if obj is None:
            continue
        try:
            _delete_object(obj, scene)
        except (ReferenceError, RuntimeError):
            continue
    for kind, name in parked:
        if kind == "auto-object":
            obj = _block_by_pointer(bpy.data.objects, name.split("|", 1)[0])
            if obj is None:
                continue
            try:
                _delete_object(obj, scene)
            except (ReferenceError, RuntimeError):
                continue
            continue
        if kind != "mesh":
            continue
        try:
            mesh = bpy.data.meshes.get(name)
            if mesh is not None and getattr(mesh, "users", 1) == 0:
                bpy.data.meshes.remove(mesh)
        except (ReferenceError, RuntimeError):
            continue
    for kind, name in parked:
        if kind != "collection":
            continue
        try:
            collection = bpy.data.collections.get(name)
            if collection is None:
                continue
            unlink_tree(collection, scene)
            _remove_collection(collection, scene)
        except (ReferenceError, RuntimeError):
            continue


def discard_parked(parked: list, scene=None) -> None:
    _discard_parked(parked, scene)


def discard_orphan_underlay(root_name: str) -> None:
    """Сцена удалена: убирает только свежую подложку попытки, не входящую ни в одну сцену."""
    _MATERIAL_CACHE.clear()
    for collection in list(bpy.data.collections):
        try:
            fresh = collection.get(_BUILD_ROOT_KEY) == root_name and _PARK_KEY not in collection.keys()
        except ReferenceError:
            continue
        if not fresh or _in_any_scene(collection):
            continue
        try:
            unlink_tree(collection, None)
            _remove_collection(collection, None)
        except ReferenceError:
            continue


def drop_attempt_placement_roots(scene, keep: set[str], placement_root: str) -> None:
    """Удаляет только новые корневые коллекции расстановки этой попытки."""
    master = getattr(scene, "collection", None) if scene is not None else None
    if master is None:
        return
    token = _scene_token(scene)
    for child in list(master.children):
        try:
            pointer = str(int(child.as_pointer()))
            name = child.name
            owner = str(child.get(_OWNER_KEY) or "")
        except ReferenceError:
            continue
        if pointer in keep:
            continue
        if name != placement_root and not name.startswith(f"{placement_root}."):
            continue
        if owner and owner != token:
            continue
        try:
            release_tree(child, scene)
        except ReferenceError:
            continue


def _discard_fresh_underlay(root_name: str, scene=None) -> None:
    scene = resolve_scene(scene)
    for collection in list(bpy.data.collections):
        try:
            fresh = collection.get(_BUILD_ROOT_KEY) == root_name and _PARK_KEY not in collection.keys()
        except ReferenceError:
            continue
        if not fresh or not _belongs_to_attempt(collection, scene):
            continue
        try:
            unlink_tree(collection, scene)
            _remove_collection(collection, scene)
        except ReferenceError:
            continue


def _socket_value(value):
    if isinstance(value, (int, float, bool)):
        return value
    try:
        return tuple(value)
    except TypeError:
        return value


def _snapshot_materials(scene=None) -> dict[str, tuple]:
    scene = resolve_scene(scene)
    saved: dict[str, tuple] = {}
    for material in list(bpy.data.materials):
        try:
            if scene is not None and _material_elsewhere(material, scene):
                continue
            principled = _shader_node(material.node_tree, "BSDF_PRINCIPLED")
            inputs = {}
            if principled is not None:
                for key in _MATERIAL_INPUTS:
                    if key not in principled.inputs:
                        continue
                    inputs[key] = _socket_value(principled.inputs[key].default_value)
            saved[material.name] = (_socket_value(material.diffuse_color), inputs)
        except ReferenceError:
            continue
    return saved


def _restore_materials(saved: dict[str, tuple]) -> None:
    for name, (diffuse, inputs) in saved.items():
        material = bpy.data.materials.get(name)
        if material is None:
            continue
        material.diffuse_color = diffuse
        principled = _shader_node(getattr(material, "node_tree", None), "BSDF_PRINCIPLED")
        if principled is None:
            continue
        for key, value in inputs.items():
            if key in principled.inputs:
                principled.inputs[key].default_value = value


def _remove_attempt_materials(existing: set[str]) -> None:
    """Убирает только материалы, созданные этой попыткой и никем не используемые."""
    for material in list(bpy.data.materials):
        try:
            if str(int(material.as_pointer())) in existing or getattr(material, "users", 1) != 0:
                continue
            bpy.data.materials.remove(material)
        except ReferenceError:
            continue


def _claim_root_name(root_name: str, scene=None) -> None:
    scene = resolve_scene(scene)
    fresh = None
    for collection in list(bpy.data.collections):
        try:
            if collection.get(_BUILD_ROOT_KEY) != root_name or _PARK_KEY in collection.keys():
                continue
        except ReferenceError:
            continue
        if not _belongs_to_attempt(collection, scene):
            continue
        fresh = collection
        break
    if fresh is None:
        return
    holder = bpy.data.collections.get(root_name)
    blocked = (
        holder is not None
        and holder is not fresh
        and scene is not None
        and (_linked_elsewhere(holder, scene) or _collection_linked_in(holder, scene) is False and _in_any_scene(holder))
    )
    if fresh.name != root_name and not blocked:
        fresh.name = root_name
    if scene is not None:
        try:
            fresh[_OWNER_KEY] = _scene_token(scene)
        except Exception:
            pass
    try:
        del fresh[_BUILD_ROOT_KEY]
    except KeyError:
        pass


def _rollback_underlay(root_name: str, parked: list, materials: dict[str, tuple], scene=None, existing_materials: set[str] | None = None) -> None:
    scene = resolve_scene(scene)
    _MATERIAL_CACHE.clear()
    _discard_fresh_underlay(root_name, scene)
    _update_view()
    if existing_materials is not None:
        _remove_attempt_materials(existing_materials)
    _restore_materials(materials)
    _unpark(parked, scene)
    clear_sheet_cache()
    _update_view()


class UnderlaySwap:
    """Подмена подложки фиксируется только вызовом commit. Ошибка вызывает rollback."""

    def __init__(self, root_name: str, parked: list, materials: dict[str, tuple], scene, existing_materials: set[str] | None = None) -> None:
        self.root_name = root_name
        self.parked = parked
        self.materials = materials
        self.scene = scene
        self.existing_materials = existing_materials
        self.done = False

    def commit(self) -> None:
        if self.done:
            return
        _MATERIAL_CACHE.clear()
        _discard_parked(self.parked, self.scene)
        _claim_root_name(self.root_name, self.scene)
        clear_sheet_cache()
        _update_view()
        self.done = True

    def rollback(self) -> None:
        if self.done:
            return
        _rollback_underlay(self.root_name, self.parked, self.materials, self.scene, self.existing_materials)
        self.done = True


def stage_underlay(
    json_path: Path,
    part_gap_m: float = LAYER_PART_GAP_M,
    split_mode: str = "polygon",
    by_type: bool = True,
    scene: bpy.types.Scene | None = None,
) -> tuple[int, UnderlaySwap]:
    """Собирает новую подложку, не удаляя прежнюю, пока вызывающий не вызовет commit."""
    payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
    root_name = str(payload.get("root_collection") or ROOT_NAME)
    scene = resolve_scene(scene)
    materials = _snapshot_materials(scene)
    existing_materials = set()
    for material in list(bpy.data.materials):
        try:
            existing_materials.add(str(int(material.as_pointer())))
        except ReferenceError:
            continue
    parked: list = []
    try:
        clear_sheet_cache()
        _park_underlay(root_name, parked, scene)
        count = build(
            Path(json_path),
            part_gap_m,
            split_mode=split_mode,
            by_type=by_type,
            scene=scene,
            root_name=root_name,
            clear_existing=False,
        )
    except Exception:
        _rollback_underlay(root_name, parked, materials, scene, existing_materials)
        raise
    return count, UnderlaySwap(root_name, parked, materials, scene, existing_materials)


def commit_underlay(
    json_path: Path,
    part_gap_m: float = LAYER_PART_GAP_M,
    split_mode: str = "polygon",
    by_type: bool = True,
    scene: bpy.types.Scene | None = None,
) -> int:
    """Собирает новую подложку рядом со старой и подменяет её только после успеха.

    Если сборка падает, прежние объекты остаются на своих именах.
    """
    count, swap = stage_underlay(
        json_path,
        part_gap_m,
        split_mode=split_mode,
        by_type=by_type,
        scene=scene,
    )
    swap.commit()
    return count
