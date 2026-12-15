"""source.config senza board: la pulizia dopo il merge

Revision ID: 6936fe16a1ee
Revises: 2b2b9db1caf9
Create Date: 2026-12-15 13:10:00.000000+00:00

Aggiunta dopo il merge, quando il worker di Task Scheduler gira gia' col codice
che legge la tabella ``board``. Il codice vecchio leggeva ancora
``source.config["boards"]``: applicata prima, gli avrebbe tolto tutte le board
ATS. Per questo non stava nella stessa catena di ``2b2b9db1caf9``.

La downgrade rimette solo le board seguite: il codice vecchio non conosceva la
pausa, e una board in pausa rimessa in ``config`` tornerebbe letta.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "6936fe16a1ee"
down_revision: Union[str, Sequence[str], None] = "2b2b9db1caf9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        """
        UPDATE source SET config = config - 'boards' - 'board_names'
        WHERE adapter IN ('greenhouse', 'lever', 'ashby', 'workable')
        """
    )


def downgrade() -> None:
    """Downgrade schema: rimette in config le board seguite, per il codice vecchio."""
    op.execute(
        """
        UPDATE source AS s
        SET config = s.config
            || jsonb_build_object('boards', b.tokens, 'board_names', b.nomi)
        FROM (
            SELECT ats_type,
                   jsonb_agg(token ORDER BY id) AS tokens,
                   COALESCE(
                       jsonb_object_agg(token, company) FILTER (WHERE company IS NOT NULL),
                       '{}'::jsonb
                   ) AS nomi
            FROM board
            WHERE status = 'followed' AND token IS NOT NULL
            GROUP BY ats_type
        ) AS b
        WHERE s.adapter = b.ats_type
        """
    )
