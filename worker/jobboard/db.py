"""Engine e sessioni SQLAlchemy."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings

#: La radice privata con cui Supabase firma i suoi pooler: nel trust store di Windows
#: non c'e'. Stesso certificato di ``web/src/db/supabase-ca.ts``, dove stanno impronta e
#: modo di ricontrollarlo; vale fino al 26 aprile 2031.
CA_SUPABASE = Path(__file__).with_name("supabase-ca.crt")


def argomenti_tls(url: str) -> dict[str, str]:
    """Impone TLS verificato verso Supabase, se l'URL non decide gia' da se'.

    La connection string di Supabase non contiene ``sslmode`` e il default di libpq e'
    ``prefer``: accetta qualunque certificato e, se il server rifiuta TLS, passa in
    chiaro senza dirlo. Un Postgres locale di solito TLS non ce l'ha, e resta com'e'.
    """
    parti = make_url(url)
    host = (parti.host or "").lower()
    if not host.endswith((".supabase.com", ".supabase.co")) or "sslmode" in parti.query:
        return {}
    return {"sslmode": "verify-full", "sslrootcert": str(CA_SUPABASE)}


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    settings = get_settings()
    return create_engine(
        settings.database_url,
        echo=settings.db_echo,
        connect_args=argomenti_tls(settings.database_url),
        # Supabase chiude le connessioni inattive: senza pre_ping la prima query
        # dopo una pausa lunga fallirebbe con "server closed the connection".
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_recycle=1800,
    )


@lru_cache(maxsize=1)
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    """Sessione transazionale: commit se tutto va bene, rollback altrimenti."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
