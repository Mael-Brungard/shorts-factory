"""Client ElevenLabs : synthèse avec timing par caractère, liste des voix, solde de crédits."""
from __future__ import annotations

import base64
import threading
import time
from typing import Any

import httpx

from .util import log

API_BASE = "https://api.elevenlabs.io"
OUTPUT_FORMAT = "mp3_44100_128"
MODEL_CREDIT_FACTOR = {"flash": 0.5, "turbo": 0.5}  # ces modèles consomment ~2x moins de crédits


class ElevenLabsError(RuntimeError):
    pass


class CreditsLow(ElevenLabsError):
    """Solde de crédits insuffisant : le planificateur est mis en pause plutôt que d'échouer en boucle."""


def _detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:200]
    detail = data.get("detail") if isinstance(data, dict) else data
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("status") or detail)[:300]
    if isinstance(detail, list):  # erreur de validation 422
        return "; ".join(str(d.get("msg", d)) for d in detail)[:300]
    return str(detail)[:300]


class ElevenLabsClient:
    def __init__(self, api_key: str, *, base_url: str = API_BASE, timeout: float = 90.0, transport: httpx.BaseTransport | None = None):
        if not api_key:
            raise ElevenLabsError("ELEVENLABS_API_KEY manquante")
        self._http = httpx.Client(base_url=base_url, headers={"xi-api-key": api_key}, timeout=timeout, transport=transport)
        self._credits: tuple[float, dict] | None = None
        self._lock = threading.Lock()

    # -- HTTP avec nouvelles tentatives (429 = trop de requêtes simultanées / débit ; 5xx = incident) --
    def _request(self, method: str, path: str, *, attempts: int = 4, **kw) -> httpx.Response:
        last = ""
        for attempt in range(attempts):
            try:
                r = self._http.request(method, path, **kw)
            except httpx.HTTPError as e:
                last = f"réseau : {e}"
                time.sleep(min(2**attempt, 8))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"{r.status_code} {_detail(r)}"
                wait = float(r.headers.get("retry-after", 0) or 0) or min(2 ** (attempt + 1), 20)
                log.warning("ElevenLabs %s, nouvel essai dans %.0fs (%d/%d)", last, wait, attempt + 1, attempts)
                time.sleep(wait)
                continue
            if r.status_code in (401, 403):
                raise ElevenLabsError(f"ElevenLabs a refusé la requête ({r.status_code}) : {_detail(r)}")
            if r.status_code >= 400:
                raise ElevenLabsError(f"ElevenLabs {r.status_code} : {_detail(r)}")
            return r
        raise ElevenLabsError(f"ElevenLabs indisponible après {attempts} essais ({last})")

    # -- synthèse --------------------------------------------------------------------------------
    def tts_with_timestamps(
        self,
        text: str,
        voice_id: str,
        *,
        model: str,
        stability: float,
        similarity: float,
        style: float,
        speed: float,
        language: str | None = None,
    ) -> tuple[bytes, dict | None]:
        body: dict[str, Any] = {
            "text": text,
            "model_id": model,
            "voice_settings": {
                "stability": min(max(stability, 0.0), 1.0),
                "similarity_boost": min(max(similarity, 0.0), 1.0),
                "style": min(max(style, 0.0), 1.0),
                "speed": min(max(speed, 0.7), 1.2),
            },
        }
        if language and "v2_5" in model:  # non pris en charge par les modèles multilingual_v2
            body["language_code"] = language
        r = self._request(
            "POST",
            f"/v1/text-to-speech/{voice_id}/with-timestamps",
            params={"output_format": OUTPUT_FORMAT},
            json=body,
        )
        data = r.json()
        try:
            audio = base64.b64decode(data["audio_base64"])
        except (KeyError, ValueError, TypeError) as e:
            raise ElevenLabsError("réponse ElevenLabs sans audio exploitable") from e
        return audio, data.get("alignment")

    # -- voix & crédits ----------------------------------------------------------------------------
    def voices(self, search: str = "") -> list[dict]:
        params: dict[str, Any] = {"page_size": 100}
        if search:
            params["search"] = search
        data = self._request("GET", "/v2/voices", params=params).json()
        return [
            {
                "voice_id": v["voice_id"],
                "name": v.get("name") or v["voice_id"],
                "category": v.get("category") or "",
                "preview_url": v.get("preview_url") or "",
                "labels": v.get("labels") or {},
                "description": v.get("description") or "",
            }
            for v in data.get("voices", [])
        ]

    def credits(self, max_age: float = 300.0) -> dict:
        """Solde du mois en cours (mis en cache `max_age` secondes)."""
        with self._lock:
            if self._credits and time.time() - self._credits[0] < max_age:
                return self._credits[1]
        sub = self._request("GET", "/v1/user/subscription", attempts=2).json()
        used, limit = int(sub.get("character_count", 0)), int(sub.get("character_limit", 0))
        info = {
            "tier": sub.get("tier", ""),
            "used": used,
            "limit": limit,
            "remaining": max(limit - used, 0),
            "reset_unix": sub.get("next_character_count_reset_unix"),
        }
        with self._lock:
            self._credits = (time.time(), info)
        return info

    def invalidate_credits(self) -> None:
        with self._lock:
            self._credits = None


_CLIENTS: dict[str, ElevenLabsClient] = {}
_CLIENTS_LOCK = threading.Lock()


def get_client(api_key: str) -> ElevenLabsClient:
    """Un client partagé par clé : le cache de crédits est commun à tous les workers."""
    with _CLIENTS_LOCK:
        if api_key not in _CLIENTS:
            _CLIENTS[api_key] = ElevenLabsClient(api_key)
        return _CLIENTS[api_key]


def credit_cost(chars: int, model: str) -> int:
    factor = next((f for key, f in MODEL_CREDIT_FACTOR.items() if key in model), 1.0)
    return int(chars * factor) + 1


def ensure_credits(api_key: str, model: str, chars: int, min_credits: int) -> dict | None:
    """Lève CreditsLow si le solde ne couvre pas ce short (ou passe sous la réserve). Ne bloque pas si l'API de solde est injoignable."""
    try:
        info = get_client(api_key).credits()
    except ElevenLabsError as e:
        log.warning("solde ElevenLabs illisible, on continue : %s", e)
        return None
    need = credit_cost(chars, model)
    if info["limit"] and info["remaining"] < max(need, min_credits):
        raise CreditsLow(
            f"Crédits ElevenLabs insuffisants : {info['remaining']} restants pour ce short ({need} nécessaires, "
            f"réserve {min_credits}). Recharge ou attends le renouvellement."
        )
    return info
