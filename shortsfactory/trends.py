"""Détection des tendances du moment (flux RSS Google Trends) + sujets intemporels de secours."""
from __future__ import annotations

import random
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

from .models import Topic
from .util import log, to_hashtag

TRENDS_URL = "https://trends.google.com/trending/rss?geo={geo}"


@dataclass
class Trend:
    title: str
    traffic: int = 0
    published: datetime | None = None
    news: list[str] = field(default_factory=list)


def parse_traffic(s: str | None) -> int:
    """'50K+' -> 50000 ; '2M+' -> 2000000 ; '5,000+' -> 5000 ; None -> 0."""
    if not s:
        return 0
    m = re.search(r"([\d][\d\s.,]*)\s*([KkMm]?)", s)
    if not m:
        return 0
    num = float(m.group(1).replace(" ", "").replace(",", "").replace(" ", "") or 0)
    mult = {"k": 1_000, "m": 1_000_000}.get(m.group(2).lower(), 1)
    return int(num * mult)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_feed(xml_text: str) -> list[Trend]:
    root = ET.fromstring(xml_text)
    trends: list[Trend] = []
    for item in root.iter("item"):
        t = Trend(title="")
        for child in item:
            name = _local(child.tag)
            if name == "title":
                t.title = (child.text or "").strip()
            elif name == "approx_traffic":
                t.traffic = parse_traffic(child.text)
            elif name == "pubDate" and child.text:
                try:
                    t.published = parsedate_to_datetime(child.text)
                except (TypeError, ValueError):
                    pass
            elif name == "news_item":
                for sub in child:
                    if _local(sub.tag) == "news_item_title" and sub.text:
                        t.news.append(sub.text.strip())
        if t.title:
            trends.append(t)
    return trends


def fetch_trends(geo: str, timeout: float = 20.0) -> list[Trend]:
    url = TRENDS_URL.format(geo=geo)
    r = httpx.get(url, timeout=timeout, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return parse_feed(r.text)


def is_blocked(text: str, blocked: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(k and k in low for k in blocked)


def topic_from_trend(t: Trend) -> Topic:
    tag = to_hashtag(t.title)
    return Topic(
        kind="trend",
        title=t.title,
        context=" | ".join(t.news[:3]),
        traffic=t.traffic,
        hashtag=tag if 2 <= len(tag) <= 28 else "",
    )


def select_fresh_trends(
    trends: list[Trend],
    *,
    blocked: tuple[str, ...],
    max_age_hours: int,
    now: datetime | None = None,
    limit: int = 8,
) -> list[Topic]:
    """Garde les tendances récentes et non sensibles, triées par volume de recherches."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    topics: list[Topic] = []
    for t in sorted(trends, key=lambda x: x.traffic, reverse=True):
        if t.published is not None:
            pub = t.published if t.published.tzinfo else t.published.replace(tzinfo=timezone.utc)
            if pub < cutoff:
                continue
        blob = " ".join([t.title, *t.news])
        if is_blocked(blob, blocked):
            continue
        topics.append(topic_from_trend(t))
        if len(topics) >= limit:
            break
    return topics


# --------------------------------------------------------------------------
# Sujets intemporels : servent à tenir le rythme quand il n'y a pas de tendance exploitable.
# --------------------------------------------------------------------------
EVERGREEN = [
    "les réunions qui auraient pu être un simple mail",
    "le lundi matin au bureau",
    "les groupes WhatsApp de famille",
    "le Wi-Fi qui lâche pile au mauvais moment",
    "quand ton chat te juge en silence",
    "les notifications de batterie à 1 %",
    "le GPS qui te dit de faire demi-tour au pire endroit",
    "le déménagement : trois cartons et six heures de regret",
    "les parents qui découvrent un nouvel emoji",
    "la file d'attente qui avance plus vite à côté",
    "les mots de passe qu'on oublie toujours",
    "la salle de sport en janvier contre en mars",
    "les recettes de cuisine qui commencent par la vie de l'auteur",
    "le télétravail et les visioconférences",
    "les colocs et la vaisselle",
    "la boulangerie à 7h59",
    "les formulaires administratifs",
    "le service client qui te met en attente",
    "les achats « utiles » à trois heures du matin",
    "les promesses du « je commence demain »",
    "les apps de livraison et l'estimation de 12 minutes",
    "le covoiturage et le conducteur trop bavard",
    "le dentiste qui pose des questions avec les doigts dans ta bouche",
    "les séries qu'on regarde « juste un épisode »",
    "la météo qui se trompe encore",
    "les enfants qui posent la question de trop",
    "le dernier morceau de pizza dans la boîte",
    "les mises à jour qui arrivent au pire moment",
    "les gens qui répondent « ça marche » à tout",
    "le réveil qu'on repousse cinq fois",
    "les courses sans liste",
    "les soirées « on se fait un truc tranquille »",
    "le chargeur qui n'est jamais là où on l'a laissé",
    "l'ascenseur et la conversation gênante",
    "l'intelligence artificielle qui prend le travail de tout le monde sauf le tien",
    "les autocollants Vinted et les négociations à 2 euros",
    "le coiffeur : « on coupe juste un peu »",
    "les vacances de rêve vs la réalité du camping",
    "les cartes de fidélité qu'on n'a jamais sur soi",
    "les voisins qui font des travaux le dimanche",
]

SEASONAL = {
    12: [
        "préparer Noël quand on est en retard sur tout",
        "le repas de Noël en famille et l'oncle qui a un avis sur tout",
        "les cadeaux pourris qu'on fait semblant d'adorer",
        "le 31 décembre et les bonnes résolutions",
        "le sapin qui penche et personne ne veut l'admettre",
    ],
    1: ["les résolutions de janvier à J+3", "les soldes d'hiver et la foule", "la galette des rois et la fève"],
    2: ["la Saint-Valentin quand on est célibataire", "les crêpes de la Chandeleur qui sautent mal"],
    6: ["la fête de la musique et les voisins", "le bac et les révisions de la dernière minute"],
    7: ["les départs en vacances et les bouchons", "la clim qui rend malade tout le monde"],
    8: ["la plage et le sable partout", "la rentrée qui approche"],
    9: ["la rentrée scolaire et la liste de fournitures", "le retour au bureau"],
    10: ["Halloween et les bonbons qui disparaissent", "le changement d'heure"],
    11: ["le Black Friday : tu n'avais besoin de rien", "le froid et la facture de chauffage"],
}


def pick_evergreen(recent_topics: set[str], *, month: int | None = None, rng: random.Random | None = None) -> Topic:
    rng = rng or random.Random()
    month = month or datetime.now().month
    pool = SEASONAL.get(month, []) * 2 + EVERGREEN  # les sujets de saison sont favorisés
    recent_low = {t.lower() for t in recent_topics}
    fresh = [t for t in pool if t.lower() not in recent_low]
    title = rng.choice(fresh or pool)
    return Topic(kind="evergreen", title=title)
