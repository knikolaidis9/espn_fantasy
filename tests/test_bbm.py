import pytest
import requests

import bbm

COLUMNS = ["Round", "Rank", "Value", "Name", "Team", "Pos", "Inj", "g", "m/g", "p/g", "3/g", "r/g", "a/g",
           "s/g", "b/g", "fg%", "fga/g", "ft%", "fta/g", "to/g", "USG",
           "pV", "3V", "rV", "aV", "sV", "bV", "fg%V", "ft%V", "toV"]
HEADER = "<tr>" + "".join(f"<th>{c}</th>" for c in COLUMNS) + "</tr>"


def row(rank, value, name, values, inj="&#160;"):
    stats = ["20", "30.8", "30.9", "2.1", "12.6", "3.1", "1.5", "3.9", ".536", "21.6", ".765", "7.5", "2.2", "36.9"]
    cells = ["1", str(rank), str(value), f"<a href='playerinfo.aspx?i=1'>{name}</a>", "SAS",
             "<span>C</span>", inj] + stats + [str(v) for v in values]
    return "<tr>" + "".join(f"<td class='tdr'>{c}</td>" for c in cells) + "</tr>"


# value columns in page order: pV 3V rV aV sV bV fg%V ft%V toV
PAGE = ("<table class='modern-stats-table'>" + HEADER
        + row(1, "1.40", "Victor Wembanyama", [2.43, 0.30, 2.84, -0.27, 0.80, 6.06, 1.58, -0.89, -0.22],
              inj="<span title='Off Injury Report'>Off Inj</span>")
        + HEADER
        + row(3, "0.78", "Luka Don&#269;i&#263;", [3.25, 2.68, 0.31, 1.93, 1.52, -0.16, -0.82, 1.68, -3.40])
        + "<tr><td>broken</td></tr>"
        + row("x", "0.10", "Bad Rank", [0] * 9)
        + "</table>")


def test_parse_rankings_reads_rows_and_skips_headers_and_bad_rows():
    out = bbm.parse_rankings(PAGE)
    assert set(out) == {"victor wembanyama", "luka doncic"}
    assert out["victor wembanyama"]["rank"] == 1 and out["victor wembanyama"]["value"] == 1.40
    assert out["victor wembanyama"]["inj"] == "Off Inj"
    assert out["luka doncic"]["inj"] == ""


def test_parse_rankings_orders_values_like_valuation_cats():
    # CATS order is FG% FT% 3PM REB AST STL BLK TO PTS
    assert bbm.parse_rankings(PAGE)["luka doncic"]["z"] == [-0.82, 1.68, 2.68, 0.31, 1.93, 1.52, -0.16, -3.40, 3.25]


def test_parse_rankings_handles_empty_page():
    assert bbm.parse_rankings("") == {} and bbm.parse_rankings(None) == {}


@pytest.mark.parametrize("a, b", [
    ("Luka Dončić", "Luka Doncic"),
    ("P.J. Washington", "PJ Washington"),
    ("Jimmy Butler III", "Jimmy Butler"),
    ("Michael Porter Jr.", "michael porter"),
    ("Karl-Anthony Towns", "Karl Anthony Towns"),
    ("De'Aaron Fox", "DeAaron Fox"),
])
def test_name_key_matches_spelling_variants(a, b):
    assert bbm.name_key(a) == bbm.name_key(b)


class FakeResponse:
    def __init__(self, text, error=None):
        self.text, self._error = text, error

    def raise_for_status(self):
        if self._error:
            raise self._error


class FakeSession:
    def __init__(self, response):
        self.response, self.requested = response, []

    def get(self, url, headers=None, timeout=None):
        self.requested.append((url, headers))
        return self.response


def test_fetch_rankings_parses_the_downloaded_page():
    session = FakeSession(FakeResponse(PAGE))
    assert "luka doncic" in bbm.fetch_rankings(session)
    assert session.requested[0][0] == bbm.URL


def test_fetch_rankings_rejects_a_page_without_table():
    with pytest.raises(ValueError):
        bbm.fetch_rankings(FakeSession(FakeResponse("<html>maintenance</html>")))


def test_fetch_rankings_rejects_an_oversized_page(monkeypatch):
    monkeypatch.setattr(bbm, "MAX_PAGE_CHARS", len(PAGE) - 1)
    with pytest.raises(ValueError, match="unexpectedly large"):
        bbm.fetch_rankings(FakeSession(FakeResponse(PAGE)))


def test_fetch_rankings_propagates_http_errors():
    with pytest.raises(requests.HTTPError):
        bbm.fetch_rankings(FakeSession(FakeResponse("", requests.HTTPError("503"))))
