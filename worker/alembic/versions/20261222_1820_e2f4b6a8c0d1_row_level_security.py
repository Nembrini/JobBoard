"""Row Level Security su tutte le tabelle

Revision ID: e2f4b6a8c0d1
Revises: c5a90d3f17e8
Create Date: 2026-12-22 18:20:00.000000+00:00

Supabase espone lo schema ``public`` con la sua Data API: senza RLS, chi ottiene
la chiave ``anon`` legge tutto, CV, telefono e RAL attesa compresi. Il codice non
usa quell'API.

RLS **senza policy**: nessun ruolo passa, tranne il proprietario delle tabelle —
quello con cui si collegano worker e web — perche' non c'e' ``FORCE``. Se
``DATABASE_URL`` usasse un altro ruolo, leggerebbe tabelle vuote: va controllato
prima di applicare.

Anche ``alembic_version`` sta in ``public``.

Una tabella nuova va abilitata dalla migration che la crea:
``tests/test_migrations.py`` fallisce altrimenti.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e2f4b6a8c0d1"
down_revision: Union[str, Sequence[str], None] = "c5a90d3f17e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Scritto a mano e non letto dai modelli: una migration resta congelata a quel giorno.
_TABELLE = (
    "alembic_version",
    "applicant_info",
    "application",
    "application_event",
    "board",
    "candidate_profile",
    "job",
    "job_requirements",
    "job_source_link",
    "llm_usage_log",
    "match",
    "profile",
    "run",
    "settings",
    "source",
    "task",
    "worker_heartbeat",
)


def upgrade() -> None:
    """Upgrade schema."""
    for tabella in _TABELLE:
        op.execute(f'ALTER TABLE "{tabella}" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    """Downgrade schema."""
    for tabella in _TABELLE:
        op.execute(f'ALTER TABLE "{tabella}" DISABLE ROW LEVEL SECURITY')
