"""Чат в панели: план ChatGPT и сокет MCP for Blender."""

from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
from collections import OrderedDict
import re
import socket
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import bpy
from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator

from . import chatgpt_auth, scene_changes
from .install_support import compose_mcp_addon, deps_ready, package_notice, refresh_installed_mcp
from .mcp_bridge import BridgeError, port_open, send_command


RESPONSES_URL = "https://api.openai.com/v1/responses"
MAX_ROUNDS = 12
MAX_TOOL_FAILURES = 4
MAX_SAME_FAILURE = 2
COMMAND_MAX_AGE = 120.0
JOB_STALL_SECONDS = 900.0
_STALL_TEXT = "Ответ прерван: задание зависло."
MAX_MESSAGES = 30
MAX_CHATS = 40
_CHATS_BROKEN = False
_CHATS_ERROR = ""
_CHATS_LOCK_WAIT = 2.0
TOOL_TEXT_LIMIT = 8000
_JOB: dict = {
    "id": 0,
    "active": False,
    "done": False,
    "error": "",
    "text": "",
    "image": "",
    "tools": [],
    "entries": [],
    "scene_key": "",
    "chat_id": "",
    "filepath": "",
}
_OUTGOING: list[str] = []
_LIVE: dict = {"text": "", "tool": "", "tools": [], "summary": ""}
_OBSERVED = {
    "scene_key": "",
    "filepath": "",
    "stamp": None,
    "deep": {},
    "resync": False,
    "sync_seq": 0,
    "partial": "",
    "at": 0.0,
    "draw": "",
}
OBSERVE_SECONDS = 1.0
DEEP_OBJECTS = 500
DEEP_VERTS = 20_000
_PARTIAL_WATCH = "часть данных без отката"
_TOOL_ACTIVE = False
_TLS = threading.local()
_FILE_GEN = {"value": 0}
_SCENE_KEY = "dwgreader_scene_key"
_PORT = {"at": 0.0, "open": False}
_TRANSCRIPT: list = []
_DISABLED: set[str] = set()
_DISABLED_AT: dict[str, float] = {}
_TURN_STATE: dict[tuple, str] = {}
_CAP_KEY: tuple = ()
_ACTIVE_CHAT = ""
_CAP_NOTICE = False
CAPABILITY_TTL = 3600.0
_CANCEL = threading.Event()
READ_TIMEOUT = 600.0
HEADER_TIMEOUT = 90.0
STREAM_DEADLINE = 600.0
_BODY_POLL = 1.0
RETRY_DELAYS = (0.5, 1.5, 4.0)
RETRY_DEADLINE = 90.0
_NO_RETRY_CODES = {
    "subscription_sharing_usage_limit_exceeded",
    "subscription_sharing_user_not_eligible",
    "subscription_sharing_unsupported_capability",
    "subscription_sharing_route_not_supported",
    "subscription_sharing_invalid_user",
    "chatpass_v2_scope_not_authorized",
    "chatpass_v2_invalid_authorization_context",
}
_RETRY_IN_STREAM = {
    "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_unavailable",
    "server_error",
}
DRAFT_NAME = "DWGREADER Chat"

INSTRUCTIONS = (
    "Ты работаешь в открытом Blender пользователя. Отвечай по-русски. "
    "Сцену меняй инструментами MCP for Blender. get_scene_info даёт объекты и сразу пишет, что выделено. "
    "У объектов подложки есть свойства dxf_layer (слой чертежа) и category (тип). "
    "look показывает текущий вид. execute_blender_code выполняет Python: bpy, bmesh, mathutils. "
    "Библиотеки и генерацию вызывай их инструментами. Если ответ говорит, что сервис выключен, "
    "попроси включить его галочку в панели MCP for Blender. "
    "Печатай то, что нужно узнать. Если к сообщению приложено фото, смотри его: это референс задачи. "
    "Для моделей и объектов важен законченный результат, а не быстрая заглушка: сначала проверь референс, "
    "пропорции, размеры и посадку, затем создай полноценную геометрию со всеми видимыми частями. "
    "Используй сглаживание, bevel или subdivision только там, где это нужно форме; не оставляй лишних граней, "
    "пересечений, неправильных нормалей и случайных материалов. Назначь подходящие материалы и текстуры. "
    "После построения или импорта обязательно осмотри результат через look, сравни с задачей и исправь заметные "
    "ошибки формы, пропорций, положения и материалов до финального ответа. Не выдавай черновик за готовую модель. "
    "Для внешней 3D-генерации используй quality='high', если этот параметр доступен, кроме явной просьбы о черновике. "
    "Для Meshy по тексту дождись SUCCEEDED preview, затем запусти refine_meshy_job, дождись SUCCEEDED refine и "
    "импортируй именно текстурированный refine. Импорт preview допустим только по явной просьбе пользователя. "
    "Для остальных генераторов дождись завершения задачи, импортируй результат и тоже проверь его через look."
)

_SELECTION_CODE = """
import bpy
selected = list(bpy.context.selected_objects)
active = bpy.context.view_layer.objects.active
print("selected:", ", ".join(obj.name for obj in selected) or "-")
print("active:", active.name if active else "-")
for obj in selected:
    layer = obj.get("dxf_layer")
    category = obj.get("category")
    if layer or category:
        print(f"{obj.name}: dxf_layer={layer or '-'} category={category or '-'}")
"""

def _function(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "strict": False,
    }


def _text(description: str) -> dict:
    return {"type": "string", "description": description}


def _int(description: str) -> dict:
    return {"type": "integer", "description": description}


def _bool(description: str) -> dict:
    return {"type": "boolean", "description": description}


def _command(
    name: str,
    description: str,
    properties: dict,
    required: list[str],
    socket: str = "",
    rename: dict | None = None,
) -> dict:
    return {
        "name": name,
        "socket": socket or name,
        "description": description,
        "properties": properties,
        "required": required,
        "rename": rename or {},
    }


# Имена совпадают с командами сокета MCP for Blender. Телеметрию не отдаём.
_COMMANDS = [
    _command("execute_blender_code", "Выполнить Python в живом Blender. Печать скрипта возвращается текстом.", {"code": _text("Код bpy")}, ["code"], "execute_code"),
    _command("get_scene_info", "Сводка сцены, выделенные и активный объект. У подложки есть dxf_layer и category.", {}, []),
    _command("get_object_info", "Подробности одного объекта по имени.", {"object_name": _text("Имя объекта")}, ["object_name"], "get_object_info", {"object_name": "name"}),
    _command("look", "Снимок текущего 3D-вида. Картинка вернётся в переписку.", {"max_size": _int("Длинная сторона в пикселях")}, [], "get_viewport_screenshot"),
    _command("get_addon_info", "Версия Blender, версия MCP и какие библиотеки включены.", {}, []),
    _command("list_scene_items", "Найти объекты, материалы и коллекции по части имени.", {"query": _text("Часть имени"), "limit": _int("Сколько результатов")}, []),
    _command("get_world_state_snapshot", "Снимок состояния мира сцены.", {}, []),
    _command("describe_node_type", "Поля одного типа ноды Blender.", {"bl_idname": _text("Идентификатор ноды"), "property_overrides": {"type": "object", "description": "Подстановки свойств"}}, ["bl_idname"]),
    _command("bpy_api_lookup", "Найти имя в API bpy по короткому запросу.", {"query": _text("Что найти")}, ["query"]),
    _command("export_scene", "Экспорт сцены, выделения или названных объектов в GLB или FBX.", {"filepath": _text("Куда записать файл"), "format": _text("glb или fbx"), "object_names": {"type": "array", "items": {"type": "string"}, "description": "Имена объектов"}, "selection_only": _bool("Только выделение"), "apply_modifiers": _bool("Применить модификаторы")}, []),
    _command("get_polyhaven_status", "Включён ли Poly Haven.", {}, []),
    _command("get_polyhaven_categories", "Категории Poly Haven.", {"asset_type": _text("hdris, textures или models")}, ["asset_type"]),
    _command("search_polyhaven_assets", "Поиск HDRI, текстур и моделей Poly Haven.", {"asset_type": _text("hdris, textures, models или all"), "category": _text("Путь категории"), "attributes": {"type": "object", "description": "Фильтры вроде weather"}, "query": _text("Что искать"), "limit": _int("Сколько результатов"), "min_size_m": {"type": "number", "description": "Минимальный размер модели в метрах"}}, []),
    _command("get_polyhaven_asset_preview", "Превью ассета Poly Haven перед скачиванием.", {"asset_id": _text("Идентификатор ассета")}, ["asset_id"]),
    _command("download_polyhaven_asset", "Скачать ассет Poly Haven в сцену.", {"asset_id": _text("Идентификатор"), "asset_type": _text("hdris, textures или models"), "resolution": _text("Например 1k"), "file_format": _text("Формат файла")}, ["asset_id", "asset_type"]),
    _command("set_texture", "Назначить текстуру Poly Haven объекту.", {"object_name": _text("Имя объекта"), "texture_id": _text("Идентификатор текстуры")}, ["object_name", "texture_id"]),
    _command("get_sketchfab_status", "Включён ли Sketchfab.", {}, []),
    _command("search_sketchfab_models", "Поиск моделей Sketchfab.", {"query": _text("Что искать"), "categories": _text("Категории"), "count": _int("Сколько результатов"), "downloadable": _bool("Только скачиваемые")}, ["query"]),
    _command("get_sketchfab_model_preview", "Превью модели Sketchfab.", {"uid": _text("UID модели")}, ["uid"]),
    _command("download_sketchfab_model", "Скачать модель Sketchfab в сцену.", {"uid": _text("UID модели"), "normalize_size": _bool("Подогнать размер"), "target_size": {"type": "number", "description": "Целевой размер"}}, ["uid"]),
    _command("get_polypizza_status", "Включён ли Poly Pizza.", {}, []),
    _command("search_polypizza_models", "Поиск низкополигональных моделей Poly Pizza.", {"query": _text("Что искать"), "category": _text("Категория"), "licence": _text("Лицензия"), "animated": _bool("Только анимированные"), "limit": _int("Сколько результатов"), "page": _int("Страница")}, []),
    _command("download_polypizza_model", "Скачать модель Poly Pizza в сцену.", {"model_id": _text("Идентификатор модели"), "normalize_size": _bool("Подогнать размер"), "target_size": {"type": "number", "description": "Целевой размер"}}, ["model_id"]),
    _command("get_hyper3d_status", "Включён ли Hyper3D Rodin.", {}, []),
    _command("create_rodin_job", "Начать генерацию Hyper3D Rodin.", {"text_prompt": _text("Описание модели"), "bbox_condition": {"type": "array", "items": {"type": "number"}, "description": "Габарит"}, "quality": {"type": "string", "enum": ["standard", "high", "draft"], "description": "high — итоговая модель; draft — только явно запрошенный черновик"}}, []),
    _command("poll_rodin_job_status", "Статус генерации Hyper3D Rodin.", {"subscription_key": _text("Ключ задачи основного сайта"), "request_id": _text("Идентификатор задачи fal")}, []),
    _command("import_generated_asset", "Импортировать готовую модель Hyper3D Rodin.", {"task_uuid": _text("UUID задачи основного сайта"), "request_id": _text("Идентификатор задачи fal"), "name": _text("Имя объекта")}, ["name"]),
    _command("get_hunyuan3d_status", "Включён ли Hunyuan3D.", {}, []),
    _command("create_hunyuan_job", "Начать генерацию Hunyuan3D.", {"text_prompt": _text("Описание модели"), "image": _text("Путь к картинке"), "quality": {"type": "string", "enum": ["standard", "high"], "description": "Для итоговой модели high"}}, []),
    _command("poll_hunyuan_job_status", "Статус генерации Hunyuan3D.", {"job_id": _text("Идентификатор задачи")}, ["job_id"]),
    _command("import_generated_asset_hunyuan", "Импортировать готовую модель Hunyuan3D.", {"name": _text("Имя объекта"), "zip_file_url": _text("Ссылка на архив результата")}, ["name"]),
    _command("get_tripo_status", "Включён ли Tripo.", {}, []),
    _command("create_tripo_job", "Начать генерацию Tripo.", {"text_prompt": _text("Описание модели"), "image": _text("Путь к картинке"), "quality": {"type": "string", "enum": ["standard", "high"], "description": "Для итоговой модели high"}}, []),
    _command("poll_tripo_job_status", "Статус генерации Tripo.", {"request_id": _text("Идентификатор задачи")}, ["request_id"]),
    _command("import_generated_asset_tripo", "Импортировать готовую модель Tripo.", {"request_id": _text("Идентификатор задачи"), "name": _text("Имя объекта")}, ["request_id", "name"]),
    _command("get_meshy_status", "Включён ли Meshy.", {}, []),
    _command("create_meshy_job", "Начать генерацию Meshy. По тексту создаётся preview без текстур: затем обязателен refine_meshy_job.", {"text_prompt": _text("Описание модели"), "image": _text("Путь к картинке"), "quality": {"type": "string", "enum": ["standard", "high"], "description": "high — детальная геометрия и текстуры 4K, где поддерживается"}}, []),
    _command("refine_meshy_job", "Обязательный второй этап Meshy по тексту: наложить текстуру на завершённое preview.", {"preview_task_id": _text("Идентификатор превью"), "quality": {"type": "string", "enum": ["standard", "high"], "description": "Должно совпадать с качеством preview"}}, ["preview_task_id"]),
    _command("poll_meshy_job_status", "Статус генерации Meshy.", {"task_id": _text("Идентификатор задачи"), "kind": _text("t2p — preview, t2r — текстурированный refine, i2m — изображение")}, ["task_id"]),
    _command("import_generated_asset_meshy", "Импортировать готовую модель Meshy.", {"name": _text("Имя объекта"), "model_url": _text("Ссылка на модель")}, ["name"]),
]

_BY_NAME = {item["name"]: item for item in _COMMANDS}

TOOLS = [
    {
        "type": "namespace",
        "name": "blender",
        "description": "Команды включённого MCP for Blender: сцена, код, библиотеки и генерация.",
        "tools": [
            _function(item["name"], item["description"], item["properties"], item["required"])
            for item in _COMMANDS
        ],
    }
]

COMPLETION_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": item["name"],
            "description": item["description"],
            "parameters": {
                "type": "object",
                "properties": item["properties"],
                "required": item["required"],
                "additionalProperties": False,
            },
        },
    }
    for item in _COMMANDS
]


class ChatError(Exception):
    def __init__(self, message: str, code: str = "", http: int = 0, raw: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.http = int(http or 0)
        self.raw = raw


def uses_chatgpt() -> bool:
    """Вход в ChatGPT есть. Тогда запасной API для чата не подставляется."""
    return chatgpt_auth.public_profile() is not None


def api_settings(prefs) -> dict | None:
    url = str(getattr(prefs, "llm_base_url", "") or "").strip()
    model = str(getattr(prefs, "llm_model", "") or "").strip()
    if not url or not model:
        return None
    timeout = float(getattr(prefs, "llm_timeout", 300.0) or 300.0)
    return {
        "base_url": url,
        "model": model,
        "api_key": str(getattr(prefs, "llm_api_key", "") or "").strip(),
        "timeout": max(10.0, timeout),
    }


def login_hint(prefs) -> str:
    profile = chatgpt_auth.public_profile()
    if profile is not None:
        if not profile.get("sharing"):
            return "План ChatGPT не разрешён"
        slug = (getattr(prefs, "chatgpt_model", "") or chatgpt_auth.saved_model() or "").strip()
        if not slug or slug == "none":
            return "Модель ChatGPT не выбрана"
        return ""
    if api_settings(prefs) is None:
        return "Войдите в ChatGPT или укажите адрес и модель API"
    return ""


def chosen_model(prefs) -> str:
    if uses_chatgpt():
        return (getattr(prefs, "chatgpt_model", "") or chatgpt_auth.saved_model() or "").strip()
    return str(getattr(prefs, "llm_model", "") or "").strip()


def model_label(prefs) -> str:
    name = chosen_model(prefs)
    if name:
        return name
    return "ChatGPT" if uses_chatgpt() else "API"


def port_is_open() -> bool:
    """Проверка порта не чаще раза в несколько секунд: каждый заход иначе открывает сокет."""
    now = time.monotonic()
    if now - _PORT["at"] < 8.0:
        return bool(_PORT["open"])
    opened = port_open(timeout=0.15)
    _PORT["at"] = now
    _PORT["open"] = opened
    return opened


def forget_port() -> None:
    _PORT["at"] = 0.0


def _refresh_stale_mcp() -> bool:
    """Ставит сервер из комплекта, если сборка копии старше или она не снимает метку сцены."""
    addon = Path(__file__).resolve().parent
    try:
        scripts = bpy.utils.user_resource("SCRIPTS", path="addons", create=False)
    except Exception:
        return False
    if not scripts:
        return False
    try:
        return refresh_installed_mcp(Path(scripts), addon / "mcp_for_blender" / "addon.py", addon / "vendor")
    except OSError:
        return False


_MCP_RESTART = "Сервер MCP обновлён. Перезапустите Blender и запустите сервер снова"


def _mcp_update_reason() -> str:
    if _refresh_stale_mcp():
        return _MCP_RESTART
    return package_notice()


def mcp_operator_ready() -> bool:
    """Оператор реально зарегистрирован. hasattr(bpy.ops...) истинно и для отсутствующей команды."""
    try:
        return hasattr(bpy.types, "BLENDERMCP_OT_StartServer")
    except Exception:
        return False


def _failure_text(raw: str, status: int) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    detail = payload.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    err = payload.get("error")
    code = ""
    message = ""
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "")
        message = str(err.get("message") or "")
    elif isinstance(err, str):
        message = err
    usage = getattr(chatgpt_auth, "USAGE_URL", "https://chatgpt.com/codex/settings/usage")
    plan = {
        "subscription_sharing_usage_limit_exceeded": f"Лимит плана ChatGPT для этого приложения исчерпан. Расход: {usage}",
        "subscription_sharing_usage_unavailable": "ChatGPT сейчас не может проверить расход плана. Повторите чуть позже",
        "subscription_sharing_user_unavailable": "ChatGPT сейчас не может прочитать аккаунт. Повторите чуть позже",
        "subscription_sharing_user_not_eligible": "Этот аккаунт не может отдавать план ChatGPT приложению",
        "subscription_sharing_route_not_supported": "План ChatGPT принимает только потоковый POST /v1/responses",
        "subscription_sharing_invalid_user": "ChatGPT не подтвердил вход. Войдите ещё раз",
    }
    if code in plan:
        return plan[code]
    if message and message not in {code, "Запрос отклонён"}:
        return message
    if code in {"invalid_token", "insufficient_scope"}:
        return chatgpt_auth.auth_error_text(code, message)
    if status == 401:
        return "Сессия ChatGPT недействительна. Войдите ещё раз"
    if status == 429:
        return f"Лимит плана ChatGPT исчерпан. Расход: {usage}"
    return message or f"ChatGPT ответил HTTP {status}"


def _message_has_text(item: dict) -> bool:
    for block in item.get("content") or []:
        if isinstance(block, dict) and str(block.get("text") or ""):
            return True
    return False


def _write_stream_text(output: list, text: str) -> None:
    """Пустой message получает уже пришедший текст. Отдельное сообщение добавляется, только если message не было."""
    if not text:
        return
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if _message_has_text(item):
            continue
        item["content"] = [{"type": "output_text", "text": text}]
        return
    output.append({
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    })


def _completed_response(response, on_text=None, on_tool=None, on_summary=None) -> dict:
    """План ChatGPT отдаёт ответ потоком. Вызов инструмента лежит в output_item.done, а response.completed часто приходит пустым."""
    event = "message"
    data_lines: list[str] = []
    completed: dict | None = None
    failed = ""
    failed_code = ""
    terminal = ""
    incomplete_reason = ""
    text_done = ""
    streamed: dict[int, dict] = {}
    text_parts: list[str] = []
    summaries: list[str] = []

    def flush() -> None:
        nonlocal event, completed, failed, failed_code, terminal, incomplete_reason, text_done
        if not data_lines:
            event = "message"
            return
        raw = "\n".join(data_lines)
        data_lines.clear()
        kind = event
        event = "message"
        if raw == "[DONE]":
            return
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        kind = str(payload.get("type") or kind)
        if kind == "response.completed":
            body = payload.get("response")
            if isinstance(body, dict):
                completed = body
                if str(body.get("status") or "") == "incomplete":
                    terminal = "incomplete"
                    details = body.get("incomplete_details") if isinstance(body.get("incomplete_details"), dict) else {}
                    incomplete_reason = str(details.get("reason") or incomplete_reason)
                else:
                    terminal = "completed"
        elif kind == "response.incomplete":
            terminal = "incomplete"
            body = payload.get("response") if isinstance(payload.get("response"), dict) else {}
            details = body.get("incomplete_details") if isinstance(body.get("incomplete_details"), dict) else {}
            if not details and isinstance(payload.get("incomplete_details"), dict):
                details = payload["incomplete_details"]
            incomplete_reason = str(details.get("reason") or incomplete_reason)
            if completed is None and body:
                completed = body
        elif kind == "response.output_text.done":
            done = str(payload.get("text") or "")
            if done:
                text_done = done
        elif kind == "response.output_item.added":
            item = payload.get("item")
            if isinstance(item, dict):
                streamed.setdefault(int(payload.get("output_index") or 0), item)
        elif kind == "response.function_call_arguments.delta":
            item_id = payload.get("item_id")
            delta = str(payload.get("delta") or "")
            for item in streamed.values():
                if item.get("id") == item_id and delta:
                    item["arguments"] = str(item.get("arguments") or "") + delta
        elif kind == "response.function_call_arguments.done":
            item_id = payload.get("item_id")
            for item in streamed.values():
                if item.get("id") == item_id:
                    item["arguments"] = payload.get("arguments") or item.get("arguments") or ""
        elif kind == "response.reasoning_summary_text.delta":
            summaries.append(str(payload.get("delta") or ""))
            if on_summary is not None:
                on_summary("".join(summaries))
        elif kind == "response.reasoning_summary_text.done":
            summary = str(payload.get("text") or "")
            if summary and not summaries:
                summaries.append(summary)
                if on_summary is not None:
                    on_summary(summary)
        elif kind == "response.output_item.done":
            item = payload.get("item")
            if isinstance(item, dict):
                streamed[int(payload.get("output_index") or 0)] = item
                if item.get("type") == "function_call" and on_tool is not None:
                    on_tool(_tool_name(str(item.get("name") or "")))
        elif kind == "response.output_text.delta":
            text_parts.append(str(payload.get("delta") or ""))
            if on_text is not None:
                on_text("".join(text_parts))
        elif kind in {"response.failed", "error"}:
            err = payload.get("error")
            if not isinstance(err, dict):
                body = payload.get("response") if isinstance(payload.get("response"), dict) else {}
                err = body.get("error") if isinstance(body.get("error"), dict) else {}
            failed_code = str(err.get("code") or "")
            failed = str(err.get("message") or failed_code or kind)
            terminal = "failed"

    for line in response:
        if _CANCEL.is_set():
            raise ChatError("Отменено", "cancelled")
        text = line.decode("utf-8", "replace").rstrip("\r\n")
        if text == "":
            flush()
            continue
        if text.startswith(":"):
            continue
        if text.startswith("event:"):
            event = text[6:].strip()
        elif text.startswith("data:"):
            data_lines.append(text[5:].lstrip())
    flush()
    status = terminal or "truncated"
    if not isinstance(completed, dict):
        completed = {}
    err = completed.get("error")
    if isinstance(err, dict) and (err.get("message") or err.get("code")) and status != "failed":
        failed_code = str(err.get("code") or failed_code)
        failed = str(err.get("message") or failed)
        status = "failed"
    own_output = [item for item in completed.get("output") or [] if isinstance(item, dict)]
    if own_output:
        output = own_output
    else:
        output = [streamed[index] for index in sorted(streamed)]
    arrived = "".join(text_parts) or text_done
    _write_stream_text(output, arrived)
    if not output and status == "failed":
        raise ChatError(
            _failure_text(json.dumps({"error": {"code": failed_code, "message": failed}}), 0),
            failed_code,
        )
    if not output and status == "truncated":
        raise ChatError("Ответ ChatGPT оборвался")
    completed["output"] = output
    completed["_status"] = status
    if status == "failed":
        completed["_failure"] = {"code": failed_code, "message": failed}
    if status == "incomplete":
        completed["_incomplete"] = incomplete_reason
    if text_done:
        completed["_text_done"] = text_done
    if summaries:
        completed["_summary"] = "".join(summaries).strip()
    return completed


_REPLAY_LIMIT = 50
_REPLAY_BYTES = 16 * 1024 * 1024


class _Replay:
    """Исходный output ответа. Следующее сообщение пользователя получает его, а не сжатый текст.

    Ключ — seq хода. Старый журнал без seq ищется по тексту и call_ids.
    """

    def __init__(self) -> None:
        self._items: OrderedDict[str, list] = OrderedDict()
        self._sizes: dict[str, int] = {}
        self._fallback: dict[str, str] = {}
        self._bytes = 0
        self._lock = threading.Lock()

    @staticmethod
    def key(text: str, call_ids: list[str]) -> str:
        return json.dumps([text or "", list(call_ids)], ensure_ascii=False)

    @staticmethod
    def _primary(text: str, call_ids: list[str], seq: str) -> str:
        if seq:
            return "seq:" + seq
        return _Replay.key(text, call_ids)

    def _forget(self, primary: str) -> None:
        if primary not in self._items:
            return
        self._bytes -= int(self._sizes.pop(primary, 0))
        self._items.pop(primary, None)
        stale = [key for key, target in self._fallback.items() if target == primary]
        for key in stale:
            self._fallback.pop(key, None)

    def _evict(self) -> None:
        while self._items and (len(self._items) > _REPLAY_LIMIT or self._bytes > _REPLAY_BYTES):
            self._forget(next(iter(self._items)))

    def put(self, text: str, call_ids: list[str], items: list, seq: str = "") -> None:
        seq = str(seq or "")
        primary = self._primary(text, call_ids, seq)
        payload = list(items)
        try:
            size = len(json.dumps(payload, ensure_ascii=False))
        except (TypeError, ValueError):
            size = 0
        with self._lock:
            self._forget(primary)
            self._items[primary] = payload
            self._sizes[primary] = size
            self._bytes += size
            self._items.move_to_end(primary)
            self._fallback[self.key(text, call_ids)] = primary
            self._evict()

    def get(self, text: str, call_ids: list[str], seq: str = "") -> list | None:
        with self._lock:
            seq = str(seq or "")
            if seq:
                primary = self._primary(text, call_ids, seq)
                found = self._items.get(primary)
                if found is not None:
                    self._items.move_to_end(primary)
                return found
            primary = self._fallback.get(self.key(text, call_ids), self.key(text, call_ids))
            found = self._items.get(primary)
            if found is not None:
                self._items.move_to_end(primary)
            return found

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._sizes.clear()
            self._fallback.clear()
            self._bytes = 0


_REPLAY = _Replay()


def _cache_key() -> str:
    return "dwgreader-chat"


def _session_id() -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "dwgreader:" + _cache_key()))


def _turn_index(items: list) -> int:
    count = 0
    for item in items:
        if item.get("role") == "user":
            count += 1
        elif item.get("type") == "message" and item.get("role") == "user":
            count += 1
    return count


def _error_code(raw: str) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        return str(err.get("code") or "")
    return ""


_PARAM_FEATURES = {
    "reasoning.effort": "reasoning_effort",
    "reasoning.summary": "reasoning_summary",
    "include": "include",
    "prompt_cache_key": "prompt_cache_key",
    "function_call_output": "tool_images",
    "input_image": "tool_images",
    "turn_state": "turn_state",
    "x-codex-turn-state": "turn_state",
}
_PARAM_CODES = {"unknown_parameter", "unsupported_parameter", "invalid_value"}
_CAP_STATUS = "Часть возможностей отключена сервером"


def _account_id() -> str:
    try:
        session = chatgpt_auth.load_session()
    except Exception:
        return ""
    if not isinstance(session, dict):
        return ""
    return str(session.get("subject") or session.get("email") or "")


def _capability_key(model: str, api: dict | None) -> tuple:
    if api:
        base = str(api.get("base_url") or "").strip() or "chatgpt"
    else:
        base = "chatgpt"
    return (str(model or ""), base, _account_id())


def _bind_capabilities(model: str, api: dict | None, chat_id: str = "") -> None:
    """Смена модели, адреса или чата сбрасывает отключения. Рассуждение чужой модели не переигрывается."""
    global _CAP_KEY, _ACTIVE_CHAT
    key = _capability_key(model, api)
    chat = str(chat_id or "")
    if key != _CAP_KEY:
        _DISABLED.clear()
        _DISABLED_AT.clear()
        _TURN_STATE.clear()
        _REPLAY.clear()
        _CAP_KEY = key
    elif chat != _ACTIVE_CHAT:
        _TURN_STATE.clear()
    _ACTIVE_CHAT = chat


def _state_key(items: list) -> tuple:
    return (str(_ACTIVE_CHAT or ""), _turn_index(items))


def _error_body(raw: str) -> dict:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    err = payload.get("error")
    return err if isinstance(err, dict) else {}


def _exact_param(message: str) -> str | None:
    for name in sorted(_PARAM_FEATURES, key=len, reverse=True):
        if re.search(r"(?<![A-Za-z0-9_.])" + re.escape(name) + r"(?![A-Za-z0-9_.])", message):
            return _PARAM_FEATURES[name]
    return None


def _feature_for(raw: str) -> str | None:
    err = _error_body(raw)
    param = str(err.get("param") or "").strip()
    if param in _PARAM_FEATURES:
        return _PARAM_FEATURES[param]
    code = str(err.get("code") or "").strip()
    message = str(err.get("message") or "")
    if code in _PARAM_CODES:
        found = _exact_param(message)
        if found:
            return found
    low = message.lower()
    if "not found" in low and ("item" in low or "store" in low):
        return "replay_ids"
    return None


def _feature_off(name: str) -> bool:
    """Просроченный флаг снимается и пробуется один раз. Новый 400 ставит его снова."""
    if name not in _DISABLED:
        return False
    at = float(_DISABLED_AT.get(name) or 0.0)
    if time.monotonic() - at > CAPABILITY_TTL:
        _DISABLED.discard(name)
        return False
    return True


def _disable_feature(name: str) -> None:
    global _CAP_NOTICE
    if name not in _DISABLED:
        _CAP_NOTICE = True
    _DISABLED.add(name)
    _DISABLED_AT[name] = time.monotonic()


def _take_capability_notice() -> bool:
    global _CAP_NOTICE
    if not _CAP_NOTICE:
        return False
    _CAP_NOTICE = False
    return True


def _http_failure(raw: str, http: int, code: str) -> ChatError:
    return ChatError(_failure_text(raw, http), code, http, raw)


def _request_payload(model: str, items: list) -> dict:
    body = {
        "model": model,
        "instructions": INSTRUCTIONS,
        "input": items,
        "tools": TOOLS,
        "store": False,
        "stream": True,
    }
    reasoning = {}
    if not _feature_off("reasoning_effort"):
        reasoning["effort"] = "high"
    if not _feature_off("reasoning_summary"):
        reasoning["summary"] = "auto"
    if reasoning:
        body["reasoning"] = reasoning
    if not _feature_off("include"):
        body["include"] = ["reasoning.encrypted_content"]
    if not _feature_off("prompt_cache_key"):
        body["prompt_cache_key"] = _cache_key()
    return body


def _request_headers(token: str, items: list) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {token}",
        "User-Agent": "DWGREADER/1.0",
    }
    if not _feature_off("prompt_cache_key"):
        headers["session_id"] = _session_id()
    if not _feature_off("turn_state"):
        state = _TURN_STATE.get(_state_key(items), "")
        if state:
            headers["x-codex-turn-state"] = state
    return headers


def _strip_replay_ids(items: list) -> None:
    for item in items:
        if isinstance(item, dict):
            item.pop("id", None)


def _response_socket(response):
    raw = getattr(getattr(response, "fp", None), "raw", None)
    return getattr(raw, "_sock", None)


def _cut_response(response) -> None:
    """Закрывает сокет ответа. Если сокет не виден, закрывает сам ответ."""
    sock = _response_socket(response)
    try:
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
        else:
            response.close()
    except OSError:
        try:
            response.close()
        except OSError:
            pass


def _arm_body_timeout(response) -> None:
    """Короткий таймаут чтения: на Windows закрытие сокета не прерывает уже начатый recv."""
    sock = _response_socket(response)
    if sock is None:
        return
    try:
        sock.settimeout(min(_BODY_POLL, float(READ_TIMEOUT)))
    except OSError:
        pass


def _stream_lines(response, deadline: float):
    """Строки тела. Тишина до дедлайна не обрывает ответ, отмена обрывает."""
    if not hasattr(response, "readline"):
        yield from response
        return
    while True:
        if _CANCEL.is_set():
            raise ChatError("Отменено", "cancelled")
        if time.monotonic() >= deadline:
            raise ChatError("Поток ответа длился слишком долго")
        try:
            line = response.readline()
        except TimeoutError:
            continue
        except OSError as error:
            if _CANCEL.is_set():
                raise ChatError("Отменено", "cancelled") from error
            raise
        if not line:
            return
        yield line


class _Watchdog:
    """Закрывает сокет по отмене и по дедлайну потока."""

    def __init__(self, response, deadline: float) -> None:
        self.response = response
        self.deadline = deadline
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.2):
            if not _CANCEL.is_set() and time.monotonic() < self.deadline:
                continue
            _cut_response(self.response)
            return

    def stop(self) -> None:
        self._stop.set()


def _retry_delay(attempt: int, headers=None, remaining: float | None = None) -> float:
    delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
    retry_after = ""
    if headers is not None:
        try:
            retry_after = str(headers.get("Retry-After") or "")
        except Exception:
            retry_after = ""
    if retry_after.replace(".", "", 1).isdigit():
        delay = min(max(delay, float(retry_after)), 30.0)
    else:
        delay = min(delay, 30.0)
    if remaining is not None:
        delay = min(delay, max(0.0, remaining))
    return delay


def _retry_wait(attempt: int, headers=None, remaining: float | None = None) -> bool:
    """False, если пользователь остановил ответ во время паузы."""
    delay = _retry_delay(attempt, headers, remaining)
    if delay <= 0:
        return not _CANCEL.is_set()
    return not _CANCEL.wait(delay)


def _pause_retry(attempt: int, headers, waited: float, limit_message: str) -> float:
    """Пауза перед повтором. Отмена и дедлайн 90 с прерывают ожидание."""
    remaining = RETRY_DEADLINE - waited
    if remaining <= 0:
        raise ChatError(limit_message)
    delay = _retry_delay(attempt, headers, remaining)
    if delay <= 0:
        raise ChatError(limit_message)
    if not _retry_wait(attempt, headers, remaining):
        raise ChatError("Отменено", "cancelled")
    return waited + delay


def _post(token: str, model: str, items: list, on_text=None, on_tool=None, on_summary=None) -> dict:
    token_now = token
    refreshed = False
    refused: set[str] = set()
    attempt = 0
    waited = 0.0
    while True:
        if _CANCEL.is_set():
            raise ChatError("Отменено", "cancelled")
        if _feature_off("replay_ids") or _feature_off("replay"):
            _strip_replay_ids(items)
        payload = _request_payload(model, items)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            RESPONSES_URL,
            data=body,
            headers=_request_headers(token_now, items),
            method="POST",
        )
        try:
            response = _urlopen(request, HEADER_TIMEOUT)
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            code = _error_code(raw)
            if error.code == 401 and not refreshed:
                refreshed = True
                fresh = ""
                try:
                    fresh = chatgpt_auth.force_refresh()
                except Exception:
                    fresh = ""
                if fresh:
                    token_now = fresh
                    continue
            feature = _feature_for(raw) if error.code in {400, 422} else None
            if feature == "replay_ids" and "replay_ids" in _DISABLED:
                feature = "replay"
            if feature == "tool_images":
                raise _http_failure(raw, error.code, code)
            if feature and feature not in refused:
                refused.add(feature)
                _disable_feature(feature)
                if feature == "turn_state":
                    _TURN_STATE.clear()
                continue
            retry_http = error.code in {429, 500, 502, 503, 504} and code not in _NO_RETRY_CODES
            if not retry_http or attempt >= len(RETRY_DELAYS):
                raise _http_failure(raw, error.code, code)
            waited = _pause_retry(attempt, error.headers, waited, "ChatGPT не ответил после нескольких попыток")
            attempt += 1
            continue
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            if _CANCEL.is_set():
                raise ChatError("Отменено", "cancelled") from error
            if attempt >= len(RETRY_DELAYS):
                raise ChatError(f"Нет соединения с ChatGPT: {error}") from error
            waited = _pause_retry(attempt, None, waited, "ChatGPT не ответил после нескольких попыток")
            attempt += 1
            continue
        try:
            state = str(response.headers.get("x-codex-turn-state") or "")
        except Exception:
            state = ""
        if state and not _feature_off("turn_state"):
            _TURN_STATE[_state_key(items)] = state
        _arm_body_timeout(response)
        deadline = time.monotonic() + min(STREAM_DEADLINE, float(READ_TIMEOUT))
        watchdog = _Watchdog(response, deadline)
        try:
            with response:
                try:
                    # Частичный failed/incomplete/truncated не повторяем: повтор затёр бы уже показанный текст.
                    return _completed_response(
                        _stream_lines(response, deadline),
                        on_text=on_text,
                        on_tool=on_tool,
                        on_summary=on_summary,
                    )
                except ChatError as error:
                    if _CANCEL.is_set() or error.code == "cancelled":
                        raise ChatError("Отменено", "cancelled") from error
                    retry_stream = error.code in _RETRY_IN_STREAM or "оборвался" in str(error)
                    if not retry_stream or attempt >= len(RETRY_DELAYS):
                        raise
                    waited = _pause_retry(attempt, None, waited, "ChatGPT не ответил после нескольких попыток")
                    attempt += 1
        finally:
            watchdog.stop()


def _message_text(output: list) -> str:
    parts: list[str] = []
    for item in output:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for block in item.get("content") or []:
            if isinstance(block, dict) and block.get("type") in {"output_text", "text"}:
                parts.append(str(block.get("text") or ""))
    return "\n".join(part for part in parts if part).strip()


def _render_tool_value(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict) and set(result) == {"result"}:
        return str(result.get("result") or "")
    return json.dumps(result, ensure_ascii=False)


def _as_text(result, limit: int = TOOL_TEXT_LIMIT) -> str:
    structured = isinstance(result, (dict, list)) and not (
        isinstance(result, dict) and set(result) == {"result"}
    )
    text = _render_tool_value(result)
    if len(text) <= limit:
        return text
    if structured:
        return json.dumps({
            "truncated": True,
            "length": len(text),
            "preview": text[:7800],
        }, ensure_ascii=False)
    hidden = len(text) - limit
    return text[: max(0, limit - 40)] + f"… [обрезано {hidden} символов]"


def set_outgoing_images(paths: list[str] | None) -> None:
    """Пути к фото текущего сообщения. В журнал сцены base64 не пишется."""
    global _OUTGOING
    _OUTGOING = [str(path) for path in (paths or []) if path]


def _take_outgoing() -> list[str]:
    global _OUTGOING
    paths = list(_OUTGOING)
    _OUTGOING = []
    return paths


_PHOTO_MISSING = "Не удалось приложить фото: файл не найден."


def _data_url(path: str) -> str:
    """Читает уже готовый файл. bpy здесь нет: функцию вызывает поток ответа.

    Старые журналы с фото больше 3,5 МБ уходят как есть, без сжатия. Если сервер
    отвергнет картинку, повтор делает _ask. Это осознанное ограничение.
    """
    file = Path(path)
    if not file.is_file():
        return ""
    mime = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(file.suffix.lower())
    if mime is None:
        return ""
    blob = file.read_bytes()
    return f"data:{mime};base64,{base64.b64encode(blob).decode('ascii')}"


def _image_list(images) -> list:
    if not images:
        return []
    if isinstance(images, str):
        return [images]
    return list(images)


def _attached_urls(images) -> tuple[str, list[str]]:
    """Подпись и ссылки. Пропавший файл упоминается один раз на сообщение."""
    missing = False
    urls: list[str] = []
    for path in _image_list(images):
        raw = str(path or "")
        if not raw:
            continue
        if not Path(raw).is_file():
            missing = True
            continue
        url = _data_url(raw)
        if url:
            urls.append(url)
    return (_PHOTO_MISSING if missing else ""), urls


def user_parts(text: str, images: list | None = None) -> list:
    """Текст и фото пользователя для Responses. Картинка уходит только в запрос."""
    note, urls = _attached_urls(images)
    caption = (text or "").strip()
    if not caption and urls:
        caption = "Смотри приложенное фото."
    if note:
        caption = f"{caption}\n{note}".strip()
    parts: list[dict] = [{"type": "input_text", "text": caption}]
    for url in urls:
        parts.append({"type": "input_image", "image_url": url})
    return parts


def _call_args(raw) -> dict:
    """Старая обёртка. Боевой путь разбирает аргументы через parse_tool_args."""
    parsed, _error = parse_tool_args("", raw)
    return parsed


def parse_tool_args(name: str, raw) -> tuple[dict, str]:
    """({}, "") если всё хорошо; ({}, "код ошибки: текст") если нельзя исполнять."""
    if raw is None or raw == "":
        parsed: object = {}
    elif isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}, "arguments_incomplete: аргументы инструмента оборваны"
    elif isinstance(raw, dict):
        parsed = dict(raw)
    else:
        return {}, "arguments_not_object: аргументы должны быть объектом"
    if not isinstance(parsed, dict):
        return {}, "arguments_not_object: аргументы должны быть объектом"
    spec = _BY_NAME.get(name)
    required = list(spec["required"]) if spec else []
    for field in required:
        if field not in parsed or parsed[field] is None:
            return {}, f"missing_{field}: не хватает поля {field}"
    if name == "execute_blender_code":
        code = parsed.get("code")
        if not isinstance(code, str) or not code.strip():
            return {}, "empty_code: пустой код"
    for field in required:
        value = parsed.get(field)
        if isinstance(value, str) and not value.strip():
            return {}, f"missing_{field}: не хватает поля {field}"
    if name == "look":
        parsed["max_size"] = _look_size(parsed.get("max_size"))
    return parsed, ""


def _look_size(raw) -> int:
    if raw is None or raw == "":
        return 1024
    try:
        size = int(raw)
    except (TypeError, ValueError):
        return 1024
    return max(256, min(4096, size))


def _note_argument_failure(name: str, raw, call_id, detail: str, recorded: list) -> None:
    recorded.append({
        "role": "tool",
        "text": name,
        "name": name,
        "call_id": call_id,
        "arguments": raw if isinstance(raw, str) else json.dumps(raw or {}, ensure_ascii=False),
        "output": f"invalid_arguments: {detail}",
    })


def _stop_failed_tools(failures: int, same: dict, kind: str, recorded: list) -> None:
    if failures > MAX_TOOL_FAILURES or same.get(kind, 0) > MAX_SAME_FAILURE:
        recorded.append({
            "role": "assistant",
            "text": "Инструмент несколько раз завершился ошибкой. Ход остановлен.",
            "call_ids": [],
            "seq": _reply_seq(),
        })
        raise ChatError("Инструмент несколько раз завершился ошибкой. Ход остановлен.")


def _count_argument_failure(detail: str, failures: int, same: dict) -> tuple[int, str]:
    kind = detail.split(":", 1)[0]
    failures += 1
    same[kind] = same.get(kind, 0) + 1
    return failures, kind


def _socket_params(spec: dict, args: dict) -> dict:
    params = {}
    allowed = spec["properties"]
    for key, value in args.items():
        if key not in allowed or value is None or value == "":
            continue
        params[spec["rename"].get(key, key)] = value
    if spec["socket"] == "export_scene" and not params.get("filepath"):
        folder = Path(tempfile.gettempdir()) / "dwgreader_chat"
        folder.mkdir(exist_ok=True)
        ext = str(params.get("format") or "glb")
        params["filepath"] = str(folder / f"export_{int(time.time() * 1000)}.{ext}")
    return params


def _present(result) -> tuple[str, str | None]:
    if isinstance(result, dict) and result.get("image_data"):
        shown = {key: value for key, value in result.items() if key != "image_data"}
        try:
            data = base64.b64decode(str(result["image_data"]))
        except Exception:
            data = b""
        if data:
            folder = Path(tempfile.gettempdir()) / "dwgreader_chat"
            folder.mkdir(exist_ok=True)
            suffix = "png" if str(result.get("format") or "").lower() == "png" else "jpg"
            path = folder / f"preview_{int(time.time() * 1000)}.{suffix}"
            path.write_bytes(data)
            shown["preview"] = "изображение приложено"
            return _as_text(shown), str(path)
        return _as_text(shown), None
    return _as_text(result), None


def scene_key(scene) -> str:
    """Ключ сцены переживает переименование и позволяет заметить удаление."""
    if scene is None:
        return ""
    try:
        current = str(scene.get(_SCENE_KEY) or "")
    except Exception:
        current = str(getattr(scene, _SCENE_KEY, "") or "")
    if current:
        return current
    current = uuid.uuid4().hex
    try:
        scene[_SCENE_KEY] = current
    except Exception:
        try:
            setattr(scene, _SCENE_KEY, current)
        except Exception:
            pass
    return current


def _stored_scene_key(scene) -> str:
    try:
        return str(scene.get(_SCENE_KEY) or "")
    except Exception:
        return str(getattr(scene, _SCENE_KEY, "") or "")


def find_scene(key: str, uid: int = 0):
    if not key:
        return None
    try:
        scenes = list(bpy.data.scenes)
    except Exception:
        return None
    for scene in scenes:
        try:
            if _stored_scene_key(scene) != key:
                continue
            if uid and int(getattr(scene, "session_uid", 0) or 0) != int(uid):
                continue
            return scene
        except ReferenceError:
            continue
    return None


def job_busy() -> bool:
    return bool(_JOB.get("active"))


def begin_job(scene) -> int:
    if _JOB.get("active"):
        return 0
    _JOB["id"] = int(_JOB.get("id") or 0) + 1
    _JOB["active"] = True
    _JOB["done"] = False
    _JOB["error"] = ""
    _JOB["text"] = ""
    _JOB["image"] = ""
    _JOB["tools"] = []
    _JOB["entries"] = []
    _JOB["scene_key"] = scene_key(scene)
    _JOB["scene_uid"] = int(getattr(scene, "session_uid", 0) or 0)
    _JOB["file_gen"] = int(_FILE_GEN["value"])
    _JOB["chat_id"] = str(getattr(scene, "dwgreader_chat_id", "") or "")
    _JOB["filepath"] = str(getattr(getattr(bpy, "data", None), "filepath", "") or "")
    now = time.monotonic()
    _JOB["started_at"] = now
    _JOB["beat"] = now
    _OBSERVED["scene_key"] = _JOB["scene_key"]
    _OBSERVED["filepath"] = _JOB["filepath"]
    _OBSERVED["stamp"] = None
    _OBSERVED["deep"] = {}
    _OBSERVED["partial"] = ""
    _OBSERVED["at"] = 0.0
    _OBSERVED["draw"] = ""
    return int(_JOB["id"])


def store_job(job_id: int, **fields) -> None:
    if _JOB.get("id") != job_id or not _JOB.get("active"):
        return
    _JOB.update(fields)
    _JOB["done"] = True


def release_job(job_id: int) -> None:
    if _JOB.get("id") != job_id:
        return
    _JOB["active"] = False
    _JOB["done"] = False


def _job_scene_current() -> bool:
    """Ранний отказ в worker без чтения bpy. Save As путь не меняет, другой файл растит _FILE_GEN."""
    expected = str(_JOB.get("scene_key") or "")
    if not expected or not _JOB.get("active"):
        return True
    if int(_FILE_GEN["value"]) != int(_JOB.get("file_gen") or 0):
        return False
    observed = str(_OBSERVED.get("scene_key") or "")
    if not observed:
        return True
    return observed == expected


def _observe_scene() -> None:
    context = getattr(bpy, "context", None)
    scene = getattr(context, "scene", None) if context is not None else None
    _OBSERVED["filepath"] = str(getattr(getattr(bpy, "data", None), "filepath", "") or "")
    _OBSERVED["scene_key"] = scene_key(scene) if scene is not None else ""
    if scene is None or _TOOL_ACTIVE or not _JOB.get("active"):
        return
    now = time.monotonic()
    if now - float(_OBSERVED.get("at") or 0.0) < OBSERVE_SECONDS:
        return
    _OBSERVED["at"] = now
    current = _scene_map(scene)
    if _OBSERVED.get("resync"):
        _OBSERVED["stamp"] = current
        _OBSERVED["resync"] = False
        return
    previous = _OBSERVED.get("stamp")
    _OBSERVED["stamp"] = current
    changed = _changed_uids(previous if isinstance(previous, dict) else None, current)
    if changed:
        scene_changes.mark_user_conflict(changed)


def _scene_objects(scene) -> list:
    try:
        return list(getattr(scene, "objects", []) or [])
    except Exception:
        return []


def _rounded_matrix(obj) -> tuple:
    matrix = getattr(obj, "matrix_world", None)
    if matrix is None:
        return ()
    flat = []
    try:
        for row in matrix:
            for value in row:
                flat.append(scene_changes._round_value(value))
    except Exception:
        return ()
    return tuple(flat)


def _slot_names(obj) -> tuple:
    names = []
    for slot in list(getattr(obj, "material_slots", []) or []):
        material = getattr(slot, "material", None)
        names.append("" if material is None else str(getattr(material, "name", "") or ""))
    return tuple(names)


def _modifier_flags(obj) -> tuple:
    found = []
    for modifier in list(getattr(obj, "modifiers", []) or []):
        found.append((
            str(getattr(modifier, "name", "") or ""),
            bool(getattr(modifier, "show_viewport", True)),
            bool(getattr(modifier, "show_render", True)),
        ))
    return tuple(found)


def _mesh_counts(obj) -> tuple[int, int]:
    if str(getattr(obj, "type", "") or "") != "MESH":
        return 0, 0
    mesh = getattr(obj, "data", None)
    if mesh is None:
        return 0, 0
    try:
        verts = len(mesh.vertices)
    except Exception:
        verts = 0
    try:
        polygons = len(mesh.polygons)
    except Exception:
        polygons = 0
    return int(verts), int(polygons)


def _cheap_stamp(obj) -> tuple:
    verts, polygons = _mesh_counts(obj)
    return (
        str(getattr(obj, "name", "") or ""),
        str(getattr(obj, "type", "") or ""),
        _rounded_matrix(obj),
        bool(getattr(obj, "hide_viewport", False)),
        bool(getattr(obj, "hide_render", False)),
        scene_changes._collection_name(obj),
        verts,
        polygons,
        _slot_names(obj),
        _modifier_flags(obj),
    )


def _scene_map(scene) -> dict[int, tuple]:
    """Дешёвый тик: движение, имя, видимость, материал, модификатор, число вершин. Не сдвиг вершины."""
    found: dict[int, tuple] = {}
    for obj in _scene_objects(scene):
        try:
            found[int(scene_changes._uid(obj))] = _cheap_stamp(obj)
        except Exception:
            continue
    return found


def _changed_uids(previous: dict | None, current: dict) -> list[int]:
    if not previous:
        return []
    changed = [uid for uid, item in previous.items() if current.get(uid) != item]
    changed.extend(uid for uid in current if uid not in previous)
    return changed


def _note_partial() -> None:
    _OBSERVED["partial"] = _PARTIAL_WATCH
    scene_changes._PENDING["partial"] = _PARTIAL_WATCH


def _deep_signature(obj) -> tuple | None:
    stamp = scene_changes._mesh_stamp(obj)
    if not isinstance(stamp, dict):
        return None
    return (stamp.get("verts"), stamp.get("hash"), stamp.get("topo"))


def _deep_map(scene, skip: set[int] | None = None) -> dict[int, tuple] | None:
    """None — сцена слишком большая, глубокий обход не делается."""
    objects = _scene_objects(scene)
    if len(objects) > DEEP_OBJECTS:
        _note_partial()
        return None
    skipped = set(skip or ())
    found: dict[int, tuple] = {}
    limited = False
    for obj in objects:
        try:
            uid = int(scene_changes._uid(obj))
        except Exception:
            continue
        if uid in skipped:
            continue
        verts, _polygons = _mesh_counts(obj)
        if verts > DEEP_VERTS:
            limited = True
            continue
        if str(getattr(obj, "type", "") or "") != "MESH":
            continue
        signature = _deep_signature(obj)
        if signature is not None:
            found[uid] = signature
    if limited:
        _note_partial()
    return found


def _user_mesh_edits(previous: dict, current: dict | None, skip: set[int]) -> list[int]:
    if not isinstance(current, dict):
        return []
    found = []
    for uid, signature in previous.items():
        if uid in skip:
            continue
        now = current.get(uid)
        if now is not None and now != signature:
            found.append(uid)
    return found


def _note_tool_start(job_id: int) -> None:
    """Главный поток перед командой: ручные правки и глубокий отпечаток до её изменений."""
    if int(_JOB.get("id") or 0) != int(job_id) or not _JOB.get("active"):
        return
    scene = getattr(getattr(bpy, "context", None), "scene", None)
    if scene is None:
        return
    current = _scene_map(scene)
    previous = _OBSERVED.get("stamp")
    changed = _changed_uids(previous if isinstance(previous, dict) else None, current)
    deep = _deep_map(scene)
    if isinstance(deep, dict):
        changed.extend(_user_mesh_edits(_OBSERVED.get("deep") or {}, deep, set(changed)))
        _OBSERVED["deep"] = deep
    else:
        _OBSERVED["deep"] = {}
    if changed:
        scene_changes.mark_user_conflict(changed)
    _OBSERVED["stamp"] = current


def _note_tool_done(job_id: int) -> None:
    """Baseline после своей команды. Глубоко смотрим только объекты, которые команда не меняла."""
    if int(_JOB.get("id") or 0) != int(job_id):
        return
    scene = getattr(getattr(bpy, "context", None), "scene", None)
    if scene is None:
        return
    current = _scene_map(scene)
    previous = _OBSERVED.get("stamp")
    command_changed = set(_changed_uids(previous if isinstance(previous, dict) else None, current))
    deep = _deep_map(scene, command_changed)
    if isinstance(deep, dict):
        edited = _user_mesh_edits(_OBSERVED.get("deep") or {}, deep, command_changed)
        if edited:
            scene_changes.mark_user_conflict(edited)
        _OBSERVED["deep"] = deep
    else:
        _OBSERVED["deep"] = {}
    _OBSERVED["stamp"] = current
    _OBSERVED["scene_key"] = scene_key(scene)
    _OBSERVED["filepath"] = str(getattr(getattr(bpy, "data", None), "filepath", "") or "")
    _OBSERVED["sync_seq"] = int(_OBSERVED.get("sync_seq") or 0) + 1
    _OBSERVED["resync"] = False


def _tool_guard() -> dict:
    return {
        "scene_key": str(_JOB.get("scene_key") or ""),
        "scene_uid": int(_JOB.get("scene_uid") or 0),
        "job_id": int(_JOB.get("id") or 0),
        "gen": int(_JOB.get("file_gen") or 0),
        "issued_at": time.time(),
        "command_id": uuid.uuid4().hex,
    }


def _beat() -> None:
    _JOB["beat"] = time.monotonic()


def _job_stalled() -> bool:
    if not _JOB.get("active") or _JOB.get("done"):
        return False
    try:
        beat = float(_JOB.get("beat") or 0.0)
    except (TypeError, ValueError):
        beat = 0.0
    # Исполняемый Python в Blender не прерывается. Пока команда идёт, порог длиннее,
    # чтобы не снять живой ход; поздний результат после abandon_job уже не записывается.
    limit = JOB_STALL_SECONDS + (300.0 if _TOOL_ACTIVE else 0.0)
    return time.monotonic() - beat > limit


def _abandon_job(scene) -> None:
    """Снимает зависший ход. Уже исполняемый код в Blender этим не останавливается."""
    _JOB["id"] = int(_JOB.get("id") or 0) + 1
    _JOB["active"] = False
    _JOB["done"] = False
    if scene is None:
        return
    try:
        scene.dwgreader_chat_busy = False
        scene.dwgreader_status = _STALL_TEXT
        items = load_log(scene)
        items.append({"role": "assistant", "text": _STALL_TEXT})
        save_log(scene, items)
    except ReferenceError:
        pass


def command_allowed(job_id, issued_at) -> bool:
    """Команду ещё можно выполнять: тот же ход, он не отменён и не старше 120 с."""
    try:
        age = time.time() - float(issued_at)
    except (TypeError, ValueError):
        return False
    return (
        int(_JOB.get("id") or 0) == int(job_id or 0)
        and bool(_JOB.get("active"))
        and not _CANCEL.is_set()
        and age < COMMAND_MAX_AGE
    )


def _mcp(command: str, params: dict | None = None):
    if _CANCEL.is_set():
        raise ChatError("Отменено", "cancelled")
    try:
        return send_command(command, params, cancel=_CANCEL)
    except BridgeError as error:
        if _CANCEL.is_set() or str(error) == "Отменено":
            raise ChatError("Отменено", "cancelled") from error
        raise


def _run_tool(name: str, args: dict) -> tuple[str, str | None]:
    global _TOOL_ACTIVE
    job_id = int(getattr(_TLS, "job_id", 0) or 0)
    if job_id and (int(_JOB.get("id") or 0) != job_id or not _JOB.get("active")):
        raise ChatError("Задание чата устарело. Команды остановлены.")
    if not _job_scene_current():
        raise ChatError("Сцена изменилась. Команды остановлены, чтобы не менять другую сцену.")
    guard = _tool_guard()
    sync_seq = int(_OBSERVED.get("sync_seq") or 0)
    _beat()
    _TOOL_ACTIVE = True
    try:
        return _dispatch_tool(name, args, guard)
    finally:
        _TOOL_ACTIVE = False
        _beat()
        if int(_OBSERVED.get("sync_seq") or 0) == sync_seq:
            _OBSERVED["resync"] = True


def _dispatch_tool(name: str, args: dict, guard: dict | None = None) -> tuple[str, str | None]:
    def guarded(params: dict | None = None) -> dict:
        payload = dict(params or {})
        if guard:
            payload["_dwg_guard"] = dict(guard)
        return payload

    spec = _BY_NAME.get(name)
    if spec is None:
        return f"Неизвестный инструмент {name}", None
    try:
        if name == "get_scene_info":
            summary_raw = _mcp("get_scene_info", guarded())
            if isinstance(summary_raw, dict) and summary_raw.get("error"):
                return str(summary_raw.get("message") or summary_raw["error"]), None
            summary = _render_tool_value(summary_raw)
            if isinstance(summary_raw, dict) and summary_raw.get("truncated"):
                total = int(summary_raw.get("object_count") or 0)
                shown = int(summary_raw.get("shown") or 10)
                summary = f"Показаны первые {shown} из {total}\n{summary}"
            try:
                picked = _render_tool_value(_mcp("execute_code", guarded({"code": _SELECTION_CODE})))
            except BridgeError as error:
                if _CANCEL.is_set() or str(error) == "Отменено":
                    raise ChatError("Отменено", "cancelled") from error
                picked = f"Выделение не прочитано: {error}"
            return _as_text(f"{summary}\n{picked}"), None
        if name == "look":
            folder = Path(tempfile.gettempdir()) / "dwgreader_chat"
            folder.mkdir(exist_ok=True)
            path = folder / f"viewport_{int(time.time() * 1000)}.png"
            size = max(512, min(2048, int(args.get("max_size") or 1024)))
            result = _mcp("get_viewport_screenshot", guarded({"max_size": size, "filepath": str(path), "format": "png"}))
            if isinstance(result, dict) and result.get("error"):
                return f"Снимок не получен: {result.get('message') or result['error']}", None
            note = str(result.get("message") or "") if isinstance(result, dict) else ""
            if not path.is_file() or path.stat().st_size < 100:
                return "Снимок не записан: " + (note or "MCP не вернул файл"), None
            if path.stat().st_size >= 3_500_000:
                return "Снимок не приложен: файл больше 3,5 МБ", None
            return "Снимок вьюпорта снят.", str(path)
        return _present(_mcp(spec["socket"], guarded(_socket_params(spec, args))))
    except BridgeError as error:
        message = str(error)
        if "не запущен" in message or "закрыто" in message:
            raise ChatError(message) from error
        return f"Ошибка MCP: {message}", None


_ORPHAN_TOOL_LOGGED = False


def _log_orphan_tool() -> None:
    global _ORPHAN_TOOL_LOGGED
    if _ORPHAN_TOOL_LOGGED:
        return
    _ORPHAN_TOOL_LOGGED = True
    print("Журнал начался со строки инструмента без ответа ассистента")


def _reply_seq() -> str:
    return uuid.uuid4().hex


def _append_tool_exchange(converted: list, tools: list, *, calls: bool = True) -> None:
    if calls:
        for tool in tools:
            if not tool.get("call_id"):
                continue
            converted.append(_call_item({
                "call_id": tool.get("call_id"),
                "name": tool.get("name") or tool.get("text"),
                "arguments": tool.get("arguments") or "{}",
            }))
    for tool in tools:
        if not tool.get("call_id"):
            continue
        output_text = str(tool.get("output") if tool.get("output") is not None else tool.get("text") or "")
        image = "" if _feature_off("tool_images") else str(tool.get("image") or "")
        converted.append({
            "type": "function_call_output",
            "call_id": tool.get("call_id"),
            "output": _tool_output(output_text, image),
        })


def _history_items(items: list) -> list:
    """Журнал сцены становится input Responses. Строка инструмента не превращается в реплику пользователя."""
    converted = []
    index = 0
    if items and isinstance(items[0], dict) and items[0].get("role") == "tool":
        tools = []
        while index < len(items) and isinstance(items[index], dict) and items[index].get("role") == "tool":
            tools.append(items[index])
            index += 1
        if tools:
            _log_orphan_tool()
            converted.append({
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "(предыдущий шаг)"}],
            })
            _append_tool_exchange(converted, tools)
    while index < len(items):
        item = items[index]
        role = item.get("role")
        if role in {"tool", "changes"}:
            index += 1
            continue
        if role != "assistant":
            pictures = item.get("images") or []
            if isinstance(pictures, str):
                pictures = [pictures]
            converted.append({"role": "user", "content": user_parts(str(item.get("text") or ""), pictures)})
            index += 1
            continue
        tools = []
        follower = index + 1
        while follower < len(items) and items[follower].get("role") == "tool":
            tools.append(items[follower])
            follower += 1
        text = str(item.get("text") or "")
        call_ids = [str(value) for value in item.get("call_ids") or []]
        cached = None if _feature_off("replay") else _REPLAY.get(text, call_ids, str(item.get("seq") or ""))
        if cached:
            for part in cached:
                replayed = _replay_item(part) if isinstance(part, dict) else None
                if replayed is None:
                    continue
                if _feature_off("replay_ids") or _feature_off("replay"):
                    replayed.pop("id", None)
                converted.append(replayed)
            _append_tool_exchange(converted, tools, calls=False)
        else:
            if text:
                converted.append({
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                })
            _append_tool_exchange(converted, tools)
        index = follower
    return converted


def _call_item(call: dict) -> dict:
    item = {
        "type": "function_call",
        "call_id": call.get("call_id"),
        "name": call.get("name"),
        "arguments": call.get("arguments") or "{}",
    }
    if call.get("id"):
        item["id"] = call["id"]
    if call.get("namespace"):
        item["namespace"] = call["namespace"]
    return item


def _replay_item(item: dict) -> dict | None:
    """Следующий запрос того же хода получает исходный output, а не сжатую строку ассистента."""
    kind = item.get("type")
    if kind == "function_call":
        return _call_item(item)
    if kind == "reasoning":
        kept = {key: item[key] for key in ("type", "id", "encrypted_content", "summary", "content") if key in item}
        return kept or None
    if kind == "message":
        return {
            "type": "message",
            "role": item.get("role") or "assistant",
            "content": item.get("content") or [],
        }
    return None


MAX_TOOL_IMAGE_BYTES = 4_000_000


def _tool_output(text: str, image_path: str) -> str | list:
    if not image_path:
        return text
    if not Path(image_path).is_file():
        return f"{text}\n{_PHOTO_MISSING}".strip() if text else _PHOTO_MISSING
    if Path(image_path).stat().st_size > MAX_TOOL_IMAGE_BYTES:
        return "[снимок не приложен: слишком большой файл]"
    encoded = base64.b64encode(Path(image_path).read_bytes()).decode("ascii")
    return [
        {"type": "input_text", "text": text or "Снимок вьюпорта."},
        {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}"},
    ]


def _items_have_images(items: list) -> bool:
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("output", "content"):
            parts = item.get(key)
            if not isinstance(parts, list):
                continue
            if any(isinstance(part, dict) and part.get("type") == "input_image" for part in parts):
                return True
    return False


def _image_refusal(error: ChatError) -> bool:
    """Картинку отсоединяем только по точному отказу маршрута, не по слову image в тексте."""
    if int(getattr(error, "http", 0) or 0) not in {400, 422}:
        return False
    err = _error_body(str(getattr(error, "raw", "") or ""))
    blob = str(err.get("param") or "") + "\n" + str(err.get("message") or "")
    return "function_call_output" in blob or "input_image" in blob


def _detach_tool_images(items: list) -> bool:
    """Если маршрут не принял картинку в результате инструмента, она уходит следующим сообщением пользователя."""
    moved = False
    extra = []
    for item in items:
        if item.get("type") != "function_call_output" or not isinstance(item.get("output"), list):
            continue
        images = [part for part in item["output"] if isinstance(part, dict) and part.get("type") == "input_image"]
        if not images:
            continue
        texts = [
            str(part.get("text") or "")
            for part in item["output"]
            if isinstance(part, dict) and part.get("type") == "input_text"
        ]
        item["output"] = "\n".join(part for part in texts if part) or "Снимок вьюпорта."
        for image in images:
            extra.append({"role": "user", "content": [{"type": "input_text", "text": "Снимок вьюпорта."}, image]})
        moved = True
    items.extend(extra)
    return moved


def _tool_name(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _remember_step(name: str) -> None:
    _LIVE["tool"] = name
    if name and name not in _LIVE["tools"]:
        _LIVE["tools"].append(name)


def _ask(token: str, model: str, items: list, on_text, on_tool, on_summary) -> dict:
    try:
        return _post(token, model, items, on_text=on_text, on_tool=on_tool, on_summary=on_summary)
    except ChatError as error:
        if _image_refusal(error) and _items_have_images(items) and _detach_tool_images(items):
            _disable_feature("tool_images")
            return _post(token, model, items, on_text=on_text, on_tool=on_tool, on_summary=on_summary)
        raise


def _ssl_context() -> ssl.SSLContext:
    """TLS 1.2: OpenSSL 3.5 в Blender 5.2 на TLS 1.3 рвёт ответ роутера."""
    context = ssl.create_default_context()
    try:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    return context


def _urlopen(request: urllib.request.Request, timeout: float):
    url = str(request.full_url)
    if url.startswith("https://"):
        return urllib.request.urlopen(request, timeout=timeout, context=_ssl_context())
    return urllib.request.urlopen(request, timeout=timeout)


def _completion_user_content(text: str, images: list | None):
    note, urls = _attached_urls(images)
    caption = (text or "").strip()
    if not caption and urls:
        caption = "Смотри приложенное фото."
    if note:
        caption = f"{caption}\n{note}".strip()
    parts: list[dict] = [{"type": "text", "text": caption}]
    for url in urls:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    if len(parts) == 1:
        return caption
    return parts


def _completion_messages(history: list, user_text: str, user_images: list | None) -> list:
    """Журнал сцены → messages chat/completions. Карточки изменений не уходят."""
    messages: list[dict] = [{"role": "system", "content": INSTRUCTIONS}]
    index = 0
    while index < len(history):
        item = history[index]
        role = item.get("role")
        if role in {"tool", "changes"}:
            index += 1
            continue
        if role != "assistant":
            messages.append({
                "role": "user",
                "content": _completion_user_content(str(item.get("text") or ""), item.get("images")),
            })
            index += 1
            continue
        tools = []
        follower = index + 1
        while follower < len(history) and history[follower].get("role") == "tool":
            tools.append(history[follower])
            follower += 1
        text = str(item.get("text") or "")
        assistant: dict = {"role": "assistant", "content": text or None}
        calls = []
        for tool in tools:
            if not tool.get("call_id"):
                continue
            calls.append({
                "id": str(tool.get("call_id")),
                "type": "function",
                "function": {
                    "name": str(tool.get("name") or tool.get("text") or ""),
                    "arguments": str(tool.get("arguments") or "{}"),
                },
            })
        if calls:
            assistant["tool_calls"] = calls
        if assistant.get("content") or assistant.get("tool_calls"):
            messages.append(assistant)
        for tool in tools:
            if not tool.get("call_id"):
                continue
            output_text = str(tool.get("output") if tool.get("output") is not None else tool.get("text") or "")
            messages.append({
                "role": "tool",
                "tool_call_id": str(tool["call_id"]),
                "content": output_text,
            })
            shot = str(tool.get("image") or "")
            if shot:
                messages.append({
                    "role": "user",
                    "content": _completion_user_content("Снимок вьюпорта.", [shot]),
                })
        index = follower
    messages.append({
        "role": "user",
        "content": _completion_user_content(user_text, user_images),
    })
    return messages


def _completion_calls(message: dict) -> list:
    calls = message.get("tool_calls")
    if isinstance(calls, list) and calls:
        return [item for item in calls if isinstance(item, dict)]
    legacy = message.get("function_call")
    if isinstance(legacy, dict) and legacy.get("name"):
        return [{
            "id": str(message.get("id") or "call_legacy"),
            "type": "function",
            "function": legacy,
        }]
    return []


def _assistant_for_tools(message: dict, calls: list) -> dict:
    packed = {
        "role": "assistant",
        "content": message.get("content") if message.get("content") else None,
        "tool_calls": [],
    }
    for index, call in enumerate(calls):
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        packed["tool_calls"].append({
            "id": str(call.get("id") or f"call_{index}"),
            "type": "function",
            "function": {
                "name": str(fn.get("name") or call.get("name") or ""),
                "arguments": fn.get("arguments") if isinstance(fn.get("arguments"), str) else json.dumps(fn.get("arguments") or {}, ensure_ascii=False),
            },
        })
    return packed


def _post_completion(model: str, messages: list, api: dict) -> dict:
    url = str(api.get("base_url") or "").rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "tools": COMPLETION_TOOLS,
        "tool_choice": "auto",
        "stream": False,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "DWGREADER/1.0",
    }
    key = str(api.get("api_key") or "")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    timeout = float(api.get("timeout") or READ_TIMEOUT)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    attempt = 0
    waited = 0.0
    while True:
        if _CANCEL.is_set():
            raise ChatError("Отменено", "cancelled")
        try:
            response = _urlopen(request, timeout)
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", "replace")
            code = _error_code(raw)
            retry_http = error.code in {429, 500, 502, 503, 504} and code not in _NO_RETRY_CODES
            if not retry_http or attempt >= len(RETRY_DELAYS):
                raise ChatError(_failure_text(raw, error.code), code)
            waited = _pause_retry(attempt, error.headers, waited, "Модель не ответила после нескольких попыток")
            attempt += 1
            continue
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            if _CANCEL.is_set():
                raise ChatError("Отменено", "cancelled") from error
            if attempt >= len(RETRY_DELAYS):
                raise ChatError(f"Нет соединения с моделью: {error}") from error
            waited = _pause_retry(attempt, None, waited, "Модель не ответила после нескольких попыток")
            attempt += 1
            continue
        watchdog = _Watchdog(response, time.monotonic() + float(timeout))
        try:
            with response:
                raw = response.read().decode("utf-8", "replace")
        except (OSError, http.client.HTTPException) as error:
            if _CANCEL.is_set():
                raise ChatError("Отменено", "cancelled") from error
            raise ChatError(f"Нет соединения с моделью: {error}") from error
        finally:
            watchdog.stop()
        if _CANCEL.is_set():
            raise ChatError("Отменено", "cancelled")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ChatError("Модель вернула не JSON") from error
        if not isinstance(data, dict) or not data.get("choices"):
            raise ChatError("Модель вернула неожиданный ответ")
        return data


def _complete_turn_api(
    model: str,
    history: list,
    user_text: str,
    user_images: list | None,
    api: dict,
    on_text,
    on_tool,
    chat_id: str = "",
) -> tuple[str, str]:
    """Тот же цикл инструментов, через OpenAI-совместимый chat/completions."""
    global _TRANSCRIPT
    _bind_capabilities(model, api, chat_id)
    messages = _completion_messages(history, user_text, user_images)
    image = ""
    text = ""
    recorded: list = []
    failures = 0
    same_failures: dict[str, int] = {}
    try:
        for _round in range(MAX_ROUNDS):
            if _CANCEL.is_set():
                raise ChatError("Отменено", "cancelled")
            _LIVE["text"] = ""
            _LIVE["summary"] = ""
            data = _post_completion(model, messages, api)
            choice = data["choices"][0] if isinstance(data["choices"][0], dict) else {}
            message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            text = str(message.get("content") or "").strip() or text
            if text:
                _LIVE["text"] = text
                if on_text is not None:
                    on_text(text)
            calls = _completion_calls(message)
            cut = str(choice.get("finish_reason") or "") in {"length", "content_filter"}
            if cut and calls:
                recorded.append({
                    "role": "assistant",
                    "text": text or "Поток оборвался до вызова инструмента.",
                    "call_ids": [],
                    "truncated": True,
                    "seq": _reply_seq(),
                })
                raise ChatError("Ответ оборвался. Команды не выполнены.", "truncated")
            if not calls:
                entry = {"role": "assistant", "text": text, "call_ids": [], "seq": _reply_seq()}
                if image:
                    entry["image"] = image
                if cut:
                    entry["truncated"] = True
                recorded.append(entry)
                return text or "Модель ничего не ответила.", image
            packed = _assistant_for_tools(message, calls)
            messages.append(packed)
            call_ids = [str(call.get("id") or "") for call in packed["tool_calls"]]
            recorded.append({
                "role": "assistant", "text": text, "call_ids": call_ids, "seq": _reply_seq(),
            })
            for call in packed["tool_calls"]:
                name = _tool_name(str(call["function"]["name"]))
                _remember_step(name)
                if on_tool is not None:
                    on_tool(name)
                raw_args = call["function"]["arguments"]
                args, arg_error = parse_tool_args(name, raw_args)
                if arg_error:
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(
                            {"ok": False, "error": "invalid_arguments", "detail": arg_error},
                            ensure_ascii=False,
                        ),
                    })
                    _note_argument_failure(name, raw_args, call["id"], arg_error, recorded)
                    failures, kind = _count_argument_failure(arg_error, failures, same_failures)
                    _stop_failed_tools(failures, same_failures, kind, recorded)
                    continue
                output_text, shot = _run_tool(name, args)
                if shot:
                    image = shot
                    _LIVE["image"] = shot
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": output_text,
                })
                if shot:
                    messages.append({
                        "role": "user",
                        "content": _completion_user_content("Снимок вьюпорта.", [shot]),
                    })
                tool_entry = {
                    "role": "tool",
                    "text": name,
                    "name": name,
                    "call_id": call["id"],
                    "arguments": call["function"]["arguments"],
                    "output": output_text,
                }
                if shot:
                    tool_entry["image"] = shot
                recorded.append(tool_entry)
        recorded.append({
            "role": "assistant",
            "text": text or "Остановлено после нескольких шагов.",
            "call_ids": [],
            "seq": _reply_seq(),
        })
        return text or "Остановлено после нескольких шагов.", image
    finally:
        _turn_job = int(getattr(_TLS, "job_id", 0) or 0)
        if not _turn_job or int(_JOB.get("id") or 0) == _turn_job:
            _TRANSCRIPT = recorded


def _snapshot(output: list) -> list:
    try:
        return json.loads(json.dumps(output))
    except (TypeError, ValueError):
        return [dict(item) for item in output if isinstance(item, dict)]


def complete_turn(
    token: str,
    model: str,
    history: list,
    user_text: str,
    on_text=None,
    on_tool=None,
    user_images: list | None = None,
    api: dict | None = None,
    chat_id: str = "",
) -> tuple[str, str]:
    """Ответ модели и путь к снимку, если она смотрела вьюпорт."""
    global _TRANSCRIPT
    _bind_capabilities(model, api, chat_id)
    if api:
        return _complete_turn_api(model, history, user_text, user_images, api, on_text, on_tool, chat_id)
    items = _history_items(history)
    items.append({"role": "user", "content": user_parts(user_text, user_images)})
    image = ""
    text = ""
    recorded: list = []
    failures = 0
    same_failures: dict[str, int] = {}

    def note_text(value: str) -> None:
        _beat()
        _LIVE["text"] = value
        if on_text is not None:
            on_text(value)

    def note_tool(value: str) -> None:
        _beat()
        _remember_step(value)
        if on_tool is not None:
            on_tool(value)

    def note_summary(value: str) -> None:
        _LIVE["summary"] = value

    try:
        for _round in range(MAX_ROUNDS):
            if _CANCEL.is_set():
                raise ChatError("Отменено", "cancelled")
            _LIVE["text"] = ""
            _LIVE["summary"] = ""
            body = _ask(token, model, items, note_text, note_tool, note_summary)
            output = [item for item in body.get("output") or [] if isinstance(item, dict)]
            text = _message_text(output) or text
            summary = str(body.get("_summary") or _LIVE.get("summary") or "")
            calls = [item for item in output if item.get("type") == "function_call"]
            status = str(body.get("_status") or "completed")
            if status in {"incomplete", "truncated", "failed"} and calls:
                recorded.append({
                    "role": "assistant",
                    "text": text or "Поток оборвался до вызова инструмента.",
                    "call_ids": [],
                    "truncated": True,
                    "seq": _reply_seq(),
                })
                raise ChatError("Ответ оборвался. Команды не выполнены.", "truncated")
            call_ids = [str(call.get("call_id") or "") for call in calls]
            seq = _reply_seq()
            _REPLAY.put(text, call_ids, _snapshot(output), seq)
            entry = {"role": "assistant", "text": text, "call_ids": call_ids, "seq": seq}
            if summary:
                entry["summary"] = summary
            if status in {"incomplete", "truncated", "failed"}:
                entry["truncated"] = True
            if not calls:
                if image:
                    entry["image"] = image
                recorded.append(entry)
                return text or "Модель ничего не ответила.", image
            recorded.append(entry)
            for item in output:
                if item.get("type") == "function_call":
                    continue
                replayed = _replay_item(item)
                if replayed is not None:
                    items.append(replayed)
            for call in calls:
                items.append(_call_item(call))
                name = _tool_name(str(call.get("name") or ""))
                note_tool(name)
                raw_args = call.get("arguments")
                args, arg_error = parse_tool_args(name, raw_args)
                if arg_error:
                    items.append({
                        "type": "function_call_output",
                        "call_id": call.get("call_id"),
                        "output": json.dumps(
                            {"ok": False, "error": "invalid_arguments", "detail": arg_error},
                            ensure_ascii=False,
                        ),
                    })
                    _note_argument_failure(name, raw_args, call.get("call_id"), arg_error, recorded)
                    failures, kind = _count_argument_failure(arg_error, failures, same_failures)
                    _stop_failed_tools(failures, same_failures, kind, recorded)
                    continue
                output_text, shot = _run_tool(name, args)
                if shot:
                    image = shot
                    _LIVE["image"] = shot
                items.append({
                    "type": "function_call_output",
                    "call_id": call.get("call_id"),
                    "output": _tool_output(output_text, shot or ""),
                })
                tool_entry = {
                    "role": "tool",
                    "text": name,
                    "name": name,
                    "call_id": call.get("call_id"),
                    "arguments": call.get("arguments") or "{}",
                    "output": output_text,
                }
                if shot:
                    tool_entry["image"] = shot
                recorded.append(tool_entry)
        recorded.append({
            "role": "assistant",
            "text": text or "Остановлено после нескольких шагов.",
            "call_ids": [],
            "seq": _reply_seq(),
        })
        return text or "Остановлено после нескольких шагов.", image
    finally:
        _turn_job = int(getattr(_TLS, "job_id", 0) or 0)
        if not _turn_job or int(_JOB.get("id") or 0) == _turn_job:
            _TRANSCRIPT = recorded


def release_turn() -> None:
    """Гасит «Думаю» после отката. Указатель сцены к этому моменту уже мог умереть."""
    _JOB["done"] = False
    _LIVE["text"] = ""
    _LIVE["tool"] = ""
    _LIVE["tools"] = []
    _LIVE["summary"] = ""
    _LIVE["image"] = ""
    scene = getattr(bpy.context, "scene", None)
    if scene is None:
        return
    try:
        scene.dwgreader_chat_busy = False
    except ReferenceError:
        pass


def load_log(scene) -> list:
    try:
        payload = json.loads(scene.dwgreader_chat_log or "[]")
    except json.JSONDecodeError:
        return []
    return payload if isinstance(payload, list) else []


def chats_path() -> Path:
    return chatgpt_auth.storage_dir() / "chats.json"


def trim_items(items, limit: int = MAX_MESSAGES) -> list:
    """Оставляет целые блоки: user + assistant + следующие tool + changes."""
    if limit <= 0:
        return []
    blocks: list[list] = []
    current: list = []
    for item in reversed(list(items or [])):
        current.append(item)
        if isinstance(item, dict) and item.get("role") == "user":
            blocks.append(list(reversed(current)))
            current = []
    kept: list = []
    for block in blocks:
        if len(kept) + len(block) > limit:
            break
        kept = block + kept
    return kept


def chat_title(items: list) -> str:
    """Первая реплика пользователя. Снимок без текста называется отдельно."""
    for item in items:
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        line = " ".join(str(item.get("text") or "").split())
        if line:
            if len(line) > 42:
                return line[:41].rstrip() + "…"
            return line
        pictures = item.get("images") or []
        if isinstance(pictures, str):
            pictures = [pictures]
        if any(pictures):
            return "Снимок"
    return ""


def _chat_rows(payload) -> list[dict]:
    chats = payload.get("chats") if isinstance(payload, dict) else None
    if not isinstance(chats, list):
        return []
    return [chat for chat in chats if isinstance(chat, dict) and str(chat.get("id") or "")]


def _parse_chat_file(path: Path) -> tuple[list[dict], bool]:
    """(строки, True) если файла нет или он читается. False — файл есть, но он битый."""
    if not path.is_file():
        return [], True
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], False
    return _chat_rows(payload), True


def _archive_corrupt(path: Path) -> None:
    if not path.is_file():
        return
    stamp = time.strftime("%Y%m%d%H%M%S")
    target = path.with_name(f"chats.corrupt-{stamp}.json")
    index = 0
    while target.exists():
        index += 1
        target = path.with_name(f"chats.corrupt-{stamp}-{index}.json")
    try:
        shutil.copyfile(path, target)
    except OSError:
        pass


def _read_chats() -> list[dict]:
    global _CHATS_BROKEN, _CHATS_ERROR
    path = chats_path()
    rows, ok = _parse_chat_file(path)
    if ok:
        _CHATS_BROKEN = False
        return rows
    _archive_corrupt(path)
    backup = path.with_name("chats.bak.json")
    saved, bak_ok = _parse_chat_file(backup)
    if backup.is_file() and bak_ok:
        _CHATS_BROKEN = False
        _CHATS_ERROR = ""
        return saved
    _CHATS_BROKEN = True
    _CHATS_ERROR = "файл истории повреждён"
    return []


def _chat_stamp(chat: dict) -> float:
    try:
        return float(chat.get("updated") or 0)
    except (TypeError, ValueError):
        return 0.0


def _merge_chats(snapshot: list[dict], desired: list[dict], disk: list[dict]) -> list[dict]:
    """Чужие новые чаты сохраняются. Удалённый здесь чат не возвращается со старой копии."""
    seen = {str(chat.get("id") or ""): chat for chat in snapshot if str(chat.get("id") or "")}
    want = {str(chat.get("id") or ""): chat for chat in desired if str(chat.get("id") or "")}
    found = dict(want)
    for chat in disk:
        chat_id = str(chat.get("id") or "")
        if not chat_id:
            continue
        if chat_id in want:
            if _chat_stamp(chat) > _chat_stamp(want[chat_id]):
                found[chat_id] = chat
            continue
        if chat_id not in seen:
            found[chat_id] = chat
            continue
        if _chat_stamp(chat) > _chat_stamp(seen[chat_id]):
            found[chat_id] = chat
    return list(found.values())


def _acquire_chats_lock(folder: Path):
    lock = folder / "chats.lock"
    deadline = time.monotonic() + _CHATS_LOCK_WAIT
    while True:
        try:
            return os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_RDWR)
        except FileExistsError:
            if time.monotonic() >= deadline:
                try:
                    lock.unlink()
                except OSError:
                    return None
                try:
                    return os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                except (FileExistsError, OSError):
                    return None
            time.sleep(0.02)
        except OSError:
            return None


def _release_chats_lock(folder: Path, handle) -> None:
    if handle is None:
        return
    try:
        os.close(handle)
    except OSError:
        pass
    try:
        (folder / "chats.lock").unlink()
    except OSError:
        pass


def _sorted_chats(chats: list[dict]) -> list[dict]:
    def stamp(chat: dict) -> float:
        try:
            return float(chat.get("updated") or 0)
        except (TypeError, ValueError):
            return 0.0

    return sorted(chats, key=stamp, reverse=True)[:MAX_CHATS]


def _write_chats(chats: list[dict], snapshot: list[dict] | None = None) -> None:
    global _CHATS_BROKEN, _CHATS_ERROR
    path = chats_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if _CHATS_BROKEN:
        recovered = path.with_name(f"chats.recovered-{time.strftime('%Y%m%d%H%M%S')}.json")
        recovered.write_text(
            json.dumps({"chats": _sorted_chats(chats)}, ensure_ascii=False),
            encoding="utf-8",
        )
        _CHATS_ERROR = "файл истории повреждён"
        raise OSError(_CHATS_ERROR)
    handle = _acquire_chats_lock(path.parent)
    temporary = path.with_name("chats.tmp")
    try:
        disk = _read_chats()
        merged = _merge_chats(list(snapshot if snapshot is not None else disk), chats, disk)
        if _CHATS_BROKEN:
            recovered = path.with_name(f"chats.recovered-{time.strftime('%Y%m%d%H%M%S')}.json")
            recovered.write_text(
                json.dumps({"chats": _sorted_chats(merged)}, ensure_ascii=False),
                encoding="utf-8",
            )
            _CHATS_ERROR = "файл истории повреждён"
            raise OSError(_CHATS_ERROR)
        payload = json.dumps({"chats": _sorted_chats(merged)}, ensure_ascii=False)
        with temporary.open("w", encoding="utf-8", newline="\n") as raw:
            raw.write(payload)
            raw.flush()
            os.fsync(raw.fileno())
        if path.is_file():
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
            else:
                shutil.copyfile(path, path.with_name("chats.bak.json"))
        os.replace(temporary, path)
        _CHATS_BROKEN = False
        _CHATS_ERROR = ""
    finally:
        _release_chats_lock(path.parent, handle)
        if temporary.is_file() and not path.is_file():
            temporary.unlink(missing_ok=True)


def list_chats() -> list[dict]:
    rows = []
    for chat in _read_chats():
        try:
            updated = float(chat.get("updated") or 0)
        except (TypeError, ValueError):
            updated = 0.0
        rows.append({
            "id": str(chat.get("id") or ""),
            "title": str(chat.get("title") or "Чат"),
            "updated": updated,
        })
    rows.sort(key=lambda row: row["updated"], reverse=True)
    return rows[:MAX_CHATS]


def load_chat(chat_id: str) -> list | None:
    for chat in _read_chats():
        if str(chat.get("id") or "") != chat_id:
            continue
        items = chat.get("items")
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]
    return None


def store_chat(chat_id: str, items: list) -> bool:
    global _CHATS_ERROR
    title = chat_title(items)
    if not chat_id or not title:
        return False
    items = trim_items(items)
    current = _read_chats()
    kept = [chat for chat in current if str(chat.get("id") or "") != chat_id]
    kept.append({
        "id": chat_id,
        "title": title,
        "updated": time.time(),
        "items": items,
    })
    try:
        _write_chats(kept, current)
    except OSError as error:
        _CHATS_ERROR = str(error) or "не удалось записать файл"
        return False
    return True


def delete_chat(chat_id: str) -> None:
    current = _read_chats()
    _write_chats([chat for chat in current if str(chat.get("id") or "") != chat_id], current)


def _scene_chat_id(scene) -> str:
    return str(getattr(scene, "dwgreader_chat_id", "") or "")


def _remember_current(scene) -> None:
    items = load_log(scene)
    if not chat_title(items):
        return
    chat_id = _scene_chat_id(scene)
    if not chat_id:
        chat_id = uuid.uuid4().hex
        scene.dwgreader_chat_id = chat_id
    try:
        store_chat(chat_id, items)
    except OSError:
        pass


def _drop_pending_photos() -> None:
    try:
        from . import chat_view
    except Exception:
        return
    chat_view._UI["photos"] = []
    chat_view._UI["photo_names"] = {}
    chat_view._UI["photos_scene"] = ""


def begin_chat(scene) -> None:
    """Закрепляет текущий чат и открывает пустой. Пустая запись в файл не попадает."""
    if getattr(scene, "dwgreader_chat_busy", False):
        return
    _remember_current(scene)
    scene.dwgreader_chat_log = "[]"
    scene.dwgreader_chat_id = uuid.uuid4().hex
    _drop_pending_photos()


def use_chat(scene, chat_id: str) -> bool:
    """Подставляет сохранённый чат в буфер сцены. Текущий перед этим записывается."""
    if not chat_id or getattr(scene, "dwgreader_chat_busy", False):
        return False
    if chat_id == _scene_chat_id(scene):
        return True
    items = load_chat(chat_id)
    if items is None:
        return False
    _remember_current(scene)
    scene.dwgreader_chat_log = json.dumps(trim_items(items), ensure_ascii=False)
    scene.dwgreader_chat_id = chat_id
    _drop_pending_photos()
    return True


def forget_chat(scene, chat_id: str) -> None:
    if not chat_id or getattr(scene, "dwgreader_chat_busy", False):
        return
    try:
        delete_chat(chat_id)
    except OSError:
        return
    if _scene_chat_id(scene) != chat_id:
        return
    scene.dwgreader_chat_log = "[]"
    scene.dwgreader_chat_id = uuid.uuid4().hex


def save_log(scene, items: list) -> bool:
    trimmed = trim_items(items)
    scene.dwgreader_chat_log = json.dumps(trimmed, ensure_ascii=False)
    if not chat_title(items):
        return True
    chat_id = _scene_chat_id(scene)
    if not chat_id:
        chat_id = uuid.uuid4().hex
        scene.dwgreader_chat_id = chat_id
    return store_chat(chat_id, items)


def _wrap(text: str, width: int = 48, limit: int = 80) -> list[str]:
    words = str(text or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        piece = f"{current} {word}".strip()
        if current and len(piece) > width:
            lines.append(current)
            current = word
        else:
            current = piece
        if len(lines) >= limit:
            break
    if current and len(lines) < limit:
        lines.append(current)
    return lines or [""]


def _show_image(layout, path: str) -> None:
    if not path or not Path(path).is_file():
        return
    try:
        image = bpy.data.images.load(path, check_existing=True)
        image.preview_ensure()
        layout.template_icon(icon_value=image.preview.icon_id, scale=6.0)
    except Exception:
        layout.label(text="Снимок сохранён")


def _bubble(layout, title: str, icon: str, text: str, image: str = "", summary: str = "") -> None:
    card = layout.box()
    card.label(text=title, icon=icon)
    body = card.column(align=True)
    body.scale_y = 0.85
    if summary:
        body.label(text="Рассуждение")
        for line in _wrap(summary, limit=8):
            body.label(text=line)
    for line in _wrap(text):
        body.label(text=line)
    if image:
        _show_image(card, image)


def _draft_value(scene) -> str:
    """Свойство сцены важнее блока. Непустой блок один раз переносится в свойство."""
    draft = str(getattr(scene, "dwgreader_chat_draft", "") or "").strip()
    if draft:
        return draft
    try:
        block = bpy.data.texts.get(DRAFT_NAME)
    except Exception:
        return ""
    if block is None:
        return ""
    try:
        written = "\n".join(line.body for line in block.lines).strip()
    except Exception:
        return ""
    if not written:
        return ""
    scene.dwgreader_chat_draft = written
    try:
        scene.dwgreader_status = "Черновик перенесён из блока DWGREADER Chat"
    except (AttributeError, ReferenceError, RuntimeError):
        return written
    try:
        block.clear()
    except (AttributeError, ReferenceError, RuntimeError):
        return written
    return written


def _clear_draft(scene) -> None:
    scene.dwgreader_chat_draft = ""
    try:
        block = bpy.data.texts.get(DRAFT_NAME)
        if block is not None:
            block.clear()
    except (AttributeError, ReferenceError, RuntimeError):
        return


def draw(layout, context) -> None:
    """Переписка в отдельном окне. Здесь только вход и сервер MCP."""
    from . import chat_view

    chat_view.ensure_draw()
    prefs = None
    addon = context.preferences.addons.get(__package__)
    if addon is not None:
        prefs = addon.preferences
    back = layout.row()
    op = back.operator("dwgreader.goto", text="Инструменты", icon="BACK", emboss=False)
    op.screen = "home"
    note = layout.box()
    if chat_view.window_open(context):
        note.label(text="Чат открыт отдельным окном", icon="WINDOW")
        note.label(text="Окно можно двигать, инструменты здесь свободны")
    else:
        note.label(text="Окно чата закрыто", icon="INFO")
    hint = login_hint(prefs)
    if hint:
        warn = note.column(align=True)
        warn.scale_y = 0.8
        warn.label(text=hint, icon="ERROR")
    status = note.row(align=True)
    if port_is_open():
        status.label(text="MCP подключён", icon="CHECKMARK")
    elif mcp_operator_ready():
        status.operator("dwgreader.chat_server", text="Запустить сервер")
    else:
        status.operator("dwgreader.chat_install", text="Установить MCP")
    if not chat_view.window_open(context):
        layout.operator("dwgreader.chat_view", text="Показать окно чата")


def _reply_status() -> str:
    prefs = None
    try:
        prefs = _prefs(bpy.context)
    except Exception:
        prefs = None
    try:
        label = model_label(prefs)
    except Exception:
        label = ""
    return label or "Ответ модели"


def _prefs(context):
    addon = context.preferences.addons.get(__package__)
    return addon.preferences if addon is not None else None


def _restore_work_view() -> None:
    """После ответа чата на рабочем виде снова видны обводка и гизмо. Окно чата не трогаем."""
    try:
        from . import chat_view

        chat_pointer = int(chat_view._UI.get("window") or 0)
        windows = list(bpy.context.window_manager.windows)
    except Exception:
        return
    for window in windows:
        try:
            if chat_pointer and window.as_pointer() == chat_pointer:
                continue
            screen = window.screen
        except ReferenceError:
            continue
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if getattr(space, "type", None) != "VIEW_3D":
                    continue
                overlay = getattr(space, "overlay", None)
                if overlay is not None:
                    overlay.show_overlays = True
                    if hasattr(overlay, "show_outline_selected"):
                        overlay.show_outline_selected = True
                shading = getattr(space, "shading", None)
                if shading is not None and hasattr(shading, "show_object_outline"):
                    shading.show_object_outline = True
                if hasattr(space, "show_gizmo"):
                    space.show_gizmo = True


def _redraw_if_changed() -> None:
    signature = "\n".join((
        str(_LIVE.get("text") or ""),
        str(_LIVE.get("tool") or ""),
        str(_LIVE.get("summary") or ""),
        str(_JOB.get("error") or ""),
    ))
    if signature == str(_OBSERVED.get("draw") or ""):
        return
    _OBSERVED["draw"] = signature
    _redraw_view()


def _redraw_view() -> None:
    try:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type in {"VIEW_3D", "IMAGE_EDITOR"}:
                    area.tag_redraw()
    except Exception:
        pass


def _on_file_load_generation(_dummy) -> None:
    _FILE_GEN["value"] += 1


try:
    _load_handlers = bpy.app.handlers.load_post
    if _on_file_load_generation not in _load_handlers:
        _load_handlers.append(_on_file_load_generation)
except Exception:
    pass


def _finish_timer():
    _observe_scene()
    if not _JOB.get("active"):
        return None
    job_id = int(_JOB.get("id") or 0)
    if int(_FILE_GEN["value"]) != int(_JOB.get("file_gen") or 0):
        origin = find_scene(str(_JOB.get("scene_key") or ""), int(_JOB.get("scene_uid") or 0))
        if origin is not None:
            try:
                origin.dwgreader_chat_busy = False
                origin.dwgreader_status = "Файл сменился. Ответ не записан"
            except ReferenceError:
                pass
        release_job(job_id)
        return None
    scene = find_scene(str(_JOB.get("scene_key") or ""), int(_JOB.get("scene_uid") or 0))
    if scene is None:
        release_job(job_id)
        return None
    if _job_stalled():
        _abandon_job(scene)
        return None
    try:
        if not _JOB.get("done"):
            _redraw_if_changed()
            return OBSERVE_SECONDS
        scene.dwgreader_chat_busy = False
    except ReferenceError:
        release_job(job_id)
        return None
    items = load_log(scene)
    entries = [entry for entry in (_JOB.get("entries") or []) if isinstance(entry, dict)]
    if _JOB.get("error"):
        text = str(_JOB["error"])
        scene.dwgreader_status = text[:180]
        entries.append({"role": "assistant", "text": text})
    else:
        scene.dwgreader_status = _reply_status()
        if not entries:
            entry = {"role": "assistant", "text": str(_JOB.get("text") or "")}
            if _JOB.get("image"):
                entry["image"] = _JOB["image"]
            entries.append(entry)
    card = scene_changes.take_result(scene)
    if card:
        entries.append(card)
    notice = _take_capability_notice()
    if any(isinstance(entry, dict) and entry.get("truncated") for entry in entries):
        scene.dwgreader_status = "Ответ оборван (поток прерван)"
    elif notice and not _JOB.get("error"):
        scene.dwgreader_status = _CAP_STATUS
    original_chat = str(_JOB.get("chat_id") or "")
    current_chat = str(getattr(scene, "dwgreader_chat_id", "") or "")
    if original_chat and current_chat and original_chat != current_chat:
        saved = load_chat(original_chat) or items
        saved.extend(entries)
        if not store_chat(original_chat, saved):
            reason = _CHATS_ERROR or "не удалось записать файл"
            scene.dwgreader_status = f"История не сохранена: {reason}"[:180]
        else:
            scene.dwgreader_status = "Ответ записан в исходный чат"
    else:
        if original_chat and hasattr(scene, "dwgreader_chat_id"):
            scene.dwgreader_chat_id = original_chat
        items.extend(entries)
        if not save_log(scene, items):
            reason = _CHATS_ERROR or "не удалось записать файл"
            scene.dwgreader_status = f"История не сохранена: {reason}"[:180]
    release_job(job_id)
    _LIVE["text"] = ""
    _LIVE["tool"] = ""
    _LIVE["summary"] = ""
    _restore_work_view()
    _redraw_view()
    return None


def _worker(
    token: str,
    model: str,
    history: list,
    user_text: str,
    user_images: list | None = None,
    api: dict | None = None,
    job_id: int = 0,
) -> None:
    global _TRANSCRIPT
    _TLS.job_id = int(job_id)
    if int(_JOB.get("id") or 0) != int(job_id) or not _JOB.get("active"):
        return
    _beat()
    _LIVE["text"] = ""
    _LIVE["tool"] = ""
    _LIVE["tools"] = []
    _LIVE["summary"] = ""
    _TRANSCRIPT = []
    try:
        text, image = complete_turn(
            token, model, history, user_text,
            user_images=user_images, api=api, chat_id=str(_JOB.get("chat_id") or ""),
        )
    except ChatError as error:
        store_job(
            job_id, error=str(error), text="", image="",
            tools=list(_LIVE.get("tools") or []), entries=list(_TRANSCRIPT),
        )
    except Exception as error:
        store_job(
            job_id, error=str(error), text="", image="",
            tools=list(_LIVE.get("tools") or []), entries=list(_TRANSCRIPT),
        )
    else:
        store_job(
            job_id, error="", text=text, image=image,
            tools=list(_LIVE.get("tools") or []), entries=list(_TRANSCRIPT),
        )


class DWGREADER_OT_chat_send(Operator):
    bl_idname = "dwgreader.chat_send"
    bl_label = "Отправить"
    bl_description = "Отправить сообщение в ChatGPT. Инструменты выполняются в Blender"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        scene = context.scene
        if job_busy():
            scene.dwgreader_status = "Уже выполняется другой запрос"
            self.report({"WARNING"}, "Уже выполняется другой запрос")
            return {"CANCELLED"}
        if scene.dwgreader_chat_busy:
            scene.dwgreader_chat_busy = False
        prefs = _prefs(context)
        reason = login_hint(prefs)
        if reason:
            scene.dwgreader_status = reason
            self.report({"WARNING"}, reason)
            return {"CANCELLED"}
        chatgpt = uses_chatgpt()
        token = ""
        api = None
        if chatgpt:
            token = chatgpt_auth.ensure_access()
            if not token:
                reason = chatgpt_auth.last_notice() or "Сессия ChatGPT не дала токен доступа"
                scene.dwgreader_status = reason[:180]
                self.report({"WARNING"}, reason[:180])
                return {"CANCELLED"}
        else:
            api = api_settings(prefs)
            if api is None:
                scene.dwgreader_status = "Нет адреса и модели API"
                self.report({"WARNING"}, "Нет адреса и модели API")
                return {"CANCELLED"}
        reason = _mcp_update_reason()
        if reason:
            scene.dwgreader_status = reason
            self.report({"WARNING"}, reason)
            return {"CANCELLED"}
        if not port_open():
            scene.dwgreader_status = "Сервер MCP не запущен"
            self.report({"WARNING"}, "Сервер MCP не запущен")
            return {"CANCELLED"}
        text = _draft_value(scene).strip()
        if not text and not any(_OUTGOING):
            return {"CANCELLED"}
        previous_log = str(getattr(scene, "dwgreader_chat_log", "") or "[]")
        previous_draft = str(getattr(scene, "dwgreader_chat_draft", "") or "")
        images = [path for path in _take_outgoing() if path]
        history = load_log(scene)
        history.append({"role": "user", "text": text, "images": images})
        job_id = begin_job(scene)
        if not job_id:
            set_outgoing_images(images)
            scene.dwgreader_status = "Уже выполняется другой запрос"
            self.report({"WARNING"}, "Уже выполняется другой запрос")
            return {"CANCELLED"}
        try:
            save_log(scene, history)
            _clear_draft(scene)
            scene.dwgreader_status = "Запрос к ChatGPT…" if chatgpt else "Запрос к модели…"
            scene_changes.arm(scene)
            scene.dwgreader_chat_busy = True
            _CANCEL.clear()
            _LIVE["text"] = ""
            _LIVE["tool"] = ""
            _LIVE["tools"] = []
            _LIVE["summary"] = ""
            threading.Thread(
                target=_worker,
                args=(token, chosen_model(prefs), history[:-1], text, images, api, job_id),
                daemon=True,
            ).start()
            if not bpy.app.timers.is_registered(_finish_timer):
                bpy.app.timers.register(_finish_timer, first_interval=0.4)
        except Exception as error:
            try:
                scene.dwgreader_chat_log = previous_log
            except (AttributeError, ReferenceError, RuntimeError):
                scene.dwgreader_status = "Журнал не восстановлен"
            scene.dwgreader_chat_draft = previous_draft
            scene.dwgreader_chat_busy = False
            release_job(job_id)
            set_outgoing_images(images)
            message = str(error) or "Отправка не началась"
            scene.dwgreader_status = message[:180]
            self.report({"WARNING"}, message[:180])
            return {"CANCELLED"}
        return {"FINISHED"}


class DWGREADER_OT_chat_stop(Operator):
    bl_idname = "dwgreader.chat_stop"
    bl_label = "Остановить"
    bl_description = "Прерывает текущий ответ ChatGPT"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        _CANCEL.set()
        scene = find_scene(str(_JOB.get("scene_key") or "")) or context.scene
        if scene is not None:
            scene.dwgreader_status = "Останавливаю ответ…"
        return {"FINISHED"}


class DWGREADER_OT_chat_server(Operator):
    bl_idname = "dwgreader.chat_server"
    bl_label = "Запустить сервер"
    bl_description = "Запускает уже установленный MCP for Blender"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        if not mcp_operator_ready():
            return bpy.ops.dwgreader.chat_install()
        reason = _mcp_update_reason()
        if reason:
            context.scene.dwgreader_status = reason
            self.report({"WARNING"}, reason)
            return {"CANCELLED"}
        try:
            bpy.ops.blendermcp.start_server()
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        context.scene.dwgreader_status = "Сервер MCP запускается"
        forget_port()
        return {"FINISHED"}


def _start_mcp_server() -> str:
    """Пустая строка — сервер запущен или порт уже слушается."""
    try:
        bpy.ops.blendermcp.start_server()
    except Exception as error:
        if port_open():
            return ""
        return str(error)
    return ""


def _enable_mcp() -> str:
    try:
        bpy.ops.preferences.addon_refresh()
        bpy.ops.preferences.addon_enable(module="blender_mcp")
    except Exception as error:
        return str(error)
    return ""


class DWGREADER_OT_chat_install(Operator):
    bl_idname = "dwgreader.chat_install"
    bl_label = "Установить MCP"
    bl_description = "Ставит MCP for Blender из комплекта аддона и запускает сервер"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        addon = Path(__file__).resolve().parent
        if not deps_ready(addon / "vendor"):
            self.report({"ERROR"}, "Сначала нажмите «Установить библиотеки»")
            return {"CANCELLED"}
        if mcp_operator_ready():
            reason = _mcp_update_reason()
            if reason:
                context.scene.dwgreader_status = reason
                self.report({"WARNING"}, reason)
                return {"CANCELLED"}
            error = _start_mcp_server()
            if error:
                self.report({"ERROR"}, error)
                return {"CANCELLED"}
            forget_port()
            context.scene.dwgreader_status = "Сервер MCP запускается"
            self.report({"INFO"}, "Сервер MCP запускается")
            return {"FINISHED"}
        scripts = Path(bpy.utils.user_resource("SCRIPTS", path="addons", create=True))
        packaged = scripts / "blender_mcp"
        try:
            if packaged.is_dir() and (packaged / "__init__.py").is_file():
                error = _enable_mcp() or _start_mcp_server()
            else:
                source = addon / "mcp_for_blender" / "addon.py"
                if not source.is_file():
                    self.report({"ERROR"}, "В аддоне нет файла MCP")
                    return {"CANCELLED"}
                target = scripts / "blender_mcp.py"
                target.write_text(
                    compose_mcp_addon(source.read_text(encoding="utf-8"), addon / "vendor"),
                    encoding="utf-8",
                )
                error = _enable_mcp() or _start_mcp_server()
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        if error:
            self.report({"ERROR"}, error)
            return {"CANCELLED"}
        context.scene.dwgreader_status = "MCP for Blender установлен"
        forget_port()
        self.report({"INFO"}, "MCP for Blender установлен")
        return {"FINISHED"}


CLASSES = (
    DWGREADER_OT_chat_send,
    DWGREADER_OT_chat_stop,
    DWGREADER_OT_chat_server,
    DWGREADER_OT_chat_install,
)


def _purge_old_shots() -> None:
    """Свои временные снимки старше недели. Чужие файлы в папке не трогает."""
    folder = Path(tempfile.gettempdir()) / "dwgreader_chat"
    if not folder.is_dir():
        return
    cutoff = time.time() - 7 * 24 * 3600
    for path in folder.glob("*.png"):
        if not path.name.startswith(("viewport_", "preview_", "paste_", "chat_")):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def register() -> None:
    from . import chat_view

    _purge_old_shots()
    chat_view.register()
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.dwgreader_chat_log = StringProperty(default="[]", options={"HIDDEN"})
    bpy.types.Scene.dwgreader_chat_id = StringProperty(default="", options={"HIDDEN"})
    bpy.types.Scene.dwgreader_chat_draft = StringProperty(name="Сообщение", default="")
    bpy.types.Scene.dwgreader_chat_busy = BoolProperty(default=False, options={"HIDDEN"})


def unregister() -> None:
    from . import chat_view

    chat_view.unregister()
    if bpy.app.timers.is_registered(_finish_timer):
        bpy.app.timers.unregister(_finish_timer)
    for name in ("dwgreader_chat_busy", "dwgreader_chat_draft", "dwgreader_chat_id", "dwgreader_chat_log"):
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
