from __future__ import annotations

import difflib
import gzip
import http.client
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

logging.getLogger("ezdxf").setLevel(logging.ERROR)

import ezdxf
from ezdxf import bbox as ezbbox
from ezdxf import path as ezpath
from ezdxf.document import Drawing
from ezdxf.entities import DXFEntity, Insert
from shapely.geometry import GeometryCollection, LineString, Polygon as ShapelyPolygon
from shapely.geometry.base import BaseGeometry
from shapely.geometry.polygon import orient
from shapely.ops import polygonize, unary_union
from shapely.strtree import STRtree
from shapely.validation import make_valid

from . import config
from .arrangement import bounded_faces
from .config import (
    ARRANGEMENT_PRIORITY,
    BLENDER,
    BLENDER_SEARCH_ROOTS,
    CHANNEL_FINAL_RE,
    CURVE_TYPES,
    DXF_OUTPUT_DIR,
    DXF_VERSION,
    EXCLUDE_HINT,
    FILL_TYPES,
    GENERIC_BLOCK_LAYERS,
    HATCH_DRAW_COLORS,
    HATCH_DRAW_ORDER,
    HINT_SUFFIX_RE,
    LAYER_CATEGORY_HINTS,
    ODA_CONVERTER,
    ODA_SEARCH_ROOTS,
    OUTPUT_DIR,
    PENA_SUFFIX_RE,
    PROJECT_CLUSTER_CATEGORIES,
    QUAD_TYPES,
    ROOT_COLLECTION,
    SHEET_PREFIX_RE,
    SURFACE_TEXTURE_KEYS,
    SYSTEM_PROMPT,
    TARGET_OBJECT_TYPES,
    TEXTURE_INSTRUCTIONS,
    TEXTURE_SYSTEM_PROMPT,
    TEXT_TYPES,
    THINK_BLOCK_RE,
    UNDERLAY_SCRIPT,
    XREF_LEAF_RE,
)


def normalize_name(value: str | None) -> str:
    """Нормализует имя слоя для устойчивого сравнения (регистр, Ё/Е)."""
    return (value or "").upper().replace("Ё", "Е").strip()


def layer_leaf(name: str) -> str:
    """Хвост имени после всех xref-префиксов «Блок$0$» / «Подложка|» и номера листа."""
    text = normalize_name(name)
    while True:
        stripped = XREF_LEAF_RE.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
    text = PENA_SUFFIX_RE.sub("", text).strip(" _-|")
    return SHEET_PREFIX_RE.sub("", text).strip() or normalize_name(name)


# Метры на одну единицу чертежа. Код 6 — метры. Кода 0 и неизвестных кодов здесь нет:
# их нельзя молча считать метрами.
_INSUNITS_TO_M = {
    1: 0.0254,
    2: 0.3048,
    4: 0.001,
    5: 0.01,
    6: 1.0,
    7: 1000.0,
    14: 0.1,
}


def unit_interpretation(insunits: int) -> tuple[float, str]:
    """Метры на единицу чертежа и статус: header или unknown.

    Размер объекта на статус не влияет. unknown оставляет число как есть,
    дом ставится по этому контуру.
    """
    try:
        code = int(insunits)
    except (TypeError, ValueError):
        return 1.0, "unknown"
    scale = _INSUNITS_TO_M.get(code)
    if scale is None:
        return 1.0, "unknown"
    return scale, "header"


def unit_scale(insunits: int, median_segment: float = 0.0) -> float:
    """Множитель к метрам. Второй аргумент не используется: длина сегмента единицы не выбирает."""
    del median_segment
    return unit_interpretation(insunits)[0]


def drawing_unit_status(document: Drawing) -> str:
    """header — $INSUNITS известен; unknown — единицы не заданы."""
    drawing_to_meters(document)
    status = getattr(document, "_dwgreader_unit_status", None)
    return status if status in {"header", "unknown"} else "unknown"


def header_insunits(path: Path) -> int | None:
    """Код $INSUNITS из шапки DXF. Тело чертежа не читается."""
    try:
        handle = Path(path).open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        previous = ""
        waiting = False
        for raw in handle:
            line = raw.strip()
            if not waiting:
                if line == "$INSUNITS":
                    waiting = True
                elif line == "ENTITIES" and previous == "2":
                    return None
                previous = line
                continue
            if line == "70":
                continue
            try:
                return int(line)
            except ValueError:
                return None
    return None


def _export_unit_status(document: Drawing | None, unit_status: str | None) -> str:
    """header из разбора, иначе из открытого чертежа. Без обоих — единицы неизвестны."""
    if unit_status in {"header", "unknown"}:
        return unit_status
    if document is not None:
        return drawing_unit_status(document)
    return "unknown"


def unit_status_for_cache(payload: Mapping[str, Any] | None, dxf_path: Path | None = None) -> str:
    """Статус единиц из разбора. В старом разборе его нет — тогда читается шапка DXF."""
    saved = str((payload or {}).get("unit_status") or "")
    if saved in {"header", "unknown"}:
        return saved
    if dxf_path is not None and Path(dxf_path).is_file():
        code = header_insunits(Path(dxf_path))
        if code is not None:
            return unit_interpretation(code)[1]
    return "unknown"


def drawing_to_meters(document: Drawing) -> float:
    """Единицы чертежа → метры, один раз на документ.

    Координаты после этого вызова — метры, если статус header.
    При unknown множитель 1 и статус остаётся unknown.
    """
    cached = getattr(document, "_dwgreader_unit_scale", None)
    status = getattr(document, "_dwgreader_unit_status", None)
    if isinstance(cached, float) and status in {"header", "unknown"}:
        return cached
    try:
        code = int(document.header.get("$INSUNITS", 0) or 0)
    except (TypeError, ValueError):
        code = 0
    scale, status = unit_interpretation(code)
    try:
        setattr(document, "_dwgreader_unit_scale", scale)
        setattr(document, "_dwgreader_unit_status", status)
    except (AttributeError, TypeError):
        pass
    if status == "unknown":
        _status("Единицы чертежа не заданы ($INSUNITS). Координаты оставлены как есть")
    elif scale != 1.0:
        _status(f"Координаты чертежа переведены в метры (x{scale:g})")
    return scale


def sheet_copy_candidates(
    names: Sequence[str],
    totals: Mapping[str, int] | None = None,
) -> list[dict[str, str]]:
    """Суффикс листа и число объектов — только кандидаты, не доказательство копии."""
    counts = totals or {}
    plain: set[str] = set()
    copies: dict[str, list[str]] = {}
    for name in names:
        if PENA_SUFFIX_RE.search(normalize_name(name)):
            copies.setdefault(layer_leaf(name), []).append(str(name))
        else:
            plain.add(layer_leaf(name))
    found: list[dict[str, str]] = []
    for leaf, group in copies.items():
        reason = "sheet_suffix_beside_plain" if leaf in plain else "fewer_objects_on_numbered_sheet"
        for name in group:
            found.append({
                "layer": str(name),
                "status": "unresolved",
                "reason": reason,
                "objects": str(int(counts.get(name, 0))),
            })
    return found


def hidden_sheet_copies(
    names: Sequence[str],
    totals: Mapping[str, int] | None = None,
) -> set[str]:
    """Ничего не скрывает: суффикс и число объектов копию не доказывают."""
    del names, totals
    return set()


def is_red_line_layer(name: str) -> bool:
    """Красные линии не граница участка. Имя с ГПЗУ или границей участка остаётся."""
    text = layer_leaf(name)
    if "КРАСНЫЕ ЛИНИ" not in text:
        return False
    return "ГРАНИЦА УЧАСТ" not in text and "ГПЗУ" not in text


def is_flower_bed_layer(name: str) -> bool:
    """Цветник и клумба — отметка посадки, не газон."""
    text = layer_leaf(name)
    return "ЦВЕТНИК" in text or "КЛУМБ" in text


def is_fence_layer(name: str) -> bool:
    text = layer_leaf(name)
    return any(token in text for token in ("ОГРАД", "ОГРАЖД", "ЗАБОР"))


def is_safety_zone_layer(name: str) -> bool:
    """Зона безопасности вокруг площадки. Безопасное покрытие самой площадки остаётся."""
    text = layer_leaf(name)
    return "ЗОНА БЕЗОПАС" in text or "БЕЗОПАСНОСТ" in text


def is_junk_layer(name: str) -> bool:
    """Подписи, Civil 3D, интерьер — не площадка.

    Токены смотрим только в хвосте: префикс xref («…трасса|Газон») сам по себе
    не должен выкидывать нормальный слой. Копии листа отбирает hidden_sheet_copies.
    """
    if is_red_line_layer(name):
        return True
    probe = layer_leaf(name)
    return any(token in probe for token in config.settings().junk_layer_tokens)


def resolve_ground_category(name: str, category: str | None) -> str | None:
    """Сохранённая категория не перебивается словом в имени.

    Цветник, ограда и похожие слова — только подсказка, когда категории нет.
    Фильтры omit_fences и omit_safety_zones остаются отдельным действием.
    """
    if category in TARGET_OBJECT_TYPES:
        if bool(getattr(config.settings(), "omit_fences", False)) and category == "fence":
            return None
        if bool(getattr(config.settings(), "omit_safety_zones", False)) and is_safety_zone_layer(name):
            return None
        return category
    if is_junk_layer(name):
        return None
    if is_flower_bed_layer(name):
        return "vegetation"
    if is_fence_layer(name) and not bool(getattr(config.settings(), "omit_fences", False)):
        return "fence"
    return None


def is_generic_block_layer(name: str) -> bool:
    """Слой внутри блока без собственного смысла — можно взять категорию вставки."""
    return layer_leaf(name) in GENERIC_BLOCK_LAYERS


def is_area_polyline_layer(name: str, category: str | None = None) -> bool:
    """Слова заливки не делают линию зданием. Замкнутость проверяет вызывающий.

    Явная роль здания не превращает полилинию в пятно: для пятна нужен HATCH.
    """
    if category == "building":
        return False
    text = layer_leaf(name)
    return any(token in text for token in config.settings().fill_polyline_tokens)

# ФУНКЦИЯ 1. Перечень слоёв

@dataclass
class LayerStat:
    """Слой и то, что на нём фактически лежит."""
    name: str
    entity_counts: Counter = field(default_factory=Counter)
    block_entity_counts: Counter = field(default_factory=Counter)
    color: int = 7
    linetype: str = ""
    is_off: bool = False
    is_frozen: bool = False
    defined_in_table: bool = True

    @property
    def total(self) -> int:
        return sum(self.entity_counts.values()) + sum(self.block_entity_counts.values())

    def summary(self) -> str:
        combined = self.entity_counts + self.block_entity_counts
        return ", ".join(f"{name}:{count}" for name, count in combined.most_common(5))


def list_layers(document: Drawing, include_blocks: bool = True) -> list[str]:
    """
    include_blocks=True учитывать и объекты внутри вставленных блоков
    """
    stats = _layer_report(document, include_blocks=include_blocks)
    return sorted(item.name for item in stats)


def nonempty_layers(document: Drawing, include_blocks: bool = True) -> list[tuple[str, int]]:
    """Слои, на которых есть объекты. Пустые определения из таблицы не классифицируем."""
    rows = [
        (item.name, item.total)
        for item in _layer_report(document, include_blocks=include_blocks)
        if item.total > 0
    ]
    rows.sort(key=lambda item: (-item[1], item[0].lower()))
    return rows


def _layer_report(document: Drawing, include_blocks: bool = True) -> list[LayerStat]:
    """Список слоёв с составом (сколько и каких сущностей на каждом)."""
    modelspace = document.modelspace()
    stats: dict[str, LayerStat] = {}

    def get(name: str, defined: bool = False) -> LayerStat:
        item = stats.get(name)
        if item is None:
            item = LayerStat(name=name, defined_in_table=defined)
            stats[name] = item
        return item

    for layer in document.layers:
        item = get(str(layer.dxf.name), defined=True)
        item.color = layer.get_color()
        item.linetype = str(layer.dxf.linetype)
        item.is_off = layer.is_off()
        item.is_frozen = layer.is_frozen()

    for entity in modelspace:
        get(str(entity.dxf.layer)).entity_counts[entity.dxftype()] += 1

    if include_blocks:
        for insert in modelspace.query("INSERT"):
            for entity, layer, _ in _iter_block_content(insert):
                get(layer).block_entity_counts[entity.dxftype()] += 1

    return sorted(stats.values(), key=lambda item: (-item.total, item.name))

def _virtual_block_entities(insert: Insert) -> list[DXFEntity]:
    """Сущности блока в координатах вставки. Нет определения — пустой список."""
    try:
        if insert.block() is None:
            return []
        return list(insert.virtual_entities())
    except Exception:
        logging.warning(
            "Не удалось развернуть блок %s (handle=%s, layer=%s)",
            insert.dxf.get("name", ""), insert.dxf.get("handle", ""), insert.dxf.get("layer", ""),
            exc_info=True,
        )
        return []


def _iter_block_content(
    insert: Insert,
    parent_layer: str | None = None,
    ancestors: frozenset[str] | None = None,
) -> Iterator[tuple[DXFEntity, str, tuple[str, ...]]]:
    max_insert_chain = 64
    """Рекурсивный обход INSERT"""
    name = str(insert.dxf.name)
    walked = ancestors if ancestors is not None else frozenset()

    if not name or name in walked:
        return
    if len(walked) >= max_insert_chain:
        return

    children = _virtual_block_entities(insert)
    if not children:
        return

    insert_layer = _resolve_layer(insert, parent_layer)
    block_path = (name,)
    next_ancestors = walked | {name}

    for child in children:
        if "PROXY" in child.dxftype():
            continue
        layer = _resolve_layer(child, insert_layer)
        if not isinstance(child, Insert):
            yield child, layer, block_path
            continue
        for item, item_layer, path in _iter_block_content(
            child, insert_layer, next_ancestors,
        ):
            yield item, item_layer, block_path + path
        yield child, layer, block_path


def _resolve_layer(entity: DXFEntity, parent_layer: str | None) -> str:
    """Слой "0" внутри блока означает слой вставки — как в AutoCAD."""
    layer = str(entity.dxf.layer)
    if parent_layer and normalize_name(layer) == "0":
        return parent_layer
    return layer

@dataclass
class LayerSelection:
    """Результат отбора: категория -> слои, плюс то, что не подошло."""

    by_category: dict[str, list[str]] = field(default_factory=dict)
    rejected: list[str] = field(default_factory=list)
    invented: list[str] = field(default_factory=list)
    unknown_categories: dict[str, list[str]] = field(default_factory=dict)
    model: str = ""

    @property
    def layers(self) -> list[str]:
        """Плоский список нужных слоёв — вход для функции 3."""
        return sorted({layer for layers in self.by_category.values() for layer in layers})

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "by_category": self.by_category,
            "rejected": self.rejected,
            "invented": self.invented,
            "unknown_categories": self.unknown_categories,
        }


def _build_prompt(layer_names: Sequence[str], hints: Mapping[str, str] | None = None) -> str:
    categories = "\n".join(f"- {c}: {d}" for c, d in TARGET_OBJECT_TYPES.items())
    quoted = ",\n".join(f"  {json.dumps(name, ensure_ascii=False)}" for name in layer_names)

    hint_block = ""
    if hints:
        hint_lines = [
            f"  {json.dumps(name, ensure_ascii=False)}: {hints[name]}"
            for name in layer_names
            if hints.get(name)
        ]
        if hint_lines:
            hint_block = (
                "\n\nСостав слоя — только подсказка, в JSON не копируй:\n"
                + "\n".join(hint_lines)
            )

    return (
        "Категории объектов площадки:\n"
        f"{categories}\n\n"
        f"Не относятся к площадке и должны быть отброшены: {EXCLUDE_HINT}.\n\n"
        "Имена слоёв из чертежа — JSON-массив точных строк:\n"
        f"[\n{quoted}\n]"
        f"{hint_block}\n\n"
        "Верни JSON: ключ — категория из списка выше, значение — массив "
        "имён слоёв этой категории. Правила:\n"
        "1. Копируй строку из массива целиком. Ведущие «1 », «2 », «!», «_» — "
        "часть имени AutoCAD, не номер пункта и не маркдаун. Не отрезай их.\n"
        "2. Слой указывай не более одного раза.\n"
        "3. Слои, которые не относятся ни к одной категории, не включай.\n"
        "4. Если подходящих слоёв нет, верни пустой объект {}.\n"
        "5. Префиксы xref «блок$0$», «подложка|», «output[1]_» — часть имени, не отрезай.\n"
        "6. Не придумывай и не сокращай имена. Не ставь запятую перед } или ].\n"
        "7. Не бери колодцы, вентиляторы, горизонтали, размеры, подписи улиц, интерьер.\n"
        'Пример ответа: {"pavement": ["1 ГП_УДС_Тротуары"], "green": ["1 ГП_Штриховки_газон"]}'
    )


def _resolve_layer_name(raw: str, allowed: Mapping[str, str]) -> str | None:
    """Сопоставляет имя из ответа LLM с реальным слоем.

    Модель часто отрезает номер листа («1 Граница участка» → «Граница участка»)
    или дописывает «состав». Это не выдуманное имя, если совпадение уникально.
    """
    cleaned = HINT_SUFFIX_RE.sub("", str(raw)).strip().strip("\"'")
    cleaned = re.sub(r"\s*состав\s*:.*$", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    key = normalize_name(cleaned)
    if key in allowed:
        return allowed[key]
    for allowed_key, original in sorted(allowed.items(), key=lambda item: -len(item[0])):
        if key.startswith(allowed_key + " ") or key.startswith(allowed_key + "["):
            return original

    stripped_key = SHEET_PREFIX_RE.sub("", key)
    hits: list[str] = []
    for allowed_key, original in allowed.items():
        stripped_allowed = SHEET_PREFIX_RE.sub("", allowed_key)
        if stripped_key == stripped_allowed or key == stripped_allowed:
            hits.append(original)
    unique = list(dict.fromkeys(hits))
    if len(unique) == 1:
        return unique[0]
    return _fuzzy_layer(key, allowed)


def _fuzzy_layer(key: str, allowed: Mapping[str, str]) -> str | None:
    """Хвост xref или опечатка дают слой только когда кандидат один.

    Полный путь остаётся идентичностью. Несколько хвостов — конфликт, не кратчайшее имя.
    """
    leaf = layer_leaf(key)
    if len(leaf) < 4:
        return None
    by_leaf: dict[str, list[str]] = {}
    for allowed_key, original in allowed.items():
        by_leaf.setdefault(layer_leaf(allowed_key), []).append(original)
    if leaf in by_leaf:
        names = list(dict.fromkeys(by_leaf[leaf]))
        if len(names) == 1:
            return names[0]
        _note("conflict", "ambiguous_layer_name", names)
        return None
    close = difflib.get_close_matches(leaf, list(by_leaf), n=3, cutoff=0.84)
    if len(close) == 1 and len(by_leaf[close[0]]) == 1:
        return by_leaf[close[0]][0]
    if close:
        found = [name for item in close for name in by_leaf[item]]
        _note("conflict", "ambiguous_layer_name", found)
    return None


_CHATGPT_URL = "https://api.openai.com/v1/responses"
_CHATGPT_LIMITS = {
    "subscription_sharing_usage_limit_exceeded",
    "subscription_sharing_usage_unavailable",
}
_CHATGPT_AUTH_CODES = {
    "invalid_api_key",
    "invalid_token",
    "invalid_grant",
    "insufficient_scope",
}
_CHATGPT_REASONS = {
    "invalid_api_key": "Ключ API не принят",
    "invalid_token": "Сессия ChatGPT недействительна. Войдите ещё раз",
    "invalid_grant": "Сессия ChatGPT отклонена. Войдите ещё раз",
    "subscription_sharing_user_not_eligible": "План ChatGPT недоступен для этого аккаунта",
    "insufficient_scope": "План ChatGPT не разрешает классификацию через аккаунт",
}


class ChatGPTRouteError(Exception):
    """Ошибка маршрута ChatGPT. fallback оставлен для разбора кода ответа."""

    def __init__(self, message: str, *, code: str, fallback: bool, status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.fallback = fallback
        self.status = status


class ChatGPTNeedChoice(Exception):
    """Аккаунт ChatGPT не ответил. Классификацию не продолжаем через API."""


def _resolved_api_key(explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    env_key = os.environ.get("LLM_API_KEY", "").strip()
    if env_key:
        return env_key
    return config.settings().llm_api_key


def _chatgpt_credentials() -> tuple[str, str]:
    token = os.environ.get("DWGREADER_CHATGPT_ACCESS_TOKEN", "").strip()
    model = os.environ.get("DWGREADER_CHATGPT_MODEL", "").strip()
    if token and model and model != "none":
        return token, model
    return "", ""


def _chatgpt_failure(code: str, status: int = 0) -> ChatGPTRouteError:
    if code in _CHATGPT_LIMITS:
        return ChatGPTRouteError(
            "Лимит плана ChatGPT исчерпан. Проверьте лимит на chatgpt.com/codex/settings/usage",
            code=code,
            fallback=False,
        )
    if code == "subscription_sharing_user_not_eligible":
        return ChatGPTRouteError(
            "План ChatGPT недоступен для этого аккаунта",
            code=code,
            fallback=True,
        )
    if code == "subscription_sharing_route_not_supported":
        return ChatGPTRouteError(
            "План ChatGPT принимает только POST /v1/responses",
            code=code,
            fallback=False,
        )
    fallback = status in {401, 403} or code in _CHATGPT_AUTH_CODES
    reason = _CHATGPT_REASONS.get(code) or (f"Ответ ChatGPT: HTTP {status}" if status else "Сессия ChatGPT недоступна")
    return ChatGPTRouteError(reason, code=code or f"http_{status}", fallback=fallback, status=status)


def _response_text_from_sse(lines: Iterable[str]) -> str:
    """Собирает текст Responses API. Успех только после response.completed."""
    event = "message"
    data_lines: list[str] = []
    parts: list[str] = []
    completed = False
    failed = ""

    def flush() -> None:
        nonlocal event, completed, failed
        if not data_lines:
            event = "message"
            return
        raw = "\n".join(data_lines)
        data_lines.clear()
        current = event
        event = "message"
        if raw == "[DONE]":
            return
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        kind = str(payload.get("type") or current)
        if kind == "response.output_text.delta":
            parts.append(str(payload.get("delta") or ""))
        elif kind == "response.output_text.done" and not parts:
            parts.append(str(payload.get("text") or ""))
        elif kind == "response.completed":
            completed = True
            response = payload.get("response") if isinstance(payload.get("response"), dict) else {}
            if not parts and isinstance(response.get("output_text"), str):
                parts.append(response["output_text"])
        elif kind in {"response.failed", "error"}:
            err = payload.get("error")
            if not isinstance(err, dict):
                response = payload.get("response") if isinstance(payload.get("response"), dict) else {}
                err = response.get("error") if isinstance(response.get("error"), dict) else {}
            failed = str(err.get("code") or err.get("type") or kind)

    for line in lines:
        text = line.rstrip("\r\n")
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
    if failed:
        raise _chatgpt_failure(failed)
    if not completed:
        raise ChatGPTRouteError("Ответ ChatGPT оборвался", code="stream_incomplete", fallback=False)
    return "".join(parts)


_CHATGPT_RETRY_CODES = {
    "stream_incomplete",
    "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_unavailable",
    "server_error",
}
_CHATGPT_RETRY_STATUS = {429, 500, 502, 503, 504}
_CHATGPT_NO_RETRY = {
    "subscription_sharing_usage_limit_exceeded",
    "subscription_sharing_user_not_eligible",
    "subscription_sharing_unsupported_capability",
    "subscription_sharing_route_not_supported",
    "subscription_sharing_invalid_user",
}


def _request_responses(system: str, user: str, model: str, token: str, timeout: float) -> str:
    """Повтор при обрыве, временной ошибке плана и HTTP 429/5xx. Лимит плана не повторяем."""
    delays = (0.5, 1.5)
    last: Exception | None = None
    for attempt in range(3):
        try:
            return _request_responses_once(system, user, model, token, timeout)
        except ChatGPTRouteError as error:
            last = error
            status_retry = error.status in _CHATGPT_RETRY_STATUS and error.code not in _CHATGPT_NO_RETRY
            if error.code not in _CHATGPT_RETRY_CODES and not status_retry:
                raise
            if attempt == 2:
                raise
        except ConnectionError as error:
            last = error
            if attempt == 2:
                raise
        time.sleep(delays[attempt])
    assert last is not None
    raise last


def _request_responses_once(system: str, user: str, model: str, token: str, timeout: float) -> str:
    payload = {
        "model": model,
        "instructions": system,
        "input": [{"role": "user", "content": user}],
        "store": False,
        "stream": True,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _CHATGPT_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {token}",
            "User-Agent": "DWGREADER/1.0",
        },
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", "replace")
        raise _chatgpt_failure(_chatgpt_error_code(raw), error.code) from None
    except _CONNECTION_ERRORS as error:
        raise ConnectionError(f"Нет соединения с api.openai.com: {error}") from error
    with response:
        lines = (raw.decode("utf-8", "replace") for raw in response)
        return _response_text_from_sse(lines)


def _chatgpt_error_code(raw: str) -> str:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "http_error"
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or "http_error")
    return "http_error"


def select_target_layers(
    layer_names: Sequence[str],
    hints: Mapping[str, str] | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    batch_size: int | None = None,
    timeout: float | None = None,
) -> LayerSelection:
    """
    Функция 2. Имена слоёв нужные нам слои по категориям через LLM.
    """
    cfg = config.settings()
    model = model or cfg.llm_model
    base_url = base_url or cfg.llm_base_url
    api_key = _resolved_api_key(api_key)
    batch_size = cfg.batch_size if batch_size is None else batch_size
    timeout = cfg.llm_timeout if timeout is None else timeout
    allowed = {normalize_name(name): name for name in layer_names}
    used: set[str] = set()
    force_api = os.environ.get("DWGREADER_FORCE_API") == "1"
    token, chatgpt_model = ("", "") if force_api else _chatgpt_credentials()
    use_chatgpt = bool(token)
    if use_chatgpt:
        selection = LayerSelection(model=chatgpt_model)
        _status("Классификация через план ChatGPT")
    else:
        selection = LayerSelection(model=model)
        _ensure_model_awake(model, base_url, api_key)
        _status("Классификация через API")

    def ask(system: str, user: str) -> str:
        return _ask_model(
            system, user,
            use_chatgpt=use_chatgpt,
            chatgpt_model=chatgpt_model,
            token=token,
            model=model,
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
        )

    for batch in _chunks(list(layer_names), batch_size):
        reply = ask(SYSTEM_PROMPT, _build_prompt(batch, hints))
        try:
            parsed = _parse_selection(reply)
        except ValueError:
            try:
                reply = ask(
                    SYSTEM_PROMPT,
                    _build_prompt(batch, hints)
                    + "\n\nОтвет — только JSON, без thinking, без пояснений и без висячих запятых.",
                )
                parsed = _parse_selection(reply)
            except ValueError as error:
                print(f"Пропуск пакета классификации ({len(batch)} слоёв): {error}")
                continue

        for category, layers in parsed.items():
            if category not in TARGET_OBJECT_TYPES:
                selection.unknown_categories.setdefault(category, []).extend(str(n) for n in layers)
                continue

            for name in layers:
                original = _resolve_layer_name(str(name), allowed)
                if original is None:
                    selection.invented.append(str(name))
                    continue
                if original in used:
                    continue
                used.add(original)
                selection.by_category.setdefault(category, []).append(original)

    for layers in selection.by_category.values():
        layers.sort()

    selection.rejected = sorted(set(layer_names) - used)
    return selection


def _ask_model(
    system: str,
    user: str,
    *,
    use_chatgpt: bool,
    chatgpt_model: str,
    token: str,
    model: str,
    base_url: str,
    api_key: str,
    timeout: float,
) -> str:
    """Тот же запрос, что у классификации слоёв: план ChatGPT или запасной API."""
    if use_chatgpt:
        try:
            return _request_responses(system, user, chatgpt_model, token, timeout)
        except ChatGPTRouteError as error:
            raise ChatGPTNeedChoice(str(error)) from error
        except ConnectionError as error:
            raise ChatGPTNeedChoice(f"Нет соединения с ChatGPT: {error}") from error
    return _request_chat_completion(
        system=system,
        user=user,
        model=model,
        base_url=base_url,
        api_key=api_key,
        timeout=timeout,
    )


def build_texture_prompt(layer_names: Sequence[str]) -> str:
    quoted = ",\n".join(f"  {json.dumps(name, ensure_ascii=False)}" for name in layer_names)
    return TEXTURE_INSTRUCTIONS.replace("__LAYERS__", quoted)


def _score_textures(data: dict[str, Any]) -> int:
    score = 0
    for key in data.values():
        if str(key).strip().lower() in (*SURFACE_TEXTURE_KEYS, "none"):
            score += 10
    return score


def _parse_texture_assignment(reply: str, allowed: Mapping[str, str]) -> dict[str, str]:
    """Имя слоя → ключ текстуры. none и неизвестные ключи отбрасываются."""
    cleaned = _repair_json_text(_strip_reasoning(reply))
    candidates = list(_iter_json_objects(cleaned))
    if not candidates:
        candidates = list(_iter_json_objects(_repair_json_text(reply)))
    if not candidates:
        raise ValueError(f"Модель вернула ответ без JSON:\n{reply[:500]}")
    data = max(candidates, key=_score_textures)
    if _score_textures(data) <= 0:
        raise ValueError(f"Модель не назвала текстуры:\n{reply[:500]}")
    assigned: dict[str, str] = {}
    for raw_name, raw_key in data.items():
        key = str(raw_key).strip().lower()
        if key not in SURFACE_TEXTURE_KEYS:
            continue
        original = _resolve_layer_name(str(raw_name), allowed)
        if original is None:
            continue
        assigned[original] = key
    return assigned


def resolve_saved_textures(
    saved: Mapping[str, str] | None,
    names: Sequence[str],
) -> tuple[dict[str, str], list[str], bool]:
    """Карта из разбора: пригодные ключи, слои без записи и был ли сам словарь.

    none уже ответ модели, такой слой повторно не спрашивается.
    """
    if saved is None:
        return {}, [], False
    usable: dict[str, str] = {}
    missing: list[str] = []
    for name in names:
        if name not in saved:
            missing.append(name)
            continue
        key = str(saved.get(name) or "").strip().lower()
        if key in SURFACE_TEXTURE_KEYS:
            usable[name] = key
    return usable, missing, True


def assign_surface_textures(
    layer_names: Sequence[str],
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    batch_size: int | None = None,
    timeout: float | None = None,
) -> dict[str, str]:
    """Сопоставляет имя слоя с текстурой тем же каналом, что и классификацию."""
    cfg = config.settings()
    model = model or cfg.llm_model
    base_url = base_url or cfg.llm_base_url
    api_key = _resolved_api_key(api_key)
    batch_size = cfg.batch_size if batch_size is None else batch_size
    timeout = cfg.llm_timeout if timeout is None else timeout
    force_api = os.environ.get("DWGREADER_FORCE_API") == "1"
    token, chatgpt_model = ("", "") if force_api else _chatgpt_credentials()
    use_chatgpt = bool(token)
    if use_chatgpt:
        _status("Текстуры через план ChatGPT")
    else:
        _ensure_model_awake(model, base_url, api_key)
        _status("Текстуры через API")
    allowed = {normalize_name(name): name for name in layer_names}
    assigned: dict[str, str] = {}
    for batch in _chunks(list(layer_names), batch_size):
        prompt = build_texture_prompt(batch)
        reply = _ask_model(
            TEXTURE_SYSTEM_PROMPT, prompt,
            use_chatgpt=use_chatgpt, chatgpt_model=chatgpt_model, token=token,
            model=model, base_url=base_url, api_key=api_key, timeout=timeout,
        )
        try:
            parsed = _parse_texture_assignment(reply, allowed)
        except ValueError:
            try:
                reply = _ask_model(
                    TEXTURE_SYSTEM_PROMPT,
                    prompt + "\n\nОтвет — только JSON, без пояснений и без висячих запятых.",
                    use_chatgpt=use_chatgpt, chatgpt_model=chatgpt_model, token=token,
                    model=model, base_url=base_url, api_key=api_key, timeout=timeout,
                )
                parsed = _parse_texture_assignment(reply, allowed)
            except ValueError as error:
                print(f"Пропуск пакета текстур ({len(batch)} слоёв): {error}")
                continue
        assigned.update(parsed)
    return assigned


def _message_text(message: Mapping[str, Any] | None) -> str:
    """Собирает текст из content / reasoning"""
    if not message:
        return ""

    chunks: list[str] = []
    for key in ("content", "reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            chunks.append(value)
        elif isinstance(value, list):
            for part in value:
                if isinstance(part, dict):
                    text = part.get("text") or part.get("content") or ""
                    if text:
                        chunks.append(str(text))
                elif part:
                    chunks.append(str(part))
    return "\n".join(chunks)


def _strip_reasoning(text: str) -> str:
    """Убирает thinking-каналы"""
    if CHANNEL_FINAL_RE.search(text):
        text = CHANNEL_FINAL_RE.split(text, maxsplit=1)[-1]
    text = THINK_BLOCK_RE.sub("", text)
    text = re.sub(r"<\|[^|>]+\|>", " ", text)
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE)
    return text.strip()


def _repair_json_text(text: str) -> str:
    """Чинит типичный JSON от LLM: висячие запятые перед } и ]."""
    return re.sub(r",\s*([}\]])", r"\1", text)


def _iter_json_objects(text: str) -> Iterator[dict[str, Any]]:
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start < 0:
            return
        chunk = text[start:]
        try:
            data, consumed = decoder.raw_decode(chunk)
        except json.JSONDecodeError:
            try:
                data, consumed = decoder.raw_decode(_repair_json_text(chunk))
            except json.JSONDecodeError:
                index = start + 1
                continue
        if isinstance(data, dict):
            yield data
        index = start + max(consumed, 1)


def _score_selection(data: dict[str, Any]) -> int:
    score = 0
    for category, layers in data.items():
        if category not in TARGET_OBJECT_TYPES:
            continue
        if isinstance(layers, str):
            layers = [layers]
        if isinstance(layers, list):
            score += 10 + len(layers)
    return score


def _parse_selection(reply: str) -> dict[str, list[str]]:
    """Достаёт JSON из ответа модели, даже если вокруг thinking-теги."""
    cleaned = _repair_json_text(_strip_reasoning(reply))
    candidates = list(_iter_json_objects(cleaned))
    if not candidates:
        candidates = list(_iter_json_objects(_repair_json_text(reply)))
    if not candidates:
        raise ValueError(f"Модель вернула ответ без JSON:\n{reply[:500]}")

    data = max(candidates, key=_score_selection)
    result: dict[str, list[str]] = {}
    for category, layers in data.items():
        if isinstance(layers, str):
            layers = [layers]
        if not isinstance(layers, list):
            continue
        result[str(category)] = [str(layer) for layer in layers]
    return result


# Спящий воркер роутера молчит 2–5 минут и поднимается от запроса, как модель на Hugging Face.
_MODEL_WAKE_BUDGET_S = 360.0
_MODEL_PROBE_TIMEOUT_S = 25.0
_CONNECTION_ERRORS = (
    http.client.RemoteDisconnected, ConnectionError, TimeoutError,
    urllib.error.URLError, OSError,
)


def _status(text: str) -> None:
    """Строка для панели Blender. Остальной журнал туда не попадает."""
    print(f"STATUS={text}", flush=True)


def _llm_headers(api_key: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "DWGREADER/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _llm_ssl_context() -> ssl.SSLContext:
    """TLS 1.2. OpenSSL 3.5 в Blender 5.2 на TLS 1.3 рвёт ответ роутера."""
    context = ssl.create_default_context()
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """HTTPS по IPv4. На macOS IPv6 до роутера часто рвётся без ответа."""

    def connect(self) -> None:
        port = self.port or 443
        infos = socket.getaddrinfo(self.host, port, socket.AF_INET, socket.SOCK_STREAM)
        last_error: OSError | None = None
        for family, socktype, proto, _canon, address in infos:
            sock = socket.socket(family, socktype, proto)
            if self.timeout is not None:
                sock.settimeout(self.timeout)
            try:
                sock.connect(address)
            except OSError as error:
                sock.close()
                last_error = error
                continue
            context = self._context or _llm_ssl_context()
            self.sock = context.wrap_socket(sock, server_hostname=self.host)
            return
        raise last_error or OSError(f"Нет IPv4-адреса для {self.host}")


class _RouterHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self) -> None:
        super().__init__(context=_llm_ssl_context())

    def https_open(self, req):
        # Python 3.12 передаёт только context, 3.11 ещё и check_hostname.
        kwargs: dict[str, Any] = {"context": self._context}
        if hasattr(self, "_check_hostname"):
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(_IPv4HTTPSConnection, req, **kwargs)


def _open_json(url: str, body: bytes, headers: dict[str, str], timeout: float):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_RouterHTTPSHandler())
    return opener.open(request, timeout=timeout)


def _decode_curl_body(url: str, raw: bytes) -> dict[str, Any]:
    payload, _, status_raw = raw.rpartition(b"\n")
    try:
        status = int(status_raw.decode("ascii").strip())
    except ValueError:
        payload = raw
        status = 200
    if status >= 400:
        raise urllib.error.HTTPError(url, status, payload.decode("utf-8", "replace")[:300], hdrs=None, fp=None)
    return json.loads(payload.decode("utf-8"))


def _post_json_curl(url: str, body: bytes, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    """Запасной POST через curl. Обходит OpenSSL, встроенный в Blender."""
    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl")
    command = [
        curl, "-4", "--http1.1", "--tls-max", "1.2", "-sS",
        "--max-time", str(max(1, int(timeout))),
        "-X", "POST", url, "--data-binary", "@-",
        "-w", "\n%{http_code}",
    ]
    for key, value in headers.items():
        command.extend(["-H", f"{key}: {value}"])
    completed = subprocess.run(
        command, input=body, capture_output=True, timeout=timeout + 5, check=False,
    )
    raw = completed.stdout
    if raw.lstrip().startswith(b"{") or raw.lstrip().startswith(b"["):
        try:
            return _decode_curl_body(url, raw)
        except (json.JSONDecodeError, urllib.error.HTTPError):
            if completed.returncode == 0:
                raise
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()[:400]
        raise ConnectionError(detail or f"curl завершился с кодом {completed.returncode}")
    return _decode_curl_body(url, raw)


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    """Один POST JSON по IPv4 и TLS 1.2. При обрыве соединения пробует curl."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        response = _open_json(url, body, headers, timeout)
        with response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError:
        raise
    except _CONNECTION_ERRORS as error:
        try:
            return _post_json_curl(url, body, headers, timeout)
        except urllib.error.HTTPError:
            raise
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as curl_error:
            raise ConnectionError(
                f"Не удалось обратиться к модели по адресу {url}: {error}\n"
                "Проверьте адрес LLM_BASE_URL и доступность сервера."
            ) from curl_error


def _ensure_model_awake(model: str, base_url: str, api_key: str) -> None:
    """Ждёт, пока спящая модель поднимется. Короткий запрос будит воркер, панель показывает время."""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = _llm_headers(api_key)
    probe = {
        "model": model,
        "messages": [{"role": "user", "content": "ok"}],
        "max_tokens": 1,
        "temperature": 0.0,
        "stream": False,
    }
    body = json.dumps(probe).encode("utf-8")
    _status("Проверка доступности модели...")
    started = time.monotonic()
    deadline = started + _MODEL_WAKE_BUDGET_S
    last_error: Exception | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            response = _open_json(url, body, headers, min(_MODEL_PROBE_TIMEOUT_S, remaining))
            with response:
                response.read()
        except urllib.error.HTTPError:
            _status("Модель запущена. Классификация слоёв")
            return
        except _CONNECTION_ERRORS as error:
            last_error = error
        else:
            _status("Модель запущена. Классификация слоёв")
            return
        if time.monotonic() >= deadline:
            break
        elapsed = int(time.monotonic() - started)
        minutes, seconds = divmod(elapsed, 60)
        _status(f"Модель спит, ждём запуска: {minutes}:{seconds:02d}. Обычно 2–5 мин")
        time.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
    raise ConnectionError(
        f"Модель не поднялась за 6 минут: {last_error}. Обычно запуск занимает 2–5 минут."
    )


def _request_chat_completion(
    system: str, user: str, model: str,
    base_url: str | None = None, api_key: str | None = None, timeout: float | None = None,
) -> str:
    """Один запрос к OpenAI-совместимому API. Возвращает текст ответа."""
    cfg = config.settings()
    base_url = cfg.llm_base_url if base_url is None else base_url
    api_key = _resolved_api_key(api_key)
    timeout = cfg.llm_timeout if timeout is None else timeout
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.0,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    headers = _llm_headers(api_key)

    try:
        data = _post_json(url, payload, headers, timeout)
    except urllib.error.HTTPError as error:
        # Старые серверы не принимают response_format — повторяем без него.
        if error.code in {400, 422} and "response_format" in payload:
            payload.pop("response_format", None)
            try:
                data = _post_json(url, payload, headers, timeout)
            except urllib.error.HTTPError as again:
                raise ConnectionError(
                    f"Не удалось обратиться к модели по адресу {url}: {again}\n"
                    "Проверьте адрес LLM_BASE_URL и имя модели."
                ) from again
        else:
            raise ConnectionError(
                f"Не удалось обратиться к модели по адресу {url}: {error}\n"
                "Проверьте адрес LLM_BASE_URL и имя модели."
            ) from error

    choice = data["choices"][0]
    text = _message_text(choice.get("message"))
    if not text.strip():
        text = str(choice.get("text") or "")
    return text


def _chunks(items: list[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(items), max(1, size)):
        yield items[start:start + size]


# ФУНКЦИЯ 3.


@dataclass
class Shape:
    layer: str
    dxftype: str
    kind: str
    vertices: list[tuple[float, float, float]] = field(default_factory=list)
    holes: list[list[tuple[float, float, float]]] = field(default_factory=list)
    closed: bool = False
    handle: str = ""
    block_path: tuple[str, ...] = ()
    properties: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer, "dxftype": self.dxftype, "kind": self.kind,
            "closed": self.closed, "handle": self.handle,
            "block_path": list(self.block_path),
            "vertices": [list(p) for p in self.vertices],
            "holes": [[list(p) for p in hole] for hole in self.holes],
            "properties": self.properties,
        }


def read_layer_geometry(
    document: Drawing,
    layer_names: Iterable[str],
    include_blocks: bool = True,
) -> list[Shape]:
    modelspace = document.modelspace()

    wanted = {normalize_name(name) for name in layer_names}
    scale = drawing_to_meters(document)

    shapes: list[Shape] = []

    for entity in modelspace:
        layer = str(entity.dxf.layer)
        if normalize_name(layer) in wanted:
            shapes.extend(_entity_shapes(entity, layer, scale, ()))

        if not include_blocks or not isinstance(entity, Insert):
            continue

        for child, child_layer, block_path in _iter_block_content(entity):
            if normalize_name(child_layer) in wanted:
                shapes.extend(_entity_shapes(child, child_layer, scale, block_path))

    return shapes


def _entity_shapes(
    entity: DXFEntity, layer: str, scale: float, block_path: tuple[str, ...],
) -> list[Shape]:
    """Переводит одну сущность DXF в набор Shape. Неподходящие -> []."""
    entity_type = entity.dxftype()
    handle = str(entity.dxf.get("handle", "") or "")

    def make(kind: str, **kwargs: Any) -> Shape:
        return Shape(layer=layer, dxftype=entity_type, kind=kind, handle=handle,
                     block_path=block_path, **kwargs)

    if entity_type == "INSERT":
        return [make(
            "point", vertices=[_scaled_point(entity.dxf.insert, scale)],
            properties={
                "block_name": str(entity.dxf.name),
                "rotation_deg": round(float(entity.dxf.rotation), 4),
                "scale_x": round(float(entity.dxf.xscale), 6),
                "scale_y": round(float(entity.dxf.yscale), 6),
                "attributes": {str(a.dxf.tag): str(a.dxf.text) for a in entity.attribs},
            },
        )]

    if entity_type == "POINT":
        return [make("point", vertices=[_scaled_point(entity.dxf.location, scale)])]

    if entity_type in TEXT_TYPES:
        text = entity.plain_text() if entity_type == "MTEXT" else str(entity.dxf.text)
        return [make("text", vertices=[_scaled_point(entity.dxf.insert, scale)], properties={"text": text})]

    if entity_type in FILL_TYPES:
        return [
            make("polygon", vertices=outer, holes=holes, closed=True, properties={
                "pattern_name": str(entity.dxf.get("pattern_name", "")),
                "solid_fill": bool(entity.dxf.get("solid_fill", 0)),
                "hatch_style": int(entity.dxf.get("hatch_style", 0)),
            })
            for outer, holes in _hatch_rings(entity, scale)
        ]

    if entity_type in QUAD_TYPES:
        corners = _quad_corners(entity, scale)
        return [make("polygon", vertices=corners, closed=True)] if len(corners) >= 3 else []

    if entity_type in CURVE_TYPES:
        return [
            make("polygon" if closed else "polyline", vertices=points, closed=closed)
            for points, closed in _flattened_paths(entity, scale)
        ]

    return []


def _scaled_point(point: Any, scale: float) -> tuple[float, float, float]:
    return (
        round(float(point.x) * scale, 4),
        round(float(point.y) * scale, 4),
        round(float(getattr(point, "z", 0.0)) * scale, 4),
    )


def _flattening_distance(scale: float) -> float:
    distance = config.settings().flattening_distance_m
    return distance / scale if scale else distance


def _path_vertices(path: ezpath.Path, scale: float) -> list[tuple[float, float, float]]:
    points: list[tuple[float, float, float]] = []
    for vertex in path.flattening(_flattening_distance(scale)):
        point = _scaled_point(vertex, scale)
        if not points or point != points[-1]:
            points.append(point)
    return points


def _close_ring(points: list[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    """Убирает дублирующую замыкающую точку."""
    if len(points) > 1 and points[0] == points[-1]:
        return points[:-1]
    return points


def _flattened_paths(
    entity: DXFEntity, scale: float,
) -> list[tuple[list[tuple[float, float, float]], bool]]:
    """Кривая спрямлённые контуры в мировых координатах."""
    if entity.dxftype() == "POLYLINE" and (entity.is_polygon_mesh or entity.is_poly_face_mesh):
        return []

    explicit_closed = _entity_is_closed(entity)
    result = []

    for sub_path in ezpath.make_path(entity).sub_paths():
        points = _path_vertices(sub_path, scale)
        closed = bool(sub_path.is_closed) or explicit_closed
        if closed:
            points = _close_ring(points)
        if len(points) < 2:
            continue
        result.append((points, closed))

    return result


def _entity_is_closed(entity: DXFEntity) -> bool:
    entity_type = entity.dxftype()
    if entity_type == "LWPOLYLINE":
        return bool(entity.closed)
    if entity_type == "POLYLINE":
        return bool(entity.is_closed)
    if entity_type in {"CIRCLE", "ELLIPSE"}:
        return True
    return False


def _fill_rings(
    entity: DXFEntity, scale: float,
) -> list[tuple[list[tuple[float, float, float]], list[list[tuple[float, float, float]]]]]:
    """Контуры площади: HATCH, SOLID/TRACE/3DFACE, замкнутая полилиния."""
    entity_type = entity.dxftype()
    if entity_type in FILL_TYPES:
        return _hatch_rings(entity, scale)
    if entity_type in QUAD_TYPES:
        corners = _quad_corners(entity, scale)
        return [(corners, [])] if len(corners) >= 3 else []
    if entity_type in {"LWPOLYLINE", "POLYLINE"}:
        rings: list[tuple[list[tuple[float, float, float]], list[list[tuple[float, float, float]]]]] = []
        for points, closed in _flattened_paths(entity, scale):
            if closed and len(points) >= 3:
                rings.append((points, []))
        return rings
    return []


def _hatch_rings(
    entity: DXFEntity, scale: float,
) -> list[tuple[list[tuple[float, float, float]], list[list[tuple[float, float, float]]]]]:
    paths = [sub_path for boundary in ezpath.from_hatch(entity) for sub_path in boundary.sub_paths()]
    if not paths:
        return []

    ignore_holes = int(entity.dxf.get("hatch_style", 0)) == 2
    result = []

    for exterior, holes in _walk_polygon_structure(ezpath.make_polygon_structure(paths), ignore_holes):
        outer = _close_ring(_path_vertices(exterior, scale))
        if len(outer) < 3:
            continue

        rings = []
        for hole in holes:
            ring = _close_ring(_path_vertices(hole, scale))
            if len(ring) >= 3:
                rings.append(ring)

        result.append((outer, rings))

    return result


def _walk_polygon_structure(node: Any, ignore_holes: bool) -> Iterator[tuple[ezpath.Path, list[ezpath.Path]]]:
    """
    Разбирает вложенность контуров ezdxf на пары (внешний, отверстия).
    """
    if not isinstance(node, (list, tuple)):
        yield node, []
        return
    if not node:
        return

    exterior = node[0]
    if isinstance(exterior, (list, tuple)):
        for child in node:
            yield from _walk_polygon_structure(child, ignore_holes)
        return

    holes: list[ezpath.Path] = []
    islands: list[Any] = []

    for child in node[1:]:
        if isinstance(child, (list, tuple)):
            if not child:
                continue
            holes.append(child[0])
            islands.extend(child[1:])
        else:
            holes.append(child)

    yield exterior, ([] if ignore_holes else holes)

    if not ignore_holes:
        for island in islands:
            yield from _walk_polygon_structure(island, ignore_holes)


def _quad_corners(entity: DXFEntity, scale: float) -> list[tuple[float, float, float]]:
    """SOLID, TRACE, 3DFACE: четыре точки в порядке обхода контура."""
    corners: list[tuple[float, float, float]] = []
    for name in ("vtx0", "vtx1", "vtx3", "vtx2"):
        if entity.dxf.hasattr(name):
            point = _scaled_point(entity.dxf.get(name), scale)
            if not corners or point != corners[-1]:
                corners.append(point)
    return _close_ring(corners)


def shapes_to_json(shapes: Sequence[Shape], path: str | Path, source: str = "") -> Path:
    """Сохраняет геометрию в JSON для передачи между шагами конвейера."""
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "source": source, "units": "meters", "count": len(shapes),
        "shapes": [shape.to_dict() for shape in shapes],
    }

    with output.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=1)

    return output


# ФУНКЦИЯ 4.


_BROAD_NAME_TOKENS = ("ЗАЛИВ", "ЗАПОЛН", "ПЛОЩАДК", "GRID", "TABLE", "C-ROAD-")


def broad_name_candidates(name: str) -> list[str]:
    """Широкие слова — повод посмотреть слой, не повод удалить его или назначить здание."""
    text = layer_leaf(name)
    return [token for token in _BROAD_NAME_TOKENS if token in text]


def infer_layer_category(name: str) -> str | None:
    """Подсказка профиля по хвосту имени. Несколько материалов сразу — не выбор первого."""
    if is_junk_layer(name):
        return None
    text = layer_leaf(name)
    found: list[str] = []
    for category, tokens in LAYER_CATEGORY_HINTS:
        if any(token in text for token in tokens):
            found.append(category)
    unique = list(dict.fromkeys(found))
    if len(unique) == 1:
        return unique[0]
    if len(unique) > 1:
        _note("conflict", "several_materials", [name, *unique])
    return None


def refine_layer_groups(
    by_category: Mapping[str, Sequence[str]],
    all_layers: Sequence[str] | None = None,
    totals: Mapping[str, int] | None = None,
) -> dict[str, list[str]]:
    """Сохраняет тип, который прислала модель. По имени дополняются только слои без типа."""
    catalog = list(all_layers or ())
    for names in by_category.values():
        catalog.extend(str(name) for name in names)
    hidden = hidden_sheet_copies(catalog, totals)
    refined: dict[str, list[str]] = {}
    seen: set[str] = set()
    for category, names in by_category.items():
        mapped = category if category in TARGET_OBJECT_TYPES else ""
        for name in names:
            if name in seen or name in hidden or not mapped:
                continue
            seen.add(name)
            guessed = resolve_ground_category(name, mapped)
            if guessed:
                refined.setdefault(guessed, []).append(name)
    for name in all_layers or ():
        if name in seen or name in hidden or is_junk_layer(name):
            continue
        guessed = resolve_ground_category(name, infer_layer_category(name))
        if guessed:
            seen.add(name)
            refined.setdefault(guessed, []).append(name)
    return {key: sorted(value) for key, value in refined.items() if value}


def _category_for_layer(layer: str, layer_to_category: Mapping[str, str]) -> str | None:
    key = normalize_name(layer)
    stored = layer_to_category.get(key)
    if stored is None:
        stored = infer_layer_category(layer) or layer_to_category.get(layer_leaf(layer))
    return resolve_ground_category(layer, stored)


@dataclass
class HatchPiece:
    """Одна заливка HATCH после спрямления контуров."""

    category: str
    layer: str
    vertices: list[tuple[float, float, float]]
    holes: list[list[tuple[float, float, float]]] = field(default_factory=list)
    handle: str = ""
    block_path: tuple[str, ...] = ()
    host_id: str = ""

    @property
    def from_block(self) -> bool:
        return bool(self.block_path)


def extract_classified_hatches(
    document: Drawing,
    by_category: Mapping[str, Sequence[str]],
    include_blocks: bool = True,
    lock_groups: bool = False,
) -> list[HatchPiece]:
    """Собирает заливки слоёв из групп, включая геометрию внутри INSERT.
    Если вставка стоит на выбранном слое (типично здание-блок), берём и те HATCH
    внутри блока, чей собственный слой в группы не входил — иначе заливка пропадает.
    Слой заливки, если он сам классифицирован, важнее слоя вставки.
    SOLID-HATCH на слое 0 внутри контура стен относится к зданию.
    lock_groups берёт только переданные имена: подсказки по хвосту слоя больше ничего не добавляют.
    """
    if lock_groups:
        groups = {
            category: list(names)
            for category, names in by_category.items()
            if _is_drawable_category(category) and names
        }
        layer_to_category = {
            normalize_name(name): category
            for category, names in groups.items()
            for name in names
        }

        def category_of(layer: str) -> str | None:
            return resolve_ground_category(layer, layer_to_category.get(normalize_name(layer)))
    else:
        all_names = [str(layer.dxf.name) for layer in document.layers]
        groups = refine_layer_groups(by_category, all_names)
        layer_to_category = {}
        for category, names in groups.items():
            for name in names:
                layer_to_category[normalize_name(name)] = category
                layer_to_category.setdefault(layer_leaf(name), category)

        def category_of(layer: str) -> str | None:
            return _category_for_layer(layer, layer_to_category)
    scale = drawing_to_meters(document)
    pieces: list[HatchPiece] = []
    orphans: list[tuple[DXFEntity, str, tuple[str, ...]]] = []

    def emit(
        entity: DXFEntity,
        layer: str,
        category: str,
        block_path: tuple[str, ...],
        host_id: str,
    ) -> None:
        handle = str(entity.dxf.get("handle", "") or "")
        for outer, holes in _fill_rings(entity, scale):
            pieces.append(HatchPiece(
                category=category,
                layer=layer,
                vertices=outer,
                holes=holes,
                handle=handle,
                block_path=block_path,
                host_id=host_id,
            ))

    def consider(
        entity: DXFEntity,
        layer: str,
        chosen: str | None,
        block_path: tuple[str, ...],
        host_id: str,
    ) -> None:
        entity_type = entity.dxftype()
        if entity_type in FILL_TYPES:
            if chosen:
                emit(entity, layer, chosen, block_path, host_id)
            elif (
                is_generic_block_layer(layer)
                and not is_junk_layer(layer)
                and bool(entity.dxf.get("solid_fill", 0))
            ):
                orphans.append((entity, layer, block_path))
            return
        if chosen is None:
            return
        if entity_type in QUAD_TYPES:
            emit(entity, layer, chosen, block_path, host_id)
            return
        if (
            entity_type in {"LWPOLYLINE", "POLYLINE"}
            and _entity_is_closed(entity)
            and is_area_polyline_layer(layer, chosen)
        ):
            emit(entity, layer, chosen, block_path, host_id)

    for entity in document.modelspace():
        layer = str(entity.dxf.layer)
        category = category_of(layer)
        consider(entity, layer, category, (), "")

        if not include_blocks or not isinstance(entity, Insert):
            continue

        for child, child_layer, block_path in _iter_block_content(entity):
            chosen = category_of(child_layer)
            if (
                chosen is None
                and category
                and is_generic_block_layer(child_layer)
                and not is_junk_layer(child_layer)
            ):
                chosen = category
            host_id = str(entity.dxf.get("handle", "") or "")
            consider(child, child_layer, chosen, block_path, host_id)

    _assign_generic_fills_to_buildings(pieces, orphans, scale)
    return pieces


def _category_lookup(
    by_category: Mapping[str, Sequence[str]],
    lock_groups: bool,
    document: Drawing | None,
    match_leaf: bool = False,
    known_layers: Sequence[str] | None = None,
):
    """Имя слоя → категория. При lock_groups подсказки по хвосту имени не добавляют слои.

    match_leaf захватывает xref и копию «_Ном._пера» с тем же хвостом.
    Подтверждённый список слоёв передаёт match_leaf=False: строится только отмеченное имя.
    """
    if lock_groups:
        exact: dict[str, str] = {}
        leaves: dict[str, str] = {}
        for category, names in by_category.items():
            if not _is_drawable_category(category):
                continue
            for name in names:
                exact[normalize_name(name)] = category
                if match_leaf:
                    leaves.setdefault(layer_leaf(name), category)

        def category_of(layer: str) -> str | None:
            found = exact.get(normalize_name(layer))
            if found is None and match_leaf:
                found = leaves.get(layer_leaf(layer))
            return resolve_ground_category(layer, found)

        layer_to_category = dict(exact)
        if match_leaf:
            names = list(known_layers) if known_layers is not None else [
                str(layer.dxf.name) for layer in document.layers
            ] if document is not None else []
            for name in names:
                category = category_of(name)
                if category:
                    layer_to_category[normalize_name(name)] = category
        return category_of, layer_to_category

    if known_layers is not None:
        all_names = list(known_layers)
    elif document is not None:
        all_names = [str(layer.dxf.name) for layer in document.layers]
    else:
        all_names = []
    groups = refine_layer_groups(by_category, all_names)
    layer_to_category: dict[str, str] = {}
    for category, names in groups.items():
        for name in names:
            layer_to_category[normalize_name(name)] = category
            layer_to_category.setdefault(layer_leaf(name), category)

    def category_of(layer: str) -> str | None:
        return _category_for_layer(layer, layer_to_category)

    return category_of, layer_to_category


def _curve_pieces_from_segments(
    segments: list[tuple[tuple[float, float], tuple[float, float], str]],
    category_of,
    layer_to_category: Mapping[str, str],
) -> tuple[list[HatchPiece], int]:
    """Те же грани, что и при чтении чертежа. Сегменты могут прийти из сохранённого разбора."""
    if not segments:
        return [], 0
    skipped = 0
    cfg = config.settings()
    snap_tolerance = max(float(cfg.contour_snap_tolerance_m), 0.0)
    arrangement_mode = str(cfg.contour_arrangement_mode or "layer")
    segment_groups: list[list[tuple[tuple[float, float], tuple[float, float], str]]]
    if arrangement_mode == "combined":
        segment_groups = [segments]
    else:
        by_layer: dict[str, list[tuple[tuple[float, float], tuple[float, float], str]]] = {}
        for segment in segments:
            by_layer.setdefault(normalize_name(segment[2]), []).append(segment)
        segment_groups = list(by_layer.values())
    faces = [
        face
        for group in segment_groups
        for face in bounded_faces(group, snap_tolerance)
    ]
    minimum = config.settings().min_arrangement_area_m2
    max_span = config.settings().max_contour_span_m
    found: list[HatchPiece] = []
    for outer, holes, lengths in faces:
        layer = _layer_by_boundary(lengths, layer_to_category)
        category = category_of(layer) if layer else None
        if not layer or not category or category == "fence":
            continue
        if _path_span(outer) > max_span:
            skipped += 1
            _note("geometry_error", "contour_span_exceeded", [layer])
            continue
        ring = [(point[0], point[1], 0.0) for point in outer]
        if len(ring) < 3:
            continue
        hole_rings = [[(point[0], point[1], 0.0) for point in hole] for hole in holes]
        polygon = ShapelyPolygon(
            [(point[0], point[1]) for point in ring],
            [[(point[0], point[1]) for point in hole] for hole in hole_rings],
        )
        if polygon.area < minimum:
            continue
        found.append(HatchPiece(category=category, layer=layer, vertices=ring, holes=hole_rings))

    # Ограждение обычно является открытой линией и не создаёт bounded face.
    # Сохраняем его узкой полосой, чтобы оно не исчезало и блокировало зоны безопасности.
    fence_width = max(float(getattr(cfg, "fence_width_m", 0.20)), 0.0)
    if fence_width > 0.0 and not bool(getattr(cfg, "omit_fences", False)):
        for start, end, layer in segments:
            if category_of(layer) != "fence" or start == end:
                continue
            strip = LineString([start, end]).buffer(fence_width * 0.5, cap_style=2, join_style=2)
            for polygon in _iter_shapely_polygons(strip):
                if polygon.area <= 0.0:
                    continue
                ring = [(float(x), float(y), 0.0) for x, y in list(polygon.exterior.coords)[:-1]]
                holes = [
                    [(float(x), float(y), 0.0) for x, y in list(hole.coords)[:-1]]
                    for hole in polygon.interiors
                ]
                found.append(HatchPiece(category="fence", layer=layer, vertices=ring, holes=holes))
    return found, skipped


def _fill_contour_piece(
    category: str,
    layer: str,
    outer: Sequence[Sequence[float]],
    holes: Sequence[Sequence[Sequence[float]]],
    max_span: float,
    minimum: float,
    handle: str = "",
    block_path: tuple[str, ...] = (),
) -> HatchPiece | None:
    """Граница заливки как готовый полигон контурной сборки. Дырки остаются дырками."""
    ring = _ring_xyz(outer)
    if len(ring) < 3 or _path_span(ring) > max_span:
        return None
    hole_rings = []
    for hole in holes:
        hole_ring = _ring_xyz(hole)
        if len(hole_ring) >= 3 and _path_span(hole_ring) <= max_span:
            hole_rings.append(hole_ring)
    try:
        polygon = ShapelyPolygon(
            [(point[0], point[1]) for point in ring],
            [[(point[0], point[1]) for point in hole] for hole in hole_rings],
        )
    except Exception:
        return None
    if polygon.is_empty or polygon.area < minimum:
        return None
    return HatchPiece(category, layer, ring, hole_rings, handle, block_path)


def extract_curve_pieces(
    document: Drawing,
    by_category: Mapping[str, Sequence[str]],
    include_blocks: bool = True,
    lock_groups: bool = False,
    fill_boundary_layers: Sequence[str] | None = None,
) -> list[HatchPiece]:
    """Замкнутые грани из контуров выбранных слоёв.

    fill_boundary_layers — слои, которые рисуются именно контурами.
    Для них граница штриховки добавляется к линиям, если включена галочка.
    """
    category_of, layer_to_category = _category_lookup(
        by_category, lock_groups, document, match_leaf=not lock_groups,
    )
    extract_curve_pieces.diagnostics = _begin_run()
    scale = drawing_to_meters(document)
    max_span = config.settings().max_contour_span_m
    site_segments: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    plant_segments: list[tuple[tuple[float, float], tuple[float, float], str]] = []
    fill_contours: list[HatchPiece] = []
    skipped_frames = 0
    minimum = config.settings().min_arrangement_area_m2
    boundary_layers = {normalize_name(name) for name in (fill_boundary_layers or ())}

    def take(entity: DXFEntity, layer: str) -> None:
        nonlocal skipped_frames
        category = category_of(layer)
        if category is None or entity.dxftype() not in CURVE_TYPES:
            return
        bucket = plant_segments if _is_overlay(category, layer) else site_segments
        for points, closed in _flattened_paths(entity, scale):
            if len(points) < 2:
                continue
            if _path_span(points) > max_span:
                skipped_frames += 1
                _note("geometry_error", "contour_span_exceeded", [layer])
                continue
            pairs = list(zip(points, points[1:]))
            if closed and len(points) >= 3:
                pairs.append((points[-1], points[0]))
            for start, end in pairs:
                bucket.append(((start[0], start[1]), (end[0], end[1]), layer))

    def take_fill_boundary(entity: DXFEntity, layer: str) -> None:
        nonlocal skipped_frames
        if not config.settings().contour_from_fills or normalize_name(layer) not in boundary_layers:
            return
        category = category_of(layer)
        entity_type = entity.dxftype()
        if category is None or (entity_type not in FILL_TYPES and entity_type not in QUAD_TYPES):
            return
        handle = str(entity.dxf.get("handle", "") or "")
        for outer, holes in _fill_rings(entity, scale):
            if _path_span(outer) > max_span:
                skipped_frames += 1
                _note("geometry_error", "contour_span_exceeded", [layer])
                continue
            piece = _fill_contour_piece(category, layer, outer, holes, max_span, minimum, handle)
            if piece is not None:
                fill_contours.append(piece)

    for entity in document.modelspace():
        layer = str(entity.dxf.layer)
        take(entity, layer)
        take_fill_boundary(entity, layer)
        if not include_blocks or not isinstance(entity, Insert):
            continue
        insert_category = category_of(layer)
        for child, child_layer, _block_path in _iter_block_content(entity):
            if category_of(child_layer) is None and insert_category and is_generic_block_layer(child_layer):
                take(child, layer)
                take_fill_boundary(child, layer)
            else:
                take(child, child_layer)
                take_fill_boundary(child, child_layer)

    site_pieces, skipped_site = _curve_pieces_from_segments(site_segments, category_of, layer_to_category)
    plant_pieces, skipped_plant = _curve_pieces_from_segments(plant_segments, category_of, layer_to_category)
    skipped_frames += skipped_site + skipped_plant
    pieces = site_pieces + plant_pieces + fill_contours
    pieces = _keep_compact_copies(pieces, max_span * 0.5)
    print(
        f"Контуры: отрезков {len(site_segments) + len(plant_segments)}, граней {len(pieces)}, "
        f"рамок пропущено {skipped_frames}"
    )
    extract_curve_pieces.skipped_frames = skipped_frames
    return pieces


def _keep_compact_copies(pieces: list[HatchPiece], radius: float) -> list[HatchPiece]:
    """Убирает точные дубли на том же слое, сохраняя все независимые участки.

    radius оставлен в сигнатуре для совместимости: расстояние между участками
    больше не является основанием выбросить целый пространственный кластер.
    """
    del radius
    kept: list[HatchPiece] = []
    seen: dict[tuple[str, str, str, str], HatchPiece] = {}
    for piece in pieces:
        polygons = _piece_polygons(piece)
        if not polygons:
            kept.append(piece)
            continue
        geometry = unary_union(polygons).normalize()
        identity = (piece.category, normalize_name(piece.layer), str(piece.host_id or ""), geometry.wkb_hex)
        previous = seen.get(identity)
        if previous is not None:
            handles = getattr(previous, "source_handles", None)
            if handles is None:
                previous.source_handles = [str(previous.handle or "")]
                handles = previous.source_handles
            handles.append(str(piece.handle or ""))
            _note("dropped_duplicate", "same_geometry_and_origin", [previous.handle, piece.handle, piece.layer])
            continue
        same_shape = [
            item for key, item in seen.items()
            if key[0] == piece.category and key[1] == normalize_name(piece.layer) and key[3] == geometry.wkb_hex
        ]
        if same_shape:
            _note(
                "conflict",
                "same_contour_different_origin",
                [piece.handle, piece.host_id, *[str(item.host_id or "") for item in same_shape]],
            )
        seen[identity] = piece
        kept.append(piece)
    return kept


def _path_span(points: Sequence[Sequence[float]]) -> float:
    xs = [float(point[0]) for point in points]
    ys = [float(point[1]) for point in points]
    if not xs:
        return 0.0
    return max(max(xs) - min(xs), max(ys) - min(ys))


def _layer_by_boundary(lengths: Mapping[str, float], layer_to_category: Mapping[str, str]) -> str:
    best_layer = ""
    best_length = -1.0
    best_priority = -1
    for layer, length in lengths.items():
        category = layer_to_category.get(normalize_name(layer), "none")
        priority = ARRANGEMENT_PRIORITY.get(category, 0)
        if length > best_length + 1e-6 or (abs(length - best_length) <= 1e-6 and priority > best_priority):
            best_layer = layer
            best_length = length
            best_priority = priority
    return best_layer


def _assign_orphan_rings(
    pieces: list[HatchPiece],
    rings: Sequence[tuple[list, list, str, tuple[str, ...]]],
) -> None:
    """Слой 0: сплошная штриховка внутри пятна стен — это заливка здания."""
    if not rings:
        return
    building_polys: list[ShapelyPolygon] = []
    building_layers: list[str] = []
    for piece in pieces:
        if piece.category != "building":
            continue
        for polygon in _piece_polygons(piece):
            building_polys.append(polygon)
            building_layers.append(piece.layer)
    if not building_polys:
        return

    tree = STRtree(building_polys)
    radius = config.settings().generic_fill_associate_m
    for outer, holes, handle, block_path in rings:
        try:
            geom = ShapelyPolygon(
                [(point[0], point[1]) for point in outer],
                [[(point[0], point[1]) for point in ring] for ring in holes],
            )
        except Exception:
            continue
        if geom.is_empty:
            continue
        try:
            geom = make_valid(geom)
        except Exception:
            pass
        centroid = geom.centroid
        probe = centroid.buffer(radius) if radius else centroid
        nearby_idx = [int(index) for index in tree.query(probe)]
        if not nearby_idx:
            continue
        owners: list[int] = []
        for index in nearby_idx:
            polygon = building_polys[index]
            # Радиус поиска уже отобрал соседей. Принадлежность — покрытие всей заливки, не центра.
            if _cover_ratio(polygon, geom) >= 0.99:
                owners.append(index)
        if len(owners) != 1:
            if len(owners) > 1:
                _note("conflict", "orphan_fill_several_owners", [handle])
            continue
        host_layer = building_layers[owners[0]]
        pieces.append(HatchPiece(
            category="building",
            layer=host_layer,
            vertices=list(outer),
            holes=[list(ring) for ring in holes],
            handle=handle,
            block_path=block_path,
        ))


def _assign_generic_fills_to_buildings(
    pieces: list[HatchPiece],
    orphans: Sequence[tuple[DXFEntity, str, tuple[str, ...]]],
    scale: float,
) -> None:
    """Слой 0: сплошная штриховка внутри пятна стен — это заливка здания."""
    rings = []
    for entity, _layer, block_path in orphans:
        handle = str(entity.dxf.get("handle", "") or "")
        for outer, holes in _hatch_rings(entity, scale):
            rings.append((outer, holes, handle, block_path))
    _assign_orphan_rings(pieces, rings)


def arrange_hatch_faces(
    pieces: Sequence[HatchPiece],
) -> list[tuple[BaseGeometry, str]]:
    labeled: list[tuple[ShapelyPolygon, str]] = []
    for piece in pieces:
        for polygon in _piece_polygons(piece):
            if polygon.area >= config.settings().min_arrangement_area_m2:
                labeled.append((polygon, piece.category))
    if not labeled:
        return []

    lines: list[LineString] = []
    for polygon, _category in labeled:
        lines.append(LineString(polygon.exterior.coords))
        for interior in polygon.interiors:
            if len(interior.coords) >= 4:
                lines.append(LineString(interior.coords))

    try:
        noded = unary_union(lines)
        faces = [face for face in polygonize(noded) if face.area >= config.settings().min_arrangement_area_m2]
    except Exception:
        faces = []

    if not faces:
        return [(polygon, category) for polygon, category in labeled]

    sources = [polygon for polygon, _category in labeled]
    tree = STRtree(sources)
    arranged: list[tuple[BaseGeometry, str]] = []
    for face in faces:
        point = face.representative_point()
        covering: list[str] = []
        for index in tree.query(point):
            source = sources[int(index)]
            try:
                covers = source.covers(point) or source.contains(point)
            except Exception:
                continue
            if covers:
                covering.append(labeled[int(index)][1])
        if not covering:
            continue
        category = max(covering, key=lambda name: ARRANGEMENT_PRIORITY.get(name, 0))
        arranged.append((face, category))

    merged: dict[str, list[BaseGeometry]] = {}
    for face, category in arranged:
        merged.setdefault(category, []).append(face)
    return [
        (unary_union(geoms), category)
        for category, geoms in merged.items()
        if geoms
    ]


def draw_classified_hatches(
    document: Drawing,
    by_category: Mapping[str, Sequence[str]],
    *,
    include_blocks: bool = True,
    show: bool = True,
    save_path: str | Path | None = None,
) -> dict[str, Any]:
    """Функция 4. Группы слоёв все HATCH (и из INSERT) arrangement → план.
    """
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MplPath
    import matplotlib.pyplot as plt

    pieces = extract_classified_hatches(document, by_category, include_blocks=include_blocks)
    from_blocks = sum(1 for piece in pieces if piece.from_block)
    print(
        f"HATCH извлечено: {len(pieces)} "
        f"(в Модели {len(pieces) - from_blocks}, внутри INSERT {from_blocks})"
    )
    by_cat = Counter(piece.category for piece in pieces)
    for category, count in sorted(by_cat.items()):
        print(f"  {category}: {count}")

    if not pieces:
        print("В выбранных группах нет HATCH.")
        return {"pieces": 0, "faces": 0, "from_blocks": 0}

    faces = arrange_hatch_faces(pieces)
    print(f"Граней arrangement: {len(faces)}")

    figure, axes = plt.subplots(figsize=(10, 10))
    drawn = 0
    for category in HATCH_DRAW_ORDER:
        color = HATCH_DRAW_COLORS.get(category, (0.5, 0.5, 0.5))
        for geometry, face_category in faces:
            if face_category != category:
                continue
            for polygon in _iter_shapely_polygons(geometry):
                axes.add_patch(_polygon_patch(polygon, color, MplPath, PathPatch))
                drawn += 1

    axes.set_aspect("equal", adjustable="box")
    _focus_axes_on_geometries(axes, [geometry for geometry, _ in faces])
    axes.set_title(f"HATCH arrangement  ({drawn} полигонов)")
    axes.set_xlabel("x, м")
    axes.set_ylabel("y, м")
    figure.tight_layout()

    if save_path is not None:
        output = Path(save_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        figure.savefig(output, dpi=150)
        print(f"Сохранено: {output}")

    if show:
        plt.show()
    else:
        plt.close(figure)

    return {
        "pieces": len(pieces),
        "from_blocks": from_blocks,
        "faces": drawn,
        "by_category": dict(by_cat),
    }


def _piece_polygons(piece: HatchPiece) -> list[ShapelyPolygon]:
    outer = [(point[0], point[1]) for point in piece.vertices]
    holes = [[(point[0], point[1]) for point in ring] for ring in piece.holes]
    try:
        geom = ShapelyPolygon(outer, holes)
    except Exception:
        _note("geometry_error", "invalid_ring", [piece.layer, piece.handle])
        return []
    if geom.is_empty:
        return []
    if not geom.is_valid:
        geom = make_valid(geom)
    return [
        polygon
        for polygon in _iter_shapely_polygons(geom)
        if polygon.area >= config.settings().min_arrangement_area_m2
    ]


def _iter_shapely_polygons(geometry: BaseGeometry) -> Iterator[ShapelyPolygon]:
    if geometry is None or geometry.is_empty:
        return
    geom_type = geometry.geom_type
    if geom_type == "Polygon":
        yield geometry  # type: ignore[misc]
    elif geom_type == "MultiPolygon":
        yield from geometry.geoms  # type: ignore[union-attr]
    elif geom_type == "GeometryCollection":
        for item in geometry.geoms:  # type: ignore[union-attr]
            yield from _iter_shapely_polygons(item)


def _ring_area(ring: Sequence[tuple[float, float, float]]) -> float:
    area = 0.0
    for (x1, y1, _), (x2, y2, _) in zip(ring, list(ring[1:]) + [ring[0]]):
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def _centroid_xy(ring: Sequence[tuple[float, float, float]]) -> tuple[float, float]:
    return (
        sum(point[0] for point in ring) / len(ring),
        sum(point[1] for point in ring) / len(ring),
    )


def _polygon_patch(polygon: ShapelyPolygon, color: tuple[float, float, float], mpl_path: Any, path_patch: Any) -> Any:
    vertices: list[tuple[float, float]] = []
    codes: list[int] = []

    def add_ring(coords: Sequence[tuple[float, float]]) -> None:
        ring = list(coords)
        if len(ring) >= 2 and ring[0] == ring[-1]:
            ring = ring[:-1]
        if len(ring) < 3:
            return
        start = (float(ring[0][0]), float(ring[0][1]))
        vertices.append(start)
        codes.append(mpl_path.MOVETO)
        for point in ring[1:]:
            vertices.append((float(point[0]), float(point[1])))
            codes.append(mpl_path.LINETO)
        vertices.append(start)
        codes.append(mpl_path.CLOSEPOLY)

    add_ring(polygon.exterior.coords)
    for interior in polygon.interiors:
        add_ring(interior.coords)
    path = mpl_path(vertices, codes)
    return path_patch(
        path,
        facecolor=(*color, 0.85),
        edgecolor=(0.15, 0.15, 0.15, 0.4),
        linewidth=0.2,
    )


def _is_playground_name(layer: str) -> bool:
    text = str(layer or "").casefold()
    if "тбо" in text:
        return False
    return "площад" in text or "игров" in text or "спорт" in text


def _is_symbol(category: str | None) -> bool:
    return category in {"furniture", "vegetation"}


def _is_overlay(category: str | None, _layer: str) -> bool:
    """Типы «МАФ» и «Посадки» не режут землю, пока вырезание выключено или отметки убраны."""
    if config.settings().omit_symbols:
        return _is_symbol(category)
    if config.settings().cut_vegetation:
        return False
    return _is_symbol(category)


def _without_symbol_holes(pieces: Sequence[HatchPiece]) -> list[HatchPiece]:
    """Закрывает дырку только при её полном покрытии символами.

    Частичное перекрытие оставляет исходную дырку: заполнять непокрытую часть
    из-за порога в 50 % нельзя.
    """
    symbols = [
        polygon
        for piece in pieces
        if _is_overlay(piece.category, piece.layer)
        for polygon in _piece_polygons(piece)
    ]
    if not symbols:
        return list(pieces)
    tree = STRtree(symbols)
    cleaned: list[HatchPiece] = []
    for piece in pieces:
        if _is_overlay(piece.category, piece.layer) or not piece.holes:
            cleaned.append(piece)
            continue
        kept: list[list[tuple[float, float, float]]] = []
        for hole in piece.holes:
            ring = [(float(point[0]), float(point[1])) for point in hole]
            if len(ring) < 3:
                continue
            try:
                hole_polygon = ShapelyPolygon(ring)
                if not hole_polygon.is_valid:
                    hole_polygon = make_valid(hole_polygon)
            except Exception:
                kept.append(hole)
                continue
            area = float(hole_polygon.area)
            if area <= 0:
                continue
            hits = tree.query(hole_polygon)
            covering = [symbols[int(index)] for index in hits]
            covered = False
            if covering:
                try:
                    covered = unary_union(covering).covers(hole_polygon)
                except Exception:
                    logging.warning("Не удалось проверить покрытие дырки на слое %s", piece.layer, exc_info=True)
            if not covered:
                kept.append(hole)
        if len(kept) == len(piece.holes):
            cleaned.append(piece)
            continue
        cleaned.append(replace(piece, holes=kept))
    return cleaned


def _prepare_ground_pieces(pieces: Sequence[HatchPiece]) -> list[HatchPiece]:
    """Цветник становится посадкой, красные линии и выключенные ограды выпадают."""
    prepared: list[HatchPiece] = []
    for piece in pieces:
        category = resolve_ground_category(piece.layer, piece.category)
        if not category:
            continue
        if category == piece.category:
            prepared.append(piece)
            continue
        prepared.append(replace(piece, category=category))
    return prepared


def arrange_hatch_faces_by_layer(
    pieces: Sequence[HatchPiece],
) -> list[tuple[BaseGeometry, str, str]]:
    """Arrangement, но грань помнит слой AutoCAD.

    По умолчанию слои типов «МАФ» и «Посадки» не режут газоны и покрытия:
    они добавляются своим слоем поверх целой площадки.
    Если отметки убраны, эти слои дырки закрывают и в сцену не попадают.
    Цветники идут как посадки. Полигоны газона остаются все, любого размера.
    """
    pieces = _prepare_ground_pieces(pieces)
    pieces = _without_symbol_holes(pieces)
    symbols = [piece for piece in pieces if _is_overlay(piece.category, piece.layer)]
    if not symbols:
        return _arrange_piece_polygons(pieces)
    base = [piece for piece in pieces if not _is_overlay(piece.category, piece.layer)]
    arranged = _arrange_piece_polygons(base)
    if config.settings().omit_symbols:
        kept = [
            piece for piece in symbols
            if piece.category == "furniture" and _is_playground_name(piece.layer)
        ]
        extra = [
            (polygon, piece.category, piece.layer)
            for piece in kept
            for polygon in _piece_polygons(piece)
        ]
        if not extra:
            return arranged
        return _merge_arranged([*arranged, *extra])
    extra: list[tuple[BaseGeometry, str, str]] = []
    for piece in symbols:
        for polygon in _piece_polygons(piece):
            extra.append((polygon, piece.category, piece.layer))
    if not extra:
        return arranged
    return _merge_arranged([*arranged, *extra])


def _source_id(piece: HatchPiece, index: int) -> str:
    """Пустой handle не становится общим идентификатором разных полигонов."""
    anchor = "na"
    if piece.vertices:
        anchor = f"{round(float(piece.vertices[0][0]), 4)}_{round(float(piece.vertices[0][1]), 4)}"
    return f"{piece.host_id or '-'}|{piece.layer}|{piece.handle or 'nohandle'}|{anchor}|poly:{index}"


def _detail_hint(layer: str) -> bool:
    """Подсказка архитектурной части, не общее правило для любого имени слоя."""
    folded = layer.casefold()
    return (
        "hatch-wall" in folded
        or "стен" in folded
        or "внутреннее заполнение" in folded
        or "нависающ" in folded
        or "крыльц" in folded
        or "лестниц" in folded
        or "навес" in folded
        or "козыр" in folded
        or "ступен" in folded
    )


def _cover_ratio(container: BaseGeometry, inner: BaseGeometry) -> float:
    if inner.area <= 0:
        return 0.0
    try:
        return float(container.intersection(inner).area) / float(inner.area)
    except Exception:
        return 0.0


@dataclass
class RunDiagnostics:
    """Решения одного запуска. Следующий запуск получает новый объект."""

    decisions: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    undefined: list[dict[str, Any]] = field(default_factory=list)
    ground_notes: list[dict[str, Any]] = field(default_factory=list)


def _begin_run() -> RunDiagnostics:
    diag = RunDiagnostics()
    _building_polygon_roles.diagnostics = diag
    _building_polygon_roles.conflicts = diag.conflicts
    _building_polygon_roles.undefined = diag.undefined
    _arrange_piece_polygons.diagnostics = diag
    _arrange_piece_polygons.ground_notes = diag.ground_notes
    return diag


def _note(status: str, reason: str, sources: Sequence[str]) -> None:
    diag = getattr(_building_polygon_roles, "diagnostics", None)
    if not isinstance(diag, RunDiagnostics):
        return
    diag.decisions.append({
        "status": status,
        "reason": reason,
        "sources": [str(item) for item in sources if str(item)],
    })


def _building_polygon_roles(
    pieces: Sequence[HatchPiece],
    *,
    fresh: bool = True,
) -> list[tuple[ShapelyPolygon, HatchPiece, str, str]]:
    """Пятно, деталь внутри него или выступающая часть. Размер сам по себе роль не даёт."""
    if fresh or not isinstance(getattr(_building_polygon_roles, "diagnostics", None), RunDiagnostics):
        _begin_run()
    minimum = config.settings().min_arrangement_area_m2
    records: list[tuple[ShapelyPolygon, HatchPiece, str, str]] = []
    for piece in pieces:
        if piece.category != "building":
            continue
        for index, polygon in enumerate(_piece_polygons(piece)):
            if polygon.area >= minimum:
                records.append((polygon, piece, _source_id(piece, index), "footprint"))
    if not records:
        return []
    tree = STRtree([polygon for polygon, _piece, _sid, _role in records])
    host_union: dict[str, BaseGeometry] = {}
    for polygon, piece, _source, _role in records:
        if not _detail_hint(piece.layer):
            owner = piece.host_id or _source
            host_union.setdefault(owner, []).append(polygon)
    host_union = {host: unary_union(parts) for host, parts in host_union.items()}
    resolved: list[tuple[ShapelyPolygon, HatchPiece, str, str]] = []

    def emit(geometry: BaseGeometry, piece: HatchPiece, source: str, role: str) -> None:
        for part in _iter_shapely_polygons(geometry):
            if part.area >= minimum:
                resolved.append((part, piece, source, role))
    for index, (polygon, piece, source, _role) in enumerate(records):
        same_host: list[tuple[str, float]] = []
        foreign: list[tuple[str, float]] = []
        contained = False
        for other_index in tree.query(polygon.buffer(0.01)):
            other_index = int(other_index)
            if other_index == index:
                continue
            other, other_piece, other_source, _other_role = records[other_index]
            if _detail_hint(other_piece.layer):
                continue
            forward = _cover_ratio(other, polygon)
            backward = _cover_ratio(polygon, other)
            same = bool(piece.host_id) and other_piece.host_id == piece.host_id
            if not _detail_hint(piece.layer):
                if not same:
                    continue
                if forward >= 0.9 and backward < 0.9:
                    contained = True
                elif forward >= 0.9 and backward >= 0.9:
                    if polygon.symmetric_difference(other).area <= 1e-4:
                        if other_index < index:
                            contained = True
                            _note("dropped_duplicate", "same_host_duplicate_fill", [source, other_source])
                    else:
                        _note("conflict", "mutual_cover", [source, other_source])
                continue
            touches = forward > 0 or polygon.distance(other) <= 1e-6
            if same and touches:
                same_host.append((other_source, forward))
            elif forward >= 0.9:
                foreign.append((other_source, forward))
        if not _detail_hint(piece.layer):
            role = "detail" if contained else "footprint"
            emit(polygon, piece, source, role)
            continue
        owners = [
            host for host, union in host_union.items()
            if _cover_ratio(union, polygon) >= 0.9
        ]
        if len(owners) > 1:
            _building_polygon_roles.conflicts.append({
                "source": source, "candidates": owners, "status": "conflict", "reason": "several_owners",
            })
            _note("conflict", "several_owners", [source, *owners])
            emit(polygon, piece, source, "part")
            continue
        if len(owners) == 1:
            union = host_union[owners[0]]
            interior = polygon.intersection(union)
            exterior = polygon.difference(union)
            emit(interior, piece, source, "detail")
            emit(exterior, piece, source, "part")
            _note("building_detail", "inside_confirmed_footprint", [source, owners[0]])
            continue
        host_has_footprint = bool(piece.host_id) and piece.host_id in host_union
        if not host_has_footprint:
            _building_polygon_roles.undefined.append({
                "source": source,
                "status": "unresolved",
                "reason": "no_confirmed_footprint",
                "message": "Опорный контур не определён",
            })
            _note("unresolved", "no_confirmed_footprint", [source])
        emit(polygon, piece, source, "part")
    return resolved


def _as_collection(geometries: Sequence[BaseGeometry]) -> BaseGeometry:
    parts: list[ShapelyPolygon] = []
    for geometry in geometries:
        parts.extend(_iter_shapely_polygons(geometry))
    if not parts:
        return unary_union(list(geometries))
    if len(parts) == 1:
        return parts[0]
    return GeometryCollection(parts)


def _merge_arranged(
    items: Sequence[tuple],
) -> list[tuple[BaseGeometry, str, str, str]]:
    ground: dict[str, list[BaseGeometry]] = {}
    ground_category: dict[str, str] = {}
    buildings: dict[tuple[str, str, str], list[BaseGeometry]] = {}
    building_category: dict[tuple[str, str, str], str] = {}
    for item in items:
        geometry, category, layer = item[0], item[1], item[2]
        role = item[3] if len(item) > 3 else ""
        source = item[4] if len(item) > 4 else ""
        if category == "building" and role:
            key = (layer, role, source)
            buildings.setdefault(key, []).append(geometry)
            building_category[key] = category
            continue
        ground.setdefault(layer, []).append(geometry)
        ground_category.setdefault(layer, category)
    merged = [
        (unary_union(geoms), ground_category[layer], layer, "")
        for layer, geoms in ground.items()
        if geoms
    ]
    by_layer: dict[tuple[str, str], list[BaseGeometry]] = {}
    for (layer, role, _source), geoms in buildings.items():
        by_layer.setdefault((layer, role), []).append(unary_union(geoms))
    for (layer, role), geoms in by_layer.items():
        merged.append((_as_collection(geoms), "building", layer, role))
    return merged


def _background_pavement_pairs(
    labeled: Sequence[tuple[ShapelyPolygon, str, str, str, str]],
) -> tuple[set[tuple[str, str]], list[dict[str, str | float]]]:
    """Газон внутри фона покрытия. Частичное пересечение только записывается."""
    greens = [item for item in labeled if item[1] == "green"]
    pavements = [item for item in labeled if item[1] == "pavement"]
    pairs: set[tuple[str, str]] = set()
    notes: list[dict[str, str | float]] = []
    if not greens or not pavements:
        return pairs, notes
    tree = STRtree([item[0] for item in pavements])
    for polygon, _category, layer, _role, source in greens:
        for index in tree.query(polygon):
            other, _other_category, other_layer, _other_role, other_source = pavements[int(index)]
            ratio = _cover_ratio(other, polygon)
            if ratio >= 0.9:
                pairs.add((source, other_source))
            elif ratio >= 0.1:
                notes.append({
                    "green": source,
                    "green_layer": layer,
                    "pavement": other_source,
                    "pavement_layer": other_layer,
                    "green_covered": round(ratio, 4),
                })
    return pairs, notes


def _nested_green_keeps_face(
    covering: Sequence[tuple[ShapelyPolygon, str, str, str, str]],
    pairs: set[tuple[str, str]],
) -> tuple[ShapelyPolygon, str, str, str, str] | None:
    """Фон уступает только тому газону, который сам в нём лежит. Дорожка через газон остаётся."""
    greens = [item for item in covering if item[1] == "green"]
    pavements = [item for item in covering if item[1] == "pavement"]
    if not greens or not pavements:
        return None
    for green in greens:
        if any((green[4], pavement[4]) in pairs for pavement in pavements) and all(
            (green[4], pavement[4]) in pairs for pavement in pavements
        ):
            return min(
                (item for item in greens if any((item[4], pavement[4]) in pairs for pavement in pavements)),
                key=lambda item: item[4],
            )
    return None


def _arrange_piece_polygons(
    pieces: Sequence[HatchPiece],
) -> list[tuple[BaseGeometry, str, str, str]]:
    diag = _begin_run()
    minimum = config.settings().min_arrangement_area_m2
    labeled: list[tuple[ShapelyPolygon, str, str, str, str]] = []
    for piece in pieces:
        if piece.category == "building":
            continue
        for index, polygon in enumerate(_piece_polygons(piece)):
            if polygon.area >= minimum:
                labeled.append((polygon, piece.category, piece.layer, "", _source_id(piece, index)))
    building = _building_polygon_roles(pieces, fresh=False)
    undefined = list(diag.undefined)
    if undefined:
        print(f"  опорный контур не определён: {len(undefined)} частей без пятна")
    kept_aside = [record for record in building if record[3] in {"detail", "part"}]
    for polygon, piece, source, role in building:
        if role in {"detail", "part"}:
            continue
        labeled.append((polygon, piece.category, piece.layer, role, source))
    if not labeled and not kept_aside:
        return []

    lines: list[LineString] = []
    for polygon, _category, _layer, _role, _source in labeled:
        lines.append(LineString(polygon.exterior.coords))
        for interior in polygon.interiors:
            if len(interior.coords) >= 4:
                lines.append(LineString(interior.coords))

    try:
        noded = unary_union(lines) if lines else None
        faces = [face for face in polygonize(noded) if face.area >= minimum] if noded is not None else []
    except Exception:
        faces = []
        _note("geometry_error", "polygonize_failed", [])

    if not faces:
        fallback = [(polygon, category, layer, role, source) for polygon, category, layer, role, source in labeled]
        fallback.extend(
            (polygon, piece.category, piece.layer, role, source)
            for polygon, piece, source, role in kept_aside
        )
        return _merge_arranged(fallback)

    sources = [polygon for polygon, _category, _layer, _role, _source in labeled]
    tree = STRtree(sources) if sources else None
    background_pairs, ground_notes = _background_pavement_pairs(labeled)
    diag.ground_notes.extend(ground_notes)
    arranged: list[tuple] = []
    for face in faces:
        point = face.representative_point()
        covering: list[tuple[ShapelyPolygon, str, str, str, str]] = []
        if tree is None:
            continue
        for index in tree.query(point):
            source = sources[int(index)]
            try:
                covers = source.covers(point) or source.contains(point)
            except Exception:
                continue
            if covers:
                covering.append(labeled[int(index)])
        if not covering:
            continue
        footprints = [item for item in covering if item[3] == "footprint"]
        nested_green = _nested_green_keeps_face(covering, background_pairs)
        if footprints:
            def inside_larger(item) -> bool:
                return any(
                    other is not item
                    and _cover_ratio(other[0], item[0]) >= 0.9
                    and _cover_ratio(item[0], other[0]) < 0.9
                    for other in footprints
                )
            inner = [item for item in footprints if inside_larger(item)]
            if len(inner) == 1:
                _polygon, category, layer, role, source = inner[0]
            elif len(inner) > 1 or len(footprints) > 1:
                _note("conflict", "overlapping_footprints", [item[4] for item in footprints])
                _polygon, category, layer, role, source = footprints[0]
                role = "part"
            else:
                _polygon, category, layer, role, source = footprints[0]
        elif nested_green is not None:
            _polygon, category, layer, role, source = nested_green
        elif all(item[1] == "building" for item in covering):
            if len(covering) == 1:
                _polygon, category, layer, role, source = covering[0]
            else:
                _note("conflict", "overlapping_buildings", [item[4] for item in covering])
                _polygon, category, layer, role, source = covering[0]
                role = "part"
        else:
            _polygon, category, layer, role, source = max(
                covering, key=lambda item: ARRANGEMENT_PRIORITY.get(item[1], 0),
            )
        arranged.append((face, category, layer, role, source))
    arranged.extend(
        (polygon, piece.category, piece.layer, role, source)
        for polygon, piece, source, role in _trim_volumes_by_pavement(kept_aside, labeled, minimum)
    )
    return _merge_arranged(arranged)


def _trim_volumes_by_pavement(kept_aside, labeled, minimum: float):
    """Дорога вырезает навес, крыльцо и козырёк. Пятно дома и скрытые части не трогает."""
    from dxf_read.building_contract import confirmed_volume

    pavement = [polygon for polygon, category, _layer, _role, _source in labeled if category == "pavement"]
    if not pavement:
        return kept_aside
    cover = unary_union(pavement)
    if cover.is_empty:
        return kept_aside
    trimmed = []
    for polygon, piece, source, role in kept_aside:
        if role != "part" or not confirmed_volume(piece.layer):
            trimmed.append((polygon, piece, source, role))
            continue
        try:
            remain = polygon.difference(cover)
        except Exception:
            trimmed.append((polygon, piece, source, role))
            continue
        for part in _iter_shapely_polygons(remain):
            if part.area >= minimum:
                trimmed.append((part, piece, source, role))
    return trimmed


def _earcut_polygon(polygon: ShapelyPolygon) -> tuple[Any, Any]:
    """Наружа + отверстия → треугольники. Высоты нет, только XY."""
    import numpy as np
    import mapbox_earcut as earcut

    oriented = orient(polygon, sign=1.0)
    exterior = np.asarray(list(oriented.exterior.coords)[:-1], dtype=np.float64)
    if len(exterior) < 3:
        return None, None
    rings = [exterior[:, :2]]
    counts = [len(exterior)]
    for hole in oriented.interiors:
        coords = np.asarray(list(hole.coords)[:-1], dtype=np.float64)
        if len(coords) < 3:
            continue
        rings.append(coords[:, :2])
        counts.append(len(coords))
    vertices = np.vstack(rings)
    indices = earcut.triangulate_float64(vertices, np.cumsum(counts))
    if len(indices) < 3:
        return None, None
    faces = np.asarray(indices, dtype=np.int64).reshape(-1, 3)
    return vertices, faces


def _layer_mesh(
    geometry: BaseGeometry,
    origin: tuple[float, float],
    scale: float = 1.0,
) -> tuple[list[list[float]], list[list[int]], list[int], list[float]]:
    """Треугольники слоя, число треугольников и площадь каждого полигона по порядку.

    Площадь — в м² сцены: дыры уже вычтены, масштаб сцены возведён в квадрат.
    """
    ox, oy = origin
    area_scale = float(scale) * float(scale)
    vertices: list[list[float]] = []
    faces: list[list[int]] = []
    polygon_faces: list[int] = []
    polygon_areas: list[float] = []
    for polygon in _iter_shapely_polygons(geometry):
        if polygon.area < config.settings().min_arrangement_area_m2:
            continue
        try:
            xy, tri = _earcut_polygon(polygon)
        except Exception:
            logging.warning("Не удалось триангулировать полигон, bounds=%s", polygon.bounds, exc_info=True)
            continue
        if xy is None or tri is None:
            continue
        offset = len(vertices)
        for point in xy:
            vertices.append([
                round((float(point[0]) - ox) * scale, 4),
                round((float(point[1]) - oy) * scale, 4),
                0.0,
            ])
        for a, b, c in tri:
            faces.append([int(a) + offset, int(b) + offset, int(c) + offset])
        polygon_faces.append(len(tri))
        polygon_areas.append(round(float(polygon.area) * area_scale, 4))
    return vertices, faces, polygon_faces, polygon_areas


def _bbox_origin(geometries: Sequence[BaseGeometry]) -> tuple[float, float]:
    bounds = [geom.bounds for geom in geometries if geom is not None and not geom.is_empty]
    if not bounds:
        return 0.0, 0.0
    return (
        (min(item[0] for item in bounds) + max(item[2] for item in bounds)) * 0.5,
        (min(item[1] for item in bounds) + max(item[3] for item in bounds)) * 0.5,
    )


def _entity_center(entity: DXFEntity) -> tuple[float, float] | None:
    try:
        box = ezbbox.extents([entity], fast=True)
    except Exception:
        return None
    if not box.has_data:
        return None
    center = box.center
    return float(center.x), float(center.y)


def _is_fill_entity(entity: DXFEntity, layer: str) -> bool:
    """Заливка — HATCH или сплошная грань. Замкнутая линия сама по себе заливкой не считается."""
    del layer
    entity_type = entity.dxftype()
    return entity_type in FILL_TYPES or entity_type in QUAD_TYPES


def _is_closed_contour(entity: DXFEntity) -> bool:
    entity_type = entity.dxftype()
    if entity_type not in CURVE_TYPES:
        return False
    if entity_type == "SPLINE":
        return bool(getattr(entity, "closed", False))
    return _entity_is_closed(entity)


def count_layer_objects(
    document: Drawing,
    _groups: Mapping[str, Sequence[str]],
    include_blocks: bool = True,
) -> dict[str, dict[str, int]]:
    """Сколько заливок и замкнутых контуров у каждого слоя.

    Текст, размеры и открытые линии не считаются.
    """
    counts: dict[str, dict[str, int]] = {}

    def take(entity: DXFEntity, layer: str) -> None:
        row = counts.setdefault(layer, {"fills": 0, "curves": 0})
        if _is_fill_entity(entity, layer):
            row["fills"] += 1
        if _is_closed_contour(entity):
            row["curves"] += 1

    for entity in document.modelspace():
        layer = str(entity.dxf.layer)
        take(entity, layer)
        if include_blocks and isinstance(entity, Insert):
            for child, child_layer, _path in _iter_block_content(entity):
                take(child, child_layer)

    return {layer: row for layer, row in counts.items() if row["fills"] or row["curves"]}


def _geometry_origin(
    geometries: Sequence[BaseGeometry],
    categories: Sequence[str] | None = None,
) -> tuple[float, float]:
    """Центр масс площади, не середина bbox.
    Копия/рамка в километрах от участка растягивает bbox: origin падает
    в пустоту, в Blender вокруг сетки ничего не видно.
    """
    chosen: list[BaseGeometry] = []
    if categories is not None and len(categories) == len(geometries):
        chosen = [
            geom
            for geom, category in zip(geometries, categories)
            if category in PROJECT_CLUSTER_CATEGORIES
            and geom is not None
            and not geom.is_empty
        ]
    if not chosen:
        chosen = [
            geom for geom in geometries
            if geom is not None and not geom.is_empty
        ]
    weight_x = 0.0
    weight_y = 0.0
    total = 0.0
    for geom in chosen:
        area = float(geom.area)
        if area <= 0:
            continue
        centroid = geom.centroid
        weight_x += centroid.x * area
        weight_y += centroid.y * area
        total += area
    if total <= 0:
        return 0.0, 0.0
    return weight_x / total, weight_y / total


def _find_blender() -> Path | None:
    if BLENDER and Path(BLENDER).exists():
        return Path(BLENDER)
    which = shutil.which("blender")
    if which:
        return Path(which)
    candidates: list[Path] = []
    for root in BLENDER_SEARCH_ROOTS:
        if not root.is_dir():
            continue
        if (root / "blender.exe").is_file():
            candidates.append(root / "blender.exe")
        candidates.extend(root.glob("Blender */blender.exe"))
    return max(candidates, default=None)


def _oda_search_roots() -> list[Path]:
    roots = list(ODA_SEARCH_ROOTS)
    if sys.platform == "darwin":
        roots.extend((Path("/Applications"), Path.home() / "Applications", Path.home()))
    elif sys.platform.startswith("linux"):
        roots.extend((Path("/usr/bin"), Path("/usr/local/bin"), Path.home()))
    else:
        local = os.environ.get("LOCALAPPDATA")
        if local:
            roots.append(Path(local) / "Programs")
        roots.append(Path.home())
    return roots


def _iter_oda_binaries(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    found: list[Path] = []
    found.extend(root.glob("ODAFileConverter*/ODAFileConverter.exe"))
    found.extend(root.glob("ODAFileConverter.exe"))
    found.extend(root.glob("ODAFileConverter*.app/Contents/MacOS/ODAFileConverter"))
    found.extend(root.glob("ODAFileConverter"))
    return [path for path in found if path.is_file()]


def find_oda_converter(explicit: str | Path | None = None) -> Path:
    """Ищет ODA File Converter: .exe в Windows, .app на macOS."""
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise FileNotFoundError(f"Не найден ODA File Converter:\n{path}")
        return path
    if ODA_CONVERTER and Path(ODA_CONVERTER).is_file():
        return Path(ODA_CONVERTER)
    which = shutil.which("ODAFileConverter")
    candidates: list[Path] = [Path(which)] if which else []
    for root in _oda_search_roots():
        candidates.extend(_iter_oda_binaries(root))
    if not candidates:
        raise FileNotFoundError(
            "Не найден ODA File Converter. Установите его "
            "или задайте ODA_CONVERTER / аргумент oda_exe."
        )
    return max(candidates, key=lambda item: item.stat().st_mtime)


def _hide_process_windows(pid: int) -> None:
    """Прячет окна процесса. ODA File Converter рисует своё окно после старта."""
    if os.name != "nt" or pid <= 0:
        return
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        proc_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid:
            user32.ShowWindow(hwnd, 0)
        return True

    user32.EnumWindows(callback, 0)


def _run_hidden(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Запуск без консоли и без окна программы."""
    startupinfo = None
    creationflags = 0
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        startupinfo=startupinfo,
        creationflags=creationflags,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    while True:
        if os.name == "nt":
            _hide_process_windows(proc.pid)
        try:
            stdout, stderr = proc.communicate(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            continue
    return subprocess.CompletedProcess(command, proc.returncode or 0, stdout, stderr)


def convert_dwg_to_dxf(
    dwg_path: str | Path,
    output_dir: str | Path | None = None,
    oda_exe: str | Path | None = None,
) -> Path:
    """Конвертирует один DWG в DXF через ODA File Converter."""
    source = Path(dwg_path).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Нет файла DWG: {source}")
    target_dir = Path(output_dir or DXF_OUTPUT_DIR)
    target_dir.mkdir(parents=True, exist_ok=True)
    converter = find_oda_converter(oda_exe)
    with tempfile.TemporaryDirectory() as raw:
        incoming = Path(raw) / "in"
        outgoing = Path(raw) / "out"
        incoming.mkdir()
        outgoing.mkdir()
        shutil.copy2(source, incoming / source.name)
        command = [
            str(converter), str(incoming), str(outgoing),
            DXF_VERSION, "DXF", "0", "1", "*.DWG",
        ]
        _status("Конвертация DWG в DXF")
        print("ODA:", converter)
        result = _run_hidden(command)
        if result.returncode != 0:
            print(result.stdout)
            print(result.stderr)
        produced = list(outgoing.glob("*.dxf"))
        if not produced:
            raise RuntimeError(
                f"ODA не создал DXF из {source.name}, код {result.returncode}"
            )
        target = target_dir / produced[0].name
        shutil.copy2(produced[0], target)
    print(f"DXF: {target}")
    return target


def _drawing_path(document: Drawing, fallback: str | Path | None = None) -> Path:
    filename = getattr(document, "filename", None) or fallback or "drawing.dxf"
    return Path(filename)


def open_drawing(
    path: str | Path,
    *,
    dxf_dir: str | Path | None = None,
    oda_exe: str | Path | None = None,
) -> Drawing:
    """Читает чертёж один раз: DWG конвертирует в DXF, возвращает Drawing."""
    source = Path(path)
    suffix = source.suffix.lower()
    if suffix == ".dxf":
        if not source.is_file():
            raise FileNotFoundError(f"Нет файла DXF: {source}")
        dxf_path = source.resolve()
    elif suffix == ".dwg":
        folder = Path(dxf_dir) if dxf_dir is not None else Path(DXF_OUTPUT_DIR)
        cached = _fresh_converted_dxf(source, folder)
        if cached is not None:
            _status("Сохранённый DXF, без повторной конвертации")
            print(f"DXF уже есть: {cached}")
            dxf_path = cached
        else:
            dxf_path = convert_dwg_to_dxf(source, folder, oda_exe)
            _write_dxf_stamp(source, dxf_path)
    else:
        raise ValueError(f"Нужен .dwg или .dxf, получено: {source.suffix}")
    _status("Чтение чертежа")
    document = ezdxf.readfile(str(dxf_path))
    print(f"Чертёж прочитан: {dxf_path}")
    return document


def _result_dir() -> Path:
    raw = str(config.settings().output_dir or "").strip()
    path = Path(raw) if raw else OUTPUT_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _is_drawable_category(category: str) -> bool:
    return category in TARGET_OBJECT_TYPES or category == "none"


def _confirmed_groups(by_category: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """Список слоёв, который подтвердил пользователь. Подсказки имён его не дополняют."""
    groups: dict[str, list[str]] = {}
    for category, names in by_category.items():
        if not _is_drawable_category(category):
            continue
        clean = sorted({str(name).strip() for name in names if str(name).strip()})
        if clean:
            groups[category] = clean
    return groups


def _write_layers_json(
    path: Path,
    selection: LayerSelection,
    groups: Mapping[str, Sequence[str]],
    layers: Sequence[str],
    source: Path,
    counts: Mapping[str, Mapping[str, int]] | None = None,
    textures: Mapping[str, str] | None = None,
) -> Path:
    kept = {name for names in groups.values() for name in names}
    selection.by_category = {key: list(names) for key, names in groups.items()}
    selection.rejected = sorted(set(layers) - kept)
    payload = selection.to_dict()
    payload["dxf"] = str(source)
    payload["counts"] = {name: dict(row) for name, row in (counts or {}).items()}
    if textures is not None:
        payload["textures"] = {str(name): str(key) for name, key in textures.items()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _layers_json_path(folder: Path, source: Path) -> Path:
    return folder / f"{source.stem}_layers.json"


def _read_saved_textures(path: Path) -> dict[str, str] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or "textures" not in payload:
        return None
    raw = payload.get("textures")
    if not isinstance(raw, dict):
        return None
    return {str(name): str(key) for name, key in raw.items()}


def _store_saved_textures(path: Path, textures: Mapping[str, str]) -> None:
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    payload["textures"] = {str(name): str(key) for name, key in textures.items()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _textures_for_generation(path: Path, names: Sequence[str]) -> dict[str, str]:
    """Берёт карту анализа. Модель вызывается только для слоёв, которых в ней нет."""
    saved = _read_saved_textures(path)
    usable, missing, found = resolve_saved_textures(saved, names)
    if not found:
        _status("Текстуры не назначены, повторите анализ чертежа")
        print("Текстуры не назначены: в разборе нет карты. Повторите анализ чертежа.")
        return {}
    if not missing:
        return usable
    try:
        fresh = assign_surface_textures(missing)
    except ConnectionError as error:
        _status("Текстуры не назначены, модель недоступна")
        print(f"Текстуры не назначены: {error}")
        return usable
    merged = dict(saved or {})
    for name in missing:
        merged[name] = fresh.get(name, "none")
    _store_saved_textures(path, merged)
    usable, _missing, _found = resolve_saved_textures(merged, names)
    chosen = ", ".join(f"{name}={key}" for name, key in sorted(usable.items()))
    print(f"Текстуры: {chosen or 'нет'}")
    return usable


GEOMETRY_CACHE_VERSION = 3


def _file_stamp(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "mtime_ns": int(stat.st_mtime_ns),
        "size": int(stat.st_size),
    }


def _cache_settings() -> dict[str, Any]:
    cfg = config.settings()
    return {
        "flattening_distance_m": float(cfg.flattening_distance_m),
        "max_contour_span_m": float(cfg.max_contour_span_m),
    }


def _geometry_cache_path(folder: Path, source: Path) -> Path:
    return folder / f"{source.stem}_geometry_cache.json.gz"


def _dxf_stamp_path(dxf_path: Path) -> Path:
    return dxf_path.with_suffix(".stamp.json")


def _write_dxf_stamp(source: Path, dxf_path: Path) -> None:
    try:
        _dxf_stamp_path(dxf_path).write_text(
            json.dumps(_file_stamp(source), ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as error:
        print(f"Не удалось записать метку DXF: {error}")


def _fresh_converted_dxf(source: Path, folder: Path) -> Path | None:
    dxf_path = folder / f"{source.stem}.dxf"
    stamp_path = _dxf_stamp_path(dxf_path)
    if not dxf_path.is_file() or not stamp_path.is_file() or not source.is_file():
        return None
    try:
        saved = json.loads(stamp_path.read_text(encoding="utf-8"))
        current = _file_stamp(source)
    except (OSError, ValueError):
        return None
    if saved.get("path") == current["path"] and saved.get("mtime_ns") == current["mtime_ns"] and saved.get("size") == current["size"]:
        return dxf_path
    return None


def _ring_xy(ring: Sequence[Sequence[float]]) -> list[list[float]]:
    return [[float(point[0]), float(point[1])] for point in ring]


def _ring_xyz(ring: Sequence[Sequence[float]]) -> list[tuple[float, float, float]]:
    return [(float(point[0]), float(point[1]), 0.0) for point in ring]


def collect_geometry_cache(document: Drawing, source: Path) -> dict[str, Any]:
    """Сырые контуры и заливки. Сборка потом фильтрует их по выбранным слоям."""
    scale = drawing_to_meters(document)
    max_span = config.settings().max_contour_span_m
    fills: list[list[Any]] = []
    curves: list[list[Any]] = []
    layer_names: set[str] = set()

    def visit(entity: DXFEntity, layer: str, insert_layer: str, host_id: str) -> None:
        layer_names.add(layer)
        if insert_layer:
            layer_names.add(insert_layer)
        entity_type = entity.dxftype()
        if entity_type in CURVE_TYPES:
            for points, closed in _flattened_paths(entity, scale):
                if len(points) < 2 or _path_span(points) > max_span:
                    if len(points) >= 2:
                        _note("geometry_error", "contour_span_exceeded", [layer])
                    continue
                pairs = list(zip(points, points[1:]))
                if closed and len(points) >= 3:
                    pairs.append((points[-1], points[0]))
                for start, end in pairs:
                    curves.append([
                        layer, insert_layer,
                        float(start[0]), float(start[1]), float(end[0]), float(end[1]),
                    ])
        if entity_type not in FILL_TYPES and entity_type not in QUAD_TYPES and entity_type not in {"LWPOLYLINE", "POLYLINE"}:
            return
        kind = "h" if entity_type in FILL_TYPES else "q" if entity_type in QUAD_TYPES else "p"
        solid = bool(entity.dxf.get("solid_fill", 0)) if kind == "h" else False
        handle = str(entity.dxf.get("handle", "") or "")
        for outer, holes in _fill_rings(entity, scale):
            fills.append([
                kind, layer, insert_layer, int(solid), handle,
                _ring_xy(outer), [_ring_xy(hole) for hole in holes], host_id,
            ])

    for entity in document.modelspace():
        layer = str(entity.dxf.layer)
        visit(entity, layer, "", "")
        if not isinstance(entity, Insert):
            continue
        host_id = str(entity.dxf.get("handle", "") or "")
        for child, child_layer, _path in _iter_block_content(entity):
            visit(child, child_layer, layer, host_id)

    return {
        "version": GEOMETRY_CACHE_VERSION,
        "stamp": _file_stamp(source),
        "settings": _cache_settings(),
        "unit_status": drawing_unit_status(document),
        "layers": sorted(layer_names),
        "fills": fills,
        "curves": curves,
    }


def save_geometry_cache(folder: Path, source: Path, document: Drawing) -> Path | None:
    try:
        payload = collect_geometry_cache(document, source)
        path = _geometry_cache_path(folder, source)
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
    except Exception as error:
        print(f"Разбор не сохранён, при сборке чертёж будет прочитан снова: {error}")
        return None
    print(
        f"Разбор сохранён: {path.name}, заливок {len(payload['fills'])}, "
        f"отрезков {len(payload['curves'])}"
    )
    return path


def load_geometry_cache(folder: Path, source: Path) -> dict[str, Any] | None:
    path = _geometry_cache_path(folder, source)
    if not path.is_file() or not source.is_file():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        current = _file_stamp(source)
        stamp = payload.get("stamp") or {}
    except (OSError, ValueError, EOFError, gzip.BadGzipFile) as error:
        print(f"Сохранённый разбор не читается: {error}")
        return None
    if payload.get("version") != GEOMETRY_CACHE_VERSION:
        print("Сохранённый разбор старой схемы, чертёж будет прочитан снова")
        return None
    if stamp.get("path") != current["path"] or stamp.get("mtime_ns") != current["mtime_ns"] or stamp.get("size") != current["size"]:
        return None
    if payload.get("settings") != _cache_settings():
        print("Параметры спрямления изменились, чертёж будет прочитан снова")
        return None
    return payload


def _resolved_block_layer(layer: str, insert_layer: str, category_of) -> tuple[str, str | None]:
    """Как при обходе блока: общий слой вставки берёт её категорию, имя слоя остаётся своим."""
    chosen = category_of(layer)
    if (
        insert_layer
        and chosen is None
        and category_of(insert_layer)
        and is_generic_block_layer(layer)
        and not is_junk_layer(layer)
    ):
        return layer, category_of(insert_layer)
    return layer, chosen


def pieces_from_cache(
    payload: Mapping[str, Any],
    by_category: Mapping[str, Sequence[str]],
    geometry_source: str,
    geometry_by_layer: Mapping[str, str] | None = None,
) -> list[HatchPiece]:
    """Собирает фигуры из сохранённого разбора, без повторного чтения чертежа."""
    modes = {"fills", "curves", "both"}
    source_mode = geometry_source if geometry_source in modes else "fills"
    per_layer = {
        normalize_name(name): mode
        for name, mode in (geometry_by_layer or {}).items()
        if mode in modes
    }
    known = list(payload.get("layers") or [])

    def wants(layer: str, kind: str) -> bool:
        mode = per_layer.get(normalize_name(layer), source_mode)
        return mode == kind or mode == "both"

    fill_groups = {
        category: [name for name in names if wants(name, "fills")]
        for category, names in by_category.items()
    }
    curve_groups = {
        category: [name for name in names if wants(name, "curves")]
        for category, names in by_category.items()
    }
    diag = _begin_run()
    pieces_from_cache.diagnostics = diag
    if payload.get("version") not in (None, GEOMETRY_CACHE_VERSION):
        _note("unrecognized", "incompatible_cache", [str(payload.get("version"))])
        return []
    pieces: list[HatchPiece] = []
    if any(fill_groups.values()):
        category_of, _map = _category_lookup(
            fill_groups, True, None, match_leaf=False, known_layers=known,
        )
        orphan_rings: list[tuple[Any, ...]] = []
        for row in payload.get("fills") or []:
            kind, layer, insert_layer, _solid, handle, outer, holes = row[:7]
            stored_layer, chosen = _resolved_block_layer(str(layer), str(insert_layer or ""), category_of)
            outer_xyz = _ring_xyz(outer)
            hole_xyz = [_ring_xyz(hole) for hole in holes]
            block_path = ("block",) if insert_layer else ()
            host_id = str(row[7]) if len(row) > 7 else str(insert_layer or "")
            if kind == "h" and chosen:
                pieces.append(HatchPiece(chosen, stored_layer, outer_xyz, hole_xyz, handle, block_path, host_id))
            elif kind == "q" and chosen:
                pieces.append(HatchPiece(chosen, stored_layer, outer_xyz, hole_xyz, handle, block_path, host_id))
            elif kind == "p" and chosen and is_area_polyline_layer(stored_layer, chosen):
                pieces.append(HatchPiece(chosen, stored_layer, outer_xyz, hole_xyz, handle, block_path, host_id))
            elif (
                kind == "h"
                and not chosen
                and int(_solid or 0)
                and is_generic_block_layer(str(layer))
                and not is_junk_layer(str(layer))
            ):
                orphan_rings.append((outer_xyz, hole_xyz, str(handle or ""), block_path))
            elif not chosen and is_junk_layer(str(layer)):
                _note("excluded_by_user", "junk_layer", [str(layer), str(handle or "")])
            elif not chosen and kind == "h":
                _note("unrecognized", "no_category", [str(layer), str(handle or "")])
        _assign_orphan_rings(pieces, orphan_rings)
    if any(curve_groups.values()):
        category_of, layer_to_category = _category_lookup(
            curve_groups, True, None, match_leaf=False, known_layers=known,
        )
        site: list[tuple[tuple[float, float], tuple[float, float], str]] = []
        plants: list[tuple[tuple[float, float], tuple[float, float], str]] = []
        for layer, insert_layer, x1, y1, x2, y2 in payload.get("curves") or []:
            resolved = str(layer)
            if (
                insert_layer
                and category_of(resolved) is None
                and category_of(str(insert_layer))
                and is_generic_block_layer(resolved)
            ):
                resolved = str(insert_layer)
            category = category_of(resolved)
            if category is None:
                continue
            segment = ((float(x1), float(y1)), (float(x2), float(y2)), resolved)
            if _is_overlay(category, resolved):
                plants.append(segment)
            else:
                site.append(segment)
        max_span = config.settings().max_contour_span_m
        minimum = config.settings().min_arrangement_area_m2
        curve_pieces, _skipped = _curve_pieces_from_segments(site, category_of, layer_to_category)
        plant_pieces, _plant_skipped = _curve_pieces_from_segments(plants, category_of, layer_to_category)
        fill_contours: list[HatchPiece] = []
        if config.settings().contour_from_fills:
            for row in payload.get("fills") or []:
                kind, layer, insert_layer, _solid, handle, outer, holes = row[:7]
                if kind not in {"h", "q"}:
                    continue
                resolved = str(layer)
                if (
                    insert_layer
                    and category_of(resolved) is None
                    and category_of(str(insert_layer))
                    and is_generic_block_layer(resolved)
                ):
                    resolved = str(insert_layer)
                category = category_of(resolved)
                if category is None or per_layer.get(normalize_name(resolved), source_mode) != "curves":
                    continue
                if _path_span(outer) > max_span:
                    _note("geometry_error", "contour_span_exceeded", [resolved])
                    continue
                piece = _fill_contour_piece(
                    category, resolved, outer, holes or [], max_span, minimum, str(handle or ""),
                )
                if piece is not None:
                    fill_contours.append(piece)
        pieces.extend(_keep_compact_copies(curve_pieces + plant_pieces + fill_contours, max_span * 0.5))
    return pieces


def run_pipeline(
    path: str | Path,
    *,
    oda_exe: str | Path | None = None,
    classify: bool = True,
    by_category: Mapping[str, Sequence[str]] | None = None, # пример by_category={"building": ["ГП_Здания", "ГП_Крыльца"],"pavement": ["ГП_Тротуар"],"green": ["ГП_Газон"],}
    lock_groups: bool = False,
    classify_only: bool = False,
    geometry_source: str = "fills",
    geometry_by_layer: Mapping[str, str] | None = None,
    draw_preview: bool = False,
    run_blender: bool = True,
) -> dict[str, Any]:
    """Полный пайплайн. classify_only останавливается после списка слоёв."""
    cfg = config.settings()
    source_mode = geometry_source if geometry_source in {"fills", "curves", "both"} else "fills"
    oda = oda_exe if oda_exe is not None else (cfg.oda_converter or None)
    out = _result_dir()
    source_file = Path(path)
    cached = None
    document = None
    entity_totals: dict[str, int] = {}
    if lock_groups and by_category is not None and not draw_preview:
        cached = load_geometry_cache(out, source_file)
    cached_units = None
    if cached is not None:
        _status("Сборка из сохранённого разбора, чертёж повторно не читается")
        print(f"Сохранённый разбор: {_geometry_cache_path(out, source_file).name}")
        source = source_file
        layers = list(cached.get("layers") or [])
        dxf_path = (out / "_dxf") / f"{source_file.stem}.dxf"
        cached_units = unit_status_for_cache(cached, dxf_path if dxf_path.is_file() else None)
    else:
        document = open_drawing(path, dxf_dir=out / "_dxf", oda_exe=oda or None)
        source = _drawing_path(document, path)
        occupied = nonempty_layers(document)
        layers = [name for name, _total in occupied]
        entity_totals = {name: total for name, total in occupied}
        print(f"Слоёв с объектами: {len(layers)}. Пустые в классификацию не идут")
    if cached is not None:
        print(f"Слоёв в файле: {len(layers)}")

    selection: LayerSelection | None = None
    layers_json: Path | None = None
    surface_textures: dict[str, str] = {}
    classified_here = False
    if by_category is not None and lock_groups:
        groups = _confirmed_groups(by_category)
        _status("Генерация по подтверждённым слоям")
    elif by_category is not None:
        groups = refine_layer_groups(by_category, layers, entity_totals)
    elif classify:
        llm_down = False
        try:
            selection = select_target_layers(layers)
        except ChatGPTRouteError as error:
            llm_down = True
            _status(str(error))
            print(str(error))
            selection = LayerSelection(model=cfg.llm_model)
        except ConnectionError as error:
            llm_down = True
            _status("Модель не поднялась. Отбор слоёв по именам")
            print(f"Модель недоступна, слои отбираются по именам: {error}")
            selection = LayerSelection(model=cfg.llm_model)
        groups = refine_layer_groups(selection.by_category, layers, entity_totals)
        classified_here = True
        if llm_down:
            print("Слои отобраны по именам, без ответа модели.")
        print("Отобрано по категориям:")
        for category, names in groups.items():
            print(f"  {category}: {names}")
        if selection.invented:
            print("Модель придумала несуществующие имена:", selection.invented)
        _status("Подсчёт объектов на слоях")
        try:
            counts = count_layer_objects(document, groups)
        except Exception as error:
            print(f"Подсчёт объектов не удался: {error}")
            counts = {}
        for name, total in entity_totals.items():
            counts.setdefault(name, {"fills": 0, "curves": 0})["entities"] = int(total)
        texture_map: dict[str, str] | None = None
        surface_textures: dict[str, str] = {}
        asked = sorted({name for names in groups.values() for name in names})
        if asked and not llm_down:
            try:
                found = assign_surface_textures(asked)
            except ConnectionError as error:
                _status("Текстуры не назначены, модель недоступна")
                print(f"Текстуры не назначены: {error}")
            else:
                texture_map = {name: found.get(name, "none") for name in asked}
                surface_textures = {
                    name: key for name, key in texture_map.items() if key in SURFACE_TEXTURE_KEYS
                }
                chosen = ", ".join(f"{name}={key}" for name, key in sorted(surface_textures.items()))
                print(f"Текстуры: {chosen or 'нет'}")
        layers_json = _write_layers_json(
            out / f"{source.stem}_layers.json", selection, groups, layers, source, counts,
            textures=texture_map,
        )
        print(f"Классификация: {layers_json}")
        _status("Сохранение разбора чертежа")
        save_geometry_cache(out, source_file, document)
        if classify_only:
            _status("Слои разобраны. Проверьте список и запустите генерацию")
            return {
                "dxf": str(source),
                "layers": len(layers),
                "by_category": groups,
                "layers_json": str(layers_json),
                "geometry_source": source_mode,
                "underlay": {"layers": 0, "json": None, "blend": None},
            }
    else:
        raise ValueError("Нужна классификация слоёв или готовый by_category.")
    print("Типы после правки имён слоёв:")
    for category, names in groups.items():
        print(f"  {category}: {names}")

    if draw_preview:
        draw_classified_hatches(
            document, groups, show=False,
            save_path=str(out / f"{source.stem}_hatches.png"),
        )

    prepared = None
    if cached is not None:
        prepared = pieces_from_cache(cached, groups, source_mode, geometry_by_layer)
        print(f"Фигур из сохранённого разбора: {len(prepared)}")
    texture_names = sorted({name for names in groups.values() for name in names})
    if lock_groups:
        surface_textures = _textures_for_generation(
            _layers_json_path(out, source_file), texture_names,
        )
    elif not classified_here and texture_names:
        try:
            surface_textures = assign_surface_textures(texture_names)
        except ConnectionError as error:
            _status("Текстуры не назначены, модель недоступна")
            print(f"Текстуры не назначены: {error}")
        else:
            chosen = ", ".join(f"{name}={key}" for name, key in sorted(surface_textures.items()))
            print(f"Текстуры: {chosen or 'нет'}")
    underlay = export_blender_underlay(
        document, groups,
        json_path=str(out / f"{source.stem}_underlay.json"),
        blend_path=str(out / f"{source.stem}_underlay.blend"),
        run_blender=run_blender,
        lock_groups=lock_groups and by_category is not None,
        geometry_source=source_mode,
        geometry_by_layer=geometry_by_layer,
        prepared_pieces=prepared,
        source_label=source,
        surface_textures=surface_textures,
        unit_status=cached_units,
    )
    return {
        "dxf": str(source),
        "layers": len(layers),
        "by_category": groups,
        "layers_json": str(layers_json) if layers_json else "",
        "geometry_source": source_mode,
        "underlay": underlay,
    }


def export_blender_underlay(
    document: Drawing | None,
    by_category: Mapping[str, Sequence[str]],
    *,
    include_blocks: bool = True,
    json_path: str | Path | None = None,
    blend_path: str | Path | None = None,
    run_blender: bool = True,
    lock_groups: bool = False,
    geometry_source: str = "fills",
    geometry_by_layer: Mapping[str, str] | None = None,
    prepared_pieces: list[HatchPiece] | None = None,
    source_label: str | Path | None = None,
    surface_textures: Mapping[str, str] | None = None,
    unit_status: str | None = None,
) -> dict[str, Any]:
    """
    Каждый слой AutoCAD становится отдельной коллекцией. Без выдавливания:
    HATCH через earcut режется на треугольники в Z=0.
    geometry_by_layer задаёт источник полигонов слоя; остальным слоям — geometry_source.
    """
    modes = {"fills", "curves", "both"}
    source_mode = geometry_source if geometry_source in modes else "fills"
    per_layer = {
        normalize_name(name): mode
        for name, mode in (geometry_by_layer or {}).items()
        if mode in modes
    }

    def groups_for(kind: str) -> dict[str, list[str]]:
        chosen: dict[str, list[str]] = {}
        for category, names in by_category.items():
            for name in names:
                mode = per_layer.get(normalize_name(name), source_mode)
                if mode == kind or mode == "both":
                    chosen.setdefault(category, []).append(name)
        return chosen

    fill_groups = groups_for("fills")
    curve_groups = groups_for("curves")
    if fill_groups and curve_groups:
        _status("Сборка подложки из заливок и контуров")
    elif curve_groups:
        _status("Сборка подложки из контуров")
    else:
        _status("Сборка подложки из заливок")
    source = Path(source_label) if source_label is not None else _drawing_path(document)
    json_output = Path(json_path or OUTPUT_DIR / f"{source.stem}_underlay.json")
    blend_output = Path(blend_path or OUTPUT_DIR / f"{source.stem}_underlay.blend")

    pieces: list[HatchPiece] = []
    extract_curve_pieces.skipped_frames = 0
    if prepared_pieces is not None:
        pieces = list(prepared_pieces)
        fill_groups = {}
        curve_groups = {}
    if fill_groups:
        pieces.extend(extract_classified_hatches(
            document, fill_groups, include_blocks=include_blocks, lock_groups=lock_groups,
        ))
    if curve_groups:
        boundary_layers = [
            name
            for names in by_category.values()
            for name in names
            if per_layer.get(normalize_name(name), source_mode) == "curves"
        ]
        pieces.extend(extract_curve_pieces(
            document, curve_groups, include_blocks=include_blocks, lock_groups=lock_groups,
            fill_boundary_layers=boundary_layers,
        ))
    from_blocks = sum(1 for piece in pieces if piece.from_block)
    print(f"Фигур для подложки: {len(pieces)}")
    skipped_frames = int(getattr(extract_curve_pieces, "skipped_frames", 0) or 0)
    if not pieces:
        return {"layers": 0, "json": None, "blend": None, "skipped_frames": skipped_frames}

    faces = arrange_hatch_faces_by_layer(pieces)
    geometries = [item[0] for item in faces]
    origin_mode = str(config.settings().origin_mode or "mass")
    if origin_mode == "zero":
        origin = (0.0, 0.0)
    elif origin_mode == "bbox":
        origin = _bbox_origin(geometries)
    else:
        origin = _geometry_origin(geometries, [item[1] for item in faces])
    scale = float(config.settings().scene_scale or 1.0)
    if scale <= 0:
        scale = 1.0
    texture_by_name = {
        normalize_name(name): key
        for name, key in (surface_textures or {}).items()
        if key in SURFACE_TEXTURE_KEYS
    }
    from dxf_read.building_contract import visible_in_underlay

    layers_payload: list[dict[str, Any]] = []
    diagnostic_buildings: list[dict[str, Any]] = []
    for item in sorted(faces, key=lambda entry: entry[2]):
        geometry, category, layer = item[0], item[1], item[2]
        role = item[3] if len(item) > 3 else ""
        vertices, triangles, polygon_faces, polygon_areas = _layer_mesh(geometry, origin, scale)
        if not triangles:
            continue
        color = HATCH_DRAW_COLORS.get(category, (0.55, 0.55, 0.55))
        record = {
            "dxf_layer": layer,
            "category": category,
            "building_role": role,
            "color": list(color),
            "geometry": per_layer.get(normalize_name(layer), source_mode),
            "vertices": vertices,
            "faces": triangles,
            "polygon_faces": polygon_faces,
            "polygon_areas": polygon_areas,
        }
        texture = texture_by_name.get(normalize_name(layer))
        if texture:
            record["texture"] = texture
        if category == "building" and not visible_in_underlay(record):
            diagnostic = {
                "dxf_layer": layer,
                "category": category,
                "building_role": role,
                "polygon_areas": polygon_areas,
                "triangle_count": len(triangles),
            }
            if role == "part":
                diagnostic["rings"] = [
                    [[round(float(x), 4), round(float(y), 4)] for x, y in polygon.exterior.coords]
                    for polygon in _iter_shapely_polygons(geometry)
                ]
            diagnostic_buildings.append(diagnostic)
            print(f"  слой {layer!r}: роль {role or 'без роли'}, в видимую подложку не входит")
            continue
        layers_payload.append(record)
        print(f"  слой {layer!r}: {len(vertices)} вершин, {len(triangles)} треугольников")

    payload = {
        "source": str(source),
        "units": "meters" if _export_unit_status(document, unit_status) == "header" else "unknown",
        "kind": "hatch_underlay",
        "scale": scale,
        "origin_mode": origin_mode,
        "origin": [round(origin[0], 4), round(origin[1], 4)],
        "root_collection": ROOT_COLLECTION,
        "layers": layers_payload,
        "diagnostic_buildings": diagnostic_buildings,
    }
    json_output.parent.mkdir(parents=True, exist_ok=True)
    with json_output.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False)
    print(f"JSON подложки: {json_output}")

    if not run_blender:
        return {
            "layers": len(layers_payload),
            "json": str(json_output),
            "blend": None,
            "from_blocks": from_blocks,
        }

    blender = _find_blender()
    script = UNDERLAY_SCRIPT
    if blender is None:
        print(
            "Blender не найден. Соберите .blend командой:\n"
            f"  blender --background --python {script} -- "
            f"{json_output} {blend_output}"
        )
        return {
            "layers": len(layers_payload),
            "json": str(json_output),
            "blend": None,
            "from_blocks": from_blocks,
        }

    import subprocess

    blend_output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(blender),
        "--background",
        "--python",
        str(script),
        "--",
        str(json_output.resolve()),
        str(blend_output.resolve()),
    ]
    print("Blender:", blender)
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        print(f"Blender завершился с кодом {completed.returncode}")
        return {
            "layers": len(layers_payload),
            "json": str(json_output),
            "blend": None,
            "from_blocks": from_blocks,
        }
    print(f"BLEND: {blend_output}")
    return {
        "layers": len(layers_payload),
        "json": str(json_output),
        "blend": str(blend_output),
        "from_blocks": from_blocks,
    }

def _focus_axes_on_geometries(axes: Any, geometries: Sequence[BaseGeometry]) -> None:
    xs: list[float] = []
    ys: list[float] = []
    for geometry in geometries:
        if geometry is None or geometry.is_empty:
            continue
        min_x, min_y, max_x, max_y = geometry.bounds
        xs.extend((min_x, max_x))
        ys.extend((min_y, max_y))
    if not xs:
        return
    pad_x = (max(xs) - min(xs)) * 0.08 or 1.0
    pad_y = (max(ys) - min(ys)) * 0.08 or 1.0
    axes.set_xlim(min(xs) - pad_x, max(xs) + pad_x)
    axes.set_ylim(min(ys) - pad_y, max(ys) + pad_y)


