import os
import time
import logging
import sqlite3
import re
import unicodedata
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv
from rapidfuzz import fuzz

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

PULSE_KEY = os.getenv("PULSESCORE_API_KEY", "").strip()
TENNIS_KEY = os.getenv("LIVETENNISAPI_KEY", "").strip()
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
POLL = int(os.getenv("POLL_SECONDS", "300") or "300")

PULSE_BASE = "https://api.pulsescore.net"
TENNIS_BASE = "https://api.livetennisapi.com/api/public/v1"


def db():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect("data/alerts.sqlite3")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sent "
        "(fingerprint TEXT PRIMARY KEY, created_at TEXT)"
    )
    return conn


def norm_name(value):
    """
    Normalizza un nome mantenendo gli spazi tra le parole.
    Così 'Dong, Chen' e 'Chen Dong' diventano confrontabili
    tramite token_sort_ratio.
    """
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(
        char for char in value
        if not unicodedata.combining(char)
    )
    value = value.lower().replace(",", " ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def name_score(first, second):
    return fuzz.token_sort_ratio(
        norm_name(first),
        norm_name(second)
    )


def extract_name(value):
    if isinstance(value, dict):
        return (
            value.get("name")
            or value.get("label")
            or value.get("title")
        )
    return value


def extract_pulse_players(event):
    candidates = [
        (event.get("home"), event.get("away")),
        (event.get("homeName"), event.get("awayName")),
        (event.get("participant1"), event.get("participant2")),
        (event.get("player1"), event.get("player2")),
        (event.get("competitor1"), event.get("competitor2")),
    ]

    for first, second in candidates:
        first = extract_name(first)
        second = extract_name(second)
        if first and second:
            return str(first), str(second)

    for key in ("participants", "competitors", "players"):
        values = event.get(key)
        if isinstance(values, list) and len(values) >= 2:
            first = extract_name(values[0])
            second = extract_name(values[1])
            if first and second:
                return str(first), str(second)

    return None


def pulse_events():
    headers = {
        "x-secret": PULSE_KEY,
        "Accept-Encoding": "gzip"
    }
    response = requests.get(
        f"{PULSE_BASE}/api/sisal/tennis/events",
        headers=headers,
        params={"page": 1, "limit": 30},
        timeout=30
    )
    response.raise_for_status()
    payload = response.json()

    if isinstance(payload, list):
        return payload

    if isinstance(payload, dict):
        for key in ("data", "events", "matches", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]

    return []


def is_supported_tour(match):
    """
    Accetta i circuiti richiesti ed esclude UTR.
    Se l'API non valorizza i campi del circuito, non scarta
    automaticamente la partita: il controllo del torneo resta
    comunque necessario nel matching.
    """
    tournament = str(match.get("tournament") or "").lower()
    tier = str(match.get("tier") or "").lower()
    tour = str(match.get("tour") or "").lower()

    if "utr" in tournament or "utr" in tier or "utr" in tour:
        return False

    known = " ".join((tour, tier, tournament))
    allowed_markers = (
        "atp", "wta", "challenger", "itf",
        "m15", "m25", "w15", "w25", "m30", "w35",
        "m50", "w50", "m75", "w75", "m100", "w100"
    )

    # Se i campi identificano chiaramente un circuito non richiesto,
    # lo escludiamo. Se sono vuoti/ambigui, lasciamo passare il match.
    known_other = ("utr", "college", "ncaa", "exhibition")
    if any(marker in known for marker in known_other):
        return False

    if tour or tier:
        return any(marker in known for marker in allowed_markers)

    return True


def reference_matches():
    headers = {"X-API-Key": TENNIS_KEY}
    found = []

    for status in ("upcoming", "live"):
        response = requests.get(
            f"{TENNIS_BASE}/matches",
            headers=headers,
            params={"status": status, "limit": 100},
            timeout=30
        )
        response.raise_for_status()
        payload = response.json()

        if isinstance(payload, list):
            matches = payload
        elif isinstance(payload, dict):
            matches = (
                payload.get("data")
                or payload.get("matches")
                or payload.get("results")
                or []
            )
        else:
            matches = []

        for match in matches:
            if not isinstance(match, dict):
                continue
            if match.get("is_doubles") is True:
                continue
            if not is_supported_tour(match):
                continue

            players = match.get("players") or {}
            first = players.get("p1") or {}
            second = players.get("p2") or {}

            if first.get("is_doubles_team") or second.get("is_doubles_team"):
                continue
            if not first.get("name") or not second.get("name"):
                continue

            found.append(match)

    return found


def player_names(match):
    players = match.get("players")
    if isinstance(players, dict):
        first = players.get("p1") or players.get("player1") or {}
        second = players.get("p2") or players.get("player2") or {}
        if isinstance(first, dict):
            first = first.get("name")
        if isinstance(second, dict):
            second = second.get("name")
        if first and second:
            return str(first), str(second)

    for first_key, second_key in (
        ("player1", "player2"),
        ("home", "away")
    ):
        first = match.get(first_key)
        second = match.get(second_key)
        first = extract_name(first)
        second = extract_name(second)
        if first and second:
            return str(first), str(second)

    return None


def parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def tournament_context_score(sisal_league, reference_tournament):
    """
    Controllo prudenziale del contesto del torneo.
    Tiene conto anche della traduzione più comune dei paesi.
    """
    sisal = norm_name(sisal_league)
    reference = norm_name(reference_tournament)

    if not sisal or not reference:
        return 0

    # La dicitura Sisal può usare il nome italiano del paese,
    # mentre l'API può usare quello inglese.
    country_aliases = (
        (("nuova zelanda", "new zealand"),),
        (("thailandia", "thailand"),),
        (("stati uniti", "united states", "usa"),),
        (("repubblica dominicana", "dominican republic"),),
        (("regno unito", "united kingdom", "great britain"),),
    )

    for aliases in country_aliases:
        sisal_has_country = any(alias in sisal for alias in aliases)
        reference_has_country = any(alias in reference for alias in aliases)
        if sisal_has_country and reference_has_country:
            return 100

    # Paesi con lo stesso nome nelle due fonti.
    for country in (
        "thailand", "tunisia", "italy", "france", "spain",
        "germany", "portugal", "australia", "japan", "china",
        "brazil", "turkey", "egypt", "morocco", "croatia",
        "serbia", "poland", "mexico", "canada", "argentina"
    ):
        if country in sisal and country in reference:
            return 100

    return fuzz.token_set_ratio(sisal, reference)


def send_telegram(message):
    if not TG_TOKEN or not TG_CHAT:
        logging.warning("Telegram non configurato: alert non inviato.")
        return False

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT, "text": message},
            timeout=20
        )
        if not response.ok:
            logging.error(
                "Errore Telegram %s: %s",
                response.status_code,
                response.text
            )
            return False

        logging.info("Messaggio Telegram inviato correttamente.")
        return True
    except requests.RequestException as error:
        logging.error("Errore di connessione Telegram: %s", error)
        return False


def main_once():
    sisal = pulse_events()
    reference = reference_matches()

    ref_pairs = [
        (player_names(match), match)
        for match in reference
    ]
    ref_pairs = [
        (players, match)
        for players, match in ref_pairs
        if players
    ]

    conn = db()

    try:
        for event in sisal:
            pair = extract_pulse_players(event)
            if not pair:
                continue

            sisal_first, sisal_second = pair
            sisal_time = parse_time(event.get("startTime"))
            sisal_league = event.get("league") or ""

            best = None

            for reference_pair, match in ref_pairs:
                official_time = parse_time(match.get("scheduled_time"))

                # Senza un orario confrontabile non associamo partite
                # sulla sola base di un nome simile.
                if sisal_time and official_time:
                    if abs(
                        (sisal_time - official_time).total_seconds()
                    ) > 12 * 60 * 60:
                        continue
                elif sisal_time or official_time:
                    continue

                direct = (
                    name_score(sisal_first, reference_pair[0]),
                    name_score(sisal_second, reference_pair[1])
                )
                reverse = (
                    name_score(sisal_first, reference_pair[1]),
                    name_score(sisal_second, reference_pair[0])
                )
                scores = (
                    direct
                    if sum(direct) >= sum(reverse)
                    else reverse
                )

                tournament_score = tournament_context_score(
                    sisal_league,
                    match.get("tournament") or ""
                )

                # Se Sisal indica un circuito/paese e il riferimento
                # riporta un contesto chiaramente diverso, non abbiniamo.
                if tournament_score < 35:
                    continue

                average = sum(scores) / 2
                # Il contesto torneo contribuisce alla scelta del match,
                # senza sostituire il confronto di entrambi i giocatori.
                combined = average * 0.85 + tournament_score * 0.15

                if best is None or combined > best[0]:
                    best = (
                        combined,
                        reference_pair,
                        match,
                        scores,
                        tournament_score
                    )

            if best is None:
                continue

            _, reference_pair, match, scores, tournament_score = best
            high = max(scores)
            low = min(scores)

            # Nomi uguali anche se scritti "Cognome, Nome" o
            # "Nome Cognome": nessuna notifica.
            if scores[0] >= 96 and scores[1] >= 96:
                continue

            # Per segnalare una differenza, uno dei due giocatori deve
            # corrispondere quasi perfettamente e l'altro deve essere
            # chiaramente diverso. Il torneo deve avere contesto coerente.
            if high < 97 or low >= 90 or tournament_score < 50:
                continue

            if low < 50:
                level = "🔴 POSSIBILE NOME ERRATO"
            elif low < 75:
                level = "🟠 DIFFERENZA DA VERIFICARE"
            else:
                level = "🟡 PICCOLA DIFFERENZA DA VERIFICARE"

            event_id = str(
                event.get("eventId")
                or event.get("id")
                or f"{sisal_first}-{sisal_second}"
            )
            fingerprint = (
                f"{event_id}:"
                f"{norm_name(sisal_first)}:"
                f"{norm_name(sisal_second)}"
            )

            already_sent = conn.execute(
                "SELECT 1 FROM sent WHERE fingerprint=?",
                (fingerprint,)
            ).fetchone()

            if already_sent:
                continue

            message = (
                f"{level}\n"
                "Sisal Tennis\n"
                f"Nomi Sisal: {sisal_first} — {sisal_second}\n"
                f"Nomi riferimento: {reference_pair[0]} — "
                f"{reference_pair[1]}\n"
                f"Similarità: {scores[0]:.0f}/100 e "
                f"{scores[1]:.0f}/100\n"
                f"Torneo Sisal: {sisal_league or 'Non disponibile'}\n"
                f"Torneo riferimento: "
                f"{match.get('tournament', 'Non disponibile')}\n"
                "Avviso automatico: verificare manualmente."
            )

            # Registriamo l'avviso nel database soltanto se Telegram
            # conferma l'invio, così un errore di rete non lo perde.
            if send_telegram(message):
                conn.execute(
                    "INSERT OR IGNORE INTO sent VALUES (?,?)",
                    (
                        fingerprint,
                        datetime.now(timezone.utc).isoformat()
                    )
                )
                conn.commit()

    finally:
        conn.close()

    logging.info(
        "Controllo completato: %s eventi Sisal, %s partite di confronto",
        len(sisal),
        len(ref_pairs)
    )


if __name__ == "__main__":
    missing = [
        name
        for name, value in (
            ("PULSESCORE_API_KEY", PULSE_KEY),
            ("LIVETENNISAPI_KEY", TENNIS_KEY),
            ("TELEGRAM_BOT_TOKEN", TG_TOKEN),
            ("TELEGRAM_CHAT_ID", TG_CHAT),
        )
        if not value
    ]

    if missing:
        raise SystemExit(
            "Configura i GitHub Actions Secrets: " + ", ".join(missing)
        )

    main_once()
