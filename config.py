"""Конфигурация мультитенантного моста.

Из ``.env`` берутся только общие настройки бота. Сами MAX-аккаунты пользователи
добавляют через бота (хранятся в реестре ``registry.db``). Поля LEGACY_* нужны
лишь для одноразового импорта аккаунта из старого single-режима — чтобы при
обновлении не пришлось входить заново.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from utils import file_limits

load_dotenv()


@dataclass(frozen=True)
class Config:
    telegram_token: str
    work_dir: str
    registry_db: str
    admin_ids: list[int]
    add_cooldown: int          # сек между попытками /add
    add_per_hour: int          # макс. регистраций в час на пользователя
    max_accounts: int          # макс. аккаунтов на пользователя
    backup_dir: str
    backup_interval: int       # часы между авто-бэкапами (0 — выкл)
    backup_keep: int           # сколько последних бэкапов хранить
    backup_passphrase: str | None  # если задан — бэкапы шифруются
    # Свой Bot API server (telegram-bot-api --local): снимает лимит в 50 МБ.
    telegram_api_url: str | None
    upload_limit: int          # байт: максимум для отправки в Telegram
    download_limit: int        # байт: максимум для скачивания из Telegram

    # Для одноразовой миграции старого single-аккаунта (если реестр пуст).
    legacy_owner_id: int | None
    legacy_phone: str | None
    legacy_group_id: int | None
    legacy_session: str
    legacy_mapping_db: str
    legacy_proxy: str | None
    download_public_url: str | None = None

    @classmethod
    def load(cls) -> Config:
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN не задан в .env")

        work_dir = os.getenv("WORK_DIR", "./data").strip()
        Path(work_dir).mkdir(parents=True, exist_ok=True)

        registry_db = os.getenv(
            "REGISTRY_DB", os.path.join(work_dir, "registry.db")
        ).strip()
        Path(registry_db).parent.mkdir(parents=True, exist_ok=True)

        owner_raw = os.getenv("TELEGRAM_OWNER_ID", "").strip()
        group_raw = os.getenv("TELEGRAM_GROUP_ID", "").strip()
        legacy_owner_id = int(owner_raw) if owner_raw else None

        # Админы (одобряют регистрации). По умолчанию — владелец из .env.
        admin_raw = os.getenv("ADMIN_TG_ID", "").strip()
        if admin_raw:
            admin_ids = [
                int(x) for x in admin_raw.replace(";", ",").split(",")
                if x.strip().lstrip("-").isdigit()
            ]
        elif legacy_owner_id is not None:
            admin_ids = [legacy_owner_id]
        else:
            admin_ids = []

        def _int(name: str, default: int) -> int:
            raw = os.getenv(name, "").strip()
            return int(raw) if raw.lstrip("-").isdigit() else default

        api_url = os.getenv("TELEGRAM_API_URL", "").strip().rstrip("/") or None
        upload_limit, download_limit = file_limits(
            local_api=api_url is not None,
            override_mb=_int("MAX_FILE_MB", 0),
        )
        download_url = os.getenv("DOWNLOAD_PUBLIC_URL", "").strip().rstrip("/")
        if download_url:
            parsed = urlsplit(download_url)
            if parsed.scheme != "https" or not parsed.hostname or (
                parsed.username or parsed.password or parsed.query or parsed.fragment
            ):
                raise RuntimeError("DOWNLOAD_PUBLIC_URL должен быть публичным HTTPS-адресом")

        return cls(
            telegram_token=token,
            work_dir=work_dir,
            registry_db=registry_db,
            admin_ids=admin_ids,
            add_cooldown=_int("ADD_COOLDOWN_SEC", 30),
            add_per_hour=_int("ADD_MAX_PER_HOUR", 5),
            max_accounts=_int("MAX_ACCOUNTS_PER_USER", 5),
            backup_dir=os.getenv(
                "BACKUP_DIR", os.path.join(work_dir, "backups")
            ).strip(),
            backup_interval=_int("BACKUP_INTERVAL_HOURS", 24),
            backup_keep=_int("BACKUP_KEEP", 7),
            backup_passphrase=(os.getenv("BACKUP_PASSPHRASE", "").strip() or None),
            telegram_api_url=api_url,
            upload_limit=upload_limit,
            download_limit=download_limit,
            download_public_url=download_url or None,
            legacy_owner_id=int(owner_raw) if owner_raw else None,
            legacy_phone=(os.getenv("MAX_PHONE", "").strip() or None),
            legacy_group_id=int(group_raw) if group_raw else None,
            legacy_session=os.getenv("MAX_SESSION", "max_session.db").strip(),
            legacy_mapping_db=os.getenv(
                "MAPPING_DB", os.path.join(work_dir, "mapping.db")
            ).strip(),
            legacy_proxy=(os.getenv("MAX_PROXY", "").strip() or None),
        )
