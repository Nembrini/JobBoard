"""Lettura IMAP a scope ristretto delle risposte dei recruiter (Fase 9.2).

**Non scansiona la casella intera.** Ogni ricerca parte da ``SINCE`` la data
della candidatura (o dell'ultimo controllo, se successiva): una casella
personale ha anni di posta che non riguardano nessuna candidatura, e
leggerla tutta a ogni giro sarebbe sia inutile sia — aprendo ogni mail di
chiunque altro scriva a quell'indirizzo — una violazione di scope che nessuna
candidatura giustifica.

**Non conserva il corpo delle mail non correlate.** L'``IMAP4.fetch`` per gli
header (``BODY.PEEK[HEADER...]``) e quello per il corpo (``BODY.PEEK[]``)
sono due chiamate separate apposta: si scaricano tutti gli header nella
finestra di tempo, si scarta subito chi non supera :func:`looks_related`, e
solo per chi resta si fa la seconda chiamata che porta il testo. ``PEEK`` in
entrambe non marca i messaggi come letti — il worker legge una casella che
resta anche quella di Filippo.

**La correlazione pesa le prove, non si limita a trovarle.** Il nome
dell'azienda può comparire nel dominio del mittente, nel nome visualizzato,
nell'oggetto; oppure la mail risponde a un thread già riconosciuto, anche da un
indirizzo Gmail personale. Sono prove di forza diversa (:class:`Evidence`), e
**un rifiuto attribuito alla candidatura sbagliata è peggio di uno non
attribuito**: chiude una candidatura viva e spegne il suo promemoria. Prima si
cercava il nome come pezzo di testo, e «Reply» compariva in ogni ``noreply@``.
Oggi una prova debole, o due candidature che la mail non distingue, producono
un evento in timeline e nessun cambio di stato.
"""

from __future__ import annotations

import datetime as dt
import email
import imaplib
import logging
import re
import ssl
from collections.abc import Sequence
from dataclasses import dataclass, field
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
from enum import IntEnum
from typing import Protocol

from ..config import Settings
from ..pipeline.text import html_to_text, normalize_company, normalize_key

log = logging.getLogger(__name__)


class ImapError(RuntimeError):
    """La connessione o la ricerca IMAP è fallita: credenziali, rete, mailbox assente."""


@dataclass(frozen=True)
class EmailHeader:
    """Quel poco che serve per decidere *se* leggere una mail, non il contenuto."""

    uid: str
    message_id: str
    sender: str
    subject: str
    date: dt.datetime
    #: ``In-Reply-To`` + ``References``, per la correlazione per thread.
    in_reply_to: tuple[str, ...] = field(default_factory=tuple)


class Evidence(IntEnum):
    """Quanto una mail dimostra di riguardare un'azienda. In ordine di forza."""

    NONE = 0
    #: Un pezzo del nome, o un nome che è anche una parola comune.
    WEAK = 1
    #: Il nome per intero: nel nome visualizzato, nell'oggetto, nell'indirizzo
    #: che un ATS terzo assegna al cliente (``acme.recruitee.com``).
    NAME = 2
    #: Spedita dal dominio dell'azienda.
    DOMAIN = 3
    #: Risponde a una mail già attribuita con certezza a questa candidatura.
    THREAD = 4


@dataclass(frozen=True)
class SentApplication:
    """Una candidatura spedita, con quel che serve per attribuirle una mail.

    Comprende anche quelle chiuse (``waiting`` falso): non ricevono più niente,
    ma restano rivali — senza, una mail su una candidatura già chiusa
    sembrerebbe riguardare l'unica rimasta aperta nella stessa azienda.
    """

    application_id: int
    job_title: str
    company: str
    company_normalized: str
    waiting: bool
    #: Quando è partita: una mail precedente non può riguardarla.
    submitted: dt.date
    #: Da quando cercare: l'ultimo controllo, o ``submitted`` se non ce n'è uno.
    since: dt.date
    known_message_ids: frozenset[str] = frozenset()
    #: Mail registrate senza certezza: un thread che parte da qui resta un dubbio.
    uncertain_message_ids: frozenset[str] = frozenset()

    def awaits(self, header: EmailHeader) -> bool:
        return self.waiting and header.date >= _inizio(self.since)


class MailboxClient(Protocol):
    """L'unica cosa che serve da un client IMAP — astratta per i test.

    ``ImapMailbox`` sotto è l'unica implementazione vera; i test usano un
    finto in memoria, come ``_FakeSmtp`` fa per ``notify.mailer``.
    """

    def search_since(self, since: dt.date) -> list[EmailHeader]:
        """Solo header, di tutti i messaggi arrivati da ``since`` in poi."""

    def fetch_body(self, uid: str) -> str:
        """Il testo semplice di un messaggio già scelto come correlato."""

    def close(self) -> None: ...


class ImapMailbox:
    """Wrapper minimo su ``imaplib.IMAP4_SSL``, sola lettura su INBOX.

    Le stesse credenziali dell'SMTP di ``notify.mailer``
    (``GMAIL_ADDRESS``/``GMAIL_APP_PASSWORD``): una App Password di Gmail vale
    per entrambi i protocolli, non serve una seconda chiave.
    """

    def __init__(self, settings: Settings) -> None:
        try:
            settings.require("gmail_address", "gmail_app_password")
            # Il contesto di default di ``imaplib`` non verifica il certificato: chi si
            # mette in mezzo si finge Gmail e riceve la App Password. E senza timeout
            # una casella che smette di rispondere tiene ferma tutta la coda.
            self._conn = imaplib.IMAP4_SSL(
                settings.imap_host,
                settings.imap_port,
                ssl_context=ssl.create_default_context(),
                timeout=30,
            )
            self._conn.login(settings.gmail_address, settings.gmail_app_password.get_secret_value())
            # readonly=True e' la seconda meta' della promessa "non marca come
            # letto": IMAP la applica gia' senza, ma un client futuro che
            # smettesse di usare PEEK per errore resterebbe comunque bloccato
            # dal server, non solo dalla disciplina di chi scrive le query.
            self._conn.select("INBOX", readonly=True)
        except (imaplib.IMAP4.error, OSError, RuntimeError) as exc:
            # RuntimeError e' quella di ``settings.require``: una chiave
            # mancante non e' diversa, per chi chiama, da un server
            # irraggiungibile — in entrambi i casi non si legge la posta.
            raise ImapError(f"connessione IMAP fallita: {exc}") from exc

    def search_since(self, since: dt.date) -> list[EmailHeader]:
        criterio = since.strftime("%d-%b-%Y")
        try:
            status, dati = self._conn.search(None, "SINCE", criterio)
            if status != "OK":
                raise ImapError(f"ricerca IMAP fallita: {status}")

            intestazioni: list[EmailHeader] = []
            for uid_bytes in dati[0].split():
                uid = uid_bytes.decode()
                campi = "(FROM SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES)"
                stato_fetch, righe = self._conn.fetch(
                    uid_bytes, f"(BODY.PEEK[HEADER.FIELDS {campi}])"
                )
                if stato_fetch != "OK" or not righe or not isinstance(righe[0], tuple):
                    continue
                try:
                    intestazione = _parse_header(uid, righe[0][1])
                except Exception:
                    # Gli header li scrive chiunque ci mandi posta: uno malformato
                    # costa quella mail, non la lettura di tutte le altre.
                    log.warning("header della mail %s illeggibile, scartata", uid, exc_info=True)
                    continue
                if intestazione is not None:
                    intestazioni.append(intestazione)
            return intestazioni
        except (imaplib.IMAP4.error, OSError) as exc:
            raise ImapError(f"lettura header IMAP fallita: {exc}") from exc

    def fetch_body(self, uid: str) -> str:
        try:
            # Il messaggio intero, non solo ``BODY[TEXT]``: quest'ultimo
            # restituirebbe il MIME multipart grezzo (boundary comprese) invece
            # del testo leggibile, perche' scegliere fra ``text/plain`` e
            # ``text/html`` richiede di parsare la struttura, non solo il corpo.
            status, righe = self._conn.fetch(uid, "(BODY.PEEK[])")
            if status != "OK" or not righe or not isinstance(righe[0], tuple):
                return ""
            return extract_text(righe[0][1])
        except (imaplib.IMAP4.error, OSError) as exc:
            raise ImapError(f"lettura corpo IMAP fallita: {exc}") from exc

    def close(self) -> None:
        try:
            self._conn.close()
            self._conn.logout()
        except (imaplib.IMAP4.error, OSError):
            # Chiusura best-effort: un server che ha gia' tagliato la
            # connessione non deve far fallire un task che ha comunque
            # gia' letto quello che gli serviva.
            pass


#: Parole che stanno in un nome d'azienda senza identificarla: "engineering" da
#: solo non vuol dire Capgemini Engineering, "reply" non vuol dire Reply.
_GENERICHE = frozenset(
    {
        "reply", "mail", "email", "news", "newsletter", "info", "team", "jobs", "careers",
        "career", "lavoro", "work", "talent", "recruiting", "recruitment", "people",
        "engineering", "software", "solution", "solutions", "consulting", "service", "services",
        "system", "systems", "technology", "technologies", "tech", "digital", "data", "cloud",
        "network", "networks", "media", "studio", "labs", "innovation", "security", "design",
        "online", "global", "partners", "management", "business", "finance", "energy", "smart",
        "bank", "banca", "banco", "insurance", "assicurazioni", "informatica", "ingegneria",
        "consulenza", "servizi", "soluzioni", "sistemi", "tecnologie", "gruppo", "societa",
        "associati", "universita", "istituto", "fondazione", "italiana", "italiano", "italian",
        "milano", "roma", "europa",
    }
)  # fmt: skip

_INDIRIZZO = re.compile(r"([^\s<>\"@]+)@([\w.-]+)")
#: "No Reply" come nome visualizzato, "do not reply" nell'oggetto.
_NON_RISPONDERE = re.compile(r"\b(?:do[\s_-]*not|no)[\s_-]*reply\b", re.IGNORECASE)
#: Secondi livelli dei suffissi nazionali: in ``acme.co.uk`` il nome è ``acme``.
_SECONDO_LIVELLO = frozenset({"co", "com", "org", "net", "gov", "ac"})


def looks_related(*, company_normalized: str, sender: str, subject: str) -> bool:
    """Se la mail nomina l'azienda, con qualunque grado di certezza."""
    return (
        company_evidence(company_normalized=company_normalized, sender=sender, subject=subject)
        > Evidence.NONE
    )


def company_evidence(*, company_normalized: str, sender: str, subject: str) -> Evidence:
    """Quanto mittente e oggetto dimostrano che la mail viene da quell'azienda.

    Sempre parole intere. Sotto le quattro lettere un nome non si cerca nemmeno:
    restano quasi solo sigle, che compaiono ovunque.
    """
    unito = company_normalized.replace(" ", "")
    if len(unito) < 4:
        return Evidence.NONE
    distintive = {t for t in company_normalized.split() if len(t) >= 4 and t not in _GENERICHE}

    # L'ultimo indirizzo: il nome visualizzato puo' contenerne un altro.
    indirizzo = next(reversed(list(_INDIRIZZO.finditer(sender))), None)
    locale, dominio = indirizzo.groups() if indirizzo else ("", "")
    visualizzato = _NON_RISPONDERE.sub(" ", sender[: indirizzo.start()] if indirizzo else sender)
    oggetto = _NON_RISPONDERE.sub(" ", subject)

    principale, sottodomini = _dividi_dominio(dominio)
    chiave = normalize_company(principale).replace(" ", "")
    if chiave == unito or chiave in distintive:
        return Evidence.DOMAIN

    nel_nome = _contiene(visualizzato, company_normalized)
    nell_oggetto = _contiene(oggetto, company_normalized)
    if not distintive:
        # Un nome fatto solo di parole comuni ("Reply", "Digital Solutions")
        # nel testo non dimostra niente: al di fuori del dominio e' un dubbio.
        prima = company_normalized.split()[0]
        trovato = nel_nome or nell_oggetto or (len(prima) >= 4 and _contiene(visualizzato, prima))
        return Evidence.WEAK if trovato else Evidence.NONE

    if nel_nome or unito in {_unito(p) for p in (locale, *sottodomini)}:
        return Evidence.NAME
    if any(chiave.startswith(t) and _e_suffisso(chiave.removeprefix(t)) for t in distintive):
        return Evidence.NAME
    if nell_oggetto and (" " in company_normalized or _nome_proprio(oggetto, unito)):
        return Evidence.NAME

    parole = normalize_key(" ".join((visualizzato, oggetto, locale, dominio))).split()
    return Evidence.WEAK if distintive.intersection(parole) else Evidence.NONE


def _dividi_dominio(dominio: str) -> tuple[str, list[str]]:
    """``careers.acme.co.uk`` -> ``("acme", ["careers"])``."""
    parti = dominio.lower().strip(".").split(".")
    if len(parti) < 2:
        return "", []
    fine = -3 if len(parti) > 2 and parti[-2] in _SECONDO_LIVELLO else -2
    return parti[fine], parti[:fine]


def _e_suffisso(resto: str) -> bool:
    """Se quello che segue il nome in un dominio non ne fa un'altra azienda:
    ``finconsgroup`` è Fincons, ``primark`` non è Prima."""
    return resto in _GENERICHE or normalize_company(f"x {resto}") == "x"


def _unito(testo: str) -> str:
    return normalize_key(testo).replace(" ", "")


def _contiene(testo: str, frase: str) -> bool:
    return f" {frase} " in f" {normalize_key(testo)} "


def _nome_proprio(oggetto: str, nome: str) -> bool:
    """Se ``nome`` compare nell'oggetto con la maiuscola, e non perché apre la frase.

    Un'azienda può chiamarsi "Prima" o "Subito": "Esito prima selezione" non la
    nomina, "Candidatura in Prima" sì.
    """
    return not oggetto.isupper() and any(
        parola[0].isupper() and normalize_key(parola) == nome
        for parola in re.findall(r"\w+", oggetto)[1:]
    )


def select_related(
    header: EmailHeader, sent: Sequence[SentApplication]
) -> tuple[list[SentApplication], bool]:
    """Le candidature a cui la mail può riferirsi, e se la prova è certa.

    Tornano solo quelle con la prova più forte: se una mail arriva dal dominio di
    Beta, che la firmi un Marco Ferrari non la rende una risposta della Ferrari.
    Più di una vuol dire che resta da scegliere (:func:`pick_by_title`).

    Puro, senza I/O: il gestore fa **una** ricerca IMAP con la data più antica fra
    le candidature in attesa — una per ciascuna sarebbe lento e non necessario — e
    passa di qui ogni header prima di decidere se scaricarne il corpo.
    """
    prove = {
        c.application_id: _evidence(header, c) for c in sent if header.date >= _inizio(c.submitted)
    }
    massima = max(prove.values(), default=Evidence.NONE)
    if massima is Evidence.NONE:
        return [], False
    return [c for c in sent if prove.get(c.application_id) is massima], massima >= Evidence.NAME


def pick_by_title(
    sent: Sequence[SentApplication], subject: str, body: str
) -> SentApplication | None:
    """L'unica candidatura il cui titolo compare nella mail, o ``None`` se non distingue.

    Prima l'oggetto: il corpo può citare anche le altre posizioni aperte.
    """
    for testo in (subject, body):
        resto = f" {normalize_key(testo)} "
        nominati = set()
        # Dal titolo più lungo, e togliendolo dal testo una volta trovato:
        # "Senior Backend Developer" non nomina anche "Backend Developer".
        for titolo in sorted({normalize_key(c.job_title) for c in sent}, key=len, reverse=True):
            if titolo and f" {titolo} " in resto:
                nominati.add(titolo)
                resto = resto.replace(f" {titolo} ", " | ")
        scelte = [c for c in sent if normalize_key(c.job_title) in nominati]
        if scelte:
            return scelte[0] if len(scelte) == 1 else None
    return None


def _evidence(header: EmailHeader, candidatura: SentApplication) -> Evidence:
    if candidatura.known_message_ids.intersection(header.in_reply_to):
        return Evidence.THREAD
    prova = company_evidence(
        company_normalized=candidatura.company_normalized,
        sender=header.sender,
        subject=header.subject,
    )
    if candidatura.uncertain_message_ids.intersection(header.in_reply_to):
        return max(prova, Evidence.WEAK)
    return prova


def _inizio(giorno: dt.date) -> dt.datetime:
    return dt.datetime.combine(giorno, dt.time.min, tzinfo=dt.UTC)


def _parse_header(uid: str, grezzo: bytes) -> EmailHeader | None:
    messaggio = email.message_from_bytes(grezzo)

    data = _parse_date(messaggio.get("Date"))
    if data is None:
        # Senza una data attendibile non si puo' verificare che il messaggio
        # sia successivo alla candidatura: si scarta piuttosto che rischiare
        # di trattare come nuova una mail di anni fa che il server ha comunque
        # restituito.
        return None

    message_id = (messaggio.get("Message-ID") or "").strip()
    riferimenti = " ".join(
        filter(None, (messaggio.get("In-Reply-To"), messaggio.get("References")))
    ).split()

    return EmailHeader(
        uid=uid,
        message_id=message_id,
        sender=_decode(messaggio.get("From") or ""),
        subject=_decode(messaggio.get("Subject") or ""),
        date=data,
        in_reply_to=tuple(riferimenti),
    )


def _parse_date(valore: str | None) -> dt.datetime | None:
    if not valore:
        return None
    try:
        parsata = parsedate_to_datetime(valore)
    except (TypeError, ValueError):
        return None
    # Un header ``Date`` senza fuso (raro, ma capita con mailer mal
    # configurati) darebbe un datetime naive: confrontarlo con la soglia
    # sempre UTC di `select_related` solleverebbe TypeError. Si assume UTC
    # invece di scartare il messaggio.
    return parsata if parsata.tzinfo is not None else parsata.replace(tzinfo=dt.UTC)


def _decode(intestazione: str) -> str:
    """``From``/``Subject`` possono arrivare MIME-encoded (``=?UTF-8?B?...?=``)."""
    return "".join(
        _decode_bytes(pezzo, codifica) if isinstance(pezzo, bytes) else pezzo
        for pezzo, codifica in decode_header(intestazione)
    )


def extract_text(messaggio_grezzo: bytes) -> str:
    """``text/plain`` se c'è, altrimenti ``text/html`` ripulito con lo stesso
    convertitore delle job description (``pipeline.text.html_to_text``): una
    risposta di recruiter è spesso solo HTML, e il classificatore lavora su
    testo, non su tag.
    """
    messaggio = email.message_from_bytes(messaggio_grezzo)

    html: str | None = None
    for parte in messaggio.walk():
        if parte.is_multipart():
            continue
        tipo = parte.get_content_type()
        if tipo == "text/plain":
            return _decode_part(parte).strip()
        if tipo == "text/html" and html is None:
            html = _decode_part(parte)

    return html_to_text(html) if html else ""


def _decode_part(parte: Message) -> str:
    payload = parte.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return str(parte.get_payload())
    return _decode_bytes(payload, parte.get_content_charset())


def _decode_bytes(grezzo: bytes, codifica: str | None) -> str:
    try:
        return grezzo.decode(codifica or "utf-8", errors="replace")
    except LookupError:
        # Un charset dichiarato ma sconosciuto a Python, oppure ``unknown-8bit``:
        # e' cosi' che ``email`` chiama gli accenti scritti senza codificarli.
        return grezzo.decode("utf-8", errors="replace")
