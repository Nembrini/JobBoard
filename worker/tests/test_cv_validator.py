"""I due errori opposti del validatore, in tabella.

Da una parte le invenzioni che passavano, dall'altra i CV giusti che venivano
bloccati. Stanno nello stesso file perche' ogni regola allargata per prendere una
delle prime rischia di creare uno dei secondi: una riga nuova in una tabella va
sempre provata contro l'altra.

Ogni riga e' «testo del profilo → testo del CV», e la fonte di un bullet e'
soltanto il suo bullet di partenza.
"""

from __future__ import annotations

import copy
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from jobboard.ai.validator import Violazione, feedback, numeri, validate
from jobboard.cv.fit import fit_to_one_page
from jobboard.cv.generate import GenerationError, generate
from jobboard.schemas import ApplicantInfoBank, MasterProfile
from tests.conftest_cv import CV_ONESTO, PROFILO_GREZZO, ProviderFinto, annuncio, cv, profilo
from tests.test_cv_generate import _cv_lunghissimo

FATTURE = "Progettato un servizio di fatturazione in Python, da sei ore a venti minuti."
SEMPLICE = "Progettato un servizio di fatturazione in Python."


def _profilo(**patch: Any) -> MasterProfile:
    return MasterProfile.model_validate({**copy.deepcopy(PROFILO_GREZZO), **patch})


def _bullet(fonte: str, testo: str, tecnologie: tuple[str, ...] = ()) -> list[Violazione]:
    """Valida un CV con un solo bullet, la cui fonte e' ``fonte``."""
    grezzo = copy.deepcopy(PROFILO_GREZZO)
    grezzo["experiences"][0]["bullets"] = [{"id": "acme-be-1", "text": fonte}]
    generato = cv(
        summary="Backend developer.",
        experience=[{"id": "acme-be", "bullets": [{"source_id": "acme-be-1", "text": testo}]}],
    )
    return validate(generato, MasterProfile.model_validate(grezzo), tecnologie_annuncio=tecnologie)


# --- quantita': le invenzioni -------------------------------------------------


@pytest.mark.parametrize(
    ("fonte", "testo"),
    [
        # Ordini di grandezza, senza nemmeno una cifra.
        (FATTURE, "Designed a billing service used by millions of users."),
        (FATTURE, "Designed a billing service for a million users."),
        (FATTURE, "Designed a multi-million euro billing service."),
        (FATTURE, "Designed a billing service for dozens of clients."),
        (FATTURE, "Gestito un servizio per centinaia di clienti."),
        (FATTURE, "Gestito un servizio per un centinaio di clienti."),
        (FATTURE, "Abrechnungsdienst für Tausende Kunden entwickelt."),
        (FATTURE, "Service de facturation pour des milliers de clients."),
        (FATTURE, "Servicio de facturación para miles de clientes."),
        # Una quantita' vera gonfiata, o resa piu' precisa di com'era.
        ("Servizio usato da cento clienti in Italia.", "Served hundreds of customers."),
        ("Servizio usato da centinaia di clienti.", "Served 500 customers."),
        # Numeri a lettere: composti, col trattino, in tutte e cinque le lingue.
        (FATTURE, "Led a ten-person team building the billing service."),
        (FATTURE, "Gestito un servizio usato da duecento clienti."),
        (FATTURE, "Gestito un servizio usato da duemilacinquecento clienti."),
        (FATTURE, "Abrechnungsdienst entwickelt, Kosten um dreißig Prozent gesenkt."),
        (FATTURE, "Service de facturation, coûts réduits de trente pour cent."),
        (FATTURE, "Servicio de facturación, costes reducidos un treinta por ciento."),
        # Fattori.
        (FATTURE, "Designed a billing service, doubling throughput."),
        (FATTURE, "Designed a billing service, halving costs."),
        (FATTURE, "Progettato un servizio che ha raddoppiato la capacità."),
        (FATTURE, "Progettato un servizio che ha ridotto i costi della metà."),
        (FATTURE, "Designed a billing service with a tenfold speedup."),
        (FATTURE, "Vendite portate al doppio."),
        (FATTURE, "Reduced processing time by an order of magnitude."),
        # Frazioni e quantita' che non sembrano numeri.
        (FATTURE, "Cut processing costs by a third."),
        (FATTURE, "Ridotti i costi di un quarto."),
        (FATTURE, "Gestito un servizio per un paio di clienti."),
        (FATTURE, "Gestito un servizio per una trentina di clienti."),
        # Il numero c'e', ma nella fonte misura un'altra cosa.
        (FATTURE, "Designed a billing service, cutting costs by 20%."),
        (FATTURE, "Designed a billing service, 6x faster."),
        (FATTURE, "Cut processing from 20 hours to 6 minutes."),
        ("Portata la copertura dei test all'80%.", "Wrote tests for 80 services."),
        ("Portata la copertura dei test al 100%.", "Doubled the test coverage."),
        # Un articolo davanti a un'unita' di tempo e' un numero.
        (FATTURE, "Delivered the billing service in one week."),
        (FATTURE, "Rilasciato il servizio di fatturazione in una settimana."),
        (SEMPLICE, "Progettato un servizio di fatturazione con assistenza h24."),
        ("Letta una coppia chiave-valore dal file.", "Built the reader in a two-person team."),
    ],
)
def test_una_quantita_inventata_blocca(fonte: str, testo: str) -> None:
    assert [v.regola for v in _bullet(fonte, testo)] == ["cifra-inventata"]


# --- quantita': i CV giusti ---------------------------------------------------


@pytest.mark.parametrize(
    ("fonte", "testo"),
    [
        # L'articolo non e' il numero uno.
        (SEMPLICE, "Progettata una piattaforma di fatturazione in Python."),
        (SEMPLICE, "Realizzato uno dei servizi centrali di fatturazione."),
        (SEMPLICE, "Built one of the core billing services."),
        (SEMPLICE, "Diseñada una plataforma de facturación en Python."),
        (SEMPLICE, "Eine Plattform für die Abrechnung entwickelt."),
        (SEMPLICE, "Conçu une plateforme de facturation."),
        (SEMPLICE, "Progettato un secondo servizio di fatturazione."),
        # Sigle con una cifra dentro.
        ("Rilasciato il servizio su infrastruttura AWS.", "Deployed on AWS EC2 and S3."),
        ("Sviluppata l'interfaccia web del portale.", "Built the portal UI in HTML5 and CSS3."),
        ("Autenticazione con OAuth2 per il portale.", "Implemented OAuth 2.0 login."),
        # Parole che in un'altra lingua sono numeri.
        ("Ridotti gli errori dovuti a timeout.", "Reduced errors due to timeouts."),
        ("Mitigati attacchi al servizio pubblico.", "Mitigated DoS attacks on the service."),
        ("Migrato il database senza interruzioni.", "Migrated the database with zero downtime."),
        ("Sviluppata la contabilità in Python.", "Built double-entry bookkeeping in Python."),
        # La stessa quantita' scritta in due modi.
        ("Servizio usato da duecento clienti.", "Served 200 customers."),
        ("Servizio usato da 200 clienti.", "Servizio usato da duecento clienti."),
        ("Servizio usato da un milione di utenti.", "Served 1M users."),
        ("Servizio usato da un milione di utenti.", "Served one million users."),
        ("Servizio usato da duemila utenti in Italia.", "Served 2,000 users."),
        ("Servizio usato da duemilacinquecento utenti.", "Served 2.5k users."),
        ("Gestite 40.000 righe di codice.", "Géré 40 000 lignes de code."),
        ("Gestite quarantamila righe di codice.", "Managed forty thousand lines of code."),
        ("Ridotti i costi del venticinque percento.", "Cut costs by twenty five percent."),
        ("Ridotti i costi del 25 per cento.", "Cut costs by twenty-five per cent."),
        ("Ridotti i costi del 45%.", "Costes reducidos un cuarenta y cinco por ciento."),
        ("Ridotti i costi del 95%.", "Coûts réduits de quatre-vingt-quinze pour cent."),
        ("Ridotti i costi del 35%.", "Kosten um fünfunddreißig Prozent gesenkt."),
        ("Servizio per 250 clienti.", "Served two hundred and fifty customers."),
        ("Coordinato un team di dieci persone.", "Led a ten-person team."),
        ("Servizio per centinaia di clienti.", "Served hundreds of customers."),
        ("Servizio per decine di clienti.", "Served dozens of customers."),
        ("Servizio per 3 milioni di utenti.", "Served millions of users."),
        ("Servizio per centinaia di migliaia di utenti.", "Served hundreds of thousands of users."),
        ("Migrate un milione e mezzo di righe.", "Migrated 1.5 million rows."),
        ("Progetto durato due anni e mezzo.", "Two and a half years on the project."),
        ("Job notturno da un'ora e mezza.", "Nightly job of 1.5 hours."),
        ("Ridotti i costi di un terzo.", "Cut costs by a third."),
        ("Ridotti i costi del 25%.", "Cut costs by a quarter."),
        ("Integrati servizi esterni.", "Integrated a third service from a third party."),
        ("Servizio per una ventina di clienti.", "Served around 20 customers."),
        # La percentuale di un intervallo vale per i due estremi.
        ("Copertura dal quaranta all'ottanta percento.", "Raised coverage from 40% to 80%."),
        ("Copertura portata dal 40% all'80%.", "Raised coverage from 40 to 80 percent."),
        ("Ciclo ridotto da sei a quattro ore.", "Cut the cycle from 6 hours to 4 hours."),
        # Fattori: stesso fatto, altra forma.
        ("Raddoppiata la capacità del servizio.", "Doubled the service throughput."),
        ("Raddoppiata la capacità del servizio.", "Made the service 2x faster."),
        ("Dimezzati i tempi di risposta.", "Cut response times by 50%."),
        ("Tempi di risposta ridotti del 50%.", "Halved response times."),
        ("Copertura dal quaranta all'ottanta percento.", "Doubled test coverage, 40% to 80%."),
        ("Build ridotta da 12 a 4 minuti.", "Made builds 3x faster."),
        ("Rilasci tre volte a settimana.", "Released 3 times a week."),
        ("Rilasci in un giorno invece di una settimana.", "Released in 1 day, not one week."),
        # "H24" e' un numero scritto come una sigla, "in coppia" sono due persone.
        ("Garantita l'assistenza h24 ai clienti.", "Provided 24-hour customer support."),
        ("Garantita l'assistenza 24 ore su 24.", "Garantita l'assistenza H24."),
        ("Sviluppo in coppia del servizio.", "Built the service in a two-person team."),
        ("Practised pair programming on the service.", "Sviluppo in coppia del servizio."),
    ],
)
def test_una_quantita_vera_passa(fonte: str, testo: str) -> None:
    assert [str(v) for v in _bullet(fonte, testo)] == []


@pytest.mark.parametrize(
    ("testo", "atteso"),
    [
        ("duecento clienti", {200}),
        ("un milione di utenti", {1_000_000}),
        ("2 billion rows", {2_000_000_000}),
        ("five hundred", {500}),
        ("centoventotto", {128}),
        ("40 000 lignes", {40_000}),
        ("vingt et un", {21}),
        ("zweihundertfünfzig", {250}),
        ("mille deux cents", {1200}),
        ("OAuth2, EC2, S3, B2", set()),
        ("una piattaforma", set()),
    ],
)
def test_estrazione_dei_numeri_composti(testo: str, atteso: set[float]) -> None:
    assert numeri(testo) == {float(v) for v in atteso}


def test_la_versione_di_una_tecnologia_dichiarata_non_e_una_cifra_inventata() -> None:
    dichiarate = _profilo(skills={"hard": ["Java 17", "Python"], "soft": ["Lavoro in team"]})
    assert validate(cv(summary="Backend developer in Java 17."), dichiarate) == []
    assert validate(cv(summary="Java 17 developer, 17 years."), dichiarate) != []


# --- anni di esperienza -------------------------------------------------------


def _carriera(*periodi: tuple[str, str | None]) -> MasterProfile:
    """Un profilo senza altri numeri che le date delle esperienze."""
    return _profilo(
        education=[],
        experiences=[
            {
                "id": f"lavoro-{i}",
                "company": "Acme",
                "role": "Developer",
                "start": inizio,
                "end": fine,
                "bullets": [],
            }
            for i, (inizio, fine) in enumerate(periodi)
        ],
    )


#: La prima esperienza di `_carriera`, senza bullet: qui si guarda il summary.
SOLO_SUMMARY = [{"id": "lavoro-0", "bullets": []}]

#: 16 mesi piu' 36, senza sovrapposizioni: quattro anni e quattro mesi.
QUATTRO_ANNI = (("2020-09", "2021-12"), ("2022-01", "2024-12"))


@pytest.mark.parametrize(
    ("testo", "passa"),
    [
        ("Developer with 4 years of experience.", True),
        ("Developer with four years of experience.", True),
        ("Developer with 4+ years of experience.", True),
        # Vero a maggior ragione, ed e' come lo chiede l'annuncio.
        ("Developer with 3+ years of experience.", True),
        ("Developer with over 4 years of experience.", True),
        ("Sviluppatore con oltre tre anni di esperienza.", True),
        # Una singola esperienza.
        ("Developer with 3 years at Acme.", True),
        ("Developer since 2020.", True),
        ("Developer with 52 months of experience.", True),
        ("Developer with 60 months of experience.", False),
        # I mesi delle date: 09, 12 e 01 non sono anni di esperienza.
        ("Developer with 9 years of experience.", False),
        ("Developer with 12 years of experience.", False),
        ("Developer with 7+ years of experience.", False),
        ("Developer with 5 years of experience.", False),
        ("Developer with over 5 years of experience.", False),
        ("Developer with a decade of experience.", False),
        # Quattro anni e quattro mesi non sono quasi cinque.
        ("Developer with almost 5 years of experience.", False),
    ],
)
def test_gli_anni_di_esperienza_si_calcolano_dai_periodi(testo: str, passa: bool) -> None:
    violazioni = validate(cv(summary=testo, experience=SOLO_SUMMARY), _carriera(*QUATTRO_ANNI))
    assert [v.regola for v in violazioni] == ([] if passa else ["cifra-inventata"])


def test_quasi_cinque_anni_vale_a_ridosso_dei_cinque() -> None:
    quasi = _carriera(("2020-01", "2024-10"))
    assert validate(cv(summary="Developer, almost 5 years.", experience=SOLO_SUMMARY), quasi) == []
    assert validate(cv(summary="Developer, 5 years.", experience=SOLO_SUMMARY), quasi) != []


def test_due_esperienze_sovrapposte_non_si_sommano() -> None:
    doppia = _carriera(("2020-01", "2022-12"), ("2020-01", "2022-12"))
    assert validate(cv(summary="Developer, 3 years.", experience=SOLO_SUMMARY), doppia) == []
    assert validate(cv(summary="Developer, 6 years.", experience=SOLO_SUMMARY), doppia) != []


def test_un_esperienza_in_corso_arriva_a_oggi() -> None:
    oggi = date.today()
    in_corso = _carriera((f"{oggi.year - 8}-{oggi.month:02d}", None))
    assert validate(cv(summary="Developer, 8 years.", experience=SOLO_SUMMARY), in_corso) == []
    assert validate(cv(summary="Developer, 9 years.", experience=SOLO_SUMMARY), in_corso) != []


def test_la_violazione_sugli_anni_dice_quanti_ne_risultano() -> None:
    """Senza, il modello al tentativo dopo prova un altro numero a caso."""
    violazioni = validate(
        cv(summary="Developer, 9 years.", experience=SOLO_SUMMARY), _carriera(*QUATTRO_ANNI)
    )
    assert "9 years" in violazioni[0].dettaglio
    assert "4" in violazioni[0].dettaglio


def test_gli_anni_calcolati_valgono_solo_nel_summary() -> None:
    violazioni = _bullet(SEMPLICE, "Led the billing service for 4 years.")
    assert [v.regola for v in violazioni] == ["cifra-inventata"]


@pytest.mark.parametrize(
    "patch",
    [
        {"skills": {"hard": [{"text": "Python (10 years)", "source": "Python"}], "soft": []}},
        {"top_keywords": ["10+ years of experience"]},
    ],
)
def test_gli_anni_inventati_non_passano_da_competenze_e_keyword(patch: dict[str, Any]) -> None:
    assert [v.regola for v in validate(cv(**patch), profilo())] == ["cifra-inventata"]


# --- tecnologie ---------------------------------------------------------------

STACK = ("Python", "Kubernetes", "AWS", "JavaScript", "Postgres", "Go", "Scala", "REST", "SQL")


@pytest.mark.parametrize(
    "patch",
    [
        {"summary": "Backend developer in Python, Kubernetes expert."},
        {"summary": "Backend developer in Python, k8s expert."},
        {"summary": "Backend developer in Python and Go."},
        {"summary": "Backend developer. Go-based services in production."},
        {"top_keywords": ["Python", "Kubernetes"]},
        {"top_keywords": ["Go"]},
        {"skills": {"hard": [{"text": "JavaScript", "source": "Java"}], "soft": []}},
        {"skills": {"hard": [{"text": "Kubernetes", "source": "Docker"}], "soft": []}},
    ],
)
def test_una_tecnologia_dell_annuncio_assente_dal_profilo_blocca(patch: dict[str, Any]) -> None:
    violazioni = validate(cv(**patch), profilo(), tecnologie_annuncio=STACK)
    assert [v.regola for v in violazioni] == ["tecnologia-non-dichiarata"]


def test_le_tecnologie_inventate_in_un_bullet_bloccano_e_sono_nominate() -> None:
    violazioni = _bullet(SEMPLICE, "Built a service in Python, Kubernetes and AWS.", STACK)
    assert [v.regola for v in violazioni] == ["tecnologia-non-dichiarata"]
    assert "Kubernetes" in violazioni[0].dettaglio
    assert "AWS" in violazioni[0].dettaglio
    assert "togli" in violazioni[0].dettaglio.lower()


def test_una_tecnologia_inventata_in_una_voce_aggiuntiva_blocca() -> None:
    pool = ApplicantInfoBank.model_validate(
        {"items": [{"id": "corso", "label": "Formazione", "text": "Corso serale di Docker."}]}
    )
    guasto = cv(additional_info=[{"source_id": "corso", "text": "Kubernetes evening course."}])
    violazioni = validate(guasto, profilo(), pool, tecnologie_annuncio=STACK)
    assert [v.regola for v in violazioni] == ["tecnologia-non-dichiarata"]


@pytest.mark.parametrize(
    "patch",
    [
        {},
        # Grafie della stessa cosa.
        {"summary": "Backend developer in Postgres, RESTful APIs."},
        # PostgreSQL e' un database SQL: dirlo non aggiunge niente.
        {"summary": "Backend developer, SQL and Python."},
        # Parole comuni che sono anche nomi di tecnologie.
        {"summary": "Servizi su larga scala, con team in crescita."},
        {"summary": "Backend developer. Go-to-market support and services ready to go."},
    ],
)
def test_una_tecnologia_del_profilo_passa_in_ogni_grafia(patch: dict[str, Any]) -> None:
    violazioni = validate(cv(**patch), profilo(), tecnologie_annuncio=STACK)
    assert [str(v) for v in violazioni] == []


def test_node_js_non_e_una_dichiarazione_di_javascript_a_parte() -> None:
    """Il "JS" di "Node JS" letto da solo bloccava chi nel profilo scrive "Node"."""
    fonte = "Sviluppato un servizio in Node."
    assert _bullet(fonte, "Built a Node.js service.", ("Node.js", "JavaScript")) == []
    assert _bullet(fonte, "Built a Node JS service in JavaScript.", ("JavaScript",)) == []
    assert _bullet(SEMPLICE, "Built a JS service.", ("JavaScript",)) != []


def test_un_concetto_messo_fra_le_tecnologie_non_blocca_la_sua_traduzione() -> None:
    """Lo stack lo estrae un LLM, e a volte ci mette "Testing" o "Backend"."""
    fonte = "Automatizzate le prove del servizio lato server."
    concetti = ("Testing", "Automation", "Backend")
    assert _bullet(fonte, "Automation and testing of the backend service.", concetti) == []


def _competenza(dichiarate: str, annuncio_chiede: str, testo: str) -> list[list[str]]:
    """Le regole violate da ``testo`` come competenza e nel summary.

    Il profilo dichiara solo ``dichiarate``, separate da virgola, e nient'altro: nel
    profilo comune PostgreSQL e Docker giustificherebbero meta' delle righe.
    """
    voci = dichiarate.split(",")
    solo = _profilo(
        skills={"hard": voci, "soft": []},
        experiences=[
            {
                "id": "lavoro-0",
                "company": "Acme",
                "role": "Developer",
                "start": "2022-01",
                "end": None,
                "bullets": [],
            }
        ],
    )
    vuoto: dict[str, Any] = {"summary": "Developer.", "top_keywords": []}
    vuoto |= {"experience": SOLO_SUMMARY, "skills": {"hard": [], "soft": []}}
    skill = {"hard": [{"text": testo, "source": voci[0]}], "soft": []}
    return [
        [
            v.regola
            for v in validate(cv(**vuoto | patch), solo, tecnologie_annuncio=(annuncio_chiede,))
        ]
        for patch in ({"skills": skill}, {"summary": f"Developer with {testo} experience."})
    ]


@pytest.mark.parametrize(
    ("dichiarate", "annuncio_chiede"),
    [
        # Un concetto si traduce, e il CV lo scrive come lo scrive l'annuncio.
        ("Metodologie agili", "Agile"),
        ("Agile methodologies", "Metodologie Agile"),
        ("Analisi dati", "Data analysis"),
        ("Data analysis", "Analisi dei dati"),
        ("Virtualizzazione", "Virtualization"),
        ("Controllo di versione", "Version control"),
        ("Version control", "Versionamento del codice"),
        ("Fogli di calcolo", "Spreadsheets"),
        ("Programmazione a oggetti", "Object-oriented programming"),
        ("Gestione progetti", "Project management"),
        ("Sicurezza informatica", "Cybersecurity"),
        ("Strutture dati e algoritmi", "Data structures and algorithms"),
        ("Ingegneria del software", "Software engineering"),
        ("Sistemi operativi", "Operating systems"),
        # La stessa cosa col nome del produttore, o senza.
        ("Pacchetto Office", "Microsoft Office"),
        ("Office", "MS Office"),
        ("Microsoft Office", "Pacchetto Office"),
        ("Excel", "Microsoft Excel"),
        ("Kafka", "Apache Kafka"),
        # Cio' che uno strumento dichiarato e'.
        ("PostgreSQL", "Relational databases"),
        ("MySQL", "Database relazionali"),
        ("MongoDB", "NoSQL"),
        ("Docker", "Containers"),
        ("Docker", "Containerizzazione"),
        ("Kubernetes", "Container orchestration"),
        # Due nomi in una voce sola.
        ("HTML,CSS", "HTML/CSS"),
        ("C#,.NET", "C#/.NET"),
        ("C,C++", "C/C++"),
        ("Integrazione continua", "CI/CD"),
        # Un nome dichiarato, detto con l'attivita' accanto.
        ("Programmazione Java", "Java programming"),
        ("Linux", "Amministrazione Linux"),
        ("AWS", "Cloud computing"),
        ("Architettura software", "Software architecture"),
    ],
)
def test_una_competenza_vera_passa_come_la_scrive_l_annuncio(
    dichiarate: str, annuncio_chiede: str
) -> None:
    assert _competenza(dichiarate, annuncio_chiede, annuncio_chiede) == [[], []]


@pytest.mark.parametrize(
    ("dichiarate", "annuncio_chiede", "testo"),
    [
        ("Docker", "Kubernetes", "Kubernetes"),
        ("JavaScript", "Java", "Java"),
        ("Docker", "Container orchestration", "Container orchestration"),
        ("MongoDB", "Relational databases", "Relational databases"),
        ("Virtualizzazione", "Containers", "Containers"),
        # Un concetto non dichiara lo strumento.
        ("Metodologie agili", "Scrum", "Scrum"),
        ("Controllo di versione", "Git", "Git"),
        ("Fogli di calcolo", "Microsoft Excel", "Excel"),
        ("Analisi dati", "Google Analytics", "Google Analytics"),
        ("Gestione progetti", "Microsoft Project", "Microsoft Project"),
        ("Spring", "Spring Security", "Spring Security"),
        ("Reti informatiche", "Cloud computing", "Cloud computing"),
        ("JavaScript", "JavaScript/TypeScript", "JavaScript/TypeScript"),
        ("Java", "Apache Kafka", "Kafka"),
        ("Docker", "Kubernetes administration", "Kubernetes administration"),
        ("Analisi dati", "Data engineering", "Data engineering"),
    ],
)
def test_un_nome_proprio_non_dichiarato_blocca(
    dichiarate: str, annuncio_chiede: str, testo: str
) -> None:
    assert _competenza(dichiarate, annuncio_chiede, testo) == [["tecnologia-non-dichiarata"]] * 2


@pytest.mark.parametrize(
    ("voce", "testo"),
    [
        ("Microsoft Office", "Built back office tools in Python."),
        ("Microsoft Office", "Built the Back Office tools in Python."),
        # Dai pezzi di queste voci uscirebbero tecnologie che stanno in ogni CV.
        ("A/B testing", "Built a billing service in Python."),
        ("Client/Server", "Built a billing service for the client."),
        ("Product design", "Built the billing product in Python."),
    ],
)
def test_un_pezzo_di_una_voce_non_e_la_voce(voce: str, testo: str) -> None:
    assert _bullet(SEMPLICE, testo, (voce,)) == []


def test_una_parola_comune_nel_profilo_non_dichiara_una_tecnologia() -> None:
    """ "Su larga scala" non e' una dichiarazione di Scala."""
    fonte = "Gestito un servizio su larga scala in Python."
    assert _bullet(fonte, "Ran a large service in Scala.", STACK) != []


def test_senza_tecnologie_dell_annuncio_non_cambia_niente() -> None:
    """Il chiamante che non le passa ha il comportamento di prima, non un blocco."""
    assert validate(cv(summary="Backend developer, Kubernetes expert."), profilo()) == []


# --- il pool ------------------------------------------------------------------


def test_un_numero_nell_etichetta_del_pool_e_dichiarato() -> None:
    """Il modello riceve etichetta e testo insieme: sono una fonte sola."""
    pool = ApplicantInfoBank.model_validate(
        {"items": [{"id": "x", "label": "Trasferte, 3 giorni al mese", "text": "Disponibile."}]}
    )
    buono = cv(additional_info=[{"source_id": "x", "text": "Can travel 3 days a month."}])
    assert validate(buono, profilo(), pool) == []


# --- orchestrazione -----------------------------------------------------------


def test_il_feedback_dice_che_cosa_togliere() -> None:
    testo = feedback(_bullet(FATTURE, "Served millions of users, doubling throughput."))
    assert "millions" in testo
    assert "doubling" in testo


def test_generate_passa_le_tecnologie_al_validatore(tmp_path: Path) -> None:
    provider = ProviderFinto(cv(summary="Backend developer, Kubernetes expert."), cv())
    risultato = generate(
        provider, profilo(), annuncio(), tmp_path / "cv.pdf", tecnologie_annuncio=STACK
    )
    assert risultato.tentativi == 2
    assert "Kubernetes" in provider.prompt_ricevuti[1].split("CORREZIONI OBBLIGATORIE")[1]

    with pytest.raises(GenerationError, match="Kubernetes"):
        generate(
            ProviderFinto(cv(summary="Backend developer, Kubernetes expert.")),
            profilo(),
            annuncio(),
            tmp_path / "no.pdf",
            tecnologie_annuncio=STACK,
        )


def test_una_compressione_che_inventa_una_tecnologia_viene_scartata(tmp_path: Path) -> None:
    """La compressione e' una generazione: senza questo, l'invenzione arriva nel PDF."""
    corta = cv(summary="Backend developer, Kubernetes expert.")
    risultato = generate(
        ProviderFinto(_cv_lunghissimo(), corta),
        profilo(),
        annuncio(),
        tmp_path / "cv.pdf",
        tecnologie_annuncio=STACK,
    )
    assert risultato.cv.summary == CV_ONESTO["summary"]
    assert risultato.fit.compressioni == 1
    assert [v.regola for v in risultato.fit.compressioni_scartate[0]] == [
        "tecnologia-non-dichiarata"
    ]
    assert risultato.llm_calls == 2


def test_il_loop_di_fit_rivalida_con_le_tecnologie_dell_annuncio(tmp_path: Path) -> None:
    corta = cv(summary="Backend developer, Kubernetes expert.")

    report = fit_to_one_page(
        ProviderFinto(corta),
        _cv_lunghissimo(),
        profilo(),
        annuncio(),
        tmp_path / "cv.pdf",
        lingua="en",
        tecnologie_annuncio=STACK,
    )

    assert report.cv == _cv_lunghissimo()
    assert [v.regola for v in report.compressioni_scartate[0]] == ["tecnologia-non-dichiarata"]


# --- un CV senza esperienze ----------------------------------------------------


def test_un_cv_che_perde_tutte_le_esperienze_e_una_violazione() -> None:
    """Nessuna frase falsa, ma una carriera intera che sparisce dal documento."""
    violazioni = validate(cv(experience=[]), profilo())

    assert [v.regola for v in violazioni] == ["esperienze-mancanti"]
    assert "acme-be" in violazioni[0].dettaglio, "il modello deve sapere cosa rimettere"


def test_un_profilo_senza_esperienze_resta_valido() -> None:
    senza = _profilo(experiences=[])
    assert validate(cv(summary="Backend developer.", experience=[]), senza) == []


def test_una_compressione_che_toglie_tutte_le_esperienze_viene_scartata(tmp_path: Path) -> None:
    report = fit_to_one_page(
        ProviderFinto(cv(experience=[])),
        _cv_lunghissimo(),
        profilo(),
        annuncio(),
        tmp_path / "cv.pdf",
        lingua="en",
    )

    assert report.cv == _cv_lunghissimo()
    assert [v.regola for v in report.compressioni_scartate[0]] == ["esperienze-mancanti"]
