"""L'adapter JSearch contro la forma reale della v5.

Questi test esistono perche' la v5 ha cambiato **quattro cose insieme** senza che
niente lo segnalasse a compilazione: l'endpoint (``/search`` -> ``/search-v2``,
che risponde 404), la forma della risposta (``data`` da elenco a oggetto), il
luogo (i campi strutturati arrivano quasi sempre vuoti) e la data (le due colonne
assolute arrivano vuote, resta solo testo relativo e localizzato).

Il campione qui sotto e' ridotto ma fedele a una risposta vera del 29 agosto
2026: se un giorno la forma cambia ancora, a rompersi e' un test invece della
run notturna.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import itertools
import math

import httpx
import pytest

from jobboard.config import Settings
from jobboard.models.enums import SalaryPeriod
from jobboard.sources.base import HttpClient, SearchQuery, SourceError
from jobboard.sources.jsearch import (
    JSearchAdapter,
    _da_relativa,
    _location,
    _to_raw_job,
    ricerche_del_giorno,
)

#: Un annuncio come lo restituisce davvero la v5. Notare i campi a ``None``:
#: non sono una semplificazione del test, sono il caso normale.
ANNUNCIO = {
    "job_id": "Z1czSEExMjNnNjEyT09RTEFBQUFBQT09",
    "job_title": "| SOFTWARE ENGINEER | 108398 |",
    "employer_name": "Etjca Group",
    "job_publisher": "LinkedIn",
    "job_employment_type": "Full-time",
    "job_apply_link": "https://it.linkedin.com/jobs/view/software-engineer-108398",
    "job_apply_is_direct": False,
    "apply_options": [
        {
            "apply_link": "https://it.linkedin.com/jobs/view/software-engineer-108398",
            "is_direct": False,
            "publisher": "LinkedIn",
        }
    ],
    "job_description": "Panoramica di presentazione del ruolo.",
    "job_city": None,
    "job_state": None,
    "job_country": None,
    "job_location": "Ivrea TO     •  tramite LinkedIn",
    "job_is_remote": False,
    "job_posted_at": "4 giorni fa",
    "job_posted_at_datetime_utc": None,
    "job_posted_at_timestamp": None,
    "job_min_salary": None,
    "job_max_salary": None,
    "job_salary_string": None,
    "job_salary_period": None,
}


def test_il_portale_finisce_nel_publisher() -> None:
    """E' l'unico motivo per cui questa fonte esiste."""
    job = _to_raw_job(ANNUNCIO, "it")
    assert job is not None
    assert job.publisher == "LinkedIn"


def test_il_luogo_perde_la_coda_del_portale() -> None:
    """``job_location`` contiene "Ivrea TO • tramite LinkedIn".

    Senza ripulirla, "tramite LinkedIn" entrerebbe nella citta' e quindi nella
    chiave canonica di dedup: lo stesso annuncio visto da Adzuna come "Ivrea" non
    collide piu', e in dashboard compaiono due righe per un posto solo.
    """
    assert _location(ANNUNCIO) == "Ivrea TO"


def test_i_campi_strutturati_vincono_su_job_location() -> None:
    entry = {**ANNUNCIO, "job_city": "Orbassano", "job_state": "Piemonte"}
    assert _location(entry) == "Orbassano, Piemonte"


def test_il_paese_ripiega_su_quello_richiesto() -> None:
    """``job_country`` e' arrivato valorizzato su 1 annuncio su 10.

    Il ripiego non e' una supposizione sul singolo annuncio: e' il filtro che
    Google ha applicato per restituirlo. Senza, il filtro per paese dello Stadio
    0 non avrebbe niente su cui lavorare.
    """
    job = _to_raw_job(ANNUNCIO, "it")
    assert job is not None and job.country == "IT"

    dichiarato = _to_raw_job({**ANNUNCIO, "job_country": "de"}, "it")
    assert dichiarato is not None and dichiarato.country == "DE"


def test_la_data_viene_dal_testo_relativo_quando_le_altre_mancano() -> None:
    job = _to_raw_job(ANNUNCIO, "it")
    assert job is not None and job.posted_at is not None
    giorni = (dt.datetime.now(dt.UTC) - job.posted_at).days
    assert giorni == 4


def test_la_data_assoluta_ha_la_precedenza() -> None:
    entry = {**ANNUNCIO, "job_posted_at_datetime_utc": "2026-08-01T09:00:00Z"}
    job = _to_raw_job(entry, "it")
    assert job is not None and job.posted_at is not None
    assert job.posted_at.date() == dt.date(2026, 8, 1)


def test_apply_url_solo_se_il_link_e_diretto() -> None:
    """Solo un link diretto puo' portare a una candidatura automatica (Tier A).

    Su un annuncio ripubblicato da LinkedIn non c'e': dichiararlo lo farebbe
    finire nel Tier A, dove il worker proverebbe a fare POST contro una pagina
    che non e' un form ATS.
    """
    assert _to_raw_job(ANNUNCIO, "it").apply_url is None

    diretto = {
        **ANNUNCIO,
        "apply_options": [
            {"apply_link": "https://boards.greenhouse.io/x/jobs/1", "is_direct": True},
            {"apply_link": "https://it.linkedin.com/jobs/view/1", "is_direct": False},
        ],
    }
    assert _to_raw_job(diretto, "it").apply_url == "https://boards.greenhouse.io/x/jobs/1"


ORA = dt.datetime(2026, 8, 29, 12, 0, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("testo", "giorni"),
    [
        ("4 giorni fa", 4),
        ("5 days ago", 5),
        ("vor 3 Tagen", 3),
        ("hace 2 semanas", 14),
        ("2 uur geleden", 0),
        ("há 3 dias", 3),
        ("oggi", 0),
        ("ieri", 1),
        ("un giorno fa", 1),
        ("a day ago", 1),
        ("yesterday", 1),
    ],
)
def test_date_relative_nelle_lingue_dei_mercati(testo: str, giorni: int) -> None:
    """La data arriva localizzata nella lingua del paese interrogato.

    Non e' pignoleria: senza questa lettura **nessun** annuncio JSearch avrebbe
    una data, quindi colonna vuota e ordinamento per data che li manda tutti in
    fondo.
    """
    letta = _da_relativa(testo, ORA)
    assert letta is not None
    assert (ORA - letta).days == giorni


@pytest.mark.parametrize("testo", ["", "   ", "boh", "presto", "da definire"])
def test_una_data_incomprensibile_resta_vuota(testo: str) -> None:
    """Meglio nessuna data che una inventata: a valle "vuoto" e' gestito."""
    assert _da_relativa(testo, ORA) is None


def test_un_annuncio_senza_id_o_titolo_viene_scartato() -> None:
    assert _to_raw_job({**ANNUNCIO, "job_id": None}, "it") is None
    assert _to_raw_job({**ANNUNCIO, "job_title": ""}, "it") is None


def test_usa_job_uid_non_job_id() -> None:
    """Nella v5 ``job_id`` non entra nella colonna e non e' nemmeno stabile.

    E' `base64(job_uid) + ":" + contesto della richiesta`, 402 caratteri contro i
    300 di ``job_source_link.external_id``. Una run intera e' caduta cosi', e in
    rollback si e' portata via anche il lavoro delle fonti che avevano funzionato.
    Anche entrandoci sarebbe stato sbagliato: la parte dopo i due punti dipende
    dalla ricerca, quindi lo stesso annuncio risulterebbe nuovo ogni giorno.
    """
    entry = {**ANNUNCIO, "job_uid": "gW3HA123g612OOQLAAAAAA==", "job_id": "Z" * 402}
    job = _to_raw_job(entry, "it")
    assert job is not None
    assert job.external_id == "gW3HA123g612OOQLAAAAAA=="


def test_un_id_troppo_lungo_diventa_il_suo_hash() -> None:
    """La rete di sicurezza vale per ogni fonte, non solo per JSearch.

    Tagliare l'id lo farebbe collidere in silenzio con un altro annuncio che
    condivide il prefisso; l'hash e' stabile fra due run e non collide.
    """
    lungo = {**ANNUNCIO, "job_uid": None, "job_id": "Z" * 402}
    job = _to_raw_job(lungo, "it")
    assert job is not None
    assert job.external_id.startswith("sha256:")
    assert len(job.external_id) <= 300
    # stabile: lo stesso id di partenza da' sempre lo stesso hash
    assert _to_raw_job(lungo, "it").external_id == job.external_id


# --- budget: le ricerche del giorno -------------------------------------------

PAROLE = (
    "software developer",
    "fullstack developer",
    "backend developer",
    "sviluppatore software",
    "sviluppatore full stack",
    "sviluppatore backend",
)
PAESI = ("it", "de", "nl", "es")
OGGI = dt.date(2026, 12, 14)


def _giorni(quanti: int, budget: int = 6) -> list[tuple[str, str, str | None]]:
    return [
        ricerca
        for n in range(quanti)
        for ricerca in ricerche_del_giorno(
            PAROLE, PAESI, budget, OGGI + dt.timedelta(days=n), ("Milano",)
        )
    ]


def test_quattro_ricerche_in_italia_e_due_all_estero() -> None:
    """I due cicli annidati davano all'Italia 2 chiamate su 6."""
    oggi = _giorni(1)
    assert [(paese == "it", citta) for _, paese, citta in oggi] == [
        (True, "Milano"),
        (True, "Milano"),
        (True, "Milano"),
        (True, None),
        (False, None),
        (False, None),
    ]
    assert len(set(oggi)) == 6


def test_in_pochi_giorni_girano_tutte_le_parole_e_tutti_i_paesi() -> None:
    """Le parole italiane non erano **mai** state cercate."""
    tre_giorni = _giorni(3)
    assert {p for p, paese, _ in tre_giorni if paese == "it"} == set(PAROLE)
    assert {paese for _, paese, _ in tre_giorni} == set(PAESI)
    # La ricerca nazionale trova i remoti: anche li' devono passare tutte le parole.
    assert {p for p, paese, c in _giorni(6) if paese == "it" and c is None} == set(PAROLE)


def test_all_estero_ogni_parola_inglese_passa_in_ogni_paese() -> None:
    """ "sviluppatore software in germany" brucerebbe un credito su tre al mese."""
    estero = {(p, paese) for p, paese, _ in _giorni(9) if paese != "it"}
    assert estero == {(p, paese) for p in PAROLE[:3] for paese in PAESI[1:]}


@pytest.mark.parametrize(
    ("paesi", "budget", "italia", "estero"),
    [
        (PAESI, 3, 2, 1),
        (PAESI, 9, 6, 3),
        (PAESI, 1, 1, 0),
        (PAESI, 0, 0, 0),
        (("IT",), 6, 6, 0),
        (("de", "nl", "es"), 6, 0, 6),
    ],
)
def test_la_proporzione_vale_per_ogni_budget(
    paesi: tuple[str, ...], budget: int, italia: int, estero: int
) -> None:
    piano = ricerche_del_giorno(PAROLE, paesi, budget, OGGI, ("Milano",))
    assert sum(paese == "it" for _, paese, _ in piano) == italia
    assert sum(paese != "it" for _, paese, _ in piano) == estero


def test_con_poche_parole_nessuna_ricerca_si_ripete() -> None:
    piano = ricerche_del_giorno(("software developer",), PAESI, 6, OGGI, ("Milano",))
    assert len(piano) == len(set(piano)) == 4


def test_senza_citta_le_ricerche_italiane_sono_nazionali() -> None:
    piano = ricerche_del_giorno(PAROLE, ("it",), 4, OGGI, ())
    assert [citta for _, _, citta in piano] == [None] * 4


def test_le_province_ruotano_a_ogni_ricerca_e_a_ogni_giorno() -> None:
    """Stesso budget di quando c'era una citta' sola: cambia solo dove si cerca."""
    zona = ("Milano", "Monza", "Lecco")
    oggi = ricerche_del_giorno(PAROLE, ("it",), 4, OGGI, zona)
    domani = ricerche_del_giorno(PAROLE, ("it",), 4, OGGI + dt.timedelta(days=1), zona)
    assert len(oggi) == 4
    assert sorted(c for _, _, c in oggi if c) == sorted(zona)
    assert oggi[0][2] != domani[0][2]


def _interroga(
    query: SearchQuery, stati: list[int] | None = None, residuo: int | None = None
) -> list[httpx.QueryParams]:
    """Le richieste partite davvero, con il client vero e la rete finta."""
    partite: list[httpx.QueryParams] = []
    coda = list(stati or [])

    def risponde(request: httpx.Request) -> httpx.Response:
        partite.append(request.url.params)
        return httpx.Response(coda.pop(0) if coda else 200, json={"data": {"jobs": []}})

    settings = Settings(_env_file=None, rapidapi_key="finta")  # type: ignore[call-arg]
    http = HttpClient(rate_limit_per_min=1_000_000)
    with httpx.Client(transport=httpx.MockTransport(risponde)) as finto:
        http._client = finto
        adapter = JSearchAdapter(settings)
        adapter.residuo = residuo
        # Le richieste partite si contano anche quando l'ultima ricerca cade.
        with contextlib.suppress(SourceError):
            list(adapter.fetch(query, http))
    return partite


def test_la_ricerca_nomina_la_citta() -> None:
    partite = _interroga(SearchQuery(PAROLE, PAESI, cities=("Milano",)))
    assert len(partite) == 6
    assert all(p["query"].endswith(" Milano") for p in partite[:3])
    assert partite[3]["query"].endswith(" in italy")
    assert [p["country"] for p in partite[:4]] == ["it"] * 4
    assert not any("work_from_home" in p for p in partite)


def test_i_ritentativi_consumano_il_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    assert len(_interroga(SearchQuery(PAROLE, PAESI), [503, 503])) == 6


def test_un_503_sull_ultima_ricerca_non_sfora(monkeypatch: pytest.MonkeyPatch) -> None:
    """I ritentativi stanno dentro una sola chiamata: ne partivano 9 su 6."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    stati = [200] * 5 + [503] * 4
    assert len(_interroga(SearchQuery(PAROLE, PAESI), stati)) == 6


@pytest.mark.parametrize("residuo", [0, 2])
def test_si_spende_solo_il_residuo_di_oggi(residuo: int) -> None:
    tutte = _interroga(SearchQuery(PAROLE, PAESI))
    ripetuta = _interroga(SearchQuery(PAROLE, PAESI), residuo=residuo)
    # Le stesse ricerche di prima, solo meno.
    assert [p["query"] for p in ripetuta] == [p["query"] for p in tutte[:residuo]]


@pytest.mark.parametrize(("paesi", "budget"), [(PAESI, 6), (("it",), 1)])
@pytest.mark.parametrize(
    ("quante_parole", "quante_citta"), list(itertools.product(range(1, 7), repeat=2))
)
def test_ogni_parola_viene_cercata_in_ogni_citta(
    quante_parole: int, quante_citta: int, paesi: tuple[str, ...], budget: int
) -> None:
    """Con 6 parole e 3 citta' "software developer" si cercava solo a Milano.

    N = parole x citta + mcm(parole, citta) giorni bastano anche con una sola
    ricerca locale al giorno: ogni giro di mcm ricerche copre coppie nuove, e il
    giro dopo le copre tutte spostate di una citta'.
    """
    parole, citta = PAROLE[:quante_parole], tuple("ABCDEF"[:quante_citta])
    giorni = quante_parole * quante_citta + math.lcm(quante_parole, quante_citta)
    for partenza in (0, 1, 17, 100):
        viste = {
            (parola, dove)
            for n in range(partenza, partenza + giorni)
            for parola, _, dove in ricerche_del_giorno(
                parole, paesi, budget, OGGI + dt.timedelta(days=n), citta
            )
            if dove
        }
        assert viste == set(itertools.product(parole, citta))


def _raccolta(*stati: int) -> tuple[JSearchAdapter, int, int]:
    """Adapter, richieste partite e annunci letti: un annuncio per ogni 200."""
    partite = 0
    coda = list(stati)

    def risponde(_: httpx.Request) -> httpx.Response:
        nonlocal partite
        partite += 1
        annuncio = {**ANNUNCIO, "job_uid": str(partite)}
        stato = coda.pop(0) if coda else 200
        return httpx.Response(stato, json={"data": {"jobs": [annuncio]}})

    settings = Settings(_env_file=None, rapidapi_key="finta")  # type: ignore[call-arg]
    adapter = JSearchAdapter(settings)
    http = HttpClient(rate_limit_per_min=1_000_000)
    with httpx.Client(transport=httpx.MockTransport(risponde)) as finto:
        http._client = finto
        letti = list(adapter.fetch(SearchQuery(PAROLE, PAESI), http))
    return adapter, partite, len(letti)


def test_un_503_su_una_ricerca_non_scarta_le_successive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    adapter, partite, letti = _raccolta(503, 503, 503, 503)

    # Quattro tentativi per la prima, le altre due richieste del budget vanno avanti.
    assert (partite, letti) == (6, 2)
    assert len(adapter.warnings) == 1


def test_il_budget_finito_non_conta_come_guasto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    adapter, partite, letti = _raccolta(503, 503)

    assert (partite, letti) == (6, 4)
    assert adapter.warnings == []


def test_il_budget_finito_a_meta_ritentativi_tiene_gli_annunci_letti(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _: None)
    adapter, partite, letti = _raccolta(200, 200, 200, 200, 200, 503)

    assert (partite, letti) == (6, 5)
    assert len(adapter.warnings) == 1


@pytest.mark.parametrize(("stati", "richieste"), [((200, 403), 2), ((200, 429, 429, 429, 429), 5)])
def test_un_errore_che_vale_per_ogni_ricerca_non_brucia_il_budget(
    stati: tuple[int, ...], richieste: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chiave rifiutata o quota finita: le ricerche dopo fallirebbero uguali."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    adapter, partite, letti = _raccolta(*stati)

    assert (partite, letti) == (richieste, 1)
    assert len(adapter.warnings) == 1


def test_una_ral_settimanale_non_diventa_mensile() -> None:
    entry = {
        **ANNUNCIO,
        "job_min_salary": 1000,
        "job_max_salary": 1200,
        "job_salary_period": "WEEK",
    }
    job = _to_raw_job(entry, "it")
    assert job is not None
    assert (job.salary_min, job.salary_max, job.salary_period) == (
        52_000,
        62_400,
        SalaryPeriod.YEARLY,
    )


def test_la_spiegazione_del_403_arriva_intera_in_run_error() -> None:
    """``fetch_each`` tagliava a 300 caratteri, prima delle istruzioni per rimediare."""

    def risponde(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="You are not subscribed to this API.")

    settings = Settings(_env_file=None, rapidapi_key="finta")  # type: ignore[call-arg]
    adapter = JSearchAdapter(settings)
    http = HttpClient(rate_limit_per_min=1_000_000)
    with httpx.Client(transport=httpx.MockTransport(risponde)) as finto:
        http._client = finto
        with pytest.raises(SourceError, match="non per account"):
            list(adapter.fetch(SearchQuery(PAROLE, PAESI), http))
