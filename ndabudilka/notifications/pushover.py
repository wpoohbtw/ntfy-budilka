import asyncio
import json
import logging
import re
import time

import aiohttp

from . import DeliveryError, Notification

log = logging.getLogger(__name__)
API = "https://api.pushover.net/1"


def valid_key(value: str) -> bool:
    return bool(re.fullmatch(r"[a-zA-Z0-9]{30}", value))


def push_payload(user, notification: Notification) -> dict:
    priority = notification.priority - 3
    if priority == 2 and not user["push_repeat"]:
        priority = 1
    data = {"message": notification.body[:1024], "title": notification.title[:250], "priority": priority}
    if notification.link:
        data["url"] = notification.link[:512]
    if priority == 2:
        data.update(retry=user["push_retry"], expire=user["push_expire"])
    return data


class PushoverSender:
    def __init__(self, config):
        self.config = config
        self.session = None
        self.checked = {}
        self.slots = asyncio.Semaphore(2)

    def key(self, user) -> str:
        if user["id"] == self.config.admin_id and self.config.pushover_user_key:
            return self.config.pushover_user_key
        return user["push_key"]

    async def close(self):
        if self.session:
            await self.session.close()

    async def _post(self, path, key, check=None, **params):
        token = self.config.pushover_app_token
        if not valid_key(token):
            raise DeliveryError("Администратору нужно проверить токен приложения Pushover.")
        if not valid_key(key):
            raise DeliveryError("Проверьте личный ключ Pushover.")
        async with self.slots:
            if check and not check():
                return None
            if self.session is None:
                self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
            try:
                async with self.session.post(f"{API}/{path}.json", allow_redirects=False,
                                             data={"token": token, "user": key, **params}) as response:
                    if response.status == 429:
                        raise DeliveryError("Исчерпан лимит отправки Pushover.")
                    if response.status >= 500:
                        raise DeliveryError(f"Сбой сервиса Pushover (HTTP {response.status}).")
                    result = await response.json(content_type=None)
                    if not isinstance(result, dict):
                        raise DeliveryError("Неожиданный ответ Pushover.")
                    if response.status != 200 or result.get("status") != 1:
                        if "token" in result or response.status in (401, 403):
                            raise DeliveryError("Pushover отклонил доступ. Проверьте токен приложения.")
                        if "user" in result or "device" in result:
                            raise DeliveryError("Pushover отклонил получателя. Проверьте ключ, устройства и лицензию.")
                        raise DeliveryError(f"Pushover отклонил запрос (HTTP {response.status}).")
                    return result
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                raise DeliveryError("Нет подтверждения от Pushover. Возможна повторная доставка.") from None

    async def validate(self, key: str):
        result = await self._post("users/validate", key)
        if not result.get("devices"):
            raise DeliveryError("Нет активных устройств. Проверьте приложение и лицензию Pushover.")

        self.checked[key] = time.monotonic()

    async def send(self, user, notification: Notification, check=None):
        key = self.key(user)
        # Recheck device availability on first use and after an hour of cached validation.
        if key not in self.checked or time.monotonic() - self.checked[key] >= 3600:
            await self.validate(key)
        return await self._post("messages", key, check=check, **push_payload(user, notification))


async def disable_push(db, bot, user, error):
    # Concurrent requests can fail together. Only the first transition should warn.
    uid = user["id"]
    current = db.user(uid)
    if (not current["granted"] or current["provider"] != "pushover"
            or current["push_key"] != user["push_key"]):
        return
    db.update_user(uid, provider="ntfy", push_error=str(error))
    reserve = ("Включён ntfy." if json.loads(current["destination"])
               else "ntfy не настроен. Доставка остановлена, подключите сервис через /start.")
    try:
        await bot.send_message(uid, f"⚠️ Pushover недоступен. {error}\n{reserve}\n"
                                    "Для возврата откройте /start → Pushover → Проверить и включить.",
                               request_timeout=5)
    except Exception as exc:
        log.warning("Сбой предупреждения о Pushover: %s", type(exc).__name__)
