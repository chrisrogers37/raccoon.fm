"""Best-effort private operator notifications. The waitlist database owns each request."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import BoundedSemaphore

import requests

logger = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="waitlist-notify")
_slots = BoundedSemaphore(20)


def _call(token, method, payload):
    # Telegram puts the bot credential in the URL. Never log provider exceptions or bodies.
    attempts = 3 if method == "sendMessage" else 1
    for attempt in range(attempts):
        try:
            response = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload,
                                     allow_redirects=False, timeout=(3, 5))
            body = response.json()
            if response.status_code == 200 and body.get("ok") is True:
                return
            if response.status_code != 429 or attempt + 1 == attempts:
                break
            # Retry only Telegram's explicit rate-limit refusal. A timeout can follow
            # a successful send, so repeating that request could send a second ping.
            delay = body.get("parameters", {}).get("retry_after")
            if type(delay) is not int or not 0 < delay <= 30:
                break
            time.sleep(delay)
        except (requests.RequestException, ValueError, AttributeError):
            break
    logger.warning("Telegram waitlist notification was not confirmed")


def _review_button(config, label):
    return {"text": label, "url": config["PUBLIC_ORIGIN"].rstrip("/") + "/ops/waitlist"}


def notify(config, entry_id, email):
    chat = config.get("WAITLIST_TELEGRAM_OPERATOR_ID", "")
    token = config.get("WAITLIST_TELEGRAM_BOT_TOKEN", "")
    if not token or not chat or not config.get("WAITLIST_TELEGRAM_WEBHOOK_SECRET"):
        return
    if not _slots.acquire(blocking=False):
        logger.warning("Telegram waitlist notification queue is full")
        return
    buttons = [_review_button(config, "Review requests")]
    if config.get("PUBLIC_ORIGIN"):
        buttons.append({"text": "Admit", "callback_data": f"raccoon-admit:{entry_id}"})
    joined = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    payload = {"chat_id": chat, "text": f"New raccoon.fm waitlist request\n{email}\n{joined}", "protect_content": True,
               "reply_markup": {"inline_keyboard": [buttons]}}

    def send():
        try:
            _call(token, "sendMessage", payload)
        finally:
            _slots.release()

    try:
        _pool.submit(send)
    except RuntimeError:
        _slots.release()
        logger.warning("Telegram waitlist notification queue is unavailable")


def answer(config, callback_id, result):
    _call(config["WAITLIST_TELEGRAM_BOT_TOKEN"], "answerCallbackQuery",
          {"callback_query_id": callback_id, "text": result})


def show_admission(config, message_id, status):
    _call(config["WAITLIST_TELEGRAM_BOT_TOKEN"], "editMessageReplyMarkup", {
        "chat_id": config["WAITLIST_TELEGRAM_OPERATOR_ID"],
        "message_id": message_id,
        "reply_markup": {"inline_keyboard": [[_review_button(config, f"✓ {status} · View waitlist")]]},
    })
