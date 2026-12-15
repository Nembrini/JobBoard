"""board: le board aziendali escono da source.config

Revision ID: 2b2b9db1caf9
Revises: e1b7d40c9a52
Create Date: 2026-12-15 13:00:00.000000+00:00

Solo aggiunte, applicabile mentre il worker di Task Scheduler gira ancora col
codice vecchio dalla cartella principale:

- crea ``board`` e ci copia le board di ``source.config["boards"]``, con il nome
  di ``config["board_names"]`` dove c'era. ``source.config`` resta com'e': lo
  legge ancora il codice vecchio. Lo pulira' una migration a parte, dopo il merge;
- allarga il CHECK di ``task.task_type`` a ``verify_board``;
- scrive «Sito aziendale» come ``publisher`` dei link gia' raccolti dalle board,
  quello che il codice nuovo scrive da se'. Lo slug della fonte e
  ``external_id`` (``{token}:{id}``) non si toccano: se cambiassero, gli
  annunci gia' visti tornerebbero tutti come nuovi.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "2b2b9db1caf9"
down_revision: Union[str, Sequence[str], None] = "e1b7d40c9a52"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ATS = (
    "greenhouse", "lever", "ashby", "workable", "recruitee",
    "smartrecruiters", "workday", "taleo", "other", "unknown",
)  # fmt: skip
_STATI = ("to_verify", "followed", "pending", "paused", "proposed", "rejected")
_ORIGINI = ("manual", "proposed")
_TASK_PRIMA = ("run_pipeline", "generate_cv", "apply", "reparse_profile", "check_email")
_TASK_DOPO = (*_TASK_PRIMA, "verify_board")


def _in(colonna: str, valori: Sequence[str]) -> str:
    return f"{colonna} IN ({', '.join(repr(v) for v in valori)})"


def _enum(nome: str, valori: Sequence[str]) -> sa.Enum:
    return sa.Enum(*valori, name=nome, native_enum=False, length=32)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "board",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column(
            "ats_type",
            _enum("ats_type", _ATS),
            server_default=sa.text("'unknown'"),
            nullable=False,
        ),
        sa.Column("token", sa.String(length=200), nullable=True),
        sa.Column("company", sa.String(length=300), nullable=True),
        sa.Column(
            "status",
            _enum("board_status", _STATI),
            server_default=sa.text("'to_verify'"),
            nullable=False,
        ),
        sa.Column(
            "origin",
            _enum("board_origin", _ORIGINI),
            server_default=sa.text("'manual'"),
            nullable=False,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("failed_runs", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(_in("ats_type", _ATS), name=op.f("ck_board_ats_type")),
        sa.CheckConstraint(_in("status", _STATI), name=op.f("ck_board_board_status")),
        sa.CheckConstraint(_in("origin", _ORIGINI), name=op.f("ck_board_board_origin")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_board")),
        sa.UniqueConstraint("url", name=op.f("uq_board_url")),
        sa.UniqueConstraint("ats_type", "token", name="uq_board_ats_type_token"),
    )

    # L'URL e' quello pubblico della board: lo stesso che riconosce
    # ``sources.ats.riconosci_board``, cosi' una board incollata di nuovo in
    # dashboard si riconosce come doppione.
    op.execute(
        """
        INSERT INTO board (url, ats_type, token, company, status, origin)
        SELECT
            CASE s.adapter
                WHEN 'greenhouse' THEN 'https://boards.greenhouse.io/'
                WHEN 'lever' THEN 'https://jobs.lever.co/'
                WHEN 'ashby' THEN 'https://jobs.ashbyhq.com/'
                WHEN 'workable' THEN 'https://apply.workable.com/'
            END || t.token,
            s.adapter,
            t.token,
            NULLIF(s.config -> 'board_names' ->> t.token, ''),
            'followed',
            'manual'
        FROM source AS s
        CROSS JOIN LATERAL jsonb_array_elements_text(
            CASE WHEN jsonb_typeof(s.config -> 'boards') = 'array'
                 THEN s.config -> 'boards' ELSE '[]'::jsonb END
        ) AS t(token)
        WHERE s.adapter IN ('greenhouse', 'lever', 'ashby', 'workable')
        ON CONFLICT DO NOTHING
        """
    )

    op.drop_constraint(op.f("ck_task_task_type"), "task", type_="check")
    op.create_check_constraint("task_type", "task", _in("task.task_type", _TASK_DOPO))

    op.execute(
        """
        UPDATE job_source_link AS l
        SET publisher = 'Sito aziendale'
        FROM source AS s
        WHERE l.source_id = s.id
          AND s.adapter IN ('greenhouse', 'lever', 'ashby', 'workable')
          AND l.publisher IS NULL
        """
    )


def downgrade() -> None:
    """Downgrade schema.

    Il ``publisher`` non torna nullo: «Sito aziendale» resta vero anche per il
    codice vecchio, che non lo legge.
    """
    op.execute("DELETE FROM task WHERE task_type = 'verify_board'")
    op.drop_constraint(op.f("ck_task_task_type"), "task", type_="check")
    op.create_check_constraint("task_type", "task", _in("task.task_type", _TASK_PRIMA))
    op.drop_table("board")
