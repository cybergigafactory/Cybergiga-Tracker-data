#!/usr/bin/env python3
"""Tokenfreier Nischenfilter für Posts (Rappy 1.12.2026).

Ein Post bleibt, wenn Titel, Kurztext oder Volltext mindestens einen
Nischenbegriff enthalten (Elon Musk, Tesla, SpaceX, xAI, Starlink,
Neuralink, Boring, Robotaxi, FSD, Optimus und nahe Verwandte).
Allgemeine Politik ohne diesen Bezug fällt heraus.
Groß/Klein und Umlaute (ä/ae/a usw.) werden gleich behandelt.
"""
from __future__ import annotations

import re
import unicodedata

# Reihenfolge: längere Mehrwort-Muster zuerst. Nach fold() nur a-z0-9 und Leerzeichen.
PATTERNS = [
    r"boring company",
    r"giga berlin",
    r"giga texas",
    r"giga nevada",
    r"giga shanghai",
    r"sentry mode",
    r"hardware 3",
    r"hardware 4",
    r"model [s3xy]",
    r"tesla semi",
    r"tesla bot",
    r"space ?xai",
    r"space ?x",
    r"x\.ai",
    r"\belonmusk\b",
    r"\belon\b",
    r"\bmusk\b",
    r"\btesla\b",
    r"\bspacex\b",
    r"\bxai\b",
    r"\bgrok\b",
    r"\bstarlink\b",
    r"\bneuralink\b",
    r"\brobotaxi\b",
    r"\bfsd\b",
    r"\boptimus\b",
    r"\bcybercab\b",
    r"\bcybertruck\b",
    r"\bstarship\b",
    r"\bfalcon\b",
    r"\bmechazilla\b",
    r"\bgigafactory\b",
    r"\bsupercharger\b",
    r"\bdojo\b",
    r"\bterafab\b",
    r"\bwaymo\b",
    r"\bhw3\b",
    r"\bhw4\b",
    r"\bautopilot\b",
    r"\b4680\b",
    r"\braptor\b",
    r"\bunboxed\b",
    r"\bcyber ?gigafactory\b",
    r"\bcybergigafacto",
]


def fold(text: str) -> str:
    s = (text or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    # @mentions und unterstriche zu leerzeichen, damit tesla_semi und @tesla treffen
    s = re.sub(r"[@_./-]+", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def nischen_treffer(text: str) -> list[str]:
    hay = fold(text)
    hits = []
    for pat in PATTERNS:
        if re.search(pat, hay):
            hits.append(pat)
    return hits


def ist_nischen_post(title: str = "", teaser: str = "", body: str = "") -> tuple[bool, list[str]]:
    hits = nischen_treffer(" ".join([title or "", teaser or "", body or ""]))
    return (bool(hits), hits)
