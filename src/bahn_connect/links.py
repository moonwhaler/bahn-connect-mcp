"""Prefilled bahn.de connection search."""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import quote, urlencode

SEARCH_URL = "https://www.bahn.de/buchung/fahrplan/suche"


def _station(name: str) -> str:
    """"S+U Berlin Hauptbahnhof" is "Berlin Hauptbahnhof" on bahn.de."""
    return re.sub(r"^(S\+U|S|U) ", "", name)


def search_link(origin: str, destination: str, when: datetime) -> str:
    """One adult, 2nd class, no BahnCard; everything can be changed on the page."""
    fields = {
        "sts": "true",
        "so": _station(origin),
        "zo": _station(destination),
        "kl": "2",
        "r": "13:16:KLASSENLOS:1",
        "hd": when.strftime("%Y-%m-%dT%H:%M:%S"),
        "hza": "D",
        "ar": "false",
        "s": "true",
        "d": "false",
    }
    return f"{SEARCH_URL}#{urlencode(fields, quote_via=quote)}"
