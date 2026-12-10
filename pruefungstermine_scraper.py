#!/usr/bin/env python3
"""
LFU:online Prüfungstermine Scraper – Universität Innsbruck
Studien: siehe PROGRAMMES (Master Pharmazie, Master Pharmaceutical Sciences)

Scrapt täglich alle Prüfungstermine inkl. Anmeldezeiträume, kategorisiert
nach Modul und Lehrveranstaltung, erzeugt pro Studium einen Kalender-Feed
(docs/<studium>.ics) und sendet eine HTML-E-Mail, sobald sich etwas ändert.

Einrichtung:
  1. pip install requests beautifulsoup4 lxml schedule python-dotenv
  2. .env-Datei erstellen (siehe .env.example)
  3. python pruefungstermine_scraper.py
"""

import os
import re
import sys
import json
import time
import logging
import smtplib
from datetime import datetime
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Optional

import requests
from bs4 import BeautifulSoup
import schedule

from ics_export import write_calendar

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv optional

# ─── KONFIGURATION ────────────────────────────────────────────────────────────

BASE_URL = "https://lfuonline.uibk.ac.at/public/"

# Überwachte Studien. Pro Studium: eigene Datendatei (Änderungserkennung)
# und eigener Kalender-Feed.
#
# Die Rubrik-IDs in LFU:online gelten jeweils nur für ein Semester. Darum wird
# das Studium bei jedem Lauf über seinen Namen ("match", Anfang des Titels in
# LFU:online) gesucht; "r" ist nur der Notnagel, falls die Suche scheitert.
PROGRAMMES = [
    # Weitere Studien hier ergänzen, z. B. Bachelor Pharmazie:
    # {"slug": "bachelor-pharmazie",
    #  "match": "Bachelorstudium Pharmazie laut Curriculum 2015", "r": "299411",
    #  "titel": "Bachelorstudium Pharmazie (Curriculum 2015)", "kurz": "Bachelor Pharmazie"},
    {
        "slug":  "master-pharmazie",
        "match": "Masterstudium Pharmazie laut Curriculum 2022",
        "r":     "297451",
        "titel": "Masterstudium Pharmazie (Curriculum 2022)",
        "kurz":  "Master Pharmazie",
    },
    {
        "slug":  "master-pharmaceutical-sciences",
        "match": "Masterstudium Pharmaceutical Sciences - Drug Development "
                 "and Regulatory Affairs laut Curriculum 2022",
        "r":     "299660",
        "titel": "Masterstudium Pharmaceutical Sciences – Drug Development "
                 "and Regulatory Affairs (Curriculum 2022)",
        "kurz":  "Master Pharmaceutical Sciences",
    },
]
EXCLUDED_R_IDS = {"0"}  # „Zurücksetzen“-Link nie verfolgen

DATA_DIR = Path("data")   # data/<slug>.json
ICS_DIR  = Path("docs")   # docs/<slug>.ics

# E-Mail-Zugangsdaten über Umgebungsvariablen oder .env
SMTP_HOST  = "smtp.gmail.com"
SMTP_PORT  = 587
SMTP_USER  = os.environ.get("SMTP_USER", "")   # Gmail-Adresse des Absenders
SMTP_PASS  = os.environ.get("SMTP_PASS", "")   # Gmail App-Passwort (nicht normales PW!)
EMAIL_FROM = SMTP_USER
# Empfänger als GitHub-Secret EMAIL_TO (bzw. in .env); ohne Angabe an den Absender
EMAIL_TO   = os.environ.get("EMAIL_TO", "") or SMTP_USER

# Uhrzeit des täglichen Laufs
DAILY_RUN_TIME = "08:00"

MAX_CRAWL_DEPTH = 6   # Maximale Rekursionstiefe im Rubrik-Baum
REQUEST_DELAY  = 0.4  # Sekunden Pause zwischen Anfragen

# ─── LOGGING ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("scraper.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

# ─── HTTP-SESSION ─────────────────────────────────────────────────────────────

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    )
    return s


def get_soup(session: requests.Session, url: str) -> Optional[BeautifulSoup]:
    try:
        resp = session.get(url, timeout=25)
        resp.raise_for_status()
        # LFU:online liefert ISO-8859-1 (laut Content-Type-Header). cp1252 ist
        # eine Obermenge davon und deckt auch Gedankenstriche u. Ä. ab.
        enc = (resp.encoding or "").lower()
        resp.encoding = "cp1252" if enc in ("", "iso-8859-1", "latin-1") else resp.encoding
        return BeautifulSoup(resp.text, "lxml")
    except Exception as exc:
        log.warning(f"Abruf fehlgeschlagen [{url}]: {exc}")
        return None

# ─── SEMESTER-ERKENNUNG ───────────────────────────────────────────────────────

def semester_id_to_name(sem_id: str) -> str:
    """Konvertiert '26S' → 'Sommersemester 2026', '25W' → 'Wintersemester 2025/2026'."""
    m = re.match(r"^(\d{2})([SW])$", sem_id)
    if not m:
        return sem_id
    yy, sw = int(m.group(1)), m.group(2)
    year = 2000 + yy
    return f"Sommersemester {year}" if sw == "S" else f"Wintersemester {year}/{year + 1}"


def detect_semester(session: requests.Session) -> tuple:
    """
    Erkennt das aktuelle Semester auf drei Wegen:
    1. Dropdown-Select auf der Hauptseite
    2. sem_id_in-Parameter in Kurs-Links
    3. Berechnung aus aktuellem Datum (Fallback)
    """
    soup = get_soup(session, BASE_URL + "lfuonline_lv.home")
    if soup:
        # Strategie 1: Select-Element parsen
        for sel in soup.find_all("select"):
            opts = sel.find_all("option")
            sample = " ".join(o.text for o in opts[:3]).lower()
            if "semester" in sample:
                chosen = sel.find("option", selected=True) or (opts[-1] if opts else None)
                if chosen and chosen.get("value"):
                    sid = chosen["value"].strip()
                    return sid, semester_id_to_name(sid)

        # Strategie 2: sem_id_in aus Kurs-Links extrahieren
        for a in soup.find_all("a", href=True):
            m = re.search(r"sem_id_in=(\d{2}[SW])", a["href"])
            if m:
                sid = m.group(1)
                return sid, semester_id_to_name(sid)

    # Strategie 3: Datum-basierte Berechnung
    now = datetime.now()
    if 3 <= now.month <= 9:
        sid = f"{now.year % 100:02d}S"
    elif now.month >= 10:
        sid = f"{now.year % 100:02d}W"
    else:
        sid = f"{(now.year - 1) % 100:02d}W"
    log.warning(f"Semester-Fallback aktiv: {sid}")
    return sid, semester_id_to_name(sid)

# ─── RUBRIK-IDS DES AKTUELLEN SEMESTERS ───────────────────────────────────────

def find_programme_rubrics(session: requests.Session) -> dict:
    """
    Liest aus der erweiterten Suche (lfuonline_lv.suche) die Rubrik-IDs aller
    Studien für das aktuell gewählte Semester: {Studienname: Rubrik-ID}.
    """
    soup = get_soup(session, BASE_URL + "lfuonline_lv.suche")
    result: dict = {}
    if not soup:
        return result
    for cb in soup.find_all("input", id=re.compile(r"^cbRub\d+$")):
        label = cb.find_parent("label")
        name = label.get_text(" ", strip=True) if label else ""
        if name:
            result[name] = cb["id"][len("cbRub"):]
    return result


def resolve_rubric(prog: dict, rubrics: dict) -> str:
    """Rubrik-ID des Studiums im aktuellen Semester (Fallback: prog["r"])."""
    want = re.sub(r"\s+", " ", prog["match"]).strip().lower()
    for name, r_id in rubrics.items():
        if re.sub(r"\s+", " ", name).strip().lower().startswith(want):
            return r_id
    log.warning(f"Studium „{prog['match']}“ nicht in der Suche gefunden – "
                f"verwende hinterlegte Rubrik {prog['r']}")
    return prog["r"]

# ─── MODUL-BAUM CRAWLEN ───────────────────────────────────────────────────────

def crawl_rubric(
    session: requests.Session,
    r_id: str,
    semester_id: str,
    depth: int = 0,
    visited: Optional[set] = None,
) -> dict:
    """
    Crawlt den Rubrik-Baum rekursiv ab.
    Rückgabe: {"module_name": str, "r_id": str,
               "courses": [{"lvnr", "name", "typ"}],
               "children": [...]}
    """
    if visited is None:
        visited = set()
    if r_id in visited or r_id in EXCLUDED_R_IDS or depth > MAX_CRAWL_DEPTH:
        return {}
    visited.add(r_id)

    url = BASE_URL + f"lfuonline_lv.home?r={r_id}"
    soup = get_soup(session, url)
    if not soup:
        return {}

    # Name der aktuellen Rubrik: <div class="xnode level1 expanded">Name</div>
    # (enthält evtl. einen "INFO"-Link, der nicht zum Namen gehört)
    title_div = soup.select_one("div.xnode.level1")
    title = ""
    if title_div:
        title = "".join(title_div.find_all(string=True, recursive=False)).strip()
    if not title:
        title = f"Rubrik {r_id}"

    node = {"module_name": title, "r_id": r_id, "courses": [], "children": []}
    seen_lvnrs: set = set()

    # Lehrveranstaltungen: <div class="lv-row"> mit .lv-no und .lv-title-text
    for row in soup.select("div.lv-row"):
        no_div = row.select_one(".lv-no")
        lvnr = no_div.get_text(strip=True) if no_div else ""
        if not lvnr:
            link = row.find("a", href=re.compile(r"lfuonline_lv\.details"))
            lvnr_m = re.search(r"lvnr_id_in=(\d+)", link["href"]) if link else None
            lvnr = lvnr_m.group(1) if lvnr_m else ""
        if not lvnr or lvnr in seen_lvnrs:
            continue
        seen_lvnrs.add(lvnr)

        title_el = row.select_one(".lv-title-text")
        name = title_el.get_text(" ", strip=True) if title_el else f"LV {lvnr}"
        typ_m = re.match(r"^(VO|UE|SE|PS|KU|PK|EX|VU|AG|PR|VX|SL|EU)\b", name)
        node["courses"].append({
            "lvnr": lvnr,
            "name": name,
            "typ": typ_m.group(1) if typ_m else "",
        })

    # Unterrubriken: Links innerhalb von <div id="lv-children-...">
    for a in soup.select('div[id^="lv-children-"] a[href*="lfuonline_lv.home?r="]'):
        sub_m = re.search(r"r=(\d+)", a["href"])
        if sub_m:
            sub_r = sub_m.group(1)
            if sub_r not in visited and sub_r not in EXCLUDED_R_IDS:
                time.sleep(REQUEST_DELAY)
                child = crawl_rubric(session, sub_r, semester_id, depth + 1, visited)
                if child:
                    node["children"].append(child)

    return node


def flatten_courses(node: dict, path: Optional[list] = None) -> list:
    """Flacht den Baum zu einer Liste ab: [{"lvnr", "name", "typ", "module_path"}]"""
    if path is None:
        path = []
    current = path + [node.get("module_name", "")]
    result = []
    for c in node.get("courses", []):
        result.append({**c, "module_path": current})
    for child in node.get("children", []):
        result.extend(flatten_courses(child, current))
    return result

# ─── PRÜFUNGSTERMINE PARSEN ───────────────────────────────────────────────────

# Datum-Muster: "Di 19.05.2026" oder "19.05.2026"
_DATE_RX     = re.compile(r"(?:(Mo|Di|Mi|Do|Fr|Sa|So)\s+)?(\d{2}\.\d{2}\.\d{4})")
# Zeitspanne: "13.15 - 15.15" oder "13:15 – 15:15"
_TIME_RX     = re.compile(r"(\d{2}[.:]\d{2})\s*[-–]\s*(\d{2}[.:]\d{2})")
# Zeile, die nur eine Uhrzeit (oder Zeitspanne) enthält: "11.00 Uhr", "9:00", "12:30-13:30"
_ZEIT_LINE_RX = re.compile(
    r"^\d{1,2}[.:]\d{2}(\s*[-–]\s*\d{1,2}[.:]\d{2})?(\s*Uhr)?$", re.I
)
# Anmeldezeitraum: "11.04.2026 00:00 - 12.05.2026 23:59"
_ANMELD_RX   = re.compile(
    r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}[.:]\d{2})\s*[-–]\s*(\d{2}\.\d{2}\.\d{4})\s+(\d{2}[.:]\d{2})"
)


def _parse_anmeldung_table(soup: BeautifulSoup) -> list:
    """
    Parst die 3-spaltige Anmeldung-Tabelle:
        Gruppe | Anmeldefrist | Prüfungsdatum (mehrzeilig: Datum / Zeit / Ort)
    Hinweis-Zeilen (colspan) werden dem jeweils letzten Eintrag zugeordnet.
    """
    exams: list = []

    for table in soup.find_all("table"):
        # Erkenne Anmeldung-Tabelle anhand des Header-Texts
        header_text = " ".join(
            th.get_text(strip=True).lower() for th in table.find_all("th")
        )
        if "anmeldefrist" not in header_text and "prüfungsdatum" not in header_text:
            # Auch erste Zeile als möglichen Header prüfen
            first_row = table.find("tr")
            if not first_row:
                continue
            first_row_text = first_row.get_text().lower()
            if "anmeldefrist" not in first_row_text:
                continue

        for row in table.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if not cells:
                continue

            # Header-Zeile überspringen
            if any("anmeldefrist" in c.get_text().lower() for c in cells):
                continue

            # Zusatzzeile zum vorherigen Termin: erste Zelle leer.
            # Enthält evtl. "Hinweis: ..." und (in der colspan-Zelle) die Prüfer/innen.
            if not cells[0].get_text(strip=True):
                if exams:
                    for c in cells[1:]:
                        txt = c.get_text(" ", strip=True)
                        if not txt:
                            continue
                        if txt.lower().startswith("hinweis"):
                            exams[-1]["hinweis"] = re.sub(
                                r"^hinweis:?\s*", "", txt, flags=re.I
                            ).strip()
                        elif c.get("colspan"):
                            exams[-1]["pruefer"] = txt
                continue

            if len(cells) < 3:
                continue

            # Die Gruppen-Zelle enthält dieselbe Nummer doppelt (sichtbar + sr-only)
            gruppe      = next(iter(cells[0].stripped_strings), "")
            anmeldfrist = cells[1].get_text(" ", strip=True)
            # Prüfungsdatum-Zelle: Datum, Zeit und Ort stehen in <br>-getrennten Zeilen
            pruef_lines = [
                ln.strip()
                for ln in cells[2].get_text("\n", strip=True).splitlines()
                if ln.strip()
            ]

            exam: dict = {"gruppe": gruppe}

            # Anmeldezeitraum normalisieren
            am = _ANMELD_RX.search(anmeldfrist)
            exam["anmeldezeitraum"] = (
                f"{am.group(1)} {am.group(2)} – {am.group(3)} {am.group(4)}"
                if am else anmeldfrist
            )

            # Prüfungsdatum-Zelle zerlegen (typisch: [Datum, "HH.MM Uhr", Raum])
            if pruef_lines:
                dm = _DATE_RX.search(pruef_lines[0])
                exam["datum"] = pruef_lines[0] if dm else ""
            for line in pruef_lines[1:]:
                # Uhrzeit: "11.00 Uhr", "09:00", "9:00", "12:30-13:30"
                if _ZEIT_LINE_RX.match(line):
                    exam.setdefault("zeit", line)
                elif line and "ort" not in exam:
                    exam.setdefault("ort", line)

            if exam.get("datum") or exam.get("anmeldezeitraum"):
                exams.append(exam)

    return exams


def _parse_pruef_termine_table(soup: BeautifulSoup) -> dict:
    """
    Parst die Prüfungstermine-Übersichtstabelle (5 Spalten):
        Wochentag+Datum | Zeitspanne | Ort | Icon | "N. Prüfungstermin"
    Gibt {datum_str: {weekday, time_range, ort, index}} zurück.
    """
    result: dict = {}

    # Panels mit ID-Muster t\d+-panel (Termine-Collapse)
    panels = soup.find_all(id=re.compile(r"\d+-panel"))
    containers = panels if panels else [soup]

    for container in containers:
        for row in container.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            first = cells[0].get_text(" ", strip=True)
            dm = _DATE_RX.match(first)
            if not dm:
                continue
            weekday  = dm.group(1) or ""
            date_str = dm.group(2)         # DD.MM.YYYY
            time_str = cells[1].get_text(" ", strip=True) if len(cells) > 1 else ""
            ort_str  = cells[2].get_text(" ", strip=True) if len(cells) > 2 else ""
            idx_str  = cells[-1].get_text(strip=True)     if len(cells) > 3 else ""

            tm = _TIME_RX.search(time_str)
            result[date_str] = {
                "weekday":    weekday,
                "time_range": f"{tm.group(1)}–{tm.group(2)}" if tm else time_str,
                "ort":        ort_str,
                "index":      idx_str,
            }

    return result


def parse_exam_panels(soup: BeautifulSoup) -> list:
    """
    Hauptfunktion: kombiniert Anmeldung-Tabelle (Anmeldefrist + Prüfungsdatum)
    mit Prüfungstermine-Tabelle (Zeitspanne + Index).
    """
    # Primär: Anmeldung-Tabelle (enthält Anmeldefrist + Datum/Ort)
    exams = _parse_anmeldung_table(soup)

    # Zusatzdaten aus Prüfungstermine-Tabelle (Zeitspanne + N. Prüfungstermin)
    pruef_map = _parse_pruef_termine_table(soup)

    for exam in exams:
        raw_datum = exam.get("datum", "")
        dm = _DATE_RX.search(raw_datum)
        if dm:
            date_key = dm.group(2)
            info = pruef_map.get(date_key)
            if info:
                # Datum mit Wochentag und Zeitspanne anreichern
                exam["datum"] = (
                    f"{info['weekday']} {date_key}  {info['time_range']}"
                ).strip()
                exam.setdefault("ort", info["ort"])
                if info["index"]:
                    exam["index"] = info["index"]

    # Fallback: Prüfungstermine-Tabelle allein (wenn keine Anmeldung gefunden)
    if not exams and pruef_map:
        for date_key, info in pruef_map.items():
            if "prüfung" not in info["index"].lower():
                continue  # normale LV-Einheit, kein Prüfungstermin
            exams.append({
                "datum": f"{info['weekday']} {date_key}  {info['time_range']}".strip(),
                "ort":   info["ort"],
                "index": info["index"],
            })

    # Letzter Fallback: Regex über Seitentext
    if not exams:
        exams = _parse_exams_from_text(soup.get_text("\n"))

    return exams


def _parse_exams_from_text(text: str) -> list:
    """Notfall-Fallback: extrahiert Daten per Regex aus dem rohen Seitentext."""
    exams = []
    lines = text.split("\n")
    for i, line in enumerate(lines):
        dm = re.search(
            r"(Mo|Di|Mi|Do|Fr|Sa|So)\s+(\d{2}\.\d{2}\.\d{4})\s+"
            r"(\d{2}[.:]\d{2})\s*[-–]\s*(\d{2}[.:]\d{2})",
            line,
        )
        if dm:
            exam: dict = {
                "datum": f"{dm.group(1)} {dm.group(2)}  {dm.group(3)}–{dm.group(4)}"
            }
            ctx = "\n".join(lines[i: min(i + 15, len(lines))])
            am = _ANMELD_RX.search(ctx)
            if am:
                exam["anmeldezeitraum"] = (
                    f"{am.group(1)} {am.group(2)} – {am.group(3)} {am.group(4)}"
                )
            exams.append(exam)
    return exams


def get_course_exams(session: requests.Session, lvnr: str, semester_id: str) -> list:
    url = BASE_URL + f"lfuonline_lv.details?sem_id_in={semester_id}&lvnr_id_in={lvnr}"
    soup = get_soup(session, url)
    if not soup:
        return []
    return parse_exam_panels(soup)

# ─── HAUPT-SCRAPING ───────────────────────────────────────────────────────────

def collect_all_exam_data(session: requests.Session, semester_id: str, root_r: str) -> dict:
    """
    Scrapt alle Prüfungstermine eines Studiums (Rubrik-Baum ab root_r).
    Rückgabe-Struktur:
    {
      "timestamp": ISO-String,
      "semester_id": "26S",
      "modules": {
        "Modulpfad": {
          "lvnr": {"name": str, "typ": str, "exams": [...]}
        }
      }
    }
    """
    log.info(f"Starte Scraping von Rubrik {root_r} (Semester: {semester_id})")
    tree = crawl_rubric(session, root_r, semester_id)
    courses = flatten_courses(tree)
    log.info(f"{len(courses)} Lehrveranstaltungen im Curriculum gefunden")

    data: dict = {
        "timestamp": datetime.now().isoformat(),
        "semester_id": semester_id,
        "modules": {},
    }
    exam_cache: dict = {}

    for idx, course in enumerate(courses, 1):
        lvnr = course["lvnr"]
        # Modul-Schlüssel: letzte zwei nicht-leere Pfad-Ebenen
        path_parts = [p for p in course["module_path"] if p.strip()]
        mod_key = " › ".join(path_parts[-2:]) if len(path_parts) >= 2 else path_parts[-1]

        log.info(f"  [{idx}/{len(courses)}] {course['name']} ({lvnr})")
        # Dieselbe LV kann in mehreren Modulen stehen: nur einmal abrufen
        if lvnr not in exam_cache:
            exam_cache[lvnr] = get_course_exams(session, lvnr, semester_id)
            time.sleep(REQUEST_DELAY)
        exams = exam_cache[lvnr]

        if mod_key not in data["modules"]:
            data["modules"][mod_key] = {}

        data["modules"][mod_key][lvnr] = {
            "name": course["name"],
            "typ": course["typ"],
            "exams": exams,
        }

    log.info("Scraping abgeschlossen.")
    return data

# ─── DATEN-PERSISTENZ UND ÄNDERUNGSERKENNUNG ──────────────────────────────────

def load_previous_data(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning(f"Vorherige Daten konnten nicht geladen werden ({path}): {exc}")
    return {}


def save_data(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(f"Daten gespeichert in {path}")


def compute_changes(old: dict, new: dict) -> list:
    """
    Vergleicht alte und neue Scraping-Ergebnisse.
    Gibt eine Liste von Änderungs-Strings zurück.
    """
    changes = []

    # Nach LV-Nummer indizieren (unabhängig vom Modulnamen, damit eine
    # Umbenennung von Modulen nicht alle LVs als neu/entfernt meldet)
    def by_lvnr(data: dict) -> dict:
        out: dict = {}
        for mod_key, courses in data.get("modules", {}).items():
            for lvnr, info in courses.items():
                out.setdefault(lvnr, {**info, "modul": mod_key})
        return out

    # Vergleichsschlüssel eines Termins: Datum, Ort und Anmeldezeitraum.
    # Reine Formatierungsänderungen (z. B. Zusatzfelder) zählen nicht.
    def sig(exam: dict) -> tuple:
        dm = _DATE_RX.search(exam.get("datum", ""))
        return (
            dm.group(2) if dm else "",
            exam.get("ort", "").strip(),
            exam.get("anmeldezeitraum", "").strip(),
            exam.get("hinweis", "").strip(),   # z. B. „Prüfung wurde verschoben“
        )

    old_lvs = by_lvnr(old)
    new_lvs = by_lvnr(new)

    for lvnr, info in new_lvs.items():
        name = info["name"]
        if lvnr not in old_lvs:
            changes.append(f"NEUE LV – {name} ({lvnr})  [{info['modul']}]")
            continue

        old_sigs = {sig(e) for e in old_lvs[lvnr].get("exams", [])}
        new_exams = info.get("exams", [])
        new_sigs = {sig(e) for e in new_exams}

        # Neue / geänderte Prüfungstermine
        for exam in new_exams:
            if sig(exam) not in old_sigs:
                d = exam.get("datum") or "(Datum offen)"
                a = exam.get("anmeldezeitraum", "")
                o = exam.get("ort", "")
                h = exam.get("hinweis", "")
                changes.append(
                    f"NEU – {name} ({lvnr}): Prüfung am {d}"
                    + (f", {o}" if o else "")
                    + (f"  |  Anmeldung: {a}" if a else "")
                    + (f"  |  Hinweis: {h}" if h else "")
                )
        # Entfernte Prüfungstermine
        for exam in old_lvs[lvnr].get("exams", []):
            if sig(exam) not in new_sigs:
                d = exam.get("datum") or "(Datum offen)"
                changes.append(f"ENTFERNT – {name} ({lvnr}): Prüfung am {d}")

    # Entfernte Lehrveranstaltungen
    for lvnr, info in old_lvs.items():
        if lvnr not in new_lvs:
            changes.append(f"LV ENTFERNT – {info['name']} ({lvnr})")

    return changes

# ─── E-MAIL FORMATIERUNG ──────────────────────────────────────────────────────

def format_html_email(sections: list, semester_name: str) -> str:
    """
    sections: Liste von Dicts {"prog": PROGRAMMES-Eintrag, "data": dict, "changes": list}.
    Studien mit Änderungen kommen zuerst.
    """
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M Uhr")

    html = f"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<style>
  body      {{ font-family: Arial, sans-serif; font-size: 14px; color: #222; margin: 20px; }}
  h1        {{ color: #003366; border-bottom: 2px solid #003366; padding-bottom: 6px; }}
  h2        {{ color: #005599; margin-top: 28px; border-bottom: 1px solid #ccd; padding-bottom: 3px; }}
  h3        {{ color: #444; margin: 14px 0 4px; font-size: 14px; }}
  .meta     {{ color: #666; font-size: 13px; margin-bottom: 20px; }}
  .changes  {{ background: #fff8e1; border: 1px solid #f0c040; border-radius: 4px;
               padding: 12px 16px; margin-bottom: 24px; }}
  .ch-new   {{ color: #2e7d32; font-weight: bold; }}
  .ch-rem   {{ color: #c62828; font-weight: bold; }}
  .ch-lv    {{ color: #1565c0; font-weight: bold; }}
  .no-change{{ color: #666; font-style: italic; }}
  .exam-box {{ background: #f4f8fc; border-left: 4px solid #005599;
               padding: 8px 12px; margin: 6px 0; border-radius: 3px; }}
  .no-exam  {{ color: #999; font-style: italic; font-size: 13px; }}
  table     {{ border-collapse: collapse; font-size: 13px; }}
  td        {{ padding: 2px 10px 2px 0; vertical-align: top; }}
  td.lbl    {{ color: #555; font-weight: bold; white-space: nowrap; min-width: 150px; }}
  .footer   {{ color: #aaa; font-size: 11px; margin-top: 30px; border-top: 1px solid #eee;
               padding-top: 8px; }}
</style></head><body>
"""
    for sec in sorted(sections, key=lambda s: not s["changes"]):
        html += _format_programme_html(sec["prog"], sec["data"], sec["changes"], semester_name, now_str)

    html += (
        f'<p class="footer">Automatisch generiert durch LFU:online Scraper '
        f'– {now_str}<br>Quellen: '
        + ", ".join(f'{BASE_URL}lfuonline_lv.home?r={s["r"]}' for s in sections)
        + "</p></body></html>"
    )
    return html


def _format_programme_html(prog: dict, data: dict, changes: list,
                           semester_name: str, now_str: str) -> str:
    total_exams = sum(
        len(info["exams"])
        for courses in data.get("modules", {}).values()
        for info in courses.values()
    )
    html = f"""<h1>Prüfungstermine – {prog["titel"]}</h1>
<p class="meta">
  <strong>Semester:</strong> {semester_name} &nbsp;|&nbsp;
  <strong>Abgefragt:</strong> {now_str} &nbsp;|&nbsp;
  <strong>Gefundene Prüfungstermine:</strong> {total_exams}
</p>
"""

    # ── Änderungen-Block ──
    html += '<div class="changes"><strong>&#9888;&nbsp;Änderungen seit der letzten Abfrage</strong><br><br>'
    if changes:
        html += "<ul style='margin:0;padding-left:20px;'>"
        for ch in changes:
            if ch.startswith("NEU –"):
                css, icon = "ch-new", "&#10133;"
            elif ch.startswith("ENTFERNT –") or ch.startswith("LV ENTFERNT"):
                css, icon = "ch-rem", "&#10134;"
            else:
                css, icon = "ch-lv", "&#8505;"
            html += f'<li class="{css}">{icon} {ch}</li>'
        html += "</ul>"
    else:
        html += '<span class="no-change">Keine Änderungen – alle Prüfungstermine unverändert.</span>'
    html += "</div>"

    # ── Prüfungstermine nach Modul ──
    html += "<h2>Alle Prüfungstermine im Überblick</h2>"

    for mod_key, courses in data.get("modules", {}).items():
        mod_label = mod_key.split(" › ")[-1] if " › " in mod_key else mod_key
        html += f"<h2>{mod_label}</h2>"

        for lvnr, info in sorted(courses.items(), key=lambda x: x[1]["name"]):
            exams = info.get("exams", [])
            html += (
                f'<h3>{info["name"]}'
                f' <span style="color:#999;font-weight:normal;font-size:12px">'
                f'({lvnr}{", " + info["typ"] if info["typ"] else ""})</span></h3>'
            )

            if not exams:
                html += '<p class="no-exam">Keine Prüfungstermine für dieses Semester gefunden.</p>'
                continue

            for i, exam in enumerate(exams, 1):
                html += f'<div class="exam-box"><strong>Termin {i}</strong><table>'
                field_map = [
                    ("datum",            "Datum / Zeit"),
                    ("ort",              "Prüfungsort"),
                    ("anmeldezeitraum",  "Anmeldezeitraum"),
                    ("pruefer",          "Prüfer/in"),
                    ("plaetze",          "Plätze"),
                    ("angemeldet",       "Angemeldet"),
                    ("art",              "Prüfungsart"),
                ]
                field_map.append(("hinweis", "Hinweis"))
                for key, label in field_map:
                    if key in exam:
                        html += f'<tr><td class="lbl">{label}:</td><td>{exam[key]}</td></tr>'
                html += "</table></div>"

    return html

# ─── E-MAIL VERSAND ───────────────────────────────────────────────────────────

def send_email(html_body: str, semester_name: str, n_changes: int = 0) -> None:
    if not SMTP_USER or not SMTP_PASS:
        log.error(
            "E-Mail-Zugangsdaten fehlen! "
            "Bitte SMTP_USER und SMTP_PASS als Umgebungsvariablen oder in .env setzen."
        )
        return

    subject = (
        f"Prüfungstermine Pharmazie {semester_name}: "
        f"{n_changes} Änderung{'en' if n_changes != 1 else ''} – "
        f"Stand {datetime.now().strftime('%d.%m.%Y')}"
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = EMAIL_FROM
    msg["To"]      = EMAIL_TO
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)
        log.info("E-Mail erfolgreich gesendet.")  # Adresse nicht loggen (Logs sind öffentlich)
    except smtplib.SMTPAuthenticationError:
        log.error(
            "SMTP-Authentifizierung fehlgeschlagen. "
            "Bitte ein Gmail App-Passwort verwenden (kein normales Passwort): "
            "https://myaccount.google.com/apppasswords"
        )
    except Exception as exc:
        log.error(f"E-Mail-Versand fehlgeschlagen: {exc}")

# ─── TÄGLICH AUSGEFÜHRTER JOB ─────────────────────────────────────────────────

def daily_job() -> None:
    log.info("=" * 60)
    log.info("Täglicher Prüfungstermine-Check gestartet")
    log.info("=" * 60)

    session = make_session()

    # Aktuelles Semester erkennen
    semester_id, semester_name = detect_semester(session)
    log.info(f"Aktuelles Semester: {semester_name} ({semester_id})")

    rubrics = find_programme_rubrics(session)
    log.info(f"{len(rubrics)} Studien in der LFU:online-Suche gefunden")

    sections = []
    for prog in PROGRAMMES:
        log.info("-" * 60)
        root_r = resolve_rubric(prog, rubrics)
        log.info(f"Studium: {prog['titel']} (Rubrik {root_r})")
        data_file = DATA_DIR / f"{prog['slug']}.json"
        ics_file  = ICS_DIR / f"{prog['slug']}.ics"

        # Prüfungsdaten scrapen
        try:
            new_data = collect_all_exam_data(session, semester_id, root_r)
        except Exception as exc:
            log.error(f"Schwerwiegender Scraping-Fehler: {exc}", exc_info=True)
            continue

        # Schutz vor Ausfällen von LFU:online: ein leeres Ergebnis würde sonst
        # alle LVs als „entfernt“ melden und den Kalender leeren.
        if not new_data["modules"]:
            log.error("Keine Lehrveranstaltungen gefunden – Daten werden nicht überschrieben.")
            continue

        # Vergleich mit Vortag
        old_data = load_previous_data(data_file)
        changes  = compute_changes(old_data, new_data) if old_data else []
        if not old_data:
            log.info("Erster Lauf – kein Vortagesvergleich möglich.")
        else:
            log.info(f"{len(changes)} Änderung(en) seit letztem Lauf.")

        save_data(new_data, data_file)

        # Kalender-Feed (.ics) erzeugen
        try:
            n_events = write_calendar(
                new_data, semester_name, path=ics_file, titel=prog["kurz"]
            )
            log.info(f"Kalender-Feed geschrieben: {ics_file} ({n_events} Termine)")
        except Exception as exc:
            log.error(f"Kalender-Export fehlgeschlagen: {exc}", exc_info=True)

        sections.append({"prog": prog, "r": root_r, "data": new_data, "changes": changes})

    # E-Mail nur senden, wenn sich etwas geändert hat
    n_changes = sum(len(s["changes"]) for s in sections)
    if n_changes == 0:
        log.info("Keine Änderungen – keine E-Mail.")
    else:
        html = format_html_email(sections, semester_name)
        send_email(html, semester_name, n_changes)

    log.info("Job abgeschlossen.")

# ─── ENTRY POINT ─────────────────────────────────────────────────────────────

def main() -> None:
    # --once: einmalig ausführen und beenden (für GitHub Actions / CI)
    once_mode = "--once" in sys.argv

    log.info(f"LFU:online Scraper gestartet {'(Einmal-Modus)' if once_mode else f'| Täglicher Lauf um {DAILY_RUN_TIME}'}")
    log.info(f"E-Mail-Empfänger konfiguriert: {'ja' if EMAIL_TO else 'nein'}")

    if not SMTP_USER or not SMTP_PASS:
        log.warning(
            "ACHTUNG: E-Mail-Zugangsdaten fehlen!\n"
            "  Lokal: .env-Datei mit SMTP_USER und SMTP_PASS anlegen.\n"
            "  GitHub Actions: Secrets SMTP_USER und SMTP_PASS im Repository setzen."
        )

    daily_job()

    if once_mode:
        return  # GitHub Actions: nach einem Lauf beenden

    # Lokaler Dauerbetrieb: tägliche Wiederholung einplanen
    schedule.every().day.at(DAILY_RUN_TIME).do(daily_job)
    log.info(f"Nächster geplanter Lauf: {schedule.next_run()}")
    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    main()
