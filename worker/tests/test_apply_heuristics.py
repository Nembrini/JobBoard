"""Test dell'autofill euristico (Fase 7.3): nessun browser, solo testo e punteggi."""

from __future__ import annotations

import pytest

from jobboard.apply.fields import FieldPlan
from jobboard.apply.heuristics import DetectedField, find_resume_field, match_fields


def _campo(
    kind: str,
    label: str = "",
    name: str = "",
    element_id: str = "",
    order: int = 0,
    question: str = "",
    options: tuple[str, ...] = (),
) -> DetectedField:
    return DetectedField(
        kind=kind,  # type: ignore[arg-type]
        label=label,
        name=name,
        element_id=element_id,
        order=order,
        question=question,
        options=options,
    )


def _gruppo(domanda: str, *opzioni: str, kind: str = "radio") -> list[DetectedField]:
    return [
        _campo(kind, label=o, name="q1", order=i, question=domanda) for i, o in enumerate(opzioni)
    ]


def test_trova_il_campo_per_label() -> None:
    campi = [_campo("text", label="Email address")]
    piano = FieldPlan(values={"email": "filippo@example.com"})
    azioni = match_fields(campi, piano)
    assert len(azioni) == 1
    assert azioni[0].logical_key == "email"
    assert azioni[0].value == "filippo@example.com"


def test_trova_il_campo_per_attributo_name_quando_manca_la_label() -> None:
    campi = [_campo("tel", name="candidate[phone]")]
    piano = FieldPlan(values={"phone": "+39 333 1234567"})
    azioni = match_fields(campi, piano)
    assert azioni[0].field.name == "candidate[phone]"


def test_last_name_non_ruba_il_campo_di_first_name() -> None:
    """'last name' contiene 'name' ma non deve mai vincere su first_name."""
    campi = [
        _campo("text", label="First Name", order=0),
        _campo("text", label="Last Name", order=1),
    ]
    piano = FieldPlan(values={"first_name": "Filippo", "last_name": "Nembrini"})
    azioni = {a.logical_key: a.field.label for a in match_fields(campi, piano)}
    assert azioni == {"first_name": "First Name", "last_name": "Last Name"}


def test_un_campo_gia_assegnato_non_viene_riusato() -> None:
    """'Nome e cognome' contiene sia 'nome' sia 'cognome': non deve finire assegnato a entrambi."""
    campi = [_campo("text", label="Nome e cognome")]
    piano = FieldPlan(values={"first_name": "Filippo", "last_name": "Nembrini"})
    azioni = match_fields(campi, piano)
    assert len(azioni) == 1


def test_nessuna_corrispondenza_non_produce_azioni() -> None:
    campi = [_campo("text", label="Codice fiscale")]
    piano = FieldPlan(values={"email": "filippo@example.com"})
    assert match_fields(campi, piano) == []


def test_campo_vuoto_nel_piano_viene_ignorato() -> None:
    campi = [_campo("text", label="Phone")]
    piano = FieldPlan(values={"phone": ""})
    assert match_fields(campi, piano) == []


def test_checkbox_booleano_riceve_true_o_false_come_stringa() -> None:
    campi = [_campo("checkbox", label="Willing to relocate")]
    piano = FieldPlan(booleans={"willing_to_relocate": True})
    azioni = match_fields(campi, piano)
    assert azioni[0].value == "true"


def test_a_parita_di_punteggio_vince_il_campo_prima_nel_dom() -> None:
    """Un form con un secondo campo 'nome' demografico più in basso non deve vincere."""
    campi = [
        _campo("text", label="First name", order=0),
        _campo("text", label="Legal first name", order=5),
    ]
    piano = FieldPlan(values={"first_name": "Filippo"})
    azioni = match_fields(campi, piano)
    assert azioni[0].field.order == 0


def test_domanda_extra_si_trova_per_la_sua_stessa_label() -> None:
    campi = [_campo("textarea", label="Perche' vuoi lavorare qui?")]
    piano = FieldPlan(values={"Perche' vuoi lavorare qui?": "Risposta"})
    azioni = match_fields(campi, piano)
    assert azioni[0].value == "Risposta"


def test_trova_il_campo_file_del_curriculum_per_label() -> None:
    campi = [
        _campo("file", label="Cover letter"),
        _campo("file", label="Resume/CV"),
    ]
    trovato = find_resume_field(campi)
    assert trovato is not None
    assert trovato.label == "Resume/CV"


def test_un_solo_campo_file_senza_label_e_comunque_il_curriculum() -> None:
    campi = [_campo("file")]
    assert find_resume_field(campi) is campi[0]


def test_due_campi_file_senza_label_non_si_indovina() -> None:
    campi = [_campo("file"), _campo("file")]
    assert find_resume_field(campi) is None


def test_nessun_campo_file_restituisce_none() -> None:
    assert find_resume_field([_campo("text")]) is None


# --- Parole intere ------------------------------------------------------------


@pytest.mark.parametrize("label", ["Ethnicity", "Capacity", "Relocation"])
def test_una_parola_chiave_dentro_un_altra_parola_non_conta(label: str) -> None:
    """«Milano» finiva in «Ethnicity», che contiene «city»."""
    piano = FieldPlan(values={"city": "Milano"})
    assert match_fields([_campo("text", label=label)], piano) == []


@pytest.mark.parametrize(
    ("name", "chiave"),
    [
        ("job_application[first_name]", "first_name"),
        ("question.phone", "phone"),
        ("firstName", "first_name"),
        ("linkedinUrl", "linkedin_url"),
        ("LinkedIn", "linkedin_url"),
    ],
)
def test_gli_attributi_si_leggono_a_parole(name: str, chiave: str) -> None:
    piano = FieldPlan(values={chiave: "x"})
    assert len(match_fields([_campo("text", name=name)], piano)) == 1


def test_gli_accenti_non_contano() -> None:
    piano = FieldPlan(values={"city": "Milano"})
    assert len(match_fields([_campo("text", label="Citta'")], piano)) == 1


def test_un_testo_non_finisce_mai_su_una_casella_da_spuntare() -> None:
    piano = FieldPlan(values={"city": "Milano"})
    assert match_fields(_gruppo("Preferred city", "Milano", "Roma"), piano) == []


# --- Domande si'/no -----------------------------------------------------------

_TRASFERIRSI = "Are you willing to relocate?"


@pytest.mark.parametrize("kind", ["radio", "checkbox"])
@pytest.mark.parametrize(
    ("opzioni", "risposta", "attesa"),
    [
        (("No", "Yes"), True, "Yes"),
        (("Yes", "No"), False, "No"),
        (("No", "Sì"), True, "Sì"),
        (("false", "true"), True, "true"),
        (("Maybe", "No", "Yes"), True, "Yes"),
    ],
)
def test_si_sceglie_l_opzione_dal_suo_testo(
    kind: str, opzioni: tuple[str, ...], risposta: bool, attesa: str
) -> None:
    """Prendere la prima del gruppo dichiarava «No» a chi aveva scritto «sì»."""
    azioni = match_fields(
        _gruppo(_TRASFERIRSI, *opzioni, kind=kind),
        FieldPlan(booleans={"willing_to_relocate": risposta}),
    )
    assert [(a.field.label, a.value) for a in azioni] == [(attesa, "true")]


@pytest.mark.parametrize(
    "opzioni",
    [
        ("Within Italy", "Anywhere"),
        ("Yes, but only in the EU", "No"),
        ("Yes", "Yes", "No"),
        ("", ""),
    ],
)
def test_senza_un_opzione_certa_il_gruppo_resta_vuoto(opzioni: tuple[str, ...]) -> None:
    piano = FieldPlan(booleans={"willing_to_relocate": True})
    assert match_fields(_gruppo(_TRASFERIRSI, *opzioni), piano) == []


def test_una_select_si_no_riceve_il_testo_dell_opzione() -> None:
    campo = _campo("select", label=_TRASFERIRSI, options=("Select...", "No", "Yes"))
    azioni = match_fields([campo], FieldPlan(booleans={"willing_to_relocate": True}))
    assert [a.value for a in azioni] == ["Yes"]


@pytest.mark.parametrize(
    ("domanda", "chiave", "risposta"),
    [
        ("Can you work in Italy without visa sponsorship?", "requires_sponsorship_now", False),
        ("Are you authorized to work, or need sponsorship?", "requires_sponsorship_now", False),
        ("Do you offer sponsorship to junior staff?", "requires_sponsorship_now", False),
        ("Do you need relocation assistance?", "willing_to_relocate", True),
        ("Are you unwilling to travel?", "willing_to_travel", True),
        ("Hai già visto il nostro sito?", "requires_sponsorship_now", False),
    ],
)
def test_una_domanda_girata_al_contrario_resta_vuota(
    domanda: str, chiave: str, risposta: bool
) -> None:
    """Stesse parole chiave, verso opposto: rispondere sarebbe dichiarare il contrario."""
    piano = FieldPlan(booleans={chiave: risposta})
    assert match_fields(_gruppo(domanda, "Yes", "No"), piano) == []


@pytest.mark.parametrize(
    ("domanda", "ora", "futuro", "attesa"),
    [
        ("Do you currently require sponsorship?", False, True, "No"),
        ("Will you require sponsorship in the future?", False, True, "Yes"),
        ("Will you now or in the future require sponsorship?", False, False, "No"),
        ("Will you now or in the future require sponsorship?", False, True, None),
        ("Will you require sponsorship?", False, True, None),
        ("Avrai bisogno di un visto in futuro?", False, True, "Yes"),
    ],
)
def test_sponsorizzazione_ora_e_in_futuro(
    domanda: str, ora: bool, futuro: bool, attesa: str | None
) -> None:
    piano = FieldPlan(
        booleans={"requires_sponsorship_now": ora, "requires_sponsorship_future": futuro}
    )
    scelte = {a.field.label for a in match_fields(_gruppo(domanda, "Yes", "No"), piano)}
    assert scelte == ({attesa} if attesa else set())


def test_una_domanda_su_due_cose_con_risposte_diverse_resta_vuota() -> None:
    piano = FieldPlan(booleans={"willing_to_relocate": True, "willing_to_travel": False})
    campi = _gruppo("Are you willing to relocate or travel?", "Yes", "No")
    assert match_fields(campi, piano) == []


def test_una_casella_con_un_altra_etichetta_non_eredita_la_domanda() -> None:
    """«Disposto a trasferirti? [ ] Milano [ ] Roma»: sono luoghi, non un sì."""
    piano = FieldPlan(booleans={"willing_to_relocate": True})
    assert match_fields(_gruppo(_TRASFERIRSI, "Milano", "Roma", kind="checkbox"), piano) == []


def test_la_domanda_si_no_non_riceve_un_testo() -> None:
    campo = _campo("select", label="Willing to relocate to our location?", options=("Yes", "No"))
    piano = FieldPlan(values={"city": "Milano"}, booleans={"willing_to_relocate": True})
    assert [a.value for a in match_fields([campo], piano)] == ["Yes"]
