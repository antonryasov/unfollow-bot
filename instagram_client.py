"""Обёртка над instagrapi: вход в Instagram, поиск не-взаимных, отписка.

ВАЖНО: официальный Instagram API не позволяет управлять подписками,
поэтому используется приватный API (библиотека instagrapi). Это инструмент только
для личного аккаунта владельца бота.
"""
import json
import logging
import os
import time

from instagrapi import Client as _BaseClient
from instagrapi.exceptions import (
    BadPassword,
    ChallengeRequired,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorRequired,
)

log = logging.getLogger("instagram")

__all__ = [
    "InstagramService",
    "TwoFactorNeeded",
    "ChallengeNeeded",
    "LoginFailed",
    "PleaseWaitFewMinutes",
    "FeedbackRequired",
    "LoginRequired",
]


class TwoFactorNeeded(Exception):
    """Instagram запросил код двухфакторной аутентификации."""


class ChallengeNeeded(Exception):
    """Instagram запросил подтверждение входа (challenge / checkpoint)."""


class LoginFailed(Exception):
    """Не удалось войти."""


class SafeClient(_BaseClient):
    """Клиент instagrapi с защитой от частых сбоев при входе."""

    def password_publickeys(self):
        """Ключ шифрования пароля.

        Стандартная реализация instagrapi запрашивает его через
        GET /api/v1/qe/sync/ — этот адрес больше не отдаёт ключ (HTTP 404),
        и instagrapi падает с `TypeError: int(...) not 'NoneType'`.
        Ключ приходит в заголовках ответа на POST /api/v1/launcher/sync/
        (даже если статус ответа 400 — нам нужны только заголовки).
        Проверяем несколько вариантов и делаем повторы.
        """
        endpoints = [
            ("POST", "https://i.instagram.com/api/v1/launcher/sync/", "server_config_retrieval=1"),
            ("POST", "https://i.instagram.com/api/v1/qe/sync/", "server_config_retrieval=1"),
            ("GET", "https://i.instagram.com/api/v1/qe/sync/", None),
        ]
        # ключ отдаётся только на запросы с User-Agent мобильного приложения;
        # web-сессия instagrapi (Safari) получает 403/404 без ключа
        headers = {"User-Agent": self.user_agent}
        status = None
        for attempt in range(3):
            for method, url, data in endpoints:
                if method == "POST":
                    resp = self.public.post(url, data=data, headers=headers)
                else:
                    resp = self.public.get(url, headers=headers)
                status = resp.status_code
                key_id = resp.headers.get("ig-set-password-encryption-key-id")
                pub_key = resp.headers.get("ig-set-password-encryption-pub-key")
                if key_id and pub_key:
                    try:
                        return int(key_id), pub_key
                    except (TypeError, ValueError) as e:
                        raise LoginFailed(
                            f"Instagram вернул некорректный ключ шифрования: {key_id!r}"
                        ) from e
            time.sleep(1.5 * (attempt + 1))
        raise LoginFailed(
            "Instagram не выдал ключ для шифрования пароля "
            f"(последний статус: HTTP {status}).\n"
            "Что сделать:\n"
            "1. Попробуйте снова через 15–30 минут.\n"
            "2. Откройте Instagram с телефона и подтвердите вход, если просит.\n"
            "3. Если повторяется постоянно — запустите бота на домашнем ПК "
            "(инструкция в README) — с домашнего IP Instagram обычно отвечает стабильнее."
        )


class InstagramService:
    def __init__(self, session_path):
        self.session_path = session_path
        self.cl = None
        self.logged_in = False
        self.username = None

    def _client(self):
        cl = SafeClient()
        # небольшие случайные задержки между запросами — меньше шансов
        # попасть под временный блок
        cl.delay_range = [1, 3]
        return cl

    # ------------------------------------------------------------------ вход

    def restore(self, username, password):
        """Попытка войти по сохранённой сессии (без повторного логина)."""
        if not os.path.exists(self.session_path):
            return False
        cl = self._client()
        try:
            with open(self.session_path, "r", encoding="utf-8") as fp:
                settings = json.load(fp)
            # защита от «битых» сессий: null-значения (например country_code)
            # роняют instagrapi с TypeError — отфильтровываем, пусть берёт дефолты
            settings = {k: v for k, v in settings.items() if v is not None}
            cl.set_settings(settings)
            cl.login(username, password)  # при валидной сессии повторной авторизации нет
            self.cl, self.logged_in, self.username = cl, True, username
            cl.dump_settings(self.session_path)
            return True
        except Exception:  # noqa: BLE001 — любой сбой сессии = обычный логин
            log.warning("Не удалось восстановить сессию", exc_info=True)
            return False

    def login(self, username, password, verification_code=None):
        """Полный вход. Бросает TwoFactorNeeded / ChallengeNeeded / LoginFailed."""
        cl = self._client()
        try:
            if verification_code:
                cl.login(username, password, verification_code=verification_code)
            else:
                cl.login(username, password)
        except TwoFactorRequired as e:
            raise TwoFactorNeeded() from e
        except ChallengeRequired as e:
            raise ChallengeNeeded() from e
        except BadPassword as e:
            raise LoginFailed("Неверный логин или пароль.") from e
        except LoginFailed:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("Неожиданная ошибка входа Instagram")
            raise LoginFailed(f"{type(e).__name__}: {e}") from e
        cl.dump_settings(self.session_path)
        self.cl, self.logged_in, self.username = cl, True, username

    def logout(self):
        self.cl = None
        self.logged_in = False
        self.username = None
        if os.path.exists(self.session_path):
            os.remove(self.session_path)

    # --------------------------------------------------------------- запросы

    def counts(self):
        """(подписчики, подписки)."""
        info = self.cl.user_info(self.cl.user_id)
        return info.follower_count, info.following_count

    def non_followers(self):
        """Список тех, на кого вы подписаны, но кто не подписан на вас.

        Возвращает [{'pk': '...', 'username': '...'}, ...].
        """
        me = self.cl.user_id
        followers = self.cl.user_followers(me, amount=0)   # 0 = забрать все
        following = self.cl.user_following(me, amount=0)
        follower_pks = {str(pk) for pk in followers}
        items = [
            {"pk": str(pk), "username": user.username or str(pk)}
            for pk, user in following.items()
            if str(pk) not in follower_pks
        ]
        items.sort(key=lambda x: x["username"].lower())
        return items

    def unfollow(self, pk):
        self.cl.user_unfollow(int(pk))

    def pk_by_username(self, username):
        return str(self.cl.user_id_from_username(username.strip().lstrip("@")))
