"""Basketball Monster public player rankings (season to date, per-game category values).

The rankings page is public and robots.txt allows it. One GET per call; callers should cache.
"""
import html as html_lib
import re
import unicodedata

import requests

URL = "https://basketballmonster.com/playerrankings.aspx"
USER_AGENT = "Mozilla/5.0 (compatible; fantasy-bot/1.0)"
TIMEOUT_SECONDS = 25
MAX_PAGE_CHARS = 3_000_000
# Basketball Monster value columns, listed in valuation.CATS order (FG% FT% 3PM REB AST STL BLK TO PTS).
VALUE_COLUMNS = ("fg%V", "ft%V", "3V", "rV", "aV", "sV", "bV", "toV", "pV")
NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}

ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")


def name_key(name):
    """Normalise a player name so ESPN and Basketball Monster spellings match."""
    plain = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii").lower()
    words = re.sub(r"[^a-z0-9 ]", "", plain.replace("-", " ")).split()
    while words and words[-1] in NAME_SUFFIXES:
        words = words[:-1]
    return " ".join(words)


def _cells(row_html):
    return [html_lib.unescape(TAG_RE.sub("", c)).replace("\xa0", " ").strip() for c in CELL_RE.findall(row_html)]


def parse_rankings(page):
    """HTML of the rankings page -> {name_key: {"name", "rank", "value", "inj", "z"}}."""
    header, out = None, {}
    for row_html in ROW_RE.findall(page or ""):
        cells = _cells(row_html)
        if "Name" in cells and "Rank" in cells:
            header = cells
            continue
        if not header or len(cells) != len(header):
            continue
        rec = dict(zip(header, cells))
        try:
            entry = {
                "name": rec["Name"],
                "rank": int(rec["Rank"]),
                "value": float(rec["Value"]),
                "inj": rec.get("Inj", ""),
                "z": [float(rec[c]) for c in VALUE_COLUMNS],
            }
        except (KeyError, ValueError):
            continue
        out.setdefault(name_key(entry["name"]), entry)
    return out


def fetch_rankings(session=None):
    """Download and parse the rankings. Raises requests.RequestException on network errors
    and ValueError when the page no longer contains a rankings table."""
    r = (session or requests).get(URL, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS)
    r.raise_for_status()
    if len(r.text) > MAX_PAGE_CHARS:
        raise ValueError(f"Basketball Monster page is unexpectedly large ({len(r.text)} characters)")
    rankings = parse_rankings(r.text)
    if not rankings:
        raise ValueError("Basketball Monster page had no rankings table (layout changed?)")
    return rankings
