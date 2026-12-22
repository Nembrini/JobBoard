"""Pydantic e Zod descrivono lo stesso oggetto: i limiti di lunghezza devono coincidere.

Se Zod e' piu' stretto, il worker salva un profilo che la dashboard non apre e
l'editor sparisce; se e' piu' largo, la dashboard salva un profilo che il worker
non rilegge. Qui si leggono i limiti dai file TypeScript e si confrontano con i
modelli, campo per campo.
"""

from __future__ import annotations

import re
from pathlib import Path

import annotated_types
import pytest
from pydantic import AfterValidator, BaseModel

from jobboard.schemas import profile as profilo
from jobboard.schemas.applicant_info import ApplicantInfoBank, ApplicantInfoItem

_LIB = Path(__file__).resolve().parents[2] / "web" / "src" / "lib"

_GEMELLI: list[tuple[str, str, type[BaseModel]]] = [
    ("master-profile.ts", "contactSchema", profilo.Contact),
    ("master-profile.ts", "bulletSchema", profilo.Bullet),
    ("master-profile.ts", "experienceSchema", profilo.Experience),
    ("master-profile.ts", "educationSchema", profilo.Education),
    ("master-profile.ts", "projectSchema", profilo.Project),
    ("master-profile.ts", "certificationSchema", profilo.Certification),
    ("master-profile.ts", "languageSchema", profilo.LanguageSkill),
    ("master-profile.ts", "skillsSchema", profilo.Skills),
    ("master-profile.ts", "masterProfileSchema", profilo.MasterProfile),
    ("applicant-info.ts", "applicantInfoItemSchema", ApplicantInfoItem),
    ("applicant-info.ts", "applicantInfoBankSchema", ApplicantInfoBank),
]

Limiti = tuple[int | None, int | None]


def _limiti_zod(espressione: str, costanti: dict[str, int]) -> Limiti:
    def numero(nome: str) -> int:
        return int(nome) if nome.isdigit() else costanti[nome]

    # Il limite dell'elenco e' l'ultimo `.max` scritto: quello prima e' della voce.
    massimi = re.findall(r"(?:opzionale\(|elenco\(|\.max\()\s*(\w+)", espressione)
    minimi = re.findall(r"\.min\(\s*(\w+)", espressione)
    # `.min(1)` dentro una voce di elenco non e' il minimo dell'elenco.
    return (
        numero(minimi[0]) if minimi and "z.array" not in espressione else None,
        numero(massimi[-1]) if massimi else None,
    )


def _campi_zod(file: str, schema: str) -> dict[str, Limiti]:
    sorgente = (_LIB / file).read_text(encoding="utf-8")
    costanti = {n: int(v) for n, v in re.findall(r"^const (\w+) = (\d+);", sorgente, re.M)}
    blocco = sorgente.split(f"export const {schema} = ", 1)[1]
    blocco = re.split(r"\n(?:export |const |function |/\*\*)|\.(?:superR|r)efine\(", blocco)[0]
    pezzi = re.split(r"^(?: {2}| {4})(\w+):", blocco, flags=re.M)
    campi = dict(zip(pezzi[1::2], pezzi[2::2], strict=True))
    # `id: idSchema`, `role: riga`: il limite sta nella definizione condivisa.
    condivise = dict(re.findall(r"^const (\w+) = (z\..*);$", sorgente, re.M))
    for nome, espressione in campi.items():
        campi[nome] = condivise.get(espressione.strip().rstrip(","), espressione)
    return {nome: _limiti_zod(e, costanti) for nome, e in campi.items()}


def _limiti_pydantic(modello: type[BaseModel], nome: str) -> Limiti:
    minimo = massimo = None
    for vincolo in modello.model_fields[nome].metadata:
        if isinstance(vincolo, annotated_types.MinLen):
            minimo = vincolo.min_length
        elif isinstance(vincolo, annotated_types.MaxLen):
            massimo = vincolo.max_length
        elif isinstance(vincolo, AfterValidator):
            massimo = getattr(vincolo.func, "massimo", massimo)
    return minimo, massimo


@pytest.mark.parametrize(("file", "schema", "modello"), _GEMELLI, ids=[g[1] for g in _GEMELLI])
def test_i_limiti_di_zod_e_pydantic_coincidono(
    file: str, schema: str, modello: type[BaseModel]
) -> None:
    zod = _campi_zod(file, schema)

    assert set(zod) == set(modello.model_fields), "campi presenti da una parte sola"
    assert zod == {nome: _limiti_pydantic(modello, nome) for nome in zod}


# --- i tetti valgono quando il profilo si crea, non quando si rilegge ----------

LUNGO = "x" * (profilo.MAX_TESTO + 1)


@pytest.mark.parametrize(
    "grezzo",
    [
        {"contact": {"full_name": "Ada", "email": LUNGO}},
        {"skills": {"hard": [LUNGO]}},
        {"skills": {"hard": ["x"] * (profilo.MAX_VOCI + 1)}},
        {"education": [{"id": "a", "institution": "I", "degree": "D", "highlights": [LUNGO]}]},
        {"projects": [{"id": LUNGO.replace("x", "a"), "name": "n", "description": "d"}]},
    ],
)
def test_oltre_il_tetto_si_rilegge_ma_non_si_crea(grezzo: dict[str, object]) -> None:
    """Un profilo gia' salvato non deve diventare illeggibile per un limite nuovo."""
    dati = {"contact": {"full_name": "Ada"}, **grezzo}

    profilo.MasterProfile.model_validate(dati)
    with pytest.raises(ValueError, match="oltre il limite"):
        profilo.MasterProfile.model_validate(dati, context=profilo.ALLA_CREAZIONE)


def test_alla_creazione_un_profilo_normale_passa() -> None:
    dati = {"contact": {"full_name": "Ada"}, "skills": {"hard": ["Python"]}}
    profilo.MasterProfile.model_validate(dati, context=profilo.ALLA_CREAZIONE)
