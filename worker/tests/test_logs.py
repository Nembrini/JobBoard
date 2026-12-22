"""Test del log su file delle attivita' pianificate."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import typer
from pydantic import SecretStr
from typer.testing import CliRunner

import jobboard.cli as cli
import jobboard.logs as logs
from jobboard.config import Settings

_CHIAVE = "chiave+segreta/123"


@pytest.fixture
def cartella(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Una ``data/`` temporanea; alla fine toglie dal logger quello che il test ha aggiunto."""
    finto = Settings(
        _env_file=None,
        data_dir=tmp_path,
        adzuna_app_key=SecretStr(_CHIAVE),
        database_url="postgresql://u:parola-db@localhost/db",
    )
    monkeypatch.setattr(logs, "get_settings", lambda: finto)
    logger = logging.getLogger("jobboard")
    prima = list(logger.handlers)
    yield tmp_path / "logs"
    for h in [h for h in logger.handlers if h not in prima]:
        logger.removeHandler(h)
        h.close()


@pytest.mark.parametrize(
    ("argomenti", "atteso"),
    [
        (["jobboard", "work", "--once"], "worker"),
        (["jobboard", "work", "trigger", "--scheduled"], "trigger"),
        (["jobboard", "backup", "run", "--scheduled"], "backup"),
        (["jobboard", "backup", "run"], None),
        (["jobboard", "work"], None),
    ],
)
def test_solo_le_attivita_pianificate_scrivono_un_log(
    argomenti: list[str], atteso: str | None
) -> None:
    assert logs.attivita_in_corso(argomenti) == atteso


def test_le_chiavi_non_arrivano_nel_file(cartella: Path) -> None:
    """httpx mette l'URL intero nel messaggio dei suoi errori, chiave compresa."""
    logs.attiva("worker")
    try:
        raise RuntimeError("403 per https://x.it/?app_key=chiave%2Bsegreta%2F123&p=parola-db")
    except RuntimeError:
        logging.getLogger("jobboard.prova").exception("fallita con %s", _CHIAVE)

    testo = (cartella / "worker.log").read_text(encoding="utf-8")
    assert "RuntimeError: 403" in testo
    assert "segreta" not in testo
    assert "parola-db" not in testo


def test_un_log_che_non_si_apre_non_ferma_il_lavoro(
    cartella: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cartella.write_text("un file al posto della cartella", encoding="utf-8")
    logs.attiva("worker")  # non deve sollevare


def test_un_eccezione_non_gestita_finisce_nel_log(
    cartella: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Il database irraggiungibile alle 03:00: nessuna finestra, nessun testimone."""
    app = typer.Typer(cls=cli.GruppoConLog)

    @app.command("work")
    def _cade() -> None:
        raise ConnectionError("database giu'")

    @app.command("altro")
    def _altro() -> None: ...

    monkeypatch.setattr("sys.argv", ["jobboard", "work", "--once"])
    monkeypatch.setattr(cli.threading, "Timer", _TimerFinto)
    esito = CliRunner().invoke(app, ["work"])

    assert esito.exit_code == 1
    assert "ConnectionError: database giu'" in (cartella / "worker.log").read_text("utf-8")


class _TimerFinto:
    daemon = False

    def __init__(self, *args: Any) -> None: ...
    def start(self) -> None: ...
    def cancel(self) -> None: ...


def test_errori_recenti(cartella: Path) -> None:
    cartella.mkdir()
    (cartella / "worker.log").write_text(
        "2026-12-20 07:00:00 ERROR   jobboard.queue: vecchio\n"
        "2026-12-22 07:00:00 INFO    jobboard.queue: tutto bene\n"
        "2026-12-22 07:05:00 ERROR   jobboard.queue: task 7 fallito\n"
        "Traceback (most recent call last):\n"
        "ValueError: rotto\n"
        "DETAIL:  riga che non dice il motivo\n"
        "(Background on this error at: https://sqlalche.me/e/20/e3q8)\n"
        "2026-12-22 07:06:00 INFO    jobboard.queue: riprovo\n",
        encoding="utf-8",
    )
    # Il file ruotato conta: la rotazione puo' cadere fra il guasto e chi guarda.
    (cartella / "backup.log.1").write_text(
        "2026-12-22 03:00:00 ERROR   jobboard.cli: disco pieno\n", encoding="utf-8"
    )

    errori = logs.errori_recenti(adesso=dt.datetime(2026, 12, 22, 9, 0))

    assert [quando.hour for quando, _, _ in errori] == [3, 7]
    assert errori[-1][1] == "worker.log"
    assert errori[-1][2] == "jobboard.queue: task 7 fallito — ValueError: rotto"


def test_httpx_non_scrive_gli_url_con_le_chiavi() -> None:
    """A INFO httpx stampa l'URL di ogni richiesta: Adzuna e Jooble ci mettono la chiave."""
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
