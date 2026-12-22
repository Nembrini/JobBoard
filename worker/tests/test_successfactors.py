"""SuccessFactors: il feed Google Jobs, la data dalla pagina, il riconoscimento.

Le forme sono ridotte da quelle vere lette il 15 dicembre 2026 su
``career.technoprobe.com`` (annuncio SOFTWARE ENGINEER di Osnago, id 1379357355).
Nessun database, nessuna rete: ``MockTransport`` come in ``test_sources.py``.
"""

from __future__ import annotations

import datetime as dt
import html
import subprocess
import sys

import httpx
import pytest

from jobboard.config import Settings
from jobboard.handlers import verifica_board
from jobboard.models import Board
from jobboard.models.enums import AtsType, BoardStatus
from jobboard.pipeline.normalize import normalize
from jobboard.sources.base import RawJob, SearchQuery, SourceError, SourceTemporaryError
from jobboard.sources.successfactors import (
    SuccessFactorsAdapter,
    parse_date_posted,
    riconosci_successfactors,
    split_title_location,
)
from tests.test_sources import client, raccogli

SETTINGS = Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _senza_attese_di_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    # I 503 dei test ritentano come in produzione: senza questo sono 14 secondi di
    # backoff esponenziale a test.
    monkeypatch.setattr("time.sleep", lambda _: None)


QUERY = SearchQuery(keywords=("software engineer",))
HOST = "career.technoprobe.com"

DESCRIZIONE_OSNAGO = (
    "<div><h3>Responsabilità</h3><ul><li>Sviluppo software in C# e Python</li></ul>"
    "<h3>Retribuzione annua</h3><p>30.000€ - 45.000€</p>"
    "<p>Technoprobe promuove le pari opportunità</p></div>"
)
DESCRIZIONE_SENZA_RAL = "<div><h3>Requisiti</h3><ul><li>Python</li></ul></div>"


def _item(
    id_: str, titolo: str, luogo: str, descrizione: str, *, salary: str | None = "50000.00"
) -> str:
    # Come nel feed vero: HTML escapato dentro un CDATA, quindi escapato due volte
    # per chi legge il testo dopo il parsing XML.
    sal = f"<g:salary>{salary}</g:salary>" if salary else ""
    return (
        f"<item><title>{titolo} ({luogo})</title>"
        f"<description><![CDATA[{html.escape(descrizione)}]]></description>"
        f'<link>https://{HOST}/job/{id_}/</link><guid isPermaLink="false">{id_}</guid>'
        f"<g:id>{id_}</g:id><g:expiration_date>2027-01-14</g:expiration_date>"
        f"<g:employer>Technoprobe SpA</g:employer>{sal}"
        f"<g:location>{luogo}</g:location></item>"
    )


def _feed(*items: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" ?>'
        '<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0"><channel>'
        f"<title>Jobs At Technoprobe SpA</title>{''.join(items)}</channel></rss>"
    )


FEED = _feed(
    _item("1379357355", "SOFTWARE ENGINEER", "Osnago, LC, IT", DESCRIZIONE_OSNAGO),
    _item("1379357400", "Software Engineer", "Cabuyao - Laguna, PH, 4025", DESCRIZIONE_SENZA_RAL),
    _item("1379357500", "Production Manager", "Osnago, LC, IT", DESCRIZIONE_SENZA_RAL),
)

PAGINA_ANNUNCIO = (
    '<div itemscope itemtype="http://schema.org/JobPosting">'
    '<meta itemprop="datePosted" content="Wed Dec 02 00:00:00 UTC 2026"></div>'
)
HOME_SUCCESSFACTORS = (
    '<html><link rel="stylesheet" href="https://rmkcdn.successfactors.com/ab12cd34/x.css">'
    '<script src="/platform/csb/js/app.js"></script></html>'
)


class Rete:
    """Un sito SuccessFactors finto che ricorda cosa gli è stato chiesto."""

    def __init__(self, feed: str = FEED, home: str = HOME_SUCCESSFACTORS) -> None:
        self.feed, self.home = feed, home
        self.chiamate: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.chiamate.append(request.url.path)
        if request.url.path == "/googlefeed.xml":
            return httpx.Response(200, text=self.feed, headers={"content-type": "text/xml"})
        if request.url.path.startswith("/job/"):
            return httpx.Response(200, text=PAGINA_ANNUNCIO)
        return httpx.Response(200, text=self.home)


def _adapter(noti: frozenset[str] = frozenset()) -> SuccessFactorsAdapter:
    adapter = SuccessFactorsAdapter(SETTINGS)
    adapter.boards = {HOST: None}
    adapter.noti = noti
    return adapter


# --- il feed -----------------------------------------------------------------


def test_l_annuncio_di_osnago_si_legge_dal_feed() -> None:
    [osnago, *_] = raccogli(_adapter(), Rete(), QUERY)

    assert osnago.source == "successfactors"
    # Stabile fra due run e uguale a quello deciso nel ticket 05.
    assert osnago.external_id == f"{HOST}:1379357355"
    assert osnago.title == "SOFTWARE ENGINEER"
    assert osnago.company == "Technoprobe SpA"
    assert osnago.location == "Osnago, LC, IT"
    assert osnago.country == "IT"
    assert osnago.url == osnago.apply_url == f"https://{HOST}/job/1379357355/"
    assert (osnago.ats_type, osnago.ats_board_token, osnago.ats_job_id) == (
        AtsType.SUCCESSFACTORS,
        HOST,
        "1379357355",
    )
    assert osnago.publisher == "Sito aziendale"


def test_la_descrizione_torna_html_e_non_un_muro_di_entita() -> None:
    [osnago, *_] = raccogli(_adapter(), Rete(), QUERY)
    assert "<h3>Responsabilità</h3>" in osnago.description
    assert "&lt;" not in osnago.description


def test_il_nome_corretto_da_filippo_vince_su_quello_del_feed() -> None:
    adapter = _adapter()
    adapter.boards = {HOST: "Technoprobe Italia"}
    [osnago, *_] = raccogli(adapter, Rete(), QUERY)
    assert osnago.company == "Technoprobe Italia"


def test_il_filtro_sul_titolo_e_quello_degli_altri_ats() -> None:
    annunci = raccogli(_adapter(), Rete(), QUERY)
    assert [a.ats_job_id for a in annunci] == ["1379357355", "1379357400"]


@pytest.mark.parametrize(
    ("titolo", "luogo", "atteso"),
    [
        ("SOFTWARE ENGINEER (Osnago, LC, IT)", "Osnago, LC, IT", "SOFTWARE ENGINEER"),
        ("Dev (Junior) (Osnago, LC, IT)", "Osnago, LC, IT", "Dev (Junior)"),
        ("Dev (Junior)", "Osnago, LC, IT", "Dev (Junior)"),
        ("SOFTWARE ENGINEER", "", "SOFTWARE ENGINEER"),
    ],
)
def test_il_luogo_si_toglie_dal_titolo_solo_se_e_quello_dell_annuncio(
    titolo: str, luogo: str, atteso: str
) -> None:
    assert split_title_location(titolo, luogo) == atteso


def test_all_estero_il_paese_e_il_secondo_pezzo_non_il_codice_postale() -> None:
    _, filippino = raccogli(_adapter(), Rete(), QUERY)
    assert filippino.location == "Cabuyao - Laguna, PH, 4025"
    assert filippino.country == "PH"


@pytest.mark.parametrize(
    ("luogo", "paese"),
    [
        ("Osnago, LC, IT", "IT"),
        ("Agrate, MB, IT", "IT"),
        ("Banilad Mandaue City, PH, 6014", "PH"),
        # Due soli campi: la sigla di provincia (LC, CO, NO...) puo' essere un ISO.
        ("Agrate, MB", None),
        ("Lecco, LC", None),
        ("Maranello, IT", None),
        ("Milano", None),
        ("", None),
    ],
)
def test_il_paese_dal_luogo(luogo: str, paese: str | None) -> None:
    from jobboard.sources.successfactors import country_of

    assert country_of(luogo) == paese


def test_un_item_senza_id_si_salta_senza_fermare_gli_altri() -> None:
    rotto = _item("1", "Software Engineer", "Osnago, LC, IT", "x").replace("<g:id>1</g:id>", "")
    buono = _item("2", "Software Engineer", "Osnago, LC, IT", "x")
    annunci = raccogli(_adapter(), Rete(_feed(rotto, buono)), QUERY)
    assert [a.ats_job_id for a in annunci] == ["2"]


def _con_link(link: str, id_: str = "7") -> str:
    return _item(id_, "Software Engineer", "Osnago, LC, IT", "x").replace(
        f"https://{HOST}/job/{id_}/", link
    )


def test_un_link_su_un_altro_host_si_salta_e_non_si_scarica() -> None:
    rete = Rete(
        _feed(_con_link("https://altrove.example/job/7/"), _con_link(f"https://{HOST}/job/8/", "8"))
    )
    annunci = raccogli(_adapter(), rete, QUERY)
    assert [a.ats_job_id for a in annunci] == ["8"]
    assert rete.chiamate.count("/job/7/") == 0


@pytest.mark.parametrize(
    "link", ["javascript:alert(1)", f"https://{HOST.upper()}/job/7/\x7f", "http://[::1/job/7/"]
)
def test_un_link_malformato_non_fa_cadere_la_board(link: str) -> None:
    rete = Rete(_feed(_con_link(link), _con_link(f"https://{HOST}/job/8/", "8")))
    annunci = raccogli(_adapter(), rete, QUERY)
    assert [a.ats_job_id for a in annunci] == ["8"]


def test_una_risposta_che_non_e_un_feed_fa_cadere_la_board() -> None:
    # Con una board sola che cade, la raccolta fallisce: come per ogni ATS.
    with pytest.raises(SourceError, match="radice <html>"):
        raccogli(_adapter(), Rete(feed="<html>manutenzione</html>"), QUERY)


# --- la retribuzione ----------------------------------------------------------


def test_la_ral_e_quella_scritta_nel_testo_non_quella_del_feed() -> None:
    [osnago, *_] = raccogli(_adapter(), Rete(), QUERY)
    salario = normalize(osnago).salary
    # ``g:salary`` dice 50000: non vale. Vale la forbice dell'annuncio.
    assert (salario.is_stated, salario.min, salario.max) == (True, 30000, 45000)


def test_senza_forbice_nel_testo_la_ral_non_e_dichiarata_anche_se_il_feed_ha_un_numero() -> None:
    _, filippino = raccogli(_adapter(), Rete(), QUERY)
    assert normalize(filippino).salary.is_stated is False


def _ral(descrizione: str) -> tuple[bool, int | None, int | None]:
    [annuncio] = raccogli(
        _adapter(),
        Rete(_feed(_item("9", "Software Engineer", "Osnago, LC, IT", descrizione))),
        QUERY,
    )
    salario = normalize(annuncio).salary
    return salario.is_stated, salario.min, salario.max


@pytest.mark.parametrize(
    "descrizione",
    [
        # Casi trovati in revisione: la cifra non e' la retribuzione.
        "<p>livello e retribuzione da definire</p><p>Buono pasto 7€</p>",
        "<p>Retribuzione commisurata all'esperienza, 14 mensilità</p><p>Buoni pasto da 8€</p>",
        "<p>Retribuzione e benefit</p><p>Welfare aziendale fino a 1.500€ annui</p>",
        # Importo isolato sotto la soglia annua: nessun periodo, nessuna RAL.
        "<p>Retribuzione: 7€</p>",
        "<p>RAL a partire da 1.500€</p>",
    ],
)
def test_una_cifra_che_non_e_la_ral_non_diventa_ral(descrizione: str) -> None:
    assert _ral(descrizione) == (False, None, None)


def test_la_forbice_con_euro_scritto_per_esteso_si_dichiara() -> None:
    assert _ral("<p>RAL 30.000 - 35.000 euro</p>") == (True, 30000, 35000)


# --- la data di pubblicazione --------------------------------------------------


def test_la_data_si_legge_dalla_pagina_solo_per_gli_annunci_nuovi() -> None:
    rete = Rete()
    osnago, filippino = raccogli(_adapter(noti=frozenset({f"{HOST}:1379357400"})), rete, QUERY)

    assert osnago.posted_at == dt.datetime(2026, 12, 2, tzinfo=dt.UTC)
    assert filippino.posted_at is None
    pagine = [p for p in rete.chiamate if p.startswith("/job/")]
    assert pagine == ["/job/1379357355/"]


def test_la_pagina_non_si_scarica_per_un_titolo_che_il_filtro_scarta() -> None:
    rete = Rete()
    raccogli(_adapter(), rete, QUERY)
    assert "/job/1379357500/" not in rete.chiamate


def test_un_redirect_ciclico_su_un_annuncio_non_ferma_le_board() -> None:
    """La data si legge fuori da ``fetch_each``: un errore grezzo di httpx
    faceva cadere l'intera fonte, board successive comprese."""
    base = Rete()

    def risponde(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/job/1379357355/"):
            return httpx.Response(302, headers={"location": str(request.url)})
        return base(request)

    with client(risponde) as http:
        assert http._client is not None
        http._client.follow_redirects = True
        annunci = list(_adapter().fetch(QUERY, http))

    assert [a.ats_job_id for a in annunci] == ["1379357355", "1379357400"]
    assert [a.posted_at is None for a in annunci] == [True, False]


def test_una_pagina_che_non_risponde_non_costa_l_annuncio() -> None:
    def risponde(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/job/"):
            return httpx.Response(404, text="no")
        return Rete()(request)

    osnago, _ = raccogli(_adapter(), risponde, QUERY)
    assert osnago.posted_at is None


@pytest.mark.parametrize(
    ("testo", "atteso"),
    [
        ("Wed Dec 02 00:00:00 UTC 2026", dt.datetime(2026, 12, 2, tzinfo=dt.UTC)),
        ("Mon Jan 5 00:00:00 UTC 2026", dt.datetime(2026, 1, 5, tzinfo=dt.UTC)),
        ("2026-12-02", None),
        ("", None),
        ("Wed Foo 02 00:00:00 UTC 2026", None),
    ],
)
def test_il_formato_data_di_java(testo: str, atteso: dt.datetime | None) -> None:
    assert parse_date_posted(testo) == atteso


# --- riconoscimento -------------------------------------------------------------


def _riconosci(url: str, rete: Rete) -> tuple[str, str | None] | None:
    with client(rete) as http:
        return riconosci_successfactors(url, http)


def test_una_board_successfactors_si_riconosce_dagli_asset_e_dal_feed() -> None:
    rete = Rete()
    assert _riconosci(f"https://{HOST}/", rete) == (HOST, "Technoprobe SpA")
    assert rete.chiamate == ["/", "/googlefeed.xml"]


def test_il_token_e_l_host_anche_se_l_url_ha_un_percorso_e_le_maiuscole() -> None:
    assert _riconosci(f"https://{HOST.upper()}/go/Engineering/123/", Rete()) is not None
    assert _riconosci(f"https://{HOST.upper()}/go/Engineering/123/", Rete())[0] == HOST  # type: ignore[index]


def test_senza_i_segnali_nell_html_il_feed_non_si_prova() -> None:
    rete = Rete(home="<html>sito fatto in casa</html>")
    assert _riconosci("https://www.azienda.it/careers", rete) is None
    assert rete.chiamate == ["/careers"]


def test_con_i_segnali_ma_senza_feed_non_e_successfactors() -> None:
    def risponde(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/googlefeed.xml":
            return httpx.Response(404, text="non trovato")
        return httpx.Response(200, text=HOME_SUCCESSFACTORS)

    assert _riconosci(f"https://{HOST}/", risponde) is None  # type: ignore[arg-type]


def test_un_feed_senza_item_con_id_non_conferma() -> None:
    assert _riconosci(f"https://{HOST}/", Rete(feed=_feed())) is None


def test_una_pagina_che_non_c_e_non_e_successfactors() -> None:
    assert _riconosci(f"https://{HOST}/", lambda _: httpx.Response(404, text="no")) is None  # type: ignore[arg-type]


def test_un_guasto_temporaneo_non_condanna_la_board_in_attesa() -> None:
    with pytest.raises(SourceTemporaryError):
        _riconosci(f"https://{HOST}/", lambda _: httpx.Response(503, text="giu"))  # type: ignore[arg-type]


def test_un_url_senza_host_non_si_riconosce() -> None:
    assert _riconosci("non un url", Rete()) is None


# --- la verifica in dashboard ----------------------------------------------------


def _verifica(board: Board, rete: Rete) -> None:
    with client(rete) as http:
        verifica_board(board, http, SETTINGS)


def test_technoprobe_diventa_seguita_col_nome_del_feed() -> None:
    board = Board(url=f"https://{HOST}", status=BoardStatus.TO_VERIFY)
    _verifica(board, Rete())
    assert (board.status, board.ats_type, board.token, board.company) == (
        BoardStatus.FOLLOWED,
        AtsType.SUCCESSFACTORS,
        HOST,
        "Technoprobe SpA",
    )


def test_il_nome_corretto_da_filippo_non_si_sovrascrive_con_quello_del_feed() -> None:
    board = Board(url=f"https://{HOST}", company="Technoprobe", status=BoardStatus.TO_VERIFY)
    _verifica(board, Rete())
    assert (board.status, board.company) == (BoardStatus.FOLLOWED, "Technoprobe")


def test_un_guasto_temporaneo_lascia_la_board_da_verificare() -> None:
    board = Board(url=f"https://{HOST}", status=BoardStatus.TO_VERIFY)
    with (
        client(lambda _: httpx.Response(503, text="giu")) as http,  # type: ignore[arg-type]
        pytest.raises(SourceTemporaryError),
    ):
        verifica_board(board, http, SETTINGS)
    assert board.status == BoardStatus.TO_VERIFY


def test_all_ultimo_tentativo_un_guasto_porta_la_board_in_attesa_col_motivo() -> None:
    board = Board(url=f"https://{HOST}", status=BoardStatus.TO_VERIFY)
    with client(lambda _: httpx.Response(503, text="giu")) as http:  # type: ignore[arg-type]
        verifica_board(board, http, SETTINGS, ultimo_tentativo=True)
    assert (board.status, board.ats_type, board.token) == (
        BoardStatus.PENDING,
        AtsType.UNKNOWN,
        None,
    )
    assert board.last_error and "503" in board.last_error


def test_un_sito_che_non_e_successfactors_va_in_attesa() -> None:
    board = Board(url="https://www.azienda.it/careers", status=BoardStatus.TO_VERIFY)
    _verifica(board, Rete(home="<html>fatto in casa</html>"))
    assert (board.status, board.ats_type, board.token) == (
        BoardStatus.PENDING,
        AtsType.UNKNOWN,
        None,
    )


def test_un_ats_riconosciuto_dall_url_non_scarica_la_pagina() -> None:
    rete = Rete()
    board = Board(url="https://jobs.lever.co/prima", status=BoardStatus.TO_VERIFY)
    _verifica(board, rete)
    assert rete.chiamate == []


def test_il_raw_di_un_annuncio_e_serializzabile() -> None:
    [osnago, *_] = raccogli(_adapter(), Rete(), QUERY)
    assert isinstance(osnago, RawJob)
    assert osnago.raw["g:id"] == "1379357355"


def test_le_fonti_si_importano_per_prime_senza_ciclo() -> None:
    """``sources`` -> ``pipeline`` -> ``sources``: la suite non lo vedeva.

    Qui ``pipeline`` e' gia' importato da altri test, e il ciclo spariva. Serve un
    interprete nuovo in cui ``jobboard.sources`` arrivi per primo, come in uno script.
    """
    esito = subprocess.run(
        [sys.executable, "-c", "import jobboard.sources"], capture_output=True, text=True
    )
    assert esito.returncode == 0, esito.stderr
