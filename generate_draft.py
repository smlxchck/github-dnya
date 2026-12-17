#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
«GitHub дня» — этап конвейера: ГЕНЕРАЦИЯ ЧЕРНОВИКА ПОСТА.

Берёт свежий data/candidates_*.json (его создаёт collect_trends.py),
выбирает проект дня (самый быстрорастущий из ещё не опубликованных)
и просит ИИ написать черновик поста в формате «распаковка».

Если ИИ недоступен (нет ключа, кончился лимит, сеть) — конвейер
НЕ падает: черновик собирается по запасному шаблону из данных
кандидата и помечается «ФОЛБЭК», чтобы редактор дописал руками.

Запуск:
    python generate_draft.py               # автопилот: топ по звёздам
    python generate_draft.py --repo o/r    # черновик по конкретному проекту
    python generate_draft.py --dry-run     # показать выбор и промпт, ИИ не зовём

Переменные окружения (в GitHub Actions подставляются автоматически):
    LLM_API_KEY   — ключ ИИ (Secret). Без ключа сработает фолбэк-шаблон.
    LLM_BASE_URL  — API-адрес провайдера (по умолчанию Groq — бесплатно)
    LLM_MODEL     — модель (по умолчанию openai/gpt-oss-120b)
"""

import argparse
import datetime as dt
import glob
import json
import os
import re
import sys
import time

import requests

# ======================================================================
#   НАСТРОЙКИ — единственное место, которое вы правите под себя
# ======================================================================

# Провайдер ИИ по умолчанию — Groq: бесплатный тариф без карты
# (до 1000 запросов в день). Сменить на OpenRouter и другие можно
# без правки кода — см. README, раздел «Ключ ИИ».
LLM_BASE_URL_DEFAULT = "https://api.groq.com/openai/v1"
LLM_MODEL_DEFAULT = "openai/gpt-oss-120b"

MENTIONS_COUNT = 3   # сколько коротких упоминаний «ещё сегодня в тренде»
EMOJI = False        # False = ИИ пишет без эмодзи; True = 2-4 умеренных
REQUEST_TIMEOUT = 120
LLM_ATTEMPTS = 2     # попыток обращения к ИИ, потом фолбэк-шаблон
RETRY_PAUSE = 15     # пауза между попытками, секунд

# ======================================================================
#   Промпты — «мозг» редактора. Правьте осторожно, они задают тон канала
# ======================================================================

SYSTEM_PROMPT = (
    "Ты — редактор телеграм-канала «GitHub дня» (t.me/github_dnya). "
    "Аудитория канала: обычные пользователи, «вайб-кодеры» (делают вещи "
    "с помощью ИИ, не будучи программистами) и новички в разработке. "
    "Тон: живой, простой, по-приятельски, но без панибратства и "
    "канцелярита. Пост — это рассказ, как другу про классную находку, "
    "а не карточка с полями: без подписей «Что это:», «Кому:» "
    "и без списков в основной части. Строжайшее правило: не выдумывать "
    "факты — писать только то, что следует из переданных данных. "
    "Без маркетинговых клише («революционный», «уникальный», "
    "«инновационный»). Язык — русский."
)

# Акценты рубрик — чем подчеркнуть пост в каждой рубрике
RUBRIC_ACCENTS = {
    "no_code": (
        "Ключевой акцент: это можно попробовать без единой строчки кода. "
        "В блоке «Как попробовать» дай самый простой путь — сайт проекта "
        "или готовый файл из раздела Releases, без сборки из исходников."
    ),
    "vibe": (
        "Ключевой акцент: как этот инструмент встроить в свою работу с ИИ. "
        "Если это модель — укажи, на каком железе она запускается, если "
        "данные это позволяют."
    ),
    "learn": (
        "Ключевой акцент: чему можно научиться по этому репозиторию. "
        "Блок «Что заменяет» замени на блок «Чему учит»."
    ),
    "candidate": (
        "Определи сам, ближе проект к готовому продукту для людей или к "
        "инструменту для тех, кто работает с ИИ, и сделай подходящий акцент."
    ),
}


def project_age_days(c: dict) -> int:
    """Сколько дней репозиторию (кандидаты все свежие, до недели)."""
    return max(0, (dt.date.today()
                   - dt.date.fromisoformat(c["created_at"][:10])).days)


def build_user_prompt(main: dict, mentions: list) -> str:
    """Собирает задание для ИИ: главный проект + короткие упоминания."""
    age_days = project_age_days(main)
    mention_lines = "\n".join(
        f"- {m['full_name']} | звёзды: {m['stars']} | описание (EN): "
        f"{m['description'] or 'нет'} | ссылка: {m['url']}"
        for m in mentions
    )
    emoji_rule = (
        "Эмодзи не используй совсем, кроме, возможно, стрелки →."
        if not EMOJI else
        "Можно 2-4 умеренных эмодзи как маркеры блоков, не больше."
    )
    return f"""Напиши пост для телеграм-канала в формате «распаковка».

ДАННЫЕ ПРОЕКТА ДНЯ:
- Название: {main['full_name']}
- Ссылка: {main['url']}
- Описание с GitHub (на английском): {main['description'] or 'описания нет'}
- Топики: {', '.join(main['topics']) if main['topics'] else 'нет'}
- Язык проекта: {main['language'] or 'не указан'}
- Звёзды сейчас: {main['stars']} (создан {main['created_at'][:10]}, то есть {age_days} дн. назад)
- Сайт проекта: {main['homepage'] or 'нет'}

РУБРИКА: {main['rubric_label']}. {RUBRIC_ACCENTS[main['rubric']]}

СТРУКТУРА ПОСТА (придерживайся строго):
1. Первая строка — заголовок: имя проекта и суть в нескольких словах.
   Образец стиля: «Orca — свой рой ИИ-ботов на одной подписке».
2. Дальше — рассказ о проекте одним-двумя абзацами живого текста,
   как будто рассказываешь другу про классную находку. Никаких
   подписей блоков («Что это:», «Кому:», «Скорость:») и никаких
   списков — обычные абзацы, в которых естественно раскрывается:
   - что это и что делает, простыми словами, как для не-программиста
     (жаргон — в скобках);
   - кому и в какой ситуации пригодится;
   - какой платный или известный аналог заменяет, если это видно
     из описания;
   - как попробовать: одно конкретное действие, ссылку вплети в
     предложение в формате: [текст](ссылка);
   - сколько звёзд набрал за какой срок — одной живой фразой.
     Срок считай строго по возрасту репозитория из данных выше.
     Образец: «16,5 тыс. звёзд за двое суток — сейчас это один из
     самых быстрорастущих проектов на GitHub».
3. Разделитель «---», затем блок «Ещё сегодня в тренде:» — по одной
   строке на каждый проект из списка ниже, формат:
   «- [Имя](ссылка проекта из списка) — суть по-русски в 5-8 словах».

ОБРАЗЕЦ ТОНА (не копируй факты, только стиль):
Lumen — конвертер фото в обои для рабочего стола. Кидаешь картинку,
выбираешь монитор — он сам подгоняет разрешение и формат, ничего
кропать вручную не надо. Работает офлайн и ничего не отправляет
в облако, так что и для приватных фотографий нормально. По сути,
бесплатная замена платных конвертеров-обоев. Забрать можно здесь:
[Lumen на GitHub](ссылка). 3,2 тыс. звёзд за три дня — для нишевой
утилиты это очень бодро.

ПРОЕКТЫ ДЛЯ УПОМИНАНИЙ:
{mention_lines or "- (упоминаний нет)"}

ПРАВИЛА:
- Не выдумывай функции и свойства, которых нет в описании.
- Объём основного блока (до «---»): до 900 знаков.
- Markdown-разметку не используй (звёздочки **, решётки #) — чистый
  текст, выделение добавит редактор при публикации.
- {emoji_rule}
- Пиши как человек, а не как пресс-релиз.
- Верни только готовый текст поста, без пояснений."""


# ======================================================================
#   Дальше — код этапа
# ======================================================================

class LLMUnavailable(Exception):
    """ИИ недоступен — переключаемся на фолбэк-шаблон."""


def latest_candidates_file() -> str:
    files = sorted(glob.glob(os.path.join("data", "candidates_*.json")))
    if not files:
        sys.exit("Файл data/candidates_*.json не найден. "
                 "Сначала запустите: python collect_trends.py")
    return files[-1]


def load_posted() -> set:
    path = os.path.join("data", "posted_log.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            # совместимость: список имён или список записей
            return {x if isinstance(x, str) else x.get("full_name", "")
                    for x in data}
    return set()


def pick_main(candidates: list, posted: set, repo_arg: str):
    """Выбор проекта дня: по --repo или топ по звёздам среди неопубликованных."""
    if repo_arg:
        for c in candidates:
            if c["full_name"].lower() == repo_arg.lower():
                return c, "выбран вручную (--repo)"
        sys.exit(f"Проект {repo_arg} не найден в сегодняшних кандидатах. "
                 "Проверьте имя или запустите без --repo.")
    for c in candidates:  # список уже отсортирован по звёздам
        if c["full_name"] not in posted:
            return c, "автопилот: топ по звёздам среди неопубликованных"
    sys.exit("Все сегодняшние кандидаты уже опубликованы. "
             "Запустите collect_trends.py заново.")


def pick_mentions(candidates: list, main: dict, posted: set, n: int) -> list:
    """Упоминания: до N проектов, по возможности из разных рубрик."""
    pool = [c for c in candidates
            if c["full_name"] != main["full_name"]
            and c["full_name"] not in posted]
    picked, used_rubrics = [], set()
    for c in pool:                      # сначала по одному на рубрику
        if c["rubric"] not in used_rubrics:
            picked.append(c)
            used_rubrics.add(c["rubric"])
            if len(picked) >= n:
                return picked
    for c in pool:                      # добираем по звёздам
        if len(picked) >= n:
            break
        if c["full_name"] not in {p["full_name"] for p in picked}:
            picked.append(c)
    return picked


def strip_code_fences(text: str) -> str:
    """Убирает ```-ограждения, если модель обернула ответ в блок кода."""
    m = re.match(r"^```[a-zA-Z]*\s*\n?(.*?)\n?\s*```\s*$", text, re.DOTALL)
    return m.group(1).strip() if m else text


def call_llm(user_prompt: str) -> str:
    """Запрос к ИИ (любой API, совместимый с OpenAI chat/completions).

    Возвращает текст поста. Если ИИ недоступен — бросает LLMUnavailable,
    и вызывающий код переключается на фолбэк-шаблон.
    """
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    if not api_key:
        raise LLMUnavailable("не задан ключ LLM_API_KEY")

    base_url = (os.environ.get("LLM_BASE_URL", "").strip()
                or LLM_BASE_URL_DEFAULT)
    model = os.environ.get("LLM_MODEL", "").strip() or LLM_MODEL_DEFAULT
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.7,
        "max_tokens": 1500,
    }
    headers = {"Authorization": f"Bearer {api_key}",
               "Content-Type": "application/json"}

    last_reason = ""
    for attempt in range(1, LLM_ATTEMPTS + 1):
        print(f"Запрос к ИИ (попытка {attempt}/{LLM_ATTEMPTS}): "
              f"{url} [модель: {model}]...")
        try:
            resp = requests.post(url, json=payload, headers=headers,
                                 timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            last_reason = f"сеть или таймаут ({exc.__class__.__name__})"
        else:
            if resp.status_code == 200:
                try:
                    text = resp.json()["choices"][0]["message"]["content"].strip()
                except (KeyError, IndexError, ValueError):
                    text = ""
                if text:
                    return strip_code_fences(text)
                last_reason = "ИИ вернул пустой ответ"
            elif resp.status_code == 401:
                # Ключ не подходит провайдеру — это ошибка настройки,
                # фолбэком не лечится, останавливаемся с подсказкой.
                sys.exit("Ошибка 401: ключ LLM_API_KEY не подходит выбранному "
                         "провайдеру. Проверьте Secret LLM_API_KEY и, если "
                         "меняли, Variables LLM_BASE_URL / LLM_MODEL.")
            elif resp.status_code == 429:
                last_reason = "лимит запросов бесплатного тарифа (429)"
            else:
                last_reason = f"провайдер вернул код {resp.status_code}"
        if attempt < LLM_ATTEMPTS:
            print(f"  Не вышло: {last_reason}. "
                  f"Пауза {RETRY_PAUSE} сек и повтор...")
            time.sleep(RETRY_PAUSE)
    raise LLMUnavailable(last_reason or "неизвестная ошибка")


def template_draft(main: dict, mentions: list) -> str:
    """Запасной черновик без ИИ — собирается из одних данных кандидата."""
    name = main["full_name"].split("/")[-1]
    desc = main["description"] or "описания на GitHub нет — добавить руками"
    who = {
        "no_code": "Кому пригодится: тем, кто хочет попробовать без "
                   "программирования.",
        "vibe": "Кому пригодится: тем, кто собирает свои проекты с "
                "помощью ИИ.",
        "learn": "Чему учит: разбери этот проект, чтобы понять, как "
                 "такое делается.",
        "candidate": "Кому пригодится: оцените по описанию.",
    }[main["rubric"]]
    lines = [
        f"{name}",
        "",
        f"Что это: {desc}",
        who,
        f"Как попробовать: [{main['url']}]({main['url']})",
        f"Скорость: {main['stars']} звёзд за {project_age_days(main)} дн. "
        "с момента появления репозитория.",
        "",
        "---",
        "",
        "Ещё сегодня в тренде:",
    ]
    lines += [f"- [{m['full_name']}]({m['url']}) — {m['stars']} звёзд"
              for m in mentions] or ["- (кандидатов не осталось)"]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default="",
                        help="конкретный проект, например walidboulanouar/freefall")
    parser.add_argument("--dry-run", action="store_true",
                        help="показать выбор и промпт, не вызывая ИИ")
    args = parser.parse_args()

    cand_path = latest_candidates_file()
    with open(cand_path, encoding="utf-8") as f:
        payload = json.load(f)
    candidates = payload["candidates"]
    posted = load_posted()

    main_proj, how = pick_main(candidates, posted, args.repo)
    mentions = pick_mentions(candidates, main_proj, posted, MENTIONS_COUNT)
    user_prompt = build_user_prompt(main_proj, mentions)

    print(f"Кандидаты из: {cand_path} (всего {len(candidates)})")
    print(f"Проект дня:   {main_proj['full_name']} "
          f"({main_proj['stars']} звёзд, {main_proj['rubric_label']}) — {how}")
    print(f"Упоминания:   "
          + ", ".join(m["full_name"] for m in mentions))

    if args.dry_run:
        print("\n--- ПРОМПТ ДЛЯ ИИ (dry-run) ---\n" + user_prompt)
        return

    # ИИ-черновик, а при любой недоступности ИИ — фолбэк-шаблон
    try:
        post = call_llm(user_prompt)
        model = (os.environ.get("LLM_MODEL", "").strip()
                 or LLM_MODEL_DEFAULT)
        mode = f"ИИ-черновик (модель: {model})"
    except LLMUnavailable as reason:
        post = template_draft(main_proj, mentions)
        mode = f"ФОЛБЭК-ШАБЛОН — ИИ недоступен ({reason})"
        print("\n" + "!" * 72)
        print(f"ВНИМАНИЕ: ИИ недоступен ({reason}).".center(72))
        print("Черновик собран по запасному шаблону — "
              "переведите и допишите его руками.".center(72))
        print("!" * 72)

    os.makedirs(os.path.join("data", "drafts"), exist_ok=True)
    today = dt.date.today().isoformat()
    slug = re.sub(r"[^a-zA-Z0-9._-]", "",
                  main_proj["full_name"].split("/")[-1]) or "project"
    draft_path = os.path.join("data", "drafts", f"draft_{today}_{slug}.md")
    next_top = [c["full_name"] for c in candidates
                if c["full_name"] != main_proj["full_name"]
                and c["full_name"] not in posted][:5]
    draft = (
        f"# Черновик поста — {today}\n\n"
        f"Проект: {main_proj['full_name']} | рубрика: "
        f"{main_proj['rubric_label']} | звёзды: {main_proj['stars']}\n"
        f"Выбор: {how}\n"
        f"Режим: {mode}\n"
        "Перед публикацией проверьте шаги установки и цифры — "
        "ИИ иногда путает детали.\n\n"
        + ("⚠ Текст ниже — заготовка по шаблону: переведите описание, "
           "добавьте суть и проверьте шаги перед публикацией.\n\n"
           if mode.startswith("ФОЛБЭК") else "")
        + f"---\n\n{post}\n\n---\n\n"
        f"## Служебное (не публикуется)\n\n"
        f"Кандидаты на следующие дни (топ-5):\n"
        + "\n".join(f"- {n}" for n in next_top)
        + "\n"
    )
    with open(draft_path, "w", encoding="utf-8") as f:
        f.write(draft)

    print("\n" + "=" * 72)
    print("ЧЕРНОВИК ГОТОВ".center(72))
    print(f"({mode})".center(72))
    print("=" * 72)
    print(post)
    print("=" * 72)
    print(f"Сохранено: {draft_path}")
    print("Проверьте текст; публикация — на следующем этапе конвейера.")


if __name__ == "__main__":
    main()
