#!/usr/bin/env python3
"""Sammelt Kader- und Leistungsdaten fuer alle konfigurierten Ligen.

Laeuft in der GitHub Action (serverseitig, daher kein CORS und kein Proxy
noetig) und schreibt das Ergebnis nach data/players_raw.json.

Ausfallsichere Bauweise:
  * jeder Verein wird einzeln versucht; Fehler ueberspringen nur diesen Verein
  * das Ergebnis enthaelt einen Statusbericht je Liga (sichtbar im Frontend)
  * schlaegt ALLES fehl, bleibt eine vorhandene Datei unangetastet

Zwei Seiten je Verein:
  /kader/verein/<id>/plus/1                    -> Profil (Alter, Vertrag, Marktwert)
  /leistungsdaten/verein/<id>/plus/1?saison_id -> Leistung (Einsaetze, Tore, Minuten)

Lokal testen (eine Liga, schnell):
    python3 scripts/build_players.py --ligen buli2 --max-vereine 3
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from leagues import LEAGUES, by_frontend_id          # noqa: E402
from tm_client import cell_text, fetch               # noqa: E402

# Gepackt abgelegt: ungepackt sind es 9 MB, gzip macht daraus 0,7 MB.
# Die Datei MUSS im Repository liegen, sonst startet ein Lauf in der Action
# ohne Bestand - und ein Teillauf ueberschriebe dann alle uebrigen Ligen.
#
# SCOUT_TARGET setzt einen anderen Ausgabepfad. Damit koennen mehrere
# Laeufe parallel je eine Teilmenge sammeln (siehe Matrix in der Action);
# merge_raw.py fuegt die Teile anschliessend zusammen.
TARGET = os.environ.get("SCOUT_TARGET") or os.path.join(
    os.path.dirname(__file__), "..", "data", "players_raw.json.gz")

# Saison, aus der die Leistungsdaten stammen. 2025 = Spielzeit 2025/26.
#
# Bewusst bei 2025/26 belassen: die Spielzeit 2026/27 hat erst wenige
# Spieltage, daraus liesse sich nichts Belastbares ableiten - Percentile
# aus zwei Spielen waeren Zufall. Umstellen lohnt etwa ab dem 10. Spieltag:
#     SCOUT_SAISON=2026 ./scripts/update_local.sh
SAISON = int(os.environ.get("SCOUT_SAISON", "2025"))


def _laufende_saison() -> int:
    """Startjahr der gerade laufenden Spielzeit (ab Juli die neue)."""
    from datetime import date as _date
    h = _date.today()
    return h.year if h.month >= 7 else h.year - 1


# Saison, deren VEREINE und KADER gezeigt werden - getrennt von SAISON, aus
# der die Noten stammen. Anfang September 2026 ist das 2026/27: Schalke,
# Paderborn und Elversberg spielen in der Bundesliga, Heidenheim, St. Pauli
# und Wolfsburg nicht mehr. Die Noten bleiben aus der vollstaendigen Saison
# 2025/26 - nach zwei, drei Spieltagen waere jedes Percentil Zufall.
AKTUELL = int(os.environ.get("SCOUT_AKTUELL") or _laufende_saison())

# Transfermarkt-Positionsbezeichnung -> Kuerzel im Frontend
POS_MAP = {
    "torwart": "TW",
    "innenverteidiger": "IV",
    "linker verteidiger": "LV",
    "rechter verteidiger": "RV",
    "abwehr": "IV",
    "defensives mittelfeld": "DM",
    "zentrales mittelfeld": "ZM",
    "offensives mittelfeld": "OM",
    "linkes mittelfeld": "LA",
    "rechtes mittelfeld": "RA",
    "mittelfeld": "ZM",
    "linksaussen": "LA",
    "rechtsaussen": "RA",
    "hängende spitze": "OM",
    "mittelstürmer": "ST",
    "sturm": "ST",
}


# ---------------------------------------------------------------- Parser-Hilfen

def _num(text: str) -> int | None:
    """'3.060'' -> 3060 ; '34' -> 34 ; '-' -> None"""
    if not text:
        return None
    cleaned = re.sub(r"[^\d]", "", text.replace(".", ""))
    return int(cleaned) if cleaned else None


def _marktwert(text: str) -> int | None:
    """'1,80 Mio. €' -> 1800000 ; '500 Tsd. €' -> 500000"""
    if not text or "-" == text.strip():
        return None
    m = re.search(r"([\d.,]+)\s*(Mio|Tsd)", text)
    if not m:
        return None
    zahl = float(m.group(1).replace(".", "").replace(",", "."))
    return int(zahl * (1_000_000 if m.group(2) == "Mio" else 1_000))


def _hoehe(text: str) -> int | None:
    """'1,92m' -> 192"""
    m = re.search(r"(\d),(\d{2})", text or "")
    return int(m.group(1)) * 100 + int(m.group(2)) if m else None


def _alter(text: str) -> int | None:
    """'27.07.2001 (25)' -> 25"""
    m = re.search(r"\((\d{1,2})\)", text or "")
    return int(m.group(1)) if m else None


def _datum(text: str) -> str | None:
    """'30.06.2027' -> '2027-06-30'"""
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", text or "")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None


def _pos(text: str) -> str:
    key = (text or "").strip().lower().replace("ß", "ss")
    for name, code in POS_MAP.items():
        if key.startswith(name.replace("ß", "ss")):
            return code
    return "ZM"


def _spieler_id(row) -> str | None:
    for href in row.css('a::attr(href)'):
        m = re.search(r"/profil/spieler/(\d+)", str(href))
        if m:
            return m.group(1)
    return None


def _spieler_name(row) -> str:
    for a in row.css('a[href*="/profil/spieler/"]'):
        txt = cell_text(a)
        if txt:
            return txt
    return ""


# ------------------------------------------------------------------- Abschnitte

FUSS_WERTE = {"rechts", "links", "beidfüßig", "beidfuessig"}


# "Leihspieler von: SK Slavia Prag; Rückkehr: 31.12.2026" - so steht es im
# title der Wappen-Verlinkung in der Kaderzeile.
_LEIHE = re.compile(r"Leihspieler von:\s*(.+?);\s*R[üu]ckkehr:\s*(\d{2}\.\d{2}\.\d{4})")
_VEREIN_IN_LINK = re.compile(r"/verein/(\d+)")


def _leihe_aus_zeile(row) -> dict | None:
    """{'von', 'von_id', 'bis'} wenn der Spieler AUSGELIEHEN ist, sonst None.

    Warum das sein muss: in der Kaderansicht steht bei einem Leihspieler
    unter "Vertrag bis" das LEIHENDE, nicht sein Vertragsende. Denis
    Halinsky stand damit unter den Vertragsauslaeufern zum 31.12.2026,
    obwohl sein Vertrag bei Slavia Prag bis 2030 laeuft. Ein Leihende ist
    kein Vertragsende - der Stammverein muss zustimmen, eine Abloese kann
    faellig werden.

    Streng abzugrenzen von "Rückkehr nach Leihe von: …". Das kennzeichnet
    einen Spieler, der von einer Leihe ZURUECK ist und ganz normal unter
    Vertrag steht; sein Vertragsende in der Zeile stimmt.
    """
    for a in row.css("a"):
        titel = str(a.attrib.get("title") or "")
        m = _LEIHE.search(titel)
        if not m:
            continue
        link = _VEREIN_IN_LINK.search(str(a.attrib.get("href") or ""))
        return {"von": m.group(1).strip(),
                "von_id": link.group(1) if link else None,
                "bis": _datum(m.group(2))}
    return None


def _felder_aus_zeile(c: list[str]) -> dict:
    """Groesse, Fuss, Vertrag und Marktwert am Inhalt erkennen.

    Robuster als feste Spaltennummern: die Kaderansicht unterscheidet sich
    zwischen aktueller und vergangener Saison um eine Spalte.

    Zwei Datumsangaben koennen vorkommen - "im Team seit" und "Vertrag bis".
    Das spaetere der beiden ist das Vertragsende; liegt nur eines vor und
    zwar in der Vergangenheit, ist es der Beitritt und kein Vertragsende.
    """
    from datetime import date as _date

    groesse = fuss = marktwert = None
    daten: list[str] = []
    for zelle in c:
        z = (zelle or "").strip()
        if not z:
            continue
        if groesse is None and re.fullmatch(r"\d,\d{2}\s*m", z):
            groesse = _hoehe(z)
        elif fuss is None and z.lower() in FUSS_WERTE:
            fuss = z.lower()
        elif marktwert is None and "€" in z:
            marktwert = _marktwert(z)
        elif re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", z):
            daten.append(z)

    vertrag = None
    iso = sorted(filter(None, (_datum(d) for d in daten)))
    if iso:
        letztes = iso[-1]
        if letztes > _date.today().isoformat():
            vertrag = letztes          # in der Zukunft -> Vertragsende
    return {"groesse_cm": groesse, "fuss": fuss,
            "vertrag_bis": vertrag, "marktwert_eur": marktwert}


def vereine_der_liga(tm_id: str, saison: int) -> list[tuple[str, str]]:
    """[(verein_id, slug), ...] der Liga IN DIESER SAISON.

    Ohne saison_id liefert Transfermarkt die aktuelle Spielzeit. Dann landen
    Aufsteiger faelschlich in der hoeheren Liga, obwohl ihre Saisonwerte in
    der unteren erzielt wurden - und die Percentile verglichen sie mit der
    falschen Gruppe.
    """
    page = fetch(f"/x/startseite/wettbewerb/{tm_id}/plus/?saison_id={saison}")
    gefunden: dict[str, str] = {}
    for href in page.css("a::attr(href)"):
        m = re.search(r"/([^/]+)/startseite/verein/(\d+)", str(href))
        if m:
            gefunden.setdefault(m.group(2), m.group(1))
    return sorted(gefunden.items())


def liga_tabelle(tm_id: str, saison: int) -> dict[str, dict]:
    """Abschlusstabelle der Liga: {verein_id: {spiele, tore, gegentore, punkte}}.

    Ein Abruf je Liga - und die einzige frei verfuegbare Quelle fuer
    Defensivleistung. Individuelle Zweikampf- oder Passwerte fuehrt
    Transfermarkt nicht; die Gegentore der Mannschaft sind das Beste, was
    sich fuer Innenverteidiger und Torhueter belegen laesst.
    """
    page = fetch(f"/x/tabelle/wettbewerb/{tm_id}/saison_id/{saison}")
    out: dict[str, dict] = {}
    for row in page.css("table.items > tbody > tr"):
        vid = None
        for href in row.css("a::attr(href)"):
            m = re.search(r"/verein/(\d+)", str(href))
            if m:
                vid = m.group(1)
                break
        if not vid:
            continue
        c = [cell_text(td) for td in row.css("td")]
        tore = next((x for x in c if re.fullmatch(r"\d+:\d+", x)), None)
        if not tore:
            continue
        geschossen, kassiert = (int(x) for x in tore.split(":"))
        zahlen = [int(x) for x in c if x.isdigit()]
        spiele = zahlen[1] if len(zahlen) > 1 else None
        out[vid] = {
            "spiele": spiele,
            "tore": geschossen,
            "gegentore": kassiert,
            "punkte": zahlen[-1] if zahlen else None,
        }
    return out


def aktueller_kader(verein_id: str) -> dict[str, dict]:
    """Profildaten aus dem HEUTIGEN Kader eines Vereins.

    Die Kaderansicht einer vergangenen Saison fuehrt keine Vertragsspalte -
    Vertragsenden gibt es nur hier. Marktwerte sind auf beiden Seiten
    identisch (Transfermarkt zeigt immer den aktuellen Stand), Groesse und
    Fuss ohnehin.
    """
    page = fetch(f"/x/kader/verein/{verein_id}/plus/1")
    out: dict[str, dict] = {}
    for row in page.css("table.items > tbody > tr"):
        tds = row.css("td")
        if len(tds) < 12:
            continue
        pid = _spieler_id(row)
        if not pid:
            continue
        out[pid] = _felder_aus_zeile([cell_text(td) for td in tds])
    return out


def heutiger_kader(verein_id: str) -> tuple[str, dict[str, dict]]:
    """(Vereinsname, {spieler_id: Profil}) aus dem HEUTIGEN Kader.

    Wie aktueller_kader(), liefert aber zusaetzlich Name, Position und
    Alter - noetig fuer Neuzugaenge, die in unseren Daten noch gar nicht
    vorkommen. Die Spaltenlage fuer Position (4) und Alter (5) ist dieselbe
    wie in der Saisonansicht; alles Weitere wird am Inhalt erkannt.
    """
    page = fetch(f"/x/kader/verein/{verein_id}/plus/1")
    kopf = page.css("h1.data-header__headline-wrapper") or page.css("h1")
    name = cell_text(kopf[0]) if kopf else ""
    out: dict[str, dict] = {}
    for row in page.css("table.items > tbody > tr"):
        tds = row.css("td")
        if len(tds) < 12:
            continue
        pid = _spieler_id(row)
        if not pid:
            continue
        c = [cell_text(td) for td in tds]
        felder = _felder_aus_zeile(c)
        # Bei einem Leihspieler steht in der Spalte "Vertrag bis" das
        # LEIHENDE. Es als Vertragsende zu fuehren hiesse, ihn als
        # Auslaeufer auszuweisen, obwohl sein Vertrag beim Stammverein
        # weiterlaeuft - genau das war bei Denis Halinsky der Fall.
        leihe = _leihe_aus_zeile(row)
        if leihe:
            felder["vertrag_bis"] = None
        out[pid] = {
            "id": pid,
            "name": _spieler_name(row),
            "rueckennummer": _num(c[0]),
            "position": _pos(c[4]),
            "position_lang": c[4],
            "alter": _alter(c[5]),
            "leihe": leihe,
            **felder,
        }
    return name, out


def kader(verein_id: str, slug: str, saison: int) -> tuple[str, dict[str, dict]]:
    """(Vereinsname, Profildaten je Spieler-ID) fuer die angegebene Saison."""
    page = fetch(f"/{slug}/kader/verein/{verein_id}/plus/1?saison_id={saison}")

    kopf = page.css("h1.data-header__headline-wrapper") or page.css("h1")
    name = cell_text(kopf[0]) if kopf else slug.replace("-", " ").title()

    out: dict[str, dict] = {}
    for row in page.css("table.items > tbody > tr"):
        tds = row.css("td")
        if len(tds) < 13:
            continue
        pid = _spieler_id(row)
        if not pid:
            continue
        c = [cell_text(td) for td in tds]
        # Felder am INHALT erkennen, nicht an der Spaltennummer. Die
        # Kaderansicht einer vergangenen Saison hat eine Spalte mehr als die
        # aktuelle - mit festen Indizes landete die Koerpergroesse im Feld
        # "Fuss", die Groesse blieb leer und der Vertrag fehlte ganz.
        felder = _felder_aus_zeile(c)
        # Auch hier: bei einer Leihe ist das Datum das Leihende, nicht
        # das Vertragsende (siehe _leihe_aus_zeile).
        leihe = _leihe_aus_zeile(row)
        if leihe:
            felder["vertrag_bis"] = None
        out[pid] = {
            "id": pid,
            "name": _spieler_name(row),
            "rueckennummer": _num(c[0]),
            "position": _pos(c[4]),
            "position_lang": c[4],
            "alter": _alter(c[5]),
            "leihe": leihe,
            **felder,
        }
    return name, out


def leistung(verein_id: str, slug: str, saison: int,
             tm_liga: str) -> dict[str, dict]:
    """Saisonwerte je Spieler-ID - NUR AUS DIESER LIGA.

    Der Parameter reldata=<Wettbewerb>&<Saison> ist entscheidend: ohne ihn
    liefert Transfermarkt alle Pflichtspiele zusammen. Harry Kane stand so
    mit 51 Einsaetzen und 61 Toren in den Daten statt mit 31 und 36 aus der
    Bundesliga - Champions League und Pokal mitgezaehlt.

    Das verzerrte zweierlei: Spieler mit Europapokal wurden an Spielern
    ohne gemessen, und der Anteil an den Teamtoren rechnete Tore aus allen
    Wettbewerben gegen die Ligatore der Mannschaft.

    Spaltenregel (auf mehreren Vereinen geprueft): ab 'Im Kader' entspricht
    Kopfzeile[i] der Zelle[i+3]; davor liegen Bild- und Namensspalten.
    """
    page = fetch(
        f"/{slug}/leistungsdaten/verein/{verein_id}/plus/1"
        f"?reldata={tm_liga}%26{saison}"
    )
    out: dict[str, dict] = {}
    for row in page.css("table.items > tbody > tr"):
        tds = row.css("td")
        if len(tds) < 18:
            continue
        pid = _spieler_id(row)
        if not pid:
            continue
        c = [cell_text(td) for td in tds]
        einsaetze = _num(c[8])
        if not einsaetze:
            continue                       # Saison nicht fuer diesen Verein gespielt
        out[pid] = {
            "einsaetze": einsaetze,
            "tore": _num(c[9]) or 0,
            "vorlagen": _num(c[10]) or 0,
            "gelbe": _num(c[11]) or 0,
            "gelbrot": _num(c[12]) or 0,
            "rot": _num(c[13]) or 0,
            "minuten": _num(c[17]) or 0,
        }
    return out


# ------------------------------------------------------------------------ Lauf

def sammle(ligen: list, max_vereine: int | None) -> tuple[list[dict], list[dict]]:
    spieler: list[dict] = []
    bericht: list[dict] = []

    # Zeitbudget. Einzelne Abrufe koennen minutenlang haengen: curl beachtet
    # den gesetzten Timeout beim Verbindungsaufbau nicht zuverlaessig, und
    # ein blockierender C-Aufruf laesst sich aus Python nicht unterbrechen.
    # Statt das Ganze abstuerzen zu lassen, hoeren wir geordnet auf - dank
    # der Zusammenfuehrung behalten die uebrigen Ligen ihren letzten Stand.
    budget = float(os.environ.get("SCOUT_BUDGET_MIN", "0")) * 60
    start = time.monotonic()

    def zeit_um() -> bool:
        return bool(budget) and (time.monotonic() - start) > budget

    for lg in ligen:
        stand = {"liga": lg.name, "id": lg.frontend_id, "land": lg.land}

        if zeit_um():
            stand.update(status="uebersprungen", grund="Zeitbudget erschoepft",
                         spieler=0)
            bericht.append(stand)
            print(f"  [-] {lg.name}: Zeitbudget erschoepft, uebersprungen",
                  file=sys.stderr)
            continue
        try:
            clubs = vereine_der_liga(lg.tm_id, SAISON)
        except Exception as exc:
            stand.update(status="fehlt", grund=str(exc)[:150], spieler=0)
            bericht.append(stand)
            print(f"  [X] {lg.name}: {exc}", file=sys.stderr)
            continue

        if max_vereine:
            clubs = clubs[:max_vereine]

        # Ein Abruf je Liga liefert Spiele, Tore und Gegentore aller Vereine.
        # Ohne diese Werte gaebe es fuer Abwehrpositionen gar keinen
        # Leistungsbezug - individuelle Defensivdaten fuehrt die Quelle nicht.
        try:
            tabelle = liga_tabelle(lg.tm_id, SAISON)
        except Exception as exc:
            tabelle = {}
            print(f"  [!] {lg.name}: Tabelle nicht lesbar ({exc})", file=sys.stderr)

        vor = len(spieler)
        ok_clubs = 0
        ohne_leistung = 0
        for vid, slug in clubs:
            if zeit_um():
                print(f"  [-] {lg.name}: Zeitbudget waehrend der Liga erschoepft",
                      file=sys.stderr)
                break
            try:
                verein_name, profile = kader(vid, slug, SAISON)
                try:
                    stats = leistung(vid, slug, SAISON, lg.tm_id)
                except Exception as exc:
                    stats = {}                # Leistungsseite optional - aber
                    ohne_leistung += 1        # die Liga gilt dann nicht als vollstaendig
                    print(f"  [!] {lg.name} / {slug}: Leistungsdaten fehlen ({exc})",
                          file=sys.stderr)
                for pid, prof in profile.items():
                    if not prof["name"]:
                        continue
                    spieler.append({
                        **prof,
                        "verein": verein_name,
                        "verein_id": vid,
                        "liga": lg.name,
                        "liga_id": lg.frontend_id,
                        "land": lg.land,
                        "saison": f"{SAISON}/{str(SAISON + 1)[2:]}",
                        "leistung": stats.get(pid),
                        "team": tabelle.get(vid),
                    })
                ok_clubs += 1
            except Exception as exc:
                print(f"  [!] {lg.name} / {slug}: {exc}", file=sys.stderr)

        # Nur eine VOLLSTAENDIG gelesene Liga gilt als erneuert. Am 04.11.2026
        # fiel waehrend eines Laufs immer wieder das Netz aus; Ligen mit ein
        # paar gelesenen Vereinen galten als "ok" und ersetzten den ganzen
        # bisherigen Stand. Unvollstaendige heissen jetzt "teilweise" und
        # behalten in der Zusammenfuehrung ihren letzten vollstaendigen Stand.
        vollstaendig = bool(clubs) and ok_clubs == len(clubs) and not ohne_leistung
        stand.update(
            status="ok" if vollstaendig else ("teilweise" if ok_clubs else "fehlt"),
            vereine=f"{ok_clubs}/{len(clubs)}",
            spieler=len(spieler) - vor,
        )
        if ohne_leistung:
            stand["ohne_leistung"] = ohne_leistung
        bericht.append(stand)
        print(f"  [{'ok' if vollstaendig else '!'}] {lg.name}: {ok_clubs}/{len(clubs)} Vereine, "
              f"{len(spieler) - vor} Spieler"
              + (f", {ohne_leistung} ohne Leistungsdaten" if ohne_leistung else "")
              + ("" if vollstaendig else " - unvollstaendig"), file=sys.stderr)

    return spieler, bericht


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ligen", help="Komma-Liste von frontend_id, sonst alle")
    ap.add_argument("--max-vereine", type=int, help="nur die ersten N je Liga (Test)")
    ap.add_argument("--frisch", action="store_true",
                    help="Bestand verwerfen statt ergaenzen")
    ap.add_argument("--nur-kader", action="store_true",
                    help="nur die Kaderprofile der Saison neu lesen "
                         "(eine Seite je Verein), Leistungsdaten unberuehrt")
    ap.add_argument("--kader-aktuell", action="store_true",
                    help="Vertraege, Marktwerte und Wechsel aus den heutigen "
                         "Kadern nachziehen (nach dem Transferschluss)")
    ap.add_argument("--saison-aktuell", action="store_true",
                    help="Vereine und heutige Kader der laufenden Saison "
                         "(SCOUT_AKTUELL, sonst aus dem Datum) - Noten "
                         "bleiben aus SCOUT_SAISON")
    ap.add_argument("--nur-leistung", action="store_true",
                    help="nur die Leistungsdaten erneuern (eine Seite je "
                         "Verein statt zwei), Profile bleiben unangetastet")
    ap.add_argument("--nur-tabellen", action="store_true",
                    help="nur die Ligatabellen holen und dem Bestand "
                         "hinzufuegen (ein Abruf je Liga statt zwei je Verein)")
    args = ap.parse_args()

    ligen = LEAGUES
    if args.ligen:
        gewaehlt = [by_frontend_id(x.strip()) for x in args.ligen.split(",")]
        ligen = [lg for lg in gewaehlt if lg]

    # ------------------------------------------------------------------
    # Vereine und Kader der LAUFENDEN Saison, Noten weiter aus SAISON.
    #
    # Je Liga die Vereine der laufenden Saison, je Verein der heutige
    # Kader. Daraus bekommt jeder Spieler seinen heutigen Verein ("aktuell").
    # Die Leistungsdaten bleiben unberuehrt - sie stammen aus der Saison, in
    # der sie erspielt wurden, und auch ihr Percentil gilt weiter dort.
    #
    # Neuzugaenge aus Ligen, die hier nicht erfasst sind, kommen als
    # Datensatz OHNE Leistungsdaten hinzu: Sie gehoeren zum Kader, eine Note
    # laesst sich fuer sie aber nicht rechnen.
    # ------------------------------------------------------------------
    if args.saison_aktuell:
        if not os.path.exists(TARGET):
            print(f"{TARGET} fehlt - zuerst regulaer sammeln.", file=sys.stderr)
            return 1
        with gzip.open(TARGET, "rt", encoding="utf-8") as fh:
            bestand = json.load(fh)

        budget = float(os.environ.get("SCOUT_BUDGET_MIN", "0")) * 60
        start = time.monotonic()
        heute: dict[str, dict] = {}                  # spieler_id -> Kaderplatz
        neu_ligen: dict[str, list] = {}              # liga -> [{id, name}]
        vollstaendig: set[str] = set()               # Ligen ohne Luecke
        print(f"Vereine und Kader {AKTUELL}/{str(AKTUELL + 1)[2:]} fuer "
              f"{len(ligen)} Ligen ...", file=sys.stderr)

        for lg in ligen:
            try:
                clubs = vereine_der_liga(lg.tm_id, AKTUELL)
            except Exception as exc:
                print(f"  [X] {lg.name}: {exc}", file=sys.stderr)
                continue
            eintraege, luecke = [], False
            for vid, _slug in clubs:
                if budget and time.monotonic() - start > budget:
                    print(f"  [-] {lg.name}: Zeitbudget erschoepft",
                          file=sys.stderr)
                    luecke = True
                    break
                try:
                    name, kader_heute = heutiger_kader(vid)
                except Exception as exc:
                    print(f"  [!] {lg.name} / {vid}: {exc}", file=sys.stderr)
                    luecke = True
                    continue
                eintraege.append({"id": vid, "name": name})
                for pid, prof in kader_heute.items():
                    heute[pid] = {"verein": name, "verein_id": vid,
                                  "liga_id": lg.frontend_id, "profil": prof}
            neu_ligen[lg.frontend_id] = eintraege
            if not luecke and eintraege:
                vollstaendig.add(lg.frontend_id)
            print(f"  [ok] {lg.name}: {len(eintraege)}/{len(clubs)} Vereine",
                  file=sys.stderr)

        if not heute:
            print("Kein einziger Kader geladen - Bestand bleibt unangetastet.",
                  file=sys.stderr)
            return 1

        # Vereinslisten: nur erfolgreich geholte Ligen ersetzen
        ligen_aktuell = dict(bestand.get("ligen_aktuell") or {})
        ligen_aktuell.update({k: v for k, v in neu_ligen.items() if v})
        erfasste_vereine = {e["id"] for liste in ligen_aktuell.values()
                            for e in liste}
        alle_ligen_bekannt = {lg.frontend_id for lg in LEAGUES} <= set(ligen_aktuell)

        # Nur diese Felder werden aus dem heutigen Kader uebernommen.
        # Position bleibt, wie sie in der Notensaison war: die Note ist ein
        # Percentil innerhalb dieser Positionsgruppe und gilt nur dort.
        HEUTE_FELDER = ("vertrag_bis", "marktwert_eur", "groesse_cm", "fuss",
                        "rueckennummer")

        bekannt: set[str] = set()
        gefunden = gewechselt = weg = ausserhalb = 0
        for sp in bestand["spieler"]:
            pid = str(sp["id"])
            bekannt.add(pid)
            h = heute.get(pid)
            if h:
                sp["aktuell"] = {"verein": h["verein"],
                                 "verein_id": h["verein_id"],
                                 "liga_id": h["liga_id"]}
                for k in HEUTE_FELDER:
                    if h["profil"].get(k) is not None:
                        sp[k] = h["profil"][k]
                # Ausdruecklich setzen ODER entfernen: wer nicht mehr
                # ausgeliehen ist, darf den Vermerk nicht behalten. Ein
                # stehengebliebenes "Leihe bis 2026" haette ihn dauerhaft
                # aus der Auslaeufer-Suche herausgehalten.
                neu_leihe = h["profil"].get("leihe")
                if neu_leihe:
                    # Den Vertrag beim Stammverein (scripts/leihvertraege.py,
                    # ein Abruf je Spieler) behalten, solange es DIESELBE
                    # Leihe ist: gleicher Stammverein, gleiches Leihende.
                    # Aendert sich eins davon, ist die Angabe veraltet und
                    # wird beim naechsten Lauf neu geholt.
                    alt = sp.get("leihe") or {}
                    if (alt.get("von_id"), alt.get("bis")) == \
                            (neu_leihe.get("von_id"), neu_leihe.get("bis")):
                        for k in ("stammvertrag_bis", "stammvertrag_geprueft"):
                            if k in alt:
                                neu_leihe[k] = alt[k]
                    sp["leihe"] = neu_leihe
                    sp.pop("vertrag_bis", None)
                else:
                    sp.pop("leihe", None)
                sp.pop("nicht_mehr_im_kader", None)
                sp.pop("verein_ausserhalb", None)
                gefunden += 1
                if h["verein_id"] != sp["verein_id"]:
                    gewechselt += 1
                continue
            # Nicht in einem heutigen Kader. Beurteilen laesst sich das nur,
            # wenn seine letzte bekannte Liga in diesem Lauf LUECKENLOS
            # abgefragt wurde - sonst fehlt er vielleicht nur, weil sein
            # Verein nicht drankam.
            zuletzt = (sp.get("aktuell") or {}).get("liga_id") or sp["liga_id"]
            if zuletzt not in vollstaendig:
                continue
            sp.pop("aktuell", None)
            sp["nicht_mehr_im_kader"] = True
            weg += 1
            # Steht sein Verein selbst in keiner erfassten Liga mehr, hat
            # nicht der Spieler den Verein verlassen, sondern der Verein die
            # erfassten Ligen - etwa durch Abstieg in eine nicht erfasste.
            # Sagen laesst sich das nur, wenn die Vereinslisten ALLER Ligen
            # vorliegen: in einem Teillauf ueber die Bundesliga saehen
            # Heidenheim und St. Pauli sonst "ausserhalb" aus, bloss weil
            # die 2. Bundesliga nicht abgefragt wurde.
            if alle_ligen_bekannt:
                if sp["verein_id"] not in erfasste_vereine:
                    sp["verein_ausserhalb"] = True
                    ausserhalb += 1
                else:
                    sp.pop("verein_ausserhalb", None)

        # Neuzugaenge ohne Leistungsdaten in unserem Bestand
        neu = 0
        for pid, h in heute.items():
            if pid in bekannt:
                continue
            lg = by_frontend_id(h["liga_id"])
            bestand["spieler"].append({
                **h["profil"],
                "verein": h["verein"],
                "verein_id": h["verein_id"],
                "liga": lg.name if lg else h["liga_id"],
                "liga_id": h["liga_id"],
                "land": lg.land if lg else "",
                "saison": None,
                "leistung": None,
                "team": None,
                "ohne_leistung": True,
                "aktuell": {"verein": h["verein"],
                            "verein_id": h["verein_id"],
                            "liga_id": h["liga_id"]},
            })
            neu += 1

        bestand["ligen_aktuell"] = ligen_aktuell
        bestand["saison_aktuell"] = f"{AKTUELL}/{str(AKTUELL + 1)[2:]}"
        bestand["stand"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with gzip.open(TARGET, "wt", encoding="utf-8") as fh:
            json.dump(bestand, fh, ensure_ascii=False, separators=(",", ":"))
        print(f"\n{gefunden} Spieler einem heutigen Kader zugeordnet, davon "
              f"{gewechselt} mit Vereinswechsel; {weg} ohne heutigen Kader "
              f"(davon {ausserhalb}, deren Verein nicht mehr in erfassten "
              f"Ligen spielt); {neu} Neuzugaenge ohne Leistungsdaten.",
              file=sys.stderr)
        return 0

    # Kaderprofile der Saison neu einlesen. Noetig, weil die erste Fassung
    # feste Spaltennummern verwendete - in der Ansicht einer vergangenen
    # Saison sind die um eins verschoben, wodurch Groesse und Fuss vertauscht
    # landeten. Der Parser erkennt die Felder jetzt am Inhalt.
    if args.nur_kader:
        if not os.path.exists(TARGET):
            print(f"{TARGET} fehlt - zuerst regulaer sammeln.", file=sys.stderr)
            return 1
        with gzip.open(TARGET, "rt", encoding="utf-8") as fh:
            bestand = json.load(fh)

        clubs_je_liga: dict[str, set] = {}
        for sp in bestand["spieler"]:
            clubs_je_liga.setdefault(sp["liga_id"], set()).add(sp["verein_id"])

        gewaehlt = {lg.frontend_id: lg for lg in ligen}
        erneuert = 0
        for fid, clubs in clubs_je_liga.items():
            if fid not in gewaehlt:
                continue
            profile: dict[tuple, dict] = {}
            ok = 0
            for vid in clubs:
                try:
                    _, spieler = kader(vid, "x", SAISON)
                    for pid, felder in spieler.items():
                        profile[(vid, pid)] = felder
                    ok += 1
                except Exception as exc:
                    print(f"  [!] {gewaehlt[fid].name} / {vid}: {exc}",
                          file=sys.stderr)

            for sp in bestand["spieler"]:
                if sp["liga_id"] != fid:
                    continue
                neu_felder = profile.get((sp["verein_id"], sp["id"]))
                if not neu_felder:
                    continue
                # Nur ergaenzen, was fehlt - aus dem aktuellen Kader
                # stammende Vertragsdaten bleiben erhalten.
                for k, v in neu_felder.items():
                    if v is not None and not sp.get(k):
                        sp[k] = v
                erneuert += 1
            print(f"  [ok] {gewaehlt[fid].name}: {ok}/{len(clubs)} Vereine",
                  file=sys.stderr)

        bestand["stand"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with gzip.open(TARGET, "wt", encoding="utf-8") as fh:
            json.dump(bestand, fh, ensure_ascii=False, separators=(",", ":"))
        print(f"\n{erneuert} Kaderprofile neu gelesen", file=sys.stderr)
        return 0

    # Aktuelle Kader nachziehen. Gedacht fuer die Zeit nach dem
    # Transferschluss: Leistungsdaten der abgelaufenen Saison aendern sich
    # nie mehr, Vertraege, Marktwerte und Vereinszugehoerigkeit dagegen sehr
    # wohl. Ein Abruf je Verein.
    if args.kader_aktuell:
        if not os.path.exists(TARGET):
            print(f"{TARGET} fehlt - zuerst regulaer sammeln.", file=sys.stderr)
            return 1
        with gzip.open(TARGET, "rt", encoding="utf-8") as fh:
            bestand = json.load(fh)

        clubs_je_liga: dict[str, dict[str, str]] = {}
        for sp in bestand["spieler"]:
            clubs_je_liga.setdefault(sp["liga_id"], {})[sp["verein_id"]] = sp["verein"]

        gewaehlt = {lg.frontend_id: lg for lg in ligen}
        aktualisiert = abgaenge = 0
        for fid, clubs in clubs_je_liga.items():
            lg = gewaehlt.get(fid)
            if not lg:
                continue
            profile: dict[tuple, dict] = {}
            ok = 0
            for vid in clubs:
                try:
                    for pid, felder in aktueller_kader(vid).items():
                        profile[(vid, pid)] = felder
                    ok += 1
                except Exception as exc:
                    print(f"  [!] {lg.name} / {vid}: {exc}", file=sys.stderr)

            for sp in bestand["spieler"]:
                if sp["liga_id"] != fid:
                    continue
                felder = profile.get((sp["verein_id"], sp["id"]))
                if felder:
                    sp.update({k: v for k, v in felder.items() if v is not None})
                    sp.pop("nicht_mehr_im_kader", None)
                    aktualisiert += 1
                elif ok:
                    # Steht nicht mehr im Kader seines Vereins - fuer
                    # Scouting eine Information, kein Fehler.
                    sp["nicht_mehr_im_kader"] = True
                    abgaenge += 1
            print(f"  [ok] {lg.name}: {ok}/{len(clubs)} Vereine", file=sys.stderr)

        bestand["stand"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with gzip.open(TARGET, "wt", encoding="utf-8") as fh:
            json.dump(bestand, fh, ensure_ascii=False, separators=(",", ":"))
        print(f"\n{aktualisiert} Profile aktualisiert, {abgaenge} Spieler nicht "
              f"mehr im Kader ihres Vereins", file=sys.stderr)
        return 0

    # Nur die Leistungsdaten erneuern. Noetig geworden, weil sie bis dahin
    # alle Wettbewerbe umfassten; die Kaderprofile bleiben gueltig.
    if args.nur_leistung:
        if not os.path.exists(TARGET):
            print(f"{TARGET} fehlt - zuerst regulaer sammeln.", file=sys.stderr)
            return 1
        with gzip.open(TARGET, "rt", encoding="utf-8") as fh:
            bestand = json.load(fh)

        # Vereine je Liga aus dem Bestand, kein zusaetzlicher Abruf noetig
        clubs_je_liga: dict[str, dict[str, str]] = {}
        for sp in bestand["spieler"]:
            clubs_je_liga.setdefault(sp["liga_id"], {})[sp["verein_id"]] = sp["verein"]

        gewaehlt = {lg.frontend_id: lg for lg in ligen}
        erneuert = 0
        for fid, clubs in clubs_je_liga.items():
            lg = gewaehlt.get(fid)
            if not lg:
                continue
            neu_stats: dict[str, dict] = {}
            ok = 0
            for vid in clubs:
                try:
                    slug = "x"          # Transfermarkt ignoriert den Namensteil
                    neu_stats.update({(vid, k): v for k, v in
                                      leistung(vid, slug, SAISON, lg.tm_id).items()})
                    ok += 1
                except Exception as exc:
                    print(f"  [!] {lg.name} / {vid}: {exc}", file=sys.stderr)
            for sp in bestand["spieler"]:
                if sp["liga_id"] != fid:
                    continue
                treffer = neu_stats.get((sp["verein_id"], sp["id"]))
                sp["leistung"] = treffer
                if treffer:
                    erneuert += 1
            print(f"  [ok] {lg.name}: {ok}/{len(clubs)} Vereine", file=sys.stderr)

        bestand["stand"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with gzip.open(TARGET, "wt", encoding="utf-8") as fh:
            json.dump(bestand, fh, ensure_ascii=False, separators=(",", ":"))
        print(f"\n{erneuert} Spieler mit Ligawerten erneuert", file=sys.stderr)
        return 0

    # Nur die Mannschaftswerte nachtragen. Die Tabelle einer Liga ist ein
    # einziger Abruf - fuer alle 33 Ligen also 33 statt rund 1200 Seiten.
    if args.nur_tabellen:
        if not os.path.exists(TARGET):
            print(f"{TARGET} fehlt - zuerst regulaer sammeln.", file=sys.stderr)
            return 1
        with gzip.open(TARGET, "rt", encoding="utf-8") as fh:
            bestand = json.load(fh)

        tabellen: dict[str, dict] = {}
        for lg in ligen:
            try:
                t = liga_tabelle(lg.tm_id, SAISON)
                tabellen[lg.frontend_id] = t
                print(f"  [ok] {lg.name}: {len(t)} Vereine", file=sys.stderr)
            except Exception as exc:
                print(f"  [X] {lg.name}: {exc}", file=sys.stderr)

        getroffen = 0
        for sp in bestand["spieler"]:
            t = tabellen.get(sp.get("liga_id"), {}).get(sp.get("verein_id"))
            if t:
                sp["team"] = t
                getroffen += 1

        bestand["stand"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with gzip.open(TARGET, "wt", encoding="utf-8") as fh:
            json.dump(bestand, fh, ensure_ascii=False, separators=(",", ":"))
        print(f"\n{getroffen} Spieler mit Mannschaftswerten versehen "
              f"-> {os.path.relpath(TARGET)}", file=sys.stderr)
        return 0

    print(f"Sammle {len(ligen)} Ligen, Saison {SAISON}/{str(SAISON + 1)[2:]} ...",
          file=sys.stderr)
    oben: dict = {}
    spieler, bericht = sammle(ligen, args.max_vereine)

    if not spieler:
        print("Kein einziger Spieler geladen - vorhandene Datei bleibt "
              "unangetastet.", file=sys.stderr)
        return 1

    # Bereits vorhandene Ligen erhalten, sofern sie in diesem Lauf nicht
    # VOLLSTAENDIG erneuert wurden. So laesst sich der Bestand schrittweise
    # erweitern, und eine Liga, die heute ganz oder teilweise ausfaellt,
    # behaelt ihren letzten Stand. Bis 11.11.2026 zaehlte jede angefragte
    # Liga als erneuert - ein Volllauf mit Netzausfall hat so am 04.11.2026
    # die Leistungsdaten von 25 Ligen verworfen (17.210 -> 3.713 Spieler).
    if not args.frisch and os.path.exists(TARGET):
        try:
            with gzip.open(TARGET, "rt", encoding="utf-8") as fh:
                alt = json.load(fh)
            alt_ligen = {s.get("liga_id") for s in alt.get("spieler", [])}
            neu_ids = {q["id"] for q in bericht if q.get("status") == "ok"}
            # Unvollstaendig, aber noch nie gesammelt: dann lieber der Teil
            # als gar nichts.
            neu_ids |= {q["id"] for q in bericht
                        if q.get("status") == "teilweise" and q["id"] not in alt_ligen}
            verworfen = {q["id"] for q in bericht if q["id"] not in neu_ids}
            if verworfen:
                print(f"  {len(verworfen)} Ligen nicht vollstaendig gelesen - sie behalten "
                      f"ihren letzten Stand: {', '.join(sorted(verworfen))}", file=sys.stderr)
            spieler = [s for s in spieler if s.get("liga_id") in neu_ids]
            bericht = [q for q in bericht if q["id"] in neu_ids]
            behalten = [s for s in alt.get("spieler", [])
                        if s.get("liga_id") not in neu_ids]
            alt_bericht = [q for q in alt.get("quellen", [])
                           if q.get("id") not in neu_ids]
            if behalten:
                print(f"  {len(behalten)} Spieler aus {len(alt_bericht)} frueheren "
                      f"Ligen uebernommen", file=sys.stderr)

            # Angesammeltes am Spieler retten.
            #
            # sammle() baut jeden Datensatz neu auf und kennt nur die Felder
            # der Kader- und Leistungsseite. Alles, was spaeter dazukam -
            # Verletzungshistorie, Vertragsende, xG - stuende danach nicht
            # mehr da. Bei einem Teillauf faellt das nicht auf, weil die
            # uebrigen Ligen unangetastet bleiben; ein VOLLLAUF dagegen
            # loeschte den gesamten Bestand: allein die Verletzungshistorien
            # sind rund zehn Stunden Abrufe. Deshalb werden sie hier ueber
            # die Spieler-ID zurueckgetragen.
            #
            # nicht_mehr_im_kader bleibt bewusst aussen vor: dieser Vermerk
            # gilt fuer einen Stichtag und wird von --kader-aktuell neu
            # gesetzt; alt uebernommen behauptete er einen Abgang, den es
            # laengst nicht mehr gibt.
            ANGESAMMELT = ("verletzungen", "vertrag", "vertrag_scan", "xg",
                           "bild", "aktuell", "verein_ausserhalb", "duelle", "fotmob")
            frueher = {}
            for s_alt in alt.get("spieler", []):
                vorrat = {k: s_alt[k] for k in ANGESAMMELT if s_alt.get(k)}
                if vorrat:
                    frueher.setdefault(str(s_alt.get("id")), {}).update(vorrat)
            gerettet = 0
            for s_neu in spieler:
                vorrat = frueher.get(str(s_neu.get("id")))
                if vorrat:
                    for k, v in vorrat.items():
                        s_neu.setdefault(k, v)
                    gerettet += 1
            if gerettet:
                print(f"  {gerettet} Spieler mit Verletzungs-, Vertrags- und "
                      f"xG-Daten aus dem Bestand ergaenzt", file=sys.stderr)

            spieler = behalten + spieler
            bericht = alt_bericht + bericht
            # Was auf oberster Ebene steht, gehoert zu keiner einzelnen Liga
            # und muss einen Sammellauf ueberstehen: die Adressbasis der
            # Portraits und die Vereinslisten der laufenden Saison.
            oben = {k: alt[k] for k in ("bild_basis", "ligen_aktuell",
                                        "saison_aktuell") if alt.get(k)}
        except (OSError, ValueError) as exc:
            print(f"  Bestand nicht lesbar, schreibe neu: {exc}", file=sys.stderr)

    bericht.sort(key=lambda q: q.get("liga", ""))

    os.makedirs(os.path.dirname(TARGET), exist_ok=True)
    with gzip.open(TARGET, "wt", encoding="utf-8") as fh:
        json.dump({
            "stand": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "saison": f"{SAISON}/{str(SAISON + 1)[2:]}",
            "quellen": bericht,
            **oben,
            "spieler": spieler,
        }, fh, ensure_ascii=False, separators=(",", ":"))

    mit_stats = sum(1 for s in spieler if s.get("leistung"))
    print(f"\n{len(spieler)} Spieler geschrieben ({mit_stats} mit Saisonwerten) "
          f"-> {os.path.relpath(TARGET)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
