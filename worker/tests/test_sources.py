"""Gli adapter contro risposte finte, con il client HTTP vero.

Le forme dei dati sono ridotte ma fedeli alle risposte pubbliche lette il 14
dicembre 2026 (Prima su Lever, OpenAI su Ashby, Moneyfarm su Workable, Datadog e
Databricks su Greenhouse). I guasti simulati sono tutti 4xx: un 5xx farebbe
partire i ritentativi, cioe' decine di secondi di attesa per test.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from jobboard.config import Settings
from jobboard.sources.adzuna import AdzunaAdapter
from jobboard.sources.ats import AshbyAdapter, GreenhouseAdapter, LeverAdapter, WorkableAdapter
from jobboard.sources.base import HttpClient, RawJob, SearchQuery, SourceError, title_matches

Risposta = Callable[[httpx.Request], httpx.Response]

SETTINGS = Settings(
    _env_file=None,  # type: ignore[call-arg]
    adzuna_app_id="finto",
    adzuna_app_key="finto",
    jooble_api_key="finto",
)
QUERY = SearchQuery(keywords=("software developer",))


@contextmanager
def client(risponde: Risposta) -> Iterator[HttpClient]:
    http = HttpClient(rate_limit_per_min=1_000_000)
    with httpx.Client(transport=httpx.MockTransport(risponde)) as finto:
        http._client = finto
        yield http


def con_board(adapter_cls: Any, *tokens: str) -> Any:
    """Un adapter ATS con le board seguite date, come gliele passa la raccolta."""
    adapter = adapter_cls(SETTINGS)
    adapter.boards = dict.fromkeys(tokens)
    return adapter


def raccogli(adapter: Any, risponde: Risposta, query: SearchQuery = QUERY) -> list[RawJob]:
    with client(risponde) as http:
        return list(adapter.fetch(query, http))


def test_get_text_ritenta_un_503_come_le_chiamate_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    risposte = iter([httpx.Response(503, text="giu"), httpx.Response(200, text="<rss/>")])

    with client(lambda _: next(risposte)) as http:
        assert http.get_text("https://x/feed.xml") == "<rss/>"
        assert http.calls == 2


# --- board ATS: guasti --------------------------------------------------------


def _lever(**extra: Any) -> dict[str, Any]:
    return {"id": "1", "text": "Software Engineer", "hostedUrl": "https://x/1", **extra}


def test_una_board_rotta_non_ferma_le_successive() -> None:
    """Un oggetto al posto di una stringa alza ``AttributeError``, non ``SourceError``.

    Prima quell'errore saliva fino alla run e le board dopo non venivano lette.
    """

    def risponde(request: httpx.Request) -> httpx.Response:
        if "rotta" in request.url.path:
            return httpx.Response(200, json=[_lever(categories="Milano")])
        if "sparita" in request.url.path:
            return httpx.Response(404, text="Document not found")
        return httpx.Response(200, json=[_lever()])

    adapter = con_board(LeverAdapter, "rotta", "sparita", "buona")
    annunci = raccogli(adapter, risponde)

    assert [a.ats_board_token for a in annunci] == ["buona"]
    assert len(adapter.warnings) == 2
    assert adapter.warnings[0].startswith("lever/rotta: AttributeError")
    assert adapter.warnings[1].startswith("lever/sparita: ")


def test_se_cadono_tutte_le_board_la_fonte_fallisce() -> None:
    adapter = con_board(LeverAdapter, "a", "b")
    with pytest.raises(SourceError, match="lever/a"):
        raccogli(adapter, lambda _: httpx.Response(404))
    assert len(adapter.warnings) == 2


def test_una_board_vuota_non_e_un_guasto() -> None:
    adapter = con_board(LeverAdapter, "a")
    assert raccogli(adapter, lambda _: httpx.Response(200, json=[])) == []
    assert adapter.warnings == []


def test_lever_prova_il_server_europeo_dopo_un_404() -> None:
    """Prima (assicurazioni, Milano) esiste solo su ``api.eu.lever.co``."""

    def risponde(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.eu.lever.co":
            return httpx.Response(200, json=[_lever()])
        return httpx.Response(404)

    adapter = con_board(LeverAdapter, "prima")
    assert len(raccogli(adapter, risponde)) == 1
    assert adapter.warnings == []


def test_lever_non_va_in_europa_per_un_errore_diverso_dal_404() -> None:
    host: list[str] = []

    def risponde(request: httpx.Request) -> httpx.Response:
        host.append(request.url.host)
        return httpx.Response(403)

    with pytest.raises(SourceError):
        raccogli(con_board(LeverAdapter, "prima"), risponde)
    assert host == ["api.lever.co"]


# --- board ATS: sedi multiple -------------------------------------------------


def _unico(adapter_cls: Any, payload: Any) -> RawJob:
    adapter = con_board(adapter_cls, "acme")
    [annuncio] = raccogli(adapter, lambda _: httpx.Response(200, json=payload))
    return annuncio


def test_lever_tiene_tutte_le_sedi_con_la_principale_per_prima() -> None:
    categorie = {"location": "Madrid", "allLocations": ["Milan", "Madrid"]}
    annuncio = _unico(LeverAdapter, [_lever(country="ES", categories=categorie)])
    assert annuncio.location == "Madrid; Milan"
    # Il paese riguarda solo la prima sede: dichiararlo metterebbe Milano in Spagna.
    assert annuncio.country is None


def test_lever_con_una_sede_sola_conserva_il_paese() -> None:
    categorie = {"location": "Milan", "allLocations": ["Milan"]}
    annuncio = _unico(LeverAdapter, [_lever(country="IT", categories=categorie)])
    assert (annuncio.location, annuncio.country) == ("Milan", "IT")


def test_ashby_tiene_le_sedi_secondarie() -> None:
    entry = {
        "id": "1",
        "title": "Software Engineer",
        "jobUrl": "https://x/1",
        "location": "London, UK",
        "secondaryLocations": [{"location": "Milan, Italy"}, {"location": "London, UK"}],
    }
    assert _unico(AshbyAdapter, {"jobs": [entry]}).location == "London, UK; Milan, Italy"


def test_ashby_un_ibrido_non_e_remoto() -> None:
    """Satispay marca ``isRemote`` anche gli annunci ibridi: passavano il filtro città."""
    entry = {"id": "1", "title": "Software Engineer", "jobUrl": "https://x/1", "isRemote": True}
    assert _unico(AshbyAdapter, {"jobs": [entry]}).is_remote is True
    ibrido = {**entry, "workplaceType": "Hybrid"}
    assert _unico(AshbyAdapter, {"jobs": [ibrido]}).is_remote is False


def _workable(*sedi: tuple[str, str, str]) -> dict[str, Any]:
    citta, paese, _ = sedi[0]
    return {
        "name": "Acme",
        "jobs": [
            {
                "shortcode": "1",
                "title": "Software Engineer",
                "url": "https://x/1",
                "city": citta,
                "country": paese,
                "locations": [{"city": c, "country": p, "countryCode": k} for c, p, k in sedi],
            }
        ],
    }


def test_workable_tiene_tutte_le_sedi() -> None:
    estero = _unico(
        WorkableAdapter,
        _workable(("London", "United Kingdom", "GB"), ("Milan", "Italy", "IT")),
    )
    assert estero.location == "London, United Kingdom; Milan, Italy"
    assert estero.country is None

    italia = _unico(
        WorkableAdapter, _workable(("Cagliari", "Italy", "IT"), ("Milan", "Italy", "IT"))
    )
    assert italia.location == "Cagliari, Italy; Milan, Italy"
    assert italia.country == "IT"


def test_greenhouse_ignora_gli_uffici_e_non_taglia_una_sede_a_meta() -> None:
    """``offices`` e' un'etichetta interna: Databricks ha "Milan, Italy" sotto Francia."""
    entry = {
        "id": 1,
        "title": "Software Engineer",
        "absolute_url": "https://x/1",
        "location": {"name": "Milan, Italy"},
        "offices": [{"name": "Remote - France", "location": "Remote - France"}],
    }
    assert _unico(GreenhouseAdapter, {"jobs": [entry]}).location == "Milan, Italy"

    tante = [f"Citta numero {n}, Paese" for n in range(40)]
    lunga = {**entry, "location": {"name": "; ".join(tante)}}
    luogo = _unico(GreenhouseAdapter, {"jobs": [lunga]}).location
    assert luogo is not None and 350 < len(luogo) <= 400
    assert set(luogo.split("; ")) <= set(tante)


# --- filtro sui titoli --------------------------------------------------------

#: Le parole che la ricerca di Filippo usa davvero.
PAROLE = (
    "software developer",
    "fullstack developer",
    "backend developer",
    "sviluppatore software",
    "sviluppatore full stack",
    "sviluppatore backend",
)


@pytest.mark.parametrize(
    "titolo",
    [
        "Programmatore",
        "Analista Programmatore",
        "Sviluppatrice Java",
        "Frontend Engineer",
        "Back-End Engineer",
        "Java Engineer",
        "Python Engineer",
        "Data Engineer",
        "DevOps Engineer",
        "Ingegnere informatico",
        "Stage IT",
        "Tirocinio sviluppo web",
        "Neolaureati informatica",
        "C++ Engineer",
        "Full-Stack Engineer",
        "Web Developer",
        "Salesforce Developer",
        "Software Engineer, Sales Platform",
        "Ingegnere del software",
    ],
)
def test_i_titoli_da_sviluppatore_passano(titolo: str) -> None:
    assert title_matches(titolo, PAROLE)


@pytest.mark.parametrize(
    "titolo",
    [
        "Business Developer",
        "Software Sales Executive",
        "Full-time accountant",
        "Mechanical Engineer",
        "Civil Engineer",
        "Ingegnere meccanico",
        "Responsabile sviluppo commerciale",
        "Stage Marketing",
        "Make it happen: stage vendite",
    ],
)
def test_i_titoli_di_altri_mestieri_non_passano(titolo: str) -> None:
    # Con "software engineer" e "ingegnere dei dati" fra le ricerche, la parola
    # "engineer" da sola non deve bastare.
    assert not title_matches(titolo, (*PAROLE, "software engineer", "ingegnere dei dati"))


# --- Adzuna -------------------------------------------------------------------


def _adzuna(location: dict[str, Any] | None = None) -> httpx.Response:
    entry = {"id": "1", "title": "Software Engineer", "location": location or {}}
    return httpx.Response(200, json={"results": [entry]})


def test_adzuna_un_paese_guasto_non_ferma_gli_altri() -> None:
    """Un 503 sulla Germania aveva dimezzato la raccolta del 12 dicembre."""
    adapter = AdzunaAdapter(SETTINGS)
    query = SearchQuery(keywords=("a",), countries=("de", "it"))
    annunci = raccogli(
        adapter,
        lambda r: httpx.Response(400) if "/jobs/de/" in r.url.path else _adzuna(),
        query,
    )
    assert [a.country for a in annunci] == ["IT"]
    assert len(adapter.warnings) == 1 and adapter.warnings[0].startswith("adzuna/de")

    with pytest.raises(SourceError):
        raccogli(AdzunaAdapter(SETTINGS), lambda _: httpx.Response(400), query)


def test_adzuna_cerca_anche_in_citta_ma_solo_in_italia() -> None:
    chieste: list[tuple[str, str | None, str | None]] = []

    def risponde(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        chieste.append((request.url.path.split("/")[4], p.get("where"), p.get("distance")))
        return _adzuna()

    query = SearchQuery(keywords=("a",), countries=("it", "de"), cities=("Milano", "Monza"))
    raccogli(AdzunaAdapter(SETTINGS), risponde, query)
    assert chieste == [
        ("it", None, None),
        ("it", "Milano", "20"),
        ("it", "Monza", "20"),
        ("de", None, None),
    ]


@pytest.mark.parametrize(
    ("paese", "area", "atteso"),
    [
        (
            "it",
            ["Italia", "Lombardia", "Provincia di Milano", "Milano", "Lanza"],
            "Milano, Lombardia",
        ),
        ("it", ["Italia", "Lombardia", "Provincia di Milano"], "Lanza, Milano"),
        ("de", ["Deutschland", "Berlin", "Berlin", "Mitte"], "Lanza, Milano"),
    ],
)
def test_adzuna_prende_il_comune_e_non_il_quartiere(
    paese: str, area: list[str], atteso: str
) -> None:
    luogo = {"display_name": "Lanza, Milano", "area": area}
    query = SearchQuery(keywords=("a",), countries=(paese,))
    [annuncio] = raccogli(AdzunaAdapter(SETTINGS), lambda _: _adzuna(luogo), query)
    assert annuncio.location == atteso


# --- caratteri non validi -----------------------------------------------------


def test_un_carattere_non_valido_viene_tolto_e_non_ferma_la_fonte() -> None:
    """Un solo testo con un surrogato isolato e' costato a JSearch sette run.

    Pydantic rifiuta i surrogati, Postgres il NUL: in ``raw`` nessuno dei due
    veniva visto fino alla scrittura, che si portava via l'intera transazione.
    """
    sporco = "Svilup\x00pa\ud83dtore"
    job = RawJob(
        source="x",
        external_id="1",
        title=sporco,
        company="Acme \U0001f680",
        url="https://x/1",
        raw={"a" + sporco: [sporco, {"n": 1, "b": sporco}]},
    )
    assert job.title == "Sviluppatore"
    assert job.company == "Acme \U0001f680"  # un'emoji intera resta
    assert job.raw == {"aSviluppatore": ["Sviluppatore", {"n": 1, "b": "Sviluppatore"}]}
