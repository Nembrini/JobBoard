"""Test degli argomenti di connessione: nessun database, nessuna rete."""

from __future__ import annotations

import re
import ssl
from pathlib import Path

import pytest

from jobboard.db import CA_SUPABASE, argomenti_tls

_POOLER = "aws-0-eu-central-1.pooler.supabase.com:5432/postgres"
_CA_DEL_WEB = Path(__file__).resolve().parents[2] / "web" / "src" / "db" / "supabase-ca.ts"


@pytest.mark.parametrize("host", [_POOLER, "db.abc.supabase.co:5432/postgres"])
def test_verso_supabase_il_certificato_si_verifica(host: str) -> None:
    """Senza, libpq usa ``prefer``: accetta qualunque certificato e anche il chiaro."""
    assert argomenti_tls(f"postgresql+psycopg://u:p@{host}") == {
        "sslmode": "verify-full",
        "sslrootcert": str(CA_SUPABASE),
    }


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://postgres:postgres@localhost:5432/jobboard",
        "postgresql+psycopg://u:p@supabase.com.esempio.it/db",
        "postgresql+psycopg://u:p@finto-supabase.com/db",
        # Chi scrive sslmode nell'URL ha deciso lui: non lo si scavalca.
        f"postgresql+psycopg://u:p@{_POOLER}?sslmode=require",
    ],
)
def test_altrove_la_connessione_resta_com_era(url: str) -> None:
    assert argomenti_tls(url) == {}


def test_la_ca_e_la_stessa_del_lato_web_e_si_carica() -> None:
    """Due copie dello stesso certificato: una rotazione deve aggiornarle entrambe."""
    pem = CA_SUPABASE.read_text(encoding="ascii")
    nel_web = re.search(
        r"-----BEGIN.*END CERTIFICATE-----", _CA_DEL_WEB.read_text(encoding="utf-8"), re.S
    )
    assert nel_web is not None
    assert pem.split() == nel_web[0].split()
    assert len(ssl.create_default_context(cafile=str(CA_SUPABASE)).get_ca_certs()) >= 1
