#!/usr/bin/env python3
"""
Kalender-Export (iCalendar / .ics) für die gescrapten Prüfungstermine.

Erzeugt aus pruefungstermine_data.json eine abonnierbare Kalenderdatei mit
  • einem Termin pro Prüfung (Erinnerung 1 Tag vorher) und
  • einem Termin pro Anmeldeschluss (Erinnerungen 3 Tage und 1 Tag vorher).

Wird vom Scraper nach jedem Lauf automatisch aufgerufen. Manuell:
  python ics_export.py data/<studium>.json docs/<studium>.ics
"""

import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

BASE_URL = "https://lfuonline.uibk.ac.at/public/"
ICS_FILE = Path("docs/master-pharmazie.ics")
TZID = "Europe/Vienna"

# Wie lange eine Prüfung im Kalender dauert, wenn nur die Startzeit bekannt ist
DEFAULT_EXAM_DURATION = timedelta(minutes=90)

# Erinnerungen
EXAM_ALARMS = ["-P1D"]
DEADLINE_ALARMS = ["-P3D", "-P1D"]

_DATE_RX = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
_TIME_RX = re.compile(r"(?<![\d.])(\d{1,2})[.:](\d{2})(?![\d.])")
_RANGE_RX = re.compile(r"(\d{1,2})[.:](\d{2})\s*[-–]\s*(\d{1,2})[.:](\d{2})")
_ROUTINE_HINWEIS_RX = re.compile(r"^\s*\d+\.\s*Prüfungstermin\s*$", re.I)
_ANMELD_RX = re.compile(
    r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}[.:]\d{2})\s*[-–]\s*(\d{2}\.\d{2}\.\d{4})\s+(\d{2}[.:]\d{2})"
)

# Zeitzonendefinition für Europe/Vienna (MEZ/MESZ, EU-Regeln)
_VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    f"TZID:{TZID}",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "TZNAME:CEST",
    "DTSTART:19700329T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "TZNAME:CET",
    "DTSTART:19701025T030000",
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
]

# ─── PARSEN ───────────────────────────────────────────────────────────────────

def _dt(date_str: str, time_str: str) -> datetime:
    d = datetime.strptime(date_str, "%d.%m.%Y")
    h, m = (int(x) for x in re.split(r"[.:]", time_str))
    return d.replace(hour=h, minute=m)


def parse_exam_time(exam: dict) -> Optional[tuple]:
    """
    Liefert (start, ende, ganztägig) aus den Feldern "datum" und "zeit".
    Beispiele: "Fr 11.12.2026  13.00–14.30", "15.12.2026" + "11.00 Uhr".
    """
    datum = exam.get("datum", "")
    dm = _DATE_RX.search(datum)
    if not dm:
        return None
    day = datetime(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)))

    rest = datum[dm.end():]
    zeit = exam.get("zeit", "")
    rm = _RANGE_RX.search(rest) or _RANGE_RX.search(zeit)
    if rm:
        start = day.replace(hour=int(rm.group(1)), minute=int(rm.group(2)))
        end = day.replace(hour=int(rm.group(3)), minute=int(rm.group(4)))
        if end <= start:
            end = start + DEFAULT_EXAM_DURATION
        return start, end, False

    tm = _TIME_RX.search(rest) or _TIME_RX.search(zeit)
    if tm:
        start = day.replace(hour=int(tm.group(1)), minute=int(tm.group(2)))
        return start, start + DEFAULT_EXAM_DURATION, False

    return day, day + timedelta(days=1), True


def parse_registration(exam: dict) -> Optional[tuple]:
    """Liefert (beginn, ende) des Anmeldezeitraums oder None."""
    am = _ANMELD_RX.search(exam.get("anmeldezeitraum", ""))
    if not am:
        return None
    return _dt(am.group(1), am.group(2)), _dt(am.group(3), am.group(4))

# ─── ICS-HILFSFUNKTIONEN ──────────────────────────────────────────────────────

def _esc(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _fold(line: str) -> list:
    """Zeilen nach RFC 5545 auf max. 75 Oktette falten (UTF-8-sicher)."""
    out, cur, size = [], "", 0
    limit = 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > limit:
            out.append(cur)
            cur, size, limit = " ", 1, 75
        cur += ch
        size += n
    out.append(cur)
    return out


def _fmt_local(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%S")


def _uid(*parts: str) -> str:
    h = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:20]
    return f"{h}@pharmazie-pruefungstermine"


def _alarm(trigger: str, text: str) -> list:
    return [
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_esc(text)}",
        f"TRIGGER:{trigger}",
        "END:VALARM",
    ]

# ─── KALENDER BAUEN ───────────────────────────────────────────────────────────

def build_calendar(data: dict, semester_name: str = "", titel: str = "Pharmazie") -> str:
    semester_id = data.get("semester_id", "")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cal_name = f"Prüfungen {titel}"

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//pharmazie-pruefungstermine//LFU-online Scraper//DE",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_esc(cal_name)}",
        f"X-WR-TIMEZONE:{TZID}",
        "X-WR-CALDESC:Prüfungen und Anmeldeschlüsse\\, automatisch aus LFU:online",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
        *_VTIMEZONE,
    ]

    seen_uids: set = set()

    for mod_key, courses in data.get("modules", {}).items():
        modul = mod_key.split(" › ")[-1]
        for lvnr, info in courses.items():
            name = info.get("name", f"LV {lvnr}")
            url = f"{BASE_URL}lfuonline_lv.details?sem_id_in={semester_id}&lvnr_id_in={lvnr}"

            for exam in info.get("exams", []):
                times = parse_exam_time(exam)
                reg = parse_registration(exam)
                gruppe = exam.get("gruppe", "")
                hinweis = exam.get("hinweis", "")

                desc = [f"LV-Nr. {lvnr}", f"Modul: {modul}"]
                if exam.get("index"):
                    desc.append(exam["index"])
                if exam.get("anmeldezeitraum"):
                    desc.append(f"Anmeldung: {exam['anmeldezeitraum']}")
                if exam.get("pruefer"):
                    desc.append(f"Prüfer/in: {exam['pruefer']}")
                if hinweis:
                    desc.append(f"Hinweis: {hinweis}")
                desc.append(url)
                description = "\n".join(desc)

                # ── Prüfungstermin ──
                if times:
                    start, end, allday = times
                    uid = _uid("exam", lvnr, gruppe, start.isoformat())
                    if uid not in seen_uids:
                        seen_uids.add(uid)
                        summary = f"Prüfung: {name}"
                        # ⚠ nur bei echten Hinweisen, nicht bei „1. Prüfungstermin“ o. Ä.
                        if hinweis and not _ROUTINE_HINWEIS_RX.match(hinweis):
                            summary = "⚠ " + summary
                        ev = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}"]
                        if allday:
                            ev += [
                                f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
                                f"DTEND;VALUE=DATE:{end:%Y%m%d}",
                            ]
                        else:
                            ev += [
                                f"DTSTART;TZID={TZID}:{_fmt_local(start)}",
                                f"DTEND;TZID={TZID}:{_fmt_local(end)}",
                            ]
                        ev += [
                            f"SUMMARY:{_esc(summary)}",
                            f"DESCRIPTION:{_esc(description)}",
                            f"URL:{url}",
                            "CATEGORIES:Prüfung",
                        ]
                        if exam.get("ort"):
                            ev.append(f"LOCATION:{_esc(exam['ort'])}")
                        for trig in EXAM_ALARMS:
                            ev += _alarm(trig, f"Morgen: Prüfung {name}")
                        ev.append("END:VEVENT")
                        lines += ev

                # ── Anmeldeschluss ──
                if reg:
                    reg_start, reg_end = reg
                    uid = _uid("anmeldeschluss", lvnr, gruppe, reg_end.isoformat())
                    if uid not in seen_uids:
                        seen_uids.add(uid)
                        exam_info = ""
                        if times:
                            exam_info = f" (Prüfung am {times[0]:%d.%m.%Y})"
                        ev = [
                            "BEGIN:VEVENT",
                            f"UID:{uid}",
                            f"DTSTAMP:{stamp}",
                            f"DTSTART;TZID={TZID}:{_fmt_local(reg_end - timedelta(minutes=15))}",
                            f"DTEND;TZID={TZID}:{_fmt_local(reg_end)}",
                            f"SUMMARY:{_esc(f'Anmeldeschluss: {name}{exam_info}')}",
                            "DESCRIPTION:" + _esc(
                                f"Anmeldung möglich ab {reg_start:%d.%m.%Y %H:%M}"
                                f" bis {reg_end:%d.%m.%Y %H:%M} Uhr\n" + description
                            ),
                            f"URL:{url}",
                            "CATEGORIES:Anmeldung",
                            "TRANSP:TRANSPARENT",
                        ]
                        for trig in DEADLINE_ALARMS:
                            days = trig.strip("-PD")
                            ev += _alarm(
                                trig,
                                f"Anmeldung für {name} endet in {days} Tag(en)",
                            )
                        ev.append("END:VEVENT")
                        lines += ev

    lines.append("END:VCALENDAR")

    folded = []
    for line in lines:
        folded.extend(_fold(line))
    return "\r\n".join(folded) + "\r\n"


def write_calendar(data: dict, semester_name: str = "", path: Path = ICS_FILE,
                   titel: str = "Pharmazie") -> int:
    """Schreibt die .ics-Datei und gibt die Anzahl der Termine zurück."""
    ics = build_calendar(data, semester_name, titel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ics.encode("utf-8"))
    return ics.count("BEGIN:VEVENT")


if __name__ == "__main__":
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/master-pharmazie.json")
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else ICS_FILE
    data = json.loads(src.read_text(encoding="utf-8"))
    n = write_calendar(data, path=dst)
    print(f"{n} Termine geschrieben nach {dst}")
