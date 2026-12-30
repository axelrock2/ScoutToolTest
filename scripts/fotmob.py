#!/usr/bin/env python3
"""Holt die Spielerstatistik einer Saison von FotMob (Daten: Opta).

Warum FotMob
------------
Sofascore war die Quelle der individuellen Werte (Zweikaempfe, Paesse,
Defensivaktionen, xG). Seit Herbst 2026 antwortet die Schnittstelle vom
heimischen Anschluss nur noch mit HTTP 403. Die Sperre wird hier nicht
umgangen - es wird die naechstbeste freie Quelle genommen:

    FotMob   veroeffentlicht die Ligastatistik als offene JSON-Dateien,
             eine je Kennzahl, Erfassung durch Opta (Stats Perform) -
             denselben Anbieter, mit dem die grossen Vereine arbeiten.
             Abgedeckt sind alle 16 Ligen der Stufen 1 bis 3, gemessen am
             31.12.2026 fuer 2025/26 und 2026/27.
    FBref    hat seine Opta-Werte im Januar 2026 verloren, nur noch
             Grundzahlen.
    Understat nur xG, nur fuenf Ligen.

Was FotMob NICHT fuehrt (auf Ligaebene): Zweikaempfe, Paesse ins letzte
Drittel, Ballkontakte, Ballverluste, "ausgespielt worden". Diese Werte
bleiben LEER, nicht 0 - die Note ueberspringt sie und verteilt die
Gewichte neu, wie in den Regionalligen.

Die Listen und die Null
-----------------------
FotMob fuehrt je Kennzahl nur Spieler mit einem Wert ueber 0 und - bei
Werten je 90 Minuten - erst ab einer Mindestspielzeit (am Saisonende rund
300 Minuten, bei Torwartlisten rund 60 % der Spielzeit). Daraus folgt:

  * Wer die Mindestspielzeit einer Liste erreicht und trotzdem fehlt, hat
    den Wert 0 - aber nur bei Zaehlwerten, die tatsaechlich 0 sein koennen
    (Tore, Tacklings, Schuesse ...). Gemessen in der Bundesliga 2026/27:
    die Fehlenden der Tackling-Liste waren Torhueter.
  * Paesse und lange Baelle werden NICHT mit 0 aufgefuellt: ein
    Feldspieler mit 450 Minuten hat Paesse gespielt; fehlt er, ist der
    Wert unbekannt.
  * Torwartwerte werden nie aufgefuellt. Ersatztorhueter unterhalb der
    Schwelle bekommen keine verhinderten Tore statt falscher.

Gespeichert wird je Spieler unter "fotmob" im selben Kurzformat wie
"sofa" (rohe Saisonsummen), mit "quelle": "fotmob". Anders als bei
Sofascore bedeutet ein FEHLENDES Feld hier "unbekannt", nicht 0 - die
Nullen stehen ausdruecklich drin. compute_grades.py beachtet das.

    python3 scripts/fotmob.py                         # alle 16 Ligen
    SCOUT_TARGET=data/players_raw_2026.json.gz python3 scripts/fotmob.py
    python3 scripts/fotmob.py --ligen buli,pl --saison 2025/2026

Die Abrufe sind gewoehnliche Seitenaufrufe ohne besondere Kopfzeilen, mit
einer Pause dazwischen (FOTMOB_DELAY, Vorgabe 1 s). Rund 25 Abrufe je
Liga, gut sieben Minuten fuer alle.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from leagues import LEAGUES                                    # noqa: E402
from sofascore import schluessel, verein_passt, zweite_stufe  # noqa: E402

BESTAND = os.environ.get("SCOUT_TARGET") or os.path.join(
    os.path.dirname(__file__), "..", "data", "players_raw.json.gz")
PAUSE = float(os.environ.get("FOTMOB_DELAY", "1.0"))
KENNUNG = "ScoutToolTest/1.0 (privates Analysewerkzeug)"

# frontend_id -> FotMob-Liga-ID. Gemessen am 31.12.2026: alle 16 fuehren
# 60 bis 78 Statistiklisten fuer 2025/26 und 2026/27.
LIGEN = {
    "buli": 54, "buli2": 146, "l3": 208,
    "pl": 47, "champ": 48,
    "laliga": 87, "laliga2": 140,
    "seriea": 55, "serieb": 86,
    "ligue1": 53, "ligue2": 110,
    "jupiler": 40, "primeira": 61, "oebuli": 38,
    "ekstraklasa": 196, "chance-liga": 122,
}

# FotMob-Liste -> (Kurzname, wie gelesen, mit 0 auffuellen)
#   "wert"  = StatValue ist die Saisonsumme
#   "neben" = SubStatValue ist die Saisonsumme (StatValue ist je 90)
#   "je90"  = nur der Wert je 90 liegt vor; Summe = Wert * Minuten / 90
LISTEN = {
    "goals":                ("tore", "wert",  True),
    "goal_assist":          ("vorl", "wert",  True),
    "expected_goals":       ("xg",   "wert",  True),
    "expected_assists":     ("xa",   "wert",  True),
    "total_att_assist":     ("skp",  "wert",  True),   # Torchancen kreiert
    "big_chance_created":   ("gck",  "wert",  True),
    "big_chance_missed":    ("gcv",  "wert",  True),
    "total_scoring_att":    ("sch",  "je90",  True),
    "ontarget_scoring_att": ("scht", "je90",  True),
    "accurate_pass":        ("pa",   "je90",  False),  # Nebenwert: Quote
    "accurate_long_balls":  ("la",   "je90",  False),  # Nebenwert: Quote
    "won_contest":          ("dr",   "je90",  True),   # Nebenwert: Quote
    "total_tackle":         ("tkl",  "neben", True),
    "interception":         ("int",  "neben", True),
    "effective_clearance":  ("klr",  "neben", True),
    "outfielder_block":     ("blk",  "neben", True),
    "fouls":                ("fo",   "je90",  True),
    "yellow_card":          ("gelb", "wert",  True),
    "error_lead_to_shot":   ("fsch", "wert",  True),
    "_goals_prevented":     ("vth",  "wert",  False),
    "saves":                ("par",  "neben", False),
    "goals_conceded":       ("geg",  "neben", False),
    "clean_sheet":          ("zu0",  "wert",  False),
}
# Listen, deren Nebenwert eine Quote ist, aus der sich die Versuche
# zurueckrechnen lassen: (Kurzname der Versuche, Kurzname der Quote).
QUOTE_AUS_NEBENWERT = {"accurate_pass": ("pg", "pq"),
                       "accurate_long_balls": ("lb", "lq"),
                       "won_contest": (None, "drq")}

_letzter = 0.0


def hol(url: str) -> str:
    global _letzter
    warte = PAUSE - (time.time() - _letzter)
    if warte > 0:
        time.sleep(warte)
    _letzter = time.time()
    for _ in range(4):
        req = urllib.request.Request(url, headers={"User-Agent": KENNUNG,
                                                   "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                roh = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    roh = gzip.decompress(roh)
                return roh.decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # Die Ligaseite leitet auf ihren Namenspfad um (308), dem
            # Python 3.9 nicht von selbst folgt.
            ziel = exc.headers.get("Location") if exc.code in (301, 302, 307, 308) else None
            if not ziel:
                raise
            url = urllib.parse.urljoin(url, ziel)
    raise RuntimeError("zu viele Weiterleitungen")


def saison_id(liga_id: int, saison: str) -> int | None:
    """FotMob-Saison-ID zu '2026/2027'. Sie steht nur in der Ligaseite."""
    h = hol(f"https://www.fotmob.com/leagues/{liga_id}/stats/x"
            f"?season={saison.replace('/', '%2F')}")
    ids = set(re.findall(rf"/stats/{liga_id}/season/(\d+)", h))
    return int(ids.pop()) if len(ids) == 1 else None


def liste(liga_id: int, sid: int, stat: str) -> list[dict] | None:
    """Eine Kennzahlliste; None, wenn die Liga sie nicht fuehrt."""
    try:
        t = hol(f"https://data.fotmob.com/stats/{liga_id}/season/{sid}/{stat}.json")
        d = json.JSONDecoder().raw_decode(t[t.index("{"):])[0]
    except Exception:
        return None
    tl = (d.get("TopLists") or [{}])[0]
    return list(tl.get("StatList") or [])


def liga_werte(liga_id: int, sid: int) -> tuple[list[dict], list[str]]:
    """Alle Spieler mit Einsatzminuten und ihren Rohsummen im Kurzformat."""
    minuten = liste(liga_id, sid, "mins_played")
    if not minuten:
        raise RuntimeError("keine Minutenliste")
    spieler = {}
    for e in minuten:
        m = int(e.get("StatValue") or 0)
        if m <= 0:
            continue
        spieler[e["ParticiantId"]] = {
            "name": e.get("ParticipantName") or "", "team": e.get("TeamName") or "",
            "werte": {"min": m, "sp": int(e.get("SubStatValue") or e.get("MatchesPlayed") or 0),
                      "quelle": "fotmob", "fid": e["ParticiantId"]},
        }
    fehlend = []
    for stat, (kurz, art, auffuellen) in LISTEN.items():
        eintraege = liste(liga_id, sid, stat)
        if not eintraege:
            fehlend.append(stat)
            continue
        schwelle = min(int(e.get("MinutesPlayed") or 0) for e in eintraege)
        gesehen = set()
        for e in eintraege:
            sp = spieler.get(e["ParticiantId"])
            if not sp:
                continue
            gesehen.add(e["ParticiantId"])
            m = sp["werte"]["min"]
            v, n = float(e.get("StatValue") or 0), e.get("SubStatValue")
            if art == "wert":
                summe = v
            elif art == "neben":
                summe = float(n or 0)
            else:
                summe = v * m / 90.0
            w = sp["werte"]
            w[kurz] = round(summe, 2) if kurz in ("xg", "xa", "vth") else int(round(summe))
            if stat in QUOTE_AUS_NEBENWERT and n:
                versuche, quote = QUOTE_AUS_NEBENWERT[stat]
                w[quote] = round(float(n), 1)
                if versuche and float(n) > 0:
                    w[versuche] = int(round(w[kurz] * 100.0 / float(n)))
        if auffuellen:
            for pid, sp in spieler.items():
                if pid not in gesehen and sp["werte"]["min"] >= schwelle:
                    sp["werte"][kurz] = 0
    return list(spieler.values()), fehlend


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ligen", default="", help="nur diese frontend_ids")
    ap.add_argument("--saison", default="",
                    help="wie 2026/2027; Vorgabe: die Saison des Bestands")
    args = ap.parse_args()

    if not os.path.exists(BESTAND):
        print(f"{BESTAND} fehlt - zuerst sammeln.", file=sys.stderr)
        return 1
    with gzip.open(BESTAND, "rt", encoding="utf-8") as fh:
        bestand = json.load(fh)

    # "2026/27" -> "2026/2027": dieselbe Saison wie die Leistungsdaten des
    # Bestands, sonst stuende eine Quote aus zwei Spieltagen neben 34.
    m = re.match(r"^(20\d\d)/(\d\d)$", str(bestand.get("saison") or ""))
    saison = args.saison or (f"{m.group(1)}/20{m.group(2)}" if m else "")
    if not saison:
        print("Saison des Bestands unbekannt - bitte --saison angeben.", file=sys.stderr)
        return 1
    ligen = [x.strip() for x in args.ligen.split(",") if x.strip()] or list(LIGEN)
    ligen = [x for x in ligen if x in LIGEN]

    nach_liga: dict[str, dict[str, list]] = {}
    for sp in bestand["spieler"]:
        if sp.get("leistung"):
            nach_liga.setdefault(sp["liga_id"], {}) \
                     .setdefault(schluessel(sp.get("name", "")), []).append(sp)

    namen = {lg.frontend_id: lg.name for lg in LEAGUES}
    gesamt, geholt, protokoll = 0, {}, {}
    for fid in ligen:
        try:
            sid = saison_id(LIGEN[fid], saison)
            if not sid:
                print(f"  [X] {namen[fid]}: keine Saison {saison}", file=sys.stderr)
                continue
            werte, fehlend = liga_werte(LIGEN[fid], sid)
        except Exception as exc:
            print(f"  [X] {namen[fid]}: {exc}", file=sys.stderr)
            continue

        ziel = nach_liga.get(fid, {})
        # Alte FotMob-Werte dieser Liga entfernen: wer nicht mehr gefunden
        # wird, soll keine Werte vom Vorlauf behalten.
        for liste_ in ziel.values():
            for sp in liste_:
                sp.pop("fotmob", None)
        treffer = mehrdeutig = 0
        for r in werte:
            w = r["werte"]
            kandidaten = ziel.get(schluessel(r["name"]))
            if not kandidaten:
                kandidaten = zweite_stufe(r["name"], r["team"], ziel, w["min"])
            if not kandidaten:
                continue
            if len({k["id"] for k in kandidaten}) > 1:
                kandidaten = [k for k in kandidaten if verein_passt(k["verein"], r["team"])]
                if len({k["id"] for k in kandidaten}) != 1:
                    mehrdeutig += 1
                    continue
            for k in kandidaten:
                k["fotmob"] = w
            treffer += 1
        gesamt += treffer
        geholt[fid] = date.today().isoformat()
        protokoll[fid] = {"zugeordnet": treffer, "geliefert": len(werte),
                          **({"ohne": fehlend} if fehlend else {})}
        print(f"  [ok] {namen[fid]:24s} {treffer:4d} von {len(werte)} zugeordnet"
              + (f", {mehrdeutig} mehrdeutig ausgelassen" if mehrdeutig else "")
              + (f"; FotMob fuehrt nicht: {', '.join(fehlend)}" if fehlend else ""),
              file=sys.stderr)

    if not gesamt:
        print("Nichts zugeordnet - Bestand bleibt unangetastet.", file=sys.stderr)
        return 0
    alt = bestand.get("fotmob_stand") or {}
    alt.update({fid: {"geholt": geholt[fid], "saison": saison, **protokoll[fid]}
                for fid in geholt})
    bestand["fotmob_stand"] = alt
    with gzip.open(BESTAND, "wt", encoding="utf-8") as fh:
        json.dump(bestand, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"\n{gesamt} Spieler mit FotMob-Werten ({saison}) aus {len(geholt)} Ligen. "
          f"Danach compute_grades.py laufen lassen.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
