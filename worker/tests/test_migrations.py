"""Test delle migration che non richiedono un database."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from types import ModuleType

import pytest
from alembic.script import ScriptDirectory

from jobboard.pipeline.normalize import canonical_key

_SCRIPT = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))


def _migration(revision: str) -> ModuleType:
    return _SCRIPT.get_revision(revision).module


def test_la_catena_e_lineare() -> None:
    assert len(_SCRIPT.get_heads()) == 1


def _come_postgres(titolo: str, passi: tuple[tuple[str, str], ...]) -> str:
    """Gli stessi passi della migration, con ``re`` al posto di ``regexp_replace``."""
    for pattern, sostituto in passi:
        titolo = re.sub(pattern, sostituto, titolo, flags=re.IGNORECASE)
    titolo = unicodedata.normalize("NFKD", titolo).encode("ascii", "ignore").decode().lower()
    modulo = _migration("c5a90d3f17e8")
    return re.sub(modulo.NON_PAROLA, " ", titolo).strip()


@pytest.mark.parametrize(
    "titolo",
    [
        "C++ Developer",
        "Sviluppatore C#/.NET (Sénior)",
        "C/C++ Embedded Engineer",
        "F# - C# Developer",
        "Developer C++11, Objective-C++",
    ],
)
def test_la_migration_scrive_le_stesse_chiavi_del_codice(titolo: str) -> None:
    """Se divergono, gli annunci C# già noti tornano come nuovi."""
    passi = _migration("c5a90d3f17e8").LINGUAGGI
    atteso = canonical_key("Acme", titolo, "Milano").split("|")[1]
    assert _come_postgres(titolo, passi) == atteso
    assert re.search(_migration("c5a90d3f17e8").HA_UN_LINGUAGGIO, titolo, re.IGNORECASE)
