"""Le board aziendali: riconoscere l'ATS da un URL, leggerle, tenerne la salute.

Nessun database: le righe ``Board`` sono oggetti ORM costruiti in memoria, e le
risposte HTTP vengono da un ``MockTransport`` come in ``test_sources.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from jobboard.config import Settings
from jobboard.handlers import verifica_board
from jobboard.models import Board, Source
from jobboard.models.enums import AtsType, BoardStatus, RunStatus
from jobboard.pipeline.ingest import SourceOutcome, collect, segna_esito_board
from jobboard.sources.ats import (
    AshbyAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    WorkableAdapter,
    riconosci_board,
)
from jobboard.sources.base import HttpClient, RawJob, SearchQuery, SourceError
from tests.test_sources import client, raccogli

#: Nessuna parola di ricerca: passa ogni titolo.
QUERY_TUTTO = SearchQuery(keywords=())


@pytest.mark.parametrize(
    ("url", "atteso"),
    [
        ("https://boards.greenhouse.io/datadog", (AtsType.GREENHOUSE, "datadog")),
        (
            "https://job-boards.greenhouse.io/databricks/jobs/123",
            (AtsType.GREENHOUSE, "databricks"),
        ),
        ("https://job-boards.eu.greenhouse.io/scalapay", (AtsType.GREENHOUSE, "scalapay")),
        (
            "https://boards.greenhouse.io/embed/job_board?for=stripe&b=x",
            (AtsType.GREENHOUSE, "stripe"),
        ),
        ("https://boards-api.greenhouse.io/v1/boards/acme/jobs", (AtsType.GREENHOUSE, "acme")),
        ("https://jobs.lever.co/prima", (AtsType.LEVER, "prima")),
        ("https://jobs.eu.lever.co/objectway/abc-123", (AtsType.LEVER, "objectway")),
        ("jobs.ashbyhq.com/openai", (AtsType.ASHBY, "openai")),
        ("https://jobs.ashbyhq.com/Ramp/", (AtsType.ASHBY, "Ramp")),
        ("https://apply.workable.com/moneyfarm/j/ABC123/", (AtsType.WORKABLE, "moneyfarm")),
        ("https://moneyfarm.workable.com/", (AtsType.WORKABLE, "moneyfarm")),
        (
            "https://boards.greenhouse.io/embed/job_board/js?for=stripe",
            (AtsType.GREENHOUSE, "stripe"),
        ),
        ("https://jobs.ashbyhq.com/acme.", (AtsType.ASHBY, "acme")),
    ],
)
def test_l_ats_si_riconosce_dall_url(url: str, atteso: tuple[AtsType, str]) -> None:
    assert riconosci_board(url) == atteso


@pytest.mark.parametrize(
    "url",
    [
        "https://www.technoprobe.com/careers",
        "https://boards.greenhouse.io/",
        "https://apply.workable.com/",
        "https://www.workable.com/",
        "https://api.workable.com/spi/v3",
        "https://notgreenhouse.io/acme",
        "non un url",
    ],
)
def test_un_url_senza_firma_nota_non_si_riconosce(url: str) -> None:
    assert riconosci_board(url) is None


# --- lettura delle board seguite ---------------------------------------------


SETTINGS = Settings(_env_file=None)  # type: ignore[call-arg]


def _lever_risponde(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json=[{"id": "1", "text": "Software Engineer", "hostedUrl": "https://x/1"}]
    )


def test_l_adapter_legge_le_board_ricevute_e_non_la_config() -> None:
    """La config della fonte e' quella del vecchio worker: va ignorata."""
    adapter = LeverAdapter(SETTINGS, {"boards": ["vecchia"]})
    adapter.boards = {"prima": "Prima Assicurazioni"}
    letti: list[str] = []

    def risponde(request: httpx.Request) -> httpx.Response:
        letti.append(request.url.path)
        return _lever_risponde(request)

    [annuncio] = raccogli(adapter, risponde)

    assert letti == ["/v0/postings/prima"]
    assert annuncio.company == "Prima Assicurazioni"
    # Lo stesso id di prima dello spostamento: altrimenti l'annuncio torna nuovo.
    assert annuncio.external_id == "prima:1"
    assert annuncio.source == "lever"


def test_senza_nome_corretto_l_azienda_resta_quella_di_sempre() -> None:
    adapter = LeverAdapter(SETTINGS)
    adapter.boards = {"acme-inc": None}
    [annuncio] = raccogli(adapter, _lever_risponde)
    assert annuncio.company == "Acme Inc"


@pytest.mark.parametrize(
    "adapter_cls", [GreenhouseAdapter, LeverAdapter, AshbyAdapter, WorkableAdapter]
)
def test_un_annuncio_letto_da_una_board_viene_dal_sito_aziendale(adapter_cls: Any) -> None:
    payload: Any = {
        GreenhouseAdapter: {"jobs": [{"id": 1, "title": "Dev", "absolute_url": "https://x/1"}]},
        LeverAdapter: [{"id": "1", "text": "Dev", "hostedUrl": "https://x/1"}],
        AshbyAdapter: {"jobs": [{"id": "1", "title": "Dev", "jobUrl": "https://x/1"}]},
        WorkableAdapter: {"jobs": [{"shortcode": "A1", "title": "Dev", "url": "https://x/1"}]},
    }[adapter_cls]
    adapter = adapter_cls(SETTINGS)
    adapter.boards = {"acme": None}
    [annuncio] = raccogli(adapter, lambda _: httpx.Response(200, json=payload), QUERY_TUTTO)
    assert annuncio.publisher == "Sito aziendale"


# --- raccolta e salute delle board ---------------------------------------------


def _board(
    token: str,
    ats: AtsType = AtsType.LEVER,
    stato: BoardStatus = BoardStatus.FOLLOWED,
    **altro: Any,
) -> Board:
    altro.setdefault("failed_runs", 0)
    return Board(url=f"https://x/{token}", ats_type=ats, token=token, status=stato, **altro)


class _LeverSenzaRete(LeverAdapter):
    """Una board risponde con un annuncio, quella chiamata "rotta" cade."""

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        if token == "rotta":
            raise SourceError("HTTP 404")
        yield RawJob(
            source=self.slug,
            external_id=f"{token}:1",
            title="Software Engineer",
            company=self.company_name(token),
            url=f"https://x/{token}/1",
        )


def test_la_raccolta_legge_solo_le_board_seguite_del_suo_ats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("jobboard.pipeline.ingest.get_adapter_class", lambda _s: _LeverSenzaRete)
    board = [
        _board("prima", company="Prima Assicurazioni"),
        _board("rotta"),
        _board("ferma", stato=BoardStatus.PAUSED),
        _board("proposta", stato=BoardStatus.PROPOSED),
        _board("datadog", ats=AtsType.GREENHOUSE),
    ]
    fonte = Source(adapter="lever", display_name="Lever", enabled=True, config={})

    raccolti, [esito] = collect([fonte], QUERY_TUTTO, SETTINGS, boards=board)

    assert [(j.external_id, j.company) for j in raccolti] == [("prima:1", "Prima Assicurazioni")]
    assert esito.status is RunStatus.PARTIAL
    assert esito.ricerche == {"prima": None, "rotta": "lever/rotta: HTTP 404"}


class _LeverCheVedeINoti(_LeverSenzaRete):
    usa_noti = True

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        yield RawJob(
            source=self.slug,
            external_id=f"{token}:1",
            title="Visti: " + ",".join(sorted(self.noti)),
            company="X",
            url="https://x/1",
        )


class _LeverCheLeggeNoti(_LeverCheVedeINoti):
    """Legge ``self.noti`` come l'altra, ma non li ha chiesti: devono arrivarle vuoti."""

    usa_noti = False


def test_la_raccolta_passa_i_noti_solo_agli_adapter_che_li_usano(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fonte = Source(adapter="lever", display_name="Lever", enabled=True, config={})
    noti = {"lever": frozenset({"prima:9"})}

    monkeypatch.setattr("jobboard.pipeline.ingest.get_adapter_class", lambda _s: _LeverCheVedeINoti)
    [con], _ = collect([fonte], QUERY_TUTTO, SETTINGS, boards=[_board("prima")], noti=noti)
    assert con.title == "Visti: prima:9"

    monkeypatch.setattr("jobboard.pipeline.ingest.get_adapter_class", lambda _s: _LeverCheLeggeNoti)
    [senza], _ = collect([fonte], QUERY_TUTTO, SETTINGS, boards=[_board("prima")], noti=noti)
    assert senza.title == "Visti:"


def test_una_board_caduta_conta_i_giri_e_una_che_risponde_si_azzera() -> None:
    """Nessuna pausa automatica: la board resta seguita e mostra l'errore."""
    guarita = _board("prima", failed_runs=2, last_error="lever/prima: HTTP 503")
    rotta = _board("rotta", failed_runs=1, last_error="lever/rotta: HTTP 404")
    altra_fonte = _board("datadog", ats=AtsType.GREENHOUSE, failed_runs=3, last_error="x")
    esiti = [
        SourceOutcome(
            slug="lever",
            status=RunStatus.PARTIAL,
            ricerche={"prima": None, "rotta": "lever/rotta: HTTP 404"},
        )
    ]

    segna_esito_board([guarita, rotta, altra_fonte], esiti)

    assert (guarita.failed_runs, guarita.last_error) == (0, None)
    assert (rotta.failed_runs, rotta.last_error) == (2, "lever/rotta: HTTP 404")
    assert rotta.status is BoardStatus.FOLLOWED
    # Greenhouse non ha girato: non si sa niente di nuovo su questa board.
    assert (altra_fonte.failed_runs, altra_fonte.last_error) == (3, "x")


# --- verifica di una board incollata in dashboard ------------------------------


def _verifica(board: Board, risponde: Any = None) -> list[str]:
    chiamate: list[str] = []

    def registra(request: httpx.Request) -> httpx.Response:
        chiamate.append(str(request.url))
        return risponde(request) if risponde else httpx.Response(500)

    with client(registra) as http:
        verifica_board(board, http, SETTINGS)
    return chiamate


def test_un_url_greenhouse_diventa_seguito_col_nome_dato_dall_ats() -> None:
    board = Board(url="https://boards.greenhouse.io/datadog", status=BoardStatus.TO_VERIFY)
    chiamate = _verifica(board, lambda _: httpx.Response(200, json={"name": "Datadog"}))

    assert chiamate == ["https://boards-api.greenhouse.io/v1/boards/datadog"]
    assert (board.status, board.ats_type, board.token, board.company) == (
        BoardStatus.FOLLOWED,
        AtsType.GREENHOUSE,
        "datadog",
        "Datadog",
    )


def test_workable_da_il_nome_dell_azienda() -> None:
    board = Board(url="https://apply.workable.com/moneyfarm/", status=BoardStatus.TO_VERIFY)
    chiamate = _verifica(board, lambda _: httpx.Response(200, json={"name": "Moneyfarm"}))
    assert chiamate == ["https://apply.workable.com/api/v1/widget/accounts/moneyfarm"]
    assert board.company == "Moneyfarm"


def test_un_nome_corretto_da_filippo_non_si_sovrascrive() -> None:
    board = Board(
        url="https://boards.greenhouse.io/datadog",
        company="Datadog Italia",
        status=BoardStatus.TO_VERIFY,
    )
    assert _verifica(board) == []
    assert board.company == "Datadog Italia"


def test_lever_non_espone_il_nome_e_resta_quello_del_token() -> None:
    board = Board(url="https://jobs.lever.co/prima", status=BoardStatus.TO_VERIFY)
    assert _verifica(board) == []
    assert (board.status, board.token, board.company) == (BoardStatus.FOLLOWED, "prima", None)


def test_un_url_senza_ats_noto_va_in_attesa() -> None:
    board = Board(url="https://www.technoprobe.com/careers", status=BoardStatus.TO_VERIFY)
    # Una sola GET: la pagina, per vedere se e' SuccessFactors su dominio aziendale.
    chiamate = _verifica(board, lambda _: httpx.Response(404, text="no"))
    assert chiamate == ["https://www.technoprobe.com/careers"]
    assert (board.status, board.ats_type, board.token) == (
        BoardStatus.PENDING,
        AtsType.UNKNOWN,
        None,
    )


def test_se_l_ats_non_risponde_la_board_resta_seguita_con_l_errore() -> None:
    board = Board(url="https://boards.greenhouse.io/sparita", status=BoardStatus.TO_VERIFY)
    _verifica(board, lambda _: httpx.Response(404, text="not found"))
    assert board.status is BoardStatus.FOLLOWED
    assert board.company is None
    assert "HTTP 404" in (board.last_error or "")


def test_una_board_cambiata_prima_della_verifica_non_si_tocca() -> None:
    """Messa in pausa mentre il worker era spento: la pausa e' una scelta di Filippo."""
    board = Board(url="https://jobs.lever.co/prima", status=BoardStatus.PAUSED)
    assert _verifica(board) == []
    assert (board.status, board.token) == (BoardStatus.PAUSED, None)
