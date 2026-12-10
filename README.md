# Prüfungstermine Pharmazie-Master (LFU:online)

Scrapt täglich alle Prüfungstermine dieser Studien an der Universität Innsbruck
aus LFU:online:

| Studium | Kalender-Feed | Daten |
|---|---|---|
| Masterstudium Pharmazie (Curriculum 2022) | `docs/master-pharmazie.ics` | `data/master-pharmazie.json` |
| Masterstudium Pharmaceutical Sciences – Drug Development and Regulatory Affairs (Curriculum 2022) | `docs/master-pharmaceutical-sciences.ics` | `data/master-pharmaceutical-sciences.json` |

Weitere Studien lassen sich in `PROGRAMMES` in `pruefungstermine_scraper.py`
ergänzen (Rubrik-ID aus der LFU:online-Adresse `lfuonline_lv.home?r=…`).

Eine E-Mail wird **nur verschickt, wenn sich etwas geändert hat**
(neue, entfernte oder verschobene Prüfungstermine, geänderte Anmeldefristen oder Hinweise).

## Kalender-Feed

| Termin | Inhalt | Erinnerung |
|---|---|---|
| **Prüfung: …** | Datum, Uhrzeit, Raum, Prüfer/in, Hinweise | 1 Tag vorher |
| **Anmeldeschluss: …** | Ende des Anmeldezeitraums (mit Prüfungsdatum) | 3 Tage und 1 Tag vorher |

Termine mit einem Hinweis aus LFU:online (z. B. „Prüfung wurde verschoben“)
sind mit ⚠ markiert.

### Abonnieren

Die Datei muss unter einer öffentlich erreichbaren Adresse liegen (z. B. GitHub Pages
aus dem Ordner `docs/`). Dann:

- **iPhone/iPad:** Einstellungen → Apps → Kalender → Kalenderaccounts → Account hinzufügen
  → Andere → Kalenderabo hinzufügen → URL einfügen
- **Mac:** Kalender → Ablage → Neues Kalenderabonnement → URL einfügen
- **Google Kalender:** Weitere Kalender (+) → Per URL → URL einfügen

### Manuell erzeugen

```bash
python ics_export.py data/master-pharmazie.json docs/master-pharmazie.ics
```

## Einrichtung

GitHub Actions führt `.github/workflows/scraper.yml` täglich aus. Für den E-Mail-Versand
werden diese Repository-Secrets benötigt:

| Secret | Inhalt |
|---|---|
| `SMTP_USER` | Gmail-Adresse des Absenders |
| `SMTP_PASS` | Gmail App-Passwort |
| `EMAIL_TO` | Empfängeradresse (ohne Angabe: an `SMTP_USER`) |

Die Kalender-Feeds werden über GitHub Pages aus dem Ordner `docs/` veröffentlicht.
