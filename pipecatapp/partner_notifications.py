"""Pluggable Household Partner notification bridges (Matrix, Discord, Telegram, Home Assistant, Desktop)."""

from __future__ import annotations

import os
import subprocess
import time
from typing import Any, Dict, List, Optional

import httpx


def build_channel_requests(
    title: str,
    message: str,
    priority: str = "normal",
    config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Constructs HTTP request specs for configured external notification channels."""
    cfg = config or {}
    reqs: List[Dict[str, Any]] = []
    text = f"[{priority.upper()}] {title}: {message}"

    discord_url = cfg.get("discord_webhook_url") or os.getenv("PARTNER_DISCORD_WEBHOOK_URL", "")
    if discord_url:
        reqs.append({"channel": "discord", "method": "POST", "url": discord_url, "json": {"content": text}})

    tg_token = cfg.get("telegram_bot_token") or os.getenv("PARTNER_TELEGRAM_BOT_TOKEN", "")
    tg_chat = cfg.get("telegram_chat_id") or os.getenv("PARTNER_TELEGRAM_CHAT_ID", "")
    if tg_token and tg_chat:
        reqs.append(
            {
                "channel": "telegram",
                "method": "POST",
                "url": f"https://api.telegram.org/bot{tg_token}/sendMessage",
                "json": {"chat_id": tg_chat, "text": text},
            }
        )

    mx_homeserver = (cfg.get("matrix_homeserver") or os.getenv("PARTNER_MATRIX_HOMESERVER", "")).rstrip("/")
    mx_room = cfg.get("matrix_room_id") or os.getenv("PARTNER_MATRIX_ROOM_ID", "")
    mx_token = cfg.get("matrix_access_token") or os.getenv("PARTNER_MATRIX_ACCESS_TOKEN", "")
    if mx_homeserver and mx_room and mx_token:
        txn = int(time.time() * 1000)
        reqs.append(
            {
                "channel": "matrix",
                "method": "PUT",
                "url": f"{mx_homeserver}/_matrix/client/v3/rooms/{mx_room}/send/m.room.message/{txn}",
                "headers": {"Authorization": f"Bearer {mx_token}"},
                "json": {"msgtype": "m.text", "body": text},
            }
        )

    ha_url = (cfg.get("ha_url") or os.getenv("HA_URL", "")).rstrip("/")
    ha_token = cfg.get("ha_token") or os.getenv("HA_TOKEN", "")
    if ha_url and ha_token:
        reqs.append(
            {
                "channel": "home_assistant",
                "method": "POST",
                "url": f"{ha_url}/api/services/notify/persistent_notification",
                "headers": {"Authorization": f"Bearer {ha_token}"},
                "json": {"title": title, "message": message},
            }
        )

    return reqs


def dispatch_partner_notifications(
    title: str,
    message: str,
    priority: str = "normal",
    config: Optional[Dict[str, Any]] = None,
    enable_desktop: bool = True,
) -> Dict[str, Any]:
    """Dispatches notifications across configured bridges without raising on transient failures."""
    delivered: List[str] = []
    errors: Dict[str, str] = {}

    if enable_desktop and priority in ("high", "urgent"):
        try:
            subprocess.run(["notify-send", title, message], timeout=2, check=False)
            delivered.append("desktop")
        except Exception as exc:
            errors["desktop"] = str(exc)

    for req in build_channel_requests(title, message, priority=priority, config=config):
        ch = req["channel"]
        try:
            with httpx.Client(timeout=4.0) as client:
                resp = client.request(
                    req["method"],
                    req["url"],
                    headers=req.get("headers"),
                    json=req.get("json"),
                )
                resp.raise_for_status()
            delivered.append(ch)
        except Exception as exc:
            errors[ch] = str(exc)

    return {"sent": bool(delivered), "channels": delivered, "errors": errors}
