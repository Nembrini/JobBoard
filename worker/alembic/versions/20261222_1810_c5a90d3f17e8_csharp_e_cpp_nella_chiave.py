"""C#, C++ e F# scritti per esteso nella chiave canonica

Revision ID: c5a90d3f17e8
Revises: b71c4e09a2d5
Create Date: 2026-12-22 18:10:00.000000+00:00

"C# Developer" e "C++ Developer" avevano la stessa chiave, ``c developer``. Il
codice ora scrive ``csharp`` e ``cpp`` (``pipeline/text.spell_languages``): senza
riscrivere le righe gia' salvate, lo stesso annuncio visto da un'altra fonte non
le riconoscerebbe e tornerebbe come nuovo.

Si ricalcola dal titolo il solo pezzo di mezzo della chiave, con gli stessi passi
di ``normalize_key``, copiati qui perche' una migration resta congelata a quel
giorno. Le chiavi ridotte a un hash hanno due pezzi invece di tre e restano
fuori.

Va applicata **dopo il merge**: il codice vecchio riscriverebbe la chiave vecchia
al primo giro di raccolta.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5a90d3f17e8"
down_revision: Union[str, Sequence[str], None] = "b71c4e09a2d5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: ``(cercato, sostituto)``, senza badare a maiuscole.
LINGUAGGI = (
    (r"(^|[^a-z0-9])c\+\+", r"\1cpp"),
    (r"(^|[^a-z0-9])([cf])#", r"\1\2sharp"),
)
#: Solo le righe che hanno almeno uno dei tre nel titolo.
HA_UN_LINGUAGGIO = r"(^|[^a-z0-9])(c\+\+|[cf]#)"
#: Cio' che ``normalize_key`` riduce a uno spazio.
NON_PAROLA = r"[^a-z0-9_'-]+"


def _sql(valore: str) -> str:
    return "'" + valore.replace("'", "''") + "'"


def _riscrivi(passi: tuple[tuple[str, str], ...]) -> None:
    titolo = "title"
    for cercato, sostituto in passi:
        titolo = f"regexp_replace({titolo}, {_sql(cercato)}, {_sql(sostituto)}, 'gi')"
    # Accenti via come in Python: scomposti, poi si scarta tutto il non ASCII.
    ascii_ = f"regexp_replace(normalize({titolo}, NFKD), '[^\\x01-\\x7f]', '', 'g')"
    chiave = f"btrim(regexp_replace(lower({ascii_}), {_sql(NON_PAROLA)}, ' ', 'g'))"
    op.execute(
        f"""
        UPDATE job SET canonical_key =
            split_part(canonical_key, '|', 1) || '|' || {chiave}
            || '|' || split_part(canonical_key, '|', 3)
        WHERE title ~* {_sql(HA_UN_LINGUAGGIO)}
          AND array_length(string_to_array(canonical_key, '|'), 1) = 3
          AND length(canonical_key) < 550
        """
    )


def upgrade() -> None:
    """Upgrade schema."""
    _riscrivi(LINGUAGGI)


def downgrade() -> None:
    """Le chiavi di prima: lo stesso calcolo, senza scrivere per esteso."""
    _riscrivi(())
