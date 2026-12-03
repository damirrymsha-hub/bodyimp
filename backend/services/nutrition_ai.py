# -*- coding: utf-8 -*-
"""
Пайплайн анализа еды v2 («курс на точность»):
  1. ИИ (few-shot) распознаёт СОСТАВ и ГРАММЫ, а не итоговые калории.
  2. Ансамбль: две модели параллельно, выбираем результат с бОльшей долей
     совпадений со справочником КБЖУ.
  3. Цифры считает food_resolver из проверенной базы (RAG), фолбэк — оценки
     модели на 100 г, пропущенные через проверку Этуотера.
Формат ответа совместим со старым (name/portion_g/calories/.../items).
"""
import asyncio
import json
import logging
import os
import re
import math
import time

import httpx

from services.openrouter_service import (
    OPENROUTER_API_KEY,
    OPENROUTER_BASE_URL,
    VISION_MODELS,
    compress_image_base64,
)
from services.food_resolver import resolve_items, weighed_food
from services.ai_errors import AnalysisError, provider_error

logger = logging.getLogger(__name__)

# Ансамбль можно выключить переменной окружения AI_ENSEMBLE=0 (напр., для evals).
ENSEMBLE_ENABLED = os.getenv("AI_ENSEMBLE", "0") != "0"
# Общий бюджет короче клиентского таймаута; модели не вызываются повторно.
ANALYSIS_TIMEOUT = 38.0
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "").strip() or "gpt-5.4-mini"
PRIMARY_TIMEOUT = 16.0
_openai_retry_at = 0.0
_client: httpx.AsyncClient | None = None
_model_cooldown = {}
_account_cooldown = None

# Схема передаётся провайдеру: одной просьбы «ответь JSON» недостаточно.
RECOGNITION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["dish", "items", "confidence", "error"],
    "properties": {
        "dish": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "error": {"type": ["string", "null"], "enum": ["no_food", None]},
        "items": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["name", "grams", "kcal_100", "protein_100", "fat_100", "carbs_100"],
            "properties": {
                "name": {"type": "string"},
                **{field: {"type": "number"} for field in
                   ("grams", "kcal_100", "protein_100", "fat_100", "carbs_100")},
            },
        }},
    },
}


class RecognitionFormatError(ValueError):
    """Код ошибки не содержит пользовательского ввода или ответа модели."""


class RecognitionRefused(AnalysisError):
    """Отказ модели окончателен для данного запроса."""


def _http_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=30.0)
    return _client


async def close_client():
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def free_models() -> list[str]:
    # Старая конфигурация может содержать платные модели. Резерв всегда бесплатный.
    configured = (m for m in VISION_MODELS if m == "openrouter/free" or m.endswith(":free"))
    return list(dict.fromkeys(configured))[:4] or ["openrouter/free"]


# Few-shot примеры: показываем модели, КАК раскладывать еду на позиции и граммы.
# Значения kcal_100 и т.п. — реалистичные, чтобы фолбэк без базы тоже был точнее.
FEW_SHOT_EXAMPLES = """Examples:

User: 2 яйца и тост с маслом
Answer: {"dish":"Яйца с тостом и маслом","items":[{"name":"яйцо варёное","grams":110,"kcal_100":155,"protein_100":13,"fat_100":11,"carbs_100":1},{"name":"хлеб белый","grams":30,"kcal_100":265,"protein_100":7.6,"fat_100":3.2,"carbs_100":50},{"name":"масло сливочное","grams":10,"kcal_100":717,"protein_100":0.9,"fat_100":81,"carbs_100":0.1}],"confidence":"high"}

User: тарелка борща со сметаной и кусок чёрного хлеба
Answer: {"dish":"Борщ со сметаной и хлебом","items":[{"name":"борщ","grams":350,"kcal_100":45,"protein_100":2.5,"fat_100":1.5,"carbs_100":6},{"name":"сметана","grams":25,"kcal_100":190,"protein_100":2.5,"fat_100":18,"carbs_100":3.4},{"name":"хлеб чёрный","grams":35,"kcal_100":259,"protein_100":6.6,"fat_100":1.2,"carbs_100":54}],"confidence":"high"}

User: гречка с куриной грудкой, примерно 300 грамм
Answer: {"dish":"Гречка с куриной грудкой","items":[{"name":"гречка отварная","grams":180,"kcal_100":110,"protein_100":4,"fat_100":1.1,"carbs_100":21},{"name":"куриная грудка","grams":120,"kcal_100":165,"protein_100":31,"fat_100":3.6,"carbs_100":0}],"confidence":"medium"}

User: капучино и круассан
Answer: {"dish":"Капучино с круассаном","items":[{"name":"кофе с молоком","grams":250,"kcal_100":40,"protein_100":1.7,"fat_100":1.8,"carbs_100":4},{"name":"круассан","grams":60,"kcal_100":406,"protein_100":8,"fat_100":21,"carbs_100":46}],"confidence":"high"}

User: большая порция плова
Answer: {"dish":"Плов","items":[{"name":"плов","grams":400,"kcal_100":190,"protein_100":8,"fat_100":8,"carbs_100":22}],"confidence":"medium"}
"""

RECOGNIZE_SYSTEM_PROMPT = f"""You are a nutrition analyst. Decompose the food (described in text or shown in a photo) into individual items with realistic gram weights for a typical Russian diet.

Rules:
- item "name": Russian, nominative case, singular, generic product name (e.g. "борщ", "куриная грудка", "хлеб белый").
- "grams": realistic edible weight. If quantity given by user — respect it. Typical portions: суп тарелка 300-350г, гарнир 150-200г, мясо/рыба 100-150г, хлеб ломтик 30-35г, сметана ложка 25г, масло на тост 10г, стакан напитка 250мл≈250г.
- Also give your own per-100g estimate: kcal_100, protein_100, fat_100, carbs_100 (numbers).
- "confidence": high | medium | low.
- Include "error": null for food. If there is NO food/drink, respond {{"dish":"","items":[],"confidence":"low","error":"no_food"}}.
Respond ONLY with a JSON object, no markdown, no explanations.

{FEW_SHOT_EXAMPLES}"""


def _extract_json(content: str) -> dict:
    """Снимает обёртку, но не достраивает обрезанные данные о порции."""
    content = (content or "").strip()
    if "```" in content:
        for part in content.split("```"):
            part = part.strip()
            if part.startswith("json"):
                part = part[4:].strip()
            if part.startswith("{"):
                content = part
                break
    if not content.startswith("{"):
        m = re.search(r"\{.*\}", content, re.DOTALL)
        if not m:
            raise json.JSONDecodeError("no JSON found", content, 0)
        content = m.group(0)
    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        raise RecognitionFormatError("invalid_json") from exc


async def _recognize(model: str, user_content, *, direct: bool = False) -> dict:
    """Один запрос распознавания состава к конкретной модели."""
    headers = {
        "Authorization": f"Bearer {OPENAI_API_KEY if direct else OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "food_recognition", "strict": True, "schema": RECOGNITION_SCHEMA,
        }},
        "messages": [
            {"role": "system", "content": RECOGNIZE_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }
    if direct:
        base_url = "https://api.openai.com/v1"
        payload.update(max_completion_tokens=1800, store=False)
    else:
        base_url = OPENROUTER_BASE_URL
        headers.update({"HTTP-Referer": "https://bodyimp.app", "X-Title": "BodyImp"})
        payload.update(max_tokens=1800, temperature=0.1, provider={"require_parameters": True}, reasoning={"enabled": False})
    r = await _http_client().post(f"{base_url}/chat/completions", headers=headers, json=payload)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        raise RecognitionFormatError("invalid_response")
    choices = data.get("choices") or [{}]
    if not isinstance(choices, list) or not isinstance(choices[0], dict):
        raise RecognitionFormatError("invalid_choices")
    choice = choices[0]
    err = data.get("error") or choice.get("error")
    if isinstance(err, dict) and err.get("code") in ("content_policy_violation", "content_filter", "moderation_blocked"):
        raise RecognitionRefused("Модель не смогла обработать этот ввод. Попробуй другое описание или фото.", status=422)
    if err or r.is_error:
        failure = provider_error(r, err)
        logger.warning("AI provider model=%s status=%s retry_after=%s", model, r.status_code, failure.retry_after)
        raise failure
    # Только технические метаданные: помогают отличить лимит токенов от неверной схемы.
    finish = choice.get("finish_reason")
    message = choice.get("message") or {}
    if not isinstance(message, dict):
        raise RecognitionFormatError("invalid_message")
    if finish == "content_filter" or message.get("refusal"):
        raise RecognitionRefused("Модель не смогла обработать этот ввод. Попробуй другое описание или фото.", status=422)
    logger.info("AI completion requested=%s actual=%s finish=%s", model, data.get("model"), finish)
    if finish == "length":
        raise RecognitionFormatError("truncated_output")
    content = message.get("content", "")
    if isinstance(content, list):
        content = "".join(block.get("text", "") for block in content
                          if isinstance(block, dict) and isinstance(block.get("text"), str))
    if not content:
        raise RecognitionFormatError("empty_content")
    if not isinstance(content, str):
        raise RecognitionFormatError("invalid_content_type")
    result = _extract_json(content)
    if not isinstance(result, dict):
        raise RecognitionFormatError("invalid_object")
    if result.get("error") == "no_food":
        return result
    items = result.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 50:
        raise RecognitionFormatError("invalid_items")
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise RecognitionFormatError("invalid_item_name")
        for field in ("grams", "kcal_100", "protein_100", "fat_100", "carbs_100"):
            value = item.get(field)
            # Некоторые провайдеры сериализуют числа строками; единицы и пустые значения не угадываем.
            if isinstance(value, str) and re.fullmatch(r"\d+(?:[.,]\d+)?", value.strip()):
                value = float(value.strip().replace(",", "."))
                item[field] = value
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise RecognitionFormatError("invalid_number_" + field)
        if item["grams"] <= 0:
            raise RecognitionFormatError("invalid_weight")
    logger.info("AI recognition succeeded model=%s items=%d", model, len(items))
    return result


def _finalize(recognition: dict, model: str) -> dict | None:
    """Резолвит распознанные позиции через базу; None — если позиций нет."""
    items = recognition.get("items") or []
    if not isinstance(items, list) or not items:
        return None
    resolved = resolve_items(items)
    if resolved["items_total"] == 0:
        return None
    match_ratio = resolved["db_matched"] / resolved["items_total"]

    confidence = str(recognition.get("confidence", "medium"))
    if match_ratio >= 0.99 and confidence == "medium":
        confidence = "high"  # все позиции из проверенной базы

    return {
        "name": str(recognition.get("dish") or "Блюдо")[:120],
        "portion_g": resolved["portion_g"],
        "calories": resolved["calories"],
        "protein_g": resolved["protein_g"],
        "fat_g": resolved["fat_g"],
        "carbs_g": resolved["carbs_g"],
        "confidence": confidence,
        "items": [f"{i['name']} ({i['grams']} г)" for i in resolved["items"]],
        # Диагностика (фронтенд игнорирует лишние поля):
        "method": f"rag:{resolved['db_matched']}/{resolved['items_total']}",
        "model": model,
        "_match_ratio": match_ratio,
    }


async def analyze_v2(user_content) -> dict:
    """Единый бюджет времени включает весь перебор, а не каждую попытку отдельно."""
    global _openai_retry_at
    if not (OPENAI_API_KEY or OPENROUTER_API_KEY):
        raise AnalysisError("Сервис ИИ не настроен. Сообщи владельцу приложения.", terminal=True)
    try:
        async with asyncio.timeout(ANALYSIS_TIMEOUT):
            fallback_ready = OPENROUTER_API_KEY and not (
                _account_cooldown and _account_cooldown[0] > time.monotonic())
            if OPENAI_API_KEY and (not fallback_ready or time.monotonic() >= _openai_retry_at):
                try:
                    async with asyncio.timeout(PRIMARY_TIMEOUT if fallback_ready else ANALYSIS_TIMEOUT):
                        recognition = await _recognize(OPENAI_MODEL, user_content, direct=True)
                    if recognition.get("error") == "no_food":
                        return {"error": "no_food"}
                    final = _finalize(recognition, OPENAI_MODEL)
                    if final is None:
                        raise RecognitionFormatError("empty_result")
                    final.pop("_match_ratio", None)
                    return final
                except RecognitionRefused:
                    raise
                except (AnalysisError, httpx.HTTPError, TimeoutError, ValueError) as exc:
                    logger.warning("OpenAI unavailable reason=%s fallback=%s", type(exc).__name__, bool(fallback_ready))
                    if not fallback_ready:
                        if isinstance(exc, (AnalysisError, TimeoutError)):
                            raise
                        raise AnalysisError("Не удалось получить ответ от OpenAI.", status=502) from exc
                    if isinstance(exc, AnalysisError) and (exc.terminal or exc.retry_after):
                        _openai_retry_at = time.monotonic() + (exc.retry_after or 60)
            if _account_cooldown and _account_cooldown[0] > time.monotonic():
                raise _account_cooldown[1]
            return await _analyze_candidates(user_content)
    except TimeoutError:
        raise AnalysisError("ИИ не успел ответить. Попробуй ещё раз позже.", status=504)


async def _analyze_candidates(user_content) -> dict:
    global _account_cooldown
    candidates = []
    no_food = False
    last_error = None
    # Ансамбль сохраняется как явная настройка; по умолчанию экономим квоту.
    for model in free_models():
        cooldown = _model_cooldown.get(model)
        if cooldown and cooldown[0] > time.monotonic():
            last_error = cooldown[1]
            continue
        try:
            recognition = await _recognize(model, user_content)
            if recognition.get("error") == "no_food":
                no_food = True
                if not ENSEMBLE_ENABLED:
                    return {"error": "no_food"}
                continue
            final = _finalize(recognition, model)
            if final:
                candidates.append(final)
                if not ENSEMBLE_ENABLED or len(candidates) >= 2:
                    break
        except RecognitionRefused:
            raise
        except AnalysisError as exc:
            last_error = exc
            if exc.terminal:
                if exc.retry_after:
                    _account_cooldown = (time.monotonic() + exc.retry_after, exc)
                if candidates:
                    break
                raise
            if exc.retry_after:
                _model_cooldown[model] = (time.monotonic() + exc.retry_after, exc)
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            reason = str(exc) if isinstance(exc, RecognitionFormatError) else type(exc).__name__
            logger.warning("AI invalid response model=%s reason=%s", model, reason)
            last_error = AnalysisError("Не удалось получить корректный ответ ИИ. Попробуй позже.", status=502)
    if not candidates:
        if no_food:
            return {"error": "no_food"}
        raise last_error or AnalysisError("Не удалось получить ответ ИИ. Попробуй позже.")
    candidates.sort(key=lambda c: c["_match_ratio"], reverse=True)
    best = candidates[0]
    if len(candidates) == 2:
        a, b = candidates[0]["calories"], candidates[1]["calories"]
        agree = min(a, b) / max(a, b) if max(a, b) > 0 else 1
        best["method"] += f"|ensemble:{'agree' if agree >= 0.7 else 'disagree'}"
    best.pop("_match_ratio", None)
    return best


async def analyze_text_v2(description: str) -> dict:
    """Анализ текстового описания через пайплайн v2."""
    local = weighed_food(description)
    if local is not None:
        return local
    return await analyze_v2(description.strip())


async def analyze_photo_v2(image_base64: str, mime_type: str = "image/jpeg") -> dict:
    """Анализ фото через пайплайн v2 (то же распознавание состава)."""
    try:
        image_base64 = await asyncio.to_thread(compress_image_base64, image_base64, max_size_kb=400)
    except ValueError:
        raise AnalysisError("Не удалось прочитать фото. Выбери JPEG, PNG или WebP.", status=400)
    mime_type = "image/jpeg"  # После нормализации байты всегда соответствуют MIME.
    content = [
        {
            "type": "image_url",
            "image_url": {"url": f"data:{mime_type};base64,{image_base64}"},
        },
        {"type": "text", "text": "Разложи еду на фото на позиции и граммы."},
    ]
    return await analyze_v2(content)
