"""Log su file delle attivita' pianificate, e la loro rilettura da ``jb doctor``.

Task Scheduler lancia il worker senza finestra e conserva solo l'esito dell'ultima
esecuzione: "JobBoard - worker" riparte ogni minuto, quindi un guasto delle 07:05 alle
07:06 e' gia' coperto da uno zero. Senza un file, nessuno puo' sapere che c'e' stato.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import sys
from collections.abc import Sequence
from logging.handlers import RotatingFileHandler
from urllib.parse import quote, quote_plus

from pydantic import SecretStr
from sqlalchemy import make_url

from .config import Settings, get_settings

_FORMATO_DATA = "%Y-%m-%d %H:%M:%S"
_RIGA_ERRORE = re.compile(
    r"^(?P<quando>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (?P<livello>[A-Z]+) +(?P<testo>.*)"
)

#: La riga di un traceback che nomina l'eccezione. Non basta l'ultima: SQLAlchemy chiude i
#: suoi errori con un link, Postgres con ``DETAIL:`` e ``HINT:``.
_RIGA_ECCEZIONE = re.compile(r"[\w.]*[a-z][\w.]*: ")


def _segreti(settings: Settings) -> set[str]:
    """Ogni segreto configurato, anche nella forma codificata che prende in un URL."""
    chiari = [v.get_secret_value() for _, v in settings if isinstance(v, SecretStr)]
    chiari += [settings.adzuna_app_id, make_url(settings.database_url).password or ""]
    return {forma for s in chiari if s for forma in (s, quote(s, safe=""), quote_plus(s))}


class _SenzaSegreti(logging.Formatter):
    """Toglie le chiavi dal testo finito, traceback compreso.

    Sul testo finito e non sugli argomenti: httpx mette l'URL intero nel messaggio
    delle sue eccezioni, e Jooble ha la chiave nel percorso.
    """

    def __init__(self, segreti: set[str]) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s: %(message)s", _FORMATO_DATA)
        self._segreti = segreti

    def format(self, record: logging.LogRecord) -> str:
        testo = super().format(record)
        for segreto in self._segreti:
            testo = testo.replace(segreto, "***")
        return testo


def attivita_in_corso(argomenti: Sequence[str]) -> str | None:
    """Quale attivita' di ``setup-scheduler.cmd`` ha lanciato il comando, se una di loro.

    Un file per ciascuna: su Windows un file aperto da un altro processo non si puo'
    rinominare, e la rotazione fallirebbe quando trigger e worker girano insieme.
    """
    if "--once" in argomenti:
        return "worker"
    if "--scheduled" in argomenti:
        return "backup" if "backup" in argomenti else "trigger"
    return None


def attiva(attivita: str) -> None:
    """Scrive i log del progetto anche in ``data/logs/<attivita>.log``.

    Sul logger ``jobboard`` e non sulla radice: con la radice gia' servita, il
    ``basicConfig`` di ``jb work`` non farebbe piu' nulla.
    """
    settings = get_settings()
    file = settings.data_dir / "logs" / f"{attivita}.log"
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        gestore = RotatingFileHandler(file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    except OSError as exc:
        # Un log che non si apre non deve fermare la raccolta.
        print(f"log su file non disponibile: {exc}", file=sys.stderr)
        return
    gestore.setFormatter(_SenzaSegreti(_segreti(settings)))
    logging.getLogger("jobboard").addHandler(gestore)


def errori_recenti(*, adesso: dt.datetime, ore: int = 24) -> list[tuple[dt.datetime, str, str]]:
    """Gli ``ERROR`` delle ultime ore: quando, in quale file, che cosa.

    Di un traceback tiene la riga dell'ultima eccezione, che e' quella con il motivo.
    """
    errori: list[tuple[dt.datetime, str, str]] = []
    for file in (get_settings().data_dir / "logs").glob("*.log*"):
        aperto = False
        for riga in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if trovata := _RIGA_ERRORE.match(riga):
                quando = dt.datetime.strptime(trovata["quando"], _FORMATO_DATA)
                aperto = trovata["livello"] in ("ERROR", "CRITICAL") and (
                    adesso - quando <= dt.timedelta(hours=ore)
                )
                motivo = trovata["testo"]
                if aperto:
                    errori.append((quando, file.name, motivo))
            elif aperto and _RIGA_ECCEZIONE.match(riga):
                errori[-1] = (quando, file.name, f"{motivo} — {riga}")
    return sorted(errori)
