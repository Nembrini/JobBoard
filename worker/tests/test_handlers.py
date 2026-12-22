"""Test dei gestori che hanno effetti fuori dal database: posta, digest, CV.

Nessun database e nessuna rete: una sessione finta che restituisce le righe
preparate dal test, e al posto di IMAP, SMTP e LLM degli oggetti in memoria.
Quello che si prova e' cosa resta salvato quando uno di loro si rompe a meta'.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import ssl
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
import typer
from pydantic import SecretStr

from jobboard import handlers
from jobboard.ai.client import LLMError, LLMResult, LLMTemporaryError, LLMUsage
from jobboard.apply.browser import PrepareError, PrepareResult
from jobboard.commands import cv as cv_cmd
from jobboard.config import Settings
from jobboard.cv.generate import GenerationError
from jobboard.models import (
    Application,
    ApplicationEvent,
    Job,
    JobRequirements,
    LLMUsageLog,
    Match,
)
from jobboard.models.enums import (
    ApplicationEventType,
    ApplicationStatus,
    AtsType,
    EmailClass,
    RunStatus,
    TaskType,
)
from jobboard.notify import mailer
from jobboard.notify.settings import NotificationSettings
from jobboard.pipeline.match import MatchCriteria, MatchReport
from jobboard.queue import Contesto, TaskError
from jobboard.tracking.classifier import EmailClassification
from jobboard.tracking.imap_reader import EmailHeader, ImapError
from jobboard.tracking.settings import TrackingSettings

_ADESSO = dt.datetime.now(dt.UTC)
_STATO = ApplicationStatus


class _Banca:
    """Le righe che la sessione finta restituisce e quelle che le vengono aggiunte."""

    def __init__(self) -> None:
        self.coppie: list[tuple[Application, Job]] = []
        self.aggiunte: list[Any] = []

    def candidatura(
        self, id_: int, company: str = "Acme", title: str = "Dev", **patch: Any
    ) -> Application:
        job = Job(
            id=100 + id_,
            title=title,
            company=company,
            company_normalized=company.lower(),
            url="https://x",
            ats_type=AtsType.UNKNOWN,
        )
        base = {
            "id": id_,
            "match_id": 10 + id_,
            "status": _STATO.SUBMITTED,
            "submitted_at": _ADESSO - dt.timedelta(days=2),
        }
        riga = Application(**{**base, **patch})
        self.coppie.append((riga, job))
        return riga

    def eventi(self, tipo: ApplicationEventType) -> list[ApplicationEvent]:
        return [
            e for e in self.aggiunte if isinstance(e, ApplicationEvent) and e.event_type is tipo
        ]

    # --- la parte di ``Session`` che i gestori usano ---

    def get(self, modello: type, id_: int) -> Any:
        for riga, job in self.coppie:
            if modello is Application and riga.id == id_:
                return riga
            if modello is Job and job.id == id_:
                return job
            if modello is Match and riga.match_id == id_:
                return Match(id=id_, job_id=job.id, gaps=[])
        return None

    def add(self, riga: Any) -> None:
        self.aggiunte.append(riga)
        if isinstance(riga, ApplicationEvent):
            # Rileggendo la candidatura il database restituirebbe anche questo.
            self.get(Application, riga.application_id).events.append(riga)

    def flush(self) -> None: ...

    def scalar(self, query: Any) -> int:
        """Il conteggio del tetto: gli eventi dei tipi nominati dalla query."""
        parametri = list(query.compile().params.values())
        tipi = {t for p in parametri for t in (p if isinstance(p, list) else [p])}
        (da,) = [p for p in parametri if isinstance(p, dt.datetime)]
        return sum(
            e.event_type in tipi and e.occurred_at >= da
            for riga, _ in self.coppie
            for e in riga.events
        )

    def query(self, *entita: Any) -> _Query:
        return _Query(self.coppie if len(entita) > 1 else [riga for riga, _ in self.coppie])


class _Query:
    def __init__(self, righe: list[Any]) -> None:
        self.righe = righe

    def join(self, *args: Any) -> _Query:
        return self

    filter = join

    def all(self) -> list[Any]:
        return list(self.righe)

    def one_or_none(self) -> Any:
        return self.righe[0] if self.righe else None


class _Casella:
    """Un ``MailboxClient`` in memoria: ``corpi`` puo' contenere eccezioni da sollevare."""

    def __init__(self) -> None:
        self.headers: list[EmailHeader] = []
        self.corpi: dict[str, str | Exception] = {}
        self.richiesti: list[str] = []
        self.errore: Exception | None = None

    def arriva(
        self, uid: str, sender: str, subject: str = "", corpo: str | Exception = "Purtroppo no."
    ) -> None:
        self.headers.append(EmailHeader(uid, f"<{uid}@x>", sender, subject, _ADESSO))
        self.corpi[uid] = corpo

    def search_since(self, since: dt.date) -> list[EmailHeader]:
        if self.errore:
            raise self.errore
        return self.headers

    def fetch_body(self, uid: str) -> str:
        self.richiesti.append(uid)
        corpo = self.corpi[uid]
        if isinstance(corpo, Exception):
            raise corpo
        return corpo

    def close(self) -> None: ...


class _Modello:
    """Risponde sempre ``rejection``, salvo le eccezioni messe in ``esiti``."""

    def __init__(self) -> None:
        self.esiti: list[Exception | None] = []
        self.chiamate = 0

    def generate_structured(self, prompt: str, schema: Any, **kwargs: Any) -> LLMResult[Any]:
        self.chiamate += 1
        errore = self.esiti.pop(0) if self.esiti else None
        if errore:
            raise errore
        return LLMResult(
            EmailClassification(classification=EmailClass.REJECTION, summary="Non prosegue."),
            LLMUsage("finto", 100, 40),
        )


@pytest.fixture
def impostazioni() -> Settings:
    return Settings(gmail_address="io@example.com", gmail_app_password=SecretStr("app-pass"))


@pytest.fixture
def banca(monkeypatch: pytest.MonkeyPatch, impostazioni: Settings) -> _Banca:
    finta = _Banca()

    @contextlib.contextmanager
    def scope() -> Iterator[_Banca]:
        yield finta

    monkeypatch.setattr(handlers, "session_scope", scope)
    monkeypatch.setattr("jobboard.config.get_settings", lambda: impostazioni)
    monkeypatch.setattr(Contesto, "avanza", lambda *args: None)
    return finta


@pytest.fixture
def casella(monkeypatch: pytest.MonkeyPatch, banca: _Banca) -> _Casella:
    finta = _Casella()
    monkeypatch.setattr("jobboard.tracking.imap_reader.ImapMailbox", lambda settings: finta)
    monkeypatch.setattr(
        "jobboard.tracking.settings.load_tracking_settings",
        lambda session: TrackingSettings(enabled=True, follow_up_after_days=7),
    )
    return finta


@pytest.fixture
def modello(monkeypatch: pytest.MonkeyPatch) -> _Modello:
    finto = _Modello()
    monkeypatch.setattr("jobboard.ai.client.get_provider", lambda settings: finto)
    return finto


# --- run_pipeline: la posta non fa ripetere la raccolta ----------------------------------


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, banca: _Banca) -> Callable[..., dict[str, Any]]:
    """``run_pipeline`` con raccolta e matching gia' riusciti."""
    raccolta = SimpleNamespace(
        status=RunStatus.OK,
        fetched=1,
        persisted_new=1,
        persisted_updated=0,
        api_calls=6,
        batch_id="b",
        outcomes=[],
    )
    monkeypatch.setattr("jobboard.pipeline.ingest.ingest", lambda *a, **k: raccolta)
    monkeypatch.setattr(
        "jobboard.pipeline.match.run_matching",
        lambda *a, **k: MatchReport(criteria=MatchCriteria()),
    )
    monkeypatch.setattr(
        "jobboard.notify.settings.load_notification_settings",
        lambda *a, **k: NotificationSettings(enabled=True, threshold=65),
    )
    monkeypatch.setattr(handlers, "_segna_run", lambda esito: None)

    def esegui() -> dict[str, Any]:
        return handlers.run_pipeline(Contesto(1, TaskType.RUN_PIPELINE, {}, 1, 3))

    return esegui


def test_un_errore_qualunque_del_digest_non_fa_fallire_la_run(
    run: Callable[..., dict[str, Any]], casella: _Casella, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rotto(*args: Any) -> None:
        raise RuntimeError("Variabili d'ambiente mancanti in worker/.env: GMAIL_ADDRESS")

    monkeypatch.setattr("jobboard.notify.digest.send_digest", rotto)
    esito = run()
    assert "GMAIL_ADDRESS" in esito["notifica_errore"]
    assert esito["annunci_raccolti"] == 1


def test_imap_che_cade_durante_la_ricerca_non_fa_fallire_la_run(
    run: Callable[..., dict[str, Any]], banca: _Banca, casella: _Casella
) -> None:
    banca.candidatura(1)
    casella.errore = ImapError("lettura header IMAP fallita: connessione chiusa")
    assert "connessione chiusa" in run()["controllo_email_errore"]


def test_un_errore_imprevisto_della_posta_non_fa_fallire_la_run(
    run: Callable[..., dict[str, Any]], banca: _Banca, casella: _Casella
) -> None:
    banca.candidatura(1)
    casella.errore = LookupError("unknown encoding: unknown-8bit")
    assert "LookupError: unknown encoding" in run()["controllo_email_errore"]


def test_la_quota_llm_finita_non_fa_fallire_la_run(
    run: Callable[..., dict[str, Any]], banca: _Banca, casella: _Casella, modello: _Modello
) -> None:
    banca.candidatura(1)
    casella.arriva("1", "hr@acme.com")
    modello.esiti = [LLMTemporaryError("quota esaurita")]
    assert "quota esaurita" in run()["controllo_email_errore"]


# --- run_email_check: cosa resta salvato quando si interrompe ------------------------------


def test_la_quota_che_finisce_a_meta_salva_quello_gia_letto(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """La candidatura rimasta indietro non deve risultare controllata: la finestra di
    domani parte da li', e la sua mail non verrebbe letta mai piu'."""
    letta, indietro = banca.candidatura(1, "Acme"), banca.candidatura(2, "Beta")
    casella.arriva("1", "hr@acme.com")
    casella.arriva("2", "hr@beta.com")
    modello.esiti = [None, LLMTemporaryError("quota esaurita")]

    with pytest.raises(TaskError, match="quota esaurita"):
        handlers.run_email_check(impostazioni)

    assert letta.status is _STATO.REJECTED
    assert letta.last_email_checked_at is not None
    assert indietro.status is _STATO.SUBMITTED
    assert indietro.last_email_checked_at is None
    (consumo,) = [r for r in banca.aggiunte if isinstance(r, LLMUsageLog)]
    assert (consumo.calls, consumo.input_tokens, consumo.output_tokens) == (1, 100, 40)


def test_una_candidatura_non_controllata_non_risulta_silenziosa(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """Il promemoria «nessuna risposta» partirebbe con la risposta ancora da leggere."""
    banca.candidatura(1, submitted_at=_ADESSO - dt.timedelta(days=30))
    casella.arriva("1", "hr@acme.com")
    modello.esiti = [LLMTemporaryError("quota esaurita")]
    with pytest.raises(TaskError):
        handlers.run_email_check(impostazioni)
    assert banca.eventi(ApplicationEventType.FOLLOW_UP_DUE) == []


def test_una_mail_illeggibile_si_scarta_e_le_altre_si_leggono(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    riga = banca.candidatura(1)
    casella.arriva("1", "hr@acme.com", corpo=LookupError("codec sconosciuto"))
    casella.arriva("2", "hr@acme.com")
    assert handlers.run_email_check(impostazioni)["mail_nuove"] == 1
    assert riga.status is _STATO.REJECTED


def test_una_mail_rifiutata_dal_modello_si_segnala_e_non_torna(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """La risposta vuota per filtro e' uguale a ogni giro: rimandarla bloccava per sempre
    la data della candidatura, e con lei il promemoria."""
    prima, seconda = banca.candidatura(1, "Acme"), banca.candidatura(2, "Beta")
    casella.arriva("1", "hr@acme.com", "La tua candidatura")
    casella.arriva("2", "hr@beta.com")
    modello.esiti = [LLMError("risposta vuota", LLMUsage("finto", 70, 0))]

    esito = handlers.run_email_check(impostazioni)

    assert (esito["mail_nuove"], esito["mail_dubbie"]) == (2, 1)
    assert prima.status is _STATO.SUBMITTED
    assert prima.last_email_checked_at is not None
    assert seconda.status is _STATO.REJECTED
    (evento,) = [
        e for e in banca.eventi(ApplicationEventType.EMAIL_RECEIVED) if e.application_id == 1
    ]
    assert evento.note == "Mail non classificata, leggila tu"
    assert evento.payload["uncertain"] is True
    assert evento.payload["subject"] == "La tua candidatura"
    assert evento.payload["message_id"] == "<1@x>"
    # Senza classe: una ``other`` non conterebbe come contatto, e partirebbe
    # «nessuna risposta» con la risposta in casella.
    assert "classification" not in evento.payload
    (consumo,) = [r for r in banca.aggiunte if isinstance(r, LLMUsageLog)]
    assert (consumo.calls, consumo.input_tokens, consumo.output_tokens) == (2, 170, 40)

    handlers.run_email_check(impostazioni)
    assert modello.chiamate == 2


def test_un_modello_che_non_si_raggiunge_non_brucia_le_mail(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """Chiave o nome del modello sbagliati: nessuna risposta, quindi nessun consumo,
    e la mail si rilegge quando la configurazione e' a posto."""
    riga = banca.candidatura(1)
    casella.arriva("1", "hr@acme.com")
    modello.esiti = [LLMError("401 chiave non valida")]
    with pytest.raises(TaskError, match="401"):
        handlers.run_email_check(impostazioni)
    assert riga.last_email_checked_at is None
    assert banca.eventi(ApplicationEventType.EMAIL_RECEIVED) == []


# --- run_email_check: il promemoria --------------------------------------------------------


@pytest.fixture
def promemoria(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Le mail di promemoria spedite, al posto dell'SMTP."""
    spedite: list[str] = []
    monkeypatch.setattr(
        "jobboard.tracking.followup.send_html_email", lambda *a, **k: spedite.append(k["text"])
    )
    return spedite


def _classifica(monkeypatch: pytest.MonkeyPatch, classe: EmailClass) -> None:
    monkeypatch.setattr(
        "jobboard.tracking.classifier.classify",
        lambda *a, **k: LLMResult(
            EmailClassification(classification=classe, summary="..."), LLMUsage("finto", 1, 1)
        ),
    )


def test_un_silenzio_si_segnala_una_volta_sola(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings, promemoria: Any
) -> None:
    riga = banca.candidatura(1, submitted_at=_ADESSO - dt.timedelta(days=30))
    handlers.run_email_check(impostazioni)
    assert riga.follow_up_due_at is not None
    handlers.run_email_check(impostazioni)
    assert len(promemoria) == 1
    assert len(banca.eventi(ApplicationEventType.FOLLOW_UP_DUE)) == 1


@pytest.mark.parametrize(
    ("classe", "azzerato"),
    [
        (EmailClass.ACK, True),
        (EmailClass.INTERVIEW, True),
        (EmailClass.REQUEST_INFO, True),
        (EmailClass.REJECTION, True),
        (EmailClass.OTHER, False),
    ],
)
def test_una_risposta_azzera_il_promemoria_una_newsletter_no(
    classe: EmailClass,
    azzerato: bool,
    banca: _Banca,
    casella: _Casella,
    modello: _Modello,
    impostazioni: Settings,
    promemoria: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E non ne parte uno nuovo: l'azienda ha scritto oggi, non trenta giorni fa."""
    riga = banca.candidatura(
        1,
        submitted_at=_ADESSO - dt.timedelta(days=30),
        follow_up_due_at=_ADESSO - dt.timedelta(days=5),
    )
    casella.arriva("1", "hr@acme.com")
    _classifica(monkeypatch, classe)
    handlers.run_email_check(impostazioni)
    assert (riga.follow_up_due_at is None) is azzerato
    assert promemoria == []


def test_un_promemoria_non_partito_si_ritenta_al_controllo_dopo(
    banca: _Banca,
    casella: _Casella,
    modello: _Modello,
    impostazioni: Settings,
    promemoria: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    riga = banca.candidatura(1, submitted_at=_ADESSO - dt.timedelta(days=30))

    def giu(*args: Any, **kwargs: Any) -> None:
        raise mailer.MailError("SMTP non raggiungibile")

    with monkeypatch.context() as guasto:
        guasto.setattr("jobboard.tracking.followup.send_html_email", giu)
        esito = handlers.run_email_check(impostazioni)
    assert "SMTP" in esito["promemoria_errore"]
    assert banca.eventi(ApplicationEventType.FOLLOW_UP_DUE) == []

    assert handlers.run_email_check(impostazioni)["promemoria_inviati"] == 1
    assert len(promemoria) == 1
    assert riga.follow_up_due_at is not None


# --- run_email_check: a quale candidatura appartiene la mail -------------------------------


def test_un_noreply_qualunque_non_tocca_reply(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """E il corpo non si scarica nemmeno: e' posta che non riguarda nessuna candidatura."""
    riga = banca.candidatura(1, "Reply")
    casella.arriva("1", "Beta <noreply@beta.com>", "La tua candidatura")
    handlers.run_email_check(impostazioni)
    assert riga.status is _STATO.SUBMITTED
    assert casella.richiesti == []


def test_un_abbinamento_dubbio_si_registra_senza_cambiare_stato(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    riga = banca.candidatura(1, "Reply")
    casella.arriva("1", "no-reply@greenhouse.io", "Candidatura in Reply")
    esito = handlers.run_email_check(impostazioni)
    assert riga.status is _STATO.SUBMITTED
    assert (esito["mail_nuove"], esito["mail_dubbie"], esito["cambi_stato"]) == (1, 1, 0)
    (evento,) = banca.eventi(ApplicationEventType.EMAIL_RECEIVED)
    assert evento.payload is not None and evento.payload["uncertain"] is True
    assert evento.note is not None and evento.note.startswith("Abbinamento incerto")


def test_un_ats_terzo_con_l_azienda_nell_oggetto_cambia_lo_stato(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    riga = banca.candidatura(1, "Acme")
    casella.arriva("1", "no-reply@greenhouse.io", "La tua candidatura in Acme")
    handlers.run_email_check(impostazioni)
    assert riga.status is _STATO.REJECTED


def test_due_candidature_indistinguibili_restano_aperte(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    righe = [banca.candidatura(1, title="Backend"), banca.candidatura(2, title="Frontend")]
    casella.arriva("1", "hr@acme.com", "La tua candidatura")
    handlers.run_email_check(impostazioni)
    assert [r.status for r in righe] == [_STATO.SUBMITTED] * 2
    assert len(banca.eventi(ApplicationEventType.EMAIL_RECEIVED)) == 2
    assert modello.chiamate == 1


def test_il_titolo_nel_corpo_sceglie_fra_due_candidature(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    back, front = banca.candidatura(1, title="Backend"), banca.candidatura(2, title="Frontend")
    casella.arriva("1", "hr@acme.com", "Esito", "Per il ruolo Frontend abbiamo scelto altri.")
    handlers.run_email_check(impostazioni)
    assert back.status is _STATO.SUBMITTED
    assert front.status is _STATO.REJECTED
    assert len(banca.eventi(ApplicationEventType.EMAIL_RECEIVED)) == 1


def test_il_rifiuto_di_una_candidatura_gia_chiusa_non_chiude_l_altra(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """Filippo legge il rifiuto e chiude A a mano; il worker trova la stessa mail dopo,
    quando in attesa e' rimasta solo B."""
    banca.candidatura(1, title="Backend", status=_STATO.REJECTED)
    aperta = banca.candidatura(2, title="Frontend")
    casella.arriva("1", "hr@acme.com", "La tua candidatura")
    handlers.run_email_check(impostazioni)
    assert aperta.status is _STATO.SUBMITTED


def test_una_mail_gia_attribuita_non_si_rilegge_per_un_altra_candidatura(
    banca: _Banca, casella: _Casella, modello: _Modello, impostazioni: Settings
) -> None:
    """La ricerca IMAP ha la granularita' del giorno: la stessa mail torna domani."""
    evento = ApplicationEvent(
        event_type=ApplicationEventType.EMAIL_RECEIVED,
        occurred_at=_ADESSO,
        payload={"message_id": "<1@x>"},
    )
    banca.candidatura(1, title="Backend", status=_STATO.REJECTED, events=[evento])
    aperta = banca.candidatura(2, title="Frontend")
    casella.arriva("1", "hr@acme.com", "Frontend")
    handlers.run_email_check(impostazioni)
    assert aperta.status is _STATO.SUBMITTED
    assert casella.richiesti == []


# --- SMTP --------------------------------------------------------------------------------


def test_smtp_verifica_il_certificato_prima_del_login(
    monkeypatch: pytest.MonkeyPatch, impostazioni: Settings
) -> None:
    """``starttls()`` senza contesto cifra ma non controlla con chi sta parlando."""
    contesti: list[ssl.SSLContext] = []

    class _Smtp:
        def __init__(self, *args: Any, **kwargs: Any) -> None: ...

        def __enter__(self) -> _Smtp:
            return self

        def __exit__(self, *exc: object) -> None: ...

        def starttls(self, *, context: ssl.SSLContext) -> None:
            contesti.append(context)

        def login(self, user: str, password: str) -> None: ...

        def send_message(self, msg: Any) -> None: ...

    monkeypatch.setattr(mailer.smtplib, "SMTP", _Smtp)
    mailer.send_html_email(impostazioni, to_addr="io@x.it", subject="s", html="h", text="t")
    assert contesti[0].verify_mode is ssl.CERT_REQUIRED
    assert contesti[0].check_hostname


def test_le_credenziali_mancanti_sono_un_mailerror() -> None:
    """E' quello che promette ``MailError``, e che i chiamanti intercettano."""
    vuote = Settings(gmail_address="", gmail_app_password=SecretStr(""))
    with pytest.raises(mailer.MailError, match="GMAIL"):
        mailer.send_html_email(vuote, to_addr="io@x.it", subject="s", html="h", text="t")


def test_il_consumo_del_matching_non_si_registra_due_volte(
    run: Callable[..., dict[str, Any]],
    banca: _Banca,
    casella: _Casella,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lo scrive gia' ``run_matching``, insieme ai punteggi: qui passa solo il batch."""
    chiesto: dict[str, Any] = {}

    def valutato(*args: Any, **kwargs: Any) -> MatchReport:
        chiesto.update(kwargs)
        return MatchReport(criteria=MatchCriteria(), llm_calls=3, input_tokens=9)

    monkeypatch.setattr("jobboard.pipeline.match.run_matching", valutato)
    monkeypatch.setattr("jobboard.notify.digest.send_digest", lambda *a: None)
    run()
    assert chiesto["batch_id"] == "b"
    assert [r for r in banca.aggiunte if isinstance(r, LLMUsageLog)] == []


# --- generate_cv: rigenerare dopo l'approvazione o l'invio ----------------------------------


class _Officina:
    """``generate`` e ``upload`` finti; ``durante`` gira a meta' generazione."""

    def __init__(self) -> None:
        self.generati = 0
        self.tecnologie: list[str] | None = None
        self.caricati: list[str] = []
        self.durante: Callable[[], None] = lambda: None
        self.errore: Exception | None = None
        self.usi = [LLMUsage("finto", 10, 5)]

    def generate(self, *args: Any, **kwargs: Any) -> Any:
        self.generati += 1
        self.tecnologie = kwargs.get("tecnologie_annuncio")
        self.durante()
        kwargs["usi"].extend(self.usi)
        if self.errore:
            raise self.errore
        return SimpleNamespace(
            pdf=b"",
            cv=SimpleNamespace(model_dump=dict, top_keywords=[]),
            lingua="it",
            fit=SimpleNamespace(compressioni=0, densita=SimpleNamespace(punto=10)),
            pagine=1,
            tentativi=1,
            llm_calls=1,
            input_tokens=10,
            output_tokens=5,
        )

    def upload(self, percorso: str, pdf: Any) -> None:
        self.caricati.append(percorso)


@pytest.fixture
def officina(monkeypatch: pytest.MonkeyPatch, banca: _Banca) -> _Officina:
    finta = _Officina()
    # Per modulo e non per percorso: ``jobboard.cv`` esporta una funzione omonima.
    modulo = importlib.import_module("jobboard.cv.generate")
    monkeypatch.setattr(modulo, "generate", finta.generate)
    monkeypatch.setattr(modulo, "storage_path_for", lambda *a: "101/cv.pdf")
    monkeypatch.setattr("jobboard.ai.client.get_provider", lambda settings: None)
    monkeypatch.setattr(handlers, "upload", finta.upload)
    monkeypatch.setattr(
        handlers, "load_profile", lambda s: SimpleNamespace(reviewed=True, profile=None)
    )
    monkeypatch.setattr(handlers, "load_applicant_info", lambda s: None)
    return finta


def _rigenera() -> dict[str, Any]:
    return handlers.generate_cv(Contesto(1, TaskType.GENERATE_CV, {"match_id": 11}, 1, 3))


@pytest.mark.parametrize(
    "stato", [_STATO.DRAFT, _STATO.CV_READY, _STATO.APPROVED, _STATO.NEEDS_HUMAN]
)
def test_un_cv_rigenerato_prima_dell_invio_torna_da_approvare(
    stato: ApplicationStatus, banca: _Banca, officina: _Officina
) -> None:
    riga = banca.candidatura(1, status=stato, submitted_at=None)
    _rigenera()
    assert riga.status is _STATO.CV_READY


@pytest.mark.parametrize(
    "stato",
    [
        _STATO.SUBMITTED,
        _STATO.ACKNOWLEDGED,
        _STATO.INTERVIEW,
        _STATO.REJECTED,
        _STATO.OFFER,
        _STATO.WITHDRAWN,
        _STATO.FAILED,
    ],
)
def test_dopo_l_invio_il_cv_non_si_rigenera(
    stato: ApplicationStatus, banca: _Banca, officina: _Officina
) -> None:
    riga = banca.candidatura(1, status=stato)
    with pytest.raises(TaskError, match="non si rigenera") as errore:
        _rigenera()
    assert errore.value.definitivo
    assert (officina.generati, officina.caricati) == (0, [])
    assert riga.status is stato


def test_una_candidatura_inviata_durante_la_generazione_tiene_il_suo_pdf(
    banca: _Banca, officina: _Officina
) -> None:
    """Fra la lettura e il caricamento passano minuti: basta un click in dashboard."""
    riga = banca.candidatura(1, status=_STATO.NEEDS_HUMAN, submitted_at=None)

    def spedita() -> None:
        riga.status = _STATO.SUBMITTED

    officina.durante = spedita
    with pytest.raises(TaskError, match="non si rigenera"):
        _rigenera()
    assert officina.caricati == []
    assert riga.status is _STATO.SUBMITTED
    assert [r.calls for r in banca.aggiunte if isinstance(r, LLMUsageLog)] == [1]


def test_il_validatore_riceve_le_tecnologie_dell_annuncio(
    banca: _Banca, officina: _Officina
) -> None:
    """Senza, una tecnologia presa in prestito dall'annuncio passa sul CV."""
    banca.candidatura(1, status=_STATO.DRAFT, submitted_at=None)
    banca.coppie[0][1].requirements = JobRequirements(tech_stack=["Kubernetes"])
    _rigenera()
    assert officina.tecnologie == ["Kubernetes"]


def _consumo(banca: _Banca) -> list[tuple[int | None, int, int, int]]:
    righe = [r for r in banca.aggiunte if isinstance(r, LLMUsageLog)]
    return [(r.reference_id, r.calls, r.input_tokens, r.output_tokens) for r in righe]


_DUE_CHIAMATE = [LLMUsage("finto", 10, 5), LLMUsage("finto", 20, 5)]


def test_un_cv_bocciato_dal_validatore_registra_il_consumo(
    banca: _Banca, officina: _Officina
) -> None:
    banca.candidatura(1, status=_STATO.DRAFT, submitted_at=None)
    officina.errore, officina.usi = GenerationError("inventato"), _DUE_CHIAMATE
    with pytest.raises(TaskError, match="inventato") as errore:
        _rigenera()
    assert errore.value.definitivo
    assert _consumo(banca) == [(11, 2, 30, 10)]


def test_un_modello_che_cade_a_meta_del_cv_registra_il_consumo(
    banca: _Banca, officina: _Officina
) -> None:
    """Non e' un ``GenerationError``: i tentativi gia' pagati si perdevano."""
    banca.candidatura(1, status=_STATO.DRAFT, submitted_at=None)
    officina.errore, officina.usi = LLMError("quota esaurita"), _DUE_CHIAMATE
    with pytest.raises(LLMError):
        _rigenera()
    assert _consumo(banca) == [(11, 2, 30, 10)]


# --- jb cv generate ---------------------------------------------------------------


@pytest.fixture
def comando(
    monkeypatch: pytest.MonkeyPatch, banca: _Banca, officina: _Officina
) -> Callable[..., None]:
    profilo = SimpleNamespace(contact=SimpleNamespace(full_name="A B"), experiences=[])
    monkeypatch.setattr(cv_cmd, "session_scope", handlers.session_scope)
    monkeypatch.setattr(cv_cmd, "_render_esito", lambda *a: None)
    monkeypatch.setattr(
        "jobboard.store.load_profile", lambda s: SimpleNamespace(reviewed=True, profile=profilo)
    )
    monkeypatch.setattr("jobboard.store.load_applicant_info", lambda s: None)
    monkeypatch.setattr("jobboard.store.objects.upload", officina.upload)

    def esegui(*, upload_pdf: bool) -> None:
        cv_cmd.generate_command(11, upload_pdf=upload_pdf, out=None, lingua=None)

    return esegui


def test_jb_cv_generate_senza_upload_registra_il_consumo_e_lascia_la_candidatura(
    banca: _Banca, officina: _Officina, comando: Callable[..., None]
) -> None:
    riga = banca.candidatura(1, status=_STATO.APPROVED, submitted_at=None)
    comando(upload_pdf=False)
    assert _consumo(banca) == [(11, 1, 10, 5)]
    assert officina.caricati == []
    assert riga.status is _STATO.APPROVED


def test_jb_cv_generate_con_upload_rimette_il_cv_da_approvare(
    banca: _Banca, officina: _Officina, comando: Callable[..., None]
) -> None:
    """Sostituiva il PDF nel bucket senza toccare la riga: l'approvazione restava
    valida per un documento che nessuno aveva letto."""
    riga = banca.candidatura(1, status=_STATO.APPROVED, submitted_at=None)
    comando(upload_pdf=True)
    assert officina.caricati == ["101/cv.pdf"]
    assert riga.status is _STATO.CV_READY
    assert riga.cv_storage_path == "101/cv.pdf"
    assert riga.cv_language == "it"
    assert len(banca.eventi(ApplicationEventType.CV_GENERATED)) == 1


def test_jb_cv_generate_non_sovrascrive_il_pdf_spedito_durante_la_generazione(
    banca: _Banca, officina: _Officina, comando: Callable[..., None]
) -> None:
    riga = banca.candidatura(1, status=_STATO.NEEDS_HUMAN, submitted_at=None)

    def spedita() -> None:
        riga.status = _STATO.SUBMITTED

    officina.durante = spedita
    with pytest.raises(typer.Exit):
        comando(upload_pdf=True)
    assert officina.caricati == []
    assert _consumo(banca) == [(11, 1, 10, 5)]


def test_jb_cv_generate_bocciato_registra_il_consumo(
    banca: _Banca, officina: _Officina, comando: Callable[..., None]
) -> None:
    banca.candidatura(1, status=_STATO.DRAFT, submitted_at=None)
    officina.errore, officina.usi = GenerationError("inventato"), _DUE_CHIAMATE
    with pytest.raises(typer.Exit):
        comando(upload_pdf=False)
    assert _consumo(banca) == [(11, 2, 30, 10)]


# --- apply_to_job: lo stato segnato in dashboard mentre il form si prepara --------------------


@pytest.mark.parametrize(
    ("nel_frattempo", "atteso"),
    [
        (_STATO.APPROVED, _STATO.NEEDS_HUMAN),
        (_STATO.NEEDS_HUMAN, _STATO.NEEDS_HUMAN),
        (_STATO.SUBMITTED, _STATO.SUBMITTED),
        (_STATO.WITHDRAWN, _STATO.WITHDRAWN),
        (_STATO.CV_READY, _STATO.CV_READY),
    ],
)
def test_la_preparazione_non_sovrascrive_uno_stato_cambiato_nel_frattempo(
    nel_frattempo: ApplicationStatus,
    atteso: ApplicationStatus,
    banca: _Banca,
    impostazioni: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    riga = banca.candidatura(
        1, status=_STATO.APPROVED, submitted_at=None, cv_storage_path="101/cv.pdf", screenshots=[]
    )
    monkeypatch.setattr(impostazioni, "dry_run", True)
    monkeypatch.setattr(
        handlers, "load_profile", lambda s: SimpleNamespace(reviewed=True, profile=None)
    )
    monkeypatch.setattr(handlers, "load_candidate", lambda s: SimpleNamespace(answers=None))

    def avanza(ctx: Contesto, percentuale: int, messaggio: str) -> None:
        if percentuale == 90:
            riga.status = nel_frattempo

    monkeypatch.setattr(Contesto, "avanza", avanza)
    handlers.apply_to_job(
        Contesto(1, TaskType.APPLY, {"match_id": 11, "confirmed_new_company": True}, 1, 3)
    )
    assert riga.status is atteso
    assert len(banca.eventi(ApplicationEventType.PREPARED)) == 1


# --- apply_to_job: azienda nuova e tetto giornaliero ------------------------------------------


@pytest.fixture
def prepara(
    monkeypatch: pytest.MonkeyPatch, banca: _Banca, impostazioni: Settings
) -> Callable[..., dict[str, Any]]:
    """``apply_to_job`` in prova a vuoto sulla prima candidatura della banca."""
    banca.candidatura(
        1, status=_STATO.APPROVED, submitted_at=None, cv_storage_path="101/cv.pdf", screenshots=[]
    )
    monkeypatch.setattr(impostazioni, "dry_run", True)
    monkeypatch.setattr(
        handlers, "load_profile", lambda s: SimpleNamespace(reviewed=True, profile=None)
    )
    monkeypatch.setattr(handlers, "load_candidate", lambda s: SimpleNamespace(answers=None))

    def esegui(confermata: bool = False) -> dict[str, Any]:
        payload = {"match_id": 11, "confirmed_new_company": confermata}
        return handlers.apply_to_job(Contesto(1, TaskType.APPLY, payload, 1, 3))

    return esegui


def _evento(tipo: ApplicationEventType, **payload: Any) -> ApplicationEvent:
    return ApplicationEvent(event_type=tipo, occurred_at=_ADESSO, payload=payload)


_PREPARED = ApplicationEventType.PREPARED
_FALLITA = ApplicationEventType.PREPARE_FAILED


@pytest.mark.parametrize("stessa", [True, False], ids=["stessa candidatura", "altra candidatura"])
@pytest.mark.parametrize(
    ("evento", "contattata"),
    [
        pytest.param(None, False, id="solo un CV"),
        pytest.param(_evento(_PREPARED, tier="a_auto", dry_run=True), False, id="prova a vuoto"),
        pytest.param(_evento(_PREPARED, tier="c_manual", dry_run=False), False, id="solo il link"),
        pytest.param(_evento(_FALLITA, tier="b_assisted"), False, id="form non aperto"),
        pytest.param(_evento(_PREPARED, tier="b_assisted", dry_run=False), True, id="form aperto"),
    ],
)
def test_un_azienda_e_gia_contattata_solo_se_un_form_e_stato_aperto(
    evento: ApplicationEvent | None,
    contattata: bool,
    stessa: bool,
    prepara: Callable[..., dict[str, Any]],
    banca: _Banca,
) -> None:
    altra = banca.candidatura(2, status=_STATO.CV_READY, submitted_at=None)
    if evento:
        copia = _evento(evento.event_type, **(evento.payload or {}))
        (banca.coppie[0][0] if stessa else altra).events.append(copia)

    if contattata:
        prepara()
        return
    with pytest.raises(TaskError, match="conferma esplicita") as errore:
        prepara()
    assert errore.value.definitivo
    prepara(confermata=True)


def test_un_azienda_con_una_candidatura_spedita_non_chiede_conferma(
    prepara: Callable[..., dict[str, Any]], banca: _Banca
) -> None:
    banca.candidatura(2, status=_STATO.REJECTED)
    prepara()


def test_i_form_falliti_contano_nel_tetto_giornaliero(
    prepara: Callable[..., dict[str, Any]], banca: _Banca, impostazioni: Settings
) -> None:
    """Il browser si e' aperto lo stesso: e' quella l'azione da limitare."""
    impostazioni.daily_application_cap = 3
    riga = banca.coppie[0][0]
    riga.events.extend([_evento(_PREPARED), _evento(_FALLITA)])
    prepara(confermata=True)
    with pytest.raises(TaskError, match="tetto giornaliero"):
        prepara(confermata=True)


def test_il_tetto_giornaliero_riparte_a_mezzanotte_di_roma(
    prepara: Callable[..., dict[str, Any]],
    banca: _Banca,
    impostazioni: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alle 00:30 italiane la preparazione delle 23:00 e' di ieri, anche se in UTC no."""
    impostazioni.daily_application_cap = 1
    adesso = dt.datetime(2026, 12, 22, 23, 30, tzinfo=dt.UTC)
    monkeypatch.setattr(handlers, "utcnow", lambda: adesso)
    vecchia = _evento(_PREPARED)
    vecchia.occurred_at = adesso - dt.timedelta(hours=1, minutes=30)
    banca.coppie[0][0].events.append(vecchia)
    prepara(confermata=True)


# --- apply_to_job: il form che cade a meta' ----------------------------------------------------


@pytest.fixture
def browser_finto(
    prepara: Callable[..., dict[str, Any]],
    banca: _Banca,
    impostazioni: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Any], None]:
    """``apply_to_job`` fuori dalla prova a vuoto, con ``prepare_application`` finto."""
    impostazioni.dry_run = False
    monkeypatch.setattr(handlers, "download", lambda *a: None)
    monkeypatch.setattr("jobboard.apply.fields.build_plan", lambda *a, **k: None)
    banca.coppie[0][1].apply_url = "https://x/form"

    def esito(valore: Any) -> None:
        def finto(*args: Any, **kwargs: Any) -> Any:
            if isinstance(valore, Exception):
                raise valore
            return valore

        monkeypatch.setattr("jobboard.apply.browser.prepare_application", finto)

    return esito


def test_con_la_finestra_aperta_non_si_ritenta_e_si_puo_segnare_inviata(
    browser_finto: Callable[[Any], None],
    prepara: Callable[..., dict[str, Any]],
    banca: _Banca,
) -> None:
    """Ogni ritentativo apriva un'altra finestra coi dati dentro e consumava il tetto."""
    riga = banca.coppie[0][0]
    riga.was_dry_run = True  # una prova a vuoto di prima nasconderebbe «Segna come inviata»
    browser_finto(PrepareError("compilazione fallita: boom", finestra_aperta=True))

    with pytest.raises(TaskError, match="rimasta aperta") as errore:
        prepara(confermata=True)

    assert errore.value.definitivo
    assert riga.status is _STATO.NEEDS_HUMAN
    assert riga.was_dry_run is False
    assert "Segna come inviata" in riga.error
    assert "boom" in riga.error
    assert len(banca.eventi(_FALLITA)) == 1


def test_un_apertura_fallita_resta_ritentabile(
    browser_finto: Callable[[Any], None],
    prepara: Callable[..., dict[str, Any]],
    banca: _Banca,
) -> None:
    browser_finto(PrepareError("apertura di https://x/form fallita"))
    with pytest.raises(TaskError) as errore:
        prepara(confermata=True)
    assert not errore.value.definitivo
    assert banca.coppie[0][0].status is _STATO.APPROVED


def test_una_preparazione_senza_foto_non_salva_un_percorso_finto(
    browser_finto: Callable[[Any], None],
    prepara: Callable[..., dict[str, Any]],
    banca: _Banca,
) -> None:
    browser_finto(PrepareResult(filled=["first_name"], screenshot_path=None))
    esito = prepara(confermata=True)
    assert esito["screenshot_path"] is None
    assert banca.coppie[0][0].screenshots == []
    assert banca.coppie[0][0].status is _STATO.NEEDS_HUMAN


# --- consumo LLM: database giu' e profilo riletto -----------------------------------------------


@pytest.fixture
def consumo_non_scrivibile(monkeypatch: pytest.MonkeyPatch) -> None:
    def giu(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("database irraggiungibile")

    monkeypatch.setattr(handlers, "record_cv_usage", giu)


def test_un_consumo_non_registrato_non_rende_ritentabile_un_cv_bocciato(
    banca: _Banca, officina: _Officina, consumo_non_scrivibile: None
) -> None:
    """L'errore del ``finally`` sostituiva il ``TaskError`` definitivo: tre giri di chiamate."""
    banca.candidatura(1, status=_STATO.DRAFT, submitted_at=None)
    officina.errore = GenerationError("inventato")
    with pytest.raises(TaskError, match="inventato") as errore:
        _rigenera()
    assert errore.value.definitivo


def test_jb_cv_generate_bocciato_esce_pulito_anche_senza_database(
    banca: _Banca,
    officina: _Officina,
    comando: Callable[..., None],
    consumo_non_scrivibile: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    banca.candidatura(1, status=_STATO.DRAFT, submitted_at=None)
    officina.errore = GenerationError("inventato")
    with pytest.raises(typer.Exit):
        comando(upload_pdf=False)


def test_un_cv_riletto_che_il_modello_rifiuta_registra_il_consumo(
    banca: _Banca, monkeypatch: pytest.MonkeyPatch
) -> None:
    import jobboard.cv

    def rifiuta(documento: Any) -> None:
        raise LLMError("JSON non valido", LLMUsage("finto", 900, 30))

    monkeypatch.setattr(handlers, "download", lambda *a: None)
    monkeypatch.setattr(jobboard.cv, "extract", lambda p: SimpleNamespace(char_count=900))
    monkeypatch.setattr(jobboard.cv, "structure", rifiuta)
    with pytest.raises(LLMError):
        handlers.reparse_profile(
            Contesto(1, TaskType.REPARSE_PROFILE, {"storage_path": "cv/a.pdf"}, 1, 3)
        )
    assert _consumo(banca) == [(None, 1, 900, 30)]
