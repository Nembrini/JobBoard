"""Test della CLI che non richiedono database ne' LLM."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import jobboard.cli as cli
from jobboard.cli import _attivita_pianificata, _force_utf8_output


class _Stream:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def reconfigure(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)


class _StreamWithoutReconfigure:
    """Come gli oggetti con cui pytest sostituisce stdout durante i test."""


def test_output_is_forced_to_utf8(monkeypatch: Any) -> None:
    """Regressione reale: su una console cp1252 il processo terminava.

    Non con un carattere sbagliato: con ``UnicodeEncodeError``. Bastava un nome
    d'azienda fuori dall'Europa occidentale, o un accento combinante uscito dal
    PDF di un CV.
    """
    out, err = _Stream(), _Stream()
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("sys.stderr", err)

    _force_utf8_output()

    assert out.calls == [{"encoding": "utf-8", "errors": "replace"}]
    assert err.calls == [{"encoding": "utf-8", "errors": "replace"}]


def test_a_stream_that_cannot_be_reconfigured_is_left_alone(monkeypatch: Any) -> None:
    """Sotto pytest gli stream non hanno reconfigure: non deve essere un errore."""
    monkeypatch.setattr("sys.stdout", _StreamWithoutReconfigure())
    monkeypatch.setattr("sys.stderr", _StreamWithoutReconfigure())

    _force_utf8_output()  # non deve sollevare


class _EsitoFinto:
    """Come l'oggetto che ``subprocess.run`` restituisce, ridotto a cio' che serve."""

    def __init__(self, stdout: str) -> None:
        self.stdout = stdout


def _attivita(**campi: Any) -> str:
    """Il JSON di un'attivita' sana, con i campi da guastare."""
    sana = {"stato": 3, "vietata": False, "ferma": False, "limite": "PT2H", "esito": 0}
    return json.dumps(sana | campi) + "\r\n"


def _doctor_dice(monkeypatch: Any, capsys: Any, stdout: str) -> str:
    monkeypatch.setattr(cli.platform, "system", lambda: "Windows")
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: _EsitoFinto(stdout))
    monkeypatch.setattr(cli, "_ATTIVITA_SCHEDULATE", (("JobBoard - worker", "consumer"),))
    cli._check_scheduler()
    return " ".join(capsys.readouterr().out.split())


def test_attivita_sana(monkeypatch: Any, capsys: Any) -> None:
    detto = _doctor_dice(monkeypatch, capsys, _attivita())
    assert "Task Scheduler attiva" in detto
    assert "setup-scheduler" not in detto


def test_attivita_disabilitata(monkeypatch: Any, capsys: Any) -> None:
    """Regressione reale: l'attivita' e' rimasta disabilitata un giorno e mezzo senza che
    nessun errore lo dicesse — la coda accettava i task, nessuno li raccoglieva piu'.
    Vedi ``_check_scheduler``."""
    assert "disabilitata" in _doctor_dice(monkeypatch, capsys, _attivita(stato=1))


def test_attivita_assente(monkeypatch: Any, capsys: Any) -> None:
    """Output vuoto: ``Get-ScheduledTask`` non ha trovato l'attivita'."""
    assert "assente" in _doctor_dice(monkeypatch, capsys, "")


@pytest.mark.parametrize(
    ("guasto", "atteso"),
    [
        ({"vietata": True}, "non parte a batteria"),
        ({"ferma": True}, "si ferma se stacchi il cavo"),
        ({"limite": "PT72H"}, "PT72H"),
    ],
)
def test_attivita_con_le_impostazioni_vecchie(
    monkeypatch: Any, capsys: Any, guasto: dict[str, Any], atteso: str
) -> None:
    """Regressione reale: a batteria non partiva niente e doctor diceva «attiva»."""
    detto = _doctor_dice(monkeypatch, capsys, _attivita(**guasto))
    assert atteso in detto
    assert "setup-scheduler" in detto


@pytest.mark.parametrize(
    ("esito", "stato", "segnalato"),
    [
        (1, 3, True),
        (0x80070002, 3, True),
        (0x41303, 3, False),  # mai partita: appena creata, non un guasto
        (0x800710E0, 4, False),  # tick saltato perche' quello prima lavora ancora
    ],
)
def test_ultimo_esito(
    monkeypatch: Any, capsys: Any, esito: int, stato: int, segnalato: bool
) -> None:
    detto = _doctor_dice(monkeypatch, capsys, _attivita(esito=esito, stato=stato))
    assert ("Ultima esecuzione fallita" in detto) is segnalato


def test_attivita_powershell_irraggiungibile(monkeypatch: Any) -> None:
    def _fallisce(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("powershell non trovato")

    monkeypatch.setattr(cli.subprocess, "run", _fallisce)
    assert _attivita_pianificata("JobBoard - worker") is None


def test_attivita_timeout(monkeypatch: Any) -> None:
    def _timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=10)

    monkeypatch.setattr(cli.subprocess, "run", _timeout)
    assert _attivita_pianificata("JobBoard - worker") is None


@pytest.mark.skipif(platform.system() != "Windows", reason="run-hidden.vbs e' solo per Windows")
def test_run_hidden_riporta_il_codice_di_uscita() -> None:
    """Regressione reale: Task Scheduler segnava 0 anche per un comando fallito o assente."""
    vbs = str(Path(__file__).resolve().parents[2] / "run-hidden.vbs")

    def esito(*comando: str) -> int:
        return subprocess.run(["wscript", "//B", vbs, *comando], timeout=30).returncode

    assert esito(sys.executable, "-c", "raise(SystemExit(3))") == 3
    assert esito(sys.executable, "-c", "pass") == 0
    assert esito(r"C:\non\esiste.exe") != 0


def test_check_scheduler_non_interroga_task_scheduler_fuori_da_windows(monkeypatch: Any) -> None:
    """Su Linux/macOS 'schtasks' non esiste: il controllo deve solo saltare, mai fallire."""
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")

    def _non_dovrebbe_essere_chiamata(nome: str) -> Any:
        raise AssertionError("non deve interrogare Task Scheduler fuori da Windows")

    monkeypatch.setattr(cli, "_attivita_pianificata", _non_dovrebbe_essere_chiamata)

    cli._check_scheduler()  # non deve sollevare
