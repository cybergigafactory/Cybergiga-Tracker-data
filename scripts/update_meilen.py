#!/usr/bin/env python3
"""Aktualisiert data/robotaxi-meilen.json und data/fsd-meilen.json von Teslas Sicherheitsseiten.

Gedacht fuer den woechentlichen Montagslauf ohne KI-Tokens.

Abruf: tesla.com antwortet auf einfache HTTP-Clients (urllib, curl, headless Chrome)
mit HTTP 403 (Akamai "Access Denied"). Ein echter Chrome im sichtbaren Modus
(headless=False) kommt durch. Deshalb:
  1. Versuch mit urllib (falls Tesla einfache Abrufe wieder zulaesst).
  2. Sonst Playwright + Google Chrome, headless=False. Ohne DISPLAY wird das
     Skript einmal unter "xvfb-run -a" neu gestartet, falls xvfb-run vorhanden ist.
Die Zaehler auf beiden Seiten laufen im Browser live weiter und zeigen anfangs
kurz einen Platzhalter (Robotaxi: Stand des letzten Berichts, FSD: alter Startwert).
Gelesen wird deshalb erst, wenn zwei Messungen im Abstand von 1,5 s beide ueber
dem Platzhalter liegen und der Zuwachs zur Live-Rate passt.

Regeln:
  * Update nur, wenn neuer Wert >= alter miles_base und Abstand seit fetched_at >= 1 h.
  * miles_per_hour (FSD auch city_miles_per_hour) = Delta / verstrichene Stunden,
    nur ueberschreiben, wenn Abstand >= 24 h und Rate plausibel; sonst alte Rate behalten.
  * Robotaxi-Staedte nur uebernehmen, wenn Teslas "As of"-Datum neuer ist als cities_as_of.
  * Standard ist --dry-run (schreibt nichts). --write schreibt atomar.
  * Bei Abruf- oder Lesefehler bleibt die jeweilige Datei unveraendert, Exit-Code 1.

Beispiele:
  python3 scripts/update_meilen.py --dry-run
  python3 scripts/update_meilen.py --dry-run --only fsd
  python3 scripts/update_meilen.py --write
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
ROBOTAXI_PATH = ROOT / "data" / "robotaxi-meilen.json"
FSD_PATH = ROOT / "data" / "fsd-meilen.json"

ROBOTAXI_URL = "https://www.tesla.com/robotaxi/safety"
FSD_URL = "https://www.tesla.com/fsd/safety"

KM_FACTOR = 1.609344
MIN_UPDATE_HOURS = 1.0
MIN_RATE_HOURS = 24.0

# Plausible Grenzen fuer die Stundenrate (Meilen pro Stunde).
RATE_BOUNDS = {
    "robotaxi": (1000.0, 100000.0),
    "fsd": (200000.0, 10000000.0),
    "fsd_city": (50000.0, 5000000.0),
}
# Zusaetzlich: neue Rate hoechstens Faktor X von der alten Rate entfernt.
RATE_MAX_FACTOR = 4.0

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
CHROME_CANDIDATES = ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium"]
XVFB_MARKER = "UPDATE_MEILEN_XVFB"

MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
MONTHS_DE = ["Jan.", "Feb.", "März", "Apr.", "Mai", "Juni", "Juli", "Aug.", "Sep.", "Okt.", "Nov.", "Dez."]
STATE_ABBR = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA",
    "rhode island": "RI", "south carolina": "SC", "south dakota": "SD", "tennessee": "TN",
    "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
    stream=sys.stderr,
)
logging.Formatter.converter = time.gmtime
log = logging.getLogger("meilen")


class FetchError(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path.name} ist kein Objekt")
    return data


def atomic_write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


def parse_number(text: str | None) -> int | None:
    if not text:
        return None
    cleaned = text.strip().replace("\u00a0", "").replace(" ", "")
    if not re.fullmatch(r"\d{1,3}(,\d{3})+|\d+", cleaned):
        return None
    return int(cleaned.replace(",", ""))


def fmt(n: Any) -> str:
    if isinstance(n, (int, float)) and not isinstance(n, bool):
        if isinstance(n, float):
            return f"{n:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
        return f"{n:,}".replace(",", ".")
    return str(n)


# ---------------------------------------------------------------- Abruf

def fetch_urllib(url: str) -> str | None:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200 and "Access Denied" not in body[:2000]:
                return body
            log.info("urllib %s: HTTP %s", url, resp.status)
    except urllib.error.HTTPError as exc:
        log.info("urllib %s: HTTP %s, weiter mit Browser", url, exc.code)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.info("urllib %s: %s, weiter mit Browser", url, exc)
    return None


def maybe_reexec_under_xvfb() -> None:
    if os.environ.get("DISPLAY") or os.environ.get(XVFB_MARKER):
        return
    xvfb = shutil.which("xvfb-run")
    if not xvfb:
        return
    log.info("Kein DISPLAY, Neustart unter xvfb-run")
    env = dict(os.environ, **{XVFB_MARKER: "1"})
    os.execvpe(xvfb, [xvfb, "-a", sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]], env)


class Browser:
    """Sichtbarer Chrome ueber Playwright. Wird nur bei Bedarf gestartet."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None

    def page(self):
        if self._browser is None:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise FetchError("Playwright ist nicht installiert") from exc
            if not os.environ.get("DISPLAY"):
                raise FetchError("Kein DISPLAY fuer sichtbaren Chrome und xvfb-run nicht nutzbar")
            exe = next((c for c in CHROME_CANDIDATES if Path(c).exists()), None)
            self._pw = sync_playwright().start()
            kwargs: dict[str, Any] = {"headless": False}
            if exe:
                kwargs["executable_path"] = exe
            self._browser = self._pw.chromium.launch(**kwargs)
        ctx = self._browser.new_context(locale="en-US")
        return ctx.new_page()

    def close(self) -> None:
        try:
            if self._browser is not None:
                self._browser.close()
        finally:
            if self._pw is not None:
                self._pw.stop()


READ_JS = """(ids) => ids.map(id => { const e = document.getElementById(id); return e ? e.textContent : null; })"""


def read_live_counters(browser: Browser, url: str, ids: list[str], min_values: list[int]) -> tuple[list[int], datetime, str]:
    """Oeffnet die Seite und liest die Live-Zaehler, sobald sie den Platzhalter verlassen haben."""
    page = browser.page()
    try:
        resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
        status = resp.status if resp else None
        if status != 200:
            raise FetchError(f"{url}: HTTP {status} ({page.title()})")
        deadline = time.time() + 45
        prev: list[int] | None = None
        while time.time() < deadline:
            raw = page.evaluate(READ_JS, ids)
            vals = [parse_number(x) for x in raw]
            now = utcnow()
            if all(v is not None for v in vals):
                cur = [int(v) for v in vals]  # type: ignore[arg-type]
                if prev is not None and all(c >= m for c, m in zip(cur, min_values)):
                    # Live-Zaehler: monoton und Zuwachs klein gegenueber dem Wert selbst.
                    if all(c >= p and (c - p) <= max(p * 0.001, 50) for c, p in zip(cur, prev)):
                        html = page.content()
                        log.info("%s via Browser gelesen: %s", url, cur)
                        return cur, now, html
                prev = cur
            time.sleep(1.5)
        raise FetchError(f"{url}: Live-Zaehler nicht stabil lesbar (zuletzt {prev})")
    finally:
        page.context.close()


def fetch_page(browser: Browser, url: str, ids: list[str], min_values: list[int]) -> tuple[list[int], datetime, str, str]:
    body = fetch_urllib(url)
    if body is not None:
        # Nur brauchbar, wenn der Live-Wert schon im HTML steht. Der Server liefert
        # normalerweise nur den Platzhalter, deshalb zaehlt hier nur ein Wert ueber der Schwelle.
        vals = []
        for el_id, m in zip(ids, min_values):
            match = re.search(r'id="' + re.escape(el_id) + r'"[^>]*>([^<]*)<', body)
            v = parse_number(match.group(1)) if match else None
            vals.append(v)
        if all(v is not None and v >= m for v, m in zip(vals, min_values)):
            log.info("%s via urllib gelesen: %s", url, vals)
            return [int(v) for v in vals], utcnow(), body, "urllib"  # type: ignore[arg-type]
        log.info("urllib %s: nur Platzhalter im HTML, weiter mit Browser", url)
    vals, now, html = read_live_counters(browser, url, ids, min_values)
    return vals, now, html, "browser"


# ---------------------------------------------------------------- Staedte (Robotaxi)

def parse_as_of(html: str) -> date | None:
    m = re.search(r'robotaxi-miles-chart__total-note">\s*As of ([A-Z][a-z]+) (\d{1,2}), (\d{4})', html)
    if not m:
        m = re.search(r'"t_totalNote":"As of ([A-Z][a-z]+) (\d{1,2}), (\d{4})"', html)
    if not m:
        return None
    month = MONTHS.get(m.group(1).lower())
    if not month:
        return None
    try:
        return date(int(m.group(3)), month, int(m.group(2)))
    except ValueError:
        return None


def parse_cities(html: str) -> list[dict[str, Any]]:
    out = []
    for name, miles in re.findall(
        r'location-name">([^<]+)</dt>\s*<dd class="[^"]*location-miles">([^<]+)<',
        html,
    ):
        num = parse_number(miles.replace("mi", "").strip())
        if num is None:
            continue
        out.append({"name": name.strip(), "miles": num})
    return out


def parse_coming_soon(html: str) -> list[str]:
    m = re.search(r'"comingSoonCities":(\[.*?\])', html)
    if not m:
        return []
    try:
        items = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    result = []
    for it in items:
        raw = str(it.get("t_name") or "").strip()
        if "," not in raw:
            return []
        city, state = [x.strip() for x in raw.rsplit(",", 1)]
        abbr = state if len(state) == 2 and state.isupper() else STATE_ABBR.get(state.lower())
        if not abbr:
            return []
        result.append(f"{city}, {abbr}")
    return result


def de_date(d: date) -> str:
    return f"{d.day}. {MONTHS_DE[d.month - 1]} {d.year}"


def update_cities(doc: dict[str, Any], html: str, warnings: list[str]) -> bool:
    as_of = parse_as_of(html)
    old_as_of_raw = doc.get("cities_as_of")
    try:
        old_as_of = date.fromisoformat(str(old_as_of_raw)) if old_as_of_raw else None
    except ValueError:
        old_as_of = None
    if as_of is None:
        warnings.append("Robotaxi: 'As of'-Datum der Staedte nicht gefunden, Staedte unveraendert")
        return False
    if old_as_of is not None and as_of <= old_as_of:
        return False
    cities = parse_cities(html)
    if not cities:
        warnings.append(f"Robotaxi: neuer Staedte-Stand {as_of}, aber Staedte nicht lesbar, Staedte unveraendert")
        return False
    old_cities = {c.get("name"): c for c in doc.get("cities") or [] if isinstance(c, dict)}
    new_list = []
    for c in cities:
        row: dict[str, Any] = {"name": c["name"]}
        if "," in c["name"]:
            row["state"] = c["name"].rsplit(",", 1)[1].strip()
        row["miles"] = c["miles"]
        row["km"] = round(c["miles"] * KM_FACTOR)
        old = old_cities.get(c["name"])
        if old and old.get("status"):
            row["status"] = old["status"]
        new_list.append(row)
    doc["cities"] = new_list
    soon = parse_coming_soon(html)
    if soon:
        doc["coming_soon"] = soon
    doc["cities_as_of"] = as_of.isoformat()
    doc["cities_note"] = f"Städte-Aufschlüsselung aus Teslas letztem Sicherheitsbericht (Stand {de_date(as_of)})."
    return True


# ---------------------------------------------------------------- Bewertung

def rate_ok(kind: str, new_rate: float, old_rate: Any) -> tuple[bool, str]:
    lo, hi = RATE_BOUNDS[kind]
    if not (lo <= new_rate <= hi):
        return False, f"Rate {new_rate:.0f} ausserhalb {lo:.0f}..{hi:.0f}"
    if isinstance(old_rate, (int, float)) and old_rate > 0:
        if new_rate > old_rate * RATE_MAX_FACTOR or new_rate < old_rate / RATE_MAX_FACTOR:
            return False, f"Rate {new_rate:.0f} weicht mehr als Faktor {RATE_MAX_FACTOR:g} von alter Rate {old_rate} ab"
    return True, ""


def evaluate(
    kind: str,
    label: str,
    old_base: int,
    new_val: int,
    hours: float,
    old_rate: Any,
    warnings: list[str],
) -> tuple[bool, int | None, float]:
    """Liefert (update_ok, neue_rate_oder_None_wenn_alt_behalten, berechnete_rate)."""
    delta = new_val - old_base
    calc = delta / hours if hours > 0 else float("nan")
    if new_val < old_base:
        warnings.append(f"{label}: neuer Wert {new_val} < alter Wert {old_base}, kein Update")
        return False, None, calc
    if hours < MIN_UPDATE_HOURS:
        warnings.append(f"{label}: Abstand {hours:.2f} h < {MIN_UPDATE_HOURS:g} h, kein Update")
        return False, None, calc
    if hours < MIN_RATE_HOURS:
        warnings.append(f"{label}: Abstand {hours:.2f} h < {MIN_RATE_HOURS:g} h, alte Rate {old_rate} bleibt")
        return True, None, calc
    ok, why = rate_ok(kind, calc, old_rate)
    if not ok:
        warnings.append(f"{label}: {why}, alte Rate {old_rate} bleibt")
        return True, None, calc
    return True, int(round(calc)), calc


def process_robotaxi(browser: Browser) -> dict[str, Any]:
    doc = load_json(ROBOTAXI_PATH)
    old_base = int(doc["miles_base"])
    old_fetched = parse_iso(doc.get("fetched_at"))
    if old_fetched is None:
        raise RuntimeError("robotaxi-meilen.json ohne gueltiges fetched_at")
    # Schwelle: unter 50 % des alten Werts ist sicher der Platzhalter (Berichtsstand).
    vals, now, html, via = fetch_page(browser, ROBOTAXI_URL, ["robotaxi-fsd-distance"], [int(old_base * 0.5)])
    new_val = vals[0]
    hours = (now - old_fetched).total_seconds() / 3600
    warnings: list[str] = []
    ok, new_rate, calc = evaluate("robotaxi", "Robotaxi", old_base, new_val, hours, doc.get("miles_per_hour"), warnings)
    new_doc = json.loads(json.dumps(doc))
    cities_changed = False
    if ok:
        new_doc["previous"] = {"miles": old_base, "fetched_at": doc.get("fetched_at")}
        new_doc["miles_base"] = new_val
        new_doc["km_base"] = round(new_val * KM_FACTOR)
        new_doc["km_factor"] = KM_FACTOR
        new_doc["fetched_at"] = iso(now)
        if new_rate is not None:
            new_doc["miles_per_hour"] = new_rate
        cities_changed = update_cities(new_doc, html, warnings)
    else:
        # Auch ohne Zaehler-Update darf ein neuer Staedte-Bericht uebernommen werden.
        cities_changed = update_cities(new_doc, html, warnings)
    return {
        "name": "robotaxi", "path": ROBOTAXI_PATH, "via": via, "old": doc, "new": new_doc,
        "old_base": old_base, "new_val": new_val, "hours": hours, "delta": new_val - old_base,
        "calc": calc, "ok": ok, "new_rate": new_rate, "warnings": warnings,
        "cities_changed": cities_changed, "as_of": parse_as_of(html),
    }


def process_fsd(browser: Browser) -> dict[str, Any]:
    doc = load_json(FSD_PATH)
    old_base = int(doc["miles_base"])
    old_city = int(doc["city_miles_base"])
    old_fetched = parse_iso(doc.get("fetched_at"))
    if old_fetched is None:
        raise RuntimeError("fsd-meilen.json ohne gueltiges fetched_at")
    vals, now, html, via = fetch_page(
        browser, FSD_URL, ["total-fsd-mileage", "city-fsd-mileage"],
        [int(old_base * 0.5), int(old_city * 0.5)],
    )
    new_val, new_city = vals
    hours = (now - old_fetched).total_seconds() / 3600
    warnings: list[str] = []
    ok, new_rate, calc = evaluate("fsd", "FSD", old_base, new_val, hours, doc.get("miles_per_hour"), warnings)
    ok_c, new_city_rate, calc_c = evaluate(
        "fsd_city", "FSD City", old_city, new_city, hours, doc.get("city_miles_per_hour"), warnings
    )
    ok = ok and ok_c
    if new_city > new_val:
        warnings.append("FSD: City-Meilen groesser als Gesamtmeilen, kein Update")
        ok = False
    new_doc = json.loads(json.dumps(doc))
    if ok:
        new_doc["previous"] = {"miles": old_base, "city_miles": old_city, "fetched_at": doc.get("fetched_at")}
        new_doc["miles_base"] = new_val
        new_doc["km_base"] = round(new_val * KM_FACTOR)
        new_doc["city_miles_base"] = new_city
        new_doc["city_km_base"] = round(new_city * KM_FACTOR)
        new_doc["km_factor"] = KM_FACTOR
        new_doc["fetched_at"] = iso(now)
        if new_rate is not None:
            new_doc["miles_per_hour"] = new_rate
        if new_city_rate is not None:
            new_doc["city_miles_per_hour"] = new_city_rate
    return {
        "name": "fsd", "path": FSD_PATH, "via": via, "old": doc, "new": new_doc,
        "old_base": old_base, "new_val": new_val, "old_city": old_city, "new_city": new_city,
        "hours": hours, "delta": new_val - old_base, "delta_city": new_city - old_city,
        "calc": calc, "calc_city": calc_c, "ok": ok, "new_rate": new_rate,
        "new_city_rate": new_city_rate, "warnings": warnings,
    }


def report(r: dict[str, Any], write: bool) -> None:
    old, new = r["old"], r["new"]
    mode = "write" if write else "dry-run"
    print(f"[{r['name']}] modus={mode} quelle={r['via']} datei={r['path'].relative_to(ROOT)}")
    print(
        f"  gesamt: alt={fmt(r['old_base'])} ({old.get('fetched_at')}) neu={fmt(r['new_val'])} "
        f"({new.get('fetched_at') if r['ok'] else 'nicht uebernommen'}) delta={fmt(r['delta'])} "
        f"stunden={r['hours']:.2f} rate_berechnet={fmt(r['calc'])}/h"
    )
    print(
        f"  miles_per_hour: alt={fmt(old.get('miles_per_hour'))} neu={fmt(new.get('miles_per_hour'))}"
        + ("" if r["new_rate"] is not None else " (alte Rate behalten)")
    )
    if r["name"] == "fsd":
        print(
            f"  city:   alt={fmt(r['old_city'])} neu={fmt(r['new_city'])} delta={fmt(r['delta_city'])} "
            f"rate_berechnet={fmt(r['calc_city'])}/h"
        )
        print(
            f"  city_miles_per_hour: alt={fmt(old.get('city_miles_per_hour'))} neu={fmt(new.get('city_miles_per_hour'))}"
            + ("" if r["new_city_rate"] is not None else " (alte Rate behalten)")
        )
    if r["ok"]:
        print(f"  km_base: alt={fmt(old.get('km_base'))} neu={fmt(new.get('km_base'))}")
        if r["name"] == "fsd":
            print(f"  city_km_base: alt={fmt(old.get('city_km_base'))} neu={fmt(new.get('city_km_base'))}")
    if r["name"] == "robotaxi":
        print(
            f"  staedte: as_of_seite={r['as_of']} cities_as_of={old.get('cities_as_of')} "
            f"{'AKTUALISIERT' if r['cities_changed'] else 'unveraendert'}"
        )
    for w in r["warnings"]:
        print(f"  WARNUNG: {w}")
    changed = new != old
    print(f"  ergebnis: {'Update moeglich' if changed else 'keine Aenderung'}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Robotaxi- und FSD-Meilen von tesla.com aktualisieren")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts schreiben (Standard)")
    g.add_argument("--write", action="store_true", help="JSON-Dateien atomar schreiben")
    ap.add_argument("--only", choices=["robotaxi", "fsd"], help="nur eine Quelle")
    args = ap.parse_args()
    write = bool(args.write)

    maybe_reexec_under_xvfb()

    todo = [args.only] if args.only else ["robotaxi", "fsd"]
    browser = Browser()
    results = []
    failed = False
    try:
        for name in todo:
            try:
                results.append(process_robotaxi(browser) if name == "robotaxi" else process_fsd(browser))
            except Exception as exc:  # Datei bleibt unveraendert
                failed = True
                log.error("%s: %s", name, exc)
                print(f"[{name}] FEHLER: {exc} (Datei unveraendert)")
    finally:
        browser.close()

    for r in results:
        report(r, write)
        if write and r["new"] != r["old"]:
            atomic_write(r["path"], r["new"])
            check = load_json(r["path"])
            if check != r["new"]:
                failed = True
                log.error("%s: Kontrolle nach Schreiben fehlgeschlagen", r["path"].name)
            else:
                print(f"  geschrieben: {r['path'].relative_to(ROOT)}")
        elif write:
            print(f"  nicht geschrieben: {r['path'].relative_to(ROOT)} (keine Aenderung)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
