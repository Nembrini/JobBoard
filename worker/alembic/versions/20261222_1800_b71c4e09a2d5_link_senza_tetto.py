"""I link degli annunci diventano Text

Revision ID: b71c4e09a2d5
Revises: 8d3e5f1a7c24
Create Date: 2026-12-22 18:00:00.000000+00:00

Un link JSearch di 1141 caratteri non entrava nella colonna da 1024, e l'INSERT
rifiutato annullava l'intera raccolta. Un link non si taglia.

``VARCHAR`` -> ``TEXT`` non riscrive la tabella e il codice vecchio continua a
funzionare: si puo' applicare prima o dopo il merge.

Il downgrade fallisce se nel frattempo e' entrato un link piu' lungo di 1024: e'
voluto, tagliarlo lo romperebbe senza dirlo.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b71c4e09a2d5"
down_revision: Union[str, Sequence[str], None] = "8d3e5f1a7c24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_LINK = (("job", "url", False), ("job", "apply_url", True), ("job_source_link", "url", False))


def upgrade() -> None:
    """Upgrade schema."""
    for tabella, colonna, nullabile in _LINK:
        op.alter_column(
            tabella,
            colonna,
            existing_type=sa.String(length=1024),
            type_=sa.Text(),
            existing_nullable=nullabile,
        )


def downgrade() -> None:
    """Downgrade schema."""
    for tabella, colonna, nullabile in _LINK:
        op.alter_column(
            tabella,
            colonna,
            existing_type=sa.Text(),
            type_=sa.String(length=1024),
            existing_nullable=nullabile,
        )
