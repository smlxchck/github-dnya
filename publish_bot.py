#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
«GitHub дня» — этап конвейера: РЕДАКТУРА И ПУБЛИКАЦИЯ.

Черновики из data/drafts/ бот отправляет редактору в личку — ровно в
том виде, в котором их увидит канал, — и под каждым текстом три
кнопки: «Одобрить», «Изменить» и «Пропустить». «Одобрить» публикует
пост не сразу, а ставит его в очередь: пост выходит в канал сам, в
слот своей рубрики. «Изменить» включает режим правки: следующий
текст редактора в этом чате перезаписывает черновик, а сообщение с
кнопками обновляется. «Пропустить» вычёркивает проект из будущих
планов дня.

Слоты публикации (МСК):
    09:00 — «Попробуй без кода»
    14:00 — «Для вайб-кодеров»
    19:00 — «Разобраться и повторить»
Если к моменту слота в рубрике ничего не одобрено, выходит любой
другой одобренный пост — слот не должен оставаться пустым. Если
одобренного нет совсем, слот просто пропускается: без решения
человека в канал ничего не выходит.

Каждый пост — не голый текст, а картинка + подпись: GitHub сам
рисует PNG-карточку (1200x600) для любого репозитория, бот
прикладывает её фото, а текст поста делает подписью к ней.
Финальная строка поста — всегда красивая ссылка на репозиторий
«Репозиторий: [owner/name](ссылка)», а у текстовых сообщений
превью ссылок отключено, чтобы Telegram не рисовал серые окна
с предпросмотром.
Подпись к фото в Telegram ограничена 1024 знаками, поэтому если
текст не влез или карточка не открылась — пост уходит обычным
сообщением: конвейер не ломается, просто без картинки.

Своего сервера не нужно: workflow «Бот редактора» каждые 10 минут
подхватывает нажатия кнопок и сообщения редактора и закрывает слоты
09:00 / 14:00 / 19:00 МСК: слот считается закрытым, когда в нём
вышел пост. Назначенного запуска «на слот» больше нет — если GitHub
Actions задержал запуск в часы пик, пост выходит первым добравшимся,
и опоздание ограничено шагом расписания, а не часами. Workflow
«Сбор трендов» трижды в день спрашивает у режима refill, каким
рубрикам не хватает черновика, и добирает кандидатов только туда.
Нажатия и правки обрабатываются только от chat_id редактора:
чужим кнопки отвечают отказом.

Запуск:
    python publish_bot.py notify [--force]   # отправить редактору
                                           # нерешённые черновики
    python publish_bot.py catchup         # разобрать накопленные
                                           # нажатия кнопок
    python publish_bot.py publish         # опубликовать один одобренный
                                           # пост сейчас, вне расписания
                                           # (расписание закрывает слоты
                                           # само — так делает catchup)
    python publish_bot.py refill          # каким рубрикам нужен новый
                                           # черновик — ключи для
                                           # generate_draft.py --rubrics
    python publish_bot.py whoami          # узнать свой chat_id (один раз)

Переменные окружения (в GitHub Actions подставляются автоматически):
    BOT_TOKEN      — токен бота из @BotFather (Secret)
    OWNER_CHAT_ID  — личный chat_id редактора (Secret)
    CHANNEL_ID     — канал публикации, по умолчанию @github_dnya
    TELEGRAM_API   — служебный: переопределение API для локальной отладки
"""

import argparse
import datetime as dt
import glob
import html
import json
import os
import re
import sys
import time

import requests

try:
    from zoneinfo import ZoneInfo
    MSK = ZoneInfo("Europe/Moscow")
except Exception:                        # нет базы часовых поясов — UTC+3
    MSK = dt.timezone(dt.timedelta(hours=3))

#   НАСТРОЙКИ — единственное место, которое вы правите под себя

API_BASE = "https://api.telegram.org"   # сам Telegram (не менять)
CHANNEL_DEFAULT = "@github_dnya"        # канал, куда уходят посты
WHOAMI_TIMEOUT = 150                    # сколько секунд ждать /start
POLL_SLICE = 25                         # длинный опрос кусками, секунд

# Живое окно catchup, минут: 0 — разобрал нажатия и сразу вышел;
# больше нуля — после разбора бот остаётся на линии и обрабатывает
# нажатия кнопок мгновенно, пока окно не закроется. Задаётся
# переменной окружения LIVE_MINUTES (workflow «Бот редактора»),
# локально по умолчанию выключено.
try:
    LIVE_MINUTES = float(os.environ.get("LIVE_MINUTES", "0") or 0)
except ValueError:
    LIVE_MINUTES = 0.0

# Слоты публикации, московское время: рубрика → время выхода в канал.
# Каждый слот закрывает первое пробуждение бота после его наступления
# (workflow «Бот редактора» просыпается каждые 10 минут и проверяет,
# не наступил ли незакрытый слот). Один запуск больше не решает судьбу
# слота — задержки GitHub Actions в часы пик не оставляют канал пустым.
# Посты без слота (например, рубрика «Нужна проверка») выходят в
# ближайший свободный слот.
SLOT_BY_RUBRIC = {
    "Попробуй без кода": "09:00",
    "Для вайб-кодеров": "14:00",
    "Разобраться и повторить": "19:00",
}

# Ключи рубрик, как их называют collect_trends.py и generate_draft.py.
# Режим refill печатает эти ключи для флага --rubrics генератора.
RUBRIC_KEYS = {
    "no_code": "Попробуй без кода",
    "vibe": "Для вайб-кодеров",
    "learn": "Разобраться и повторить",
}

# Максимум кандидатов на одну рубрику за день (утренний черновик плюс
# две замены после «Пропустить»). Страхует от завала лички редактора,
# если рубрика никак не заполняется.
REFILL_DAILY_LIMIT = 3

# Сколько часов живёт режим правки после нажатия «Изменить». Если
# редактор передумал и молчит, сессия закрывается сама — чтобы
# случайное сообщение на следующий день не перезаписало черновик.
EDIT_TIMEOUT_HOURS = 24

# Порядок показа черновиков в личке — по рубрикам
RUBRIC_ORDER = {
    "Попробуй без кода": 0,
    "Для вайб-кодеров": 1,
    "Разобраться и повторить": 2,
    "Нужна проверка": 3,
}

DRAFTS_DIR = os.path.join("data", "drafts")
POSTED_LOG = os.path.join("data", "posted_log.json")
BOT_STATE = os.path.join("data", "bot_state.json")

# Ссылка в формате Telegram: [текст](https://...)
LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def msk_now():
    """Сейчас по Москве: слоты и даты журнала считаются по МСК."""
    return dt.datetime.now(MSK)


def card_url(full_name):
    """Карточка репозитория, которую GitHub рисует сам (PNG 1200x600).

    Это та самая картинка, которую видно при репосте ссылки на GitHub.
    Ключей и регистрации не нужно — карточка хостится самим GitHub.
    Если у проекта есть своя обложка (социальное превью), карточка
    вернёт её — ещё красивее.
    """
    full_name = (full_name or "").strip().strip("/")
    if "/" not in full_name:
        return None
    owner, repo = full_name.split("/", 1)
    return f"https://opengraph.github.com/1/{owner}/{repo}"

#   Telegram Bot API — тонкая обёртка

def api(token, method, params, timeout=35):
    """Один вызов Telegram API. Всегда возвращает словарь-ответ."""
    base = os.environ.get("TELEGRAM_API", API_BASE).rstrip("/")
    url = f"{base}/bot{token}/{method}"
    try:
        resp = requests.post(url, json=params, timeout=(10, timeout))
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        return {"ok": False, "description": f"сеть: {exc.__class__.__name__}"}


def get_updates(token, offset, timeout):
    """Long polling. При 409 (кто-то ещё опрашивает) — пауза и повтор."""
    for attempt in (1, 2, 3):
        resp = api(token, "getUpdates",
                   {"offset": offset, "timeout": timeout,
                    "allowed_updates": ["message", "callback_query"]},
                   timeout=timeout + 15)
        if resp.get("ok"):
            return resp["result"]
        if resp.get("error_code") == 409 and attempt < 3:
            print("  (другой шаг бота сейчас тоже опрашивает — подожду 20 с)")
            time.sleep(20)
            continue
        print(f"getUpdates не удался: {resp.get('description')}")
        return []
    return []

#   Файлы данных

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default
    return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def load_entries():
    """Журнал решений: что одобрено / опубликовано / пропущено."""
    entries = load_json(POSTED_LOG, [])
    return entries if isinstance(entries, list) else []


def append_entry(entry):
    entries = load_entries()
    entries.append(entry)
    save_json(POSTED_LOG, entries)
    print(f"Журнал: {entry['status']} — {entry.get('full_name') or entry.get('draft')}")


def decided_names():
    """Проекты, по которым редактор уже принял решение.

    Одобренные тоже считаются решёнными: они стоят в очереди на
    публикацию, и рассылать по ним черновики заново нельзя.
    """
    return {e.get("full_name") for e in load_entries()
            if e.get("full_name")
            and e.get("status") in ("posted", "skipped", "approved")}


def prune_notified(state):
    """Забыть черновики из «notified», которых больше нет в data/drafts.

    Редактор может удалить черновики прямо в репозитории — например,
    чтобы конвейер сгенерировал их заново с исправленным текстом.
    Пока имя удалённого файла остаётся в списке «отправленных», бот
    молчит: он считает, что этот черновик редактору уже приходил. Так
    же может получиться с пересозданным файлом того же имени: refill
    чистит список до генерации, и новый черновик уходит в личку.
    Возвращает, сколько имён забыто.
    """
    names = state.get("notified") or []
    left = [n for n in names if os.path.isfile(os.path.join(DRAFTS_DIR, n))]
    state["notified"] = left
    return len(names) - len(left)

#   Черновик: разобрать файл на шапку и чистый текст поста

def parse_draft(path):
    """Шапка — для журнала, текст после первой строки «---» — это пост.

    Хвост «## Служебное» отрезается, а из черновиков старого формата —
    и блок «Ещё сегодня в тренде»: в канал попадает только сам пост.
    """
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    info = {"file": os.path.basename(path),
            "full_name": "", "rubric_label": ""}
    m = re.search(r"^Проект:\s*(.+?)\s*\|", raw, re.M)
    if m:
        info["full_name"] = m.group(1)
    m = re.search(r"рубрика:\s*([^|\n]+)", raw)
    if m:
        info["rubric_label"] = m.group(1).strip()

    lines = raw.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == "---")
        body = lines[start + 1:]
    except StopIteration:
        body = lines
    for i, ln in enumerate(body):
        if ln.startswith("## Служебное") or ln.startswith("Ещё сегодня в тренде"):
            body = body[:i]
            break
    while body and body[-1].strip() in ("", "---"):
        body.pop()
    info["post"] = "\n".join(body).strip()
    return info


def to_html(text):
    """[текст](ссылка) → <a href="...">текст</a>, остальное экранируется."""
    parts, last = [], 0
    for m in LINK_RE.finditer(text):
        parts.append(html.escape(text[last:m.start()]))
        parts.append('<a href="{}">{}</a>'.format(
            html.escape(m.group(2), quote=True), html.escape(m.group(1))))
        last = m.end()
    parts.append(html.escape(text[last:]))
    return "".join(parts)


def to_plain(text):
    """Запасной вариант без разметки: «текст (ссылка)»."""
    return LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", text)


def ensure_repo_footer(post, full_name):
    """Гарантировать финальную строку со ссылкой на репозиторий.

    Генератор черновиков заканчивает каждый пост строкой
    «Репозиторий: [owner/name](ссылка)» — красивая ссылка вместо
    голого адреса, чтобы Telegram не рисовал превью. Здесь —
    страховка для черновиков старого формата и текстов,
    отредактированных вручную: если ссылки на репозиторий в посте
    нет совсем, дописываем строку в конец. Если ссылка уже есть
    (вплетена в предложение или оставлена внизу) — не трогаем.
    """
    full_name = (full_name or "").strip().strip("/")
    if not full_name or "/" not in full_name:
        return post
    url = f"https://github.com/{full_name}"
    if url in post:
        return post
    return f"{post.rstrip()}\n\nРепозиторий: [{full_name}]({url})"


def pending_drafts():
    """Черновики без решения редактора; при дубле проекта — свежайший."""
    if not os.path.isdir(DRAFTS_DIR):
        return []
    decided_files = {e.get("draft") for e in load_entries() if e.get("draft")}
    decided = decided_names()
    by_project = {}
    for path in sorted(glob.glob(os.path.join(DRAFTS_DIR, "draft_*.md"))):
        info = parse_draft(path)
        if info["file"] in decided_files or info["full_name"] in decided:
            continue
        if info["full_name"] and info["full_name"] in by_project:
            continue          # этот проект уже ждёт решения свежим черновиком
        by_project[info["full_name"] or info["file"]] = info
    drafts = list(by_project.values())
    drafts.sort(key=lambda d: RUBRIC_ORDER.get(d["rubric_label"], 9))
    return drafts

#   Отправка сообщений

def draft_keyboard(fname):
    return {"inline_keyboard": [[
        {"text": "Одобрить", "callback_data": f"pub|{fname}"},
        {"text": "Изменить", "callback_data": f"edit|{fname}"},
        {"text": "Пропустить", "callback_data": f"skip|{fname}"},
    ]]}


def cancel_keyboard(fname):
    """Клавиатура режима правки: только выход из него."""
    return {"inline_keyboard": [[
        {"text": "Отмена правки", "callback_data": f"editcancel|{fname}"},
    ]]}


def send_post(token, chat_id, post, full_name="", keyboard=None):
    """Пост в чат: карточка проекта с GitHub фото + текст поста подписью.

    Сначала пробуем фото с подписью (это и есть вид поста в канале).
    Если не вышло — подпись длиннее 1024 знаков, карточка не открылась,
    Telegram не понял разметку — тем же текстом обычным сообщением:
    лучше пост без картинки, чем никакого. У текстового сообщения
    превью ссылок выключено: без него Telegram рисует под постом
    серое окно с предпросмотром первой ссылки.
    """
    post = ensure_repo_footer(post, full_name)
    photo = card_url(full_name)
    if photo:
        params = {"chat_id": chat_id, "photo": photo,
                  "caption": to_html(post), "parse_mode": "HTML"}
        if keyboard:
            params["reply_markup"] = json.dumps(keyboard)
        resp = api(token, "sendPhoto", params)
        if resp.get("ok"):
            return resp
        reason = str(resp.get("description", ""))
        if "parse entities" in reason:   # разметка не понялась — чистый текст
            params["caption"] = to_plain(post)
            params.pop("parse_mode")
            resp = api(token, "sendPhoto", params)
            if resp.get("ok"):
                return resp
        print(f"  Карточка не прицепилась ({reason}) — отправляю текстом")

    params = {"chat_id": chat_id, "text": to_html(post), "parse_mode": "HTML",
              "link_preview_options": {"is_disabled": True}}
    if keyboard:
        params["reply_markup"] = json.dumps(keyboard)
    resp = api(token, "sendMessage", params)
    if not resp.get("ok"):
        params["text"] = to_plain(post)
        params.pop("parse_mode")
        resp = api(token, "sendMessage", params)
    return resp


def mark_draft(token, chat_id, message_id, is_photo, orig, note):
    """Дописать решение к сообщению-черновику и снять кнопки.

    Текстовому сообщению решение дописывается в конец, а у фото
    лимит подписи 1024 знака — там остаётся заголовок поста (первая
    строка) и решение под ним.
    """
    if is_photo:
        head = orig.splitlines()[0].strip()[:200] if orig.strip() else ""
        return api(token, "editMessageCaption",
                   {"chat_id": chat_id, "message_id": message_id,
                    "caption": f"{head}\n\n— {note}"[:1000]})
    return api(token, "editMessageText",
               {"chat_id": chat_id, "message_id": message_id,
                "text": (orig + f"\n\n— {note}")[:4000],
                "link_preview_options": {"is_disabled": True}})


def update_draft_post(path, new_post):
    """Заменить текст поста в черновике, не трогая шапку.

    Шапка (проект, рубрика, режим) нужна журналу решений — она
    остаётся как была; меняется только то, что после «---».
    """
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    lines = raw.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == "---")
        header = lines[:start + 1]
    except StopIteration:
        header = []
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(header) + f"\n\n{new_post.strip()}\n")


def edit_draft_message(token, chat_id, message_id, is_photo, post, keyboard):
    """Обновить сообщение-черновик: новый текст и новые кнопки.

    Возвращает True, если Telegram подтвердил изменение. Ложь — если
    обновить не вышло (обычно подпись к фото длиннее 1024 знаков):
    тогда черновик присылают новым сообщением, а старое помечают.
    """
    params = {"chat_id": chat_id, "message_id": message_id,
              "reply_markup": json.dumps(keyboard)}
    method, key = (("editMessageCaption", "caption") if is_photo
                   else ("editMessageText", "text"))
    params[key] = to_html(post)
    params["parse_mode"] = "HTML"
    if not is_photo:
        # у текстовых сообщений выключаем превью ссылок — как при отправке
        params["link_preview_options"] = {"is_disabled": True}
    resp = api(token, method, params)
    if resp.get("ok"):
        return True
    reason = str(resp.get("description", ""))
    if "parse entities" in reason:   # разметка не понялась — чистый текст
        params[key] = to_plain(post)
        params.pop("parse_mode")
        resp = api(token, method, params)
        return bool(resp.get("ok"))
    if "message is not modified" in reason:
        return True                  # текст не менялся — это не ошибка
    print(f"  Обновить сообщение не вышло: {reason}")
    return False

#   Нажатия кнопок

def handle_callback(cb, token, owner, state):
    cb_id = cb["id"]

    def answer(text=""):
        api(token, "answerCallbackQuery",
            {"callback_query_id": cb_id, "text": text[:190]})

    # 1) Кнопки работают только у редактора канала
    if str(cb.get("from", {}).get("id", "")) != str(owner):
        answer("Кнопки доступны только редактору канала")
        print("Нажатие от постороннего пользователя — отклонено")
        return

    action, _, fname = cb.get("data", "").partition("|")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    is_photo = bool(msg.get("photo"))   # черновик пришёл карточкой
    orig_text = msg.get("caption") or msg.get("text", "")

    if action == "pub":
        # «Одобрить»: пост не публикуется сразу, а встаёт в очередь
        # на слот своей рубрики (09:00 / 14:00 / 19:00 МСК).
        entries = load_entries()
        done = next((e for e in entries
                     if e.get("draft") == fname
                     and e.get("status") == "posted"), None)
        if done:
            answer(f"Уже опубликовано: {done.get('url', '')}")
            return
        queued = next((e for e in entries
                       if e.get("draft") == fname
                       and e.get("status") == "approved"), None)
        if queued:
            when = queued.get("slot") or "ближайший свободный слот"
            answer(f"Уже одобрено — ждёт выхода: {when}")
            return
        path = os.path.join(DRAFTS_DIR, fname)
        if not os.path.isfile(path):
            note = f"Черновик не найден в репозитории: {fname}"
            mark_draft(token, chat_id, message_id, is_photo, orig_text, note)
            answer(note)
            return
        info = parse_draft(path)
        slot = SLOT_BY_RUBRIC.get(info["rubric_label"], "")
        append_entry({
            "date": msk_now().date().isoformat(),
            "full_name": info["full_name"],
            "rubric_label": info["rubric_label"],
            "status": "approved",
            "draft": fname,
            "slot": slot,
        })
        when = f"{slot} (МСК)" if slot else "ближайший свободный слот"
        mark_draft(token, chat_id, message_id, is_photo, orig_text,
                   f"ОДОБРЕНО: выйдет в {when}")
        answer(f"Одобрено, выйдет в {when}")
        print(f"ОДОБРЕН черновик: {info['full_name'] or fname} → {when}")
        if (state.get("editing") or {}).get("draft") == fname:
            state.pop("editing", None)   # правка этого черновика уже не нужна

    elif action == "skip":
        path = os.path.join(DRAFTS_DIR, fname)
        full_name = ""
        rubric_label = ""
        if os.path.isfile(path):
            info = parse_draft(path)
            full_name, rubric_label = info["full_name"], info["rubric_label"]
        append_entry({
            "date": msk_now().date().isoformat(),
            "full_name": full_name,
            "rubric_label": rubric_label,
            "status": "skipped",
            "draft": fname,
        })
        mark_draft(token, chat_id, message_id, is_photo, orig_text,
                   "ПРОПУЩЕНО: проект исключён из будущих планов")
        answer("Пропущено")
        print(f"ПРОПУЩЕН черновик: {full_name or fname}")
        if (state.get("editing") or {}).get("draft") == fname:
            state.pop("editing", None)

    elif action == "edit":
        # «Изменить»: режим правки — следующий текст редактора в этом
        # чате перезапишет черновик. Кнопки решения на время правки
        # снимаются, чтобы под старым текстом не нажать «Одобрить».
        path = os.path.join(DRAFTS_DIR, fname)
        if not os.path.isfile(path):
            answer("Черновик не найден в репозитории")
            return
        if any(e.get("draft") == fname for e in load_entries()):
            answer("По этому черновику уже есть решение")
            return
        info = parse_draft(path)
        state["editing"] = {
            "draft": fname,
            "chat_id": chat_id,
            "message_id": message_id,
            "is_photo": is_photo,
            "orig": orig_text,
            "since": time.time(),
        }
        edit_draft_message(token, chat_id, message_id, is_photo,
                           info["post"], cancel_keyboard(fname))
        answer("Правка: пришлите полный текст поста сообщением")
        api(token, "sendMessage", {"chat_id": chat_id, "text":
            f"Режим правки: {fname}\n\n"
            "Пришлите следующим сообщением полный текст поста — он "
            "заменит текущий. Ссылки оформляйте как [текст](адрес). "
            "Команда /отмена выключает правку."})
        print(f"ПРАВКА черновика: {fname} — жду текст от редактора")

    elif action == "editcancel":
        # «Отмена правки»: вернуть кнопки решения и выйти из правки.
        active = (state.get("editing") or {}).get("draft") == fname
        if active:
            state.pop("editing", None)
        path = os.path.join(DRAFTS_DIR, fname)
        if os.path.isfile(path):
            info = parse_draft(path)
            edit_draft_message(token, chat_id, message_id, is_photo,
                               info["post"], draft_keyboard(fname))
        answer("Правка отменена" if active else "Правка уже не активна")
        if active:
            print(f"ПРАВКА ОТМЕНЕНА: {fname}")
    else:
        answer()

def process_update(update, token, owner, state):
    """Одно обновление: кнопка или сообщение. Возвращает состояние."""
    if "update_id" in update:
        state["last_update_id"] = update["update_id"]
    cb = update.get("callback_query")
    if cb:
        handle_callback(cb, token, owner, state)
        return state
    msg = update.get("message")
    if msg and msg.get("chat", {}).get("type") == "private":
        who = msg["chat"]["id"]
        if str(who) != str(owner):
            print(f"Сообщение от постороннего чата {who} — игнорирую")
        elif state.get("editing"):
            return apply_edit_text(token, owner, state,
                                   (msg.get("text") or "").strip())
        else:
            api(token, "sendMessage", {"chat_id": who, "text":
                "Это редакторский бот канала «GitHub дня». Черновики "
                "приходят сюда после запуска конвейера — под ними кнопки "
                "«Одобрить», «Изменить» и «Пропустить». Одобренные посты "
                "выходят в канал сами: 09:00, 14:00 и 19:00 по Москве."})
    return state


def drain_updates(token, owner):
    """Разобрать все накопленные нажатия кнопок и сообщения."""
    state = load_json(BOT_STATE, {"last_update_id": 0, "notified": []})
    total = 0
    while True:
        updates = get_updates(token, state.get("last_update_id", 0) + 1,
                             timeout=0)
        if not updates:
            break
        for u in updates:
            state = process_update(u, token, owner, state)
            total += 1
        save_json(BOT_STATE, state)
    return total


def apply_edit_text(token, owner, state, text):
    """Сообщение редактора во время правки — новый текст поста.

    Черновик в data/drafts/ перезаписывается, сообщение в личке
    обновляется (новый текст + кнопки решения), режим правки
    выключается. Если новый текст не влезает в подпись к фото,
    черновик присылается заново отдельным сообщением.
    """
    edit = state.get("editing") or {}
    fname = edit.get("draft", "")
    chat_id = edit.get("chat_id") or owner
    message_id = edit.get("message_id")
    is_photo = bool(edit.get("is_photo"))
    orig = edit.get("orig") or ""

    def reply(txt):
        api(token, "sendMessage", {"chat_id": owner, "text": txt})

    # Правка не висит вечно: если редактор передумал и молчит дольше
    # суток, случайное сообщение не должно перезаписать черновик.
    since = edit.get("since") or 0
    if time.time() - since > EDIT_TIMEOUT_HOURS * 3600:
        state.pop("editing", None)
        reply("Режим правки устарел (прошло больше суток) и закрыт. "
              "Нажмите «Изменить» заново, если правка ещё нужна.")
        print(f"ПРАВКА УСТАРЕЛА: {fname}")
        return state

    if text in ("/cancel", "/отмена"):
        state.pop("editing", None)
        path = os.path.join(DRAFTS_DIR, fname)
        if os.path.isfile(path):
            info = parse_draft(path)
            edit_draft_message(token, chat_id, message_id, is_photo,
                               info["post"], draft_keyboard(fname))
        reply("Правка отменена — текст черновика не менялся.")
        print(f"ПРАВКА ОТМЕНЕНА: {fname}")
        return state

    if text.startswith("/"):
        reply("Не знаю такой команды. Идёт правка черновика "
              f"{fname}: пришлите текст поста или команду /отмена.")
        return state

    if not text:
        reply("Пришлите текст поста сообщением или команду /отмена.")
        return state

    path = os.path.join(DRAFTS_DIR, fname)
    if not os.path.isfile(path):
        state.pop("editing", None)
        reply(f"Черновик не найден в репозитории: {fname} — "
              "правка прервана.")
        return state

    # финальная строка со ссылкой на репозиторий — часть формата
    # поста: дописываем и в отредактированный вручную текст
    info = parse_draft(path)
    text = ensure_repo_footer(text, info["full_name"])

    update_draft_post(path, text)
    state.pop("editing", None)

    updated = edit_draft_message(token, chat_id, message_id, is_photo,
                                 text, draft_keyboard(fname))
    if not updated:
        # Чаще всего — текст длиннее 1024 знаков и не влезает в
        # подпись к фото: старое сообщение помечаем, черновик
        # присылаем новым сообщением.
        mark_draft(token, chat_id, message_id, is_photo, orig,
                   "текст изменён — см. новое сообщение ниже")
        send_post(token, owner, text, full_name=info["full_name"],
                  keyboard=draft_keyboard(fname))

    note = "Текст черновика обновлён — проверьте и решайте кнопками."
    if len(text) > 1024:
        note += ("\nТекст длиннее 1024 знаков — в канал он уйдёт без "
                 "карточки, обычным сообщением.")
    reply(note)
    print(f"ОТРЕДАКТИРОВАН черновик: {fname}")
    return state

#   Режимы запуска

def cmd_notify(token, owner, force):
    """Отправить редактору черновики, по которым ещё нет решения.

    Повторно не шлём то, что уже отправляли (список «notified» в
    bot_state.json); с --force можно прислать заново всё нерешённое.
    Нажатия кнопок здесь не ждём — их разбирает workflow «Бот
    редактора» каждые 10 минут (или catchup вручную).
    """
    state = load_json(BOT_STATE, {})
    state.setdefault("last_update_id", 0)
    state.setdefault("notified", [])
    # страховка на случай, когда refill не запускался (ручной запуск
    # по конкретному проекту): забытые черновики не должны молчать.
    prune_notified(state)
    drafts = pending_drafts()
    fresh = [d for d in drafts if force or d["file"] not in state["notified"]]

    if not drafts:
        print("Нерешённых черновиков нет — редактору писать нечего.")
        return
    if not fresh:
        print("Все черновики уже отправлены редактору — новых нет.")
        return

    sent = 0
    for d in fresh:
        resp = send_post(token, owner, d["post"], full_name=d["full_name"],
                         keyboard=draft_keyboard(d["file"]))
        if resp.get("ok"):
            sent += 1
            state.setdefault("notified", []).append(d["file"])
            print(f"  Отправлен черновик: {d['file']}"
                  + (f" ({d['rubric_label']})" if d["rubric_label"] else ""))
        else:
            print(f"  НЕ отправлен {d['file']}: {resp.get('description')}")
            if resp.get("error_code") in (400, 403):
                print("  Подсказка: сначала напишите боту в Telegram "
                      "(кнопка START), затем запустите шаг снова.")
    save_json(BOT_STATE, state)
    if sent == 0:
        sys.exit("Не удалось отправить ни одного черновика — см. ошибки выше.")
    print(f"Отправлено редактору: {sent}. Нажатия кнопок подхватит "
          "workflow «Бот редактора» — он проверяет каждые 10 минут.")


def cmd_catchup(token, owner):
    """Пробуждение по расписанию: разобрать нажатия и закрыть слот.

    1) Разобрать накопленные нажатия кнопок и сообщения редактора.
    2) Проверить слоты: если слот 09:00 / 14:00 / 19:00 МСК уже
       наступил, а пост в нём ещё не вышел — опубликовать одобренный.

    3) Если включено живое окно (LIVE_MINUTES > 0) — не выключаться
       сразу, а остаться на линии: нажатия кнопок обрабатываются
       мгновенно, ответ под кнопкой («Одобрено…») приходит через
       секунды, а не со следующим запуском. Слоты проверяются
       каждую минуту окна — даже если расписание GitHub в этот час
       молчит.

    Это самолечение расписания. Раньше у каждого слота был единственный
    назначенный запуск, и GitHub Actions в часы пик его задерживал или
    бросал — пост уезжал на час, а то и на следующий день. Теперь слот
    закрывает первый добравшийся запуск: опоздание ограничено шагом
    расписания (10 минут), а не часами. Повторные запуски видят
    закрытый слот и ничего не дублируют.
    """
    total = drain_updates(token, owner)
    print(f"Обработано обновлений: {total}.")
    cmd_publish(token, owner, auto=True)

    if LIVE_MINUTES <= 0:
        return
    deadline = time.time() + LIVE_MINUTES * 60
    till = dt.datetime.fromtimestamp(deadline, MSK)
    print(f"Живое окно {LIVE_MINUTES:g} мин — на линии до "
          f"{till:%H:%M} МСК: кнопки отвечают сразу.")
    next_slot_check = 0.0
    while time.time() < deadline:
        state = load_json(BOT_STATE, {})
        updates = get_updates(token, state.get("last_update_id", 0) + 1,
                              POLL_SLICE)
        if updates:
            for u in updates:
                state = process_update(u, token, owner, state)
            save_json(BOT_STATE, state)
            print(f"  [живое окно] обновлений обработано: {len(updates)}")
        # после нажатий очередь могла измениться — проверяем слот сразу;
        # в пустую минуту — не чаще раза в минуту, чтобы не шуметь
        if updates or time.time() >= next_slot_check:
            cmd_publish(token, owner, auto=True)
            next_slot_check = time.time() + 60
        if not updates:
            time.sleep(1)
    print("Живое окно закрыто — выхожу.")


def cmd_refill():
    """Каким рубрикам нужен новый черновик (для «Сбора трендов»).

    Печатает через запятую ключи рубрик (no_code, vibe, learn) — их
    передают генератору: generate_draft.py --rubrics … Пустой вывод —
    добирать нечего.

    Рубрика попадает в список, только если по ней нет ни черновика
    без решения, ни одобренного поста в очереди и дневной лимит
    кандидатов не исчерпан. Время суток не важно: одобренные посты
    не пропадают — черновик, собранный вечером, выходит в ближайший
    свободный слот, даже если это завтра. Поэтому запуск после
    19:00 не простаивает, а готовит очередь на следующий день, а
    «Пропустить» в любое время приносит замену в течение часа.

    Заодно чистим «notified»: удалённые из репозитория черновики
    забываются, и перегенерированный черновик (даже с тем же именем
    файла) редактору придёт заново, а не потеряется молча.
    """
    state = load_json(BOT_STATE, {})
    state.setdefault("last_update_id", 0)
    state.setdefault("notified", [])
    forgotten = prune_notified(state)
    if forgotten:
        print(f"bot_state: забыто черновиков, удалённых из репозитория"
              f" — {forgotten}.", file=sys.stderr)

    entries = load_entries()
    covered = {e["rubric_label"] for e in entries
               if e.get("status") == "approved" and e.get("rubric_label")}
    covered |= {d["rubric_label"] for d in pending_drafts()
                if d["rubric_label"]}

    today = msk_now().date().isoformat()
    counts = {k: v for k, v in state.get("refill", {}).items()
              if isinstance(v, dict) and v.get("date") == today}

    keys = []
    for key, label in RUBRIC_KEYS.items():
        if label in covered:
            continue                      # кандидат уже есть
        done = counts.get(key, {}).get("count", 0)
        if done >= REFILL_DAILY_LIMIT:
            continue                      # лимит кандидатов на день
        counts[key] = {"date": today, "count": done + 1}
        keys.append(key)

    state["refill"] = counts
    save_json(BOT_STATE, state)
    if keys:
        print(",".join(keys))
    print("Добор: " + (", ".join(keys) if keys else "нечего"),
          file=sys.stderr)


def slot_filled_today(entries, current):
    """Закрыт ли сегодняшний слот current постом.

    True — если сегодня после начала слота уже что-то опубликовано:
    тогда повторные пробуждения не выкладывают в слот второй пост.
    Время сравниваем строками ISO: все posted_at пишет этот же бот по
    МСК («ГГГГ-ММ-ДДTЧЧ:ММ:СС+03:00»), поэтому «не раньше слота» —
    это posted_at >= «ГГГГ-ММ-ДДTЧЧ:ММ» сегодняшнего слота.
    """
    if not current:
        return False
    border = f"{msk_now().date().isoformat()}T{current}"
    return any(e.get("status") == "posted"
               and (e.get("posted_at") or "") >= border
               for e in entries)


def cmd_publish(token, owner, auto=False):
    """Публикация одного одобренного поста.

    auto=True — режим расписания (catchup): закрыть первый незакрытый
    слот. Порядок выбора поста:
      1) пост, чья рубрика соответствует текущему слоту;
      2) одобренный пост, чей слот уже прошёл (включая вчерашние);
      3) любой другой одобренный — слот не должен пустовать.
    Внутри пункта — кто раньше одобрен, тот раньше выходит.
    Слот уже закрыт постом или до первого слота дня → ничего не
    выходит. Одобренных постов нет совсем → слот пропускается.

    auto=False — ручной запуск publish: выложить один одобренный пост
    сейчас, вне расписания и без проверки «слот закрыт» — так можно
    выпустить пост досрочно или помочь каналу вручную.
    """
    pressed = drain_updates(token, owner)
    print(f"Нажатий обработано перед публикацией: {pressed}.")

    now = msk_now()
    now_hm = now.strftime("%H:%M")
    today = now.date().isoformat()
    current = max((s for s in SLOT_BY_RUBRIC.values() if s <= now_hm),
                  default=None)

    entries = load_entries()
    if auto:
        if not current:
            print("Первый слот дня (09:00 МСК) ещё не наступил.")
            return
        if slot_filled_today(entries, current):
            print(f"Слот {current} уже закрыт постом — повтор не нужен.")
            return

    approved = [e for e in entries
                if e.get("status") == "approved" and e.get("draft")]
    if not approved:
        print("Одобренных постов нет — слот пропущен.")
        return

    def order(entry):
        slot = entry.get("slot") or ""
        if slot and slot == current:
            return 0                      # пост этого слота (своя рубрика)
        if not slot or slot <= now_hm or (entry.get("date") or "") < today:
            return 1                      # слот прошёл / без слота
        return 2                          # досрочная выдача из другой рубрики

    target = sorted(approved, key=order)[0]

    path = os.path.join(DRAFTS_DIR, target["draft"])
    if not os.path.isfile(path):
        print(f"Черновик не найден в репозитории: {target['draft']} — "
              "запись остаётся в очереди, попробую в следующий слот.")
        return
    info = parse_draft(path)
    channel = os.environ.get("CHANNEL_ID", "").strip() or CHANNEL_DEFAULT
    resp = send_post(token, channel, info["post"],
                     full_name=info["full_name"])
    if not resp.get("ok"):
        print(f"Не удалось отправить в канал: {resp.get('description')}")
        return
    result = resp["result"]
    username = result.get("chat", {}).get("username", "")
    url = (f"https://t.me/{username}/{result.get('message_id', '')}"
           if username else "")
    target.update({
        "status": "posted",
        "posted_at": now.isoformat(timespec="seconds"),
        "message_id": result.get("message_id"),
        "url": url,
    })
    save_json(POSTED_LOG, entries)
    print(f"ОПУБЛИКОВАН пост (слот {current or now_hm} МСК): "
          f"{info['full_name'] or target['draft']}"
          + (f" → {url}" if url else ""))
    if url:
        api(token, "sendMessage",
            {"chat_id": owner, "text": f"Опубликовано: {url}"})


def cmd_whoami(token):
    print("Жду ваше сообщение боту (кнопка START или любой текст) "
          f"до {WHOAMI_TIMEOUT} сек...")
    print("Нажатия кнопок не трогаю — они останутся в очереди "
          "до следующего catchup.")
    deadline = time.time() + WHOAMI_TIMEOUT
    while time.time() < deadline:
        # offset всегда 1: посмотреть накопленные обновления, но НЕ
        # подтверждать их. Раньше offset двигался за последним
        # обновлением, и следующий опрос молча подтверждал (удалял из
        # очереди) нажатия кнопок, которые catchup ещё не разобрал.
        for u in get_updates(token, 1, POLL_SLICE):
            msg = u.get("message")
            if msg and msg.get("chat", {}).get("type") == "private":
                cid = msg["chat"]["id"]
                name = msg["chat"].get("first_name") or ""
                api(token, "sendMessage", {
                    "chat_id": cid,
                    "text": f"Вижу вас, {name}! Ваш chat_id: {cid}. "
                            "Сохраните его в Secrets репозитория как "
                            "OWNER_CHAT_ID."})
                print("=" * 52)
                print(f"ВАШ CHAT_ID: {cid}")
                print("=" * 52)
                print("Дальше: Settings → Secrets and variables → Actions →")
                print("New repository secret → имя OWNER_CHAT_ID, "
                      f"значение {cid}")
                return
        # в очереди могут висеть только нажатия кнопок: getUpdates
        # тогда отвечает мгновенно, и без паузы цикл молотил бы
        # Telegram вхолостую до конца таймаута
        time.sleep(3)
    print("Не дождался сообщения. Откройте чат с ботом, нажмите START")
    print("и запустите этот шаг ещё раз.")

#   Точка входа

def main():
    parser = argparse.ArgumentParser(
        description="«GitHub дня», этап 5: черновики в личку, публикация "
                    "по слотам 09:00 / 14:00 / 19:00 МСК.")
    parser.add_argument("mode",
                         choices=["notify", "catchup", "refill", "publish",
                                  "whoami"],
                         help="notify — отправить редактору нерешённые "
                              "черновики; catchup — разобрать накопленные "
                              "нажатия и закрыть слот, если он наступил; "
                              "refill — каким рубрикам нужен новый "
                              "черновик; publish — опубликовать одобренный "
                              "пост сейчас, вне расписания; whoami — "
                              "узнать chat_id редактора")
    parser.add_argument("--force", action="store_true",
                        help="отправить повторно даже уже отправленные "
                             "черновики")
    args = parser.parse_args()

    # refill — чисто локальная проверка данных, секреты Telegram не нужны
    if args.mode == "refill":
        cmd_refill()
        return

    token = os.environ.get("BOT_TOKEN", "").strip()
    owner = os.environ.get("OWNER_CHAT_ID", "").strip()

    if not token:
        print("Секрет BOT_TOKEN не задан — этап публикации пропущен "
              "(конвейер не пострадал).")
        print("Добавьте токен бота: Settings → Secrets and variables →")
        print("Actions → New repository secret → BOT_TOKEN. Черновики")
        print("тем временем сохранены в data/drafts/.")
        return
    if args.mode == "whoami":
        cmd_whoami(token)
        return
    if not owner:
        print("Секрет OWNER_CHAT_ID не задан — этап публикации пропущен.")
        print("Узнайте свой chat_id: Actions → «Бот редактора» →")
        print("Run workflow → whoami. Затем добавьте его в Secrets "
              "как OWNER_CHAT_ID.")
        return
    if args.mode == "notify":
        cmd_notify(token, owner, args.force)
    elif args.mode == "publish":
        cmd_publish(token, owner)
    else:
        cmd_catchup(token, owner)


if __name__ == "__main__":
    main()
