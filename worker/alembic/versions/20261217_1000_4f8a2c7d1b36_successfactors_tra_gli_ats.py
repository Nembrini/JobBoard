"""successfactors tra gli ATS

Revision ID: 4f8a2c7d1b36
Revises: 6936fe16a1ee
Create Date: 2026-12-17 10:00:00.000000+00:00

Allarga i CHECK di ``job.ats_type`` e ``board.ats_type`` al valore
``successfactors``. Le colonne enum sono VARCHAR + CHECK, non ENUM nativi: senza
questa migration ``INSERT`` di una board SuccessFactors cade sul vincolo, e
Alembic non lo segnala perche' non autogenera i CHECK.

Solo un allargamento, applicabile mentre il worker di Task Scheduler gira
ancora col codice vecchio dalla cartella principale.

L'elenco e' scritto a mano e non letto da ``AtsType``: una migration resta
congelata a com'era l'enum quel giorno.

La downgrade **fallisce di proposito** se una riga ``job`` o ``board`` ha gia'
``ats_type = 'successfactors'``: il vecchio CHECK la rifiuterebbe, e cancellare
o riscrivere righe in silenzio perderebbe dati. Il messaggio dice cosa fare.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4f8a2c7d1b36"
down_revision: Union[str, Sequence[str], None] = "6936fe16a1ee"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PRIMA = (
    "greenhouse", "lever", "ashby", "workable", "recruitee",
    "smartrecruiters", "workday", "taleo", "other", "unknown",
)  # fmt: skip
# Stesso ordine di ``AtsType``: successfactors sta fra smartrecruiters e workday.
_DOPO = (
    "greenhouse", "lever", "ashby", "workable", "recruitee",
    "smartrecruiters", "successfactors", "workday", "taleo", "other", "unknown",
)  # fmt: skip
_TABELLE = ("job", "board")


def _in(colonna: str, valori: Sequence[str]) -> str:
    return f"{colonna} IN ({', '.join(repr(v) for v in valori)})"


def _sostituisci(valori: Sequence[str]) -> None:
    # Sia ``drop_constraint`` sia ``create_check_constraint`` applicano la naming
    # convention (``ck_%(table_name)s_%(constraint_name)s``): si passa il nome corto,
    # ``ats_type``, e diventa ``ck_job_ats_type`` / ``ck_board_ats_type``. Passare il
    # nome intero lo prefisserebbe due volte (``ck_job_ck_job_ats_type``), lo stesso
    # tranello di ``7a3f5c9e2b41``.
    for tabella in _TABELLE:
        op.drop_constraint("ats_type", tabella, type_="check")
        op.create_check_constraint("ats_type", tabella, _in(f"{tabella}.ats_type", valori))


def upgrade() -> None:
    """Upgrade schema."""
    _sostituisci(_DOPO)


def downgrade() -> None:
    """Downgrade schema."""
    conn = op.get_bind()
    for tabella in _TABELLE:
        n = conn.exec_driver_sql(
            f"SELECT count(*) FROM {tabella} WHERE ats_type = 'successfactors'"
        ).scalar_one()
        if n:
            raise RuntimeError(
                f"{n} righe di {tabella} hanno ats_type = 'successfactors': il vecchio "
                "vincolo le rifiuterebbe. Cancellale o riassegnale a mano "
                "(es. UPDATE ... SET ats_type = 'other') prima di tornare indietro."
            )
    _sostituisci(_PRIMA)
