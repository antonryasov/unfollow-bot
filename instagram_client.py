"""Обёртка над instagrapi: вход в Instagram, поиск не-взаимных, отписка.

ВАЖНО: официальный Instagram API не позволяет управлять подписками,
поэтому используется приватный API (instagrapi). Это инструмент только
для личного аккаунта владельца бота.
"""
import logging
import os

from instagrapi import Client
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


class InstagramService:
    def __init__(self, session_path):
        self.session_path = session_path
        self.cl = None
        self.logged_in = False
        self.username = None

    def _client(self):
        cl = Client()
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
            cl.load_settings(self.session_path)
            cl.login(username, password)  # при валидной сессии повторной авторизации нет
            self.cl, self.logged_in, self.username = cl, True, username
            cl.dump_settings(self.session_path)
            return True
        except Exception as e:  # noqa: BLE001 — любой сбой сессии = обычный логин
            log.warning("Не удалось восстановить сессию: %s", e)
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
        except Exception as e:  # noqa: BLE001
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
