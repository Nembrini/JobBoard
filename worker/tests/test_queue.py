"""Test della coda e del gestore ``run_pipeline``.

Come il resto della suite: nessun database e nessuna rete. Quello che si prova
qui e' la parte che decide *come* un lavoro viene ritentato e *cosa* la
dashboard vede mentre gira — cioe' esattamente le due cose che, sbagliate, non
si notano finche' non costano una run notturna o una barra ferma a meta'.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from jobboard import queue
from jobboard.models import Source, Task
from jobboard.models.base import utcnow
from jobboard.models.enums import RunStatus, TaskStatus, TaskType
from jobboard.pipeline.criteria import MatchCriteria
from jobboard.pipeline.ingest import IngestReport, SourceOutcome, collect
from jobboard.pipeline.match import MatchReport
from jobboard.pipeline.progress import avanza, fascia
from jobboard.queue import HANDLERS, TaskError
from jobboard.sources.base import RawJob, SearchQuery

# --- ritentativi --------------------------------------------------------------


def test_un_errore_normale_e_ritentabile() -> None:
    """Il caso comune: una API che singhiozza deve poter riprovare."""
    assert TaskError("503 dal fornitore").definitivo is False


def test_un_errore_definitivo_dichiara_di_non_voler_riprovare() -> None:
    """La proprieta' che spegne il ritentativo, e che ``_fallisci`` legge.

    Non e' un dettaglio di stile: ``run_pipeline`` rifa' l'intera raccolta a
    ogni presa, e il budget JSearch e' di circa duecento chiamate al mese. Tre
    tentativi su un profilo non confermato — che non cambia da solo fra una
    presa e l'altra — ne brucerebbero il triplo senza cambiare esito.
    """
    errore = TaskError("il profilo non e' stato confermato", definitivo=True)
    assert errore.definitivo is True


def test_i_gestori_registrati_coprono_i_tipi_che_la_dashboard_sa_accodare() -> None:
    """Un tipo senza gestore fallisce con "fase non ancora sviluppata".

    E' il messaggio giusto per ``apply``, che arrivera' in Fase 7. Sarebbe il
    messaggio sbagliato per il bottone "Aggiorna adesso", che la dashboard
    mostra gia': questo test lega le due cose.
    """
    import jobboard.handlers  # noqa: F401  (importarlo e' quello che li registra)

    assert TaskType.RUN_PIPELINE in HANDLERS
    assert TaskType.REPARSE_PROFILE in HANDLERS
    assert TaskType.VERIFY_BOARD in HANDLERS


# --- task orfani e battito -------------------------------------------------------


def test_un_task_appena_preso_non_e_orfano() -> None:
    adesso = utcnow()
    assert not queue._task_e_orfano(adesso, adesso=adesso)


def test_un_task_senza_segni_di_vita_e_orfano() -> None:
    """E' esattamente il task 14 del 1 settembre 2026: nessun processo vivo
    dietro, nessun errore scritto da nessuno."""
    adesso = utcnow()
    assert queue._task_e_orfano(adesso - dt.timedelta(minutes=16), adesso=adesso)


class _Coda:
    """La sessione finta: un task solo, e l'orologio del database."""

    def __init__(self, **patch: Any) -> None:
        base = {
            "id": 7,
            "task_type": TaskType.RUN_PIPELINE,
            "status": TaskStatus.RUNNING,
            "attempts": 1,
            "max_attempts": 3,
            "claimed_at": utcnow() - dt.timedelta(minutes=100),
            "updated_at": utcnow() - dt.timedelta(minutes=100),
        }
        self.task = Task(**{**base, **patch})

    def scalar(self, _query: Any) -> dt.datetime:
        return utcnow()

    def scalars(self, _query: Any) -> Any:
        # Una copia: la lettura dei sospetti e la riga ricontrollata dopo sono
        # due oggetti diversi, come fra due sessioni vere.
        copia = Task(
            id=self.task.id,
            task_type=self.task.task_type,
            status=self.task.status,
            claimed_at=self.task.claimed_at,
            updated_at=self.task.updated_at,
        )
        return SimpleNamespace(all=lambda: [copia])

    def get(self, _modello: Any, _id: int, **_opzioni: Any) -> Task:
        return self.task


@pytest.fixture
def coda(monkeypatch: pytest.MonkeyPatch) -> _Coda:
    finta = _Coda()

    @contextlib.contextmanager
    def scope() -> Iterator[_Coda]:
        yield finta

    monkeypatch.setattr(queue, "session_scope", scope)
    monkeypatch.setattr(queue.time, "sleep", lambda _s: None)
    return finta


def test_un_lavoro_lungo_ma_vivo_non_e_orfano(coda: _Coda) -> None:
    """Preso cento minuti fa e battuto adesso: riprenderlo rifarebbe la raccolta."""
    coda.task.updated_at = utcnow()
    assert queue._task_orfani() == []


def test_un_task_abbandonato_torna_in_coda(coda: _Coda) -> None:
    queue._recupera_orfani()
    assert coda.task.status is TaskStatus.PENDING


def test_un_task_abbandonato_all_ultimo_tentativo_fallisce(coda: _Coda) -> None:
    coda.task.attempts = 3
    queue._recupera_orfani()
    assert coda.task.status is TaskStatus.FAILED
    assert "interrotto" in (coda.task.error or "")


def test_un_task_che_riprende_a_battere_non_si_tocca(
    coda: _Coda, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Il portatile che si risveglia: il segno di vita e' vecchio di ore, ma il
    processo e' ancora li' e ricomincia a battere entro mezzo minuto."""
    attese: list[float] = []

    def risveglio(secondi: float) -> None:
        attese.append(secondi)
        coda.task.updated_at = utcnow()

    monkeypatch.setattr(queue.time, "sleep", risveglio)
    queue._recupera_orfani()
    assert coda.task.status is TaskStatus.RUNNING
    assert sum(attese) > queue.HEARTBEAT_SECONDS


def test_un_task_gia_recuperato_da_un_altro_processo_non_si_tocca(
    coda: _Coda, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        queue.time, "sleep", lambda _s: setattr(coda.task, "status", TaskStatus.DONE)
    )
    queue._recupera_orfani()
    assert coda.task.status is TaskStatus.DONE


@pytest.fixture
def battiti(monkeypatch: pytest.MonkeyPatch, coda: _Coda) -> list[int]:
    """Un battito ogni centesimo di secondo, contato invece che scritto."""
    scritti: list[int] = []
    monkeypatch.setattr(queue, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(queue, "_batti", scritti.append)
    monkeypatch.setattr(queue, "_recupera_orfani", lambda: None)
    monkeypatch.setattr(
        queue, "claim", lambda *_a: queue.Contesto(7, TaskType.CHECK_EMAIL, {}, 1, 3)
    )
    return scritti


def _aspetta(condizione: Callable[[], bool]) -> None:
    scadenza = time.monotonic() + 5
    while not condizione():
        assert time.monotonic() < scadenza, "il battito non arriva"
        threading.Event().wait(0.005)


@pytest.mark.parametrize("esito", [None, RuntimeError("rotto")])
def test_il_battito_continua_durante_il_lavoro_e_finisce_con_lui(
    esito: Exception | None,
    battiti: list[int],
    coda: _Coda,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Il gestore non chiama mai ``avanza``: e' una chiamata LLM da dieci minuti."""

    def gestore(_ctx: queue.Contesto) -> dict[str, Any]:
        _aspetta(lambda: len(battiti) >= 3)
        if esito:
            raise esito
        return {}

    monkeypatch.setitem(HANDLERS, TaskType.CHECK_EMAIL, gestore)
    assert queue.run_once()
    assert set(battiti) == {7}
    assert not [t for t in threading.enumerate() if t.name.startswith("battito")]
    assert coda.task.status is (TaskStatus.PENDING if esito else TaskStatus.DONE)


def test_un_battito_non_scritto_non_ferma_ne_il_lavoro_ne_i_successivi(
    battiti: list[int], coda: _Coda, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cade(task_id: int) -> None:
        battiti.append(task_id)
        raise OSError("database irraggiungibile")

    monkeypatch.setattr(queue, "_batti", cade)

    def gestore(_ctx: queue.Contesto) -> dict[str, Any]:
        _aspetta(lambda: len(battiti) >= 2)
        return {}

    monkeypatch.setitem(HANDLERS, TaskType.CHECK_EMAIL, gestore)
    queue.run_once()
    assert coda.task.status is TaskStatus.DONE


def test_il_battito_tocca_il_worker_e_il_task(coda: _Coda, monkeypatch: pytest.MonkeyPatch) -> None:
    """Le due scritture insieme: la prima accende il pallino in dashboard, la
    seconda e' quella da cui si misura l'abbandono."""
    eseguite: list[str] = []
    monkeypatch.setattr(coda, "execute", lambda q: eseguite.append(str(q)), raising=False)
    monkeypatch.setattr(queue, "heartbeat", lambda _s: eseguite.append("worker"))
    queue._batti(7)
    assert eseguite[0] == "worker"
    assert "UPDATE task SET updated_at=now()" in eseguite[1]
    # Un battito in ritardo non deve toccare un task gia' concluso.
    assert "task.status = " in eseguite[1]


# --- avanzamento --------------------------------------------------------------


def test_senza_ascoltatori_l_avanzamento_non_costa_niente() -> None:
    """La pipeline da riga di comando passa ``None`` e non deve inciampare."""
    avanza(None, 50, "a meta'")
    assert fascia(None, 0, 50) is None


def test_una_fascia_comprime_gli_estremi_senza_spostarli() -> None:
    visti: list[int] = []
    scalato = fascia(lambda p, _m: visti.append(p), 20, 60)
    assert scalato is not None

    for percentuale in (0, 50, 100):
        scalato(percentuale, "")

    assert visti == [20, 40, 60]


def test_la_percentuale_di_una_run_completa_non_torna_mai_indietro() -> None:
    """La regressione che ``fascia`` esiste per impedire.

    ``run_pipeline`` esegue due pipeline che contano ognuna da 0 a 100. Passate
    tali e quali alla barra, questa arriverebbe in fondo a meta' lavoro e
    ripartirebbe da zero: da fuori e' indistinguibile da un task ripreso da capo
    dopo un errore.
    """
    visti: list[int] = []
    sink = visti.append

    raccolta = fascia(lambda p, _m: sink(p), 2, 55)
    matching = fascia(lambda p, _m: sink(p), 57, 100)
    assert raccolta is not None and matching is not None

    # Le percentuali che le due pipeline emettono davvero, nel loro ordine.
    for percentuale in (0, 11, 22, 33, 44, 85, 90, 100):
        raccolta(percentuale, "")
    for percentuale in (5, 20, 35, 48, 62, 76, 90, 100):
        matching(percentuale, "")

    assert visti == sorted(visti)
    assert visti[0] >= 0 and visti[-1] == 100


# --- raccolta: chi sta rispondendo -------------------------------------------


class _ClientFinto:
    calls = 2

    def __enter__(self) -> _ClientFinto:
        return self

    def __exit__(self, *_esc: object) -> None:
        return None


class _AdapterFinto:
    """Il minimo che ``collect`` chiama su un adapter."""

    def __init__(self, _settings: Any, _config: Any, rate_limit_per_min: int = 30) -> None:
        pass

    def missing_settings(self) -> list[str]:
        return []

    def new_client(self) -> _ClientFinto:
        return _ClientFinto()

    def fetch(self, _query: SearchQuery, _http: _ClientFinto) -> list[RawJob]:
        return [
            RawJob(
                source="finta",
                external_id="1",
                title="Backend Developer",
                company="Acme Srl",
                url="https://example.com/1",
            )
        ]


def _fonte(slug: str) -> Source:
    return Source(adapter=slug, display_name=slug, enabled=True, config={})


def test_la_raccolta_annuncia_la_fonte_prima_di_interrogarla(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Il messaggio deve dire su chi si e' fermi, non chi e' gia' finito.

    Una fonte che non risponde tiene il turno per tutto il timeout: se il nome
    comparisse *dopo* la chiamata, la dashboard mostrerebbe per venti secondi il
    nome della fonte precedente, cioe' l'unica che di sicuro non e' il problema.
    """
    monkeypatch.setattr("jobboard.pipeline.ingest.get_adapter_class", lambda _slug: _AdapterFinto)

    messaggi: list[str] = []
    collect(
        [_fonte("adzuna"), _fonte("jooble")],
        SearchQuery(keywords=("backend",)),
        progress=lambda _p, m: messaggi.append(m),
    )

    assert messaggi == ["adzuna (1/2)", "jooble (2/2)"]


# --- riepilogo di fine run ----------------------------------------------------


def _raccolta(**overrides: Any) -> IngestReport:
    report = IngestReport(batch_id="b", query=SearchQuery(keywords=("backend",)), dry_run=False)
    report.outcomes = [
        SourceOutcome(slug="adzuna", status=RunStatus.OK, fetched=40, api_calls=6),
        SourceOutcome(slug="jooble", status=RunStatus.FAILED, error="timeout"),
    ]
    report.persisted_new = 12
    report.persisted_updated = 28
    for chiave, valore in overrides.items():
        setattr(report, chiave, valore)
    return report


def test_il_riepilogo_nomina_le_fonti_cadute() -> None:
    """Dire "parziale" senza dire quale manda a confrontare due elenchi a occhio."""
    from jobboard.handlers import _riepilogo

    riepilogo = _riepilogo(
        _raccolta(),
        MatchReport(criteria=MatchCriteria()),
        soglia=65,
        notifica_annunci=0,
        notifica_errore=None,
        controllo_email=None,
        errore_email=None,
    )

    assert riepilogo["fonti_fallite"] == ["jooble"]
    assert riepilogo["annunci_nuovi"] == 12
    assert riepilogo["chiamate_api"] == 6
    assert riepilogo["soglia"] == 65
    assert riepilogo["notifica_annunci"] == 0
    assert riepilogo["notifica_errore"] is None


def test_una_raccolta_con_una_fonte_caduta_resta_parziale_non_fallita() -> None:
    """Otto fonti su nove sono una run utile, non una run fallita.

    E' la regola che tiene in piedi la run notturna: senza, basterebbe una API
    di terzi giu' per non avere annunci nuovi quella mattina.
    """
    assert _raccolta().status is RunStatus.PARTIAL
