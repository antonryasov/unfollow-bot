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
from instagrapi import config as _ig_config
from instagrapi.exceptions import (
    BadPassword,
    ChallengeRequired,
    ClientError,
    ClientNeedsUpgradeError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    TwoFactorRequired,
    UnknownError,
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

# ------------------------------------------------------------------ версия приложения
# Instagram требует «актуальную» версию Android-приложения; со старой отвечает
# "Your version of Instagram is out of date". Значения ниже — свежие на момент
# сборки; при необходимости обновите их (см. README) или задайте переменными
# окружения IG_APP_VERSION / IG_VERSION_CODE / IG_BLOKS_VERSION_ID.
DEFAULT_IG_APP = {
    "app_version": "449.0.0.52.84",
    "version_code": "1079242191",
    "bloks_versioning_id": (
        "799db3e387d7a21a19c72918b8698b6cd28a1516ade363792c100ed45a0f9f0b"
    ),
}


def _version_tuple(value):
    try:
        return tuple(int(part) for part in str(value).split("."))
    except ValueError:
        return (0,)


def _resolve_app_settings():
    """Более новая версия из двух: нашей конфигурации или встроенной в пакет."""
    app = dict(DEFAULT_IG_APP)
    for env_key, app_key in (
        ("IG_APP_VERSION", "app_version"),
        ("IG_VERSION_CODE", "version_code"),
        ("IG_BLOKS_VERSION_ID", "bloks_versioning_id"),
    ):
        value = os.environ.get(env_key, "").strip()
        if value:
            app[app_key] = value
    bundled_version = getattr(_ig_config, "DEFAULT_APP_VERSION", "")
    bundled = (_ig_config.APP_SETTINGS or {}).get(bundled_version) or {}
    if bundled and _version_tuple(bundled_version) > _version_tuple(app["app_version"]):
        return dict(bundled)
    return app


IG_APP = _resolve_app_settings()
# подменяем конфиг пакета, чтобы новые клиенты сразу использовали актуальную версию
_ig_config.DEFAULT_APP_VERSION = IG_APP["app_version"]
_ig_config.APP_SETTINGS[IG_APP["app_version"]] = dict(IG_APP)


class TwoFactorNeeded(Exception):
    """Instagram запросил код двухфакторной аутентификации."""


class ChallengeNeeded(Exception):
    """Instagram запросил подтверждение входа (challenge / checkpoint)."""


class LoginFailed(Exception):
    """Не удалось войти."""


VERSION_GATE_HELP = (
    "Instagram отклонил вход: «Your version of Instagram is out of date».\n"
    "Это гейт на стороне Instagram (часто для IP серверов/облака) — пароль тут ни при чём.\n"
    "Рабочее решение — вход по sessionid из браузера (обходит гейт полностью):\n"
    "1. Откройте instagram.com в браузере на компьютере (где вы залогинены).\n"
    "2. F12 → Application → Cookies → https://www.instagram.com.\n"
    "3. Найдите cookie «sessionid», скопируйте её значение.\n"
    "4. В боте: «🔑 Вход в Instagram» → «🍪 Войти по sessionid» → вставьте значение.\n"
    "Подробнее — в README, раздел «Вход по sessionid»."
)


class SafeClient(_BaseClient):
    """Клиент instagrapi с понятными ошибками входа."""

    def password_publickeys(self):
        """Ключ шифрования пароля.

        Стандартная реализация может падать с невнятными ошибками
        (TypeError/ClientError), если Instagram не отдал ключ. Пробуем
        официальный метод, затем запасной путь и выдаём понятную ошибку.
        """
        try:
            return super().password_publickeys()
        except Exception as first_error:  # noqa: BLE001
            fallback = self._password_publickeys_fallback()
            if fallback:
                return fallback
            log.warning("Не удалось получить ключ шифрования", exc_info=first_error)
            raise LoginFailed(
                "Instagram не выдал ключ для шифрования пароля.\n"
                "Что сделать:\n"
                "1. Попробуйте снова через 15–30 минут.\n"
                "2. Откройте Instagram с телефона и подтвердите вход, если просит.\n"
                "3. При постоянных ошибках запустите бота на домашнем ПК "
                "(инструкция в README) — с домашнего IP Instagram отвечает стабильнее."
            ) from first_error

    def _password_publickeys_fallback(self):
        """Запасной путь: ключ приходит в заголовках launcher/sync (мобильный UA)."""
        endpoints = [
            ("POST", "https://i.instagram.com/api/v1/launcher/sync/", "server_config_retrieval=1"),
            ("GET", "https://i.instagram.com/api/v1/qe/sync/", None),
        ]
        headers = {"User-Agent": self.user_agent}
        for method, url, data in endpoints:
            try:
                if method == "POST":
                    resp = self.public.post(url, data=data, headers=headers)
                else:
                    resp = self.public.get(url, headers=headers)
            except Exception:  # noqa: BLE001
                continue
            key_id = resp.headers.get("ig-set-password-encryption-key-id")
            pub_key = resp.headers.get("ig-set-password-encryption-pub-key")
            if key_id and pub_key:
                try:
                    return int(key_id), pub_key
                except (TypeError, ValueError):
                    return None
        return None


class InstagramService:
    def __init__(self, session_path):
        self.session_path = session_path
        self.cl = None
        self.logged_in = False
        self.username = None

    def _apply_app_version(self, cl):
        """Гарантированно выставить актуальную версию приложения и user-agent."""
        try:
            cl.set_app(dict(IG_APP))
            cl.set_user_agent()
        except Exception:  # noqa: BLE001
            log.warning("Не удалось обновить версию приложения Instagram", exc_info=True)

    def _client(self):
        cl = SafeClient()
        # небольшие случайные задержки между запросами — меньше шансов
        # попасть под временный блок
        cl.delay_range = [1, 3]
        self._apply_app_version(cl)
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
            # в старой сессии может быть устаревшая версия приложения — обновляем
            self._apply_app_version(cl)
            if password:
                cl.login(username, password)  # при валидной сессии повторной авторизации нет
            else:
                # сессия без пароля (вход по sessionid) — просто проверяем её
                cl.account_info()
            self.cl, self.logged_in, self.username = cl, True, username
            cl.dump_settings(self.session_path)
            return True
        except Exception:  # noqa: BLE001 — любой сбой сессии = обычный логин
            log.warning("Не удалось восстановить сессию", exc_info=True)
            return False

    def login_by_sessionid(self, sessionid):
        """Вход по sessionid-куке из браузера.

        Полностью обходит гейт «Your version of Instagram is out of date»,
        не требует пароля и 2FA. Бросает LoginFailed при любой ошибке.
        """
        raw = (sessionid or "").strip().strip('"').strip("'")
        # допускаем вставку вида "sessionid=VALUE; ..." или просто VALUE
        for part in raw.replace(";", " ").replace(",", " ").split():
            if part.startswith("sessionid="):
                raw = part.split("=", 1)[1].strip()
                break
        if len(raw) <= 30 or not raw[0].isdigit():
            raise LoginFailed(
                "Похоже, это не sessionid. Нужно именно значение cookie «sessionid» "
                "с сайта instagram.com (как его скопировать — в меню «Войти по sessionid»)."
            )
        cl = self._client()
        try:
            cl.login_by_sessionid(raw)
            info = cl.account_info()  # контрольная проверка сессии
        except LoginFailed:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("Ошибка входа по sessionid")
            raise LoginFailed(
                f"Не удалось войти по sessionid ({type(e).__name__}: {e}).\n"
                "Проверьте, что скопировано значение cookie «sessionid» именно с "
                "instagram.com и что в браузере вы всё ещё залогинены."
            ) from e
        self.username = getattr(info, "username", None) or cl.username
        cl.dump_settings(self.session_path)
        self.cl, self.logged_in = cl, True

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
        except (ClientNeedsUpgradeError, UnknownError) as e:
            text = str(e).lower()
            if "out of date" in text or "needs_upgrade" in text or "upgrade your app" in text:
                raise LoginFailed(VERSION_GATE_HELP) from e
            raise LoginFailed(f"{type(e).__name__}: {e}") from e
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
