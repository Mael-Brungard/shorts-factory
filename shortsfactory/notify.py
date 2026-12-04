"""Alertes de panne / de pause par webhook (Discord, Slack et compatibles)."""
from __future__ import annotations

from collections.abc import Callable

import httpx

from .config import Settings
from .util import log


class Notifier:
    def __init__(self, provider: Callable[[], Settings]):
        self._provider = provider

    def send(self, text: str) -> None:
        url = self._provider().alert_webhook_url
        log.warning("ALERTE : %s", text)
        if not url:
            return
        try:  # `content` pour Discord, `text` pour Slack
            httpx.post(url, json={"content": text, "text": text}, timeout=10.0)
        except httpx.HTTPError as e:
            log.error("envoi de l'alerte impossible : %s", e)
