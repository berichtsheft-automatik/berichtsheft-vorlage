"""Berichtsheft-Automatik fuer azubiheft.de.

Traegt jeden Werktag die eingestellten Zeiten mit einem Platzhalter-Text ein.
Sendet nie etwas zur Freigabe an den Ausbilder.

Aufruf:
  python berichtsheft.py              Zeiten eintragen (laeuft automatisch)
  python berichtsheft.py --vorschlag  Login pruefen und Zeiten aus alten Wochen lesen
"""
import base64
import html
import json
import os
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import holidays
import requests
from bs4 import BeautifulSoup

BASIS = os.environ.get("AZUBI_BASIS", "https://www.azubiheft.de")
ORDNER = Path(__file__).parent
TAGE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag"]
GANZTAGS = ["Urlaub", "Feiertag", "Arbeitsunfähig", "Frei"]
GESPERRT = {"5", "9"}  # beim Ausbilder / genehmigt
WOCHEN_ZURUECK = 8


class Zukunft(Exception):
    pass


class LoginFehler(Exception):
    pass


class NichtUnterstuetzt(Exception):
    pass


def heute_berlin():
    return datetime.now(ZoneInfo("Europe/Berlin")).date()


def login():
    nutzer, passwort = os.environ.get("AZUBI_USER", ""), os.environ.get("AZUBI_PASS", "")
    if not nutzer or not passwort:
        raise LoginFehler("Es fehlen E-Mail oder Passwort.")
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0 (X11; Linux x86_64) berichtsheft-automatik"
    url = BASIS + "/Login.aspx"
    r = s.get(url, timeout=30)
    r.raise_for_status()
    seite = BeautifulSoup(r.text, "html.parser")
    daten = {i["name"]: i.get("value", "") for i in seite.select("input[type=hidden][name]")
             if "Cookie" not in i["name"]}
    p = "ctl00$ContentPlaceHolder1$"
    daten.update({p + "txt_Benutzername": nutzer, p + "txt_Passwort": passwort,
                  p + "chk_Persistent": "on", p + "cmd_Login": "Anmelden"})
    s.post(url, data=daten, timeout=30).raise_for_status()
    return s


def lies_tag(s, tag):
    """Liest einen Tag. Gibt (info, zeilen, arten) zurueck."""
    r = s.get(f"{BASIS}/Azubi/WriteBericht.aspx?Datum={tag:%Y%m%d}", timeout=30)
    r.raise_for_status()
    seite = BeautifulSoup(r.text, "html.parser")
    info = seite.find(id="lbl_Datum")
    if info is None:
        raise LoginFehler("E-Mail oder Passwort sind falsch.")
    if info.get("data-selektiertes-datum") != f"{tag:%Y%m%d}":
        raise RuntimeError(f"Azubiheft zeigt einen anderen Tag als {tag}.")
    if info.get("data-br-art", "TB") != "TB":
        raise NichtUnterstuetzt("Dein Azubiheft nutzt Wochenberichte statt Tagesberichte. "
                                "Das kann die Automatik noch nicht.")
    tabelle = seite.find(id="divTB")
    if tabelle is not None and tabelle.get("data-std-opt") == "0":
        raise NichtUnterstuetzt("Dein Azubiheft hat keine Stunden-Angaben. "
                                "Das kann die Automatik noch nicht.")
    arten = {}
    for e in seite.select('[onclick^="setArt"]'):
        if e.get("id", "").startswith("c") and e["id"][1:].isdigit():
            arten[int(e["id"][1:])] = e.get_text(strip=True)
    zeilen = []
    for z in seite.select("#GridViewTB .activityItem"):
        if z.get("data-seq") == "-1":  # unsichtbare Vorlage-Zeile
            continue
        text = z.select_one(".row7")
        teile = [d.get_text(" ", strip=True) for d in text.find_all("div", recursive=False)]
        zeilen.append({"seq": z["data-seq"], "art": int(z.select_one(".row1")["data-artid"]),
                       "dauer": z.select_one(".row2")["data-dauer"],
                       "text": "\n".join(teile) if teile else text.get_text(" ", strip=True)})
    return info, zeilen, arten


def speichern(s, tag, seq, art, dauer, text):
    info, _, _ = lies_tag(s, tag)  # frischer Status direkt vor dem Schreiben
    if info["data-br-status"] in GESPERRT:
        raise RuntimeError(f"{tag} ist inzwischen gesperrt.")
    inhalt = "".join(f"<div>{html.escape(t, quote=False) or '<br>'}</div>" for t in text.split("\n"))
    r = s.post(f"{BASIS}/Azubi/XMLHttpRequest.ashx", timeout=30,
               params={"Datum": f"{tag:%Y%m%d}", "BrNr": info["data-br-nr"],
                       "BrSt": info["data-br-status"], "BrVorh": info["data-br-vorhanden"],
                       "T": int(time.time() * 1000)},
               headers={"x-my-ajax-request": "ajax", "Origin": BASIS,
                        "Referer": f"{BASIS}/Azubi/WriteBericht.aspx?Datum={tag:%Y%m%d}"},
               files={k: (None, str(v)) for k, v in {
                   "disablePaste": 0, "Seq": seq, "Art_ID": art, "Abt_ID": 0, "Dauer": dauer,
                   "Inhalt": base64.b64encode(inhalt.encode()).decode(),
                   "jsVer": 13, "ZeilenIndex": 1}.items()})
    r.raise_for_status()
    if "Zukunft" in r.text:
        raise Zukunft
    if "OK" not in r.text:
        raise RuntimeError(f"Azubiheft hat {tag} abgelehnt: {r.text[:300]}")


def minuten(dauer):
    return int(dauer[:2]) * 60 + int(dauer[3:])


def volle_zeit(plan):
    m = sum(minuten(b["dauer"]) for b in plan)
    return f"{m // 60:02d}:{m % 60:02d}"


def art_id(arten, name):
    for i, n in arten.items():
        if n == name:
            return i
    raise RuntimeError(f"Tätigkeitsart „{name}“ gibt es in deinem Azubiheft nicht.")


def bearbeite(s, tag, plan, eintrag, einst):
    """eintrag: {"art": "Urlaub"} oder {"texte": [...]}, optional "ueberschreiben": true"""
    eintrag = eintrag or {}
    platzhalter = einst["platzhalter"]
    feiertage = holidays.Germany(subdiv=einst["bundesland"], years=tag.year, language="de")
    if tag in feiertage and not eintrag:
        eintrag = {"art": "Feiertag"}
    if not plan and not eintrag:
        return "kein Eintrag eingestellt"
    info, zeilen, arten = lies_tag(s, tag)
    if info["data-br-status"] in GESPERRT:
        return "gesperrt (beim Ausbilder oder genehmigt)"
    ueber = eintrag.get("ueberschreiben", False)

    if eintrag.get("art"):  # ganzer Tag: Urlaub, krank, Feiertag ...
        name = eintrag["art"]
        soll = [(art_id(arten, name), volle_zeit(plan) if plan else "07:40", eintrag.get("text", name))]
    else:
        texte = eintrag.get("texte") or []
        if len(texte) > len(plan):
            raise RuntimeError(f"{tag}: {len(texte)} Texte, aber nur {len(plan)} Blöcke.")
        texte = texte + [None] * (len(plan) - len(texte))
        soll = [(b["art_id"], b["dauer"], t or platzhalter) for b, t in zip(plan, texte)]

    ist = [(z["art"], z["dauer"]) for z in zeilen]
    if ist != [(a, d) for a, d, _ in soll]:
        # Andere Aufteilung: nur anfassen, wenn leer, nur Platzhalter oder ausdruecklich gewollt
        if zeilen and not (eintrag and (ueber or all(z["text"] == platzhalter for z in zeilen))):
            return "schon von Hand ausgefüllt"
        for a, d, t in soll:
            speichern(s, tag, 0, a, d, t)
        for z in zeilen:  # alte erst loeschen, wenn die neuen drin sind
            speichern(s, tag, -int(z["seq"]), z["art"], z["dauer"], z["text"])
        aktion = "eingetragen"
    else:
        aktion = "nichts zu tun"
        for z, (a, d, t) in zip(zeilen, soll):
            if t != platzhalter and t != z["text"] and (z["text"] == platzhalter or ueber):
                speichern(s, tag, z["seq"], a, d, t)
                aktion = "Text eingetragen"

    if aktion != "nichts zu tun":  # Kontrolle: steht es wirklich so drin?
        _, neu, _ = lies_tag(s, tag)
        if [(z["art"], z["dauer"]) for z in neu] != [(a, d) for a, d, _ in soll]:
            raise RuntimeError(f"Kontrolle für {tag} fehlgeschlagen, bitte im Azubiheft nachsehen.")
    return aktion


def lade_einstellungen():
    datei = ORDNER / "einstellungen.json"
    if not datei.exists():
        return None
    return json.loads(datei.read_text("utf-8"))


def eintragen(heute=None):
    einst = lade_einstellungen()
    if einst is None:
        print("Noch nicht eingerichtet. Nichts zu tun.")
        return
    if not einst.get("aktiv", True):
        print("Automatik ist abgeschaltet. Nichts zu tun.")
        return
    if not os.environ.get("AZUBI_USER") or not os.environ.get("AZUBI_PASS"):
        print("Noch kein Azubiheft-Login hinterlegt. Nichts zu tun.")
        return
    heute = heute or heute_berlin()
    montag = heute - timedelta(days=heute.weekday())
    tage = {montag + timedelta(days=i) for i in range(5)}
    eintraege = {}
    for datei in (ORDNER / "eintraege").glob("*.json"):
        tag = date.fromisoformat(datei.stem)
        if heute - timedelta(days=14) <= tag <= montag + timedelta(days=4) and tag.weekday() < 5:
            eintraege[tag] = json.loads(datei.read_text("utf-8"))
    s = login()
    for tag in sorted(tage | set(eintraege)):
        name = TAGE[tag.weekday()]
        try:
            print(f"{name}, {tag:%d.%m.%Y}: "
                  f"{bearbeite(s, tag, einst['zeiten'].get(name, []), eintraege.get(tag), einst)}")
        except Zukunft:
            print(f"{name}, {tag:%d.%m.%Y}: noch gesperrt (Zukunft)")
            if tag <= heute:
                sys.exit("FEHLER: Der heutige Tag wurde als Zukunft abgelehnt.")


def vorschlag(heute=None):
    """Liest die letzten Wochen und schlaegt pro Wochentag die haeufigsten Zeiten vor."""
    heute = heute or heute_berlin()
    montag = heute - timedelta(days=heute.weekday())
    s = login()
    muster = {name: [] for name in TAGE}
    arten = {}
    tage = [montag - timedelta(weeks=w) + timedelta(days=d)
            for w in range(WOCHEN_ZURUECK, -1, -1) for d in range(5)]
    for tag in tage:
        if tag >= heute:
            continue
        _, zeilen, a = lies_tag(s, tag)
        arten.update(a)
        if not zeilen:
            continue
        if all(arten.get(z["art"]) in GANZTAGS for z in zeilen):
            continue
        muster[TAGE[tag.weekday()]].append((tag, tuple((z["art"], z["dauer"]) for z in zeilen)))
    if not arten:
        _, _, arten = lies_tag(s, heute)
    zeiten, abweichungen = {}, []
    for name in TAGE:
        liste = muster[name]
        if not liste:
            zeiten[name] = []
            continue
        zaehler = Counter(m for _, m in liste)
        bestes = max(zaehler.values())
        # bei Gleichstand gewinnt das neueste Muster
        gewinner = next(m for _, m in reversed(liste) if zaehler[m] == bestes)
        zeiten[name] = [{"art_id": a, "art": arten.get(a, str(a)), "dauer": d} for a, d in gewinner]
        for tag, m in liste:
            if m != gewinner:
                abweichungen.append({"datum": tag.isoformat(), "tag": name,
                                     "bloecke": [{"art": arten.get(a, str(a)), "dauer": d}
                                                 for a, d in m]})
    return {"zeiten": zeiten, "abweichungen": abweichungen,
            "arten": [{"id": i, "name": n} for i, n in sorted(arten.items())],
            "gelesene_tage": sum(len(v) for v in muster.values())}


def main():
    if "--vorschlag" in sys.argv:
        kennung = os.environ.get("KENNUNG", "")
        try:
            ergebnis = {"ok": True, **vorschlag()}
        except LoginFehler as e:
            ergebnis = {"ok": False, "fehler": "login", "meldung": str(e)}
        except NichtUnterstuetzt as e:
            ergebnis = {"ok": False, "fehler": "nicht_unterstuetzt", "meldung": str(e)}
        except Exception as e:  # noqa: BLE001
            ergebnis = {"ok": False, "fehler": "unbekannt",
                        "meldung": f"Azubiheft war nicht erreichbar oder hat sich geändert ({e})."}
        ergebnis["kennung"] = kennung
        ergebnis["zeit"] = datetime.now(ZoneInfo("Europe/Berlin")).isoformat(timespec="seconds")
        (ORDNER / "vorschlag.json").write_text(
            json.dumps(ergebnis, ensure_ascii=False, indent=2) + "\n", "utf-8")
        print(json.dumps({k: v for k, v in ergebnis.items() if k != "arten"}, ensure_ascii=False)[:2000])
        return
    try:
        eintragen()
    except LoginFehler as e:
        sys.exit(f"FEHLER: {e}")
    except NichtUnterstuetzt as e:
        sys.exit(f"FEHLER: {e}")


if __name__ == "__main__":
    main()
