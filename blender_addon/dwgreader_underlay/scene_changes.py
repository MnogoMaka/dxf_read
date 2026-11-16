"""Что ответ чата изменил в сцене, и шаг назад.

Снимок держится в памяти, в журнал сцены пишутся только строки карточки.
"""

from __future__ import annotations

import uuid

import bpy


_NUMBER_STEP = 1e-4
_MAX_CHECKPOINTS = 8


_CHECKPOINTS: dict[str, dict] = {}
_PENDING: dict = {"token": "", "before": None}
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
    if before.get("camera") != after.get("camera") and after.get("camera"):
        camera = str(after.get("camera") or "")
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
        return f"{item.get('name')}: координаты большого меша обнаружены, но не откатываются"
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


def _mesh_stamp(obj) -> dict | None:
    if str(getattr(obj, "type", "")) != "MESH":
        return None
    mesh = getattr(obj, "data", None)
    vertices = getattr(mesh, "vertices", None)
    if vertices is None:
        return None
    coords = []
    digest = 0
    for vertex in vertices:
        point = _round_vector(vertex.co)
        coords.append(point)
        for value in point:
            digest = (digest * 1315423911 + int(value * 10000)) & 0xFFFFFFFFFFFFFFFF
    stored = coords if len(coords) <= 2000 else None
    return {"verts": len(coords), "hash": digest, "coords": stored}


def _material_stamp(obj) -> tuple:
    data = getattr(obj, "data", None)
    slots = getattr(data, "materials", None)
    if not slots:
        return ()
    found = []
    for material in slots:
        if material is None:
            found.append(None)
            continue
        color = tuple(getattr(material, "diffuse_color", ()) or ())
        found.append((str(material.name), _round_vector(color[:4]) if color else ()))
    return tuple(found)


def _modifier_stamp(obj) -> tuple:
    found = []
    for modifier in list(getattr(obj, "modifiers", []) or []):
        found.append((
            str(getattr(modifier, "name", "")),
            str(getattr(modifier, "type", "")),
            bool(getattr(modifier, "show_viewport", True)),
            bool(getattr(modifier, "show_render", True)),
        ))
    return tuple(found)


def _object_record(obj) -> dict:
    matrix = None
    rotation = None
    scale = None
    try:
        flat = []
        for row in obj.matrix_world:
            flat.extend(float(value) for value in row)
        matrix = _round_vector(flat)
        rotation = _round_vector(obj.matrix_world.to_euler())
        scale = _round_vector(obj.matrix_world.to_scale())
    except Exception:
        pass
    parent = getattr(obj, "parent", None)
    return {
        "name": str(obj.name),
        "type": str(getattr(obj, "type", "")),
        "collection": _collection_name(obj),
        "loc": _location(obj),
        "rot": rotation,
        "scale": scale,
        "matrix": matrix,
        "parent": _uid(parent) if parent is not None else 0,
        "hide": (
            bool(getattr(obj, "hide_viewport", False)),
            bool(getattr(obj, "hide_render", False)),
        ),
        "mesh": _mesh_stamp(obj),
        "materials": _material_stamp(obj),
        "modifiers": _modifier_stamp(obj),
    }


def capture_scene(scene=None) -> dict:
    """Снимок объектов целевой сцены. Другие сцены в карточку не попадают."""
    if scene is None:
        scene = getattr(getattr(bpy, "context", None), "scene", None)
    if scene is not None and getattr(scene, "objects", None) is not None:
        source = list(scene.objects)
        camera = getattr(scene, "camera", None)
    else:
        source = list(getattr(getattr(bpy, "data", None), "objects", []) or [])
        camera = None
    objects = {}
    for obj in source:
        try:
            name = str(obj.name)
        except ReferenceError:
            continue
        if name.startswith("."):
            continue
        objects[_uid(obj)] = _object_record(obj)
    return {"objects": objects, "camera": camera.name if camera else ""}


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


def mark_user_conflict() -> None:
    """Ручное действие между инструментами. Глобальный Undo в этом случае не обещается."""
    _PENDING["conflict"] = True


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
    _PENDING["scene"] = scene


def take_result(scene=None) -> dict | None:
    before = _PENDING.get("before")
    token = str(_PENDING.get("token") or "")
    conflict = bool(_PENDING.get("conflict"))
    target = scene or _PENDING.get("scene") or getattr(getattr(bpy, "context", None), "scene", None)
    _PENDING["before"] = None
    _PENDING["token"] = ""
    _PENDING["conflict"] = False
    _PENDING["scene"] = None
    if not before or not token:
        return None
    changes = diff_snapshots(before, capture_scene(target))
    if is_empty(changes):
        if target is not None:
            _clear_token(target)
        return None
    _CHECKPOINTS[token] = {
        "before": before,
        "token": token,
        "scene": target,
        "conflict": conflict,
    }
    _trim_checkpoints()
    text = headline(changes)
    if conflict:
        text = f"{text}. Были ручные правки во время ответа"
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
    if scene is not None and str(scene.get("dwgreader_undo_token") or "") == checkpoint:
        _clear_token(scene)


def clear_checkpoints() -> None:
    _CHECKPOINTS.clear()
    _PENDING["before"] = None
    _PENDING["token"] = ""
    _PENDING["scene"] = None
    _PENDING["conflict"] = False


def _objects_by_uid(scene) -> dict:
    found = {}
    source = list(getattr(scene, "objects", []) or []) if scene is not None else []
    for obj in source:
        try:
            found[_uid(obj)] = obj
        except ReferenceError:
            continue
    return found


def _restore_matrix(obj, values) -> bool:
    if not values or len(values) != 16:
        return False
    try:
        from mathutils import Matrix

        rows = tuple(values[index:index + 4] for index in range(0, 16, 4))
        obj.matrix_world = Matrix(rows)
        return True
    except Exception:
        return False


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


def _local_restore(before: dict, scene) -> list[str]:
    """Возвращает поддерживаемые поля по uid. Невосстановимое остаётся в списке."""
    notes: list[str] = []
    current = _objects_by_uid(scene)
    saved = before.get("objects") or {}
    for uid, obj in list(current.items()):
        if uid in saved:
            continue
        try:
            if getattr(obj, "library", None) is not None:
                notes.append(f"{obj.name}: библиотечный объект не удалён")
                continue
            bpy.data.objects.remove(obj, do_unlink=True)
        except Exception:
            notes.append(f"{getattr(obj, 'name', uid)}: не удалён")
    current = _objects_by_uid(scene)
    for uid, record in saved.items():
        obj = current.get(uid)
        if obj is None:
            notes.append(f"{record.get('name')}: удалённый объект не воссоздан")
            continue
        try:
            if obj.name != record.get("name"):
                obj.name = record.get("name")
        except Exception:
            notes.append(f"{record.get('name')}: имя не восстановлено")
        if not _restore_matrix(obj, record.get("matrix")):
            try:
                obj.matrix_world.translation = record.get("loc") or (0.0, 0.0, 0.0)
            except Exception:
                notes.append(f"{record.get('name')}: трансформация не восстановлена")
        for channel, attr in (("loc", "location"), ("rot", "rotation_euler"), ("scale", "scale")):
            values = record.get(channel)
            if values is None:
                continue
            try:
                setattr(obj, attr, values)
            except Exception:
                notes.append(f"{record.get('name')}: {channel} не восстановлен")
        try:
            view = getattr(getattr(bpy, "context", None), "view_layer", None)
            if view is not None:
                view.update()
        except Exception:
            pass
        mesh_stamp = record.get("mesh") or {}
        if mesh_stamp.get("coords") is None and mesh_stamp.get("verts"):
            notes.append(f"{record.get('name')}: координаты большого меша не откатываются")
        elif mesh_stamp.get("coords") is not None and not _restore_mesh(obj, mesh_stamp):
            notes.append(f"{record.get('name')}: меш не восстановлен")
        parent_uid = int(record.get("parent") or 0)
        if parent_uid and parent_uid not in current and parent_uid not in saved:
            notes.append(f"{record.get('name')}: родитель не найден")
    camera_name = str(before.get("camera") or "")
    if scene is not None and hasattr(scene, "camera"):
        if not camera_name:
            try:
                scene.camera = None
            except Exception:
                notes.append("камера не снята")
        else:
            camera = next((obj for obj in current.values() if getattr(obj, "name", "") == camera_name), None)
            if camera is None:
                notes.append("камера не найдена")
            else:
                try:
                    scene.camera = camera
                except Exception:
                    notes.append("камера не назначена")
    return notes


def revert(checkpoint: str, scene=None) -> RevertResult:
    snap = _CHECKPOINTS.get(checkpoint)
    if snap is None:
        return RevertResult("missing", "Точка отката уже недоступна")
    if snap.get("conflict"):
        return RevertResult(
            "partial",
            "Пока шёл ответ, сцена менялась вручную. Общий откат не выполнен, точка сохранена.",
        )
    target = scene or snap.get("scene")
    notes = _local_restore(snap["before"], target)
    changes = diff_snapshots(snap["before"], capture_scene(target))
    if notes or not is_empty(changes):
        detail = "; ".join(notes) or headline(changes)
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
