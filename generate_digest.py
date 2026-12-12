#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Ежедневные дайджесты Telegram-каналов в RSS. Версия "начисто".

Что делает:
1. Каждые 15 минут собирает новые посты 4 каналов через rss-bridge
   в накопительный архив posts_archive.json.
2. Ночью (00:00–05:59 МСК) собирает по одному RSS-item за прошедший
   день на каждый канал: одна новость = одно предложение с эмодзи
   по смыслу в начале, без указания источника ("пишет РБК" и т.п.).
3. Полный текст каждого поста сохраняется в HTML-страницу
   posts/<канал>/<дата>.html — "Ссылка" в дайджесте ведёт на неё
   (открывается без VPN), а уже с этой страницы при желании можно
   перейти в Telegram.
4. Всё старше 30 дней удаляется автоматически: записи в лентах,
   архив, HTML-страницы. Никакого вечного архива.

Фильтрации контента нет — в дайджест попадают все посты канала.
Убираются только технические артефакты: пустые посты (одно медиа без
текста), заглушки "This media is not supported...", пересланные посты
без собственного текста и точные дубли.
"""

import html
import json
import re
import sys
import time
import os
from datetime import datetime, timedelta, date, time as dt_time
from pathlib import Path
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup
from feedgen.feed import FeedGenerator

# --------------------------------------------------------------------------
# НАСТРОЙКИ
# --------------------------------------------------------------------------

# ПОМЕНЯЙТЕ, если у вас другой логин или имя репозитория!
# Это адрес GitHub Pages вашего репозитория. Как включить Pages — см.
# инструкцию, которую прислал Claude вместе с этим файлом.
PUBLIC_BASE_URL = "https://jbgoldie007.github.io/-bankrollo-rss"

CHANNELS = {
    "bankrollo": {
        "source": "https://wtf.roflcopter.fr/rss-bridge/?action=display&bridge=Telegram&username=bankrollo&format=Atom",
        "title": "Новости дня",
        "feed_file": "feed_bankrollo.xml",
        # Правила исключения — читает LLM, формулируйте по-человечески.
        "exclude_rules": (
            "лотереи и кто что выиграл; "
            "завуалированная реклама банков и корпоративный PR финансовых организаций "
            "(ВТБ, Сбер, РСХБ, Альфа, Т-Банк и т.п.: их проекты, рейтинги, объёмы переводов, "
            "участие в форумах, заявления их топ-менеджеров); "
            "прямая реклама продуктов и сервисов (Яндекс Пэй, Альфа-Капитал и т.п.); "
            "юмор, шутки, «жёлтые» и скабрёзные посты; "
            "курсы валют (доллар, евро, юань, риал и любые другие), если это не скачок более чем на 30%; "
            "бытовая криминальная хроника (убил, застрелил, задержали обычного человека), "
            "если это не резонансное событие и не известная личность; "
            "дешёвые авиабилеты и куда улететь задёшево; "
            "сравнение стоимости жилья в разных городах или странах; "
            "статистика Росстата о зарплатах"
        ),
        # Подстраховка по ключевым словам (регулярные выражения, без учёта регистра).
        "exclude_keywords": [
            r"лотере", r"джекпот", r"росстат",
            r"курс (доллара|евро|юаня|рубля)", r"авиабилет",
        ],
        "exclude_raw_html": [],
    },
    "victorstepanych": {
        "source": "https://wtf.roflcopter.fr/rss-bridge/?action=display&bridge=Telegram&username=victorstepanych&format=Atom",
        "title": "Геополитика",
        "feed_file": "feed_victorstepanych.xml",
        "exclude_rules": (
            "просьбы о помощи и сборы денег — для животных, людей, приютов, храмов, монастырей"
        ),
        "exclude_keywords": [
            r"помог(и|ите)\b", r"нужна помощь", r"сбор средств", r"реквизит",
            r"пожертв", r"приют", r"благотворит",
        ],
        "exclude_raw_html": [],
    },
    "naeconomila": {
        "source": "https://wtf.roflcopter.fr/rss-bridge/?action=display&bridge=Telegram&username=naeconomila&format=Atom",
        "title": "НаЭкономила",
        "feed_file": "feed_naeconomila.xml",
        "exclude_rules": (
            "сертификаты; бесплатные дебетовые карты; бонусы или кэшбэк за оформление кредитной карты; "
            "банк повысил или изменил ставку по накопительному счёту или вкладу; подарочные карты"
        ),
        "exclude_keywords": [
            r"сертификат", r"дебетов", r"кредитн\w* карт", r"накопительн",
            r"\bвклад", r"подарочн\w* карт",
        ],
        "exclude_raw_html": [],
    },
}

ARCHIVE_PATH = Path("posts_archive.json")
DIGEST_STATE_PATH = Path("digest_state.json")
POSTS_DIR = Path("posts")

KEEP_DAYS = 30            # хранить записи лент, страницы постов и архив 30 дней

# Картинки к постам: скачиваются в posts/img/<канал>/<дата>/ и показываются
# на странице поста. Хранятся меньше, чем текст, — чтобы не раздувать репозиторий.
IMAGES_ENABLED = True
IMAGE_KEEP_DAYS = 5       # через сколько дней удалять картинки
IMAGE_MAX_PER_POST = 6    # не больше стольких картинок на один пост
IMAGE_MAX_SIDE = 800      # уменьшать до такой длинной стороны (px) — чётко на телефоне
IMAGE_QUALITY = 65        # качество JPEG после сжатия
IMAGE_MAX_BYTES = 8_000_000
IMAGES_DIR = POSTS_DIR / "img"

# Дайджест за прошедший день собирается при ПЕРВОМ запуске после полуночи (МСК),
# во сколько бы он ни случился. Если GitHub пропустил запуски, следующий запуск
# дособерёт все пропущенные дни за последние CATCHUP_DAYS дней.
CATCHUP_DAYS = 4

# Сколько секунд за один запуск можно тратить на нейросеть. Если она тормозит,
# остальные дайджесты соберутся без неё (первое предложение поста), чтобы
# запуск успел завершиться и ничего не потерялось.
LLM_TIME_BUDGET = 540

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Бесплатные модели на OpenRouter постоянно меняются (одни убирают, другие
# добавляют). Поэтому при каждом запуске скрипт сам смотрит актуальный список
# бесплатных моделей и берёт лучшие из доступных — по этому порядку
# предпочтений (ищется кусок названия модели).
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
PREFERRED_FREE_MODELS = [
    "nemotron-3-ultra",
    "gemma-4-31b",
    "deepseek-v4",
    "deepseek",
    "kimi-k2",
    "glm-5",
    "mistral-medium",
    "nemotron-3-super",
    "gpt-oss-120b",
    "llama-3.3-70b",
    "qwen3",
]
MAX_MODELS_TO_TRY = 3
# Не подходят для пересказа новостей (код, картинки, звук, модерация, мини-модели).
SKIP_MODEL_WORDS = ["code", "coder", "safety", "guard", "lyria", "audio", "vision", "-vl", "omni",
                    "nano", "-mini", "embed"]
# Последний запасной вариант: OpenRouter сам выберет любую бесплатную модель.
OPENROUTER_FALLBACK_MODEL = "openrouter/free"

REQUEST_TIMEOUT = 25
HISTORY_MAX_PAGES = 20  # максимум страниц на канал за запуск
HISTORY_TIMEOUT = 8
HISTORY_TIME_BUDGET = 75  # общий бюджет догрузки, секунды
MAX_RETRIES = 3
BACKOFF_BASE = 2

MSK = ZoneInfo("Europe/Moscow")
UTC = ZoneInfo("UTC")

# --------------------------------------------------------------------------
# ЧИСТКА ТЕКСТА (только технический мусор, не контент)
# --------------------------------------------------------------------------

ARTIFACT_PATTERNS = [
    re.compile(r"Please open Telegram to view this post\.?\s*", re.IGNORECASE),
    re.compile(r"This media is not supported in your browser\.?\s*", re.IGNORECASE),
    re.compile(r"Media is too big\.?\s*", re.IGNORECASE),
    re.compile(r"VIEW IN TELEGRAM\.?\s*", re.IGNORECASE),
]

FORWARDED_RE = re.compile(r"^\s*forwarded\s+from\b", re.IGNORECASE)

GLOBAL_PREFIXES_TO_STRIP = ["Банки, деньги, два офшора"]

KNOWN_SOURCE_NAMES = [
    "РБК", "Известия", "Ведомости", "Baza", "Mash", "Shot", "Readovka",
    "РИА Новости", "РИА", "ТАСС", "Интерфакс", "Коммерсантъ", "Коммерсант",
    "The Times of India", "Bloomberg", "Reuters", "BBC", "Forbes",
    "The New York Times", "Financial Times", "112",
]
_sources_escaped = "|".join(
    re.escape(s) for s in sorted(KNOWN_SOURCE_NAMES, key=len, reverse=True)
)
SOURCE_DASH_SUFFIX_RE = re.compile(
    rf"\s*[—–-]\s*(?:{_sources_escaped})\.?\s*$", re.IGNORECASE
)
SOURCE_VERB_SUFFIX_RE = re.compile(
    r"[,;]?\s*(?:пишет|пишут|сообщает|сообщают|передаёт|передают|уточняет|уточняют|"
    r"информирует|информируют)\s+[A-ZА-ЯЁ][\w]*(?:\s+[\wА-Яа-яЁё]+){0,4}\.?\s*$",
    re.UNICODE,
)

CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")


def log(msg: str) -> None:
    ts = datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S MSK")
    print(f"[{ts}] {msg}", flush=True)


def extract_msgid(link: str):
    if not link:
        return None
    m = re.search(r"/(\d+)(?:[?#].*)?$", link.strip().rstrip("/"))
    return int(m.group(1)) if m else None


def strip_source_attribution(text: str) -> str:
    if not text:
        return text
    for _ in range(2):
        before = text
        text = SOURCE_DASH_SUFFIX_RE.sub("", text)
        text = SOURCE_VERB_SUFFIX_RE.sub("", text)
        text = text.strip()
        if text == before:
            break
    return text


def strip_known_prefixes(text: str) -> str:
    for prefix in GLOBAL_PREFIXES_TO_STRIP:
        pattern = r"^\s*" + re.escape(prefix) + r"\s*[:\-–—,]*\s*"
        text = re.sub(pattern, "", text, flags=re.IGNORECASE)
    return text.strip()


def text_fingerprint(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()[:300]


def prepare_text(raw_html: str):
    """Единая чистка текста поста. Возвращает текст либо None,
    если реального текста в посте нет (его нужно пропустить)."""
    text = BeautifulSoup(raw_html or "", "html.parser").get_text(separator=" ", strip=True)
    for pattern in ARTIFACT_PATTERNS:
        text = pattern.sub("", text)
    # Проверяем после чистки: "Please open Telegram... Forwarded from ..." —
    # тоже пересланный пост.
    if FORWARDED_RE.search(text):
        return None
    text = strip_known_prefixes(text)
    text = strip_source_attribution(text)
    text = re.sub(r"\s+", " ", text).strip()
    if "пост без текста" in text.lower():
        return None
    if len(text) < 10:
        return None
    return text


def _looks_russian(texts: list) -> bool:
    non_empty = [t for t in texts if t and t.strip()]
    if not non_empty:
        return True
    with_cyrillic = sum(1 for t in non_empty if CYRILLIC_RE.search(t))
    return with_cyrillic >= max(1, round(len(non_empty) * 0.7))


# ---- Фильтрация по ключевым словам (подстраховка, работает и без LLM) ----

def keyword_excluded(text: str, raw_html: str, cfg: dict) -> bool:
    for pat in cfg.get("exclude_keywords", []):
        if re.search(pat, text, re.IGNORECASE):
            return True
    if raw_html:
        for pat in cfg.get("exclude_raw_html", []):
            if re.search(pat, raw_html, re.IGNORECASE):
                return True
    return False


# ---- Нечёткие дубли: одинаковая новость с чуть другой формулировкой ----

_WORD_RE = re.compile(r"[а-яёa-z0-9]{4,}", re.IGNORECASE)


def word_set(text: str) -> set:
    # Берём первые 5 букв слова как грубую "основу": концерта/концерт, отмены/отменят
    # считаются одним словом — иначе русские окончания ломают сравнение.
    return set(w.lower()[:5] for w in _WORD_RE.findall(text or ""))


def is_near_duplicate(text: str, kept_word_sets: list, threshold: float = 0.55) -> bool:
    ws = word_set(text)
    if len(ws) < 4:
        return False
    for other in kept_word_sets:
        if not other:
            continue
        inter = len(ws & other)
        union = len(ws | other)
        if union and inter / union >= threshold:
            return True
    return False


# ---- Эмодзи в начале строки гарантированно ----

_EMOJI_START_RE = re.compile(
    "^[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\U0001F1E6-\U0001F1FF"
    "\u2190-\u21FF\u2300-\u23FF\u25A0-\u25FF]"
)


def ensure_emoji(summary: str) -> str:
    s = (summary or "").strip()
    if not s:
        return s
    if _EMOJI_START_RE.match(s):
        return s
    return "📰 " + s


SKIP_MARK = "SKIP"


def is_skip(value) -> bool:
    return isinstance(value, str) and re.sub(r"[^A-Za-z]", "", value).upper() == SKIP_MARK


# --------------------------------------------------------------------------
# СБОР ПОСТОВ
# --------------------------------------------------------------------------

def fetch_source(url: str):
    try:
        resp = requests.get(
            url,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": "Mozilla/5.0 (compatible; DigestBot/2.0)"},
        )
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
        if parsed.bozo and not parsed.entries:
            log(f"Источник вернул некорректный фид: {url}")
            return None
        return parsed
    except Exception as e:
        log(f"Не удалось получить источник {url}: {e}")
        return None


def parse_history_page(raw_html: str, channel_name: str) -> list:
    """Превращаем публичную историю Telegram в записи формата RSS-Bridge."""
    soup = BeautifulSoup(raw_html, "html.parser")
    entries = []
    for msg in soup.select(".tgme_widget_message[data-post]"):
        match = re.fullmatch(re.escape(channel_name) + r"/(\d+)", msg.get("data-post", ""), re.I)
        stamp = msg.select_one(".tgme_widget_message_date time[datetime]")
        if not match or stamp is None:
            continue
        try:
            dt = datetime.fromisoformat(stamp["datetime"].replace("Z", "+00:00"))
            if dt.tzinfo is None:
                continue
        except ValueError:
            continue
        chunks = []
        # Сохраняем те же заголовки пересылки и цитаты, что RSS-Bridge.
        forwarded = msg.select_one(".tgme_widget_message_forwarded_from")
        if forwarded:
            chunks.append(str(forwarded))
        reply = msg.select_one(".tgme_widget_message_reply")
        if reply:
            author = reply.select_one(".tgme_widget_message_author_name")
            quoted = reply.select_one(".tgme_widget_message_text, .tgme_widget_message_metatext")
            chunks.append("<blockquote>" + (str(author) if author else "") +
                          (str(quoted) if quoted else "") +
                          html.escape(reply.get("href", "")) + "</blockquote>")
        body = msg.select_one(".tgme_widget_message_bubble > .tgme_widget_message_text")
        if body is None:
            body = msg.select_one(".tgme_widget_message_text.js-message_text")
            if body is not None and body.find_parent(class_="tgme_widget_message_reply"):
                body = None
        if body is not None:
            chunks.append(str(body))
        for media in msg.select(".tgme_widget_message_photo_wrap, .tgme_widget_message_video_thumb"):
            chunks.append(str(media))
        preview = msg.select_one(".tgme_widget_message_link_preview")
        if preview is not None:
            chunks.append(str(preview))
        poll = msg.select_one(".tgme_widget_message_poll")
        if poll:
            chunks.append(str(poll))
        # Не превращаем голую цитату, пересылку или картинку в новую новость.
        if body is None and poll is None and preview is None:
            continue
        entries.append({
            "link": f"https://t.me/{channel_name}/{match.group(1)}",
            "summary": "<br>".join(chunks),
            "published_parsed": dt.astimezone(UTC).utctimetuple(),
        })
    return entries


def fetch_history(channel_name: str, cutoff: date, deadline: float) -> list:
    """Идём назад по публичным страницам, включая дырки между известными ID."""
    entries, seen = [], set()
    before = None
    covered = False
    for _ in range(HISTORY_MAX_PAGES):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            response = requests.get(
                f"https://t.me/s/{channel_name}",
                params={"before": before} if before is not None else {},
                timeout=min(HISTORY_TIMEOUT, remaining),
                headers={"User-Agent": "Mozilla/5.0 (compatible; DigestBot/2.0)"},
            )
            response.raise_for_status()
            soup = BeautifulSoup(response.content, "html.parser")
            # Для пагинации считаем ВСЕ ID, в том числе посты без текста.
            ids = []
            dates = []
            for msg in soup.select(".tgme_widget_message[data-post]"):
                m = re.fullmatch(re.escape(channel_name) + r"/(\d+)", msg.get("data-post", ""), re.I)
                if not m:
                    continue
                ids.append(int(m.group(1)))
                stamp = msg.select_one(".tgme_widget_message_date time[datetime]")
                if stamp:
                    try:
                        dt = datetime.fromisoformat(stamp["datetime"].replace("Z", "+00:00"))
                        if dt.tzinfo is not None:
                            dates.append(dt.astimezone(MSK).date())
                    except ValueError:
                        pass
            if not ids:
                log(f"[{channel_name}] История Telegram: нет ID на странице.")
                break
            for entry in parse_history_page(response.text, channel_name):
                d = datetime(*entry["published_parsed"][:6], tzinfo=UTC).astimezone(MSK).date()
                if d >= cutoff and entry["link"] not in seen:
                    entries.append(entry)
                    seen.add(entry["link"])
            if dates and min(dates) < cutoff:
                covered = True
                break
            cursor = min(ids)
            if before is not None and cursor >= before:
                log(f"[{channel_name}] История Telegram: курсор не меняется.")
                break
            before = cursor
        except Exception as e:
            log(f"[{channel_name}] История Telegram недоступна: {e}")
            break
    log(f"[{channel_name}] История Telegram: {len(entries)} текстовых записей; "
        f"граница {cutoff}: {'достигнута' if covered else 'не достигнута'}.")
    return entries


# --------------------------------------------------------------------------
# КАРТИНКИ К ПОСТАМ
# --------------------------------------------------------------------------
# Telegram отдаёт картинки со своего сервера (telesco.pe), который, как и t.me,
# может не открываться без VPN. Поэтому скачиваем их к себе: на странице поста
# они грузятся с github.io вместе с текстом.

_IMG_SRC_RE = re.compile(r"""<img[^>]+src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_BG_URL_RE = re.compile(r"""background-image\s*:\s*url\(\s*['"]?([^'")]+)""", re.IGNORECASE)


def extract_image_urls(raw_html: str) -> list:
    """Ссылки на фото поста (только файлы с CDN Telegram — без эмодзи и иконок)."""
    found = []
    for url in _IMG_SRC_RE.findall(raw_html or "") + _BG_URL_RE.findall(raw_html or ""):
        url = html.unescape(url.strip())
        if url.startswith("//"):
            url = "https:" + url
        if not url.startswith("http"):
            continue
        host_ok = ("telesco.pe" in url) or ("cdn-telegram.org" in url) or ("telegram-cdn.org" in url)
        if host_ok and "/file/" in url and url not in found:
            found.append(url)
        if len(found) >= IMAGE_MAX_PER_POST:
            break
    return found


def _compress_image(data: bytes):
    """Уменьшает и пережимает картинку. Если Pillow не установлен или файл
    не открывается — возвращает исходные байты (ничего не ломается)."""
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(data))
        img = img.convert("RGB")
        img.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
        out = BytesIO()
        img.save(out, format="JPEG", quality=IMAGE_QUALITY, optimize=True, progressive=True)
        small = out.getvalue()
        return small if len(small) < len(data) else data
    except Exception:
        return data


def download_post_images(channel_name: str, post_date: str, msgid, urls: list) -> list:
    """Скачивает картинки поста. Возвращает пути относительно папки posts/
    (например img/bankrollo/2026-10-21/68641_1.jpg). Любая ошибка — просто
    без этой картинки, сбор постов не прерывается."""
    if not IMAGES_ENABLED or not urls or msgid is None:
        return []
    day_dir = IMAGES_DIR / channel_name / post_date
    saved = []
    for i, url in enumerate(urls[:IMAGE_MAX_PER_POST], 1):
        rel = f"img/{channel_name}/{post_date}/{msgid}_{i}.jpg"
        target = POSTS_DIR / rel
        if target.exists():
            saved.append(rel)
            continue
        try:
            resp = requests.get(
                url, timeout=20,
                headers={"User-Agent": "Mozilla/5.0 (compatible; DigestBot/2.0)"},
            )
            ctype = resp.headers.get("Content-Type", "")
            if resp.status_code != 200 or not ctype.startswith("image/"):
                log(f"[{channel_name}] Картинка не скачалась ({resp.status_code}, {ctype or 'нет типа'}).")
                continue
            if len(resp.content) > IMAGE_MAX_BYTES:
                continue
            day_dir.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_compress_image(resp.content))
            saved.append(rel)
        except Exception as e:
            log(f"[{channel_name}] Ошибка загрузки картинки: {e}")
    return saved


def prune_old_images() -> None:
    """Удаляет папки с картинками старше IMAGE_KEEP_DAYS дней."""
    if not IMAGES_DIR.exists():
        return
    import shutil
    cutoff = datetime.now(MSK).date() - timedelta(days=IMAGE_KEEP_DAYS)
    removed = 0
    for day_dir in IMAGES_DIR.glob("*/*"):
        if not day_dir.is_dir():
            continue
        try:
            d = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        if d < cutoff:
            shutil.rmtree(day_dir, ignore_errors=True)
            removed += 1
    if removed:
        log(f"Удалено папок со старыми картинками: {removed}.")


def load_archive() -> dict:
    if not ARCHIVE_PATH.exists():
        return {}
    try:
        return json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"Не удалось прочитать архив, начинаю с пустого: {e}")
        return {}


def prune_archive(archive: dict) -> dict:
    cutoff = (datetime.now(MSK).date() - timedelta(days=KEEP_DAYS + 1)).isoformat()
    return {k: v for k, v in archive.items() if v.get("date", "9999") >= cutoff}


def collect_posts() -> dict:
    archive = load_archive()
    new_count = 0
    skipped = 0
    images_count = 0
    image_cutoff = datetime.now(MSK).date() - timedelta(days=IMAGE_KEEP_DAYS)

    seen_fp = {}
    for v in archive.values():
        seen_fp.setdefault(v.get("channel"), set()).add(text_fingerprint(v.get("text", "")))

    history_cutoff = datetime.now(MSK).date() - timedelta(days=CATCHUP_DAYS)
    for channel_name, cfg in CHANNELS.items():
        parsed = fetch_source(cfg["source"])
        entries = list(getattr(parsed, "entries", []) or [])
        # Каждому каналу выделяем собственную долю бюджета, чтобы
        # недоступность первого не лишала остальные резервного источника.
        deadline = time.monotonic() + HISTORY_TIME_BUDGET / len(CHANNELS)
        entries.extend(fetch_history(channel_name, history_cutoff, deadline))
        seen_ids = set()
        for entry in entries:
            link = (entry.get("link") or "").strip()
            if not link:
                continue

            msgid = extract_msgid(link)
            key = f"{channel_name}:{msgid}" if msgid is not None else f"{channel_name}:{link}"
            if key in seen_ids:
                continue
            raw = entry.get("summary", "")
            if not raw and entry.get("content"):
                raw = entry["content"][0].get("value", "")

            if key in archive:
                seen_ids.add(key)
                # Пост уже собран ранее (до появления картинок) — докачиваем
                # картинки, если он свежий и картинок у него ещё нет.
                old = archive[key]
                if IMAGES_ENABLED and "images" not in old:
                    try:
                        fresh = date.fromisoformat(old.get("date", "1970-01-01")) >= image_cutoff
                    except ValueError:
                        fresh = False
                    if fresh:
                        old["images"] = download_post_images(
                            channel_name, old["date"], old.get("msgid"), extract_image_urls(raw))
                        images_count += len(old["images"])
                continue

            if getattr(entry, "published_parsed", None):
                pub_dt = datetime(*entry.published_parsed[:6], tzinfo=UTC)
            elif getattr(entry, "updated_parsed", None):
                pub_dt = datetime(*entry.updated_parsed[:6], tzinfo=UTC)
            else:
                pub_dt = datetime.now(UTC)

            text = prepare_text(raw)
            if text is None:
                skipped += 1
                log(f"[{channel_name}] {msgid}: исключён (нет текста/технический мусор)")
                continue

            if keyword_excluded(text, raw, cfg):
                skipped += 1
                seen_ids.add(key)
                log(f"[{channel_name}] {msgid}: исключён (ключевые слова)")
                continue

            fp = text_fingerprint(text)
            fps = seen_fp.setdefault(channel_name, set())
            if fp in fps:
                skipped += 1
                seen_ids.add(key)
                log(f"[{channel_name}] {msgid}: исключён (точный дубль)")
                continue

            post_date = pub_dt.astimezone(MSK).date().isoformat()
            images = download_post_images(channel_name, post_date, msgid, extract_image_urls(raw))
            images_count += len(images)

            archive[key] = {
                "channel": channel_name,
                "date": post_date,
                "link": link,
                "text": text,
                "msgid": msgid,
                "ts": pub_dt.astimezone(UTC).isoformat(),
                "images": images,
            }
            fps.add(fp)
            seen_ids.add(key)
            new_count += 1

    archive = prune_archive(archive)
    ARCHIVE_PATH.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Новых постов: {new_count}. Пропущено (мусор/дубли): {skipped}. "
        f"Картинок скачано: {images_count}. В архиве: {len(archive)}.")
    try:
        prune_old_images()
    except Exception as e:
        log(f"Не удалось удалить старые картинки: {e}")
    return archive


# --------------------------------------------------------------------------
# РЕЗЮМЕ: ОДНО ПРЕДЛОЖЕНИЕ + ЭМОДЗИ, ОДИН ЗАПРОС НА КАНАЛ В ДЕНЬ
# --------------------------------------------------------------------------

def first_sentence(s: str) -> str:
    """Первое предложение пересказа (точка/!/? и дальше заглавная буква)."""
    parts = re.split(r"(?<=[.!?…])\s+(?=[«\"A-ZА-ЯЁ])", s.strip(), maxsplit=1)
    return parts[0].strip() if parts else s


def algorithmic_summary(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return "Новый пост в канале."
    sentences = re.split(r"(?<=[.!?])\s+", text)
    first = sentences[0] if sentences else text
    if len(first) > 200:
        first = first[:197].rstrip() + "..."
    return strip_source_attribution(first)


CHUNK_SIZE = 8   # постов в одном запросе к LLM — меньше порция, внимательнее к каждому посту
POST_TEXT_LIMIT = 2000   # сколько символов поста отдаём нейросети

_MODELS_CACHE = None


def get_models() -> list:
    """Список моделей для этого запуска: лучшие доступные бесплатные + запасной автовыбор."""
    global _MODELS_CACHE
    if _MODELS_CACHE is not None:
        return _MODELS_CACHE
    chosen = []
    try:
        resp = requests.get(OPENROUTER_MODELS_URL, timeout=20)
        resp.raise_for_status()
        free_ids = []
        for m in resp.json().get("data", []):
            mid = m.get("id", "")
            pricing = m.get("pricing") or {}
            is_free = mid.endswith(":free") or (
                str(pricing.get("prompt", "1")) in ("0", "0.0") and str(pricing.get("completion", "1")) in ("0", "0.0"))
            if not is_free or mid == OPENROUTER_FALLBACK_MODEL:
                continue
            if any(w in mid.lower() for w in SKIP_MODEL_WORDS):
                continue
            free_ids.append(mid)
        for pref in PREFERRED_FREE_MODELS:
            for mid in free_ids:
                if pref in mid.lower() and mid not in chosen:
                    chosen.append(mid)
                    break
            if len(chosen) >= MAX_MODELS_TO_TRY:
                break
        log(f"Бесплатных моделей на OpenRouter: {len(free_ids)}. Выбраны: {', '.join(chosen) or 'нет подходящих'}.")
    except Exception as e:
        log(f"Не удалось получить список моделей OpenRouter: {e}")
    _MODELS_CACHE = chosen + [OPENROUTER_FALLBACK_MODEL]
    return _MODELS_CACHE


def build_prompt(posts: list, exclude_rules: str, prior_summaries=()) -> str:
    numbered = "\n".join(f"{i + 1}. {p['text'][:POST_TEXT_LIMIT]}" for i, p in enumerate(posts))
    rules_block = ""
    if exclude_rules:
        rules_block = (
            "ПРАВИЛА ИСКЛЮЧЕНИЯ для этого канала — если пост подходит хотя бы под одно, "
            f"вместо резюме верни строку \"{SKIP_MARK}\": {exclude_rules}.\n"
        )
    context = ""
    if prior_summaries:
        context = ("Уже опубликованные новости (только контекст для проверки дублей, "
                   "не включай их в ответ):\n" + json.dumps(list(prior_summaries), ensure_ascii=False) + "\n")
    return (
        "Ты составляешь новостной дайджест Telegram-канала. "
        f"Ниже {len(posts)} постов, пронумерованных по порядку.\n"
        + rules_block +
        f"Для проверки дублей верни \"{SKIP_MARK}\", если пост повторяет более ранний пост "
        "из списка или уже опубликованную новость без существенных новых фактов. "
        "Продолжения событий, новые факты и дополнительные условия акций сохраняй, "
        "если они не подпадают под правила исключения канала.\n"
        + context +
        "Для каждого остального поста напиши ОДНО короткое предложение на русском языке "
        "своими словами — только главное событие: что произошло и с кем/где. "
        "Обычно это 6–15 слов. Подробности, пояснения, последствия, реакции и второстепенные "
        "цифры отбрасывай. Цифры оставляй, только если без них теряется смысл новости "
        "(например, новая ставка, цена, число погибших). Не копируй предложение из поста.\n"
        "Пример. Пост: «Село Лох в России третий день оцеплено пожарами, жители самостоятельно "
        "возят воду на тракторах для защиты домов и заповедных лесов.» "
        "Пересказ: «🔥 Село Лох в России третий день оцеплено пожарами.»\n"
        "Ещё пример. Пост: «Банк России на заседании в пятницу сохранил ключевую ставку на уровне "
        "16% годовых. Регулятор отметил, что инфляция замедляется быстрее ожиданий.» "
        "Пересказ: «🏦 ЦБ сохранил ключевую ставку 16%.»\n"
        "В начало каждого пересказа ОБЯЗАТЕЛЬНО поставь один подходящий по смыслу эмодзи. "
        "Если исходный пост на другом языке — переведи суть на русский. "
        "НЕ указывай источник новости (никаких 'пишет РБК', 'сообщает Baza', "
        "'— Известия' и т.п.) — только само событие.\n"
        "Верни ТОЛЬКО валидный JSON-массив строк без пояснений и markdown, "
        f"ровно {len(posts)} элементов, в том же порядке.\n\n"
        "Посты:\n" + numbered
    )


def _call_openrouter(model: str, prompt: str):
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 6000,
    }
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/",
        "X-Title": "Telegram Digest Bot",
    }
    return requests.post(OPENROUTER_URL, headers=headers, json=body, timeout=REQUEST_TIMEOUT)


def _summarize_chunk(posts: list, exclude_rules: str, prior_summaries=()):
    """Один запрос к LLM на порцию постов. Возвращает список той же длины:
    строка-резюме либо None (пост нужно исключить). При провале — None."""
    prompt = build_prompt(posts, exclude_rules, prior_summaries)

    for model in get_models():
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = _call_openrouter(model, prompt)
            except Exception as e:
                log(f"OpenRouter: ошибка соединения ({model}, попытка {attempt}): {e}")
                time.sleep(BACKOFF_BASE ** attempt)
                continue

            if resp.status_code == 404:
                log(f"OpenRouter: модель {model} недоступна (404) — следующая модель.")
                break
            if resp.status_code == 429:
                wait = BACKOFF_BASE ** attempt
                log(f"OpenRouter: 429 для {model}, повтор через {wait}s.")
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                log(f"OpenRouter: ошибка {resp.status_code} для {model}: {resp.text[:200]}")
                time.sleep(BACKOFF_BASE ** attempt)
                continue

            try:
                data = resp.json()
                content = (data["choices"][0]["message"].get("content") or "").strip()
                content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
                content = re.sub(r"^```(json)?|```$", "", content, flags=re.MULTILINE).strip()
                # Иногда модель пишет пояснение до/после массива — берём сам массив.
                if not content.startswith("["):
                    m = re.search(r"\[.*\]", content, re.DOTALL)
                    if m:
                        content = m.group(0)
                items = json.loads(content)
                if not (
                    isinstance(items, list)
                    and len(items) == len(posts)
                    and all(isinstance(s, str) for s in items)
                ):
                    log(f"OpenRouter: неожиданный формат ({model}), пробую ещё.")
                    time.sleep(BACKOFF_BASE ** attempt)
                    continue

                result = []
                bad_items = 0
                for post, s in zip(posts, items):
                    if is_skip(s):
                        result.append(None)
                        continue
                    s = strip_source_attribution(first_sentence(s.strip()))
                    # Ответ без русских букв или слишком короткий ("stash" и т.п.)
                    # — модель сломалась на этом посте; берём первое предложение.
                    if len(s) < 15 or not CYRILLIC_RE.search(s):
                        bad_items += 1
                        s = algorithmic_summary(post["text"])
                    result.append(s)
                if bad_items:
                    log(f"OpenRouter: {bad_items} пересказ(ов) были пустыми/битыми — заменены первым предложением поста.")

                kept = [s for s in result if s]
                # Если модель "пропустила" вообще всё — это подозрительно, считаем ответ битым.
                if not kept and len(posts) >= 3 and not prior_summaries:
                    log(f"OpenRouter: модель {model} исключила все посты — не верю, пробую ещё.")
                    time.sleep(BACKOFF_BASE ** attempt)
                    continue
                if kept and not _looks_russian(kept):
                    log(f"OpenRouter: ответ не на русском ({model}), пробую ещё.")
                    time.sleep(BACKOFF_BASE ** attempt)
                    continue

                log(f"OpenRouter: порция из {len(posts)} постов готова (модель {model}), "
                    f"исключено по правилам: {len(posts) - len(kept)}.")
                return result
            except Exception as e:
                log(f"OpenRouter: не удалось разобрать ответ ({model}): {e}")
            time.sleep(BACKOFF_BASE ** attempt)

    return None


_RUN_STARTED = time.monotonic()
LLM_UNAVAILABLE = "LLM_UNAVAILABLE"   # нейросеть не успела/не ответила в этом запуске

# Если нейросеть не успела, свежий день откладывается до следующего запуска
# (они идут каждые 30 минут – несколько часов), а не собирается "сырым" текстом.
# Запасной вариант без нейросети — только если день старше стольких дней.
LLM_WAIT_DAYS = 2


def summarize_batch(posts: list, exclude_rules: str, prior_summaries=()):
    """Резюме для всех постов канала за день. Возвращает список той же длины,
    где элемент — строка-резюме либо None (исключить). Если LLM недоступен
    хотя бы для одной порции — None целиком (сработает алгоритмический фолбэк)."""
    if not OPENROUTER_API_KEY:
        log("OPENROUTER_API_KEY не задан — использую алгоритмическое резюме.")
        return None
    if time.monotonic() - _RUN_STARTED > LLM_TIME_BUDGET:
        log("Время на нейросеть в этом запуске исчерпано.")
        return LLM_UNAVAILABLE

    result = []
    for i in range(0, len(posts), CHUNK_SIZE):
        chunk = posts[i:i + CHUNK_SIZE]
        if time.monotonic() - _RUN_STARTED > LLM_TIME_BUDGET:
            log("Время на нейросеть в этом запуске исчерпано.")
            return LLM_UNAVAILABLE
        context = list(prior_summaries) + [s for s in result if s]
        chunk_result = _summarize_chunk(chunk, exclude_rules, context)
        if chunk_result is None:
            log("OpenRouter недоступен.")
            return LLM_UNAVAILABLE
        result.extend(chunk_result)
    return result


# --------------------------------------------------------------------------
# HTML-СТРАНИЦЫ С ПОЛНЫМ ТЕКСТОМ ПОСТОВ (чтение без VPN)
# --------------------------------------------------------------------------

PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#121212">
<title>{title}</title>
<style>
html {{ background: #121212; }}
body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; max-width: 720px;
       margin: 0 auto; padding: 16px 16px calc(96px + env(safe-area-inset-bottom));
       line-height: 1.6; color: #e4e4e4; background: #121212; }}
h1 {{ font-size: 1.25rem; color: #f2f2f2; }}
article {{ background: #1e1e1e; border: 1px solid #2c2c2c; border-radius: 10px;
           padding: 14px 16px; margin: 14px 0; }}
article:target {{ border-color: #6b9bf2; box-shadow: 0 0 0 2px #6b9bf255; }}
.meta {{ font-size: 0.82rem; color: #9a9a9a; margin-bottom: 6px; }}
.meta a {{ color: #6b9bf2; text-decoration: none; }}
p {{ margin: 0; white-space: pre-wrap; }}
.pics img {{ display: block; max-width: 100%; height: auto; border-radius: 8px;
             margin: 0 0 10px; background: #2a2a2a; }}
</style>
<script>
/* Переход по ссылке #pNNN: картинки выше нужного поста догружаются позже и
   сдвигают страницу — после каждой загрузки возвращаемся к посту, пока
   человек сам не начал листать. */
(function () {{
  var moved = false;
  ["touchstart", "wheel", "keydown", "mousedown"].forEach(function (e) {{
    window.addEventListener(e, function () {{ moved = true; }}, {{ passive: true }});
  }});
  function jump() {{
    if (moved || !location.hash) return;
    var el = document.getElementById(location.hash.slice(1));
    if (el) el.scrollIntoView();
  }}
  document.addEventListener("DOMContentLoaded", function () {{
    jump();
    var imgs = document.images;
    for (var i = 0; i < imgs.length; i++) {{
      imgs[i].addEventListener("load", jump);
      imgs[i].addEventListener("error", jump);
    }}
  }});
  window.addEventListener("load", jump);
}})();
</script>
</head>
<body>
<h1>{title}</h1>
{articles}
</body>
</html>
"""

ARTICLE_TEMPLATE = """<article id="p{msgid}">
<div class="meta">{time_str} · <a href="{tg_link}" rel="noopener">Открыть в Telegram</a></div>
{pics}<p>{text}</p>
</article>"""


def _img_size_attrs(path) -> str:
    """width/height картинки — браузер заранее оставляет под неё место,
    и страница не "прыгает", пока картинки догружаются."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        return f' width="{w}" height="{h}"'
    except Exception:
        return ""


def write_day_page(channel_name: str, channel_title: str, target_date: str, posts: list) -> None:
    day_dir = POSTS_DIR / channel_name
    day_dir.mkdir(parents=True, exist_ok=True)
    articles = []
    for p in posts:
        try:
            t = datetime.fromisoformat(p["ts"]).astimezone(MSK).strftime("%H:%M")
        except Exception:
            t = ""
        # Картинки: только те, что реально скачаны. Когда через несколько дней
        # файлы удалятся, onerror просто уберёт картинку со страницы — без
        # значка "битой" картинки.
        imgs = [rel for rel in (p.get("images") or []) if (POSTS_DIR / rel).exists()]
        pics = ""
        if imgs:
            pics = '<div class="pics">' + "".join(
                f'<img src="../{html.escape(rel, quote=True)}"{_img_size_attrs(POSTS_DIR / rel)} alt="" '
                f'onerror="this.remove()">' for rel in imgs
            ) + "</div>\n"
        articles.append(ARTICLE_TEMPLATE.format(
            msgid=p["msgid"] if p["msgid"] is not None else "x",
            time_str=t,
            pics=pics,
            tg_link=html.escape(p["link"], quote=True),
            text=html.escape(p["text"]),
        ))
    page = PAGE_TEMPLATE.format(
        title=f"{channel_title} — посты за {format_date_ru(target_date)}",
        articles="\n".join(articles),
    )
    (day_dir / f"{target_date}.html").write_text(page, encoding="utf-8")


_HEAD_RE = re.compile(r"<head>.*?</head>", re.DOTALL)


def restyle_existing_pages() -> None:
    """Переводит уже созданные страницы на текущий шаблон оформления
    (тёмная тема, отступ снизу). Текст постов не трогается — меняется
    только блок <head> со стилями."""
    if not POSTS_DIR.exists():
        return
    new_head = _HEAD_RE.search(PAGE_TEMPLATE.format(title="{{T}}", articles="")).group(0)
    updated = 0
    for f in POSTS_DIR.glob("*/*.html"):
        try:
            page = f.read_text(encoding="utf-8")
            if "scrollIntoView" in page:
                continue
            m = re.search(r"<title>(.*?)</title>", page, re.DOTALL)
            title = m.group(1) if m else ""
            head = new_head.replace("{{T}}", title).replace("{T}", title)
            new_page = _HEAD_RE.sub(lambda _: head, page, count=1)
            if new_page != page:
                f.write_text(new_page, encoding="utf-8")
                updated += 1
        except Exception as e:
            log(f"Не удалось обновить оформление {f}: {e}")
    if updated:
        log(f"Обновлено оформление старых страниц: {updated}.")


def prune_old_pages() -> None:
    if not POSTS_DIR.exists():
        return
    cutoff = datetime.now(MSK).date() - timedelta(days=KEEP_DAYS)
    removed = 0
    for f in POSTS_DIR.glob("*/*.html"):
        try:
            page_date = date.fromisoformat(f.stem)
        except ValueError:
            continue
        if page_date < cutoff:
            f.unlink(missing_ok=True)
            removed += 1
    if removed:
        log(f"Удалено старых страниц постов: {removed}.")


def page_url(channel_name: str, target_date: str, msgid) -> str:
    base = PUBLIC_BASE_URL.rstrip("/")
    anchor = f"#p{msgid}" if msgid is not None else ""
    return f"{base}/posts/{channel_name}/{target_date}.html{anchor}"


# --------------------------------------------------------------------------
# СБОРКА RSS
# --------------------------------------------------------------------------

def format_date_ru(iso_date_str: str) -> str:
    return date.fromisoformat(iso_date_str).strftime("%d.%m.%Y")


def load_digest_state() -> dict:
    if not DIGEST_STATE_PATH.exists():
        return {}
    state = json.loads(DIGEST_STATE_PATH.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or any(not isinstance(v, dict) for v in state.values()):
        raise ValueError("Некорректный digest_state.json")
    return state


def save_digest_state(state: dict) -> None:
    tmp = DIGEST_STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(DIGEST_STATE_PATH)


def published_summaries(item, channel_name, target_date, posts_raw):
    """Восстанавливаем пересказы старого дайджеста без запроса к LLM."""
    if item is None:
        return {}
    links = {
        (page_url(channel_name, target_date, p["msgid"]) if PUBLIC_BASE_URL else p["link"]): p["link"]
        for p in posts_raw
    }
    result = {}
    for part in re.split(r"(?:<br\s*/?>\s*){2,}", item["description"], flags=re.I):
        soup = BeautifulSoup(part, "html.parser")
        anchor = soup.find("a", href=True)
        if anchor is None:
            continue
        key = links.get(anchor["href"])
        if key is None:
            raise ValueError(f"Нет исходного поста для RSS-ссылки {anchor['href']}")
        anchor.decompose()
        summary = soup.get_text(" ", strip=True)
        if not summary or key in result:
            raise ValueError("Не удалось однозначно восстановить пересказ из RSS")
        result[key] = summary
    if not result:
        raise ValueError("Не удалось восстановить старый дайджест из RSS")
    return result


def load_existing_items(feed_path: Path, cutoff_date: date, default_link: str) -> list:
    items = []
    if not feed_path.exists():
        return items
    parsed = feedparser.parse(str(feed_path))
    for e in parsed.entries:
        guid = e.get("id") or e.get("guid") or e.get("link")
        pub_dt = None
        if getattr(e, "published_parsed", None):
            pub_dt = datetime(*e.published_parsed[:6], tzinfo=UTC)
        elif getattr(e, "updated_parsed", None):
            pub_dt = datetime(*e.updated_parsed[:6], tzinfo=UTC)
        if pub_dt is None or pub_dt.date() < cutoff_date:
            continue
        items.append({
            "guid": guid,
            "title": e.get("title", ""),
            "link": e.get("link", default_link),
            "description": e.get("description", e.get("summary", "")),
            "pub_dt": pub_dt,
        })
    return items


def rebuild_feed(existing_items: list, new_item: dict, channel_name: str, channel_title: str) -> FeedGenerator:
    fg = FeedGenerator()
    fg.title(f"{channel_title} — ежедневный дайджест")
    fg.link(href=f"https://t.me/{channel_name}", rel="alternate")
    fg.description(f"Автоматический ежедневный дайджест Telegram-канала {channel_title}")
    fg.language("ru")

    all_items = [it for it in existing_items if not new_item or it["guid"] != new_item["guid"]]
    if new_item:
        all_items.append(new_item)

    seen = set()
    unique = []
    for it in all_items:
        if it["guid"] in seen:
            continue
        seen.add(it["guid"])
        unique.append(it)
    unique.sort(key=lambda x: x["pub_dt"], reverse=True)

    for it in unique:
        fe = fg.add_entry()
        fe.id(it["guid"])
        fe.guid(it["guid"], permalink=False)
        fe.title(it["title"])
        fe.link(href=it["link"])
        fe.description(it["description"])
        fe.pubDate(it["pub_dt"])
    return fg


def write_feed_atomically(fg: FeedGenerator, feed_path: Path) -> None:
    tmp = feed_path.with_suffix(".tmp")
    fg.rss_file(str(tmp), pretty=True)
    try:
        ET.parse(tmp)
    except ET.ParseError as e:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{feed_path}: сгенерированный XML не прошёл проверку: {e}") from e
    tmp.replace(feed_path)


def try_build_digest(archive: dict) -> None:
    now_msk = datetime.now(MSK)
    cutoff_date = now_msk.date() - timedelta(days=KEEP_DAYS)

    state = load_digest_state()
    pruned = {k: v for k, v in state.items() if k[-10:] >= cutoff_date.isoformat()}
    if pruned != state:
        save_digest_state(pruned)
    state = pruned

    # От самого старого пропущенного дня к вчерашнему.
    for back in range(CATCHUP_DAYS, 0, -1):
        target_date = (now_msk.date() - timedelta(days=back)).isoformat()
        try:
            build_digest_for_date(archive, target_date, cutoff_date, state)
        except Exception as e:
            log(f"ОШИБКА при сборке дайджестов за {target_date}: {e}")

    try:
        restyle_existing_pages()
    except Exception as e:
        log(f"Не удалось обновить оформление страниц: {e}")
    try:
        prune_old_pages()
    except Exception as e:
        log(f"Не удалось удалить старые страницы: {e}")


def build_digest_for_date(archive: dict, target_date: str, cutoff_date, state: dict) -> None:
    for channel_name, cfg in CHANNELS.items():
        feed_path = Path(cfg["feed_file"])
        guid = f"digest-{channel_name}-{target_date}"

        posts_raw = [
            v for v in archive.values()
            if v.get("date") == target_date and v.get("channel") == channel_name
        ]

        posts_raw.sort(key=lambda p: (p["msgid"] if p["msgid"] is not None else 0, p["ts"]))
        existing = load_existing_items(feed_path, cutoff_date, f"https://t.me/{channel_name}")
        old_item = next((it for it in existing if it["guid"] == guid), None)

        # Кэш хранит и пересказы, и решения SKIP (None). При первом запуске
        # восстанавливаем уже опубликованные пересказы из RSS, не тратя токены.
        saved = state.get(guid, {})
        try:
            published = published_summaries(old_item, channel_name, target_date, posts_raw)
        except ValueError as e:
            log(f"[{channel_name}] {target_date}: {e}; старый RSS оставлен без изменений.")
            continue
        processed = dict(saved)
        processed.update(published)
        by_link = {p["link"]: p for p in posts_raw}
        if not posts_raw:
            continue

        # Сначала учитываем уже принятые новости, чтобы поздний пост
        # не вытеснил ранее опубликованный якорь при проверке дублей.
        seen_fp, kept_words = set(), []
        for key, summary in processed.items():
            if summary and key in by_link:
                text = prepare_text(by_link[key]["text"]) or by_link[key]["text"]
                seen_fp.add(text_fingerprint(text))
                kept_words.append(word_set(text))

        pending = []
        for p in posts_raw:
            key = p["link"]
            if key in processed:
                continue
            text = prepare_text(p.get("text", ""))
            if text is None or keyword_excluded(text, "", cfg):
                processed[key] = None
                log(f"[{channel_name}] {p['msgid']}: SKIP (текст/ключевые слова)")
                continue
            fp = text_fingerprint(text)
            if fp in seen_fp or is_near_duplicate(text, kept_words):
                processed[key] = None
                log(f"[{channel_name}] {p['msgid']}: SKIP (дубль)")
                continue
            seen_fp.add(fp)
            kept_words.append(word_set(text))
            pending.append(dict(p, text=text))

        if pending:
            log(f"[{channel_name}] {target_date}: новых для обработки {len(pending)}.")
            context = [processed[p["link"]] for p in posts_raw if processed.get(p["link"])]
            summaries = summarize_batch(pending, cfg.get("exclude_rules", ""), context)
            if summaries == LLM_UNAVAILABLE:
                age = (datetime.now(MSK).date() - date.fromisoformat(target_date)).days
                if old_item is not None or (OPENROUTER_API_KEY and age <= LLM_WAIT_DAYS):
                    log(f"[{channel_name}] {target_date}: новые посты отложены до следующего запуска.")
                    continue
                summaries = None
            if summaries is None:
                # Не добавляем старые исключённые новости без тематической
                # фильтрации при миграции уже опубликованного дайджеста.
                if old_item is not None:
                    log(f"[{channel_name}] {target_date}: ожидаем LLM для дополнения RSS.")
                    continue
                summaries = [algorithmic_summary(p["text"]) for p in pending]
            for p, summary in zip(pending, summaries):
                processed[p["link"]] = ensure_emoji(summary) if summary else None
                if not summary:
                    log(f"[{channel_name}] {p['msgid']}: SKIP (LLM)")

        # Не перезаписываем RSS, если опубликованный набор не изменился.
        # Даже если всё исключено, сохраняем решения, чтобы не вызывать LLM снова.
        accepted = {p["link"]: processed[p["link"]] for p in posts_raw if processed.get(p["link"])}
        if not accepted or accepted == published:
            if guid not in state or processed != saved:
                save_digest_state({**state, guid: processed})
                state[guid] = processed
            continue

        posts = [dict(p, text=prepare_text(p["text"]) or p["text"])
                 for p in posts_raw if p["link"] in accepted]
        summaries = [accepted[p["link"]] for p in posts]
        log(f"[{channel_name}] В дайджест попадает: {len(posts)} посто(в).")

        # Не публикуем ссылки, если HTML не удалось записать.
        try:
            write_day_page(channel_name, cfg["title"], target_date, posts)
        except Exception as e:
            log(f"[{channel_name}] Не удалось записать страницу постов: {e}")
            continue

        parts = []
        for p, s in zip(posts, summaries):
            url = page_url(channel_name, target_date, p["msgid"]) if PUBLIC_BASE_URL else p["link"]
            parts.append(f'{html.escape(s)} <a href="{html.escape(url, quote=True)}">Ссылка</a>')
        description = "<br/><br/>".join(parts) + "<p>&nbsp;</p><p>&nbsp;</p><p>&nbsp;</p>"

        new_item = {
            "guid": guid,
            "title": f"{cfg['title']} — новости за {format_date_ru(target_date)}",
            "link": f"https://t.me/{channel_name}",
            "description": description,
            "pub_dt": datetime.combine(date.fromisoformat(target_date), dt_time(23, 59, 0), tzinfo=MSK),
        }

        try:
            fg = rebuild_feed(existing, new_item, channel_name, cfg["title"])
            write_feed_atomically(fg, feed_path)
            log(f"[{channel_name}] {feed_path} обновлён.")
        except Exception as e:
            log(f"[{channel_name}] ОШИБКА записи {feed_path}: {e}. Файл не изменён.")
            continue
        save_digest_state({**state, guid: processed})
        state[guid] = processed




# --------------------------------------------------------------------------
# ТОЧКА ВХОДА
# --------------------------------------------------------------------------

def main() -> int:
    log("Сбор постов…")
    archive = collect_posts()
    try_build_digest(archive)
    log("Готово.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
