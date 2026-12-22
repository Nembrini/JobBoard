"""Il budget giornaliero di una fonte vale per il giorno, non per la singola run.

Passa da ``ingest()`` vera, con la rete finta e una sessione finta che ricorda solo
cio' che e' stato confermato: e' quello che distingue una chiamata contata da una
persa nel rollback.
"""

from __future__ import annotations

import datetime as dt
import importlib
from typing import Any

import httpx
import pytest

from jobboard.config import Settings
from jobboard.models import Run, Source
from jobboard.models.enums import RunStatus
from jobboard.sources.base import HttpClient, SearchQuery
from jobboard.sources.jsearch import JSearchAdapter

# ``jobboard.pipeline`` riesporta la funzione ``ingest``: per il modulo serve questo.
modulo = importlib.import_module("jobboard.pipeline.ingest")

PAROLE = ("software developer", "backend developer", "fullstack developer")


class Sessione:
    """Le righe ``run`` confermate restano, quelle in sospeso un rollback le butta."""

    def __init__(self) -> None:
        self.righe: list[Run] = []
        self.sospese: list[Run] = []
        self._foto: list[dict[str, Any]] = []

    def add(self, riga: Any) -> None:
        if isinstance(riga, Run):
            self.sospese.append(riga)

    def commit(self) -> None:
        self.righe += self.sospese
        self.sospese = []
        self._foto = [dict(r.__dict__) for r in self.righe]

    def rollback(self) -> None:
        self.sospese = []
        for riga, foto in zip(self.righe, self._foto, strict=True):
            for nome, valore in foto.items():
                if not nome.startswith("_"):
                    setattr(riga, nome, valore)

    def flush(self) -> None: ...

    def execute(self, query: Any) -> None: ...

    def scalars(self, query: Any) -> list[Any]:
        return []

    def scalar(self, query: Any) -> int:
        """La somma di ``api_calls``: i parametri sono la fonte e l'inizio del giorno."""
        parametri = list(query.compile().params.values())
        [inizio] = [v for v in parametri if isinstance(v, dt.datetime)]
        return sum(
            r.api_calls
            for r in [*self.righe, *self.sospese]
            if r.source_id in parametri and (r.finished_at or r.started_at) >= inizio
        )


class Rete:
    def __init__(self, *stati: int | BaseException) -> None:
        self.stati = list(stati)
        self.partite = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.partite += 1
        stato = self.stati.pop(0) if self.stati else 200
        if isinstance(stato, BaseException):
            raise stato
        return httpx.Response(stato, json={"data": {"jobs": []}})


@pytest.fixture
def mondo(monkeypatch: pytest.MonkeyPatch) -> Any:
    fonte = Source(id=1, adapter="jsearch", enabled=True, config={}, daily_call_budget=6)
    fonte.rate_limit_per_min = 1_000_000
    sessione = Sessione()

    def lancia(rete: Rete, *, dry_run: bool = False) -> Any:
        class Finto(HttpClient):
            def __enter__(self) -> HttpClient:
                self._client = httpx.Client(transport=httpx.MockTransport(rete))
                return self

        monkeypatch.setattr(
            JSearchAdapter, "new_client", lambda _: Finto(rate_limit_per_min=1_000_000)
        )
        return modulo.ingest(sessione, dry_run=dry_run)

    criteri = type("Criteri", (), {"provinces": ()})()
    finti: dict[str, Any] = {
        "sync_sources": lambda _: [fonte],
        "build_query": lambda *_, **__: SearchQuery(PAROLE, ("it", "de"), cities=("Milano",)),
        "load_criteria": lambda _: criteri,
        "get_settings": lambda: Settings(_env_file=None, rapidapi_key="finta"),
        "_external_id_noti": lambda *_: {},
        "expire": lambda *_: 0,
        "without_expired": lambda _s, raccolti, *_: raccolti,
        "persist": lambda *_: ({"jsearch": 0}, 0, 0),
    }
    for nome, finto in finti.items():
        monkeypatch.setattr(modulo, nome, finto)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return lancia, sessione, fonte


def _speso(sessione: Sessione) -> int:
    return sum(r.api_calls for r in sessione.righe)


def test_la_seconda_run_del_giorno_non_fa_richieste(mondo: Any) -> None:
    lancia, sessione, _ = mondo
    prima, seconda = Rete(), Rete()
    lancia(prima)
    sessione.commit()
    report = lancia(seconda)

    assert (prima.partite, seconda.partite) == (6, 0)
    # Non interrogata, quindi senza esito: un "ok" a zero chiamate farebbe passare per
    # parziale una raccolta in cui tutte le altre fonti sono cadute.
    assert report.outcomes == []
    assert [(r.api_calls, r.status) for r in sessione.righe] == [(6, RunStatus.OK)]


def test_le_chiamate_restano_contate_se_la_scrittura_viene_annullata(
    mondo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lancia, sessione, _ = mondo

    def esplode(*_: Any) -> Any:
        raise RuntimeError("value too long for type character varying")

    monkeypatch.setattr(modulo, "persist", esplode)
    with pytest.raises(RuntimeError):
        lancia(Rete())
    sessione.rollback()

    [riga] = sessione.righe
    assert (riga.api_calls, riga.status) == (6, RunStatus.FAILED)
    assert riga.error is not None
    ritentativo = Rete()
    with pytest.raises(RuntimeError):
        lancia(ritentativo)
    assert ritentativo.partite == 0


def test_un_processo_ucciso_a_meta_lascia_il_budget_prenotato(mondo: Any) -> None:
    lancia, sessione, _ = mondo
    with pytest.raises(KeyboardInterrupt):
        lancia(Rete(200, KeyboardInterrupt()))
    sessione.rollback()

    dopo = Rete()
    lancia(dopo)
    assert dopo.partite == 0


def test_una_prova_a_vuoto_consuma_il_budget(mondo: Any) -> None:
    lancia, sessione, _ = mondo
    lancia(Rete(), dry_run=True)
    assert _speso(sessione) == 6

    vera = Rete()
    lancia(vera)
    assert vera.partite == 0


def test_dopo_una_run_caduta_resta_solo_il_residuo(mondo: Any) -> None:
    lancia, sessione, _ = mondo
    caduta, poi = Rete(200, 403), Rete()
    lancia(caduta)
    sessione.commit()
    lancia(poi)
    sessione.commit()

    assert (caduta.partite, poi.partite) == (2, 4)
    assert _speso(sessione) == 6


def test_il_budget_e_quello_della_riga_source(mondo: Any) -> None:
    lancia, _, fonte = mondo
    fonte.daily_call_budget = 2
    fonte.config = {"daily_budget": 50}
    rete = Rete()
    lancia(rete)
    assert rete.partite == 2


@pytest.mark.parametrize(
    ("adesso", "inizio"),
    [
        # Le 23:30 UTC sono gia' domani a Roma.
        (dt.datetime(2026, 12, 14, 23, 30), dt.datetime(2026, 12, 14, 23, 0)),
        # Il giorno del cambio d'ora: a mezzanotte vale ancora l'ora solare.
        (dt.datetime(2027, 3, 28, 12, 0), dt.datetime(2027, 3, 27, 23, 0)),
    ],
)
def test_oggi_e_il_giorno_di_roma(adesso: dt.datetime, inizio: dt.datetime) -> None:
    assert modulo._inizio_giorno(adesso.replace(tzinfo=dt.UTC)) == inizio.replace(tzinfo=dt.UTC)


def test_una_fonte_senza_piu_adapter_non_ferma_la_raccolta() -> None:
    """Una riga ``source`` orfana fallisce da sola in ``collect``, non qui."""
    orfana = Source(id=9, adapter="sparita", daily_call_budget=None)
    assert modulo._prenota_chiamate(Sessione(), [orfana], "lotto") == ([orfana], {})
