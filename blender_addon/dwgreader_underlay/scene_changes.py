"""Что ответ чата изменил в сцене, и шаг назад.

Снимок держится в памяти, в журнал сцены пишутся только строки карточки.
Откат трогает только данные ответа: чужие сцены и более поздняя ручная работа не изменяются.
"""

from __future__ import annotations

import uuid

import bpy


_NUMBER_STEP = 1e-4
_MAX_CHECKPOINTS = 8
_MAX_MESH_COORDS = 2000
_MESH_SAMPLE = 512
_MESH_SAMPLE_HEAD = 256
_CAMERA_REMOVED = "(снята)"
_SHADER_INPUTS = (
    "Base Color", "Metallic", "Roughness", "IOR", "Alpha",
    "Specular IOR Level", "Emission Color", "Emission Strength",
)
_MODIFIER_SKIP = {
    "rna_type", "name", "type", "show_viewport", "show_render",
    "show_in_editmode", "show_on_cage", "is_active", "bl_rna",
}
_MODIFIER_TYPES = {"FLOAT", "INT", "BOOLEAN", "ENUM", "STRING"}


_CHECKPOINTS: dict[str, dict] = {}
_PENDING: dict = {"token": "", "before": None, "manual": set(), "partial": "", "map": None}
_TYPE = {
    "MESH": "меш",
    "CURVE": "кривая",
    "SURFACE": "поверхность",
    "FONT": "текст",
    "LIGHT": "свет",
    "CAMERA": "камера",
    "EMPTY": "пусто",
    "ARMATURE": "арматура",
    "GPENCIL": "карандаш",
    "GREASEPENCIL": "карандаш",
}


def type_label(kind: str) -> str:
    return _TYPE.get(str(kind or "").upper(), str(kind or "объект").lower())


def diff_snapshots(before: dict, after: dict) -> dict:
    """Добавленные, удалённые, переименованные и сдвинутые объекты. Ключ — session_uid."""
    old = before.get("objects") or {}
    new = after.get("objects") or {}
    added, removed, renamed, moved, limited = [], [], [], [], []
    for uid, item in new.items():
        prev = old.get(uid)
        if prev is None:
            added.append(item)
            continue
        renamed_now = prev.get("name") != item.get("name")
        if renamed_now:
            renamed.append((prev, item))
        if _fields_changed(prev, item):
            moved.append((prev, item))
        mesh_limit = _mesh_limit(prev, item)
        if mesh_limit:
            limited.append(mesh_limit)
    for uid, item in old.items():
        if uid not in new:
            removed.append(item)
    camera = ""
    if str(before.get("camera") or "") != str(after.get("camera") or ""):
        camera = str(after.get("camera") or "") or _CAMERA_REMOVED
    return {
        "added": added,
        "removed": removed,
        "renamed": renamed,
        "moved": moved,
        "camera": camera,
        "limited": limited,
    }


def is_empty(changes: dict) -> bool:
    return not any(changes.get(key) for key in ("added", "removed", "renamed", "moved", "camera", "limited"))


def headline(changes: dict) -> str:
    parts = []
    if changes.get("added"):
        parts.append(f"{len(changes['added'])} добавлено")
    if changes.get("removed"):
        parts.append(f"{len(changes['removed'])} удалено")
    if changes.get("renamed"):
        parts.append(f"{len(changes['renamed'])} переименовано")
    if changes.get("moved"):
        parts.append(f"{len(changes['moved'])} изменено")
    if changes.get("camera"):
        parts.append("камера сцены изменена")
    if changes.get("limited"):
        parts.append("часть данных без отката")
    return ", ".join(parts) or "без изменений"


def change_lines(changes: dict) -> list[str]:
    lines: list[str] = []
    groups: dict[str, list] = {}
    for item in changes.get("added") or []:
        groups.setdefault(str(item.get("collection") or "Сцена"), []).append(item)
    for collection, items in groups.items():
        lines.append(f"+ {collection}")
        for item in items:
            lines.append(f"  + {item.get('name')} ({type_label(item.get('type'))})")
    for item in changes.get("removed") or []:
        lines.append(f"- {item.get('name')} ({type_label(item.get('type'))})")
    for prev, item in changes.get("renamed") or []:
        lines.append(f"~ {prev.get('name')} → {item.get('name')}")
    for prev, item in changes.get("moved") or []:
        if prev.get("collection") != item.get("collection"):
            lines.append(f"~ {item.get('name')} → {item.get('collection') or 'сцена'}")
        else:
            lines.append(f"~ {item.get('name')}")
    if changes.get("camera"):
        if changes["camera"] == _CAMERA_REMOVED:
            lines.append("~ камера сцены снята")
        else:
            lines.append(f"~ {changes['camera']} (камера), теперь камера сцены")
    for note in changes.get("limited") or []:
        lines.append(f"! {note}")
    if len(lines) > 80:
        extra = len(lines) - 80
        lines = lines[:80] + [f"~ ещё {extra}"]
    return lines


def _collection_name(obj) -> str:
    users = getattr(obj, "users_collection", None) or []
    return users[0].name if users else ""


def _round_value(value) -> float:
    return round(float(value) / _NUMBER_STEP) * _NUMBER_STEP


def _round_vector(values) -> tuple:
    return tuple(_round_value(value) for value in values)


def _close(left, right) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool):
        return abs(float(left) - float(right)) <= _NUMBER_STEP
    if isinstance(left, (tuple, list)) and isinstance(right, (tuple, list)) and len(left) == len(right):
        return all(_close(a, b) for a, b in zip(left, right))
    return left == right


def _same_value(key: str, left, right) -> bool:
    if key in {"loc", "rot", "scale", "matrix"}:
        return _close(left, right)
    if key == "mesh":
        old = left or {}
        new = right or {}
        if old.get("hash") != new.get("hash") or old.get("verts") != new.get("verts"):
            return False
        if old.get("topo") != new.get("topo"):
            return False
        return _close(old.get("coords"), new.get("coords"))
    return left == right


def _fields_changed(prev: dict, item: dict) -> bool:
    if not _same_value("loc", prev.get("loc"), item.get("loc")):
        return True
    if prev.get("collection") != item.get("collection"):
        return True
    for key in ("rot", "scale", "parent", "hide", "mesh", "materials", "modifiers", "matrix"):
        if key not in prev and key not in item:
            continue
        if not _same_value(key, prev.get(key), item.get(key)):
            return True
    return False


def _mesh_limit(prev: dict, item: dict) -> str:
    old = prev.get("mesh") or {}
    new = item.get("mesh") or {}
    if not old or not new or old.get("hash") == new.get("hash"):
        return ""
    if old.get("coords") is None or new.get("coords") is None:
        return "координаты меша > 2000 вершин не откатываются"
    return ""


def _location(obj) -> tuple:
    loc = obj.matrix_world.translation
    return _round_vector((loc.x, loc.y, loc.z))


def _uid(obj) -> int:
    uid = getattr(obj, "session_uid", None)
    if uid:
        return int(uid)
    try:
        return int(obj.as_pointer())
    except Exception:
        return id(obj)


def _flat_matrix(matrix) -> tuple:
    flat = []
    for row in matrix:
        flat.extend(float(value) for value in row)
    return _round_vector(flat)


def _matrix_from(values):
    from mathutils import Matrix

    rows = tuple(values[index:index + 4] for index in range(0, 16, 4))
    return Matrix(rows)


def _mesh_stamp(obj, cache: dict | None = None) -> dict | None:
    if str(getattr(obj, "type", "")) != "MESH":
        return None
    mesh = getattr(obj, "data", None)
    vertices = getattr(mesh, "vertices", None)
    if vertices is None:
        return None
    key = None
    if cache is not None:
        try:
            key = ("mesh", int(mesh.as_pointer()))
        except Exception:
            key = None
        if key is not None and key in cache:
            return cache[key]
    total = len(vertices)
    store = total <= _MAX_MESH_COORDS
    coords = [] if store else None
    digest = 0
    if store:
        chosen = vertices
    else:
        head = min(_MESH_SAMPLE_HEAD, total)
        chosen = [vertices[index] for index in range(head)]
        step = max(1, (total - head) // max(1, _MESH_SAMPLE - head))
        index = head
        while len(chosen) < _MESH_SAMPLE and index < total:
            chosen.append(vertices[index])
            index += step
    for vertex in chosen:
        point = _round_vector(vertex.co)
        if store:
            coords.append(point)
        for value in point:
            digest = (digest * 1315423911 + int(value * 10000)) & 0xFFFFFFFFFFFFFFFF
    topo_digest = 0
    edge_count = 0
    poly_count = 0
    try:
        edges = mesh.edges
        edge_count = len(edges)
        for edge in edges:
            for index in edge.vertices:
                topo_digest = (topo_digest * 1315423911 + int(index) + 1) & 0xFFFFFFFFFFFFFFFF
        polygons = mesh.polygons
        poly_count = len(polygons)
        for polygon in polygons:
            topo_digest = (topo_digest * 1315423911 + len(polygon.vertices) + 7) & 0xFFFFFFFFFFFFFFFF
            for index in polygon.vertices:
                topo_digest = (topo_digest * 1315423911 + int(index) + 1) & 0xFFFFFFFFFFFFFFFF
    except Exception:
        pass
    stamp = {"verts": total, "hash": digest, "coords": coords, "topo": (edge_count, poly_count, topo_digest)}
    if not store:
        stamp["sampled"] = True
    if key is not None:
        cache[key] = stamp
        cache["mesh_walks"] = cache.get("mesh_walks", 0) + 1
    return stamp


def _material_node_sig(material) -> tuple:
    tree = getattr(material, "node_tree", None)
    if tree is None:
        return ()
    nodes = tuple(sorted((str(node.type), str(node.name)) for node in tree.nodes))
    links = tuple(sorted(
        (str(link.from_node.name), str(link.from_socket.name), str(link.to_node.name), str(link.to_socket.name))
        for link in tree.links
    ))
    images = tuple(sorted(
        (str(node.name), str(getattr(getattr(node, "image", None), "name", "") or ""))
        for node in tree.nodes if node.type == "TEX_IMAGE"
    ))
    return (nodes, links, images)


def _material_stamp(obj, cache: dict | None = None) -> tuple:
    data = getattr(obj, "data", None)
    slots = getattr(data, "materials", None)
    if not slots:
        return ()
    found = []
    for material in slots:
        if material is None:
            found.append(None)
            continue
        key = None
        if cache is not None:
            try:
                key = ("material", int(material.as_pointer()))
            except Exception:
                key = None
            if key is not None and key in cache:
                found.append(cache[key])
                continue
        color = tuple(getattr(material, "diffuse_color", ()) or ())
        inputs = ()
        sig = ()
        try:
            tree = getattr(material, "node_tree", None)
            principled = next((node for node in tree.nodes if node.type == "BSDF_PRINCIPLED"), None) if tree else None
            if principled is not None:
                values = []
                for name in _SHADER_INPUTS:
                    if name in principled.inputs:
                        value = principled.inputs[name].default_value
                        if isinstance(value, (int, float)):
                            values.append((name, _round_value(value)))
                        else:
                            values.append((name, _round_vector(value)))
                inputs = tuple(values)
            sig = _material_node_sig(material)
        except Exception:
            pass
        entry = (str(material.name), _round_vector(color[:4]) if color else (), inputs, sig)
        if key is not None:
            cache[key] = entry
            cache["material_walks"] = cache.get("material_walks", 0) + 1
        found.append(entry)
    return tuple(found)


def _modifier_params(modifier) -> tuple:
    values = []
    try:
        props = modifier.bl_rna.properties
    except Exception:
        props = []
    for prop in props:
        try:
            ident = str(prop.identifier)
            if ident in _MODIFIER_SKIP or prop.is_readonly or prop.type not in _MODIFIER_TYPES:
                continue
            value = getattr(modifier, ident)
        except Exception:
            continue
        if isinstance(value, float):
            value = _round_value(value)
        elif isinstance(value, (tuple, list)) or hasattr(value, "__len__") and not isinstance(value, (str, bytes)):
            try:
                value = _round_vector(value)
            except Exception:
                continue
        values.append((ident, value))
    if str(getattr(modifier, "type", "")) == "NODES":
        group = getattr(modifier, "node_group", None)
        interface = getattr(group, "interface", None)
        if interface is not None:
            try:
                for item in interface.items_tree:
                    if getattr(item, "item_type", "") != "SOCKET" or getattr(item, "in_out", "") != "INPUT":
                        continue
                    ident = str(item.identifier)
                    value = modifier.get(ident)
                    if value is None:
                        continue
                    if isinstance(value, float):
                        value = _round_value(value)
                    elif hasattr(value, "__len__") and not isinstance(value, (str, bytes)):
                        try:
                            value = _round_vector(value)
                        except Exception:
                            continue
                    values.append((f"nodes:{ident}", value))
            except Exception:
                pass
    return tuple(values)


def _modifier_stamp(obj) -> tuple:
    found = []
    for modifier in list(getattr(obj, "modifiers", []) or []):
        found.append((
            str(getattr(modifier, "name", "")),
            str(getattr(modifier, "type", "")),
            bool(getattr(modifier, "show_viewport", True)),
            bool(getattr(modifier, "show_render", True)),
            _modifier_params(modifier),
        ))
    return tuple(found)


def _object_record(obj, cache: dict | None = None) -> dict:
    matrix = None
    rotation = None
    scale = None
    basis = None
    parent_inverse = None
    try:
        matrix = _flat_matrix(obj.matrix_world)
        rotation = _round_vector(obj.matrix_world.to_euler())
        scale = _round_vector(obj.matrix_world.to_scale())
    except Exception:
        pass
    try:
        basis = _flat_matrix(obj.matrix_basis)
        parent_inverse = _flat_matrix(obj.matrix_parent_inverse)
    except Exception:
        pass
    parent = getattr(obj, "parent", None)
    animation = getattr(obj, "animation_data", None)
    return {
        "name": str(obj.name),
        "type": str(getattr(obj, "type", "")),
        "collection": _collection_name(obj),
        "loc": _location(obj),
        "rot": rotation,
        "scale": scale,
        "matrix": matrix,
        "basis": basis,
        "parent_inverse": parent_inverse,
        "rotation_mode": str(getattr(obj, "rotation_mode", "XYZ")),
        "parent": _uid(parent) if parent is not None else 0,
        "animated": bool(animation is not None and getattr(animation, "action", None)),
        "constrained": bool(len(getattr(obj, "constraints", []) or [])),
        "hide": (
            bool(getattr(obj, "hide_viewport", False)),
            bool(getattr(obj, "hide_render", False)),
        ),
        "mesh": _mesh_stamp(obj, cache),
        "materials": _material_stamp(obj, cache),
        "modifiers": _modifier_stamp(obj),
    }


def capture_scene(scene=None, cache: dict | None = None) -> dict:
    """Снимок объектов целевой сцены. Другие сцены в карточку не попадают.

    Общие mesh/material вычисляются один раз на снимок.
    """
    if scene is None:
        scene = getattr(getattr(bpy, "context", None), "scene", None)
    if scene is not None and getattr(scene, "objects", None) is not None:
        source = list(scene.objects)
        camera = getattr(scene, "camera", None)
    else:
        source = list(getattr(getattr(bpy, "data", None), "objects", []) or [])
        camera = None
    if cache is None:
        cache = {}
    objects = {}
    for obj in source:
        try:
            name = str(obj.name)
        except ReferenceError:
            continue
        if name.startswith("."):
            continue
        uid = _uid(obj)
        record = _object_record(obj, cache)
        record["uid"] = uid
        objects[uid] = record
    return {
        "objects": objects,
        "camera": camera.name if camera else "",
        "camera_uid": _uid(camera) if camera else 0,
    }


def _clear_token(scene) -> None:
    try:
        if "dwgreader_undo_token" in scene.keys():
            del scene["dwgreader_undo_token"]
    except Exception:
        pass


class RevertResult:
    def __init__(self, status: str, note: str = "") -> None:
        self.status = status
        self.note = note

    def __bool__(self) -> bool:
        return self.status == "ok"


def _trim_checkpoints() -> None:
    while len(_CHECKPOINTS) > _MAX_CHECKPOINTS:
        _CHECKPOINTS.pop(next(iter(_CHECKPOINTS)))


def mark_user_conflict(uids=None) -> None:
    """Ручное действие между инструментами. Без uid остаётся прежний глобальный флаг."""
    _PENDING["conflict"] = True
    if uids is None:
        return
    manual = _PENDING.get("manual")
    if not isinstance(manual, set):
        manual = set()
    for uid in uids:
        try:
            manual.add(int(uid))
        except (TypeError, ValueError):
            continue
    _PENDING["manual"] = manual


def _pending_scene_map(scene):
    """Дешёвая карта из чата. Нет модуля — повторный снимок всё равно строится."""
    try:
        from . import scene_chat
    except Exception:
        return None
    try:
        return scene_chat._scene_map(scene)
    except Exception:
        return None


def arm(scene) -> None:
    """Запоминает целевую сцену до инструментов. Карточка не обходит чужие сцены."""
    token = uuid.uuid4().hex[:8]
    try:
        scene["dwgreader_undo_token"] = token
    except Exception:
        pass
    _PENDING["token"] = token
    _PENDING["before"] = capture_scene(scene)
    _PENDING["conflict"] = False
    _PENDING["manual"] = set()
    _PENDING["partial"] = ""
    _PENDING["scene"] = scene
    _PENDING["map"] = _pending_scene_map(scene)


def take_result(scene=None) -> dict | None:
    before = _PENDING.get("before")
    token = str(_PENDING.get("token") or "")
    conflict = bool(_PENDING.get("conflict"))
    manual = set(_PENDING.get("manual") or ())
    target = scene or _PENDING.get("scene") or getattr(getattr(bpy, "context", None), "scene", None)
    _PENDING["before"] = None
    _PENDING["token"] = ""
    _PENDING["conflict"] = False
    _PENDING["manual"] = set()
    _PENDING["partial"] = ""
    _PENDING["scene"] = None
    before_map = _PENDING.get("map")
    _PENDING["map"] = None
    if not before or not token:
        return None
    if isinstance(before_map, dict) and _pending_scene_map(target) == before_map:
        if target is not None:
            _clear_token(target)
        return None
    after = capture_scene(target)
    changes = diff_snapshots(before, after)
    if is_empty(changes):
        if target is not None:
            _clear_token(target)
        return None
    changed_uids = [item.get("uid") for _prev, item in changes["moved"]]
    changed_uids.extend(item.get("uid") for _prev, item in changes["renamed"])
    _CHECKPOINTS[token] = {
        "before": before,
        "after": after,
        "added": [item.get("uid") for item in changes["added"]],
        "removed": [item.get("uid") for item in changes["removed"]],
        "changed": sorted(set(uid for uid in changed_uids if uid is not None)),
        "token": token,
        "scene": target,
        "conflict": conflict,
        "manual": sorted(manual),
    }
    _trim_checkpoints()
    text = headline(changes)
    if conflict:
        text = f"{text}. Были ручные правки во время ответа"
    if manual:
        text = f"{text}. Ручные правки сохранены: {len(manual)} объектов"
    return {
        "role": "changes",
        "text": text,
        "lines": change_lines(changes),
        "checkpoint": token,
        "resolved": "",
    }


def has_checkpoint(checkpoint: str) -> bool:
    return checkpoint in _CHECKPOINTS


def keep(checkpoint: str) -> None:
    snap = _CHECKPOINTS.pop(checkpoint, None)
    scene = (snap or {}).get("scene") or getattr(getattr(bpy, "context", None), "scene", None)
    try:
        if scene is not None and str(scene.get("dwgreader_undo_token") or "") == checkpoint:
            _clear_token(scene)
    except ReferenceError:
        return


def clear_checkpoints() -> None:
    _CHECKPOINTS.clear()
    _PENDING["before"] = None
    _PENDING["token"] = ""
    _PENDING["scene"] = None
    _PENDING["conflict"] = False
    _PENDING["manual"] = set()
    _PENDING["partial"] = ""
    _PENDING["map"] = None


def _objects_by_uid(scene) -> dict:
    found = {}
    source = list(getattr(scene, "objects", []) or []) if scene is not None else []
    for obj in source:
        try:
            found[_uid(obj)] = obj
        except ReferenceError:
            continue
    return found


def _find_by_uid_global(uid: int):
    for obj in list(getattr(getattr(bpy, "data", None), "objects", []) or []):
        try:
            if _uid(obj) == uid:
                return obj
        except ReferenceError:
            continue
    return None


def _object_in_other_scene(obj, scene) -> bool:
    try:
        for other in getattr(obj, "users_scene", ()) or ():
            if other != scene:
                return True
    except (ReferenceError, TypeError):
        pass
    return False


def _unlink_object_from_scene(obj, scene) -> None:
    try:
        from .build_scene import _unlink_object_from_exclusive

        _unlink_object_from_exclusive(obj, scene)
        return
    except ImportError:
        pass
    master = getattr(scene, "collection", None)
    for collection in list(getattr(obj, "users_collection", []) or []):
        if master is None:
            continue
        try:
            collection.objects.unlink(obj)
        except (ReferenceError, RuntimeError):
            continue


def _material_in_other_scene(material, scene) -> bool:
    try:
        from .build_scene import _material_elsewhere

        return _material_elsewhere(material, scene)
    except ImportError:
        return int(getattr(material, "users", 1) or 1) > 1


def _restore_mesh(obj, stamp) -> bool:
    coords = (stamp or {}).get("coords")
    mesh = getattr(obj, "data", None)
    vertices = getattr(mesh, "vertices", None)
    if coords is None or vertices is None or len(vertices) != len(coords):
        return coords is None
    try:
        for vertex, point in zip(vertices, coords):
            vertex.co = point
        mesh.update()
        return True
    except Exception:
        return False


def _record_matches(left: dict, right: dict) -> bool:
    return left.get("name") == right.get("name") and not _fields_changed(left, right)


def _local_restore(snap: dict, scene) -> list[str]:
    """Откатывает только изменения ответа. Возвращает честные заметки о неполноте."""
    notes: list[str] = []
    before = snap.get("before") or {}
    after = snap.get("after") or {}
    saved = before.get("objects") or {}
    after_objs = after.get("objects") or {}
    manual = {int(uid) for uid in snap.get("manual") or ()}
    current = _objects_by_uid(scene)

    def user_touched(uid, obj) -> bool:
        record = after_objs.get(uid)
        if record is None:
            return False
        try:
            return not _record_matches(record, _object_record(obj))
        except ReferenceError:
            return False

    for uid in snap.get("added") or []:
        obj = current.get(uid)
        if obj is None:
            continue
        try:
            name = str(obj.name)
            if getattr(obj, "library", None) is not None:
                notes.append(f"{name}: библиотечный объект не удалён")
                continue
            if uid in manual:
                notes.append(f"{name}: добавлен вручную, оставлен")
                continue
            if user_touched(uid, obj):
                notes.append(f"{name}: изменён после ответа, не удалён")
                continue
            if _object_in_other_scene(obj, scene):
                _unlink_object_from_scene(obj, scene)
            else:
                bpy.data.objects.remove(obj, do_unlink=True)
        except Exception:
            notes.append(f"{getattr(obj, 'name', uid)}: не удалён")
    current = _objects_by_uid(scene)

    targets = []
    for uid in snap.get("changed") or []:
        record = saved.get(uid)
        obj = current.get(uid)
        if obj is None:
            if record is not None:
                notes.append(f"{record.get('name')}: объект недоступен для отката")
            continue
        if record is None:
            continue
        try:
            if uid in manual:
                notes.append(f"{obj.name}: ручная правка сохранена")
                continue
            if user_touched(uid, obj):
                notes.append(f"{obj.name}: изменён после ответа, откат пропущен")
                continue
        except ReferenceError:
            continue
        targets.append((uid, obj, record))
        try:
            if obj.name != record.get("name"):
                obj.name = record.get("name")
        except Exception:
            notes.append(f"{record.get('name')}: имя не восстановлено")
        parent_uid = int(record.get("parent") or 0)
        try:
            if parent_uid == 0:
                if obj.parent is not None:
                    obj.parent = None
            else:
                parent_obj = current.get(parent_uid) or _find_by_uid_global(parent_uid)
                if parent_obj is None:
                    notes.append(f"{record.get('name')}: родитель не найден, связь не восстановлена")
                elif obj.parent != parent_obj:
                    obj.parent = parent_obj
            inverse = record.get("parent_inverse")
            if inverse and len(inverse) == 16:
                obj.matrix_parent_inverse = _matrix_from(inverse)
        except Exception:
            notes.append(f"{record.get('name')}: связь с родителем не восстановлена")

    for uid, obj, record in targets:
        name = record.get("name")
        animated = bool(record.get("animated")) or bool(
            getattr(obj, "animation_data", None) and getattr(obj.animation_data, "action", None)
        )
        constrained = bool(record.get("constrained")) or bool(len(getattr(obj, "constraints", []) or []))
        if animated or constrained:
            notes.append(f"{name}: анимация/констрейнты, трансформация не откатывается")
        else:
            try:
                mode = record.get("rotation_mode")
                if mode:
                    obj.rotation_mode = mode
                basis = record.get("basis")
                if basis and len(basis) == 16:
                    obj.matrix_basis = _matrix_from(basis)
                elif record.get("matrix"):
                    obj.matrix_world = _matrix_from(record["matrix"])
                else:
                    obj.matrix_world.translation = record.get("loc") or (0.0, 0.0, 0.0)
            except Exception:
                notes.append(f"{name}: трансформация не восстановлена")
        try:
            view = getattr(getattr(bpy, "context", None), "view_layer", None)
            if view is not None:
                view.update()
        except Exception:
            pass
        before_mesh = record.get("mesh") or {}
        now_mesh = _mesh_stamp(obj) or {}
        if before_mesh and now_mesh and not _same_value("mesh", before_mesh, now_mesh):
            mesh = getattr(obj, "data", None)
            if before_mesh.get("coords") is None:
                notes.append("координаты меша > 2000 вершин не откатываются")
            elif before_mesh.get("verts") != now_mesh.get("verts") or before_mesh.get("topo") != now_mesh.get("topo"):
                notes.append(f"{name}: топология меша изменена, полный откат недоступен")
            elif int(getattr(mesh, "users", 1) or 1) > 1:
                notes.append(f"{name}: общий меш других объектов не откатывается")
            elif not _restore_mesh(obj, before_mesh):
                notes.append(f"{name}: меш не восстановлен")
        before_mats = record.get("materials") or ()
        now_mats = _material_stamp(obj) or ()
        if before_mats != now_mats:
            slots = getattr(getattr(obj, "data", None), "materials", None) or []
            if len(before_mats) != len(now_mats):
                notes.append(f"{name}: слоты материалов изменены, не откатываются")
            else:
                for index, entry in enumerate(before_mats):
                    if entry is None or index >= len(slots):
                        continue
                    material = slots[index]
                    if material is None:
                        continue
                    current_entry = now_mats[index]
                    if current_entry is None or len(entry) < 4 or len(current_entry) < 4:
                        notes.append(f"{name}: материал не откатывается")
                        continue
                    if entry[0] != current_entry[0]:
                        notes.append(f"{name}: материал заменён, не откатывается")
                        continue
                    if _material_in_other_scene(material, scene):
                        notes.append(f"{name}: общий материал другой сцены не откатывается")
                        continue
                    try:
                        material.diffuse_color = entry[1]
                        tree = getattr(material, "node_tree", None)
                        principled = next((node for node in tree.nodes if node.type == "BSDF_PRINCIPLED"), None) if tree else None
                        if principled is not None:
                            for socket_name, value in entry[2]:
                                if socket_name in principled.inputs:
                                    principled.inputs[socket_name].default_value = value
                    except Exception:
                        notes.append(f"{name}: значения материала не восстановлены")
                    if entry[3] != current_entry[3]:
                        notes.append(f"{name}: структура нод материала изменена, полный откат недоступен")

    for uid in snap.get("removed") or []:
        record = saved.get(uid) or {}
        notes.append(f"{record.get('name') or uid}: удалённый ответом объект не воссоздан")

    if before.get("camera") != after.get("camera") and scene is not None and hasattr(scene, "camera"):
        camera_uid = int(before.get("camera_uid") or 0)
        camera_name = str(before.get("camera") or "")
        if not camera_name and not camera_uid:
            try:
                scene.camera = None
            except Exception:
                notes.append("камера не снята")
        else:
            camera = current.get(camera_uid) if camera_uid else None
            if camera is None:
                camera = next((obj for obj in current.values() if getattr(obj, "name", "") == camera_name), None)
            if camera is None:
                notes.append("камера не найдена")
            else:
                try:
                    scene.camera = camera
                except Exception:
                    notes.append("камера не назначена")
    return notes


def _unreverted(snap: dict, scene) -> list[str]:
    """Что из изменений ответа осталось после отката. Независимые ручные данные не считаются."""
    before = snap.get("before") or {}
    saved = before.get("objects") or {}
    manual = {int(uid) for uid in snap.get("manual") or ()}
    current = _objects_by_uid(scene)
    notes: list[str] = []
    for uid in snap.get("added") or []:
        if uid in manual:
            continue
        obj = current.get(uid)
        if obj is not None:
            notes.append(f"{getattr(obj, 'name', uid)}: объект ответа остался в сцене")
    for uid in snap.get("changed") or []:
        if uid in manual:
            continue
        record = saved.get(uid)
        obj = current.get(uid)
        if record is None or obj is None:
            continue
        try:
            if not _record_matches(record, _object_record(obj)):
                notes.append(f"{record.get('name')}: изменение ответа не откачено")
        except ReferenceError:
            continue
    camera_name = str(before.get("camera") or "")
    now_camera = getattr(scene, "camera", None)
    if str(getattr(now_camera, "name", "") or "") != camera_name:
        notes.append("камера сцены не восстановлена")
    return notes


def revert(checkpoint: str, scene=None) -> RevertResult:
    snap = _CHECKPOINTS.get(checkpoint)
    if snap is None:
        return RevertResult("missing", "Точка отката уже недоступна")
    manual = {int(uid) for uid in snap.get("manual") or ()}
    if snap.get("conflict") and not manual:
        return RevertResult(
            "partial",
            "Пока шёл ответ, сцена менялась вручную. Общий откат не выполнен, точка сохранена.",
        )
    target = scene or snap.get("scene")
    if target is None:
        return RevertResult("partial", "Сцена отката недоступна, данные не изменялись")
    if "after" not in snap:
        return RevertResult(
            "partial",
            "Точка создана без набора изменений ответа. Полный откат недоступен, данные не изменялись.",
        )
    try:
        notes = _local_restore(snap, target)
        view = getattr(getattr(bpy, "context", None), "view_layer", None)
        if view is not None:
            view.update()
        notes.extend(_unreverted(snap, target))
    except ReferenceError:
        return RevertResult("missing", "Сцена закрыта")
    if notes:
        detail = "; ".join(dict.fromkeys(notes))
        return RevertResult("partial", f"Откат неполный: {detail}")
    _CHECKPOINTS.pop(checkpoint, None)
    if target is not None:
        _clear_token(target)
    return RevertResult("ok", "")


def _on_file_load(_dummy) -> None:
    clear_checkpoints()


try:
    handlers = bpy.app.handlers.load_post
    if _on_file_load not in handlers:
        handlers.append(_on_file_load)
except Exception:
    pass