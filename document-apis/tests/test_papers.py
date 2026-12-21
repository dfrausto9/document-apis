"""Free Paper Finder tests: both indexes are mocked with sample data in their real shapes."""
import logging

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import find_page, main, papers
from app.main import app

client = TestClient(app)


def work(doi="10.1126/science.1", title="Sleep and Memory", pdf="https://pmc.example.org/1.pdf", **kw):
    best = {"is_oa": True, "landing_page_url": "https://pmc.example.org/1", "pdf_url": pdf,
            "version": "acceptedVersion", "license": "cc-by", "source": {"display_name": "PubMed Central"}}
    return {"id": "https://openalex.org/W1", "doi": f"https://doi.org/{doi}", "display_name": title,
            "publication_year": 2001, "type": "article", "cited_by_count": 7, "is_retracted": False,
            "authorships": [{"author": {"display_name": "Ada Sample"}}],
            "primary_location": {"source": {"display_name": "Science", "is_suspected_hijacked": False}},
            "best_oa_location": best, **kw}


def epmc(doi="10.1126/science.1", title="Sleep and memory.", pmcid="PMC123"):
    return {"pmcid": pmcid, "doi": doi, "title": title, "authorString": "Sample A, Other B.", "pubYear": "2001",
            "journalInfo": {"journal": {"title": "Science"}}, "hasPDF": "Y", "license": "cc by", "citedByCount": 5}


def mock(works=(), results=()):
    oa = respx.get(url__startswith=papers.OPENALEX).mock(return_value=httpx.Response(200, json={"results": list(works)}))
    ep = respx.get(url__startswith=papers.EUROPEPMC).mock(
        return_value=httpx.Response(200, json={"resultList": {"result": list(results)}}))
    return oa, ep


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    papers.search_cache.clear(); papers.doi_cache.clear(); find_page.reset()
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)


@respx.mock
def test_same_paper_from_both_indexes_is_one_result():
    mock([work()], [epmc(), epmc(doi="10.1/other", title="Another one", pmcid="PMC9")])
    body = client.get("/papers/search?q=sleep").json()
    assert [p["doi"] for p in body["results"]] == ["10.1126/science.1", None]  # "10.1/other" isn't a valid DOI
    first = body["results"][0]
    assert first["found_in"] == ["OpenAlex", "Europe PMC"]
    assert first["free"] and first["pdf_url"] == "https://pmc.example.org/1.pdf"
    assert first["free_copy"] == {"where": "PubMed Central", "version": "Accepted manuscript", "license": "cc-by"}


@respx.mock
def test_retracted_hijacked_and_shadow_library_copies_are_left_out():
    hijacked = work(doi="10.1234/b", title="B")
    hijacked["primary_location"]["source"]["is_suspected_hijacked"] = True
    shadow = work(doi="10.1234/c", title="C", pdf="https://sci-hub.se/x.pdf")
    shadow["best_oa_location"]["landing_page_url"] = "https://libgen.is/x"
    mock([work(doi="10.1234/a", title="A", is_retracted=True), hijacked, shadow, work(doi="10.1234/d", title="D")])
    assert [p["title"] for p in client.get("/papers/search?q=x").json()["results"]] == ["D"]


@pytest.mark.parametrize("url,ok", [
    ("https://arxiv.org/pdf/1", True), ("javascript:alert(1)", False), ("https://sci-hub.se/1", False),
    ("https://annas-archive.org/x", False), ("https://www.libgen.is/x", False), ("https://z-library.sk", False),
    ("https://z-lib.io", False), ("https://libgenetics.org/x", True), ("", False), (None, False), ("https://[bad", False)])
def test_safe_link(url, ok):
    assert bool(papers.safe_link(url)) is ok


@respx.mock
def test_filters_and_key_are_sent_and_search_operators_are_not(monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", "k1")
    oa, ep = mock()
    client.get("/papers/search", params={"q": "sleep) OR OPEN_ACCESS:n", "author": "Ada, is_oa:false", "year_from": 2000})
    sent = oa.calls.last.request.url.params
    assert sent["api_key"] == "k1" and sent["search"].startswith("sleep")
    assert sent["filter"].split(",") == ["is_oa:true", "is_retracted:false",
                                         "raw_author_name.search:Ada  is_oa false", "from_publication_date:2000-01-01"]
    query = ep.calls.last.request.url.params["query"]
    assert query.startswith("(sleep or open access n) AND AUTH:") and query.endswith("PUB_YEAR:[2000 TO 3000]")


@respx.mock
def test_one_index_down_still_answers_and_never_logs_the_key(monkeypatch, caplog):
    monkeypatch.setenv("OPENALEX_API_KEY", "super-secret")
    respx.get(url__startswith=papers.OPENALEX).mock(return_value=httpx.Response(429))
    respx.get(url__startswith=papers.EUROPEPMC).mock(
        return_value=httpx.Response(200, json={"resultList": {"result": [epmc()]}}))
    with caplog.at_level(logging.INFO):
        body = client.get("/papers/search?q=sleep").json()
    assert body["count"] == 1 and body["sources"]["OpenAlex"] == "unavailable"
    assert "super-secret" not in caplog.text
    respx.get(url__startswith=papers.EUROPEPMC).mock(return_value=httpx.Response(500))
    assert client.get("/papers/search?q=sleep").status_code == 503  # the partial answer wasn't cached


@respx.mock
def test_doi_lookup_free_not_free_missing_and_retracted():
    route = respx.get(url__startswith=papers.OPENALEX + "/doi:")
    route.mock(return_value=httpx.Response(200, json=work()))
    assert client.get("/papers/doi/https://doi.org/10.1126/Science.1").json()["free"] is True
    assert client.get("/papers/search?q=doi:10.1126/science.1").json()["count"] == 1
    assert route.call_count == 1  # cached
    route.mock(return_value=httpx.Response(200, json=work(best_oa_location=None)))
    closed = client.get("/papers/doi/10.1234/closed").json()
    assert closed["free"] is False and closed["read_url"] is None and "library" in closed["no_free_copy"]
    route.mock(return_value=httpx.Response(404))
    assert client.get("/papers/doi/10.1234/none").status_code == 404
    route.mock(return_value=httpx.Response(200, json=work(is_retracted=True)))
    assert client.get("/papers/doi/10.1234/bad").status_code == 410
    assert client.get("/papers/doi/nonsense").status_code == 400


def test_bad_searches_are_explained():
    assert client.get("/papers/search").status_code == 400
    assert client.get("/papers/search?q=x&year_from=2020&year_to=2010").status_code == 400


@respx.mock
def test_find_page_is_public_but_limited(monkeypatch):
    monkeypatch.setattr(main, "PROXY_SECRET", "s")
    mock([work()])
    assert client.get("/papers/search?q=sleep").status_code == 403
    assert "Find free, legal books and papers" in client.get("/find").text
    assert client.get("/find/search?q=sleep").json()["count"] == 1
    monkeypatch.setattr(find_page, "PER_MINUTE", 2)
    codes = [client.get("/find/search?q=sleep", headers={"X-Forwarded-For": "9.9.9.9"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    monkeypatch.setattr(find_page, "PAPERS_PER_DAY", find_page._day["papers"])
    r = client.get("/find/search?q=sleep", headers={"X-Forwarded-For": "8.8.8.8"})
    assert r.status_code == 429 and "tomorrow" in r.json()["detail"]


@pytest.mark.parametrize("raw,clean", [
    ("Rise in CO<sub>2</sub> levels", "Rise in CO2 levels"),
    ("Rise in CO&lt;sub&gt;2&lt;/sub&gt;", "Rise in CO2"),
    ("The moss <i>Tomentypnum nitens</i>", "The moss Tomentypnum nitens"),
    ("Salt &amp;amp; pepper", "Salt & pepper"), (None, "")])
def test_titles_lose_formatting_code(raw, clean):
    assert papers.plain_title(raw) == clean
