"""Test delle migration che non richiedono un database."""

from __future__ import annotations

import io
import re
import unicodedata
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from jobboard.models import Base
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


# --- Row Level Security -------------------------------------------------------


def _sql_dell_intera_catena() -> str:
    """L'SQL che Alembic manderebbe su un database vuoto, senza connettersi."""
    uscita = io.StringIO()
    contesto = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": uscita, "target_metadata": Base.metadata},
    )
    with Operations.context(contesto):
        for script in reversed(list(_SCRIPT.walk_revisions())):
            script.module.upgrade()
    return uscita.getvalue()


def test_ogni_tabella_ha_la_row_level_security() -> None:
    """Senza, con la Data API di Supabase accesa la chiave ``anon`` legge tutto.

    Una tabella nuova senza RLS fa fallire questo test: la migration che la crea
    deve abilitarla.
    """
    sql = _sql_dell_intera_catena()
    abilitate = set(re.findall(r'ALTER TABLE "?(\w+)"? ENABLE ROW LEVEL SECURITY', sql))

    assert set(Base.metadata.tables) | {"alembic_version"} <= abilitate
    # Il proprietario, cioè worker e web, deve continuare a passare.
    assert "FORCE ROW LEVEL SECURITY" not in sql
