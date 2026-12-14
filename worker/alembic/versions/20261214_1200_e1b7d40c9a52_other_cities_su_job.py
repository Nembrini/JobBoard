"""other_cities su job: le altre sedi della stessa posizione

Revision ID: e1b7d40c9a52
Revises: 9c4a1e6f0b32
Create Date: 2026-12-14 12:00:00.000000+00:00

La stessa azienda pubblica la stessa posizione in piu' citta'. La riga resta
una, con la citta' preferita in ``city``; qui stanno le altre. La migration
aggiunge soltanto, con un default sul database: si puo' applicare prima del
codice che la usa senza rompere quello in esecuzione.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e1b7d40c9a52"
down_revision: Union[str, Sequence[str], None] = "9c4a1e6f0b32"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "job",
        sa.Column(
            "other_cities",
            postgresql.ARRAY(sa.String()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("job", "other_cities")
