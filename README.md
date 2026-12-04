# Shorts Factory — chaîne humour automatique (Claude + ElevenLabs)

Un logiciel **autonome** qui tourne sur ton serveur : il repère les tendances du moment, fait écrire un short
humoristique **original** par Claude, le fait dire par des voix **ElevenLabs**, le monte en vertical (1080×1920, sous-titres
karaoké, images libres de droits), puis le publie sur **TikTok, Instagram Reels et YouTube Shorts**. Une **interface
d'administration web** permet de tout piloter : valider, corriger, planifier, relancer, régler.

```
Google Trends ─► tri Claude ─┐
Idée saisie à la main ───────┼─► écriture Claude ─► punch-up ─► modération ─► voix ElevenLabs ─► montage FFmpeg
Thèmes intemporels ──────────┘                                                                      │
                                                                         (validation manuelle ?) ◄──┘
                                                                                  │
                                                            Ayrshare ─► TikTok · Instagram Reels · YouTube Shorts
```

> Le contenu est généré par Claude (scénarios) : le logiciel ne télécharge ni ne republie aucune vidéo d'un tiers.

---

## 1. Installation (Docker, le plus simple)

Il te faut un serveur Linux (2 vCPU et 2 à 4 Go de RAM suffisent ; un rendu prend 1 à 2 minutes) avec Docker.

```bash
git clone … shortsfactory && cd shortsfactory      # ou décompresse l'archive
cp .env.example .env && nano .env                  # voir ci-dessous : au minimum la section 1
docker compose up -d --build                       # construit l'image et démarre
```

L'interface écoute sur `127.0.0.1:8080` **du serveur** (jamais exposée publiquement par défaut). Deux façons de l'ouvrir :

* **Tunnel SSH** (sans domaine) : `ssh -L 8080:127.0.0.1:8080 toi@ton-serveur`, puis <http://localhost:8080>.
* **HTTPS public** (avec un domaine qui pointe vers le serveur, ports 80 et 443 ouverts) : mets `DOMAIN=shorts.mondomaine.fr`
  et `COOKIE_SECURE=true` dans `.env`, puis `docker compose --profile https up -d --build`. Caddy obtient et renouvelle le
  certificat tout seul.

Sans Docker : `deploy/shortsfactory.service` (systemd) + `python -m shortsfactory serve`. Mise à jour : `git pull` (ou
nouvelle archive) puis `docker compose up -d --build` ; les données (base, vidéos) sont dans un volume et sont conservées.

### Ce qu'il faut mettre dans `.env`

| Variable | À quoi ça sert |
|---|---|
| `ADMIN_PASSWORD` *(ou `ADMIN_PASSWORD_HASH`)* | Mot de passe de l'interface. Le logiciel **refuse de démarrer sans**. Pour ne pas laisser le mot de passe en clair : `docker compose run --rm shorts python -m shortsfactory hash-password` |
| `ANTHROPIC_API_KEY` | Écriture des scripts (console.anthropic.com) |
| `ELEVENLABS_API_KEY` | Voix. Les voix se choisissent ensuite dans **Réglages → Voix ElevenLabs** (liste + écoute) |
| `PEXELS_API_KEY` | Images de fond (clé gratuite). Sans elle : fonds dégradés animés |
| `PUBLISHER=ayrshare` + `AYRSHARE_API_KEY` | Publication réelle. Par défaut `dryrun` : **rien n'est publié** |

Tout le reste (rythme, hashtags, voix, validation…) se règle ensuite dans l'interface, **sans redémarrage**.
`python -m shortsfactory check` liste ce qui manque.

### Mise en route conseillée (deux semaines de prudence)

1. **Jours 1-2 — simulation** : `PUBLISHER=dryrun`. Laisse tourner, regarde les shorts dans *Vidéos*, ajuste le style
   (Réglages → Chaîne et contenu) et les voix.
2. **Jours 3-14 — validation manuelle** : `PUBLISHER=ayrshare` et **Validation manuelle obligatoire** cochée. Rien ne sort
   sans ton clic sur « Valider et publier » (ou une sélection groupée). Tu apprends vite ce que Claude écrit bien ou mal.
3. **Ensuite — autonomie** : décoche la validation manuelle. Garde un œil sur le tableau de bord et branche
   `ALERT_WEBHOOK_URL` pour être prévenu quand la génération se met en pause.

---

## 2. L'interface d'administration

| Page | Ce qu'on y fait |
|---|---|
| **Tableau de bord** | Compteur du jour, générateur (pause / reprise / lancer un passage), shorts en cours en direct, crédits ElevenLabs, shorts à valider, publications sur 7 jours, état des connexions, dernières erreurs |
| **Vidéos** | Toutes les vidéos par statut (à valider, en cours, planifiées, publiées, échecs), recherche, actions groupées (publier / refuser / supprimer) |
| **Fiche d'un short** | Lecteur vidéo, **publier maintenant** ou **planifier** (heure locale), choix des réseaux, modifier titre / description / hashtags, **corriger le texte parlé** (refait voix + montage), réécrire un nouveau script, réessayer l'étape en échec, liens vers les publications, historique des tâches |
| **Générer** | Saisir une idée + une consigne + un format, 1 à 5 variantes, « à valider » ou « publier dès que prêt », ou « Surprends-moi » |
| **Tendances** | Les tendances Google du pays ; lancer un short sur l'une d'elles (les sujets sensibles sont bloqués) |
| **File** | Tâches en attente / en cours / terminées ; annuler une tâche en attente |
| **Réglages** | Plafond et rythme, plage horaire, validation, réseaux, style de la chaîne, hashtags, mots-clés écartés, voix et paramètres ElevenLabs, boutons **Tester** les connexions. Chaque valeur modifiée est signalée, avec un bouton « rétablir la valeur du .env » |
| **Journal** | Fin du fichier de log, filtre avertissements / erreurs |

Statuts d'un short : *en file → écriture → rendu → **à valider** → (planifié) → publication → publié*, ou *échec / refusé /
annulé*. En mode « simulation », l'état final est *Simulé* et un bandeau jaune le rappelle sur toutes les pages.

---

## 3. Autonomie et garde-fous

* **Tout est en file persistante** (SQLite) : un redémarrage du serveur ne perd rien. Les rendus interrompus sont relancés ;
  une **publication interrompue n'est jamais rejouée toute seule** (risque de doublon) : le short passe en échec avec un
  message te demandant de vérifier sur les réseaux.
* **Pause automatique** de la génération après `N` échecs d'affilée (3 par défaut) et **avant** que les crédits ElevenLabs
  ne soient épuisés (réserve réglable) : pas de boucle d'erreurs qui brûle des crédits. Une alerte part vers `ALERT_WEBHOOK_URL`.
* **Quota du jour** : les shorts en cours comptent dans le plafond (12/jour par défaut ; TikTok via Ayrshare plafonne à 15).
  La plage horaire (7 h–23 h) et le rythme minimal sont réglables.
* **Modération** : chaque script passe par une relecture Claude (propos haineux ou discriminants, moquerie sur un drame ou
  une maladie, faits inventés sur une personne réelle, désinformation, contenu sexuel, politique partisane…) avant le rendu ; les tendances sensibles sont filtrées par mots-clés puis par un tri Claude.
* **Doubles clics** : publier deux fois le même short est impossible (transition d'état atomique).
* **Santé** : `/healthz` (utilisé par Docker) répond 200 seulement si la base, les workers et le planificateur tournent.

---

## 4. ElevenLabs : voix et crédits

* Les voix passent par l'API *text-to-speech with timestamps* : l'horodatage de chaque mot sert à surligner les sous-titres
  en rythme avec la voix. Chaque personnage (homme / femme / enfant) et le narrateur reçoivent une **voix distincte** ; tu
  peux donner plusieurs identifiants par catégorie pour varier d'un short à l'autre.
* **Les crédits sont le vrai poste de coût.** Un short de ~90 mots parlés ≈ **650 caractères ≈ 650 crédits** avec
  `eleven_multilingual_v2`, environ moitié moins avec `eleven_flash_v2_5` / `eleven_turbo_v2_5`. À 12 shorts par jour, cela
  fait ≈ 8 000 caractères par jour, **≈ 230 000 par mois** : vérifie que ton abonnement ElevenLabs couvre ce volume (ou
  baisse `DAILY_CAP`, ou passe au modèle Flash). Le tableau de bord affiche le solde et le nombre de shorts restants.
* Corriger un texte dans l'interface refait la voix : cela consomme à nouveau des crédits (le coût estimé est affiché).
* `TTS_PROVIDER=edge` bascule sur une voix gratuite (qualité inférieure) si besoin.

## 5. Publication (Ayrshare)

La publication multi-réseaux passe par **Ayrshare** (il n'existe pas d'API simple et officielle pour poster en série sur les
trois réseaux autrement). Il te faut un compte Ayrshare dont le plan autorise les vidéos et dont **TikTok, Instagram et
YouTube sont reliés** ; le bouton *Tester* de Réglages affiche les réseaux détectés. Le logiciel applique : 15 vidéos TikTok
par jour maximum, 5 hashtags maximum pour Instagram, titre YouTube ≤ 100 caractères, étiquette « contenu IA » sur TikTok et
Instagram (réglable, mais laisse-la).

---

## 6. Sécurité

* Mot de passe obligatoire, comparé en temps constant ; `ADMIN_PASSWORD_HASH` (PBKDF2-SHA256, 600 000 itérations) évite le clair.
* Blocage des essais répétés (5 échecs par adresse en 15 min, 40 au total).
* Session en cookie signé `HttpOnly` + `SameSite=Strict` (+ `Secure` avec `COOKIE_SECURE=true`), nouvelle session à la connexion.
* **Jeton CSRF** sur tous les formulaires et requêtes htmx + contrôle de l'en-tête `Origin`.
* En-têtes `Content-Security-Policy` stricte (aucun script ni style en ligne), `X-Frame-Options: DENY`, HSTS en HTTPS ;
  pages d'erreur sans détail interne ; documentation d'API désactivée.
* Les **clés d'API ne passent jamais par l'interface** : elles restent dans `.env` (seul leur état « présente / manquante »
  s'affiche). Les fichiers vidéo ne sont servis que depuis le dossier de données.
* Ne publie jamais `.env` ; sauvegarde le volume `data` (base + vidéos) si tu tiens à l'historique.

---

## 7. Limites et risques à connaître

* **Intégrations non testées en réel.** Les appels à Claude, ElevenLabs, Pexels et Ayrshare ont été écrits d'après leur
  documentation et vérifiés avec des réponses simulées ; je n'ai pas pu les appeler avec de vraies clés. Les boutons *Tester*
  et la période de simulation servent justement à le vérifier avant de publier. Le build Docker n'a pas non plus été exécuté
  de bout en bout (la syntaxe de `docker-compose.yml` est validée).
* **Politique des plateformes.** YouTube retire la monétisation aux contenus *génériques, répétitifs ou à base de modèle*
  produits en masse, et sa politique de spam vise la « production en masse automatisée » (même musique, mêmes visuels, script
  lu à la chaîne). Neuf formats d'écriture en rotation, des scénarios originaux, des voix variées et surtout **ta relecture**
  aident ; 12 vidéos par jour au même gabarit exposent quand même à une baisse de portée ou à une démonétisation. Commence
  petit (4 à 6 par jour), garde la validation manuelle un moment et regarde les statistiques.
* Humour = subjectif : le modèle peut faire des blagues faibles. Le *punch-up* aide, la validation manuelle tranche.
* Les tendances Google Trends sont lues via le flux RSS public ; s'il change de format, la génération retombe sur les thèmes
  intemporels.
* Musique : dépose uniquement des morceaux dont tu as les droits dans `assets/music`.

---

## 8. Dépannage

| Symptôme | Piste |
|---|---|
| Le conteneur redémarre en boucle | `docker compose logs shorts` : le plus souvent `ADMIN_PASSWORD` manquant |
| « Génération automatique en pause » | Lis la raison sur le tableau de bord (échecs d'affilée, crédits bas, clé manquante), corrige, puis **Reprendre** |
| Les shorts échouent à l'étape « Rendu » avec une erreur ElevenLabs | Clé invalide, crédits épuisés ou aucune voix choisie : Réglages → Tester ElevenLabs / Voix |
| Échec à l'étape « Publication » | Détail dans la fiche du short. **Vérifie sur le réseau que le short n'est pas déjà en ligne** avant de réessayer |
| Rien ne se génère | Plage horaire, plafond du jour atteint, file de validation pleine (`MAX_PENDING_REVIEW`), générateur en pause |
| Connexion impossible derrière HTTPS | `COOKIE_SECURE=true` exige bien un accès en `https://` |

---

## 9. Pour les développeurs

```
shortsfactory/
  config.py  settings_store.py   configuration (.env) + réglages modifiables en direct (base)
  db.py  jobs.py  runtime.py     SQLite, file de tâches persistante, actions atomiques
  scheduler.py  trends.py        planificateur, Google Trends, thèmes intemporels
  writer.py  pipeline.py         Claude (sorties structurées) et pipeline écriture → rendu → publication
  elevenlabs.py  tts.py          client ElevenLabs, horodatage des mots, attribution des voix
  captions.py  render.py  visuals.py   sous-titres ASS karaoké, montage FFmpeg, images Pexels
  publisher.py  notify.py        Ayrshare / simulation, alertes webhook
  web/                           FastAPI + Jinja2 + htmx (app.py, routes_*.py, security.py, templates/, static/)
  cli.py                         serve · run · check · hash-password · once · trends · demo · stats
```

```bash
pip install -r requirements-dev.txt && python -m pytest        # ~3 min (vrais rendus FFmpeg, aucun réseau)
python -m shortsfactory demo                                   # rend un short d'exemple sans clé d'API
python -m shortsfactory once --topic "les groupes WhatsApp de famille" --no-publish
```
