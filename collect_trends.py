#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
«GitHub дня» — этап конвейера: СБОР КАНДИДАТОВ.

Спрашивает официальный GitHub Search API: какие репозитории созданы за
последние DAYS_WINDOW дней и уже набрали MIN_STARS звёзд. Отбрасывает
библиотеки и фреймворки, размечает кандидатов по рубрикам канала
(предварительно — финальную разметку сделает ИИ на следующем этапе).

Запуск:    python collect_trends.py
Результат: data/candidates_ГГГГ-ММ-ДД.json + таблица в консоли
Токен:     читается из переменной окружения GITHUB_TOKEN
           (в GitHub Actions подставляется из Secrets автоматически).
           Без токена тоже работает, но лимиты ниже.
"""

import datetime as dt
import json
import os
import re
import sys

import requests

#   НАСТРОЙКИ — единственное место, которое вы правите под себя

DAYS_WINDOW = 7    # ищем репозитории, созданные за последние N дней
MIN_STARS = 50     # минимальный порог звёзд
MAX_RESULTS = 60   # сколько кандидатов запрашивать у API (максимум 100)
TIMEOUT = 20       # таймаут запроса в секундах

# Рубрики канала
RUBRIC_LABELS = {
    "no_code":   "Попробуй без кода",
    "vibe":      "Для вайб-кодеров",
    "learn":     "Разобраться и повторить",
    "candidate": "Нужна проверка",
}

# Что НЕ берём: явно девелоперское (библиотеки, фреймворки, конфиги)
SKIP_KEYWORDS = [
    "library", "framework", "sdk", "boilerplate", "starter", "template",
    "middleware", "terraform", "ansible", "vscode-extension", "neovim",
    "dotfiles", "config",
]

# Рубрика «Разобраться и повторить» — обучающее
LEARN_KEYWORDS = [
    "awesome", "tutorial", "learn", "learning", "roadmap", "course",
    "interview", "cheatsheet", "study", "handbook", "guide",
]

# Рубрика «Для вайб-кодеров» — ИИ-тематика
AI_KEYWORDS = [
    "ai", "llm", "gpt", "claude", "agent", "agents", "diffusion",
    "chatbot", "copilot", "rag", "ollama", "openai", "anthropic",
    "transformer", "inference", "mcp",
]

# Рубрика «Попробуй без кода» — сигналы готового продукта
PRODUCT_KEYWORDS = [
    "app", "application", "self-hosted", "selfhosted", "dashboard",
    "gui", "desktop", "browser", "player", "editor", "launcher",
    "vpn", "client", "wallpaper", "enhanced fork", "alternative to",
]

API_URL = "https://api.github.com/search/repositories"
DATA_DIR = "data"
RUBRIC_ORDER = ["no_code", "vibe", "learn", "candidate"]


def build_headers(token: str) -> dict:
    """Стандартные заголовки GitHub API (+ токен, если он есть)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "github-dnya-collector",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_candidates(token: str) -> list:
    """Запрашивает свежие быстрорастущие репозитории через Search API."""
    since = (dt.date.today() - dt.timedelta(days=DAYS_WINDOW)).isoformat()
    params = {
        "q": f"created:>{since} stars:>={MIN_STARS}",
        "sort": "stars",
        "order": "desc",
        "per_page": MAX_RESULTS,
    }
    print(f"Запрос к GitHub API: репозитории, созданные после {since}, "
          f"звёзд не менее {MIN_STARS}...")
    resp = requests.get(
        API_URL, params=params, headers=build_headers(token), timeout=TIMEOUT
    )
    if resp.status_code in (403, 429):
        print("Ошибка: лимит запросов GitHub API исчерпан (403/429).")
        print("Решение: добавьте персональный токен в Secrets — "
              "см. README, раздел «Токен GitHub».")
        sys.exit(2)
    resp.raise_for_status()
    return resp.json().get("items", [])


def text_tokens(*texts) -> set:
    """Разбивает тексты на слова-токены (для сравнения по границам слов)."""
    words = set()
    for t in texts:
        if not t:
            continue
        for w in re.split(r"[^a-z0-9а-яё]+", t.lower()):
            if w:
                words.add(w)
    return words


def matches(keywords: list, topics: set, *texts) -> bool:
    """Проверяет, встречается ли ключевое слово в топиках или текстах.
    Короткие слова ('ai', 'sdk') сравниваются только целиком — чтобы
    'ai' не находилось внутри слова 'maintain'."""
    raw = " ".join(t.lower() for t in texts if t)
    toks = text_tokens(*texts)
    for kw in keywords:
        if " " in kw:
            if kw in raw:
                return True
        elif kw in toks or kw in topics:
            return True
    return False


def classify(repo: dict):
    """Предварительная разметка по рубрикам. Возвращает (рубрика, причина).
    Если вернулась None — репозиторий отбракован как девелоперский."""
    topics = {t.lower() for t in repo.get("topics", [])}
    name = repo.get("full_name", "")
    desc = repo.get("description") or ""

    if matches(SKIP_KEYWORDS, topics, name, desc):
        return None, "библиотека/фреймворк/конфиг — не для канала"
    if matches(LEARN_KEYWORDS, topics, name, desc):
        return "learn", "обучающий материал"
    if matches(AI_KEYWORDS, topics, name, desc):
        return "vibe", "ИИ-тематика"
    if matches(PRODUCT_KEYWORDS, topics, name, desc):
        return "no_code", "есть сигналы готового продукта"
    return "candidate", "категория неочевидна — решить при редактуре"


def load_posted() -> set:
    """Лог решений — чтобы не предлагать одно и то же дважды.

    Журнал бывает двух форматов: старый — список имён проектов,
    новый — список записей с полями (full_name, status, ...).
    Понимаем оба: всё, по чему редактор уже принял решение
    (одобрено, опубликовано, пропущено), в кандидаты не
    возвращается.
    """
    path = os.path.join(DATA_DIR, "posted_log.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            # совместимость: список имён или список записей
            return {x if isinstance(x, str) else x.get("full_name", "")
                    for x in data}
    return set()


def main():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("Токен GITHUB_TOKEN не задан — работаем без него "
              "(лимиты ниже, но для ежечасного конвейера хватает).")

    items = fetch_candidates(token)
    print(f"GitHub вернул {len(items)} репозиториев.\n")

    posted = load_posted()
    if posted:
        print(f"Пропускаю {len(posted)} проектов, по которым уже "
              "есть решение (по posted_log.json).")

    candidates, skipped = [], 0
    for repo in items:
        full_name = repo.get("full_name", "")
        if full_name in posted:
            continue
        rubric, reason = classify(repo)
        if rubric is None:
            skipped += 1
            continue
        candidates.append({
            "full_name": full_name,
            "url": repo.get("html_url", ""),
            "description": repo.get("description"),
            "language": repo.get("language"),
            "stars": repo.get("stargazers_count"),
            "topics": repo.get("topics", []),
            "homepage": repo.get("homepage"),
            "created_at": repo.get("created_at"),
            "rubric": rubric,
            "rubric_label": RUBRIC_LABELS[rubric],
            "reason": reason,
        })

    # Сохраняем результат для следующего этапа (генерация черновика)
    os.makedirs(DATA_DIR, exist_ok=True)
    today = dt.date.today().isoformat()
    out_path = os.path.join(DATA_DIR, f"candidates_{today}.json")
    payload = {
        "meta": {
            "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
            "params": {"days_window": DAYS_WINDOW,
                       "min_stars": MIN_STARS,
                       "max_results": MAX_RESULTS},
            "total_fetched": len(items),
            "skipped_as_devonly": skipped,
            "counts": {r: sum(1 for c in candidates if c["rubric"] == r)
                       for r in RUBRIC_ORDER},
        },
        "candidates": candidates,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    # Красивая сводка в консоль
    counts = payload["meta"]["counts"]
    print("=" * 72)
    print(f"ИТОГО кандидатов: {len(candidates)} "
          f"(отбраковано как девелоперское: {skipped})")
    for r in RUBRIC_ORDER:
        print(f"  {RUBRIC_LABELS[r]:<24} {counts[r]}")
    print("=" * 72)
    for r in RUBRIC_ORDER:
        group = [c for c in candidates if c["rubric"] == r]
        if not group:
            continue
        print(f"\n--- {RUBRIC_LABELS[r]} ---")
        for c in group:
            desc = (c["description"] or "")[:58]
            print(f"  {c['stars']:>6}*  {c['full_name']:<40} {desc}")
    print(f"\nСохранено: {out_path}")


if __name__ == "__main__":
    main()
