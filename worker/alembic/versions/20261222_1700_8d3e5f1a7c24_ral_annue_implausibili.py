"""RAL annue implausibili: migliaia da Adzuna Italia, il resto n.d.

Revision ID: 8d3e5f1a7c24
Revises: 4f8a2c7d1b36
Create Date: 2026-12-22 17:00:00.000000+00:00

La raccolta scrive la RAL solo dove quella esistente non e' dichiarata, quindi un
"28 euro all'anno" gia' salvato non si correggerebbe mai da solo.

Applica alle righe vecchie le due regole che il codice applica alle nuove
(``sources/adzuna._da_migliaia`` e ``pipeline/salary._MIN_STATED_YEARLY``): le
soglie sono copiate qui perche' una migration resta congelata a quel giorno.

Va applicata **dopo il merge**: il worker di Task Scheduler gira col codice della
cartella principale, e quello vecchio riempirebbe di nuovo con 725 le righe
appena riportate a n.d.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8d3e5f1a7c24"
down_revision: Union[str, Sequence[str], None] = "4f8a2c7d1b36"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Prima le migliaia: dopo, le stesse righe sarebbero gia' n.d.
    op.execute(
        """
        UPDATE job SET
            salary_min = salary_min * 1000,
            salary_max = salary_max * 1000,
            salary_eur_year_min = salary_eur_year_min * 1000,
            salary_eur_year_max = salary_eur_year_max * 1000
        WHERE salary_is_stated AND salary_period = 'yearly'
          AND country = 'IT' AND salary_currency = 'EUR'
          AND LEAST(salary_min, salary_max) >= 20
          AND GREATEST(salary_min, salary_max) < 100
          AND EXISTS (
              SELECT 1 FROM job_source_link l JOIN source s ON s.id = l.source_id
              WHERE l.job_id = job.id AND s.adapter = 'adzuna'
          )
        """
    )
    op.execute(
        """
        UPDATE job SET
            salary_is_stated = false,
            salary_min = NULL, salary_max = NULL,
            salary_currency = NULL, salary_period = NULL,
            salary_eur_year_min = NULL, salary_eur_year_max = NULL
        WHERE salary_is_stated AND salary_period = 'yearly'
          AND LEAST(salary_min, salary_max) < 3600
        """
    )


def downgrade() -> None:
    """Niente da fare: lo schema non cambia, e i valori tolti erano sbagliati."""
