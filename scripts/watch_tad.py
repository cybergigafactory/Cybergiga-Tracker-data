#!/usr/bin/env python3
"""Taeglicher TAD-Abgleich (KI-frei, nur Standardbibliothek).

EU-Quelle: https://tad-tracker.eu/data/countries.json
Weltquelle: https://fsdmap.strics.at (markets-Array im HTML, nur Nicht-EU),
Ergaenzung GB/CH/NO aus GitHub slashrsm/weneedfsd_eu data/status.json.
Vergleich mit data/tad-watch-state.json sowie tad-fsd.json.

Signal A: Hash einer Quelle hat sich geaendert.
Signal B: Ein Land ist dort zugelassen (approved), in tad-fsd.json aber nicht.
Nur bei A oder B (oder --test-signal oder quelle_kaputt) geht ein POST an den Webhook.
Ein POST pro Lauf buendelt alle Signale, jeweils mit Quellenname und Laendern.
Erster Lauf einer Quelle: Baseline fuer den Hash, kein Signal A.
Signal B gilt auch beim ersten Welt-Lauf, wenn wirklich ein Land in tad-fsd.json fehlt.
Abruf- oder Parsefehler machen den Lauf nie rot (Exit 0). Fehlerzaehler pro Quelle,
nach 3 in Folge einmal signal quelle_kaputt mit Quellenname, danach erst wieder
nach Erholung.
Alle 14 Tage ein stiller Heartbeat (State aendert sich, Workflow committet).
State nur bei Aenderung, Erholung, neuer Baseline oder Heartbeat schreiben.

Env: TAD_WEBHOOK_URL, TAD_WEBHOOK_KEY (Repository-Secrets).
Nie URL oder Schluessel ausgeben.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE_EU = "https://tad-tracker.eu/data/countries.json"
SOURCE_EU_NAME = "tad-tracker.eu"
SOURCE_WORLD = "https://fsdmap.strics.at"
SOURCE_WORLD_NAME = "fsdmap.strics.at"
SOURCE_WENEED = (
    "https://raw.githubusercontent.com/slashrsm/weneedfsd_eu/main/data/status.json"
)
SOURCE_WENEED_NAME = "slashrsm/weneedfsd_eu"
WENEED_ISOS = frozenset({"GB", "CH", "NO"})
UA = "CybergigaTadWatch/1.0 (+https://github.com/cybergigafactory/Cybergiga-Tracker-data)"
FETCH_TRIES = 3
FETCH_TIMEOUT = 30
WEBHOOK_TRIES = 3
HEARTBEAT_DAYS = 14
ERROR_LIMIT = 3

# EU-27. Nicht-EU aus der Weltquelle wird daran gemessen, nicht an der Region.
EU_ISO = frozenset(
    {
        "AT",
        "BE",
        "BG",
        "HR",
        "CY",
        "CZ",
        "DK",
        "EE",
        "FI",
        "FR",
        "DE",
        "GR",
        "HU",
        "IE",
        "IT",
        "LV",
        "LT",
        "LU",
        "MT",
        "NL",
        "PL",
        "PT",
        "RO",
        "SK",
        "SI",
        "ES",
        "SE",
    }
)

ISO3_TO_ISO2 = {
    "AUT": "AT",
    "BEL": "BE",
    "BGR": "BG",
    "HRV": "HR",
    "CYP": "CY",
    "CZE": "CZ",
    "DNK": "DK",
    "EST": "EE",
    "FIN": "FI",
    "FRA": "FR",
    "DEU": "DE",
    "GRC": "GR",
    "HUN": "HU",
    "IRL": "IE",
    "ITA": "IT",
    "LVA": "LV",
    "LTU": "LT",
    "LUX": "LU",
    "MLT": "MT",
    "NLD": "NL",
    "POL": "PL",
    "PRT": "PT",
    "ROU": "RO",
    "SVK": "SK",
    "SVN": "SI",
    "ESP": "ES",
    "SWE": "SE",
    "USA": "US",
    "CAN": "CA",
    "MEX": "MX",
    "PRI": "PR",
    "AUS": "AU",
    "NZL": "NZ",
    "KOR": "KR",
    "CHN": "CN",
    "GBR": "GB",
    "CHE": "CH",
    "NOR": "NO",
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def norm_iso(code) -> str:
    if code is None:
        return ""
    s = str(code).strip().upper().replace(".", "")
    if not s:
        return ""
    if s in ISO3_TO_ISO2:
        return ISO3_TO_ISO2[s]
    if len(s) == 2 and s.isalpha():
        return s
    return ""


def fetch_body(url: str, accept: str) -> tuple[bytes | None, str, str]:
    """Gibt (body, content_type, fehlertext) zurueck. Fehlertext leer bei Erfolg."""
    err = "unbekannter Abruffehler"
    ctype = ""
    for attempt in range(1, FETCH_TRIES + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if resp.status != 200:
                    err = "HTTP %s" % resp.status
                else:
                    return resp.read(), ctype, ""
        except urllib.error.HTTPError as exc:
            err = "HTTP %s" % exc.code
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            err = type(exc).__name__
        except Exception as exc:
            err = type(exc).__name__
        if attempt < FETCH_TRIES:
            print("Abruf %s Versuch %s/%s fehlgeschlagen (%s), neuer Versuch" % (url, attempt, FETCH_TRIES, err))
            time.sleep(5 * attempt)
    return None, ctype, err


def fetch_countries(url: str) -> tuple[dict | None, str]:
    raw, _ctype, err = fetch_body(url, "application/json")
    if err:
        return None, err
    try:
        data = json.loads((raw or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "JSON unlesbar"
    if not isinstance(data, dict) or not isinstance(data.get("countries"), list):
        return None, "JSON ohne Laenderliste"
    return data, ""


def normalize_eu(data: dict) -> tuple[str, list[dict], object, str | None]:
    """Hash, kompakte Laenderzeilen, euApproved, nextMilestone.text."""
    rows_meta = []
    rows_for_hash = []
    for c in data.get("countries") or []:
        if not isinstance(c, dict):
            continue
        iso = norm_iso(c.get("iso") or c.get("iso2") or c.get("code"))
        if not iso:
            continue
        status = c.get("status")
        date = c.get("date")
        src = c.get("source") or {}
        src_url = src.get("url") if isinstance(src, dict) else None
        name = c.get("name") or ""
        rows_meta.append(
            {"iso": iso, "name": name, "status": status, "date": date, "source_url": src_url}
        )
        rows_for_hash.append((iso, status, date, src_url))
    rows_meta.sort(key=lambda r: r["iso"])
    rows_for_hash.sort()
    next_text = (data.get("nextMilestone") or {}).get("text") if isinstance(data.get("nextMilestone"), dict) else None
    eu = data.get("euApproved")
    core = {"euApproved": eu, "rows": rows_for_hash, "next": next_text}
    digest = hashlib.sha256(
        json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return digest, rows_meta, eu, next_text


def hash_rows(rows: list[dict]) -> str:
    rows_for_hash = sorted(
        (r["iso"], r.get("status"), r.get("date"), r.get("source_url")) for r in rows
    )
    return hashlib.sha256(
        json.dumps(rows_for_hash, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def approved_in_fsd(tad_fsd: dict) -> set[str]:
    out = set()
    for c in tad_fsd.get("countries") or []:
        if not isinstance(c, dict):
            continue
        iso = norm_iso(c.get("iso2") or c.get("iso") or c.get("code"))
        if iso and (c.get("status") or "").strip().lower() == "approved":
            out.add(iso)
    return out


def signal_b_rows(rows: list[dict], ours: set[str]) -> list[dict]:
    out = []
    for r in rows:
        if (r.get("status") or "").strip().lower() != "approved":
            continue
        if r["iso"] in ours:
            continue
        item = {
            "iso": r["iso"],
            "name": r.get("name") or "",
            "date": r.get("date"),
            "status": r.get("status"),
        }
        if r.get("origin"):
            item["origin"] = r["origin"]
        out.append(item)
    return out


def changed_countries(old_rows: list[dict], new_rows: list[dict]) -> list[dict]:
    old_map = {r["iso"]: r for r in old_rows if isinstance(r, dict) and r.get("iso")}
    new_map = {r["iso"]: r for r in new_rows if isinstance(r, dict) and r.get("iso")}
    out = []
    for iso in sorted(set(old_map) | set(new_map)):
        o, n = old_map.get(iso), new_map.get(iso)
        okey = (None if not o else (o.get("status"), o.get("date"), o.get("source_url")))
        nkey = (None if not n else (n.get("status"), n.get("date"), n.get("source_url")))
        if okey == nkey:
            continue
        item = {
            "iso": iso,
            "name": (n or o or {}).get("name") or "",
            "old_status": None if not o else o.get("status"),
            "new_status": None if not n else n.get("status"),
            "old_date": None if not o else o.get("date"),
            "new_date": None if not n else n.get("date"),
        }
        origin = (n or o or {}).get("origin")
        if origin:
            item["origin"] = origin
        out.append(item)
    return out


def post_webhook(payload: dict) -> int:
    """POST JSON. Gibt HTTP-Status zurueck, 0 wenn nicht gesendet oder kein Status."""
    url = (os.environ.get("TAD_WEBHOOK_URL") or "").strip()
    key = (os.environ.get("TAD_WEBHOOK_KEY") or "").strip()
    if not url or not key:
        print("PROBLEM: TAD_WEBHOOK_URL / TAD_WEBHOOK_KEY fehlen (Repository-Secrets)")
        return 0
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    last = 0
    for attempt in range(1, WEBHOOK_TRIES + 1):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                "User-Agent": UA,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                last = resp.status
                print("Webhook HTTP %s" % last)
                return last
        except urllib.error.HTTPError as exc:
            last = exc.code
            print("Webhook HTTP %s" % last)
            if exc.code in (400, 401, 403, 404):
                return last
        except Exception:
            print("Webhook nicht erreichbar (Versuch %s/%s)" % (attempt, WEBHOOK_TRIES))
        if attempt < WEBHOOK_TRIES:
            time.sleep(5 * attempt)
    return last


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _decode_js_string(html: str, start: int) -> tuple[str, int] | None:
    """start zeigt auf die oeffnende Anfuehrungszeichen. Gibt (text, index danach) zurueck."""
    if start >= len(html) or html[start] != '"':
        return None
    i = start + 1
    chars: list[str] = []
    while i < len(html):
        ch = html[i]
        if ch == "\\":
            if i + 1 >= len(html):
                return None
            nxt = html[i + 1]
            if nxt == "u" and i + 5 < len(html):
                try:
                    chars.append(chr(int(html[i + 2 : i + 6], 16)))
                except ValueError:
                    return None
                i += 6
                continue
            mapping = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
            chars.append(mapping.get(nxt, nxt))
            i += 2
            continue
        if ch == '"':
            return "".join(chars), i + 1
        chars.append(ch)
        i += 1
    return None


def iter_next_f_strings(html: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"self\.__next_f\.push\(\[\d+,", html):
        i = m.end()
        decoded = _decode_js_string(html, i)
        if decoded is None:
            continue
        out.append(decoded[0])
    return out


def _walk_markets(obj, found: list) -> None:
    if isinstance(obj, dict):
        markets = obj.get("markets")
        if (
            isinstance(markets, list)
            and markets
            and isinstance(markets[0], dict)
            and (markets[0].get("code") or markets[0].get("iso") or markets[0].get("iso2"))
        ):
            found.append(obj)
        for v in obj.values():
            _walk_markets(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _walk_markets(v, found)


def _parse_flight_payload(payload: str, found: list) -> None:
    body = payload
    if len(body) >= 2 and body[0].isdigit() and body[1] == ":":
        body = body.split(":", 1)[1]
    body = body.strip()
    if not body or body[0] not in "[{":
        return
    try:
        _walk_markets(json.loads(body), found)
    except json.JSONDecodeError:
        return


def _extract_escaped_markets_array(html: str) -> list | None:
    """Liest ein (ggf. in RSC escaped) markets-Array direkt aus dem HTML."""
    start = -1
    escaped = False
    for marker in ('\\"markets\\":', '"markets":'):
        i = html.find(marker)
        if i >= 0:
            start = i + len(marker)
            escaped = marker.startswith("\\")
            break
    if start < 0:
        return None
    while start < len(html) and html[start] in " \t\n\r":
        start += 1
    if start >= len(html) or html[start] != "[":
        return None

    i = start
    depth = 0
    in_str = False
    raw_chars: list[str] = []
    while i < len(html):
        ch = html[i]
        if escaped and ch == "\\" and i + 1 < len(html):
            nxt = html[i + 1]
            if nxt == "u" and i + 5 < len(html):
                raw_chars.append(html[i : i + 6])
                i += 6
                continue
            raw_chars.append(html[i : i + 2])
            if nxt == '"':
                in_str = not in_str
            i += 2
            continue
        if not escaped and ch == "\\" and i + 1 < len(html):
            raw_chars.append(ch)
            raw_chars.append(html[i + 1])
            i += 2
            continue
        raw_chars.append(ch)
        if not escaped and ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    i += 1
                    break
        i += 1
    else:
        return None

    blob = "".join(raw_chars)
    try:
        if escaped:
            unescaped = json.loads('"' + blob + '"')
            return json.loads(unescaped)
        return json.loads(blob)
    except json.JSONDecodeError:
        return None


def extract_markets_from_html(html: str) -> tuple[list[dict] | None, str | None, str]:
    """Gibt (markets, last_verified, fehlertext) zurueck."""
    if not html or not html.strip():
        return None, None, "HTML leer"
    found: list = []
    payloads = iter_next_f_strings(html)
    for p in payloads:
        _parse_flight_payload(p, found)
    if not found and payloads:
        # Fortsetzungen zusammenziehen, falls das Array ueber Stuecke geht.
        _parse_flight_payload("".join(payloads), found)
        stitched = ""
        for p in payloads:
            part = p.split(":", 1)[1] if len(p) >= 2 and p[0].isdigit() and p[1] == ":" else p
            stitched += part
        if stitched:
            try:
                _walk_markets(json.loads(stitched), found)
            except json.JSONDecodeError:
                # als Rohtext nach markets suchen
                idx = stitched.find('"markets"')
                if idx >= 0:
                    arr = _extract_escaped_markets_array(stitched[idx:])
                    if isinstance(arr, list) and arr:
                        found.append({"markets": arr})
    last_verified = None
    markets = None
    if found:
        obj = found[0]
        markets = obj.get("markets")
        last_verified = obj.get("lastVerified") or obj.get("last_verified")
    if not isinstance(markets, list) or not markets:
        arr = _extract_escaped_markets_array(html)
        if isinstance(arr, list) and arr:
            markets = arr
    if not isinstance(markets, list) or not markets:
        return None, None, "markets-Array nicht parsebar"
    cleaned = [m for m in markets if isinstance(m, dict)]
    if not cleaned:
        return None, None, "markets-Array ohne Objekte"
    return cleaned, last_verified if isinstance(last_verified, str) else None, ""


def market_to_row(item: dict, origin: str) -> dict | None:
    iso = norm_iso(item.get("code") or item.get("iso") or item.get("iso2"))
    if not iso:
        return None
    src = item.get("sourceUrl") or item.get("source_url") or item.get("source")
    if isinstance(src, dict):
        src = src.get("url")
    return {
        "iso": iso,
        "name": item.get("name") or "",
        "status": item.get("status"),
        "date": item.get("date"),
        "source_url": src if isinstance(src, str) or src is None else str(src),
        "origin": origin,
    }


def fetch_world_strics(url: str) -> tuple[list[dict] | None, str | None, str]:
    raw, ctype, err = fetch_body(url, "text/html,application/xhtml+xml")
    if err:
        return None, None, err
    if ctype and "html" not in ctype and "json" not in ctype and "text/plain" not in ctype:
        # Unerwarteter Typ, trotzdem als Text versuchen, sonst als Fehler zaehlen.
        preview = (raw or b"")[:80].lstrip().lower()
        if not (preview.startswith(b"<!doctype") or preview.startswith(b"<html") or preview.startswith(b"{")):
            return None, None, "unerwarteter Content-Type"
    try:
        html = (raw or b"").decode("utf-8")
    except UnicodeDecodeError:
        html = (raw or b"").decode("utf-8", "replace")
    try:
        markets, last_verified, perr = extract_markets_from_html(html)
    except Exception:
        return None, None, "Parse-Absturz abgefangen"
    if perr:
        return None, None, perr
    rows = []
    for m in markets or []:
        row = market_to_row(m, SOURCE_WORLD_NAME)
        if not row:
            continue
        if row["iso"] in EU_ISO:
            continue
        rows.append(row)
    rows.sort(key=lambda r: r["iso"])
    return rows, last_verified, ""


def fetch_weneed(url: str) -> tuple[list[dict] | None, str | None, str]:
    raw, _ctype, err = fetch_body(url, "application/json")
    if err:
        return None, None, err
    try:
        data = json.loads((raw or b"").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, None, "JSON unlesbar"
    if not isinstance(data, dict) or not isinstance(data.get("countries"), list):
        return None, None, "JSON ohne Laenderliste"
    rows = []
    for c in data.get("countries") or []:
        if not isinstance(c, dict):
            continue
        row = market_to_row(c, SOURCE_WENEED_NAME)
        if not row or row["iso"] not in WENEED_ISOS:
            continue
        rows.append(row)
    rows.sort(key=lambda r: r["iso"])
    as_of = data.get("asOf")
    return rows, as_of if isinstance(as_of, str) else None, ""


def merge_world_rows(strics_rows: list[dict], weneed_rows: list[dict]) -> list[dict]:
    by_iso = {r["iso"]: r for r in weneed_rows}
    for r in strics_rows:
        by_iso[r["iso"]] = r
    return [by_iso[k] for k in sorted(by_iso)]


def source_payload(name: str, signal: str, **extra) -> dict:
    out = {"name": name, "signal": signal}
    out.update(extra)
    return out


def bundle_signal(parts: list[dict]) -> str:
    labels = []
    has_kaputt = False
    for p in parts:
        sig = p.get("signal") or ""
        if sig == "quelle_kaputt":
            has_kaputt = True
            continue
        for bit in str(sig).split("+"):
            if bit and bit not in labels:
                labels.append(bit)
    if has_kaputt:
        labels.append("quelle_kaputt")
    return "+".join(labels) if labels else "none"


def apply_heartbeat(state: dict, last_heartbeat: str | None) -> tuple[dict, bool]:
    hb = parse_iso(state.get("last_heartbeat") or last_heartbeat)
    due = hb is None or now_utc() - hb >= timedelta(days=HEARTBEAT_DAYS)
    if due:
        state["last_heartbeat"] = now_iso()
        return state, True
    if not state.get("last_heartbeat"):
        state["last_heartbeat"] = last_heartbeat or now_iso()
    return state, False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-signal", action="store_true", help='POST {"signal":"test"}')
    ap.add_argument("--state", default="data/tad-watch-state.json")
    ap.add_argument("--tad-fsd", default="tad-fsd.json")
    ap.add_argument("--source", default=SOURCE_EU)
    ap.add_argument("--source-world", default=SOURCE_WORLD)
    ap.add_argument("--source-weneed", default=SOURCE_WENEED)
    args = ap.parse_args(argv)

    state_path = Path(args.state)
    fsd_path = Path(args.tad_fsd)
    previous = load_json(state_path) if state_path.is_file() else None
    if previous is not None and not isinstance(previous, dict):
        print("PROBLEM: State-Datei hat kein Objekt, breche ab")
        return 1

    tad_fsd = {"countries": []}
    if fsd_path.is_file():
        loaded = load_json(fsd_path)
        tad_fsd = loaded if isinstance(loaded, dict) else {"countries": []}
    else:
        print("Hinweis: tad-fsd.json fehlt, Signal B nutzt eine leere Liste")
    ours = approved_in_fsd(tad_fsd)

    prev_world = previous.get("world") if previous and isinstance(previous.get("world"), dict) else {}
    prev_supp = prev_world.get("supplement") if isinstance(prev_world.get("supplement"), dict) else {}
    last_heartbeat = (previous or {}).get("last_heartbeat")

    source_parts: list[dict] = []
    write_needed = False
    webhook_needed = False

    state: dict = dict(previous or {})

    # ---------- EU ----------
    eu_data, eu_fetch_err = fetch_countries(args.source)
    eu_errors = int((previous or {}).get("fetch_errors") or 0)
    eu_kaputt_sent = bool((previous or {}).get("quelle_kaputt_sent"))
    eu_ok = False
    eu_is_baseline = previous is None or not previous.get("hash")

    if eu_fetch_err:
        eu_errors += 1
        print("EU-Abruf fehlgeschlagen (%s), Zaehler jetzt %s" % (eu_fetch_err, eu_errors))
        state["fetch_errors"] = eu_errors
        state["last_attempt"] = now_iso()
        write_needed = True
        if eu_errors >= ERROR_LIMIT and not eu_kaputt_sent:
            source_parts.append(
                source_payload(
                    SOURCE_EU_NAME,
                    "quelle_kaputt",
                    fetch_errors=eu_errors,
                    error=eu_fetch_err,
                )
            )
            webhook_needed = True
        elif eu_kaputt_sent:
            print("EU-Quelle weiter stoerend, quelle_kaputt schon gemeldet, kein neuer POST")
        else:
            print("EU noch unter der Grenze von %s Fehlern, kein POST" % ERROR_LIMIT)
    else:
        digest, rows, eu, next_text = normalize_eu(eu_data)
        source_updated = eu_data.get("lastUpdated")
        print("EU-Hash %s, %s Laender, Quelle stand %s" % (digest, len(rows), source_updated or "?"))
        eu_ok = True
        signal_b = signal_b_rows(rows, ours)
        old_hash = None if eu_is_baseline else previous.get("hash")
        signal_a = (not eu_is_baseline) and old_hash != digest
        changed = [] if eu_is_baseline else changed_countries(previous.get("countries") or [], rows)
        eu_recover = bool((previous or {}).get("fetch_errors") or (previous or {}).get("quelle_kaputt_sent"))
        eu_section = {
            "hash": digest,
            "source_last_updated": source_updated,
            "fetched_at": now_iso(),
            "fetch_errors": 0,
            "quelle_kaputt_sent": False,
            "eu_approved": eu,
            "next_milestone": next_text,
            "countries": rows,
        }
        if eu_is_baseline:
            print("EU erster Lauf: Baseline, kein Signal A")
            for k, v in eu_section.items():
                state[k] = v
            write_needed = True
        elif signal_a or signal_b:
            labels = []
            if signal_a:
                labels.append("A")
            if signal_b:
                labels.append("B")
            print("EU-Signal %s, %s geaenderte Laender, %s in Signal B" % ("+".join(labels), len(changed), len(signal_b)))
            part = source_payload(
                SOURCE_EU_NAME,
                "+".join(labels),
                hash_old=old_hash,
                hash_new=digest,
                changed_countries=changed,
                signal_b_countries=signal_b,
            )
            if previous:
                part["eu_approved_old"] = previous.get("eu_approved")
                part["eu_approved_new"] = eu
            source_parts.append(part)
            webhook_needed = True
            # Abschnitt erst nach erfolgreichem POST uebernehmen.
            state["_eu_pending"] = eu_section
        else:
            print("EU: keine Aenderung (A/B)")
            if eu_recover:
                print("EU: Fehlerzaehler nach Erholung zurueckgesetzt")
                for k, v in eu_section.items():
                    state[k] = v
                write_needed = True
            else:
                state["fetch_errors"] = 0
                state["quelle_kaputt_sent"] = False

    # ---------- Welt (strics + weneed) ----------
    strics_rows, last_verified, strics_err = fetch_world_strics(args.source_world)
    weneed_rows, weneed_as_of, weneed_err = fetch_weneed(args.source_weneed)

    world_errors = int(prev_world.get("fetch_errors") or 0)
    world_kaputt_sent = bool(prev_world.get("quelle_kaputt_sent"))
    supp_errors = int(prev_supp.get("fetch_errors") or 0)
    supp_kaputt_sent = bool(prev_supp.get("quelle_kaputt_sent"))

    world_state = dict(prev_world) if prev_world else {}
    supp_state = dict(prev_supp) if prev_supp else {"source": SOURCE_WENEED_NAME}

    if weneed_err:
        supp_errors += 1
        print("Ergaenzung %s fehlgeschlagen (%s), Zaehler jetzt %s" % (SOURCE_WENEED_NAME, weneed_err, supp_errors))
        supp_state["fetch_errors"] = supp_errors
        supp_state["last_attempt"] = now_iso()
        supp_state["source"] = SOURCE_WENEED_NAME
        write_needed = True
        if supp_errors >= ERROR_LIMIT and not supp_kaputt_sent:
            source_parts.append(
                source_payload(
                    SOURCE_WENEED_NAME,
                    "quelle_kaputt",
                    fetch_errors=supp_errors,
                    error=weneed_err,
                )
            )
            webhook_needed = True
        elif supp_kaputt_sent:
            print("Ergaenzung weiter stoerend, quelle_kaputt schon gemeldet")
        else:
            print("Ergaenzung noch unter der Grenze von %s Fehlern, kein POST" % ERROR_LIMIT)
        # Alte GB/CH/NO-Zeilen behalten, damit der Welt-Hash nicht falsch anschlaegt.
        prev_rows = [r for r in (prev_world.get("countries") or []) if isinstance(r, dict) and r.get("iso") in WENEED_ISOS]
        weneed_rows = prev_rows
    else:
        print(
            "Ergaenzung %s ok, %s Laender (GB/CH/NO), Stand %s"
            % (SOURCE_WENEED_NAME, len(weneed_rows or []), weneed_as_of or "?")
        )
        if supp_errors or supp_kaputt_sent:
            print("Ergaenzung: Fehlerzaehler nach Erholung zurueckgesetzt")
            write_needed = True
        supp_state["fetch_errors"] = 0
        supp_state["quelle_kaputt_sent"] = False
        supp_state["source"] = SOURCE_WENEED_NAME
        supp_state["as_of"] = weneed_as_of
        weneed_rows = weneed_rows or []

    world_is_baseline = not prev_world.get("hash")
    if strics_err:
        world_errors += 1
        print("Weltquelle %s fehlgeschlagen (%s), Zaehler jetzt %s" % (SOURCE_WORLD_NAME, strics_err, world_errors))
        world_state["fetch_errors"] = world_errors
        world_state["last_attempt"] = now_iso()
        world_state["supplement"] = supp_state
        state["world"] = world_state
        write_needed = True
        if world_errors >= ERROR_LIMIT and not world_kaputt_sent:
            source_parts.append(
                source_payload(
                    SOURCE_WORLD_NAME,
                    "quelle_kaputt",
                    fetch_errors=world_errors,
                    error=strics_err,
                )
            )
            webhook_needed = True
        elif world_kaputt_sent:
            print("Weltquelle weiter stoerend, quelle_kaputt schon gemeldet, kein neuer POST")
        else:
            print("Weltquelle noch unter der Grenze von %s Fehlern, kein POST" % ERROR_LIMIT)
    else:
        world_rows = merge_world_rows(strics_rows or [], weneed_rows or [])
        digest_w = hash_rows(world_rows)
        print(
            "Welt-Hash %s, %s Nicht-EU-Laender, lastVerified %s"
            % (digest_w, len(world_rows), last_verified or "?")
        )
        signal_b_w = signal_b_rows(world_rows, ours)
        old_hash_w = None if world_is_baseline else prev_world.get("hash")
        signal_a_w = (not world_is_baseline) and old_hash_w != digest_w
        changed_w = [] if world_is_baseline else changed_countries(prev_world.get("countries") or [], world_rows)
        world_recover = bool(prev_world.get("fetch_errors") or prev_world.get("quelle_kaputt_sent"))
        world_section = {
            "hash": digest_w,
            "fetched_at": now_iso(),
            "last_verified": last_verified,
            "fetch_errors": 0,
            "quelle_kaputt_sent": False,
            "countries": world_rows,
            "supplement": supp_state,
        }
        if world_is_baseline:
            print("Welt erster Lauf: Baseline, kein Signal A")
            if signal_b_w:
                print(
                    "Welt Signal B beim Baseline: %s Land/Laender fehlen in tad-fsd.json: %s"
                    % (len(signal_b_w), ", ".join(r["iso"] for r in signal_b_w))
                )
                source_parts.append(
                    source_payload(
                        SOURCE_WORLD_NAME,
                        "B",
                        hash_old=None,
                        hash_new=digest_w,
                        changed_countries=[],
                        signal_b_countries=signal_b_w,
                        baseline=True,
                    )
                )
                webhook_needed = True
                state["_world_pending"] = world_section
            else:
                print("Welt Baseline: kein Land fehlt in tad-fsd.json, kein POST")
                state["world"] = world_section
                write_needed = True
        elif signal_a_w or signal_b_w:
            labels = []
            if signal_a_w:
                labels.append("A")
            if signal_b_w:
                labels.append("B")
            print(
                "Welt-Signal %s, %s geaenderte Laender, %s in Signal B"
                % ("+".join(labels), len(changed_w), len(signal_b_w))
            )
            source_parts.append(
                source_payload(
                    SOURCE_WORLD_NAME,
                    "+".join(labels),
                    hash_old=old_hash_w,
                    hash_new=digest_w,
                    changed_countries=changed_w,
                    signal_b_countries=signal_b_w,
                )
            )
            webhook_needed = True
            state["_world_pending"] = world_section
        else:
            print("Welt: keine Aenderung (A/B)")
            if world_recover:
                print("Welt: Fehlerzaehler nach Erholung zurueckgesetzt")
                state["world"] = world_section
                write_needed = True
            else:
                # Supplement-Aenderungen (Fehlerzaehler/Erholung) schon in supp_state.
                world_state["fetch_errors"] = 0
                world_state["quelle_kaputt_sent"] = False
                world_state["supplement"] = supp_state
                state["world"] = world_state

    # Heartbeat erst nach den Quellen, damit ein reiner Heartbeat den State anfasst.
    state, heartbeat = apply_heartbeat(state, last_heartbeat)
    if heartbeat:
        print("Stiller Heartbeat (14 Tage)")
        write_needed = True
        # Beim Heartbeat die frischen Abschnitte mitnehmen, auch ohne A/B.
        if eu_ok and "_eu_pending" not in state and not eu_is_baseline:
            # fetched_at darf sich hier aendern, das ist der Heartbeat-Zweck.
            digest, rows, eu, next_text = normalize_eu(eu_data)
            state["hash"] = digest
            state["source_last_updated"] = eu_data.get("lastUpdated")
            state["fetched_at"] = now_iso()
            state["fetch_errors"] = 0
            state["quelle_kaputt_sent"] = False
            state["eu_approved"] = eu
            state["next_milestone"] = next_text
            state["countries"] = rows
        if not strics_err and "_world_pending" not in state and not world_is_baseline:
            world_rows = merge_world_rows(strics_rows or [], weneed_rows or [])
            state["world"] = {
                "hash": hash_rows(world_rows),
                "fetched_at": now_iso(),
                "last_verified": last_verified,
                "fetch_errors": 0,
                "quelle_kaputt_sent": False,
                "countries": world_rows,
                "supplement": supp_state,
            }

    webhook_status = None
    if webhook_needed and source_parts:
        payload = {
            "signal": bundle_signal(source_parts),
            "time": now_iso(),
            "sources": source_parts,
        }
        print("Webhook buendelt %s Signal(e): %s" % (len(source_parts), payload["signal"]))
        webhook_status = post_webhook(payload)
        if webhook_status == 200:
            if "_eu_pending" in state:
                for k, v in state.pop("_eu_pending").items():
                    state[k] = v
            if "_world_pending" in state:
                state["world"] = state.pop("_world_pending")
            # quelle_kaputt als zugestellt markieren
            names = {p.get("name"): p.get("signal") for p in source_parts}
            if names.get(SOURCE_EU_NAME) == "quelle_kaputt":
                state["quelle_kaputt_sent"] = True
                print("Signal quelle_kaputt (%s) gesendet" % SOURCE_EU_NAME)
            if names.get(SOURCE_WORLD_NAME) == "quelle_kaputt":
                world_now = state.get("world") if isinstance(state.get("world"), dict) else {}
                world_now["quelle_kaputt_sent"] = True
                state["world"] = world_now
                print("Signal quelle_kaputt (%s) gesendet" % SOURCE_WORLD_NAME)
            if names.get(SOURCE_WENEED_NAME) == "quelle_kaputt":
                world_now = state.get("world") if isinstance(state.get("world"), dict) else {}
                supp = world_now.get("supplement") if isinstance(world_now.get("supplement"), dict) else {}
                supp["quelle_kaputt_sent"] = True
                world_now["supplement"] = supp
                state["world"] = world_now
                print("Signal quelle_kaputt (%s) gesendet" % SOURCE_WENEED_NAME)
            write_needed = True
        else:
            print("State bleibt fuer Signale unveraendert, weil der Webhook nicht zugestellt wurde")
            state.pop("_eu_pending", None)
            state.pop("_world_pending", None)
            # Fehlerzaehler sind schon geschrieben, kaputt-Flag nicht gesetzt.
    else:
        state.pop("_eu_pending", None)
        state.pop("_world_pending", None)

    if write_needed:
        write_json(state_path, state)
    else:
        print("State unveraendert, kein Schreiben")

    need_post_ok = webhook_needed
    if args.test_signal:
        webhook_status = post_webhook({"signal": "test"})
        need_post_ok = True
        if webhook_status == 200:
            print("Testsignal gesendet")
        else:
            print("Testsignal nicht zugestellt")

    if need_post_ok and webhook_status != 200:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
