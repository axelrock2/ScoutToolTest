#!/usr/bin/env python3
"""Macht die abgeschlossene Saison zur Notensaison - einmal im Jahr, von selbst.

Warum es das braucht
--------------------
Die Note beruht auf einer abgeschlossenen Saison (data/players_raw.json.gz,
bis Juli 2027: 2025/26), gemischt mit der laufenden (players_raw_<Jahr>).
Im Juli beginnt eine neue Saison. Ohne Wechsel hiesse das: 2025/26 plus
2027/28 - die ganze Saison 2026/27 fiele heraus. mische_noten.py liesse
die Noten deshalb ungemischt, sie stuenden wieder auf 2025/26.

Was der Wechsel tut
-------------------
  * Die Leistungsdaten der abgeschlossenen Saison (players_raw_2026.json.gz,
    samt FotMob-Werten) werden die neue Notensaison.
  * Uebernommen wird aus der alten Datei, was nicht an einer Saison haengt,
    sondern am Spieler: heutiger Verein ("aktuell"), Vertrag und
    Vertragsabruf, Leihe, Marktwert, Foto, Verletzungen.
  * NICHT uebernommen werden Werte der alten Saison: Sofascore ("sofa",
    "duelle"), Understat ("xg") - sie gehoeren zu 2025/26 und stuenden
    sonst neben Leistungsdaten von 2026/27.
  * Wer in der abgeschlossenen Saison nicht in einer erfassten Liga
    gespielt hat, heute aber in einem erfassten Kader steht, bleibt als
    Kaderspieler ohne Note (wie ein Neuzugang). Wer weder gespielt hat noch
    in einem Kader steht, entfaellt.
  * Die alte Datei bleibt in der Git-Historie; der neue Bestand vermerkt,
    aus welchem Commit sie stammt.

Faellig ist der Wechsel, sobald die laufende Saison mindestens zwei Jahre
ueber der Notensaison liegt und die Datei der Saison dazwischen vorliegt.
Der Wochenlauf ruft das Skript vor dem Kaderschritt auf; ist nichts zu
tun, sagt es das und aendert nichts.

    python3 scripts/saisonwechsel.py             # nur wenn faellig
    python3 scripts/saisonwechsel.py --pruefen   # sagen, was geschaehe
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone

HIER = os.path.dirname(os.path.abspath(__file__))
DATEN = os.path.join(HIER, "..", "data")

# Am Spieler, nicht an der Saison: wird aus der alten Notensaison uebernommen.
# vertrag_bis, Leihe und Marktwert dort, wo der Kaderschritt sie woechentlich
# nachfuehrt - sie sind dort juenger als in der Leistungsdatei.
SPIELERFELDER = ("aktuell", "vertrag", "vertrag_scan", "vertrag_bis", "leihe",
                 "marktwert_eur", "rueckennummer", "groesse_cm", "fuss",
                 "bild", "verletzungen", "verein_ausserhalb",
                 "nicht_mehr_im_kader")
# Werte der alten Saison - duerfen nicht mitwandern.
SAISONFELDER = ("sofa", "duelle", "xg", "fotmob")
# Oberste Ebene: bleibt aus der alten Datei (Kader- und Bildstand).
OBEN_BEHALTEN = ("bild_basis", "ligen_aktuell", "saison_aktuell",
                 "bilder_geprueft")


def laufende_saison() -> int:
    h = date.today()
    return h.year if h.month >= 7 else h.year - 1


def startjahr(saison: str | None) -> int | None:
    m = re.match(r"^(20\d\d)/", str(saison or ""))
    return int(m.group(1)) if m else None


def lies(pfad: str) -> dict:
    with gzip.open(pfad, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def commit_von(pfad: str) -> str | None:
    r = subprocess.run(["git", "log", "-1", "--format=%h", "--", pfad],
                       capture_output=True, text=True, cwd=os.path.join(HIER, ".."))
    return r.stdout.strip() or None


def wechsle(alt: dict, quelle: dict, herkunft: str | None) -> tuple[dict, dict]:
    alt_je_id = {str(s["id"]): s for s in alt["spieler"]}
    neu_spieler, zaehl = [], {"aus_quelle": 0, "uebernommen": 0,
                              "nur_kader": 0, "entfallen": 0}
    gesehen = set()
    for s in quelle["spieler"]:
        sid = str(s["id"])
        # Doppeleintraege (Wechsel innerhalb der Saison) bleiben, wie die
        # Quelle sie fuehrt; compute_grades.py fasst sie zusammen.
        gesehen.add(sid)
        # Die FotMob-Werte der Quelle gehoeren zu IHRER Saison und bleiben.
        n = {k: v for k, v in s.items() if k not in SAISONFELDER or k == "fotmob"}
        a = alt_je_id.get(sid)
        if a:
            for k in SPIELERFELDER:
                if k in a:
                    n[k] = a[k]
                elif k in ("leihe", "nicht_mehr_im_kader", "verein_ausserhalb") \
                        and a.get("aktuell"):
                    # Der Kaderschritt fuehrt diese Vermerke - steht er in
                    # einem heutigen Kader ohne sie, gelten sie nicht.
                    n.pop(k, None)
            zaehl["uebernommen"] += 1
        neu_spieler.append(n)
        zaehl["aus_quelle"] += 1

    for sid, a in alt_je_id.items():
        if sid in gesehen:
            continue
        if not a.get("aktuell"):
            zaehl["entfallen"] += 1
            continue
        # Steht heute in einem erfassten Kader, hat in der abgeschlossenen
        # Saison aber nicht in einer erfassten Liga gespielt.
        n = {k: v for k, v in a.items() if k not in SAISONFELDER}
        n.update({"saison": None, "leistung": None, "team": None,
                  "ohne_leistung": True})
        neu_spieler.append(n)
        zaehl["nur_kader"] += 1

    neu = {k: v for k, v in quelle.items() if k != "spieler"}
    for k in OBEN_BEHALTEN:
        if k in alt:
            neu[k] = alt[k]
    neu["stand"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    neu["saisonwechsel"] = {"am": date.today().isoformat(),
                            "von": alt.get("saison"), "nach": quelle.get("saison"),
                            **({"vorher_commit": herkunft} if herkunft else {}),
                            **zaehl}
    neu["spieler"] = neu_spieler
    return neu, zaehl


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pruefen", action="store_true", help="nichts schreiben")
    ap.add_argument("--basis", default=os.path.join(DATEN, "players_raw.json.gz"))
    ap.add_argument("--quelle", default="", help="Vorgabe: players_raw_<Basisjahr+1>")
    ap.add_argument("--ziel", default="", help="Vorgabe: --basis ueberschreiben")
    ap.add_argument("--laufend", type=int, default=0,
                    help="Startjahr der laufenden Saison (Vorgabe: aus dem Datum)")
    args = ap.parse_args()

    if not os.path.exists(args.basis):
        print(f"{args.basis} fehlt.", file=sys.stderr)
        return 1
    alt = lies(args.basis)
    basisjahr = startjahr(alt.get("saison"))
    laufend = args.laufend or laufende_saison()
    if basisjahr is None:
        print(f"Notensaison unbekannt ({alt.get('saison')!r}) - kein Wechsel.", file=sys.stderr)
        return 1
    if laufend < basisjahr + 2:
        print(f"Kein Saisonwechsel faellig: Notensaison {alt.get('saison')}, "
              f"laufend {laufend}/{str(laufend + 1)[2:]}.")
        return 0
    quelle_pfad = args.quelle or os.path.join(DATEN, f"players_raw_{basisjahr + 1}.json.gz")
    if not os.path.exists(quelle_pfad):
        print(f"[X] Saisonwechsel faellig, aber {quelle_pfad} fehlt - "
              f"Notensaison bleibt {alt.get('saison')}.", file=sys.stderr)
        return 1
    quelle = lies(quelle_pfad)
    if startjahr(quelle.get("saison")) != basisjahr + 1:
        print(f"[X] {quelle_pfad} enthaelt {quelle.get('saison')}, erwartet "
              f"{basisjahr + 1} - kein Wechsel.", file=sys.stderr)
        return 1
    # Sicherung gegen eine unvollstaendige Saisondatei: sie muss wenigstens
    # halb so viele Spieler fuehren wie die bisherige Notensaison mit
    # Leistungsdaten. Sonst lieber laut nicht wechseln.
    mit_leistung = sum(1 for s in alt["spieler"] if s.get("leistung"))
    if len(quelle["spieler"]) < 0.5 * mit_leistung:
        print(f"[X] {quelle_pfad} fuehrt nur {len(quelle['spieler'])} Spieler "
              f"(bisher {mit_leistung} mit Leistungsdaten) - kein Wechsel.", file=sys.stderr)
        return 1

    neu, z = wechsle(alt, quelle, commit_von(args.basis))
    text = (f"Saisonwechsel {alt.get('saison')} -> {quelle.get('saison')}: "
            f"{z['aus_quelle']} Spieler mit Leistungsdaten, davon {z['uebernommen']} "
            f"mit Vertrag/Kader/Foto aus dem alten Bestand; {z['nur_kader']} Kaderspieler "
            f"ohne Einsatz in {quelle.get('saison')}; {z['entfallen']} entfallen "
            f"(weder Einsatz noch heutiger Kader).")
    if args.pruefen:
        print("PRUEFEN - nichts geschrieben. " + text)
        return 0
    ziel = args.ziel or args.basis
    tmp = ziel + ".neu"
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(neu, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, ziel)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
