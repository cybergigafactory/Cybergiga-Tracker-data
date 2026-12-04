#!/usr/bin/env python3
"""Taeglicher TAD-Abgleich (KI-frei, nur Standardbibliothek).

Holt https://tad-tracker.eu/data/countries.json, normalisiert, bildet einen Hash
und vergleicht mit data/tad-watch-state.json sowie tad-fsd.json.

Signal A: Hash hat sich geaendert.
Signal B: Ein Land ist dort approved, in tad-fsd.json aber nicht.
Nur bei A oder B (oder --test-signal) geht ein POST an den Webhook.
Erster Lauf ohne State: nur Baseline schreiben, kein POST.
Abruffehler: Zaehler im State, nach 3 in Folge einmal signal quelle_kaputt,
danach erst wieder nach Erholung. Exit 0 bei Abruffehlern, damit der
ci-failed-Trigger nicht unnoetig weckt.
Alle 14 Tage ein stiller Heartbeat (State aendert sich, Workflow committet).

Env: TAD_WEBHOOK_URL, TAD_WEBHOOK_KEY (Repository-Secrets).
Nie URL oder Schluessel ausgeben.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = "https://tad-tracker.eu/data/countries.json"
UA = "CybergigaTadWatch/1.0 (+https://github.com/cybergigafactory/Cybergiga-Tracker-data)"
FETCH_TRIES = 3
FETCH_TIMEOUT = 30
WEBHOOK_TRIES = 3
HEARTBEAT_DAYS = 14
ERROR_LIMIT = 3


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


def fetch_countries(url: str) -> tuple[dict | None, str]:
    """Gibt (daten, fehlertext) zurueck. Fehlertext leer bei Erfolg."""
    err = "unbekannter Abruffehler"
    for attempt in range(1, FETCH_TRIES + 1):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                if resp.status != 200:
                    err = "HTTP %s" % resp.status
                else:
                    raw = resp.read()
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, dict) or not isinstance(data.get("countries"), list):
                        return None, "JSON ohne Laenderliste"
                    return data, ""
        except urllib.error.HTTPError as exc:
            err = "HTTP %s" % exc.code
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            err = type(exc).__name__
        except Exception as exc:
            err = type(exc).__name__
        if attempt < FETCH_TRIES:
            print("Abruf Versuch %s/%s fehlgeschlagen (%s), neuer Versuch" % (attempt, FETCH_TRIES, err))
            time.sleep(5 * attempt)
    return None, err


def normalize(data: dict) -> tuple[str, list[dict], object, str | None]:
    """Hash, kompakte Laenderzeilen, euApproved, nextMilestone.text."""
    rows_meta = []
    rows_for_hash = []
    for c in data.get("countries") or []:
        iso = (c.get("iso") or "").strip().upper()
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


def approved_in_fsd(tad_fsd: dict) -> set[str]:
    out = set()
    for c in tad_fsd.get("countries") or []:
        iso = (c.get("iso2") or c.get("iso") or "").strip().upper()
        if iso and (c.get("status") or "").lower() == "approved":
            out.add(iso)
    return out


def changed_countries(old_rows: list[dict], new_rows: list[dict]) -> list[dict]:
    old_map = {r["iso"]: r for r in old_rows}
    new_map = {r["iso"]: r for r in new_rows}
    out = []
    for iso in sorted(set(old_map) | set(new_map)):
        o, n = old_map.get(iso), new_map.get(iso)
        okey = (None if not o else (o.get("status"), o.get("date"), o.get("source_url")))
        nkey = (None if not n else (n.get("status"), n.get("date"), n.get("source_url")))
        if okey == nkey:
            continue
        out.append(
            {
                "iso": iso,
                "name": (n or o or {}).get("name") or "",
                "old_status": None if not o else o.get("status"),
                "new_status": None if not n else n.get("status"),
                "old_date": None if not o else o.get("date"),
                "new_date": None if not n else n.get("date"),
            }
        )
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-signal", action="store_true", help="POST {\"signal\":\"test\"}")
    ap.add_argument("--state", default="data/tad-watch-state.json")
    ap.add_argument("--tad-fsd", default="tad-fsd.json")
    ap.add_argument("--source", default=SOURCE)
    args = ap.parse_args(argv)

    state_path = Path(args.state)
    fsd_path = Path(args.tad_fsd)
    previous = load_json(state_path) if state_path.is_file() else None
    if previous is not None and not isinstance(previous, dict):
        print("PROBLEM: State-Datei hat kein Objekt, breche ab")
        return 1

    data, fetch_err = fetch_countries(args.source)
    fetch_errors = int((previous or {}).get("fetch_errors") or 0)
    kaputt_sent = bool((previous or {}).get("quelle_kaputt_sent"))
    last_heartbeat = (previous or {}).get("last_heartbeat")
    need_post_ok = False
    webhook_status = None

    if fetch_err:
        fetch_errors += 1
        print("Abruf fehlgeschlagen (%s), Zaehler jetzt %s" % (fetch_err, fetch_errors))
        state = dict(previous or {})
        state["fetch_errors"] = fetch_errors
        state["last_attempt"] = now_iso()
        if fetch_errors >= ERROR_LIMIT and not kaputt_sent:
            webhook_status = post_webhook(
                {"signal": "quelle_kaputt", "fetch_errors": fetch_errors, "time": now_iso()}
            )
            if webhook_status == 200:
                state["quelle_kaputt_sent"] = True
                print("Signal quelle_kaputt gesendet")
            else:
                print("Signal quelle_kaputt nicht zugestellt, wird erneut versucht")
        elif kaputt_sent:
            print("Quelle weiter stoerend, quelle_kaputt schon gemeldet, kein neuer POST")
        else:
            print("Noch unter der Grenze von %s Fehlern, kein POST" % ERROR_LIMIT)
        hb = parse_iso(last_heartbeat)
        if hb is None or now_utc() - hb >= timedelta(days=HEARTBEAT_DAYS):
            state["last_heartbeat"] = now_iso()
        write_json(state_path, state)
        # Exit 0: Abruffehler sollen den Lauf nicht rot faerben.
        return 0

    digest, rows, eu, next_text = normalize(data)
    source_updated = data.get("lastUpdated")
    print("Hash %s, %s Laender, Quelle stand %s" % (digest, len(rows), source_updated or "?"))

    tad_fsd = {"countries": []}
    if fsd_path.is_file():
        tad_fsd = load_json(fsd_path)
    else:
        print("Hinweis: tad-fsd.json fehlt, Signal B nutzt eine leere Liste")
    ours = approved_in_fsd(tad_fsd if isinstance(tad_fsd, dict) else {"countries": []})
    signal_b = []
    for r in rows:
        if (r.get("status") or "").lower() == "approved" and r["iso"] not in ours:
            signal_b.append(
                {"iso": r["iso"], "name": r.get("name") or "", "date": r.get("date"), "status": r.get("status")}
            )

    is_baseline = previous is None or not previous.get("hash")
    old_hash = None if is_baseline else previous.get("hash")
    signal_a = (not is_baseline) and old_hash != digest
    changed = [] if is_baseline else changed_countries(previous.get("countries") or [], rows)

    state = {
        "hash": digest,
        "source_last_updated": source_updated,
        "fetched_at": now_iso(),
        "last_heartbeat": last_heartbeat or now_iso(),
        "fetch_errors": 0,
        "quelle_kaputt_sent": False,
        "eu_approved": eu,
        "next_milestone": next_text,
        "countries": rows,
    }
    hb = parse_iso(state["last_heartbeat"])
    if hb is None or now_utc() - hb >= timedelta(days=HEARTBEAT_DAYS):
        state["last_heartbeat"] = now_iso()

    if is_baseline:
        print("Erster Lauf: Baseline geschrieben, kein POST")
        write_json(state_path, state)
    elif signal_a or signal_b:
        labels = []
        if signal_a:
            labels.append("A")
        if signal_b:
            labels.append("B")
        signal = "+".join(labels)
        payload = {
            "signal": signal,
            "source": SOURCE,
            "time": now_iso(),
            "hash_old": old_hash,
            "hash_new": digest,
            "changed_countries": changed,
            "signal_b_countries": signal_b,
        }
        if previous:
            payload["eu_approved_old"] = previous.get("eu_approved")
            payload["eu_approved_new"] = eu
        print("Signal %s, %s geaenderte Laender, %s in Signal B" % (signal, len(changed), len(signal_b)))
        webhook_status = post_webhook(payload)
        need_post_ok = True
        if webhook_status == 200:
            write_json(state_path, state)
        else:
            print("State bleibt unveraendert, weil der Webhook nicht zugestellt wurde")
    else:
        print("Keine Aenderung (A/B), kein POST")
        # State nur schreiben bei Erholung (Fehlerzaehler) oder Heartbeat, sonst kein Commit.
        recover = bool((previous or {}).get("fetch_errors") or (previous or {}).get("quelle_kaputt_sent"))
        heartbeat = bool(hb is None or now_utc() - hb >= timedelta(days=HEARTBEAT_DAYS))
        if recover or heartbeat:
            if heartbeat:
                print("Stiller Heartbeat (14 Tage)")
            write_json(state_path, state)
        else:
            print("State unveraendert, kein Schreiben")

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
