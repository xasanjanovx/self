"""Картинки для вакансий: Nano Banana 2.1 ТОЛЬКО через Vertex AI + логотип @ishdasiz снизу слева (07.10).

Его выбор: самая качественная версия — «Nano Banana 2.1» (gemini-nano-banana-2.1), запасная — Nano Banana 2 (gemini-3.1-flash-image).
Расход — с кредита Google Cloud ($300). AI Studio для картинок НЕ используем никогда («AI Studio вообще не надо»): Vertex не ответил —
картинки не будет, карточка уйдёт к нему без неё, с кнопкой «Другая картинка». Работает независимо от переключателя «Gemini через…»
в настройках и не трогает его состояние (пауза ключа и «модели нет» относятся к текстовым запросам).
На баннере — текст вакансии на узбекской латинице (должность, зарплата, место, график, плюс, телефон) по его промпту
vacancy.build_poster_prompt (по его референсам — тёмный/светлый дизайн с акцентом); левый нижний угол оставлен под логотип.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx

from . import billing, gcloud
from . import vacancy as vac
from .ai import VacancyData

logger = logging.getLogger(__name__)

MODELS = ("gemini-nano-banana-2.1", "gemini-3.1-flash-image")
ASPECT = "3:2"                        # как референсы: 1536×1024 — больше места под дизайн, чем у 16:9
IMAGE_SIZE = "2K"                     # базовый размер для шаблонов; для фирменного баннера ISHDASIZ — 1K ниже
BRAND_IMAGE_SIZE = "1K"               # 18.12 A/B тест: 1K (1024×1024) визуально не отличим от 2K в Telegram, на 36% дешевле ($0.042 vs $0.066) и в 1.6× быстрее
LOGO_LIGHT = Path(__file__).parent / "assets" / "ishdasiz_logo_light.png"   # для тёмных фонов
LOGO_NAVY = Path(__file__).parent / "assets" / "ishdasiz_logo_navy.png"     # для светлых (scripts/make_logo.py)
BRAND_REF = Path(__file__).parent / "assets" / "ishdasiz_brand_ref.jpg"     # фирменный референс ISHDASIZ (Пример 1/3)
LIGHT_BACKGROUND = 123                # средняя яркость фона под буквами; выше — тёмно-синий логотип (середина между яркостью светлого ≈215 и синего ≈32)
LOGO_WIDTH_SHARE = 0.27               # ширина логотипа — доля ширины картинки
LOGO_MARGIN_SHARE = 0.03              # отступ от левого и нижнего края
_RETRY = {429, 500, 502, 503, 504}
_client: Any = None


class ImageError(RuntimeError):
    """Картинку получить не удалось (Vertex не ответил)."""


def _http() -> Any:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0))
    return _client


def build_prompt(data: VacancyData, scene: str | None = None, design: dict | str | None = None) -> str:
    """Дизайн-бриф постера (vacancy.build_poster_prompt): тёмный стиль с акцентом, двухцветный заголовок, карточки зарплаты и графика,
    ряд преимуществ, карточка контактов, бейдж возраста, фото людей; все тексты точно, на узбекской латинице; левый нижний угол пустой под логотип."""
    return vac.build_poster_prompt(data, scene=scene, design=design)


def _extract(data: dict[str, Any]) -> bytes | None:
    for candidate in data.get("candidates") or []:
        for part in (candidate.get("content") or {}).get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data") or {}
            if inline.get("data"):
                return base64.b64decode(inline["data"])
    return None


def _payload(
    prompt: str,
    aspect: str = "",
    size: str | None = None,
    *,
    ref_image: bytes | None = None,
    ref_mime: str = "image/jpeg",
) -> dict[str, Any]:
    config: dict[str, Any] = {"aspectRatio": aspect or ASPECT}
    if size is None:
        size = IMAGE_SIZE
    if size:
        config["imageSize"] = size
    parts: list[dict[str, Any]] = []
    if ref_image:
        parts.append({"inline_data": {"mime_type": ref_mime, "data": base64.b64encode(ref_image).decode()}})
    parts.append({"text": prompt})
    return {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": config},
    }


async def _try(client: Any, url: str, headers: dict[str, str], payload: dict[str, Any]) -> tuple[int | None, dict[str, Any] | None, str]:
    """Один запрос с одним повтором на временные сбои. → (код, json, текст ошибки)."""
    status: int | None = None
    text = ""
    for attempt in (1, 2):
        if reason := gcloud.guard_block_reason():
            raise ImageError(f"Защита депозита. {reason}")
        try:
            response = await client.post(url, json=payload, headers=headers)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            status, text = None, type(exc).__name__
        else:
            status, text = response.status_code, ""
            if status == 200:
                return status, response.json(), ""
            text = response.text[:300]
            if status not in _RETRY:
                break
        if attempt == 1:
            await asyncio.sleep(10 if status == 429 else 3)
    return status, None, text


async def generate(
    prompt: str,
    *,
    client: Any | None = None,
    models: tuple[str, ...] | None = None,
    aspect: str = "",
    size: str | None = None,
    ref_image: bytes | None = None,
    ref_mime: str = "image/jpeg",
) -> tuple[bytes, str]:
    """Картинка по промпту (и опциональному референсу) через Vertex → (байты, имя модели). Бросает ImageError, если не вышло."""
    if not gcloud.vertex_key():
        raise ImageError("нет VERTEX_API_KEY — картинки только через Vertex AI")
    if reason := gcloud.guard_block_reason():
        raise ImageError(f"Защита депозита. {reason}")
    client = client or _http()
    errors: list[str] = []
    for model in models or MODELS:
        status, data, text = await _try(
            client, gcloud.url(model, "generateContent"), gcloud.headers(),
            _payload(prompt, aspect, size, ref_image=ref_image, ref_mime=ref_mime),
        )
        if status == 400 and "size" in text.lower() and (size is None and IMAGE_SIZE or size):
            # эта модель размера не знает — тот же запрос без imageSize
            status, data, text = await _try(
                client, gcloud.url(model, "generateContent"), gcloud.headers(),
                _payload(prompt, aspect, "", ref_image=ref_image, ref_mime=ref_mime),
            )
        if data is not None:
            image = _extract(data)
            if image:
                billing.record(model, data.get("usageMetadata"), kind="image", provider="vertex")
                return image, model
            errors.append(f"{model}: {(data.get('promptFeedback') or {}).get('blockReason') or 'ответ без картинки'}")
            continue
        errors.append(f"{model}: {status} {text[:80]}")
        if status in {401, 403}:   # ключ не пускают — вторая модель не поможет
            raise ImageError("Vertex не пускает ключ: " + errors[-1])
    raise ImageError("; ".join(errors)[:400])


async def edit_image(
    image: bytes,
    instruction: str,
    *,
    mime_type: str = "image/jpeg",
    aspect: str = "",
) -> tuple[bytes, str]:
    """Редактирование/улучшение присланного пользователем фото через Nano Banana 2.1."""
    raw, model = await generate(instruction, ref_image=image, ref_mime=mime_type, aspect=aspect or ASPECT)
    return normalize_for_telegram(raw), model


def normalize_for_telegram(image: bytes, *, max_side: int = 2048, max_bytes: int = 4_500_000) -> bytes:
    """Гарантирует валидный RGB JPEG в пределах лимитов Telegram (убирает TelegramBadRequest: IMAGE_PROCESS_FAILED)."""
    from PIL import Image

    im = Image.open(BytesIO(image))
    if im.mode != "RGB":
        im = im.convert("RGB")
    w, h = im.size
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    for quality in (92, 86, 78):
        out = BytesIO()
        im.save(out, "JPEG", quality=quality, optimize=True, subsampling=0 if quality >= 90 else 1)
        data = out.getvalue()
        if len(data) <= max_bytes or quality == 78:
            return data
    return data


def add_logo(image: bytes, *, logo_path: Path | None = None) -> bytes:
    """Логотип канала — в левый нижний угол, без жёлтой плашки: на тёмном фоне — светлая версия (жёлтый круг и слово, белый слоган),
    на светлом — тёмно-синяя; какая нужна — по яркости фона под ним. Мягкая тень, чтобы сидел на фото. На выходе JPEG (в Telegram он
    легче PNG от модели)."""
    import numpy as np
    from PIL import Image, ImageFilter

    base = Image.open(BytesIO(image)).convert("RGBA")
    if max(base.size) > 2048:
        scale = 2048 / max(base.size)
        base = base.resize((max(1, round(base.width * scale)), max(1, round(base.height * scale))), Image.LANCZOS)
    width = max(40, int(base.width * LOGO_WIDTH_SHARE))
    margin = int(base.width * LOGO_MARGIN_SHARE)
    source = Image.open(logo_path or LOGO_LIGHT).convert("RGBA")
    height = max(1, round(source.height * width / source.width))
    x, y = margin, base.height - height - margin
    logo = source.resize((width, height), Image.LANCZOS)
    dark_background = True
    if logo_path is None:
        # яркость фона именно под буквами и кругом (а не всего угла): красная волна под половиной слова — это тёмный фон
        weights = np.asarray(logo.split()[3], dtype=np.float32) / 255.0
        under = np.asarray(base.crop((x, y, x + width, y + height)).convert("L"), dtype=np.float32)
        brightness = float((under * weights).sum() / max(1.0, weights.sum()))
        dark_background = brightness <= LIGHT_BACKGROUND
        if not dark_background:
            logo = Image.open(LOGO_NAVY).convert("RGBA").resize((width, height), Image.LANCZOS)
    # мягкая тень под светлым логотипом и светлый ореол вокруг тёмно-синего: читается и на красной волне, и на пёстром фото
    if dark_background:
        color, strength, offset, radius = (0, 0, 0), 0.55, max(2, height // 30), max(2, height // 14)
    else:
        color, strength, offset, radius = (255, 255, 255), 0.9, 0, max(2, height // 10)
    mask = Image.new("L", base.size, 0)
    mask.paste(logo.split()[3].point(lambda a: int(a * strength)), (x, y + offset))
    glow = Image.new("RGBA", base.size, color + (0,))
    glow.putalpha(mask.filter(ImageFilter.GaussianBlur(radius)))
    base = Image.alpha_composite(base, glow)
    base.alpha_composite(logo, (x, y))
    out = BytesIO()
    base.convert("RGB").save(out, "JPEG", quality=92, optimize=True, subsampling=0)
    data = out.getvalue()
    return data if len(data) <= 4_500_000 else normalize_for_telegram(data)


ATTEMPTS = 3                          # столько раз перерисовываем, если проверка баннера не прошла
_INSPECT_PROMPT = (
    "Это рекламный баннер вакансии. Прочитай ВЕСЬ текст на нём дословно, ничего не исправляя и не додумывая, "
    "и проверь, соответствует ли фотография на баннере указанной профессии и сфере компании.\n"
    'Ответь ТОЛЬКО JSON: {"lines":["строка 1","строка 2"],"text_in_bottom_left":false,"photo_matches_job":true,"photo_issue":""}.\n'
    "- text_in_bottom_left: true, только если в левом нижнем углу (левая треть ширины, нижние 20% высоты) есть текст, цифры, значок, "
    "иконка или часть карточки с содержимым. Пустая плашка, градиент, полоса или простой фон — это false.\n"
    "- photo_matches_job: false, если на фото изображена явно ЧУЖАЯ профессия/среда (например, автомеханик или диски машин для офисной/IT/поварской вакансии, "
    "или врач для продавца); true — если фото подходит по смыслу профессии и компании.\n"
    "- photo_issue: коротко (3–8 слов по-русски), что не так с фото, если photo_matches_job=false; иначе пустая строка."
)


@dataclass
class Banner:
    image: bytes
    warning: str | None = None        # проверка не прошла и после перерисовок — владельцу скажем, что сверить
    design: str = ""                  # какой дизайн из vacancy.DESIGNS нарисован


def _salary_numbers(salary: str | None) -> list[str]:
    """Числа из зарплаты вакансии цифрами без пробелов: «4 000 000 so'mdan» → ['4000000']. Короткие (до 3 цифр) не сверяем."""
    return [d for chunk in re.findall(r"\d[\d\s.,]*\d", salary or "") if len(d := re.sub(r"\D", "", chunk)) >= 4]


async def inspect(raw: bytes, data: VacancyData, *, expect_empty_corner: bool = True) -> tuple[bool | None, str]:
    """Нейросеть (Vertex) читает текст с готового баннера и сверяет фото:
    телефон, сумма зарплаты, заголовок и соответствие фото профессии должны совпасть.
    → (True, "") всё сошлось | (False, причина) | (None, "") проверить не вышло."""
    from PIL import Image

    from .ai import extract_json, fast_lite_model, vertex_only
    from .context import ai

    answer = None
    buf = BytesIO()
    Image.open(BytesIO(raw)).convert("RGB").save(buf, "JPEG", quality=85)
    job_hint = f"\nОЖИДАЕМАЯ ВАКАНСИЯ: {data.headline}" + (f" ({data.company})" if data.company else "")
    parts = [
        {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}},
        {"text": _INSPECT_PROMPT + job_hint},
    ]
    for attempt in (1, 2, 3):
        try:
            with vertex_only():
                answer = extract_json(
                    await ai.generate(
                        parts,
                        model=fast_lite_model(),
                        temperature=0.0,
                        json_mode=True,
                        thinking_budget=0,
                        max_tokens=800,
                    )
                )
            if isinstance(answer, dict):
                break
            answer = None
        except Exception as exc:
            logger.warning("image_gen: проверка баннера, попытка %d: %s", attempt, exc)
        if attempt < 3:
            await asyncio.sleep(8)    # чаще всего 429: общий лимит запросов Vertex в минуту
    if answer is None:
        return None, ""
    problems = []
    if expect_empty_corner and answer.get("text_in_bottom_left"):
        problems.append("в левом нижнем углу есть текст — там ляжет логотип")
    if answer.get("photo_matches_job") is False:
        issue = str(answer.get("photo_issue") or "").strip()
        problems.append(f"фото не подходит к вакансии ({issue})" if issue else "фото на баннере не подходит к профессии")
    seen = re.sub(r"\D", "", " ".join(str(x) for x in answer.get("lines") or []))
    first_phone = re.sub(r"\D", "", (data.phone or "").split("|")[0])[-9:]
    if len(first_phone) == 9 and first_phone not in seen:
        problems.append("телефон на картинке не совпал с вакансией")
    if any(number not in seen for number in _salary_numbers(data.short_salary or data.salary)):   # сверяем то, что нарисовано
        problems.append("сумма зарплаты на картинке не совпала с вакансией")
    spoken = " ".join(str(x) for x in answer.get("lines") or []).upper()
    # Защита от утечки текста из референсного шаблона (Premio Avtotuning / 990084444)
    if "PREMIO" in spoken and "PREMIO" not in (data.company or "").upper() and "PREMIO" not in (data.headline or "").upper():
        problems.append("на баннере остался чужой текст из шаблона (Premio)")
    if "990084444" in seen and first_phone != "990084444":
        problems.append("на баннере остался чужой телефон из шаблона")
    expected = vac.poster_title(data).upper()
    stutter = re.search(r"\b([A-ZА-ЯЁ]{3,})\s+\1\b", spoken)
    if stutter and f"{stutter.group(1)} {stutter.group(1)}" not in expected:     # «SEH SEH»: модель задвоила слово
        problems.append(f"на картинке задвоено слово «{stutter.group(1)}»")
    letters = re.sub(r"[^0-9A-ZА-ЯЁ]", "", spoken)
    words = [w for w in (re.sub(r"[^0-9A-ZА-ЯЁ]", "", word) for word in vac.poster_title(data).upper().split()) if len(w) >= 4]
    if any(word not in letters for word in words):
        problems.append("заголовок на картинке не совпал с вакансией")
    return not problems, "; ".join(problems)


async def vacancy_brand_image(
    data: VacancyData,
    scene: str | None = None,
    *,
    variation: int = 0,
    extra_note: str | None = None,
) -> Banner:
    """Флагманский фирменный баннер ISHDASIZ (Пример 1/3, 3:2 Telegram):
    ИИ-арт-директор (100% точная сцена под профессию) → Nano Banana 2.1 с референсом BRAND_REF →
    автопроверка текста, цифр и соответствия фото профессии → сжатие под Telegram (без дубля логотипа)."""
    planned_scene = (scene or data.image_prompt or "").strip()
    # Экономия: rewrite_vacancy уже формирует точное англ. описание фотосцены — отдельный вызов
    # plan_vacancy_scene нужен только если сцена пустая/короткая или пользователь дал правку extra_note.
    if not planned_scene or len(planned_scene) < 30 or extra_note:
        try:
            from .context import ai

            planned_scene = await ai.plan_vacancy_scene(data, extra_note=extra_note)
        except Exception:
            planned_scene = scene or data.image_prompt

    ref_bytes = BRAND_REF.read_bytes() if BRAND_REF.exists() else None
    raw, ok, why = b"", False, ""
    for attempt in range(1, ATTEMPTS + 1):
        prompt = vac.build_brand_poster_prompt(
            data, scene=planned_scene, variation=variation + attempt - 1, extra_note=extra_note,
        )
        raw, model = await generate(prompt, aspect="1:1", size=BRAND_IMAGE_SIZE, ref_image=ref_bytes)
        ok, why = await inspect(raw, data, expect_empty_corner=False)
        logger.info("image_gen: %s [ishdasiz_brand], попытка %d: %s", model, attempt, {True: "принят", None: "не проверен"}.get(ok, why))
        if ok is not False:
            break

    try:
        final = await asyncio.to_thread(normalize_for_telegram, raw)
    except Exception:
        final = raw

    if ok is None:
        warning = "⚠️ Текст на картинке не удалось проверить автоматически: сверь телефон и сумму. Если неверно — «Другая картинка»."
    elif ok is False:
        warning = f"⚠️ Проверь картинку: {why}. Если неверно — «Другая картинка»."
    else:
        warning = None
    return Banner(final, warning, vac.ISHDASIZ_BRAND_ID)


async def vacancy_image(data: VacancyData, scene: str | None = None, *, design: dict | str | None = None) -> Banner:
    """Готовый баннер для поста: модель (с текстом вакансии) → проверка → логотип. До ATTEMPTS попыток; не вышло чисто —
    отдаём последнюю с предупреждением. Бросает ImageError, если Vertex картинку не дал вовсе."""
    design_id = design if isinstance(design, str) else (design or {}).get("id", "")
    if design_id == vac.ISHDASIZ_BRAND_ID:
        return await vacancy_brand_image(data, scene)
    prompt = build_prompt(data, scene, design)
    raw, ok, why = b"", False, ""
    for attempt in range(1, ATTEMPTS + 1):
        raw, model = await generate(prompt)
        ok, why = await inspect(raw, data)
        logger.info("image_gen: %s, попытка %d: %s", model, attempt, {True: "принят", None: "не проверен"}.get(ok, why))
        if ok is not False:
            break
    try:
        final = await asyncio.to_thread(add_logo, raw)
    except Exception as exc:  # логотип не лёг — большую картинку сжимаем в JPEG, чтобы Telegram не отдал IMAGE_PROCESS_FAILED
        logger.warning("image_gen: логотип не добавился (%s)", exc)
        if len(raw) > 2_000_000:
            try:
                final = await asyncio.to_thread(normalize_for_telegram, raw)
            except Exception:
                final = raw
        else:
            final = raw
    if ok is None:
        warning = "⚠️ Текст на картинке не удалось проверить автоматически: сверь телефон и сумму. Если неверно — «Другая картинка»."
    elif ok is False:
        warning = f"⚠️ Проверь картинку: {why}. Если неверно — «Другая картинка»."
    else:
        warning = None
    return Banner(final, warning, design_id)


__all__ = [
    "vacancy_image", "vacancy_brand_image", "inspect", "generate", "edit_image", "add_logo",
    "normalize_for_telegram", "build_prompt", "Banner", "ImageError", "MODELS", "BRAND_REF",
]
