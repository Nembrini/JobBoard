"""Autofill euristico (Fase 7.3): trova il campo giusto guardando label e attributi.

E' il motore del Tier B — un ATS mai visto prima, senza selettori dedicati — ed
e' anche il ripiego del Tier A per tutto quello che i selettori dedicati non
coprono: le domande personalizzate che ogni azienda aggiunge al form
Greenhouse o Lever non hanno un selettore fisso, per definizione.

Separato da ``browser.py`` apposta: qui non c'e' Playwright, solo testo e
punteggi, cosi' si puo' provare senza aprire un browser. La scansione vera che
produce i :class:`DetectedField` sta in ``browser.py``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from .fields import FieldPlan

FieldKind = Literal["text", "email", "tel", "textarea", "select", "checkbox", "radio", "file"]

#: Dove una maiuscola apre una parola nuova: ``firstName``, ``uploadCV``.
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _parole(testo: str) -> str:
    """``testo`` ridotto a parole separate da uno spazio, senza accenti ne' simboli.

    Il confronto si fa a parole intere e non per sottostringa: "ethnicity"
    contiene "city", e "Milano" finiva nel campo dell'etnia.
    """
    senza_accenti = "".join(
        c for c in unicodedata.normalize("NFKD", testo) if not unicodedata.combining(c)
    )
    return " ".join(re.sub(r"[\W_]+", " ", senza_accenti.casefold()).split())


@dataclass(frozen=True)
class DetectedField:
    """Un campo del form cosi' come lo vede la scansione della pagina.

    ``label`` raccoglie tutto il testo che potrebbe descrivere il campo —
    l'elemento ``<label>`` associato, ``aria-label``, ``placeholder`` — gia'
    unito in una stringa sola: alla ricerca di parole chiave non interessa
    *da dove* viene il testo, solo che ci sia.
    """

    kind: FieldKind
    label: str
    name: str = ""
    element_id: str = ""
    #: Indice progressivo nell'ordine del DOM: a parita' di punteggio vince il
    #: campo che compare prima, perche' e' quasi sempre quello vero — un form
    #: con due caselle "nome" mette la principale in cima e una demografica
    #: (EEO) piu' in basso.
    order: int = 0
    #: Per radio e checkbox ``label`` e' il testo della singola opzione ("Yes"):
    #: la domanda sta altrove, nella ``<legend>`` o nel blocco che le contiene.
    question: str = ""
    #: Il testo delle opzioni di una ``<select>``.
    options: tuple[str, ...] = ()

    def haystack(self) -> str:
        return _pagliaio(self.label, self.name, self.element_id)


def _pagliaio(*testi: str) -> str:
    """I testi in parole, ognuno anche con il camelCase spezzato.

    Tutte e due le forme perche' ``firstName`` va letto "first name", ma
    ``LinkedIn`` deve restare anche "linkedin". Il separatore impedisce che una
    parola chiave si componga a cavallo di due attributi diversi.
    """
    forme = [_parole(f) for t in testi for f in (t, _CAMEL.sub(" ", t))]
    return " | ".join(f" {f} " for f in forme if f)


@dataclass(frozen=True)
class FillAction:
    """Un'istruzione concreta: scrivi ``value`` nel campo ``field``."""

    field: DetectedField
    logical_key: str
    value: str


#: Parole chiave per campo logico, italiano e inglese insieme: i form ATS che
#: un candidato italiano incontra sono quasi sempre in inglese, ma un'azienda
#: italiana su Workable a volte pubblica il form nella propria lingua.
_KEYWORDS: dict[str, tuple[str, ...]] = {
    "first_name": ("first name", "given name", "nome"),
    "last_name": ("last name", "surname", "family name", "cognome"),
    "full_name": ("full name", "your name", "nome e cognome", "nome completo"),
    "email": ("email", "e-mail", "posta elettronica"),
    "phone": ("phone", "mobile", "telefono", "cellulare"),
    "city": ("city", "location", "città", "località"),
    "country": ("country", "paese", "nazione"),
    "linkedin_url": ("linkedin",),
    "github_url": ("github",),
    "portfolio_url": ("portfolio", "website", "personal site", "sito web"),
    "years_of_experience": ("years of experience", "anni di esperienza"),
    "notice_period_days": ("notice period", "preavviso"),
    "available_from": ("available from", "start date", "disponibilità"),
    "salary_expectation": (
        "salary expectation",
        "compensation expectation",
        "expected salary",
        "ral attesa",
        "retribuzione attesa",
    ),
    "how_did_you_hear": ("how did you hear", "referral source", "come ci hai conosciuto"),
}

#: Le domande si'/no, riconosciute dal tema **e** dal verso. Il tema da solo non
#: basta: "can you work without sponsorship?" e "do you need relocation
#: assistance?" parlano della stessa cosa con il significato rovesciato, e la
#: risposta giusta alla domanda sbagliata dichiara il contrario del vero.
_SPONSOR = ("sponsorship", "sponsor", "sponsorizzazione", "visto")
_BISOGNO = (
    *("require", "requires", "need", "needs"),
    *("bisogno", "necessiti", "necessita", "richiedi", "richiede"),
)
_TRASFERIMENTO = (
    *("relocate", "relocating", "relocation"),
    *("trasferirti", "trasferirsi", "trasferirmi", "trasferimento"),
)
_VIAGGI = ("travel", "traveling", "travelling", "viaggiare", "trasferta", "trasferte")
_DISPONIBILE = (
    *("willing", "willingness", "open", "able", "ready", "happy"),
    *("disposto", "disposta", "disponibile", "disponibilità"),
)
_AIUTO = (*_BISOGNO, "assistance", "support", "package", "assistenza", "supporto", "rimborso")
_FUTURO = ("future", "futuro", "futura")
_ADESSO = ("now", "currently", "ora", "adesso", "attualmente", "oggi")

#: Parole che rovesciano una domanda, o ne aggiungono una seconda. Trovarne una
#: non dice quale sia la risposta: dice che non la si puo' sapere da qui.
_ROVESCIA = (
    *("not", "non", "cannot", "can t", "don t", "won t", "aren t", "isn t", "unable", "unwilling"),
    *("without", "senza", "unless", "except", "eligible"),
    *("authorized", "authorised", "authorization", "autorizzato", "autorizzata"),
)

#: Le uniche opzioni che valgono come risposta certa: "Yes, but only in the EU"
#: non e' un si'.
_SI = frozenset({"yes", "y", "si", "true", "vero"})
_NO = frozenset({"no", "n", "false", "falso"})

#: Il campo file del curriculum, riconosciuto per parola chiave e non
#: assegnato per posizione: un form ha quasi sempre anche un campo lettera di
#: presentazione, ed e' un secondo ``input[type=file]`` che non va confuso col
#: primo solo perche' e' il primo della pagina.
RESUME_KEYWORDS: tuple[str, ...] = ("resume", "cv", "curriculum")
COVER_LETTER_KEYWORDS: tuple[str, ...] = ("cover letter", "lettera di presentazione", "motivation")


def _score(field: DetectedField, keywords: tuple[str, ...]) -> int:
    """Quanto bene ``field`` corrisponde alle parole chiave. 0 = nessuna corrispondenza.

    Punteggio grezzo apposta: non serve una classifica fine, solo distinguere
    "corrisponde" da "non corrisponde" e rompere i pareggi con la parola piu'
    lunga trovata, che e' quasi sempre la piu' specifica ("last name" batte
    "name" quando entrambe compaiono nell'attributo).
    """
    return _contiene(field.haystack(), keywords)


def _contiene(pagliaio: str, keywords: tuple[str, ...]) -> int:
    """La lunghezza della parola chiave piu' lunga presente nel pagliaio, o 0."""
    normali = (_parole(k) for k in keywords)
    return max((len(k) for k in normali if k and f" {k} " in pagliaio), default=0)


def _chiavi_chieste(domanda: str) -> set[str]:
    """A quali risposte si'/no corrisponde un "si'" a questa domanda.

    Vuoto se la domanda non e' fra quelle note, o se il verso non e' certo.
    """
    testo = _pagliaio(domanda)
    if _contiene(testo, _ROVESCIA):
        return set()

    chieste: set[str] = set()
    if _contiene(testo, _SPONSOR) and _contiene(testo, _BISOGNO):
        futuro = _contiene(testo, _FUTURO)
        # "Will you require sponsorship?" non dice quando: vale per entrambe.
        if not futuro or _contiene(testo, _ADESSO):
            chieste.add("requires_sponsorship_now")
        if futuro or _contiene(testo, ("will",)):
            chieste.add("requires_sponsorship_future")
    if _contiene(testo, _DISPONIBILE) and not _contiene(testo, _AIUTO):
        if _contiene(testo, _TRASFERIMENTO):
            chieste.add("willing_to_relocate")
        if _contiene(testo, _VIAGGI):
            chieste.add("willing_to_travel")
    return chieste


def _azioni_si_no(detected: list[DetectedField], booleans: dict[str, bool]) -> list[FillAction]:
    """Le risposte si'/no di cui si e' certi. Nel dubbio il campo resta vuoto.

    Un campo vuoto lo vede chi rivede il form; una risposta sbagliata no.
    """

    def risposta(domanda: str) -> tuple[set[str], bool] | None:
        chieste = _chiavi_chieste(domanda)
        # Una domanda puo' chiedere due cose insieme ("now or in the future"):
        # si risponde solo se le risposte sono tutte note e tutte uguali.
        valori = {booleans.get(chiave) for chiave in chieste}
        valore = valori.pop() if len(valori) == 1 else None
        return None if valore is None else (chieste, valore)

    azioni: list[FillAction] = []
    gruppi: dict[tuple[str, str, str], list[DetectedField]] = {}
    for campo in detected:
        if campo.kind == "select":
            trovata = risposta(campo.label or campo.question or campo.name)
            if trovata is None:
                continue
            chieste, valore = trovata
            giuste = [o for o in campo.options if _parole(o) in (_SI if valore else _NO)]
            if len(giuste) == 1:
                azioni += [FillAction(campo, chiave, giuste[0]) for chiave in sorted(chieste)]
        elif campo.kind == "radio" or (
            campo.kind == "checkbox" and _parole(campo.label) in _SI | _NO
        ):
            gruppi.setdefault((campo.kind, campo.name, campo.question), []).append(campo)
        elif campo.kind == "checkbox":
            # Casella singola: l'affermazione e' la sua etichetta. La domanda
            # del blocco vale solo se l'etichetta manca — sotto "disposto a
            # trasferirti?" ci possono essere le caselle "Milano" e "Roma".
            trovata = risposta(campo.label or campo.question or campo.name or campo.element_id)
            if trovata is None or _contiene(_pagliaio(campo.question), _ROVESCIA):
                continue
            chieste, valore = trovata
            testo = "true" if valore else "false"
            azioni += [FillAction(campo, chiave, testo) for chiave in sorted(chieste)]

    for (_kind, nome, domanda), opzioni in gruppi.items():
        trovata = risposta(domanda or nome)
        if trovata is None:
            continue
        chieste, valore = trovata
        scelte = [c for c in opzioni if _parole(c.label) in (_SI if valore else _NO)]
        if len(scelte) == 1:
            azioni += [FillAction(scelte[0], chiave, "true") for chiave in sorted(chieste)]
    return azioni


def match_fields(detected: list[DetectedField], plan: FieldPlan) -> list[FillAction]:
    """Associa ogni campo del piano al campo del form che gli somiglia di piu'.

    Un campo del form usato per una chiave non e' piu' disponibile per le
    altre: senza, "name" finirebbe scritto sia su first_name sia su
    last_name se il form ha un solo campo "Full name" che corrisponde a
    entrambe le liste di parole chiave (capita: "nome" e' contenuto in
    "cognome e nome"). Vince la chiave con il punteggio piu' alto.

    Le domande si'/no vengono prima, cosi' un testo non occupa il loro campo, e
    una stessa domanda puo' comparire sotto due chiavi: vedi
    :func:`_azioni_si_no`.
    """
    azioni = _azioni_si_no(detected, plan.booleans)
    usati_campo = {id(a.field) for a in azioni}

    candidati: list[tuple[int, int, str, DetectedField]] = []
    for chiave, valore in plan.values.items():
        if not valore:
            continue
        parole = _KEYWORDS.get(chiave)
        if parole is None:  # domanda fuori elenco: la chiave e' gia' la label letterale
            parole = (chiave,)
        for campo in detected:
            # Radio e checkbox non ricevono un testo: spuntarne una perche' la
            # sua domanda nomina la citta' e' una risposta a caso.
            if campo.kind in ("file", "radio", "checkbox"):
                continue
            punteggio = _score(campo, parole)
            if punteggio > 0:
                candidati.append((punteggio, -campo.order, chiave, campo))

    # Punteggio decrescente, poi ordine del DOM crescente (il ``-order``
    # sopra lo fa gia' salire in cima a parita' di punteggio).
    candidati.sort(key=lambda c: (c[0], c[1]), reverse=True)

    usati_chiave: set[str] = set()
    for _punteggio, _ordine, chiave, campo in candidati:
        if chiave in usati_chiave or id(campo) in usati_campo:
            continue
        usati_chiave.add(chiave)
        usati_campo.add(id(campo))
        valore = plan.values[chiave]
        azioni.append(FillAction(field=campo, logical_key=chiave, value=valore))

    return azioni


def find_resume_field(detected: list[DetectedField]) -> DetectedField | None:
    """Il campo file su cui caricare il curriculum, se il form ne ha uno."""
    return _find_file_field(detected, RESUME_KEYWORDS)


def find_cover_letter_field(detected: list[DetectedField]) -> DetectedField | None:
    return _find_file_field(detected, COVER_LETTER_KEYWORDS)


def _find_file_field(
    detected: list[DetectedField], keywords: tuple[str, ...]
) -> DetectedField | None:
    candidati = [c for c in detected if c.kind == "file"]
    if not candidati:
        return None
    con_punteggio = [(c, _score(c, keywords)) for c in candidati]
    con_punteggio.sort(key=lambda coppia: (coppia[1], -coppia[0].order), reverse=True)
    migliore, punteggio = con_punteggio[0]
    if punteggio > 0:
        return migliore
    # Nessuna label riconoscibile: se c'e' un solo campo file nel form e' quasi
    # certamente il curriculum, l'unico allegato che ogni form richiede.
    return candidati[0] if len(candidati) == 1 else None
