"""Мультитенантный мост MAX <-> Telegram.

Один общий Telegram-бот; любой пользователь может добавить свои MAX-аккаунты
прямо через бота (вход по SMS/2FA вводится в чат). У каждого MAX-аккаунта —
своя группа-форум: каждый чат MAX становится отдельной темой.

Команды бота (в личке):
  /add       — добавить MAX-аккаунт (спросит телефон, код из SMS, 2FA)
  /accounts  — список твоих аккаунтов
  /remove N  — удалить аккаунт N
В группе аккаунта:
  /bind [N]  — привязать эту группу к аккаунту
  /mute /unmute /muted — управление уведомлениями темы
"""

from __future__ import annotations

import asyncio
import glob
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    MessageReactionUpdated,
    ReactionTypeEmoji,
)
from aiogram.types import Message as TgMessage
from pymax import (
    ApiError,
    Client,
    ExtraConfig,
    File,
    Message,
    MessageDeleteEvent,
    Photo,
    Video,
)
from pymax.protocol import Opcode
from pymax.types import User as MaxUser
from pymax.types.domain import (
    AudioAttachment,
    CallAttachment,
    ContactAttachment,
    ControlAttachment,
    FileAttachment,
    InlineKeyboardAttachment,
    PhotoAttachment,
    ShareAttachment,
    StickerAttachment,
    VideoAttachment,
)
from pymax.types.domain.enums import ChatType

from backup import (
    build_backup,
    decrypt_file,
    restore_backup,
    secure_file,
)
from config import Config
from downloads import DOWNLOAD_LIMIT, DownloadCache, DownloadLink
from registry import Registry
from storage import Storage
from utils import (
    CONTROL_EVENT_TEXTS,
    MAX_LINK_RE,
    MEMORY_FILE_LIMIT,
    PHONE_RE,
    TG_CAPTION_LIMIT,
    describe_control_event,
    fill_missing_sticker_time,
    human_size,
    is_bot_contact,
    login_failure_reason,
    looks_like_phone,
    mask_phone,
    parse_general_query,
    parse_max_keyboard,
    parse_proxy_link,
    tg_proxy_web_link,
    topic_link,
    unescape_command,
    username_from_link,
)

_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
_LOG_FMT = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

# Логгер моста делаем НЕЗАВИСИМЫМ от root: PyMax при создании каждого Client
# вызывает свой configure_logging и переопределяет root-настройки, заглушая
# наши логи. Свой хендлер + propagate=False это исключает.
logger = logging.getLogger("bridge")
logger.setLevel(getattr(logging, _LOG_LEVEL, logging.INFO))
logger.propagate = False
_bridge_stream = logging.StreamHandler()
_bridge_stream.setFormatter(_LOG_FMT)
logger.addHandler(_bridge_stream)


def _quiet_libs() -> None:
    """Приглушает болтливые библиотеки. PyMax сбрасывает уровни при создании
    Client, поэтому вызывается повторно после старта каждого аккаунта."""
    if _LOG_LEVEL != "DEBUG":
        logging.getLogger("aiogram").setLevel(logging.WARNING)
        logging.getLogger("pymax").setLevel(logging.WARNING)


_quiet_libs()


class _BenignPymaxNoise(logging.Filter):
    """Глушит ожидаемые ошибки MAX (нет доступа к пересланным файлам/видео).

    Мост их уже обрабатывает (показывает пометку), а в логах они только шумят.
    На уровне DEBUG ничего не фильтруем.
    """

    MARKERS = ("error.user.file.access", "video.not.found")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(m in msg for m in self.MARKERS)


if _LOG_LEVEL != "DEBUG":
    logging.getLogger("pymax.app").addFilter(_BenignPymaxNoise())

_log_file_env = os.getenv("LOG_FILE", "").strip()
if _log_file_env.lower() in ("off", "none"):
    _LOG_FILE = ""
elif _log_file_env:
    _LOG_FILE = _log_file_env
else:
    _LOG_FILE = os.path.join(os.getenv("WORK_DIR", "./data"), "bridge.log")
if _LOG_FILE:
    from logging.handlers import RotatingFileHandler

    try:
        os.makedirs(os.path.dirname(_LOG_FILE) or ".", exist_ok=True)
        _max_bytes = int(float(os.getenv("LOG_MAX_MB", "5")) * 1024 * 1024)
        _fh = RotatingFileHandler(
            _LOG_FILE, maxBytes=_max_bytes,
            backupCount=int(os.getenv("LOG_BACKUPS", "3")), encoding="utf-8",
        )
        _fh.setFormatter(_LOG_FMT)
        logging.getLogger().addHandler(_fh)   # root: aiogram/pymax
        logger.addHandler(_fh)                # bridge (т.к. propagate=False)
    except Exception:
        logger.warning("Не удалось настроить файловый лог %s", _LOG_FILE)

# Опкоды внутреннего протокола MAX, которые PyMax не оборачивает.
_OP_CONTACT_SEARCH = 37
_OP_MSG_SEND_CALLBACK = 118


AUTH_TIMEOUT = 300  # сек на ввод кода/пароля
WATCHDOG_INTERVAL = 30  # как часто проверяем связь аккаунтов с MAX
OFFLINE_ALERT_SEC = 300  # через сколько молчания предупредить владельца
OFFLINE_RESTART_SEC = 180  # через сколько молчания перезапускать аккаунт
CLIENT_STOP_TIMEOUT = 10  # сколько ждём закрытия сессии MAX при остановке
LOCAL_API_TIMEOUT = 600  # сек на запрос к своему Bot API: большие файлы идут долго
# Паузы между попытками поднять упавший аккаунт (последняя повторяется).
REVIVE_DELAYS = (15, 30, 60, 300, 900)
REVIVE_ATTEMPTS = 6  # после стольких неудач зовём владельца на /relogin


def _input_file(data: bytes | str, filename: str):
    """Вложение для Telegram: путь к временному файлу или байты в памяти."""
    if isinstance(data, str):
        return FSInputFile(data, filename=filename)
    return BufferedInputFile(data, filename=filename)


def _remove_quietly(path: str) -> None:
    """Удаляет временный файл; отсутствие файла — не ошибка."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.debug("Не удалить временный файл %s", path, exc_info=True)


async def _retry_after_middleware(make_request, bot, method):
    """Session-middleware: при flood-control (429) ждём и переотправляем."""
    for _ in range(5):
        try:
            return await make_request(bot, method)
        except TelegramRetryAfter as e:
            wait = e.retry_after + 1
            logger.warning(
                "Telegram flood-control (%s): пауза %s сек",
                type(method).__name__, wait,
            )
            await asyncio.sleep(wait)
    return await make_request(bot, method)


@dataclass
class Conv:
    """Состояние диалога с пользователем (онбординг аккаунта)."""

    step: str  # 'phone' | 'login' | 'code' | 'password'
    account_id: int | None = None
    future: asyncio.Future | None = None


class TelegramAuth:
    """Провайдер кода SMS и 2FA-пароля MAX — спрашивает у пользователя в Telegram."""

    def __init__(self, manager: Manager, tg_id: int) -> None:
        self._m = manager
        self._tg = tg_id

    async def get_code(self, phone: str) -> str:
        return await self._m.await_input(
            self._tg, "code",
            f"📩 Введи код из SMS, отправленной на {phone}:",
        )

    async def get_password(self, hint: str | None = None) -> str:
        prompt = "🔐 Введи пароль приложения (2FA)"
        if hint:
            prompt += f" (подсказка: {hint})"
        return await self._m.await_input(self._tg, "password", prompt + ":")


class BridgeMaxClient(Client):
    """Исправляет неполные вложения до проверки ответа на вход в PyMax."""

    def _build_app(self):
        app = super()._build_app()
        invoke = app.invoke

        async def invoke_with_sticker_time(opcode, *args, **kwargs):
            response = await invoke(opcode, *args, **kwargs)
            if opcode == Opcode.LOGIN:
                fill_missing_sticker_time(response.payload)
            return response

        app.invoke = invoke_with_sticker_time
        return app


class Account:
    """Один MAX-аккаунт: свой userbot, своя база, своя группа-форум."""

    def __init__(
        self,
        bot: Bot,
        http: aiohttp.ClientSession,
        *,
        account_id: int,
        owner_tg_id: int,
        name: str,
        group_id: int | None,
        client: Client,
        storage: Storage,
        manager: Manager,
        forward_groups: bool = True,
    ) -> None:
        self.bot = bot
        self.http = http
        self.account_id = account_id
        self.owner_tg_id = owner_tg_id
        self.name = name
        self.group_id = group_id  # привязывается через /bind, может быть None
        self.client = client
        self.storage = storage
        self.manager = manager
        self.forward_groups = forward_groups
        self._chat_cache: dict[int, object] = {}
        self._name_refresh_after: dict[int, float] = {}
        self._topic_lock = asyncio.Lock()
        self._warned_no_group = False
        self._diag_empty: set[int] = set()
        self._sent_since_trim = 0
        self._reaction_diag_done = False
        self._seen_opcodes: set[int] = set()
        self._last_chat_reaction: tuple | None = None
        self._diag_attaches: set[str] = set()
        self._diag_controls: set[str] = set()
        self._diag_kb = False
        # Наблюдение за связью с MAX (см. Manager._check_connections).
        self.offline_since: float | None = None
        self.offline_notified = False
        self.restart_tried = False
        self.reconnects = 0
        # Клавиатуры, висящие на сообщениях TG: (chat_id, msg_id) -> markup.
        # Нужны, чтобы правка сообщения не сбрасывала кнопки.
        self._kb_cache: dict[tuple[int, int], InlineKeyboardMarkup] = {}
        # Темы, созданные только что: Telegram авто-закрепляет первое
        # сообщение — снимем его после отправки.
        self._fresh_topics: set[int] = set()
        self._register_max_handler()

    # ── имена ─────────────────────────────────────────────────────────────

    def _my_id(self) -> int | None:
        return self.client.me.contact.id if self.client.me else None

    def _max_online(self) -> bool:
        app = getattr(self.client, "_app", None)
        return bool(getattr(app, "started", False))

    @staticmethod
    def _name_of(user) -> str | None:
        fallback = None
        for name in user.names if user else ():
            first = (name.first_name or "").strip()
            last = (name.last_name or "").strip()
            display = (name.name or "").strip()
            if first and last:
                return f"{first} {last}"
            if display != first and len(display.split()) > 1:
                return display
            fallback = fallback or display or first or last
        return fallback

    @classmethod
    def _label_for(cls, user, user_id: int) -> str:
        if user is not None:
            name = cls._name_of(user)
            if name:
                return name
            link = (user.link or "").strip()
            if link:
                return link if ("/" in link or "://" in link) else f"@{link}"
            if user.phone:
                return f"+{user.phone}"
        return f"ID {user_id}"

    async def _user_name(self, user_id: int, *, refresh_short: bool = False) -> str:
        user = self.client.get_cached_user(user_id)
        if user is None:
            try:
                user = await self.client.get_user(user_id)
            except Exception:
                logger.debug("get_user(%s) не удался", user_id, exc_info=True)
                user = None
        elif refresh_short and len((self._name_of(user) or "").split()) < 2:
            now = time.monotonic()
            if now >= self._name_refresh_after.get(user_id, 0):
                self._name_refresh_after[user_id] = now + 3600
                try:
                    users = await self.client.fetch_users([user_id])
                    user = next((profile for profile in users if profile.id == user_id), user)
                except Exception:
                    logger.debug("Не удалось обновить имя MAX", exc_info=True)
        return self._label_for(user, user_id)

    async def _get_chat(self, chat_id: int):
        for c in self.client.chats or []:
            if c.id == chat_id:
                return c
        if chat_id in self._chat_cache:
            return self._chat_cache[chat_id]
        try:
            chat = await self.client.get_chat(chat_id)
        except Exception:
            logger.debug("get_chat(%s) не удался", chat_id, exc_info=True)
            chat = None
        self._chat_cache[chat_id] = chat
        return chat

    @staticmethod
    def _is_fallback_name(name: str) -> bool:
        return name.startswith("ID ") or name.startswith("чат ")

    async def _chat_title_by_id(self, chat_id: int) -> str:
        chat = await self._get_chat(chat_id)
        if chat is None:
            return f"чат {chat_id}"
        if chat.title and chat.type != ChatType.DIALOG:
            return chat.title
        for uid in chat.participants or {}:
            if uid != self._my_id():
                name = await self._user_name(uid, refresh_short=chat.type == ChatType.DIALOG)
                if not self._is_fallback_name(name):
                    if not chat.title or name.casefold().startswith(chat.title.casefold() + " "):
                        return name
                    return chat.title
                break
        if chat.title:
            return chat.title
        if getattr(chat, "has_bots", False):
            return f"🤖 бот {chat_id}"
        return f"чат {chat_id}"

    # ── темы ──────────────────────────────────────────────────────────────

    async def _ensure_thread(self, max_chat_id: int, chat) -> int | None:
        existing = await self.storage.get_topic(max_chat_id)
        if existing is not None:
            return existing
        async with self._topic_lock:
            existing = await self.storage.get_topic(max_chat_id)
            if existing is not None:
                return existing
            name = (await self._chat_title_by_id(max_chat_id))[:128]
            try:
                topic = await self.bot.create_forum_topic(self.group_id, name)
            except Exception:
                logger.exception(
                    "[%s] Не удалось создать тему для чата MAX %s "
                    "(бот админ группы с правом «Управление темами»?)",
                    self.name, max_chat_id,
                )
                return None
            await self.storage.set_topic(
                max_chat_id, topic.message_thread_id, name
            )
            self._fresh_topics.add(max_chat_id)
            logger.info(
                "[%s] Создана тема '%s' (thread=%s) для чата MAX %s",
                self.name, name, topic.message_thread_id, max_chat_id,
            )
            return topic.message_thread_id

    async def _maybe_rename_topic(self, max_chat_id: int, thread: int, chat) -> None:
        current = (await self.storage.get_topic_title(max_chat_id) or "").strip()
        short_dialog_name = (
            getattr(chat, "type", None) == ChatType.DIALOG and len(current.split()) == 1
        )
        if current and not self._is_fallback_name(current) and not short_dialog_name:
            return
        desired = (await self._chat_title_by_id(max_chat_id))[:128]
        if desired == current or self._is_fallback_name(desired):
            return
        if short_dialog_name and not desired.casefold().startswith(current.casefold() + " "):
            return
        try:
            await self.bot.edit_forum_topic(self.group_id, thread, name=desired)
            await self.storage.set_topic_title(max_chat_id, desired)
            logger.info(
                "[%s] Тема переименована %r -> %r", self.name, current, desired
            )
        except Exception:
            logger.debug("Не удалось переименовать тему", exc_info=True)

    # ── MAX -> Telegram ───────────────────────────────────────────────────

    def _register_max_handler(self) -> None:
        @self.client.on_message()
        async def on_max_message(message: Message, client: Client) -> None:
            try:
                await self._forward_to_telegram(message)
            except Exception:
                logger.exception("[%s] Ошибка пересылки MAX->TG", self.name)

        # Необязательные обработчики — есть не во всех версиях PyMax.
        # Регистрируем, только если метод доступен (иначе просто пропускаем).
        async def on_max_edit(message: Message, client: Client) -> None:
            try:
                await self._mirror_edit(message)
            except Exception:
                logger.exception("[%s] Ошибка зеркалирования правки", self.name)

        async def on_max_delete(
            event: MessageDeleteEvent, client: Client
        ) -> None:
            try:
                await self._mirror_delete(event)
            except Exception:
                logger.exception("[%s] Ошибка зеркалирования удаления", self.name)

        async def on_max_reaction(event, client: Client) -> None:
            try:
                await self._apply_reaction(
                    getattr(event, "message_id", None),
                    getattr(event, "counters", None),
                    getattr(event, "total_count", 0),
                )
            except Exception:
                logger.debug("[%s] Ошибка зеркалирования реакции",
                             self.name, exc_info=True)

        async def on_max_raw(frame, client: Client) -> None:
            try:
                op = getattr(frame, "opcode", None)
                payload = getattr(frame, "payload", None) or {}
                if op not in self._seen_opcodes:
                    self._seen_opcodes.add(op)
                    logger.debug(
                        "[%s] raw opcode=%s payload=%r",
                        self.name, op, str(payload)[:600],
                    )
                if op in (155, 156):
                    await self._handle_raw_reaction(payload)
                elif op == 135:
                    await self._handle_chat_reaction(payload)
            except Exception:
                logger.debug("[%s] raw-обработка не удалась",
                             self.name, exc_info=True)

        self._register_optional("on_message_edit", on_max_edit)
        self._register_optional("on_message_delete", on_max_delete)
        self._register_optional("on_reaction_update", on_max_reaction)
        # on_raw — диагностика опкодов и фолбэк-обработка реакций (опкод 155).
        self._register_optional("on_raw", on_max_raw)

    def _register_optional(self, hook: str, handler) -> None:
        """Регистрирует обработчик, если такой хук есть в этой версии PyMax."""
        factory = getattr(self.client, hook, None)
        if not callable(factory):
            logger.info("[%s] хук %s недоступен в этой версии PyMax",
                        self.name, hook)
            return
        try:
            factory()(handler)
            logger.info("[%s] хук %s подключён", self.name, hook)
        except Exception:
            logger.info("[%s] не удалось подключить %s",
                        self.name, hook, exc_info=True)

    async def _mirror_edit(self, message: Message) -> None:
        """Применяет правку сообщения MAX к его копии в Telegram."""
        if self.group_id is None or message.chat_id is None:
            return
        rows = await self.storage.get_msg_map(message.id)
        if not rows:
            return
        # Заново собираем заголовок + новый текст (медиа не трогаем).
        chat = await self._get_chat(message.chat_id)
        is_group = chat is not None and chat.type != ChatType.DIALOG
        parts: list[str] = []
        if is_group:
            sender = (
                await self._user_name(message.sender)
                if message.sender else "?"
            )
            parts.append(f"👤 {sender}")
        if message.text:
            parts.append(message.text)
        new_body = "\n".join(parts)

        # Telegram сбрасывает клавиатуру, если её не передать при правке.
        # Боты MAX часто дописывают сообщение, поэтому кнопки надо вернуть:
        # берём новые из правки, иначе — те, что уже висят на сообщении.
        new_kb = self._kb_from_max(message)

        for tg_chat, tg_msg, role in rows:
            kb = new_kb or self._kb_cache.get((tg_chat, tg_msg))
            if role == "text":
                try:
                    await self.bot.edit_message_text(
                        new_body or "📭 (пусто)",
                        chat_id=tg_chat, message_id=tg_msg,
                        reply_markup=kb,
                    )
                    self._remember_kb(tg_chat, tg_msg, kb)
                except Exception:
                    logger.debug("edit_text не удался", exc_info=True)
                return
            if role == "caption":
                try:
                    await self.bot.edit_message_caption(
                        chat_id=tg_chat, message_id=tg_msg,
                        caption=new_body or None,
                        reply_markup=kb,
                    )
                    self._remember_kb(tg_chat, tg_msg, kb)
                except Exception:
                    logger.debug("edit_caption не удался", exc_info=True)
                return
        # Носителя текста нет (например, альбом без подписи) — правку не
        # применить, тихо пропускаем.

    async def _mirror_delete(self, event: MessageDeleteEvent) -> None:
        """Удаляет в Telegram копии удалённых в MAX сообщений."""
        if self.group_id is None:
            return
        for max_msg_id in event.message_ids or []:
            rows = await self.storage.get_msg_map(max_msg_id)
            if not rows:
                continue
            for tg_chat, tg_msg, _role in rows:
                try:
                    await self.bot.delete_message(tg_chat, tg_msg)
                except Exception:
                    logger.debug("delete_message не удался", exc_info=True)
            await self.storage.forget_msg(max_msg_id)

    @staticmethod
    def _counter_field(c, key):
        return c.get(key) if isinstance(c, dict) else getattr(c, key, None)

    async def _apply_reaction(self, message_id, counters, total_count) -> None:
        """Отражает реакции MAX на копии сообщения в Telegram.

        - Входящее (сообщение бота): реакции нельзя поставить видимо, поэтому
          дописываем их строкой к тексту/подписи.
        - Своё (сообщение пользователя, роль 'user'): бот ставит видимую
          реакцию через set_message_reaction.
        """
        if self.group_id is None or message_id is None:
            return
        try:
            max_msg_id = int(message_id)
        except (TypeError, ValueError):
            return
        target = await self.storage.get_reaction_target(max_msg_id)
        if target is None:
            logger.debug(
                "[%s] реакция msg=%s — нет несущей копии (старое/медиа-сообщение)",
                self.name, max_msg_id,
            )
            return
        tg_chat, tg_msg, role, _body = target

        # Доминирующая реакция (с наибольшим счётчиком).
        dominant = ""
        best = -1
        for c in counters or []:
            emoji = (self._counter_field(c, "reaction") or "").strip()
            cnt = self._counter_field(c, "count") or 0
            if emoji and cnt > best:
                best, dominant = cnt, emoji
        reactions = [ReactionTypeEmoji(emoji=dominant)] if dominant else []
        logger.debug(
            "[%s] реакция msg=%s role=%s emoji=%r",
            self.name, max_msg_id, role, dominant,
        )
        try:
            await self.bot.set_message_reaction(tg_chat, tg_msg, reactions)
        except Exception as e:
            if not reactions and "EMPTY" in str(e).upper():
                logger.debug("нечего снимать")
            else:
                logger.info("[%s] реакцию не поставить: %s", self.name, e)

    async def _handle_raw_reaction(self, payload: dict) -> None:
        """Разбирает фрейм реакции (опкод 156): messageId + reactionInfo.

        Приходит тому, кто ПОСТАВИЛ реакцию.
        """
        if not isinstance(payload, dict):
            return
        message_id = payload.get("messageId")
        ri = payload.get("reactionInfo")
        if not isinstance(ri, dict):
            ri = {}
        counters = ri.get("counters") or []
        total = ri.get("totalCount") or 0
        await self._apply_reaction(message_id, counters, total)

    async def _handle_chat_reaction(self, payload: dict) -> None:
        """Обновление чата (опкод 135) приходит тому, чьё сообщение отреагировали.

        Несёт lastReactedMessageId + lastReaction (последняя реакция в чате).
        """
        chat = payload.get("chat") if isinstance(payload, dict) else None
        if not isinstance(chat, dict):
            return
        mid = chat.get("lastReactedMessageId")
        reaction = (chat.get("lastReaction") or "").strip()
        if mid is None:
            # Поля очищены — реакцию сняли. Снимаем с предыдущего сообщения.
            if self._last_chat_reaction is not None:
                prev_mid, _ = self._last_chat_reaction
                self._last_chat_reaction = None
                await self._apply_reaction(prev_mid, [], 0)
            return
        # Опкод 135 приходит и не на реакции — дедуп по (msg, эмодзи).
        key = (mid, reaction)
        if key == self._last_chat_reaction:
            return
        self._last_chat_reaction = key
        counters = [{"reaction": reaction, "count": 1}] if reaction else []
        await self._apply_reaction(mid, counters, 1 if reaction else 0)

    async def _forward_to_telegram(self, message: Message) -> None:
        if message.sender is not None and message.sender == self._my_id():
            return
        if message.chat_id is None:
            return
        if self.group_id is None:
            if not self._warned_no_group:
                self._warned_no_group = True
                try:
                    await self.bot.send_message(
                        self.owner_tg_id,
                        f"📨 В аккаунт «{self.name}» приходят сообщения, но "
                        "группа ещё не привязана. Создай группу-форум, добавь "
                        "меня админом и напиши там /bind.",
                    )
                except Exception:
                    pass
            return

        # Реакции в этой версии MAX приходят как «пустое» сообщение с
        # обновлённым reaction_info. Не постим пустышку — зеркалим реакцию.
        extra = getattr(message, "model_extra", None) or {}
        has_content = (
            bool(message.text) or bool(message.attaches)
            or bool(getattr(message, "link", None)) or isinstance(extra.get("link"), dict)
        )
        ri = getattr(message, "reaction_info", None)
        if ri is not None and not has_content:
            counters = getattr(ri, "counters", None) or []
            total = getattr(ri, "total_count", 0) or 0
            logger.info(
                "[%s] reaction-update msg=%s total=%s counters=%s",
                self.name, message.id, total,
                [(self._counter_field(c, "reaction"),
                  self._counter_field(c, "count")) for c in counters],
            )
            await self._apply_reaction(message.id, counters, total)
            return

        # Одно и то же сообщение может прийти дважды: MAX повторяет событие
        # или рядом живёт второй клиент этого аккаунта. Уже пересланное
        # узнаём по карте сообщений и второй раз не постим.
        if message.id is not None and await self.storage.get_msg_map(message.id):
            logger.info("[%s] сообщение %s уже переслано — пропускаю",
                        self.name, message.id)
            return

        dest = self.group_id
        chat = await self._get_chat(message.chat_id)
        is_group = chat is not None and chat.type != ChatType.DIALOG
        if is_group and not self.forward_groups:
            return

        thread = await self._ensure_thread(message.chat_id, chat)
        if thread is None:
            return
        await self._maybe_rename_topic(message.chat_id, thread, chat)

        try:
            await self._deliver(message, chat, is_group, dest, thread)
        except TelegramBadRequest as e:
            if "thread not found" not in str(e).lower():
                raise
            # Тему удалили в Telegram — пересоздаём и повторяем один раз.
            logger.info(
                "[%s] Тема чата %s пропала — пересоздаю",
                self.name, message.chat_id,
            )
            await self.storage.clear_topic(message.chat_id)
            thread = await self._ensure_thread(message.chat_id, chat)
            if thread is None:
                return
            await self._deliver(message, chat, is_group, dest, thread)

    async def _deliver(
        self, message: Message, chat, is_group: bool, dest: int, thread: int
    ) -> None:
        silent = await self.storage.is_muted(message.chat_id)

        parts: list[str] = []
        if is_group:
            sender = (
                await self._user_name(message.sender)
                if message.sender else "?"
            )
            parts.append(f"👤 {sender}")
        if message.text:
            parts.append(message.text)

        await self.bot.send_chat_action(dest, "typing", message_thread_id=thread)

        # Крупные вложения лежат во временных файлах — удаляем их, что бы
        # ни случилось с отправкой.
        media: list[tuple[str, str, bytes | str | DownloadLink]] = []
        published: set[DownloadLink] = set()
        try:
            media, notes, specials = await self._collect_incoming_media(message)
            if not message.text or not media:
                parts.extend(notes)

            # Пересланное сообщение или ответ могут содержать свои вложения.
            fwd_media, fwd_parts = await self._collect_forward(message)
            if fwd_media or fwd_parts:
                parts.extend(fwd_parts)
                media = fwd_media + media

            body = "\n".join(parts)
            # records: (tg_message_id, role) — role ∈ {text, caption, media}.
            # Для правок редактируем носитель текста (text/caption), для удалений —
            # удаляем все.
            records: list[tuple[int, str]] = []

            caption: str | None = body or None
            caption_used = False
            if body and len(body) > TG_CAPTION_LIMIT:
                sent = await self.bot.send_message(
                    dest, body, message_thread_id=thread,
                    disable_notification=silent,
                )
                records.append((sent.message_id, "text"))
                caption = None
                caption_used = True

            album = []
            others = []
            links = []
            for item in media:
                if isinstance(item[2], DownloadLink):
                    links.append((item[1], item[2]))
                elif item[0] in ("photo", "video"):
                    album.append(item)
                else:
                    others.append(item)

            if album:
                cap = None if caption_used else caption
                role = "caption" if cap else "media"
                if len(album) == 1:
                    kind, filename, data = album[0]
                    file = _input_file(data, filename)
                    if kind == "photo":
                        sent = await self.bot.send_photo(
                            dest, file, caption=cap, message_thread_id=thread,
                            disable_notification=silent,
                        )
                    else:
                        sent = await self.bot.send_video(
                            dest, file, caption=cap, message_thread_id=thread,
                            disable_notification=silent,
                        )
                    records.append((sent.message_id, role))
                else:
                    group: list[InputMediaPhoto | InputMediaVideo] = []
                    for index, (kind, filename, data) in enumerate(album):
                        file = _input_file(data, filename)
                        item_cap = cap if index == 0 else None
                        if kind == "photo":
                            group.append(InputMediaPhoto(media=file, caption=item_cap))
                        else:
                            group.append(InputMediaVideo(media=file, caption=item_cap))
                    msgs = await self.bot.send_media_group(
                        dest, group, message_thread_id=thread,
                        disable_notification=silent,
                    )
                    for i, m in enumerate(msgs):
                        records.append((m.message_id, role if i == 0 else "media"))
                caption_used = True

            for kind, filename, data in others:
                file = _input_file(data, filename)
                cap = None if caption_used else caption
                if kind == "sticker":
                    if cap:
                        pre = await self.bot.send_message(
                            dest, cap, message_thread_id=thread,
                            disable_notification=silent,
                        )
                        records.append((pre.message_id, "text"))
                    try:
                        sent = await self.bot.send_sticker(
                            dest, file, message_thread_id=thread,
                            disable_notification=silent,
                        )
                    except Exception:
                        sent = await self.bot.send_document(
                            dest, file, message_thread_id=thread,
                            disable_notification=silent,
                        )
                    records.append((sent.message_id, "media"))
                elif kind == "audio":
                    sent = await self.bot.send_audio(
                        dest, file, caption=cap, message_thread_id=thread,
                        disable_notification=silent,
                    )
                    records.append((sent.message_id, "caption" if cap else "media"))
                else:
                    sent = await self.bot.send_document(
                        dest, file, caption=cap, message_thread_id=thread,
                        disable_notification=silent,
                    )
                    records.append((sent.message_id, "caption" if cap else "media"))
                caption_used = True

            # Спец-вложения (контакт/гео/опрос) — отдельными методами Telegram.
            for kind, data in specials:
                try:
                    if kind == "contact":
                        sent = await self.bot.send_contact(
                            dest, phone_number=data["phone"],
                            first_name=data["first"],
                            last_name=data.get("last") or None,
                            message_thread_id=thread, disable_notification=silent,
                        )
                    elif kind == "location":
                        sent = await self.bot.send_location(
                            dest, latitude=data["lat"], longitude=data["lon"],
                            message_thread_id=thread, disable_notification=silent,
                        )
                    elif kind == "poll":
                        opts = data["options"]
                        try:
                            from aiogram.types import InputPollOption
                            opts = [InputPollOption(text=o) for o in opts]
                        except Exception:
                            pass
                        sent = await self.bot.send_poll(
                            dest, question=data["question"],
                            options=opts, is_anonymous=True,
                            message_thread_id=thread, disable_notification=silent,
                        )
                    else:
                        continue
                    records.append((sent.message_id, "media"))
                except Exception:
                    logger.info("[%s] спец-вложение %s не отправить",
                                self.name, kind, exc_info=True)

            if (not records and not links) or (links and body and not caption_used):
                if not links and message.chat_id not in self._diag_empty:
                    self._diag_empty.add(message.chat_id)
                    try:
                        extra = getattr(message, "model_extra", None) or {}
                        # Раз на чат: редкое событие, а разбираться без него нечем.
                        logger.info(
                            "[%s] DIAG пустое сообщение chat=%s type=%s "
                            "extra_keys=%s reaction_info=%r link=%r",
                            self.name, message.chat_id, message.type,
                            list(extra.keys()),
                            getattr(message, "reaction_info", None),
                            str(extra.get("link"))[:800],
                        )
                    except Exception:
                        logger.debug("diag dump failed", exc_info=True)
                sent = await self.bot.send_message(
                    dest, body or "📭 (пустое сообщение)",
                    message_thread_id=thread, disable_notification=silent,
                )
                records.append((sent.message_id, "text"))

            for filename, link in links:
                sent = await self.bot.send_message(
                    dest, f"📎 {filename[:180]}\nСкачать (ссылка действует 24 часа)\n{link.url}",
                    message_thread_id=thread, disable_notification=silent,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                published.add(link)
                records.append((sent.message_id, "media"))

            # Кнопки бота MAX вешаем на первое отправленное сообщение.
            kb = self._kb_from_max(message)
            if kb is not None and records:
                try:
                    await self.bot.edit_message_reply_markup(
                        chat_id=dest, message_id=records[0][0], reply_markup=kb,
                    )
                    self._remember_kb(dest, records[0][0], kb)
                except Exception:
                    logger.info("[%s] не прикрепить клавиатуру MAX",
                                self.name, exc_info=True)

            for mid, role in records:
                # Текст храним у несущей роли — чтобы потом дописать реакции.
                await self.storage.remember_msg(
                    message.chat_id, message.id, dest, mid, role,
                    body=(body if role in ("text", "caption") else None),
                )
            await self.storage.set_last_message(message.chat_id, message.id)
            self._sent_since_trim += 1
            if self._sent_since_trim >= 500:
                self._sent_since_trim = 0
                await self.storage.trim_msg_map(20000)

            # Telegram авто-закрепляет первое сообщение новой темы — снимаем.
            if message.chat_id in self._fresh_topics:
                self._fresh_topics.discard(message.chat_id)
                try:
                    await self.bot.unpin_all_forum_topic_messages(dest, thread)
                except Exception:
                    logger.debug("unpin темы не удался", exc_info=True)
        finally:
            for _kind, _name, data in media:
                if isinstance(data, str):
                    _remove_quietly(data)
                elif isinstance(data, DownloadLink) and data not in published:
                    _remove_quietly(str(self.manager.downloads.root / data.token))

    async def _collect_incoming_media(
        self, message: Message
    ) -> tuple[list[tuple[str, str, bytes | str | DownloadLink]], list[str], list[tuple[str, dict]]]:
        result: list[tuple[str, str, bytes | str | DownloadLink]] = []
        notes: list[str] = []
        specials: list[tuple[str, dict]] = []  # ('contact'|'location'|'poll', data)
        for attach in message.attaches:
            try:
                if isinstance(attach, PhotoAttachment):
                    data, why = await self._fetch_media(attach.base_url, "photo.jpg")
                    if data:
                        result.append(("photo", "photo.jpg", data))
                    else:
                        notes.append(f"🖼 фото — {why}")
                elif isinstance(attach, VideoAttachment):
                    info = await self.client.get_video_by_id(
                        message.chat_id, message.id, attach.video_id
                    )
                    if info and info.url:
                        data, why = await self._fetch_media(info.url, "video.mp4")
                        if data:
                            result.append(("video", "video.mp4", data))
                        else:
                            notes.append(f"🎬 видео — {why}")
                    else:
                        notes.append("🎬 видео")
                elif isinstance(attach, FileAttachment):
                    info = await self.client.get_file_by_id(
                        message.chat_id, message.id, attach.file_id
                    )
                    if info and info.url:
                        data, why = await self._fetch_media(info.url, attach.name or "file")
                        if data:
                            result.append(("document", attach.name or "file", data))
                        else:
                            notes.append(
                                f"📎 файл «{attach.name or 'без имени'}» — {why}"
                            )
                    else:
                        notes.append(f"📎 файл: {attach.name or 'без имени'}")
                elif isinstance(attach, StickerAttachment):
                    data = await self._download(attach.url)
                    if data:
                        result.append(("sticker", "sticker.webp", data))
                    else:
                        notes.append("🩷 стикер")
                elif isinstance(attach, AudioAttachment):
                    data, why = await self._fetch_media(attach.url, "audio.mp3") if attach.url else (None, None)
                    if data:
                        result.append(("audio", "audio.mp3", data))
                    else:
                        notes.append(f"🎤 голосовое / аудио — {why}" if why else "🎤 голосовое / аудио")
                elif isinstance(attach, ContactAttachment):
                    nm = attach.name or " ".join(
                        p for p in (attach.first_name, attach.last_name) if p
                    )
                    phone = None
                    try:
                        u = await self.client.get_user(attach.contact_id)
                        if u and u.phone:
                            phone = u.phone
                    except Exception:
                        logger.debug("get_user для контакта не удался",
                                     exc_info=True)
                    logger.debug(
                        "[%s] контакт %s phone_found=%s",
                        self.name, attach.contact_id, bool(phone),
                    )
                    if phone:
                        specials.append(("contact", {
                            "phone": f"+{phone}",
                            "first": attach.first_name or nm or "Контакт",
                            "last": attach.last_name or "",
                        }))
                    else:
                        notes.append(
                            f"👤 Контакт: {nm}" if nm else "👤 контакт"
                        )
                elif isinstance(attach, ShareAttachment):
                    notes.append("🔗 ссылка / репост")
                elif isinstance(attach, CallAttachment):
                    notes.append("📞 звонок")
                elif isinstance(attach, ControlAttachment):
                    notes.append(await self._describe_control(attach))
                elif isinstance(attach, InlineKeyboardAttachment):
                    pass  # клавиатуру рисуем кнопками, а не текстом
                else:
                    t = getattr(attach, "type", None)
                    type_name = (
                        t.value if hasattr(t, "value") else str(t or "вложение")
                    )
                    extra = getattr(attach, "model_extra", None) or {}
                    if type_name == "POLL":
                        title = str(extra.get("title") or "Опрос")[:300]
                        answers = extra.get("answers") or []
                        options = [
                            str(a.get("text") or "")[:100]
                            for a in answers
                            if isinstance(a, dict) and a.get("text")
                        ][:10]
                        if len(options) >= 2:
                            specials.append(("poll", {
                                "question": title, "options": options,
                            }))
                        else:
                            notes.append(f"📊 Опрос: {title}")
                    elif type_name in ("LOCATION", "GEO", "GEOLOCATION"):
                        lat = extra.get("latitude", extra.get("lat"))
                        lon = extra.get("longitude",
                                        extra.get("lon", extra.get("lng")))
                        if lat is not None and lon is not None:
                            specials.append(("location", {
                                "lat": lat, "lon": lon,
                            }))
                        else:
                            notes.append("📍 геолокация")
                    else:
                        notes.append(f"📎 {type_name}")
                    self._diag_attach(attach)
            except Exception:
                logger.exception("Не удалось обработать вложение из MAX")
                notes.append("📎 вложение (ошибка обработки)")
        return result, notes, specials

    def _remember_kb(
        self, tg_chat: int, tg_msg: int, kb: InlineKeyboardMarkup | None
    ) -> None:
        if kb is None:
            self._kb_cache.pop((tg_chat, tg_msg), None)
            return
        self._kb_cache[(tg_chat, tg_msg)] = kb
        if len(self._kb_cache) > 2000:
            for stale in list(self._kb_cache)[:500]:
                self._kb_cache.pop(stale, None)

    def _kb_from_max(self, message: Message) -> InlineKeyboardMarkup | None:
        """Строит Telegram-клавиатуру из inline-кнопок бота MAX.

        MAX отдаёт клавиатуру сырым dict-ом. Ожидаемая форма:
        {"buttons": [[{"type": "CALLBACK", "text": "…", "payload": "…"}]]}
        Полезная нагрузка кнопки длиннее 64 байт не влезает в callback_data
        Telegram, поэтому храним её в памяти и передаём короткий id.
        """
        kbd = None
        kb_attach = None
        for attach in message.attaches:
            if not isinstance(attach, InlineKeyboardAttachment):
                continue
            candidate = attach.keyboard
            kbd = candidate if isinstance(candidate, dict) else candidate.model_dump()
            kb_attach = attach
            break
        if not kbd:
            return None

        if not self._diag_kb:
            # Сервер расшифровывает callbackId, значит он приходит готовым —
            # ищем его в самом вложении и в сыром сообщении.
            self._diag_kb = True
            try:
                dump = kb_attach.model_dump()
            except Exception:
                dump = {"repr": repr(kb_attach)}
            logger.debug("[%s] DIAG kb attach: %r", self.name, str(dump)[:1500])
            extra = getattr(message, "model_extra", None) or {}
            logger.debug(
                "[%s] DIAG kb msg id=%r keys=%s extra=%r",
                self.name, message.id, list(extra.keys()), str(extra)[:800],
            )

        # PyMax 2.4 хранил callbackId в extra-полях, в 2.5 это поле модели.
        kb_extra = getattr(kb_attach, "model_extra", None) or {}
        cb_token = (
            getattr(kb_attach, "callback_id", None)
            or kb_extra.get("callbackId")
            or kb_extra.get("callback_id")
        )

        rows: list[list[InlineKeyboardButton]] = []
        for parsed_row in parse_max_keyboard(kbd):
            row: list[InlineKeyboardButton] = []
            for btn in parsed_row:
                if btn["url"]:
                    row.append(InlineKeyboardButton(text=btn["text"], url=btn["url"]))
                    continue
                cb_id = self.manager.remember_cb({
                    "account_id": self.account_id,
                    "chat_id": message.chat_id,
                    "message_id": message.id,
                    "callback_id": cb_token,
                    "payload": btn["payload"],
                    "text": btn["text"],
                })
                row.append(
                    InlineKeyboardButton(
                        text=btn["text"], callback_data=f"maxcb:{cb_id}"
                    )
                )
            if row:
                rows.append(row)
        return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

    async def _wait_online(self, timeout: float = 8.0) -> bool:
        """Ждёт восстановления соединения с MAX."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._max_online():
                return True
            await asyncio.sleep(0.5)
        return self._max_online()

    async def press_max_button(
        self, chat_id: int, message_id, payload: str | None, callback_id: str | None
    ) -> str | None:
        """Нажимает кнопку бота MAX. Возвращает текст ошибки или None."""
        if callback_id is None:
            return "У этой кнопки нет токена нажатия — попроси меню заново."

        # callbackId сервер выдал сам (он его расшифровывает), payload
        # указывает, какая именно кнопка нажата. Ошибка валидации рвёт
        # соединение, поэтому перед каждой попыткой ждём переподключения.
        variants = [
            {
                "chatId": chat_id,
                "messageId": str(message_id),
                "callbackId": callback_id,
                "payload": payload,
            },
            {
                "chatId": chat_id,
                "messageId": str(message_id),
                "callbackId": callback_id,
            },
            {"callbackId": callback_id, "payload": payload},
        ]
        last_error: Exception | None = None
        for variant in variants:
            if not await self._wait_online():
                return "MAX переподключается — нажми ещё раз через пару секунд."
            try:
                result = await self._max_invoke(_OP_MSG_SEND_CALLBACK, variant)
                logger.debug(
                    "[%s] callback отправлен keys=%s -> %r",
                    self.name, sorted(variant), str(result)[:300],
                )
                return None
            except ConnectionError as e:
                last_error = e
                logger.debug("[%s] callback: нет связи: %s", self.name, e)
            except Exception as e:
                last_error = e
                logger.info("[%s] callback keys=%s не прошёл: %s",
                            self.name, sorted(variant), e)
        return f"{type(last_error).__name__}: {last_error}"

    async def _describe_control(self, attach) -> str:
        """Расшифровывает служебное событие MAX (вступил, вышел, закрепил…)."""
        event = str(getattr(attach, "event", "") or "")
        extra = getattr(attach, "model_extra", None) or {}
        if event.lower() not in CONTROL_EVENT_TEXTS and event not in self._diag_controls:
            self._diag_controls.add(event)
            logger.info("[%s] неизвестное служебное событие %r: %r",
                        self.name, event, str(extra)[:500])

        text = describe_control_event(event)
        ids = extra.get("userIds") or extra.get("user_ids") or []
        names = [
            await self._user_name(uid)
            for uid in list(ids)[:5]
            if isinstance(uid, int)
        ]
        if names:
            text = f"{text}: {', '.join(names)}"
        return f"ℹ️ {text}"

    def _diag_attach(self, attach) -> None:
        """Один раз на тип логирует сырое вложение — чтобы отрисовать его потом."""
        t = getattr(attach, "type", None)
        key = t.value if hasattr(t, "value") else str(t)
        if key in self._diag_attaches:
            return
        self._diag_attaches.add(key)
        try:
            logger.info(
                "[%s] DIAG attach %s: %r",
                self.name, key, str(attach.model_dump())[:900],
            )
        except Exception:
            pass

    async def _collect_forward(
        self, message: Message
    ) -> tuple[list[tuple[str, str, bytes | str | DownloadLink]], list[str]]:
        """Разбирает вложенное сообщение пересылки или ответа."""
        extra = getattr(message, "model_extra", None) or {}
        typed_link = getattr(message, "link", None)
        # Превью фото может содержать произвольные байты, оставляем их как есть.
        link = typed_link.model_dump(by_alias=True) if typed_link else extra.get("link")
        if not isinstance(link, dict):
            return [], []
        nested = link.get("message")
        if not isinstance(nested, dict):
            return [], []

        kind = link.get("type")
        ltype = str(getattr(kind, "value", kind) or "").upper()
        orig = nested.get("sender")
        who = await self._user_name(orig) if isinstance(orig, int) else None
        parts: list[str] = []
        if ltype == "REPLY":
            parts.append("↩️ В ответ" + (f" {who}" if who else ""))
        else:
            parts.append("↪️ Переслано" + (f" от {who}" if who else ""))
        ntext = str(nested.get("text") or "").strip()
        if ntext:
            parts.append(ntext)

        src_chat_id = link.get("chatId") or nested.get("chatId")
        src_msg_id = nested.get("id")
        media, notes = await self._collect_nested_media(
            nested, src_chat_id, src_msg_id
        )
        parts.extend(notes)
        return media, parts

    async def _collect_nested_media(
        self, nested: dict, src_chat_id, src_msg_id
    ) -> tuple[list[tuple[str, str, bytes | str | DownloadLink]], list[str]]:
        """Вложения вложенного (пересланного) сообщения."""
        result: list[tuple[str, str, bytes | str | DownloadLink]] = []
        notes: list[str] = []
        for a in nested.get("attaches", []) or []:
            if not isinstance(a, dict):
                continue
            kind = a.get("_type")
            t = str(getattr(kind, "value", kind) or "").upper()
            try:
                if t == "PHOTO" and a.get("baseUrl"):
                    data, why = await self._fetch_media(a["baseUrl"], "photo.jpg")
                    if data:
                        result.append(("photo", "photo.jpg", data))
                    else:
                        notes.append(f"🖼 фото — {why}")
                elif t == "STICKER" and a.get("url"):
                    data = await self._download(a["url"])
                    if data:
                        result.append(("sticker", "sticker.webp", data))
                elif t == "AUDIO" and a.get("url"):
                    data, why = await self._fetch_media(a["url"], "audio.mp3")
                    if data:
                        result.append(("audio", "audio.mp3", data))
                    else:
                        notes.append(f"🎤 голосовое / аудио — {why}")
                elif t == "FILE":
                    filename = a.get("name") or "file"
                    data, why = await self._fetch_by_id(
                        "file", src_chat_id, src_msg_id, a.get("fileId"), filename
                    )
                    if data:
                        result.append(
                            ("document", filename, data)
                        )
                    else:
                        notes.append(f"📎 файл «{filename}» — {why}")
                elif t == "VIDEO":
                    data, why = await self._fetch_by_id(
                        "video", src_chat_id, src_msg_id, a.get("videoId"), "video.mp4"
                    )
                    if data:
                        result.append(("video", "video.mp4", data))
                    else:
                        notes.append(f"🎬 видео — {why}")
                elif t == "SHARE":
                    notes.append("🔗 ссылка / репост")
                elif t:
                    notes.append(f"📎 {t.lower()}")
            except Exception:
                logger.exception("Вложение пересланного не обработано")
                notes.append("📎 вложение")
        return result, notes

    async def _fetch_by_id(
        self, kind, chat_id, msg_id, attach_id, filename: str
    ) -> tuple[bytes | str | DownloadLink | None, str | None]:
        """Тянет файл/видео пересланного по его родному чату (если есть доступ).

        Крупное возвращается путём к временному файлу — как и в _fetch.
        """
        if not (chat_id and msg_id and attach_id):
            return None, "исходное вложение недоступно"
        try:
            if kind == "file":
                info = await self.client.get_file_by_id(
                    chat_id, msg_id, attach_id
                )
            else:
                info = await self.client.get_video_by_id(
                    chat_id, msg_id, attach_id
                )
            if info and info.url:
                return await self._fetch_media(info.url, filename)
        except Exception:
            logger.debug("forward %s fetch failed", kind, exc_info=True)
        return None, "не удалось скачать"

    @property
    def upload_limit(self) -> int:
        """Сколько байт можно отправить в Telegram (зависит от Bot API)."""
        return self.manager.config.upload_limit

    def _tmp_dir(self) -> str:
        path = os.path.join(self.manager.config.work_dir, "tmp")
        os.makedirs(path, exist_ok=True)
        return path

    async def _fetch_media(self, url: str, filename: str) -> tuple[bytes | str | DownloadLink | None, str | None]:
        cache = self.manager.downloads
        if cache is None or self.upload_limit >= DOWNLOAD_LIMIT:
            return await self._fetch(url)
        async with cache.download_lock:
            data, why = await self._fetch(url, limit=DOWNLOAD_LIMIT)
            if isinstance(data, str) and os.path.getsize(data) > self.upload_limit:
                try:
                    link = cache.publish(data, filename)
                    if link is not None:
                        return link, None
                    return None, "временное хранилище заполнено"
                finally:
                    _remove_quietly(data)
            return data, why

    async def _fetch(self, url: str, *, limit: int | None = None) -> tuple[bytes | str | None, str | None]:
        """Качает вложение. Возвращает (данные, причина отказа).

        Данные — байты для небольших файлов или путь к временному файлу для
        крупных: держать в памяти видео на гигабайт нельзя, процесс упрётся
        в MemoryMax и уронит все аккаунты разом. Временный файл удаляет тот,
        кто его отправил (см. _deliver).

        Причина нужна, чтобы вместо «пустого сообщения» показать пометку:
        иначе непонятно, почему вложение не доехало.
        """
        too_big = (
            f"больше {human_size(limit)} — лимита временной ссылки"
            if limit else f"больше {human_size(self.upload_limit)}, Telegram не примет"
        )
        limit = limit or self.upload_limit
        async with self.http.get(url) as resp:
            if resp.status != 200:
                logger.warning("[%s] скачивание вложения: HTTP %s", self.name, resp.status)
                return None, "не удалось скачать"

            declared = resp.content_length
            if declared and declared > limit:
                logger.info(
                    "[%s] вложение %s больше лимита — пропускаем",
                    self.name, human_size(declared),
                )
                return None, f"{human_size(declared)} — {too_big}"

            buffer = bytearray()
            path: str | None = None
            sink = None
            size = 0
            done = False
            try:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    size += len(chunk)
                    if size > limit:
                        logger.info(
                            "[%s] вложение превысило лимит на загрузке — пропускаем",
                            self.name,
                        )
                        return None, too_big
                    if sink is None and size > min(MEMORY_FILE_LIMIT, self.upload_limit):
                        # Файл оказался крупным — дальше пишем на диск.
                        fd, path = tempfile.mkstemp(
                            dir=self._tmp_dir(), prefix="max-", suffix=".part"
                        )
                        sink = os.fdopen(fd, "wb")
                        sink.write(buffer)
                        buffer = bytearray()
                    if sink is not None:
                        sink.write(chunk)
                    else:
                        buffer.extend(chunk)
                done = True
            finally:
                if sink is not None:
                    sink.close()
                # Любой выход, кроме успешного (лимит, обрыв, отмена), —
                # недокачанный файл на диске никому не нужен.
                if path and not done:
                    _remove_quietly(path)

            if path:
                return path, None
            return bytes(buffer), None

    async def _download(self, url: str) -> bytes | None:
        """Как _fetch, но всегда байтами — для мелочи вроде аватаров."""
        data, _ = await self._fetch(url)
        if isinstance(data, str):
            try:
                with open(data, "rb") as f:
                    return f.read()
            finally:
                _remove_quietly(data)
        return data

    async def _max_invoke(self, opcode: int, payload: dict) -> dict | None:
        """Низкоуровневый вызов опкода MAX. Возвращает payload ответа."""
        app = getattr(self.client, "_app", None)
        if app is None:
            return None
        resp = await app.invoke(opcode, payload)
        return getattr(resp, "payload", None)

    async def cmd_rawop(self, message: TgMessage) -> None:
        """Отладка: /rawop <opcode> <json-payload> — сырой вызов опкода MAX."""
        import json as _json
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 3:
            await message.reply(
                "Использование: <code>/rawop 60 {\"query\":\"rb_k_vrachu_bot\"}</code>",
                parse_mode="HTML",
            )
            return
        try:
            opcode = int(parts[1])
            payload = _json.loads(parts[2])
        except Exception as e:
            await message.reply(f"⚠️ Не разобрал аргументы: {e}")
            return
        try:
            result = await self._max_invoke(opcode, payload)
        except Exception as e:
            await message.reply(f"⚠️ opcode={opcode}: {type(e).__name__}: {e}")
            return
        dump = _json.dumps(result, ensure_ascii=False, indent=1, default=str)
        if len(dump) > 3500:
            dump = dump[:3500] + "\n… (обрезано)"
        await message.reply(
            f"opcode={opcode} →\n<pre>{dump}</pre>", parse_mode="HTML"
        )

    async def _search_max_contacts(self, query: str):
        """Ищет пользователя или бота MAX через CONTACT_SEARCH (opcode 37).

        PyMax не оборачивает этот опкод, поэтому дёргаем его напрямую.
        Ответ: {"result": [{"contact": {...}, "summary": "@username"}], "total": N}
        """
        q = query.lower().lstrip("@")
        try:
            payload = await self._max_invoke(_OP_CONTACT_SEARCH, {"query": q, "count": 10})
        except Exception as e:
            logger.debug("[%s] CONTACT_SEARCH(%s) не удался: %s", self.name, q, e)
            return None

        items = (payload or {}).get("result") or []
        if not items:
            return None

        def _is_exact(item: dict) -> bool:
            contact = item.get("contact") or {}
            link = str(contact.get("link") or "").rstrip("/").split("/")[-1].lower()
            summary = str(item.get("summary") or "").lstrip("@").lower()
            return q in (link, summary)

        chosen = next((i for i in items if _is_exact(i)), None)
        if chosen is None and len(items) == 1:
            chosen = items[0]
        if chosen is None:
            return None

        contact = chosen.get("contact") or {}
        uid = contact.get("id")
        if not uid:
            return None

        # Полноценный User-объект: сначала через клиент, иначе валидируем ответ.
        try:
            user = await self.client.get_user(int(uid))
            if user is not None:
                return user
        except Exception:
            logger.debug("get_user(%s) после CONTACT_SEARCH не удался", uid, exc_info=True)
        try:
            return MaxUser.model_validate(contact)
        except Exception:
            logger.debug("Не разобрать contact из CONTACT_SEARCH", exc_info=True)
            return None

    # ── Telegram -> MAX ───────────────────────────────────────────────────

    async def handle_tg(self, message: TgMessage) -> None:
        if message.message_thread_id is None:
            await self._handle_general(message)
            return
        try:
            await self._send_to_max(message)
        except Exception:
            logger.exception("[%s] Ошибка отправки TG->MAX", self.name)
            await message.reply("⚠️ Не удалось отправить в MAX (см. логи).")

    async def _handle_general(self, message: TgMessage) -> None:
        """General-тема группы: инициация нового чата MAX.

        Формат:
          +79991234567          — найти по телефону, создать чат
          +79991234567 Привет!  — то же + отправить первое сообщение
          username              — найти по ссылке/нику MAX
          username Привет!      — то же + первое сообщение
        """
        text = (message.text or "").strip()
        if not text or text.startswith("/"):
            return

        # Ссылка-приглашение в канал/группу MAX.
        m = MAX_LINK_RE.search(text)
        if m:
            await self._handle_invite_link(message, m.group(0))
            return

        query, first_text = parse_general_query(text)

        hint = await message.reply("🔍 Ищу пользователя в MAX…")

        try:
            user = await self._find_max_user(query)
        except Exception as e:
            await hint.edit_text(f"⚠️ Ошибка поиска: {e}")
            return

        if user is None:
            await hint.edit_text(
                "❌ Пользователь не найден.\n\n"
                "Варианты:\n"
                "• Номер телефона: +79991234567\n"
                "• Username MAX: someusername\n"
                "• Ссылка на профиль/бота: https://max.ru/username\n"
                "• MAX user ID (число): 123456789\n\n"
                "Если знаешь MAX user ID — введи его напрямую, это самый надёжный способ."
            )
            return

        user_id: int = getattr(user, "id", None) or user.contact.id
        # get_chat_id — XOR двух ID; берём my_id из me.contact.id или me.id.
        me = self.client.me
        if me is None:
            await hint.edit_text("⚠️ Аккаунт MAX ещё не готов. Попробуй через несколько секунд.")
            return
        my_id = (
            me.contact.id
            if getattr(me, "contact", None) is not None
            else getattr(me, "id", None)
        )
        if my_id is None:
            await hint.edit_text("⚠️ Не удалось определить ID аккаунта MAX.")
            return
        max_chat_id = my_id ^ user_id
        await self._confirm_new_chat(message, hint, user, user_id, max_chat_id, first_text)

    async def _confirm_new_chat(
        self,
        message: TgMessage,
        hint,
        user,
        user_id: int,
        max_chat_id: int,
        first_text: str = "",
    ) -> None:
        """Показывает подтверждение создания нового чата с пользователем/ботом MAX."""
        # Уже есть тема — проверяем реальным сообщением, что она жива.
        existing_thread = await self.storage.get_topic(max_chat_id)
        if existing_thread is not None:
            try:
                probe = await self.bot.send_message(
                    self.group_id, "…", message_thread_id=existing_thread
                )
                await self.bot.delete_message(self.group_id, probe.message_id)
                name = self._label_for(user, user_id)
                topic_url = topic_link(self.group_id, existing_thread)
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="💬 Открыть тему", url=topic_url)
                ]]) if topic_url else None
                await hint.edit_text(
                    f"💬 Чат с «{name}» уже есть.",
                    reply_markup=kb,
                )
                return
            except TelegramBadRequest as e:
                if "thread not found" in str(e).lower():
                    await self.storage.clear_topic(max_chat_id)
                else:
                    raise

        is_bot = is_bot_contact(getattr(user, "options", None)) or bool(
            getattr(user, "is_bot", False)
        )
        name = self._label_for(user, user_id)
        icon = "🤖" if is_bot else "👤"
        send_text = first_text or ("/start" if is_bot else "👋")
        self.manager._req_counter += 1
        req_id = self.manager._req_counter
        self.manager.pending_chats[req_id] = {
            "account_id": self.account_id,
            "max_chat_id": max_chat_id,
            "user_id": user_id,
            "name": name,
            "send_text": send_text,
        }
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Отправить «{send_text}»",
                    callback_data=f"newchat_ok:{req_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"newchat_cancel:{req_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{icon} Профиль",
                    callback_data=f"acc:profile:{self.account_id}:{user_id}",
                ),
            ],
        ])
        caption = (
            f"{icon} Найден: «{name}» (MAX ID {user_id})\n\n"
            f"Первое сообщение: «{send_text}»\n\n"
            f"{'Открыть диалог с ботом?' if is_bot else 'Начать чат?'}"
        )
        avatar = await self._get_user_avatar(user, max_chat_id)
        if avatar:
            try:
                await hint.delete()
            except Exception:
                pass
            await message.answer_photo(
                BufferedInputFile(avatar, filename="avatar.jpg"),
                caption=caption,
                reply_markup=kb,
            )
        else:
            await hint.edit_text(caption, reply_markup=kb)

    async def _get_user_avatar(self, user, chat_id: int) -> bytes | None:
        """Пробует получить аватар пользователя MAX. Возвращает байты или None."""
        # Прямые URL-поля на объекте User
        if user is not None:
            for url in (
                getattr(user, "base_url", None),
                getattr(user, "base_raw_url", None),
            ):
                if url and isinstance(url, str) and url.startswith("http"):
                    data = await self._download(url)
                    if data:
                        return data
        # URL аватара из объекта Chat
        try:
            chat = await self._get_chat(chat_id)
            if chat is not None:
                for url in (
                    getattr(chat, "base_icon_url", None),
                    getattr(chat, "base_raw_icon_url", None),
                ):
                    if url and isinstance(url, str) and url.startswith("http"):
                        data = await self._download(url)
                        if data:
                            return data
        except Exception:
            logger.debug("_get_user_avatar: ошибка получения чата", exc_info=True)
        return None

    async def show_profile(self, message: TgMessage) -> None:
        """Показывает профиль собеседника в текущей теме."""
        thread = message.message_thread_id
        if thread is None:
            await message.reply("Команду /profile отправь внутри нужной темы.")
            return
        max_chat_id = await self.storage.chat_by_thread(thread)
        if max_chat_id is None:
            await message.reply("Не могу определить чат MAX для этой темы.")
            return

        my_id = self._my_id()
        chat = await self._get_chat(max_chat_id)
        chat_type = str(getattr(chat, "type", "") or "").upper()

        if chat_type in ("CHANNEL", "GROUP"):
            # Для канала/группы показываем инфо о чате
            title = getattr(chat, "title", None) or await self._chat_title_by_id(max_chat_id)
            members = getattr(chat, "members_count", None) or getattr(chat, "participants_count", None)
            desc = getattr(chat, "description", None)
            link = getattr(chat, "link", None)
            lines = [f"{'📢' if chat_type == 'CHANNEL' else '👥'} <b>{title}</b>"]
            if members:
                lines.append(f"👤 Участников: {members}")
            if desc:
                lines.append(f"\n{desc}")
            if link:
                lines.append(f"\n🔗 {link}")
            avatar = await self._get_user_avatar(None, max_chat_id)
        else:
            # Диалог — получаем профиль собеседника
            if my_id is None:
                await message.reply("⚠️ Аккаунт MAX ещё не готов.")
                return
            other_id = max_chat_id ^ my_id
            try:
                user = await self.client.get_user(other_id)
            except Exception:
                user = None
            name = self._label_for(user, other_id) if user else f"ID {other_id}"
            lines = [f"👤 <b>{name}</b>"]
            if user:
                link = getattr(user, "link", None)
                if link:
                    lines.append(f"🔗 @{link}" if "/" not in link else f"🔗 {link}")
                phone = getattr(user, "phone", None)
                if phone:
                    lines.append(f"📞 +{phone}")
                desc = getattr(user, "description", None)
                if desc:
                    lines.append(f"\n{desc}")
            avatar = await self._get_user_avatar(user if user else None, max_chat_id)

        text = "\n".join(lines)
        if avatar:
            await message.answer_photo(
                BufferedInputFile(avatar, filename="avatar.jpg"),
                caption=text,
                parse_mode="HTML",
            )
        else:
            await message.answer(text, parse_mode="HTML")

    async def _handle_invite_link(self, message: TgMessage, link: str) -> None:
        """Обработка ссылки MAX в General-теме: канал/группа или профиль пользователя/бота."""
        hint = await message.reply("🔍 Получаю информацию…")
        chat = None
        resolve_error = None
        try:
            chat = await self.client.resolve_group_by_link(link)
        except Exception as e:
            resolve_error = e

        # Если resolve вернул None или упал — пробуем как профиль пользователя/бота.
        if chat is None or str(getattr(chat, "type", "")).upper() == "DIALOG":
            username = username_from_link(link)
            me = self.client.me
            my_id = (
                me.contact.id
                if me is not None and getattr(me, "contact", None) is not None
                else getattr(me, "id", None) if me is not None else None
            )
            if my_id is None:
                await hint.edit_text("⚠️ Аккаунт MAX ещё не готов.")
                return

            user = None
            if username:
                try:
                    user = await self._find_max_user(username)
                except Exception:
                    logger.debug("поиск %s не удался", username, exc_info=True)

            if user is not None:
                user_id: int = getattr(user, "id", None) or getattr(user, "contact", user).id
                max_chat_id = my_id ^ user_id
                await self._confirm_new_chat(message, hint, user, user_id, max_chat_id)
                return

            if chat is None:
                # Совсем не нашли — предлагаем ввести числовой ID.
                logger.info("[%s] ссылка %s не разобрана: %s",
                            self.name, link, resolve_error)
                await hint.edit_text(
                    f"❌ Не удалось найти «{username or link}» в MAX.\n\n"
                    "Если это бот или пользователь, введи его числовой MAX ID "
                    "прямо в General (например: <code>123456789</code>).\n\n"
                    "Числовой ID можно узнать из профиля в приложении MAX.",
                    parse_mode="HTML",
                )
                return
            # resolve с username вернул группу — продолжаем как обычно ниже.

        title = getattr(chat, "title", None) or f"чат {getattr(chat, 'id', '?')}"
        chat_type = getattr(chat, "type", None)
        type_label = "канал" if str(chat_type).upper() == "CHANNEL" else "группа"
        members = getattr(chat, "members_count", None)
        members_str = f" · {members} участников" if members else ""

        self.manager._req_counter += 1
        req_id = self.manager._req_counter
        self.manager.pending_joins[req_id] = {
            "account_id": self.account_id,
            "link": link,
            "title": title,
            "chat_type": str(chat_type).upper() if chat_type else "",
        }

        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="✅ Вступить",
                callback_data=f"joinmax_ok:{req_id}",
            ),
            InlineKeyboardButton(
                text="❌ Отмена",
                callback_data=f"joinmax_cancel:{req_id}",
            ),
        ]])
        await hint.edit_text(
            f"📢 {type_label.capitalize()}: «{title}»{members_str}\n\n"
            f"Вступить в этот {type_label}?",
            reply_markup=kb,
        )

    async def _find_max_user(self, query: str):
        """Ищет пользователя MAX по телефону (+7…) или username/ссылке.

        Возвращает объект user (с полем contact.id) или None.
        """
        raw_digits = query.lstrip("+")

        # 1) Поиск по телефону через search_by_phone.
        is_phone = looks_like_phone(query)
        if is_phone:
            phone = query if query.startswith("+") else f"+{raw_digits}"
            try:
                result = await self.client.search_by_phone(phone)
                if result is not None:
                    # Может вернуть user-объект или список — нормализуем.
                    if isinstance(result, list):
                        result = result[0] if result else None
                    if result is not None:
                        logger.info("[%s] _find_max_user: нашли через search_by_phone(%s)",
                                    self.name, phone)
                        return result
            except Exception:
                logger.debug("search_by_phone(%s) не удался", phone, exc_info=True)

        # 2) Числовой MAX user ID — прямой поиск.
        if raw_digits.isdigit():
            uid = int(raw_digits)
            try:
                user = await self.client.get_user(uid)
                if user is not None:
                    logger.info("[%s] _find_max_user: нашли через get_user(%s)", self.name, uid)
                    return user
            except Exception:
                logger.debug("get_user(%s) не удался", uid, exc_info=True)

        # 3) Глобальный поиск по username/имени на стороне MAX.
        q = query.lower().lstrip("@")
        if not is_phone:
            found = await self._search_max_contacts(q)
            if found is not None:
                logger.info("[%s] _find_max_user: нашли через CONTACT_SEARCH(%s) id=%s",
                            self.name, q, getattr(found, "id", "?"))
                return found

        # 4) Поиск по username/имени среди известных чатов (обновляем список).
        try:
            await self.client.get_chats()
        except Exception:
            pass

        for chat in self.client.chats or []:
            for uid in chat.participants or {}:
                if uid == self._my_id():
                    continue
                cached = self.client.get_cached_user(uid)
                if cached is None:
                    try:
                        cached = await self.client.get_user(uid)
                    except Exception:
                        continue
                if cached is None:
                    continue
                link = (getattr(cached, "link", None) or "").lower().strip("/").split("/")[-1]
                phone_raw = str(getattr(cached, "phone", "") or "").lstrip("+")
                name_str = (self._name_of(cached) or "").lower()
                if link == q or phone_raw == raw_digits or name_str == q:
                    logger.info("[%s] _find_max_user: нашли в кэше чатов uid=%s",
                                self.name, uid)
                    return cached

        logger.info("[%s] _find_max_user: не нашли %r", self.name, query)
        return None

    async def handle_tg_reaction(self, tg_message_id, new_reaction) -> None:
        """TG → MAX реакции ОТКЛЮЧЕНЫ.

        Текущая версия MAX отвергает add_reaction/remove_reaction с ошибкой
        proto.payload («Expected number at 24» — id сообщения уходит строкой,
        а сервер ждёт число) и РАЗРЫВАЕТ соединение — как и read_message.
        Пока в PyMax/MAX это не починят, отправку реакций в MAX не делаем.
        """
        return

    async def _target_for(self, message: TgMessage) -> tuple[int | None, int | None]:
        thread = message.message_thread_id
        if thread is None:
            return None, None
        max_chat_id = await self.storage.chat_by_thread(thread)
        if max_chat_id is None:
            return None, None
        last = await self.storage.get_last_message(max_chat_id)
        return max_chat_id, last

    async def toggle_mute(self, message: TgMessage, *, muted: bool) -> None:
        max_chat_id, _ = await self._target_for(message)
        if max_chat_id is None:
            await message.reply("Отправь эту команду внутри нужной темы.")
            return
        await self.storage.set_muted(max_chat_id, muted)
        title = await self._chat_title_by_id(max_chat_id)
        if muted:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🔔 Включить уведомления",
                    callback_data=f"acc:unmute:{self.account_id}:{max_chat_id}",
                )
            ]])
            text = f"🔕 Чат «{title}» — без звука."
        else:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🔕 Заглушить",
                    callback_data=f"acc:mute:{self.account_id}:{max_chat_id}",
                )
            ]])
            text = f"🔔 Чат «{title}» — со звуком."
        await message.reply(text, reply_markup=kb)

    async def cmd_dm(self, message: TgMessage, manager: Manager) -> None:
        """Открыть личный чат с отправителем сообщения, на которое сделан реплей."""
        reply = message.reply_to_message
        if reply is None:
            await message.reply(
                "Чтобы написать участнику в личку:\n"
                "1. Нажми и удержи его сообщение → «Ответить»\n"
                "2. Отправь /dm"
            )
            return

        thread = message.message_thread_id
        max_chat_id = await self.storage.chat_by_thread(thread) if thread else None
        if max_chat_id is None:
            await message.reply("Не могу определить чат MAX для этой темы.")
            return

        # Ищем MAX-сообщение по Telegram message_id реплея.
        pair = await self.storage.max_msg_by_tg(message.chat.id, reply.message_id)
        if pair is None:
            await message.reply(
                "Не нашёл это сообщение в базе — возможно, оно слишком старое."
            )
            return
        _, max_message_id = pair

        hint = await message.reply("🔍 Определяю отправителя…")

        # Получаем MAX-сообщение чтобы узнать sender.
        try:
            max_msg = await self.client.get_message(max_chat_id, max_message_id)
        except Exception as e:
            await hint.edit_text(f"⚠️ Не удалось получить сообщение MAX: {e}")
            return

        if max_msg is None or max_msg.sender is None:
            await hint.edit_text("❌ Не удалось определить отправителя.")
            return

        sender_id: int = max_msg.sender

        # Не открываем лс с самим собой.
        if sender_id == self._my_id():
            await hint.edit_text("Это твоё собственное сообщение.")
            return

        # Получаем имя пользователя.
        try:
            user = await self.client.get_user(sender_id)
        except Exception:
            user = None
        name = self._label_for(user, sender_id) if user else f"ID {sender_id}"

        me = self.client.me
        if me is None:
            await hint.edit_text("⚠️ Аккаунт MAX ещё не готов.")
            return
        my_id = me.contact.id if getattr(me, "contact", None) else getattr(me, "id", None)
        if my_id is None:
            await hint.edit_text("⚠️ Не удалось определить ID аккаунта.")
            return

        dm_chat_id = my_id ^ sender_id

        # Проверяем, есть ли уже тема.
        existing_thread = await self.storage.get_topic(dm_chat_id)
        if existing_thread is not None:
            try:
                probe = await self.bot.send_message(
                    self.group_id, "…", message_thread_id=existing_thread
                )
                await self.bot.delete_message(self.group_id, probe.message_id)
                topic_url = topic_link(self.group_id, existing_thread)
                kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="💬 Открыть тему", url=topic_url)
                ]]) if topic_url else None
                await hint.edit_text(
                    f"💬 Личный чат с «{name}» уже есть.",
                    reply_markup=kb,
                )
                return
            except TelegramBadRequest as e:
                if "thread not found" in str(e).lower():
                    await self.storage.clear_topic(dm_chat_id)
                else:
                    raise

        # Запрашиваем подтверждение.
        manager._req_counter += 1
        req_id = manager._req_counter
        manager.pending_chats[req_id] = {
            "account_id": self.account_id,
            "max_chat_id": dm_chat_id,
            "user_id": sender_id,
            "name": name,
            "send_text": "👋",
        }
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Написать «{name}»",
                    callback_data=f"newchat_ok:{req_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"newchat_cancel:{req_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="👤 Профиль",
                    callback_data=f"acc:profile:{self.account_id}:{sender_id}",
                ),
            ],
        ])
        caption = f"👤 Открыть личный чат с «{name}»?"
        avatar = await self._get_user_avatar(user, dm_chat_id)
        if avatar:
            try:
                await hint.delete()
            except Exception:
                pass
            await message.answer_photo(
                BufferedInputFile(avatar, filename="avatar.jpg"),
                caption=caption,
                reply_markup=kb,
            )
        else:
            await hint.edit_text(caption, reply_markup=kb)

    async def _leave_picker(self, message: TgMessage, manager: Manager) -> None:
        """Список групп/каналов MAX для выбора через кнопки (вызов /leave из General)."""
        async with self.storage._db.execute(
            "SELECT max_chat_id, thread_id, title FROM topics ORDER BY thread_id"
        ) as cur:
            rows = await cur.fetchall()
        if not rows:
            await message.reply("Нет подключённых чатов.")
            return
        buttons = []
        for max_chat_id, _thread_id, title in rows:
            chat = await self._get_chat(max_chat_id)
            chat_type = str(getattr(chat, "type", "") or "").upper()
            if chat_type == "DIALOG":
                continue
            label = title or await self._chat_title_by_id(max_chat_id)
            type_icon = "📢" if chat_type == "CHANNEL" else "👥"
            buttons.append([InlineKeyboardButton(
                text=f"{type_icon} {label}",
                callback_data=f"acc:leave_pick:{self.account_id}:{max_chat_id}",
            )])
        if not buttons:
            await message.reply("Нет групп или каналов для выхода (только личные чаты).")
            return
        await message.reply(
            "Из какого чата выйти?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )

    async def confirm_leave(self, message: TgMessage, manager: Manager) -> None:
        """Показывает подтверждение выхода из MAX-канала/группы."""
        thread = message.message_thread_id
        if thread is None:
            # В General — показываем список групп/каналов кнопками
            await self._leave_picker(message, manager)
            return
        max_chat_id = await self.storage.chat_by_thread(thread)
        if max_chat_id is None:
            await message.reply("Не могу определить чат MAX для этой темы.")
            return

        title = await self._chat_title_by_id(max_chat_id)
        chat = await self._get_chat(max_chat_id)
        chat_type = str(getattr(chat, "type", "") or "").upper()

        if chat_type == "DIALOG":
            await message.reply(
                "Это личный чат — выйти нельзя. "
                "Чтобы удалить историю используй /remove N в личке с ботом."
            )
            return

        type_label = "канал" if chat_type == "CHANNEL" else "группа"

        manager._req_counter += 1
        req_id = manager._req_counter
        manager.pending_leaves[req_id] = {
            "account_id": self.account_id,
            "max_chat_id": max_chat_id,
            "thread_id": thread,
            "title": title,
            "chat_type": chat_type,
        }

        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text=f"✅ Выйти из «{title}»",
                callback_data=f"leavechat_ok:{req_id}",
            ),
            InlineKeyboardButton(
                text="❌ Отмена",
                callback_data=f"leavechat_cancel:{req_id}",
            ),
        ]])
        await message.reply(
            f"⚠️ Выйти из {type_label}а «{title}»?\n\n"
            "Тема в Telegram будет закрыта, история переписки останется.",
            reply_markup=kb,
        )

    async def list_muted(self, message: TgMessage) -> None:
        ids = await self.storage.list_muted()
        if not ids:
            await message.reply("Заглушённых чатов нет.")
            return
        rows = []
        for cid in ids:
            title = await self._chat_title_by_id(cid)
            rows.append([InlineKeyboardButton(
                text=f"🔔 Включить «{title}»",
                callback_data=f"acc:unmute:{self.account_id}:{cid}",
            )])
        await message.reply(
            "🔕 Заглушённые чаты:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def _send_to_max(self, message: TgMessage) -> None:
        max_chat_id, _ = await self._target_for(message)
        if max_chat_id is None:
            return
        if not self._max_online():
            await message.reply(
                "⏳ MAX ещё переподключается — повтори через пару секунд."
            )
            return
        text = message.text or message.caption or ""
        text = unescape_command(text)

        for obj in (message.document, message.video):
            refusal = self._too_big_for_tg_download(obj) if obj else None
            if refusal:
                await message.reply(refusal)
                return

        tmp_files: list[str] = []
        try:
            attachments = await self._collect_outgoing_media(message, tmp_files)
            if not text and not attachments:
                return
            try:
                sent = await self.client.send_message(
                    chat_id=max_chat_id, text=text,
                    attachments=attachments or None,
                )
            except ApiError as e:
                reason = (
                    getattr(e, "localized_message", None)
                    or getattr(e, "message", None) or str(e)
                )
                logger.warning("[%s] MAX отклонил отправку: %s", self.name, reason)
                await message.reply(f"⚠️ MAX не принял сообщение: {reason}")
                return
        finally:
            for path in tmp_files:
                _remove_quietly(path)
        # Запоминаем связь со своим (исходящим) сообщением — чтобы показать
        # реакции собеседника на него. Это сообщение ПОЛЬЗОВАТЕЛЯ, поэтому на
        # него бот может поставить видимую реакцию (роль 'user').
        if sent is not None and getattr(sent, "id", None) is not None:
            await self.storage.remember_msg(
                max_chat_id, sent.id, message.chat.id, message.message_id,
                "user",
            )
            logger.debug(
                "[%s] исходящее сохранено: maxmsg=%s -> tg=%s",
                self.name, sent.id, message.message_id,
            )
        else:
            logger.debug(
                "[%s] send_message не вернул id — связь не сохранена",
                self.name,
            )
        # Успешная отправка — без подтверждения (👍 убрали). Об ошибке выше
        # пользователь узнаёт отдельным ответом.

    def _too_big_for_tg_download(self, obj) -> str | None:
        """Текст отказа, если файл из Telegram больше, чем бот может скачать.

        Облачный Bot API отдаёт боту только файлы до 20 МБ и на большие
        отвечает невнятной ошибкой — проверяем размер заранее.
        """
        size = getattr(obj, "file_size", None) or 0
        limit = self.manager.config.download_limit
        if size <= limit:
            return None
        text = (
            f"⚠️ Файл {human_size(size)} — бот может забрать из Telegram "
            f"не больше {human_size(limit)}, в MAX он не ушёл."
        )
        if not self.manager.config.telegram_api_url:
            text += "\n\nЛимит снимается своим Bot API — см. README, «Большие файлы»."
        return text

    async def _collect_outgoing_media(
        self, message: TgMessage, tmp_files: list[str]
    ) -> list[Photo | File | Video]:
        """Вложения для MAX. Крупные качаются на диск — пути в tmp_files."""
        attachments: list[Photo | File | Video] = []
        if message.photo:
            data = await self._tg_download(message.photo[-1])
            attachments.append(Photo(raw=data, name="photo.jpg"))
        if message.document:
            path = await self._tg_download_to_file(message.document, tmp_files)
            attachments.append(
                File(path=path, name=message.document.file_name or "file")
            )
        if message.video:
            path = await self._tg_download_to_file(message.video, tmp_files)
            attachments.append(
                Video(path=path, name=message.video.file_name or "video.mp4")
            )
        return attachments

    async def _tg_download(self, downloadable) -> bytes:
        buffer = await self.bot.download(downloadable)
        assert buffer is not None
        return buffer.read()

    async def _tg_download_to_file(self, downloadable, tmp_files: list[str]) -> str:
        """Качает файл из Telegram на диск: PyMax зальёт его в MAX потоком."""
        fd, path = tempfile.mkstemp(dir=self._tmp_dir(), prefix="tg-", suffix=".part")
        os.close(fd)
        tmp_files.append(path)
        await self.bot.download(downloadable, destination=path)
        return path


class Manager:
    """Общий бот: онбординг аккаунтов, маршрутизация, жизненный цикл."""

    @staticmethod
    def _make_session(config: Config) -> AiohttpSession:
        """Сессия бота: облачный Bot API или свой сервер в режиме --local.

        Свой сервер снимает лимит в 50 МБ на отправку и 20 МБ на скачивание.
        Файлы такого размера уходят дольше стандартной минуты, поэтому и
        таймаут для него больше.
        """
        if not config.telegram_api_url:
            return AiohttpSession()
        logger.info("Bot API: свой сервер %s", config.telegram_api_url)
        return AiohttpSession(
            api=TelegramAPIServer.from_base(config.telegram_api_url, is_local=True),
            timeout=LOCAL_API_TIMEOUT,
        )

    def __init__(self, config: Config) -> None:
        self.config = config
        self.downloads = (
            DownloadCache(config.work_dir, config.download_public_url)
            if config.download_public_url else None
        )
        self.bot = Bot(config.telegram_token, session=self._make_session(config))
        # Авто-ретрай при flood-control Telegram (429).
        self.bot.session.middleware(_retry_after_middleware)
        self.dp = Dispatcher()
        self.http: aiohttp.ClientSession | None = None
        self.registry: Registry | None = None
        self.workers: dict[int, Account] = {}
        self.tasks: dict[int, asyncio.Task] = {}
        self.by_group: dict[int, Account] = {}
        self.conv: dict[int, Conv] = {}
        self.pending_announce: set[int] = set()
        # Модерация регистраций: админы одобряют новые аккаунты.
        self.admin_ids: set[int] = set(config.admin_ids)
        self.pending_reqs: dict[int, dict] = {}  # req_id -> {requester, phone}
        self._req_counter = 0
        # Ожидающие подтверждения новые чаты: req_id -> {account_id, max_chat_id, user_id, name, send_text}
        self.pending_chats: dict[int, dict] = {}
        # Ожидающие подтверждения вступления в канал/группу MAX: req_id -> {account_id, link, title, chat_type}
        self.pending_joins: dict[int, dict] = {}
        # Ожидающие подтверждения выхода: req_id -> {account_id, max_chat_id, thread_id, title, chat_type}
        self.pending_leaves: dict[int, dict] = {}
        # Кнопки ботов MAX: cb_id -> {account_id, chat_id, message_id, payload, text}
        self._cb_counter = 0
        self.pending_cb: dict[int, dict] = {}
        # Фоновые задачи: держим ссылки, чтобы их не собрал GC.
        self._followups: set[asyncio.Task] = set()
        # Автоподъём упавших аккаунтов: задачи и те, о ком уже писали владельцу.
        self._revive_tasks: dict[int, asyncio.Task] = {}
        self._down_notified: set[int] = set()
        # MAX отозвал сессию: поднимать бесполезно, ждём входа по SMS.
        self._needs_relogin: set[int] = set()
        self._auth_notified: set[int] = set()
        # Антифлуд: попытки /add и кулдауны «тяжёлых» команд (по монотонным сек).
        self._add_times: dict[int, list[float]] = {}
        self._cmd_times: dict[tuple[int, str], float] = {}
        self._pending_restore: dict | None = None
        self._register_handlers()

    # ── антифлуд ──────────────────────────────────────────────────────────

    def _cmd_cooldown(self, tg: int, key: str, seconds: int) -> int:
        """0 если можно, иначе сколько секунд ещё ждать. Запоминает срабатывание."""
        if tg in self.admin_ids:
            return 0
        now = time.monotonic()
        last = self._cmd_times.get((tg, key), 0.0)
        if now - last < seconds:
            return int(seconds - (now - last)) + 1
        self._cmd_times[(tg, key)] = now
        return 0

    async def _check_add_quota(self, tg: int) -> str | None:
        """None если /add разрешён, иначе текст отказа. Учитывает попытку."""
        if tg in self.admin_ids:
            return None
        accs = await self.registry.list_by_owner(tg)
        if len(accs) >= self.config.max_accounts:
            return (
                f"У тебя уже {len(accs)} аккаунт(ов) — это максимум "
                f"({self.config.max_accounts}). Удали лишний: /remove N"
            )
        now = time.monotonic()
        hist = [t for t in self._add_times.get(tg, []) if now - t < 3600]
        if hist and now - hist[-1] < self.config.add_cooldown:
            wait = int(self.config.add_cooldown - (now - hist[-1])) + 1
            return f"⏳ Слишком часто. Подожди {wait} сек и повтори /add."
        if len(hist) >= self.config.add_per_hour:
            return (
                "🚧 Лимит регистраций на час исчерпан. Попробуй позже."
            )
        self._add_times[tg] = [*hist, now]
        return None

    # ── ввод кода/пароля из диалога ───────────────────────────────────────

    async def await_input(self, tg_id: int, step: str, prompt: str) -> str:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        prev = self.conv.get(tg_id)
        account_id = prev.account_id if prev else None
        await self._set_conv(
            tg_id, Conv(step=step, account_id=account_id, future=fut)
        )
        await self.bot.send_message(tg_id, prompt)
        try:
            return await asyncio.wait_for(fut, AUTH_TIMEOUT)
        except asyncio.TimeoutError:
            await self.bot.send_message(
                tg_id, "⌛ Время на ввод вышло. Начни заново: /add"
            )
            raise

    # ── жизненный цикл аккаунта ───────────────────────────────────────────

    def _session_name(self, acc: dict) -> str:
        return acc["session"] or f"acc_{acc['id']}.db"

    def _clean_tmp_dir(self) -> None:
        """Удаляет временные файлы, брошенные при аварийной остановке.

        Пересылка крупных вложений идёт через work_dir/tmp; если процесс
        убили посреди отправки, гигабайтные куски иначе копились бы вечно.
        """
        tmp_dir = os.path.join(self.config.work_dir, "tmp")
        if not os.path.isdir(tmp_dir):
            return
        leftovers = glob.glob(os.path.join(tmp_dir, "*.part"))
        for path in leftovers:
            _remove_quietly(path)
        if leftovers:
            logger.info("Удалено брошенных временных файлов: %d", len(leftovers))

    def _secure_work_dir(self) -> None:
        """Закрывает доступ к базам от других пользователей системы."""
        for path in glob.glob(os.path.join(self.config.work_dir, "*.db")):
            secure_file(path)

    def _mapping_db(self, acc: dict) -> str:
        return acc["mapping_db"] or os.path.join(
            self.config.work_dir, f"acc_{acc['id']}_map.db"
        )

    def _build_client(self, acc: dict) -> Client:
        auth = TelegramAuth(self, acc["owner_tg_id"])
        extra = ExtraConfig(proxy=acc["proxy"]) if acc["proxy"] else None
        client = BridgeMaxClient(
            phone=acc["phone"],
            work_dir=self.config.work_dir,
            session_name=self._session_name(acc),
            extra_config=extra,
            sms_code_provider=auth,
            password_provider=auth,
        )
        account_id = acc["id"]

        @client.on_start()
        async def _on_start(c: Client) -> None:
            await self._on_account_started(account_id)

        return client

    async def _start_account(self, account_id: int) -> Account | None:
        acc = await self.registry.get(account_id)
        if acc is None:
            return None
        client = self._build_client(acc)
        storage = await Storage.create(self._mapping_db(acc))
        worker = Account(
            self.bot, self.http,
            account_id=account_id,
            owner_tg_id=acc["owner_tg_id"],
            name=acc["name"] or f"MAX {account_id}",
            group_id=acc["group_id"],
            client=client,
            storage=storage,
            manager=self,
        )
        self.workers[account_id] = worker
        if acc["group_id"] is not None:
            self.by_group[acc["group_id"]] = worker
        task = asyncio.create_task(client.start(), name=f"acc:{account_id}")
        self.tasks[account_id] = task
        task.add_done_callback(
            lambda t, aid=account_id: self._on_client_done(aid, t)
        )
        _quiet_libs()  # PyMax сбрасывает уровни логов при создании Client
        return worker

    async def _on_account_started(self, account_id: int) -> None:
        worker = self.workers.get(account_id)
        if worker is None:
            return
        await self.registry.set_status(account_id, "active")
        if account_id in self._down_notified:
            self._down_notified.discard(account_id)
            await self._notify_owner(
                worker, f"🟢 Аккаунт «{worker.name}» снова в строю."
            )
        if account_id in self.pending_announce:
            self.pending_announce.discard(account_id)
            await self._clear_conv(worker.owner_tg_id)
            if worker.group_id is None:
                text = (
                    f"✅ Аккаунт «{worker.name}» вошёл в MAX!\n\n"
                    "Теперь создай группу-форум, добавь меня админом с правом "
                    "«Управление темами», и напиши в группе /bind — привяжу её "
                    "к этому аккаунту."
                )
            else:
                text = f"✅ Аккаунт «{worker.name}» снова на связи."
            await self.bot.send_message(worker.owner_tg_id, text)

    def _on_client_done(self, account_id: int, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        # Ссылку держим до конца: иначе задачу может собрать GC.
        followup = asyncio.create_task(self._account_stopped(account_id, exc))
        self._followups.add(followup)
        followup.add_done_callback(self._followups.discard)

    async def _account_stopped(self, account_id: int, exc) -> None:
        acc = await self.registry.get(account_id)
        worker = self.workers.get(account_id)
        owner = (worker.owner_tg_id if worker else None) or (
            acc["owner_tg_id"] if acc else None
        )
        name = (worker.name if worker else None) or (
            acc["name"] if acc else f"MAX {account_id}"
        )
        onboarding = account_id in self.pending_announce
        self.pending_announce.discard(account_id)
        # Аккаунт НЕ удаляем — оставляем, чтобы можно было задать прокси и
        # повторить вход (/setproxy, /relogin) или удалить вручную (/remove).
        await self._cleanup_account(account_id, delete=False)
        if acc is not None:
            await self.registry.set_status(
                account_id, "failed" if onboarding else "stopped"
            )
        if not owner:
            return
        if onboarding:
            await self._clear_conv(owner)
            text = (
                f"❌ Вход в MAX не удался: {exc}\n\n"
                "• Если ты в другой стране — задай прокси своего региона и "
                "повтори вход:\n"
                f"   /setproxy {account_id} http://user:pass@ip:port\n"
                f"   /relogin {account_id}\n"
                f"• Или удали заявку: /remove {account_id}"
            )
        elif login_failure_reason(exc):
            # Вход не удался: перезапуск это не чинит, нужен человек.
            reason = login_failure_reason(exc)
            logger.error("Аккаунт '%s': вход не удался (%s): %r", name, reason, exc)
            await self._require_relogin(account_id, name, owner, reason)
            return
        else:
            # Обрыв связи с MAX — обычное дело; поднимаем сами и молчим,
            # пока попытки не исчерпаны.
            logger.warning("Аккаунт '%s' остановился: %r — поднимаем", name, exc)
            self._schedule_revive(account_id)
            return
        try:
            await self.bot.send_message(owner, text)
        except Exception:
            pass

    def _login_in_progress(self, account_id: int) -> bool:
        """Идёт ли сейчас вход: ждём код из SMS или 2FA-пароль.

        В это время клиент ещё не онлайн, но трогать его нельзя — перезапуск
        обнуляет логин, и код из SMS протухает.
        """
        if account_id in self.pending_announce:
            return True
        worker = self.workers.get(account_id)
        owner = worker.owner_tg_id if worker else None
        conv = self.conv.get(owner) if owner else None
        return conv is not None and conv.step in ("login", "code", "password")

    async def _require_relogin(
        self, account_id: int, name: str, owner: int, reason: str
    ) -> None:
        """Останавливает автоподъём и объясняет владельцу, что делать."""
        self._needs_relogin.add(account_id)
        revive = self._revive_tasks.pop(account_id, None)
        if revive is not None and not revive.done():
            revive.cancel()
        await self.registry.set_status(account_id, "auth_failed")
        if not owner or account_id in self._auth_notified:
            return
        self._auth_notified.add(account_id)

        if reason == "version":
            # Обновление ставится на сервере, кнопка тут не поможет.
            text = (
                f"⚠️ MAX больше не пускает аккаунт «{name}»: клиент устарел.\n\n"
                "Нужно обновить библиотеку на сервере:\n"
                "<code>.venv/bin/pip install -U maxapi-python</code>\n"
                "и перезапустить бота."
            )
            kb = None
        else:
            if reason == "code":
                text = (
                    f"📲 Вход в аккаунт «{name}» не завершился: код из SMS "
                    "не подошёл или устарел.\n\n"
                    "Код живёт около двух минут — нажми кнопку, когда будешь "
                    "готов ввести новый сразу."
                )
            else:
                text = (
                    f"🔐 MAX разлогинил аккаунт «{name}» — сессия больше "
                    "недействительна.\n\n"
                    "Сообщения не приходят, пока не войдёшь заново. Нажми "
                    "кнопку, когда будешь готов принять SMS-код."
                )
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="📲 Войти заново по SMS",
                    callback_data=f"btn:resession:{account_id}",
                ),
            ]])
        try:
            await self.bot.send_message(
                owner, text, reply_markup=kb, parse_mode="HTML"
            )
        except Exception:
            logger.debug("Не доставить сообщение владельцу %s", owner, exc_info=True)

    async def _reset_session(self, account_id: int) -> None:
        """Удаляет файл сессии и запускает вход заново — MAX пришлёт SMS."""
        acc = await self.registry.get(account_id)
        if acc is None:
            return
        await self._cleanup_account(account_id, delete=False)
        session = acc["session"] or f"acc_{account_id}.db"
        path = session if os.path.isabs(session) else os.path.join(
            self.config.work_dir, session
        )
        try:
            os.remove(path)
            logger.info("Сессия аккаунта #%s удалена: %s", account_id, path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Не удалить сессию %s", path, exc_info=True)
        self._needs_relogin.discard(account_id)
        self._auth_notified.discard(account_id)
        self.pending_announce.add(account_id)
        await self._start_account(account_id)

    def _schedule_revive(self, account_id: int) -> None:
        """Ставит в очередь автоподъём аккаунта, если он ещё не запущен."""
        task = self._revive_tasks.get(account_id)
        if task is not None and not task.done():
            return
        task = asyncio.create_task(
            self._revive_account(account_id), name=f"revive-{account_id}"
        )
        self._revive_tasks[account_id] = task
        task.add_done_callback(
            lambda t, aid=account_id: self._revive_tasks.pop(aid, None)
        )

    async def _revive_account(self, account_id: int) -> None:
        """Поднимает упавший аккаунт с нарастающими паузами.

        PyMax переподключается сам, но после «marking app as stopped» его
        задача завершается — и без этого цикла аккаунт лежит до ручного
        /relogin.
        """
        for attempt in range(1, REVIVE_ATTEMPTS + 1):
            delay = REVIVE_DELAYS[min(attempt - 1, len(REVIVE_DELAYS) - 1)]
            await asyncio.sleep(delay)

            acc = await self.registry.get(account_id)
            if acc is None:
                return  # аккаунт удалили, пока мы ждали
            if account_id in self.workers:
                return  # подняли другим путём (/relogin)
            if account_id in self._needs_relogin:
                return  # ждём входа по SMS, поднимать бессмысленно
            if self._login_in_progress(account_id):
                return  # человек как раз вводит код

            logger.info("Попытка %d/%d поднять аккаунт #%s",
                        attempt, REVIVE_ATTEMPTS, account_id)
            try:
                await self._start_account(account_id)
            except Exception:
                logger.warning("Попытка %d поднять #%s не удалась",
                               attempt, account_id, exc_info=True)
                continue

            # Клиент стартует не мгновенно — даём ему подключиться.
            for _ in range(20):
                await asyncio.sleep(3)
                worker = self.workers.get(account_id)
                if worker is not None and worker._max_online():
                    logger.info("Аккаунт #%s поднят с попытки %d",
                                account_id, attempt)
                    return
            await self._cleanup_account(account_id, delete=False)

        acc = await self.registry.get(account_id)
        if acc is None or account_id in self.workers:
            return
        logger.error("Аккаунт #%s поднять не удалось", account_id)
        self._down_notified.add(account_id)
        owner = acc["owner_tg_id"]
        name = acc["name"] or f"MAX {account_id}"
        try:
            await self.bot.send_message(
                owner,
                f"🔴 Аккаунт «{name}» не удалось вернуть в строй — MAX не "
                f"отвечает или сбросил сессию.\n\n"
                f"Попробуй войти заново: /relogin {account_id}\n"
                f"Если ты в другой стране — сначала задай прокси: "
                f"/setproxy {account_id} http://user:pass@ip:port",
            )
        except Exception:
            logger.debug("Не доставить сообщение владельцу %s", owner,
                         exc_info=True)

    async def _restart_account(self, account_id: int, *, announce: bool) -> None:
        """Останавливает и заново запускает аккаунт (после смены прокси и т.п.)."""
        if account_id in self._needs_relogin:
            # Токен отозван — обычный перезапуск снова упрётся в ту же ошибку,
            # поэтому начинаем вход с нуля, с SMS.
            await self._reset_session(account_id)
            return
        await self._cleanup_account(account_id, delete=False)
        if announce:
            self.pending_announce.add(account_id)
        await self._start_account(account_id)

    async def _cleanup_account(self, account_id: int, *, delete: bool) -> None:
        if delete:
            revive = self._revive_tasks.pop(account_id, None)
            if revive is not None and not revive.done():
                revive.cancel()
            self._down_notified.discard(account_id)
        task = self.tasks.pop(account_id, None)
        if task and not task.done():
            task.cancel()
            try:
                # Ждём закрытия сессии MAX, но не вечно: клиент, застрявший
                # в попытках логина, иначе подвешивает остановку сервиса.
                await asyncio.wait_for(asyncio.shield(task), CLIENT_STOP_TIMEOUT)
            except (TimeoutError, asyncio.CancelledError):
                logger.debug("Клиент #%s не завершился за %s сек",
                             account_id, CLIENT_STOP_TIMEOUT)
            except Exception:
                pass
        worker = self.workers.pop(account_id, None)
        if worker is not None:
            if worker.group_id is not None:
                self.by_group.pop(worker.group_id, None)
            try:
                await worker.storage.close()
            except Exception:
                pass
        if delete:
            acc = await self.registry.get(account_id)
            if acc is not None:
                for path in (
                    os.path.join(self.config.work_dir, self._session_name(acc)),
                    self._mapping_db(acc),
                ):
                    try:
                        if os.path.exists(path):
                            os.remove(path)
                    except Exception:
                        pass
            await self.registry.remove(account_id)

    # ── Вспомогательные методы для кнопок ────────────────────────────────

    async def _send_accounts_list(
        self, tg: int, dest: TgMessage | None = None, *, cb: CallbackQuery | None = None
    ) -> None:
        accs = await self.registry.list_by_owner(tg)
        if not accs:
            text = "У тебя пока нет аккаунтов."
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="btn:add"),
            ]])
            if cb:
                await cb.message.edit_text(text, reply_markup=kb)
            else:
                await dest.answer(text, reply_markup=kb)
            return
        rows = []
        lines = []
        for a in accs:
            grp = "✅" if a["group_id"] else "⚠️ нет группы"
            worker = self.workers.get(a["id"])
            if worker is None:
                online = "⚪️"
                link_note = ""
            elif worker.offline_since is not None:
                online = "🔴"
                link_note = " — нет связи с MAX"
            else:
                online = "🟢"
                link_note = (
                    f" — переподключений: {worker.reconnects}"
                    if worker.reconnects else ""
                )
            # MAX ID пригождается для отладки и сторонних инструментов,
            # иначе его приходится выуживать из debug-логов при входе.
            max_id = worker._my_id() if worker else None
            id_note = f"\n   🆔 MAX ID: <code>{max_id}</code>" if max_id else ""
            lines.append(
                f"{online} #{a['id']} «{a['name']}» {a['phone']} — "
                f"{grp}{link_note}{id_note}"
            )
            rows.append([
                InlineKeyboardButton(
                    text=f"🗑 Удалить #{a['id']}",
                    callback_data=f"btn:remove:{a['id']}",
                ),
                InlineKeyboardButton(
                    text=f"🔄 Перелогин #{a['id']}",
                    callback_data=f"btn:relogin:{a['id']}",
                ),
            ])
        rows.append([InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="btn:add")])
        text = "Твои аккаунты:\n" + "\n".join(lines)
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        if cb:
            await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        else:
            await dest.answer(text, reply_markup=kb, parse_mode="HTML")

    # ── Telegram-хендлеры ─────────────────────────────────────────────────

    def _register_handlers(self) -> None:
        dp = self.dp

        @dp.message(Command("start", "help"), F.chat.type == "private")
        async def cmd_start(message: TgMessage) -> None:
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="➕ Добавить аккаунт", callback_data="btn:add"),
                    InlineKeyboardButton(text="📋 Мои аккаунты", callback_data="btn:accounts"),
                ],
                [
                    InlineKeyboardButton(text="ℹ️ Справка", callback_data="btn:help"),
                ],
                [
                    InlineKeyboardButton(text="📡 MTProto прокси", callback_data="btn:proxy_sub"),
                ],
            ])
            await message.answer(
                "Привет! Я зеркалю переписку MAX в Telegram.\n\n"
                "У каждого аккаунта — своя группа-форум: после добавления "
                "создаёшь группу, добавляешь меня админом и пишешь там /bind.",
                reply_markup=kb,
            )

        @dp.message(Command("setproxy"), F.chat.type == "private")
        async def cmd_setproxy(
            message: TgMessage, command: CommandObject
        ) -> None:
            if message.chat.type != "private":
                await message.reply("Команду /setproxy шли в личке.")
                return
            tg = message.from_user.id
            args = (command.args or "").split(maxsplit=1)
            if not args or not args[0].isdigit():
                await message.reply(
                    "Использование:\n"
                    "/setproxy N http://user:pass@ip:port\n"
                    "/setproxy N off — убрать прокси"
                )
                return
            account_id = int(args[0])
            acc = await self.registry.get(account_id)
            if acc is None or acc["owner_tg_id"] != tg:
                await message.reply("Нет такого аккаунта среди твоих.")
                return
            raw = args[1].strip() if len(args) > 1 else ""
            if raw.lower() in ("", "off", "none", "-"):
                proxy = None
            elif re.match(r"^(https?|socks5|socks4)://", raw):
                proxy = raw
            else:
                await message.reply(
                    "Прокси должен начинаться с http://, https:// или socks5://"
                )
                return
            wait = self._cmd_cooldown(tg, "restart", 15)
            if wait:
                await message.reply(f"⏳ Слишком часто. Подожди {wait} сек.")
                return
            await self.registry.set_proxy(account_id, proxy)
            await message.reply(
                f"🌐 Прокси для #{account_id} "
                f"{'убран' if proxy is None else 'сохранён'}. Перезапускаю "
                "аккаунт — если потребуется вход, пришлю запрос кода."
            )
            await self._restart_account(account_id, announce=True)

        @dp.message(Command("relogin"), F.chat.type == "private")
        async def cmd_relogin(
            message: TgMessage, command: CommandObject
        ) -> None:
            if message.chat.type != "private":
                await message.reply("Команду /relogin шли в личке.")
                return
            tg = message.from_user.id
            arg = (command.args or "").strip()
            if not arg.isdigit():
                await message.reply("Использование: /relogin N (номер из /accounts)")
                return
            account_id = int(arg)
            acc = await self.registry.get(account_id)
            if acc is None or acc["owner_tg_id"] != tg:
                await message.reply("Нет такого аккаунта среди твоих.")
                return
            wait = self._cmd_cooldown(tg, "restart", 15)
            if wait:
                await message.reply(f"⏳ Слишком часто. Подожди {wait} сек.")
                return
            await message.reply("🔄 Перезапускаю вход в MAX…")
            await self._restart_account(account_id, announce=True)

        @dp.message(Command("add"), F.chat.type == "private")
        async def cmd_add(message: TgMessage) -> None:
            if message.chat.type != "private":
                await message.reply("Добавляй аккаунт в личке со мной.")
                return
            tg = message.from_user.id
            if await self.registry.is_banned(tg):
                await message.answer("🚫 Доступ к боту ограничен.")
                return
            reason = await self._check_add_quota(tg)
            if reason:
                await message.answer(reason)
                return
            await self._set_conv(tg, Conv(step="phone"))
            await message.answer(
                "Пришли номер телефона MAX в международном формате, например "
                "+79991234567"
            )

        @dp.message(Command("accounts"), F.chat.type == "private")
        async def cmd_accounts(message: TgMessage) -> None:
            await self._send_accounts_list(message.from_user.id, message)

        @dp.message(Command("remove"), F.chat.type == "private")
        async def cmd_remove(message: TgMessage, command: CommandObject) -> None:
            tg = message.from_user.id
            arg = (command.args or "").strip()
            accs = await self.registry.list_by_owner(tg)
            if not accs:
                await message.reply("У тебя нет аккаунтов. Добавить: /add")
                return
            if not arg.isdigit():
                rows = [
                    [InlineKeyboardButton(
                        text=f"🗑 #{a['id']} «{a['name']}» {a['phone']}",
                        callback_data=f"btn:remove:{a['id']}",
                    )]
                    for a in accs
                ]
                await message.reply(
                    "Выбери аккаунт для удаления:",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                )
                return
            account_id = int(arg)
            acc = await self.registry.get(account_id)
            if acc is None or acc["owner_tg_id"] != tg:
                await message.reply("Нет такого аккаунта среди твоих.")
                return
            name = acc["name"]
            await self._cleanup_account(account_id, delete=True)
            await message.reply(
                f"🗑 Аккаунт #{account_id} «{name}» удалён: сессия MAX и темы "
                "стёрты, группа отвязана (саму группу можешь удалить вручную)."
            )

        @dp.message(Command("bind"))
        async def cmd_bind(message: TgMessage, command: CommandObject) -> None:
            if message.chat.type not in ("group", "supergroup"):
                await message.reply("Команду /bind надо отправить в группе.")
                return
            tg = message.from_user.id
            group_id = message.chat.id
            existing = await self.registry.by_group(group_id)
            if existing is not None:
                await message.reply(
                    f"Эта группа уже привязана к аккаунту «{existing['name']}»."
                )
                return
            free = [
                a for a in await self.registry.list_by_owner(tg)
                if a["group_id"] is None
            ]
            if command.args and command.args.strip().isdigit():
                account_id = int(command.args.strip())
                acc = await self.registry.get(account_id)
                if acc is None or acc["owner_tg_id"] != tg:
                    await message.reply("Нет такого твоего аккаунта.")
                    return
                if acc["group_id"] is not None:
                    await message.reply("У этого аккаунта уже есть группа.")
                    return
            elif len(free) == 1:
                account_id = free[0]["id"]
            elif not free:
                await message.reply(
                    "Сначала добавь аккаунт в личке: /add (или у всех уже "
                    "есть группы)."
                )
                return
            else:
                opts = "\n".join(
                    f"• #{a['id']} «{a['name']}»" for a in free
                )
                await message.reply(
                    "У тебя несколько аккаунтов без группы. Укажи номер: "
                    f"/bind N\n{opts}"
                )
                return
            await self.registry.set_group(account_id, group_id)
            worker = self.workers.get(account_id)
            if worker is not None:
                worker.group_id = group_id
                self.by_group[group_id] = worker
            name = (await self.registry.get(account_id))["name"]
            await message.reply(
                f"✅ Группа привязана к аккаунту «{name}». Сообщения MAX будут "
                "приходить сюда отдельными темами."
            )

        @dp.message(Command("profile"))
        async def cmd_profile(message: TgMessage) -> None:
            await self._route_command(message, "profile")

        @dp.message(Command("dm"))
        async def cmd_dm(message: TgMessage) -> None:
            await self._route_command(message, "dm")

        @dp.message(Command("leave"))
        async def cmd_leave(message: TgMessage) -> None:
            await self._route_command(message, "leave")

        @dp.message(Command("mute"))
        async def cmd_mute(message: TgMessage) -> None:
            await self._route_command(message, "mute")

        @dp.message(Command("unmute"))
        async def cmd_unmute(message: TgMessage) -> None:
            await self._route_command(message, "unmute")

        @dp.message(Command("muted"))
        async def cmd_muted(message: TgMessage) -> None:
            await self._route_command(message, "muted")

        @dp.message(Command("rawop"))
        async def cmd_rawop(message: TgMessage) -> None:
            await self._route_command(message, "rawop")

        @dp.message(Command("admin"), F.chat.type == "private")
        async def cmd_admin(message: TgMessage, command: CommandObject) -> None:
            if message.from_user.id not in self.admin_ids:
                return  # тихо игнорируем для не-админов
            args = (command.args or "").split()
            if not args:
                await self._admin_dashboard(message)
                return
            sub = args[0].lower()
            if sub == "list":
                await self._admin_list(message)
            elif sub == "user" and len(args) > 1 and args[1].lstrip("-").isdigit():
                await self._admin_list(message, owner=int(args[1]))
            elif sub in ("stop", "start", "remove") and len(args) > 1 \
                    and args[1].isdigit():
                await self._admin_action(message, sub, int(args[1]))
            else:
                await message.reply(
                    "Подкоманды: /admin list | user <tg_id> | "
                    "stop N | start N | remove N"
                )

        @dp.message(Command("ban"), F.chat.type == "private")
        async def cmd_ban(message: TgMessage, command: CommandObject) -> None:
            if message.from_user.id not in self.admin_ids:
                return
            arg = (command.args or "").strip()
            if not arg.lstrip("-").isdigit():
                await message.reply("Использование: /ban <tg_id>")
                return
            target = int(arg)
            if target in self.admin_ids:
                await message.reply("Админа банить нельзя.")
                return
            await self.registry.ban(target)
            stopped = 0
            for a in await self.registry.list_by_owner(target):
                await self._cleanup_account(a["id"], delete=False)
                await self.registry.set_status(a["id"], "banned")
                stopped += 1
            await message.reply(
                f"🚫 Пользователь {target} забанен. Остановлено аккаунтов: "
                f"{stopped}. Разбан: /unban {target}"
            )
            try:
                await self.bot.send_message(
                    target, "🚫 Доступ к боту ограничен администратором."
                )
            except Exception:
                pass

        @dp.message(Command("unban"), F.chat.type == "private")
        async def cmd_unban(message: TgMessage, command: CommandObject) -> None:
            if message.from_user.id not in self.admin_ids:
                return
            arg = (command.args or "").strip()
            if not arg.lstrip("-").isdigit():
                await message.reply("Использование: /unban <tg_id>")
                return
            await self.registry.unban(int(arg))
            await message.reply(f"✅ Пользователь {arg} разбанен.")

        @dp.message(Command("banned"), F.chat.type == "private")
        async def cmd_banned(message: TgMessage) -> None:
            if message.from_user.id not in self.admin_ids:
                return
            ids = await self.registry.list_bans()
            if not ids:
                await message.reply("Забаненных нет.")
                return
            await message.reply(
                "🚫 Забанены:\n" + "\n".join(str(i) for i in ids)
            )

        @dp.message(Command("backup"), F.chat.type == "private")
        async def cmd_backup(message: TgMessage) -> None:
            if message.from_user.id not in self.admin_ids:
                return
            await message.reply("📦 Делаю бэкап…")
            try:
                path = await self._backup_now()
            except Exception as e:
                logger.exception("Бэкап не удался")
                await message.reply(f"❌ Бэкап не удался: {e}")
                return
            size = os.path.getsize(path)
            if size <= self.config.upload_limit:
                await message.answer_document(
                    FSInputFile(path),
                    caption=f"📦 Бэкап ({size // 1024} КБ)",
                )
            else:
                await message.reply(
                    f"✅ Бэкап сохранён на сервере:\n{path}\n"
                    f"({size // 1024 // 1024} МБ — слишком большой для отправки "
                    "в Telegram, скопируй с сервера вручную)."
                )

        @dp.message(Command("restore"), F.chat.type == "private")
        async def cmd_restore(message: TgMessage) -> None:
            if message.from_user.id not in self.admin_ids:
                return
            doc = message.document
            if doc is None:
                await message.reply(
                    "📥 Пришли файл бэкапа как документ и напиши /restore в подписи,\n"
                    "или сначала пришли файл, потом ответь на него /restore.\n\n"
                    "Форматы: backup_*.tar.gz или backup_*.tar.gz.enc"
                )
                return
            fname = doc.file_name or ""
            if not (fname.endswith(".tar.gz") or fname.endswith(".tar.gz.enc")):
                await message.reply("❌ Ожидается файл backup_*.tar.gz или *.tar.gz.enc")
                return
            await message.reply(
                "⚠️ Восстановление перезапишет все базы данных (реестр, сессии, маршрутизацию) "
                "и перезапустит все аккаунты.\n\n"
                "Для подтверждения — ответь на это сообщение словом «подтверждаю».",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="✅ Подтвердить восстановление",
                        callback_data=f"adm:restore_confirm:{message.message_id}",
                    ),
                    InlineKeyboardButton(text="❌ Отмена", callback_data="adm:restore_cancel"),
                ]]),
            )
            # Сохраняем file_id для последующего скачивания по callback
            self._pending_restore = {
                "file_id": doc.file_id,
                "fname": fname,
                "admin_tg": message.from_user.id,
            }

        @dp.message_reaction()
        async def on_tg_reaction(event: MessageReactionUpdated) -> None:
            acc = self.by_group.get(event.chat.id)
            if acc is None:
                return
            user = event.user
            if user is None or user.id != acc.owner_tg_id:
                return
            try:
                await acc.handle_tg_reaction(
                    event.message_id, event.new_reaction
                )
            except Exception:
                logger.debug("Ошибка реакции TG->MAX", exc_info=True)

        @dp.callback_query()
        async def on_callback(cb: CallbackQuery) -> None:
            data = cb.data or ""
            if data.startswith("approve:") or data.startswith("deny:"):
                await self._handle_approval(cb)
            elif data.startswith("newchat_ok:") or data.startswith("newchat_cancel:"):
                await self._handle_newchat(cb)
            elif data.startswith("joinmax_ok:") or data.startswith("joinmax_cancel:"):
                await self._handle_join(cb)
            elif data.startswith("leavechat_ok:") or data.startswith("leavechat_cancel:"):
                await self._handle_leave(cb)
            elif data.startswith("btn:"):
                await self._handle_btn(cb)
            elif data.startswith("adm:"):
                await self._handle_adm(cb)
            elif data.startswith("acc:"):
                await self._handle_acc(cb)
            elif data.startswith("maxcb:"):
                await self._handle_maxcb(cb)
            else:
                await cb.answer()

        @dp.message()
        async def on_message(message: TgMessage) -> None:
            tg = message.from_user.id if message.from_user else None
            if tg is None:
                return
            # 1) шаги диалога онбординга
            conv = self.conv.get(tg)
            if conv is not None:
                if conv.step == "phone":
                    await self._on_phone(message)
                    return
                if (
                    conv.future is not None
                    and not conv.future.done()
                ):
                    conv.future.set_result((message.text or "").strip())
                    return
                if conv.step == "waiting":
                    await message.answer(
                        "⏳ Твоя заявка ещё на рассмотрении у администратора."
                    )
                    return
            # 2) сообщение в привязанной группе -> в MAX
            worker = self.by_group.get(message.chat.id)
            if worker is not None and tg == worker.owner_tg_id:
                await worker.handle_tg(message)
                return
            # 3) личка без активного диалога
            if message.chat.type == "private":
                await message.answer("Не понял. Команды: /add, /accounts, /help")

    async def _route_command(self, message: TgMessage, cmd: str) -> None:
        worker = self.by_group.get(message.chat.id)
        if worker is None or message.from_user.id != worker.owner_tg_id:
            await message.reply("Эта команда работает в группе твоего аккаунта.")
            return
        if cmd == "profile":
            await worker.show_profile(message)
        elif cmd == "dm":
            await worker.cmd_dm(message, self)
        elif cmd == "leave":
            await worker.confirm_leave(message, self)
        elif cmd == "mute":
            await worker.toggle_mute(message, muted=True)
        elif cmd == "unmute":
            await worker.toggle_mute(message, muted=False)
        elif cmd == "muted":
            await worker.list_muted(message)
        elif cmd == "rawop":
            if message.from_user.id not in self.admin_ids:
                await message.reply("Только для админа.")
                return
            await worker.cmd_rawop(message)

    # ── админ-панель ──────────────────────────────────────────────────────

    async def _admin_dashboard(self, message: TgMessage) -> None:
        accs = await self.registry.list_all()
        bans = await self.registry.list_bans()
        users = len({a["owner_tg_id"] for a in accs})
        online = sum(1 for a in accs if a["id"] in self.workers)
        status: dict[str, int] = {}
        for a in accs:
            status[a["status"]] = status.get(a["status"], 0) + 1
        st = ", ".join(f"{k}: {v}" for k, v in sorted(status.items())) or "—"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Все аккаунты", callback_data="adm:list"),
                InlineKeyboardButton(text="🚫 Забаненные", callback_data="adm:banned"),
            ],
            [
                InlineKeyboardButton(text="📦 Бэкап", callback_data="adm:backup"),
            ],
        ])
        await message.answer(
            "👑 Админ-панель\n"
            f"Пользователей: {users}\n"
            f"Аккаунтов: {len(accs)} (🟢 онлайн {online})\n"
            f"Статусы: {st}\n"
            f"Забанено: {len(bans)}",
            reply_markup=kb,
        )

    async def _admin_list(self, message: TgMessage, owner: int | None = None) -> None:
        accs = await self.registry.list_all()
        if owner is not None:
            accs = [a for a in accs if a["owner_tg_id"] == owner]
        if not accs:
            await message.answer("Аккаунтов нет.")
            return
        # Шлём по одному сообщению с кнопками на каждые несколько аккаунтов.
        for a in accs[:30]:
            dot = "🟢" if a["id"] in self.workers else "⚪️"
            grp = "✅" if a["group_id"] else "⚠️"
            is_online = a["id"] in self.workers
            aid = a["id"]
            row1 = [
                InlineKeyboardButton(
                    text="⏹ Стоп" if is_online else "▶️ Старт",
                    callback_data=f"adm:{'stop' if is_online else 'start'}:{aid}",
                ),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"adm:remove:{aid}"),
            ]
            kb = InlineKeyboardMarkup(inline_keyboard=[row1])
            await message.answer(
                f"{dot} #{aid} «{a['name']}» {mask_phone(a['phone'])} "
                f"— {grp} — {a['status']}\nOwner: {a['owner_tg_id']}",
                reply_markup=kb,
            )
        if len(accs) > 30:
            await message.answer(f"… и ещё {len(accs) - 30} аккаунтов")

    async def _admin_action(
        self, message: TgMessage, action: str, account_id: int
    ) -> None:
        acc = await self.registry.get(account_id)
        if acc is None:
            await message.reply(f"Аккаунта #{account_id} нет.")
            return
        if action == "stop":
            await self._cleanup_account(account_id, delete=False)
            await self.registry.set_status(account_id, "stopped")
            await message.reply(f"⏹ Аккаунт #{account_id} остановлен.")
        elif action == "start":
            await self._restart_account(account_id, announce=True)
            await message.reply(f"▶️ Аккаунт #{account_id} запускается…")
        elif action == "remove":
            await self._cleanup_account(account_id, delete=True)
            await message.reply(f"🗑 Аккаунт #{account_id} удалён.")

    # ── бэкап ─────────────────────────────────────────────────────────────

    async def _backup_now(self) -> str:
        return await asyncio.to_thread(
            build_backup,
            self.config.work_dir,
            self.config.backup_dir,
            self.config.backup_keep,
            self.config.backup_passphrase,
        )

    async def _do_restore(self, message: TgMessage, file_id: str, fname: str) -> None:
        """Скачивает бэкап-файл, останавливает всех воркеров, восстанавливает БД, перезапускает."""
        with tempfile.TemporaryDirectory() as tmp:
            archive_path = os.path.join(tmp, fname)
            # Скачиваем файл из Telegram
            await self.bot.download(file_id, destination=archive_path)

            # Если зашифрован — расшифровываем
            if archive_path.endswith(".enc"):
                passphrase = self.config.backup_passphrase
                if not passphrase:
                    # Запрашиваем пароль у администратора прямо в чате
                    passphrase = await self.await_input(
                        message.chat.id, "restore_pass",
                        "🔐 Файл зашифрован. Введи пароль (BACKUP_PASSPHRASE):",
                    )
                try:
                    archive_path = await asyncio.to_thread(
                        decrypt_file, archive_path, passphrase
                    )
                except Exception:
                    await message.answer("❌ Неверный пароль — не удалось расшифровать.")
                    return

            # Делаем автобэкап текущего состояния перед перезаписью
            await message.answer("💾 Делаю бэкап текущего состояния на всякий случай…")
            try:
                safety_path = await self._backup_now()
                await message.answer(f"✅ Текущий бэкап сохранён:\n{safety_path}")
            except Exception as e:
                await message.answer(f"⚠️ Не удалось сделать страховочный бэкап: {e}")

            # Останавливаем всех воркеров
            await message.answer("⏹ Останавливаю все аккаунты…")
            for acc_id in list(self.workers.keys()):
                await self._cleanup_account(acc_id, delete=False)

            # Восстанавливаем файлы
            await message.answer("📂 Восстанавливаю базы данных…")
            restored = await asyncio.to_thread(
                restore_backup, archive_path, self.config.work_dir
            )

        # Переоткрываем реестр
        if self.registry:
            await self.registry.close()
        self.registry = await Registry.create(self.config.registry_db)

        # Перезапускаем все активные аккаунты из реестра
        await message.answer("▶️ Перезапускаю аккаунты…")
        accs = await self.registry.list_all()
        started = 0
        for acc in accs:
            if acc["status"] in ("active", "stopped"):
                await self.registry.set_status(acc["id"], "active")
                try:
                    await self._start_account(acc["id"])
                    started += 1
                except Exception as e:
                    logger.error("Не удалось запустить аккаунт %s: %s", acc["id"], e)

        files_str = "\n".join(f"• {f}" for f in restored) or "—"
        await message.answer(
            f"✅ Восстановление завершено!\n\n"
            f"Файлы:\n{files_str}\n\n"
            f"Запущено аккаунтов: {started} из {len(accs)}"
        )
        logger.info("Восстановление из бэкапа завершено. Файлы: %s", restored)

    async def _set_conv(
        self, tg: int, conv: Conv, phone: str | None = None
    ) -> None:
        """Запоминает шаг онбординга в памяти и в реестре."""
        self.conv[tg] = conv
        try:
            await self.registry.save_conv(tg, conv.step, conv.account_id, phone)
        except Exception:
            logger.debug("Не сохранить состояние диалога %s", tg, exc_info=True)

    async def _clear_conv(self, tg: int) -> None:
        self.conv.pop(tg, None)
        try:
            await self.registry.drop_conv(tg)
        except Exception:
            logger.debug("Не удалить состояние диалога %s", tg, exc_info=True)

    async def _resume_convs(self) -> None:
        """Сообщает тем, чей онбординг оборвал перезапуск процесса.

        Код из SMS живёт около двух минут, а сессия входа перезапуск не
        переживает — поэтому продолжаем не молча, а с кнопкой «начать заново».
        """
        try:
            convs = await self.registry.list_convs()
        except Exception:
            logger.debug("Не прочитать незавершённые диалоги", exc_info=True)
            return
        if not convs:
            return
        await self.registry.clear_convs()

        for row in convs:
            tg, step, phone = row["tg_id"], row["step"], row["phone"]
            if step in ("login", "code", "password", "approved") and phone:
                # Заявку уже одобряли — сразу даём кнопку повторного входа.
                await self._set_conv(tg, Conv(step="approved"), phone=phone)
                text = (
                    "♻️ Бот перезапустился, и вход в MAX прервался.\n\n"
                    "Нажми кнопку, когда будешь готов получить новый SMS-код."
                )
                markup = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text="📲 Получить SMS-код",
                        callback_data=f"btn:startlogin:{phone}",
                    ),
                ]])
            elif step == "waiting":
                text = (
                    "♻️ Бот перезапустился, и заявка на добавление аккаунта "
                    "не сохранилась. Отправь /add ещё раз."
                )
                markup = None
            else:
                text = (
                    "♻️ Бот перезапустился, добавление аккаунта прервалось. "
                    "Начни заново — /add."
                )
                markup = None
            try:
                await self.bot.send_message(tg, text, reply_markup=markup)
            except Exception:
                logger.debug("Не уведомить %s о прерванном диалоге", tg,
                             exc_info=True)
        logger.info("Прерванных диалогов восстановлено: %d", len(convs))

    async def _watchdog(self) -> None:
        """Следит за связью аккаунтов с MAX и предупреждает владельцев."""
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            try:
                await self._check_connections()
            except Exception:
                logger.debug("watchdog: проверка не удалась", exc_info=True)
            if self.downloads:
                try:
                    self.downloads.prune()
                except OSError:
                    logger.exception("Не удалось очистить кеш временных ссылок")

    async def _check_connections(self) -> None:
        now = time.monotonic()
        for worker in list(self.workers.values()):
            if worker.account_id in self._needs_relogin:
                continue
            if self._login_in_progress(worker.account_id):
                continue
            if worker._max_online():
                if worker.offline_since is None:
                    continue
                downtime = int(now - worker.offline_since)
                worker.offline_since = None
                worker.restart_tried = False
                worker.reconnects += 1
                logger.info("[%s] связь с MAX восстановлена (%d сек офлайн)",
                            worker.name, downtime)
                if worker.offline_notified:
                    worker.offline_notified = False
                    await self._notify_owner(
                        worker,
                        f"🟢 Аккаунт «{worker.name}» снова на связи. "
                        f"Не отвечал {max(1, downtime // 60)} мин — сообщения "
                        "за это время могли не дойти.",
                    )
                continue

            if worker.offline_since is None:
                worker.offline_since = now
                continue
            offline_for = now - worker.offline_since
            if offline_for >= OFFLINE_RESTART_SEC and not worker.restart_tried:
                # Клиент жив, но связи нет — поднимаем принудительно.
                worker.restart_tried = True
                logger.warning("[%s] нет связи %d сек — перезапускаю аккаунт",
                               worker.name, int(offline_for))
                self._schedule_restart(worker.account_id)
                continue
            if not worker.offline_notified and offline_for >= OFFLINE_ALERT_SEC:
                worker.offline_notified = True
                logger.warning("[%s] нет связи с MAX уже %d сек",
                               worker.name, int(offline_for))
                await self._notify_owner(
                    worker,
                    f"🔴 Аккаунт «{worker.name}» потерял связь с MAX "
                    f"{int(offline_for) // 60} мин назад. Переподключаемся; "
                    "если не восстановится — попробуй /relogin.",
                )

    def _schedule_restart(self, account_id: int) -> None:
        task = asyncio.create_task(
            self._restart_account(account_id, announce=False),
            name=f"watchdog-restart-{account_id}",
        )
        self._followups.add(task)
        task.add_done_callback(self._followups.discard)

    async def _notify_owner(self, worker: Account, text: str) -> None:
        try:
            await self.bot.send_message(worker.owner_tg_id, text)
        except Exception:
            logger.debug("Не доставить уведомление владельцу %s",
                         worker.owner_tg_id, exc_info=True)

    async def _backup_loop(self) -> None:
        hours = self.config.backup_interval
        if hours <= 0:
            return
        while True:
            await asyncio.sleep(hours * 3600)
            try:
                path = await self._backup_now()
                logger.info("Авто-бэкап создан: %s", path)
            except Exception:
                logger.exception("Авто-бэкап не удался")

    async def _on_phone(self, message: TgMessage) -> None:
        tg = message.from_user.id
        phone = (message.text or "").strip().replace(" ", "")
        if not PHONE_RE.match(phone):
            await message.reply(
                "Не похоже на номер. Формат: +79991234567. Попробуй ещё раз "
                "или /add заново."
            )
            return
        # Один номер — один раз: два userbot'а на один MAX-аккаунт ведут к
        # сбросу сессий со стороны MAX (антифрод «два устройства»).
        existing = await self.registry.get_by_phone(phone)
        if existing is not None:
            await self._clear_conv(tg)
            if existing["owner_tg_id"] == tg:
                await message.reply(
                    f"У тебя уже есть аккаунт с этим номером — "
                    f"#{existing['id']} «{existing['name']}». "
                    f"Удалить: /remove {existing['id']}"
                )
            else:
                await message.reply(
                    "Этот номер уже подключён к боту. Один номер — один раз."
                )
            return
        # Админ добавляет себе — без одобрения.
        if tg in self.admin_ids:
            await self._begin_login(tg, phone)
            return
        if not self.admin_ids:
            await self._clear_conv(tg)
            await message.reply(
                "Регистрация сейчас недоступна — не настроен администратор."
            )
            return

        # Иначе — заявка на одобрение админу.
        self._req_counter += 1
        req_id = self._req_counter
        self.pending_reqs[req_id] = {"requester": tg, "phone": phone}
        await self._set_conv(tg, Conv(step="waiting"), phone=phone)
        await message.answer(
            "⏳ Заявка отправлена администратору. Как одобрит — пришлю запрос "
            "кода из SMS."
        )
        u = message.from_user
        who = f"@{u.username}" if u.username else (u.full_name or f"id {tg}")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="✅ Одобрить", callback_data=f"approve:{req_id}"
            ),
            InlineKeyboardButton(
                text="❌ Отклонить", callback_data=f"deny:{req_id}"
            ),
        ]])
        for admin in self.admin_ids:
            try:
                await self.bot.send_message(
                    admin,
                    "🆕 Запрос на добавление MAX-аккаунта\n"
                    f"От: {who} (tg id {tg})\n"
                    f"Телефон: {phone}",
                    reply_markup=kb,
                )
            except Exception:
                logger.debug("Не доставить заявку админу %s", admin)

    async def _begin_login(self, requester_tg: int, phone: str) -> None:
        """Создаёт аккаунт и запускает вход (после одобрения или для админа)."""
        name = f"MAX …{phone[-4:]}"
        account_id = await self.registry.add(
            requester_tg, name, phone, status="login"
        )
        await self._set_conv(
            requester_tg, Conv(step="login", account_id=account_id), phone=phone
        )
        self.pending_announce.add(account_id)
        await self.bot.send_message(
            requester_tg,
            "📲 Запускаю вход в MAX. Сейчас придёт SMS — пришли мне код сюда.",
        )
        await self._start_account(account_id)

    async def _handle_newchat(self, cb: CallbackQuery) -> None:
        action, _, rid = (cb.data or "").partition(":")
        req = self.pending_chats.pop(int(rid), None) if rid.isdigit() else None
        if req is None:
            await cb.answer("Запрос уже обработан или устарел.")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        worker = self.workers.get(req["account_id"])
        if action == "newchat_cancel":
            try:
                await cb.message.edit_text("❌ Создание чата отменено.")
            except Exception:
                pass
            await cb.answer("Отменено")
            return

        # Подтверждено — отправляем сообщение и создаём тему.
        await cb.answer("Создаю чат…")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        if worker is None:
            await cb.message.edit_text("⚠️ Аккаунт недоступен.")
            return

        max_chat_id = req["max_chat_id"]
        send_text = req["send_text"]
        name = req["name"]

        try:
            sent = await worker.client.send_message(chat_id=max_chat_id, text=send_text)
        except ApiError as e:
            reason = (
                getattr(e, "localized_message", None)
                or getattr(e, "message", None) or str(e)
            )
            await cb.message.edit_text(f"⚠️ MAX не принял сообщение: {reason}")
            return

        thread = await worker._ensure_thread(max_chat_id, None)
        if thread is None:
            await cb.message.edit_text("⚠️ Сообщение отправлено, но тему создать не удалось.")
            return

        if sent is not None and getattr(sent, "id", None) is not None:
            await worker.storage.remember_msg(
                max_chat_id, sent.id, worker.group_id, 0, "user",
            )

        group_id = worker.group_id
        topic_url = topic_link(group_id, thread)
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="💬 Открыть тему", url=topic_url)
        ]]) if topic_url else None
        await cb.message.edit_text(
            f"✅ Чат с «{name}» создан!\n"
            f"Первое сообщение: «{send_text}»",
            reply_markup=kb,
        )
        logger.info(
            "[%s] Инициирован новый чат MAX %s -> тема %s",
            worker.name, max_chat_id, thread,
        )

    async def _handle_leave(self, cb: CallbackQuery) -> None:
        action, _, rid = (cb.data or "").partition(":")
        req = self.pending_leaves.pop(int(rid), None) if rid.isdigit() else None
        if req is None:
            await cb.answer("Запрос уже обработан или устарел.")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        if action == "leavechat_cancel":
            try:
                await cb.message.edit_text("❌ Выход отменён.")
            except Exception:
                pass
            await cb.answer("Отменено")
            return

        await cb.answer("Выхожу…")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        worker = self.workers.get(req["account_id"])
        if worker is None:
            await cb.message.edit_text("⚠️ Аккаунт недоступен.")
            return

        max_chat_id = req["max_chat_id"]
        thread_id = req["thread_id"]
        title = req["title"]
        chat_type = req["chat_type"]
        type_label = "канал" if chat_type == "CHANNEL" else "группа"
        group_id = worker.group_id

        try:
            if chat_type == "CHANNEL":
                await worker.client.leave_channel(max_chat_id)
            else:
                await worker.client.leave_group(max_chat_id)
        except Exception as e:
            await cb.message.edit_text(f"⚠️ Не удалось выйти: {e}")
            return

        # Чистим маппинг темы.
        await worker.storage.clear_topic(max_chat_id)

        # Закрываем тему в Telegram.
        if group_id is not None:
            try:
                await self.bot.close_forum_topic(group_id, thread_id)
            except Exception:
                logger.debug("Не удалось закрыть тему %s", thread_id, exc_info=True)

        await cb.message.edit_text(
            f"✅ Вышел из {type_label}а «{title}». Тема закрыта."
        )
        logger.info(
            "[%s] Вышел из %s «%s» (max_chat_id=%s)",
            worker.name, type_label, title, max_chat_id,
        )

    async def _handle_join(self, cb: CallbackQuery) -> None:
        action, _, rid = (cb.data or "").partition(":")
        req = self.pending_joins.pop(int(rid), None) if rid.isdigit() else None
        if req is None:
            await cb.answer("Запрос уже обработан или устарел.")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        if action == "joinmax_cancel":
            try:
                await cb.message.edit_text("❌ Вступление отменено.")
            except Exception:
                pass
            await cb.answer("Отменено")
            return

        await cb.answer("Вступаю…")
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        worker = self.workers.get(req["account_id"])
        if worker is None:
            await cb.message.edit_text("⚠️ Аккаунт недоступен.")
            return

        link = req["link"]
        title = req["title"]
        chat_type = req["chat_type"]

        try:
            if chat_type == "CHANNEL":
                chat = await worker.client.join_channel(link)
            else:
                chat = await worker.client.join_group(link)
        except Exception as e:
            await cb.message.edit_text(f"⚠️ Не удалось вступить: {e}")
            return

        joined_title = (
            getattr(chat, "title", None) or title
            if chat is not None else title
        )
        type_label = "канал" if chat_type == "CHANNEL" else "группа"
        await cb.message.edit_text(
            f"✅ Вступил в {type_label} «{joined_title}»!\n\n"
            "Сообщения появятся новой темой как только придут."
        )
        logger.info(
            "[%s] Вступил в %s «%s» по ссылке %s",
            worker.name, type_label, joined_title, link,
        )

    def remember_cb(self, data: dict) -> int:
        """Запоминает кнопку MAX и возвращает короткий id для callback_data."""
        self._cb_counter += 1
        cb_id = self._cb_counter
        self.pending_cb[cb_id] = data
        # Кнопки копятся за всё время работы — держим только свежие.
        if len(self.pending_cb) > 3000:
            for stale in sorted(self.pending_cb)[:1000]:
                self.pending_cb.pop(stale, None)
        return cb_id

    async def _handle_maxcb(self, cb: CallbackQuery) -> None:
        """Нажатие на кнопку бота MAX, проброшенную в Telegram."""
        _, _, rid = (cb.data or "").partition(":")
        req = self.pending_cb.get(int(rid)) if rid.isdigit() else None
        if req is None:
            await cb.answer(
                "Кнопка устарела — попроси бота прислать меню заново.",
                show_alert=True,
            )
            return
        worker = self.workers.get(req["account_id"])
        if worker is None:
            await cb.answer("Аккаунт недоступен.", show_alert=True)
            return
        if cb.from_user.id != worker.owner_tg_id:
            await cb.answer("Это не твой аккаунт.", show_alert=True)
            return

        error = await worker.press_max_button(
            req["chat_id"], req["message_id"], req["payload"], req.get("callback_id"),
        )
        if error is None:
            await cb.answer(f"▶️ {req['text']}")
        else:
            await cb.answer(f"⚠️ Не нажалось: {error}", show_alert=True)

    async def _handle_btn(self, cb: CallbackQuery) -> None:
        """Кнопки в личке: btn:add, btn:accounts, btn:remove:N, btn:relogin:N."""
        parts = (cb.data or "").split(":")
        tg = cb.from_user.id
        action = parts[1] if len(parts) > 1 else ""

        if action == "add":
            await cb.answer()
            if await self.registry.is_banned(tg):
                await cb.message.answer("🚫 Доступ к боту ограничен.")
                return
            reason = await self._check_add_quota(tg)
            if reason:
                await cb.message.answer(reason)
                return
            await self._set_conv(tg, Conv(step="phone"))
            await cb.message.answer(
                "Пришли номер телефона MAX в международном формате, например +79991234567"
            )

        elif action == "accounts":
            await cb.answer()
            await self._send_accounts_list(tg, cb=cb)

        elif action == "help":
            await cb.answer()
            help_text = (
                "📖 <b>Инструкция по командам</b>\n"
                "\n"
                "<b>━━ Личка с ботом ━━</b>\n"
                "/start — главное меню с кнопками\n"
                "/add — добавить аккаунт MAX (телефон + код)\n"
                "/accounts — список твоих аккаунтов\n"
                "/remove — удалить аккаунт MAX\n"
                "/relogin — повторная авторизация аккаунта\n"
                "/setproxy — задать прокси для аккаунта\n"
                "/muted — список замьюченных чатов\n"
                "\n"
                "<b>━━ Тема «General» в группе ━━</b>\n"
                "📱 Отправь номер телефона (+79…), username (@user) или ссылку "
                "https://max.ru/username → найдёт пользователя или бота в MAX и предложит открыть чат\n"
                "🔗 Отправь ссылку на MAX-канал/группу → предложит вступить\n"
                "/dm @username — написать пользователю напрямую по username\n"
                "/leave — выбрать чат/канал и покинуть его\n"
                "\n"
                "<b>━━ Тема отдельного чата ━━</b>\n"
                "✉️ Просто пиши — сообщения уходят в MAX\n"
                "/mute — заглушить уведомления из этого чата\n"
                "/unmute — включить уведомления обратно\n"
                "/leave — покинуть этот чат/канал в MAX\n"
                "/profile — показать профиль собеседника\n"
                "/dm @username — написать другому пользователю MAX\n"
                "  (ответь реплаем на сообщение — откроет чат с его автором)\n"
                "\n"
                "🤖 <b>Чаты с ботами MAX</b>\n"
                "Кнопки бота приходят прямо в тему — жми их как обычные.\n"
                "Команды (/start и любые другие) уходят боту в MAX.\n"
                "Если команда совпала с командой моста (например /leave), "
                "поставь двойной слэш: <code>//leave</code>\n"
            )
            await cb.message.answer(help_text, parse_mode="HTML")

        elif action == "remove" and len(parts) > 2 and parts[2].isdigit():
            account_id = int(parts[2])
            acc = await self.registry.get(account_id)
            if acc is None or acc["owner_tg_id"] != tg:
                await cb.answer("Нет такого аккаунта.", show_alert=True)
                return
            name = acc["name"]
            await cb.answer(f"Удаляю «{name}»…")
            await self._cleanup_account(account_id, delete=True)
            try:
                await cb.message.edit_text(
                    f"🗑 Аккаунт #{account_id} «{name}» удалён.",
                    reply_markup=None,
                )
            except Exception:
                pass
            await self._send_accounts_list(tg, cb=cb)

        elif action == "startlogin" and len(parts) > 2:
            phone = parts[2]
            conv = self.conv.get(tg)
            if conv is None or conv.step != "approved":
                await cb.answer("Эта кнопка уже не активна.", show_alert=True)
                return
            await cb.answer("Запускаю вход…")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await self._begin_login(tg, phone)

        elif action == "relogin" and len(parts) > 2 and parts[2].isdigit():
            account_id = int(parts[2])
            acc = await self.registry.get(account_id)
            if acc is None or acc["owner_tg_id"] != tg:
                await cb.answer("Нет такого аккаунта.", show_alert=True)
                return
            wait = self._cmd_cooldown(tg, "restart", 15)
            if wait:
                await cb.answer(f"Слишком часто. Подожди {wait} сек.", show_alert=True)
                return
            await cb.answer("Перезапускаю…")
            await self._restart_account(account_id, announce=True)

        elif action == "resession" and len(parts) > 2 and parts[2].isdigit():
            account_id = int(parts[2])
            acc = await self.registry.get(account_id)
            if acc is None or acc["owner_tg_id"] != tg:
                await cb.answer("Нет такого аккаунта.", show_alert=True)
                return
            await cb.answer("Запрашиваю новый вход…")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await cb.message.answer(
                "📲 Запускаю вход в MAX. Сейчас придёт SMS — пришли код сюда."
            )
            await self._reset_session(account_id)

        elif action in ("proxy_sub", "proxy_unsub"):
            await cb.answer()
            await self._proxy_toggle(tg, cb, subscribe=(action == "proxy_sub"))

        else:
            await cb.answer()

    def _proxy_link(self) -> str | None:
        """Последняя ссылка на прокси от скрипта ротации.

        Берём либо файл с одной ссылкой, либо копию конфига mtproxy —
        что из этого положат рядом с базами.
        """
        for name in ("proxy_link.txt", "mtproto_config.txt"):
            path = os.path.join(self.config.work_dir, name)
            try:
                with open(path) as f:
                    content = f.read()
            except OSError:
                continue
            link = parse_proxy_link(content)
            if link:
                return link
        logger.debug("Ссылка на прокси не найдена в %s", self.config.work_dir)
        return None

    async def _proxy_toggle(self, tg: int, cb, subscribe: bool) -> None:
        subs_file = os.path.join(self.config.work_dir, "proxy_subscribers.txt")
        try:
            with open(subs_file) as f:
                lines = {line.strip() for line in f if line.strip()}
        except FileNotFoundError:
            lines = set()
        tg_str = str(tg)
        if subscribe:
            lines.add(tg_str)
            link = self._proxy_link()
            if link:
                # tg:// кликается не во всех клиентах — даём и https-вариант.
                web = tg_proxy_web_link(link)
                lines_out = ["\u2705 Подписан!", "", "Текущая ссылка:", link]
                if web:
                    lines_out += ["", "Если не открылась, нажми эту:", web]
                lines_out += ["", "Новая придёт автоматически при обновлении."]
                msg = "\n".join(lines_out)
            else:
                msg = (
                    "\u2705 Подписан! Ссылка придёт автоматически при "
                    "обновлении прокси."
                )
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="\U0001f515 Отписаться", callback_data="btn:proxy_unsub"),
            ]])
        else:
            lines.discard(tg_str)
            msg = "Ты отписан от обновлений прокси."
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="\U0001f4e1 Подписаться снова", callback_data="btn:proxy_sub"),
            ]])
        try:
            with open(subs_file, "w") as f:
                # Каждый id — со своим переводом строки: без него `while read`
                # во внешнем скрипте ротации пропускает последнюю запись.
                f.write("".join(f"{line}\n" for line in sorted(lines)))
        except Exception as e:
            await cb.message.answer(f"⚠️ Ошибка: {e}")
            return
        await cb.message.answer(msg, reply_markup=kb)

    async def _handle_adm(self, cb: CallbackQuery) -> None:
        """Кнопки админ-панели: adm:list, adm:banned, adm:backup, adm:stop:N, adm:start:N, adm:remove:N."""
        if cb.from_user.id not in self.admin_ids:
            await cb.answer("Нет доступа.", show_alert=True)
            return
        parts = (cb.data or "").split(":")
        action = parts[1] if len(parts) > 1 else ""

        if action == "list":
            await cb.answer()
            await self._admin_list(cb.message)

        elif action == "banned":
            await cb.answer()
            ids = await self.registry.list_bans()
            if not ids:
                await cb.message.answer("Забаненных нет.")
            else:
                await cb.message.answer("🚫 Забанены:\n" + "\n".join(str(i) for i in ids))

        elif action == "backup":
            await cb.answer("Делаю бэкап…")
            await cb.message.answer("📦 Делаю бэкап…")
            try:
                path = await self._backup_now()
            except Exception as e:
                await cb.message.answer(f"❌ Бэкап не удался: {e}")
                return
            size = os.path.getsize(path)
            if size <= self.config.upload_limit:
                await cb.message.answer_document(
                    FSInputFile(path), caption=f"📦 Бэкап ({size // 1024} КБ)"
                )
            else:
                await cb.message.answer(
                    f"✅ Бэкап на сервере:\n{path}\n({size // 1024 // 1024} МБ)"
                )

        elif action in ("stop", "start", "remove") and len(parts) > 2 and parts[2].isdigit():
            account_id = int(parts[2])
            await cb.answer(f"{action} #{account_id}…")
            await self._admin_action(cb.message, action, account_id)

        elif action == "restore_cancel":
            self._pending_restore = None
            await cb.answer("Отменено")
            try:
                await cb.message.edit_text("❌ Восстановление отменено.")
            except Exception:
                pass

        elif action == "restore_confirm":
            req = self._pending_restore
            self._pending_restore = None
            if req is None or req.get("admin_tg") != cb.from_user.id:
                await cb.answer("Запрос устарел или не для тебя.", show_alert=True)
                return
            await cb.answer("Восстанавливаю…")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await cb.message.answer("📥 Скачиваю бэкап…")
            try:
                await self._do_restore(cb.message, req["file_id"], req["fname"])
            except Exception as e:
                logger.exception("Восстановление не удалось")
                await cb.message.answer(f"❌ Ошибка восстановления: {e}")

        else:
            await cb.answer()

    async def _handle_acc(self, cb: CallbackQuery) -> None:
        """Кнопки в группе аккаунта: acc:mute/unmute/leave_pick:ACCID:CHATID."""
        parts = (cb.data or "").split(":")
        if len(parts) < 4:
            await cb.answer()
            return
        action = parts[1]
        account_id = int(parts[2]) if parts[2].isdigit() else None
        max_chat_id = int(parts[3]) if parts[3].isdigit() else None
        if account_id is None or max_chat_id is None:
            await cb.answer()
            return

        worker = self.workers.get(account_id)
        if worker is None or cb.from_user.id != worker.owner_tg_id:
            await cb.answer("Нет доступа.", show_alert=True)
            return

        if action == "profile":
            # max_chat_id здесь — это user_id собеседника
            user_id = max_chat_id
            await cb.answer()
            try:
                user = await worker.client.get_user(user_id)
            except Exception:
                user = None
            name = worker._label_for(user, user_id) if user else f"ID {user_id}"
            my_id = worker._my_id()
            chat_id = (my_id ^ user_id) if my_id else user_id
            lines = [f"👤 <b>{name}</b>"]
            if user:
                link = getattr(user, "link", None)
                if link:
                    lines.append(f"🔗 @{link}" if "/" not in link else f"🔗 {link}")
                phone = getattr(user, "phone", None)
                if phone:
                    lines.append(f"📞 +{phone}")
                desc = getattr(user, "description", None)
                if desc:
                    lines.append(f"\n{desc}")
            text = "\n".join(lines)
            avatar = await worker._get_user_avatar(user, chat_id)
            if avatar:
                await cb.message.answer_photo(
                    BufferedInputFile(avatar, filename="avatar.jpg"),
                    caption=text, parse_mode="HTML",
                )
            else:
                await cb.message.answer(text, parse_mode="HTML")
            return

        if action == "leave_pick":
            # Показываем подтверждение выхода из выбранного чата
            await cb.answer()
            title = await worker._chat_title_by_id(max_chat_id)
            chat = await worker._get_chat(max_chat_id)
            chat_type = str(getattr(chat, "type", "") or "").upper()
            type_label = "канал" if chat_type == "CHANNEL" else "группа"

            self._req_counter += 1
            req_id = self._req_counter
            thread_id = await worker.storage.get_topic(max_chat_id)
            self.pending_leaves[req_id] = {
                "account_id": account_id,
                "max_chat_id": max_chat_id,
                "thread_id": thread_id,
                "title": title,
                "chat_type": chat_type,
            }
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=f"✅ Выйти из «{title}»",
                    callback_data=f"leavechat_ok:{req_id}",
                ),
                InlineKeyboardButton(
                    text="❌ Отмена",
                    callback_data=f"leavechat_cancel:{req_id}",
                ),
            ]])
            try:
                await cb.message.edit_text(
                    f"⚠️ Выйти из {type_label}а «{title}»?\n\n"
                    "Тема в Telegram будет закрыта, история останется.",
                    reply_markup=kb,
                )
            except Exception:
                pass
            return

        muted = action == "mute"
        await worker.storage.set_muted(max_chat_id, muted)
        title = await worker._chat_title_by_id(max_chat_id)
        if muted:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🔔 Включить уведомления",
                    callback_data=f"acc:unmute:{account_id}:{max_chat_id}",
                )
            ]])
            text = f"🔕 Чат «{title}» — без звука."
        else:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🔕 Заглушить",
                    callback_data=f"acc:mute:{account_id}:{max_chat_id}",
                )
            ]])
            text = f"🔔 Чат «{title}» — со звуком."
        await cb.answer()
        try:
            await cb.message.edit_text(text, reply_markup=kb)
        except Exception:
            await cb.message.answer(text, reply_markup=kb)

    async def _handle_approval(self, cb: CallbackQuery) -> None:
        if cb.from_user.id not in self.admin_ids:
            await cb.answer("Это не для тебя.", show_alert=True)
            return
        action, _, rid = (cb.data or "").partition(":")
        req = self.pending_reqs.pop(int(rid), None) if rid.isdigit() else None
        if req is None:
            await cb.answer("Заявка уже обработана или устарела.")
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            return
        requester = req["requester"]
        phone = req["phone"]
        base = cb.message.text or "Заявка"
        if action == "approve":
            try:
                await cb.message.edit_text(base + "\n\n✅ Одобрено")
            except Exception:
                pass
            await cb.answer("Одобрено")
            await self._set_conv(requester, Conv(step="approved"), phone=phone)
            kb_user = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="📲 Получить SMS-код",
                    callback_data=f"btn:startlogin:{phone}",
                ),
            ]])
            try:
                await self.bot.send_message(
                    requester,
                    "✅ Заявка одобрена!\n\n"
                    "Нажми кнопку ниже, когда будешь готов получить SMS-код "
                    "(код действует ~2 минуты, поэтому не торопись).",
                    reply_markup=kb_user,
                )
            except Exception:
                pass
        else:
            await self._clear_conv(requester)
            try:
                await cb.message.edit_text(base + "\n\n❌ Отклонено")
            except Exception:
                pass
            await cb.answer("Отклонено")
            try:
                await self.bot.send_message(
                    requester, "❌ Заявка на добавление аккаунта отклонена."
                )
            except Exception:
                pass

    # ── запуск ────────────────────────────────────────────────────────────

    async def _migrate_legacy(self) -> None:
        """Импорт старого single-аккаунта из .env, если реестр пуст."""
        if await self.registry.list_all():
            return
        c = self.config
        if not (c.legacy_phone and c.legacy_owner_id):
            return
        session_path = os.path.join(c.work_dir, c.legacy_session)
        if not os.path.exists(session_path):
            return
        await self.registry.add(
            c.legacy_owner_id, "default", c.legacy_phone,
            group_id=c.legacy_group_id, session=c.legacy_session,
            mapping_db=c.legacy_mapping_db, proxy=c.legacy_proxy,
            status="active",
        )
        logger.info("Импортирован аккаунт из .env (single -> мультитенант).")

    async def run(self) -> None:
        self.http = aiohttp.ClientSession()
        self.registry = await Registry.create(self.config.registry_db)
        self._secure_work_dir()
        self._clean_tmp_dir()
        await self._migrate_legacy()
        if self.downloads:
            await self.downloads.start()

        for acc in await self.registry.list_all():
            await self._start_account(acc["id"])
        logger.info("Поднято аккаунтов: %d", len(self.workers))
        await self._resume_convs()

        backup_task = asyncio.create_task(self._backup_loop(), name="backup")
        watchdog_task = asyncio.create_task(self._watchdog(), name="watchdog")

        try:
            # allowed_updates с message_reaction — иначе Telegram не шлёт
            # события реакций (нужны для TG -> MAX).
            await self.dp.start_polling(
                self.bot,
                allowed_updates=self.dp.resolve_used_update_types(),
            )
        finally:
            backup_task.cancel()
            watchdog_task.cancel()
            background = [*self._revive_tasks.values(), *self._followups]
            for task in [*self.tasks.values(), *background]:
                task.cancel()
            await asyncio.gather(
                backup_task, watchdog_task, *self.tasks.values(), *background,
                return_exceptions=True,
            )
            await self.http.close()
            for worker in self.workers.values():
                try:
                    await worker.storage.close()
                except Exception:
                    pass
            await self.registry.close()
            await self.bot.session.close()
            if self.downloads:
                await self.downloads.runner.cleanup()


async def main() -> None:
    # Сессии MAX дают полный доступ к аккаунту пользователя, а базы содержат
    # переписку: всё, что создаст процесс, должно быть доступно только ему.
    os.umask(0o077)
    config = Config.load()
    logger.info("Запуск мультитенантного моста MAX <-> Telegram…")
    manager = Manager(config)
    await manager.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Остановлено.")
