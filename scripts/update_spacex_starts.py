#!/usr/bin/env python3
"""Aktualisiert data/spacex-starts.json ohne KI.

Quelle: Launch Library 2 (The Space Devs), dieselbe Datenbasis wie The Space Road.
Zaehlweise fuer jedes Jahr gleich:
  * nur SpaceX, nur Orbitalstarts (Orbit "Suborbital" zaehlt nicht, also keine
    suborbitalen Starship-Testfluege),
  * nur gestartete Fluege: Status Success, Failure, Partial Failure, In Flight.
    Geplante Starts (Go, TBC, TBD, Hold) zaehlen nicht.
  * Jahr in UTC.

Jahreswechsel: Das laufende Jahr kommt aus dem UTC-Datum. Am 1. Januar wird das
bisherige laufende Jahr automatisch zum Vorjahr (previous_year_total), und ytd
beginnt bei den Starts des neuen Jahres (anfangs 0).

Schutz:
  * Standard ist --dry-run (schreibt nichts). --write schreibt atomar.
  * Bei Abruf- oder Lesefehler bleibt die Datei unveraendert, Exit-Code 0
    (nur Warnung), damit der Workflow nicht rot wird. --strict gibt dann 1.
  * Im selben Jahr wird ein sinkender Wert nicht uebernommen (Warnung).
  * Schreibt nur, wenn sich inhaltlich etwas geaendert hat.

Beispiele:
  python3 scripts/update_spacex_starts.py --dry-run
  python3 scripts/update_spacex_starts.py --write
  python3 scripts/update_spacex_starts.py --dry-run --today 2027-01-01
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "spacex-starts.json"
API = "https://ll.thespacedevs.com/2.2.0/launch/"
LAUNCHED = {"Success", "Failure", "Partial Failure", "In Flight"}
PAGE = 100


def warn(msg: str) -> None:
    print(f"::warning::{msg}")
    print(f"WARNUNG: {msg}", file=sys.stderr)


def fetch_year(year: int) -> list[dict]:
    results: list[dict] = []
    offset = 0
    while True:
        q = urllib.parse.urlencode({
            "lsp__name": "SpaceX",
            "net__gte": f"{year}-01-01T00:00:00Z",
            "net__lt": f"{year + 1}-01-01T00:00:00Z",
            "limit": PAGE,
            "offset": offset,
            "mode": "detailed",
        })
        last_err: Exception | None = None
        data = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(API + "?" + q, headers={"User-Agent": "cybergigafactory-spacex-starts/1.0"})
                with urllib.request.urlopen(req, timeout=45) as r:
                    data = json.load(r)
                break
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code == 429:
                    time.sleep(20 * (attempt + 1))
                elif e.code >= 500:
                    time.sleep(5 * (attempt + 1))
                else:
                    raise
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_err = e
                time.sleep(5 * (attempt + 1))
        if data is None:
            raise RuntimeError(f"Abruf {year} fehlgeschlagen: {last_err}")
        batch = data.get("results")
        if not isinstance(batch, list):
            raise RuntimeError(f"Unerwartete Antwort fuer {year}")
        results.extend(batch)
        if not data.get("next"):
            break
        offset += PAGE
        if offset > 1000:
            raise RuntimeError("Zu viele Seiten")
        time.sleep(1)
    return results


def count_orbital(launches: list[dict]) -> tuple[int, dict[str, int], dict | None]:
    by_rocket: dict[str, int] = {}
    last = None
    n = 0
    for l in launches:
        lsp = (l.get("launch_service_provider") or {}).get("name")
        if lsp != "SpaceX":
            continue
        status = (l.get("status") or {}).get("abbrev")
        if status not in LAUNCHED:
            continue
        orbit = ((l.get("mission") or {}).get("orbit") or {})
        orbit_name = orbit.get("name") if isinstance(orbit, dict) else None
        if orbit_name == "Suborbital":
            continue
        rocket = ((l.get("rocket") or {}).get("configuration") or {}).get("name") or "Unbekannt"
        by_rocket[rocket] = by_rocket.get(rocket, 0) + 1
        n += 1
        net = l.get("net") or ""
        if last is None or net > (last.get("net") or ""):
            last = {"net": net, "name": l.get("name") or "", "rocket": rocket}
    order = ["Falcon 9", "Falcon Heavy", "Starship"]
    by_rocket = dict(sorted(by_rocket.items(), key=lambda kv: (order.index(kv[0]) if kv[0] in order else 99, kv[0])))
    return n, by_rocket, last


def load_old() -> dict | None:
    try:
        return json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def write_atomic(doc: dict) -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=OUT.parent, prefix=".spacex-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, OUT)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--today", help="UTC-Datum YYYY-MM-DD fuer Tests des Jahreswechsels")
    args = ap.parse_args()
    fail = 1 if args.strict else 0

    today = date.fromisoformat(args.today) if args.today else datetime.now(timezone.utc).date()
    year = today.year
    prev = year - 1

    try:
        cur_n, cur_by, last = count_orbital(fetch_year(year))
        time.sleep(1)
        prev_n, prev_by, _ = count_orbital(fetch_year(prev))
    except Exception as e:  # Datei bleibt unveraendert
        warn(f"SpaceX-Starts nicht aktualisiert: {e}")
        return fail

    if prev_n <= 0:
        warn(f"Vorjahr {prev} hat 0 Orbitalstarts, das ist unplausibel. Datei bleibt unveraendert.")
        return fail

    old = load_old()
    if old and old.get("year") == year:
        if isinstance(old.get("ytd"), int) and cur_n < old["ytd"]:
            warn(f"Neuer Wert {cur_n} liegt unter dem bisherigen {old['ytd']} fuer {year}. Datei bleibt unveraendert.")
            return fail
        if isinstance(old.get("previous_year_total"), int) and old.get("previous_year") == prev and prev_n < old["previous_year_total"]:
            warn(f"Vorjahreswert {prev_n} liegt unter dem bisherigen {old['previous_year_total']}. Datei bleibt unveraendert.")
            return fail

    doc = {
        "note": "SpaceX Orbitalstarts. Pflege: GitHub Action update-search-index.yml zweimal taeglich, ohne KI. Nur Orbitalstarts, gleiche Zaehlweise fuer beide Jahre. Jahreswechsel automatisch nach UTC-Datum.",
        "counting": "Nur Orbitalstarts von SpaceX, die gestartet sind. Suborbitale Starship-Testfluege und geplante Starts zaehlen nicht. Jahr in UTC.",
        "source_name": "Launch Library 2 (The Space Devs)",
        "source_url": "https://ll.thespacedevs.com/2.2.0/launch/",
        "link_url": "https://www.spacex.com/launches/",
        "fetched_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "year": year,
        "ytd": cur_n,
        "by_rocket": cur_by,
        "previous_year": prev,
        "previous_year_total": prev_n,
        "previous_by_rocket": prev_by,
        "progress_percent": round(cur_n / prev_n * 100, 1),
        "last_launch": last,
    }

    def content(d: dict | None) -> dict:
        return {k: v for k, v in (d or {}).items() if k != "fetched_at"}

    changed = content(old) != content(doc)
    print(json.dumps({k: doc[k] for k in ("year", "ytd", "by_rocket", "previous_year", "previous_year_total", "progress_percent")}, ensure_ascii=False))
    if not changed:
        print("Keine inhaltliche Aenderung.")
        return 0
    if args.write:
        write_atomic(doc)
        print(f"Geschrieben: {OUT}")
    else:
        print("Dry-run: nichts geschrieben.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
