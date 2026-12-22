"""Test del reader IMAP (Fase 9.2): nessuna rete, nessuna connessione vera.

Di ``ImapMailbox`` si prova solo ciò che non richiede un server: con quali
garanzie apre la connessione e cosa fa di una mail illeggibile. Il resto —
correlazione, scelta fra candidature rivali, parsificazione — è puro.
"""

from __future__ import annotations

import datetime as dt
import ssl
from typing import Any

import pytest
from pydantic import SecretStr

from jobboard.config import Settings
from jobboard.tracking import imap_reader
from jobboard.tracking.imap_reader import (
    EmailHeader,
    Evidence,
    ImapMailbox,
    SentApplication,
    _decode,
    _parse_header,
    company_evidence,
    extract_text,
    looks_related,
    pick_by_title,
    select_related,
)

# --- looks_related -----------------------------------------------------------------


def test_token_dell_azienda_nel_mittente() -> None:
    assert looks_related(
        company_normalized="acme software", sender="hr@acmesoftware.com", subject="Ciao"
    )


def test_token_dell_azienda_nell_oggetto() -> None:
    assert looks_related(
        company_normalized="acme software",
        sender="recruiter42@gmail.com",
        subject="La tua candidatura in Acme",
    )


def test_nessun_token_in_comune_non_e_correlata() -> None:
    assert not looks_related(
        company_normalized="acme software", sender="newsletter@altrosito.it", subject="Offerte"
    )


def test_token_troppo_corti_non_bastano() -> None:
    """ "go" (da "Acme Spa" -> "go"? no — caso reale: nome breve) non deve dare falsi positivi."""
    assert not looks_related(company_normalized="go srl", sender="io@google.com", subject="")


def test_azienda_senza_token_utili_non_e_mai_correlata() -> None:
    assert not looks_related(company_normalized="", sender="chiunque@ovunque.com", subject="")


def _prova(azienda: str, mittente: str, oggetto: str = "") -> Evidence:
    return company_evidence(company_normalized=azienda, sender=mittente, subject=oggetto)


@pytest.mark.parametrize(
    ("mittente", "oggetto"),
    [
        ("noreply@altrosito.it", "Offerte del mese"),
        ("No Reply <no-reply@greenhouse.io>", "Your application to Beta"),
        ("Beta <do-not-reply@beta.com>", "Please do not reply"),
        ("GitHub <reply+abc123@reply.github.com>", "Build failed"),
    ],
)
def test_reply_non_corrisponde_a_ogni_noreply(mittente: str, oggetto: str) -> None:
    assert _prova("reply", mittente, oggetto) is Evidence.NONE


def test_reply_si_riconosce_dal_suo_dominio() -> None:
    assert _prova("reply", "Reply HR <noreply@reply.com>") is Evidence.DOMAIN
    assert _prova("reply", "careers@it.reply.it") is Evidence.DOMAIN


def test_un_nome_che_e_una_parola_comune_nel_testo_resta_un_dubbio() -> None:
    """ "You have a new reply" e "Your application to Reply" non si distinguono da qui."""
    assert _prova("reply", "no-reply@greenhouse.io", "Candidatura in Reply") is Evidence.WEAK
    assert _prova("reply", "forum@x.it", "You have a new reply") is Evidence.WEAK


def test_una_parola_generica_del_nome_non_basta() -> None:
    azienda = "capgemini engineering"
    assert _prova(azienda, "hr@altra.it", "Software Engineering Manager") is Evidence.NONE
    assert _prova(azienda, "jobs@engineering.it") is Evidence.NONE
    assert _prova(azienda, "Talent <hr@capgemini.com>") is Evidence.DOMAIN


@pytest.mark.parametrize(
    ("mittente", "oggetto"),
    [
        ("no-reply@greenhouse.io", "La tua candidatura in Acme"),
        ("Acme <no-reply@us.greenhouse-mail.io>", "Grazie per la candidatura"),
        ("Recruiting <noreply@acme.recruitee.com>", "Candidatura ricevuta"),
        ("acme@myworkday.com", "Candidatura ricevuta"),
    ],
)
def test_un_ats_terzo_che_nomina_l_azienda_resta_una_prova(mittente: str, oggetto: str) -> None:
    assert _prova("acme", mittente, oggetto) is Evidence.NAME


def test_un_nome_omonimo_di_una_parola_minuscola_e_solo_un_dubbio() -> None:
    """L'azienda "Prima" non e' nominata da "Esito prima selezione"."""
    assert _prova("prima", "hr@altra.it", "Esito prima selezione") is Evidence.WEAK


def test_solo_un_pezzo_del_nome_e_un_dubbio() -> None:
    """ "Deutsche Telekom" non e' Deutsche Bank: la mail si registra, lo stato resta."""
    assert _prova("deutsche bank", "Deutsche Telekom <hr@telekom.de>") is Evidence.WEAK


def test_un_dominio_col_nome_e_un_suffisso_resta_una_prova() -> None:
    """``finconsgroup.com`` e' Fincons; ``primark.com`` non e' Prima."""
    assert _prova("fincons", "hr@finconsgroup.com") is Evidence.NAME
    assert _prova("prima", "jobs@primark.com") is Evidence.NONE


def test_le_parole_si_confrontano_intere() -> None:
    assert _prova("intesa", "hr@altra.it", "Disintesa") is Evidence.NONE


# --- connessione ----------------------------------------------------------------------


class _FakeImap:
    """Una casella con due messaggi, il primo dei quali illeggibile."""

    def __init__(self, host: str, port: int, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def login(self, user: str, password: str) -> None: ...

    def select(self, mailbox: str, readonly: bool) -> None: ...

    def search(self, charset: None, *criteri: str) -> tuple[str, list[bytes]]:
        return "OK", [b"1 2"]

    def fetch(self, uid: bytes, parti: str) -> tuple[str, list[tuple[bytes, bytes]]]:
        return "OK", [(b"", uid)]


def _casella(monkeypatch: pytest.MonkeyPatch) -> ImapMailbox:
    monkeypatch.setattr(imap_reader.imaplib, "IMAP4_SSL", _FakeImap)
    return ImapMailbox(
        Settings(gmail_address="io@example.com", gmail_app_password=SecretStr("app-pass"))
    )


def test_la_connessione_verifica_il_certificato_e_ha_un_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Senza contesto ``imaplib`` accetta qualunque certificato; senza timeout una
    casella muta terrebbe ferma la coda per sempre."""
    conn: Any = _casella(monkeypatch)._conn
    contesto = conn.kwargs["ssl_context"]
    assert contesto.verify_mode is ssl.CERT_REQUIRED
    assert contesto.check_hostname
    assert conn.kwargs["timeout"] == 30


def test_un_header_illeggibile_si_scarta_e_gli_altri_si_leggono(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _parse(uid: str, grezzo: bytes) -> EmailHeader:
        if uid == "1":
            raise LookupError("unknown encoding")
        return _h(uid, sender="hr@acme.com")

    monkeypatch.setattr(imap_reader, "_parse_header", _parse)
    lette = _casella(monkeypatch).search_since(dt.date(2026, 12, 1))
    assert [h.uid for h in lette] == ["2"]


# --- parsing header ------------------------------------------------------------------


def _header_bytes(
    *,
    frm: str = "HR Acme <hr@acme.com>",
    subject: str = "La tua candidatura",
    date: str = "Mon, 1 Sep 2025 10:00:00 +0200",
    message_id: str = "<abc@acme.com>",
    in_reply_to: str | None = None,
) -> bytes:
    righe = [f"From: {frm}", f"Subject: {subject}", f"Date: {date}", f"Message-ID: {message_id}"]
    if in_reply_to:
        righe.append(f"In-Reply-To: {in_reply_to}")
    return ("\r\n".join(righe) + "\r\n\r\n").encode()


def test_parse_header_legge_i_campi_base() -> None:
    intestazione = _parse_header("42", _header_bytes())
    assert intestazione is not None
    assert intestazione.uid == "42"
    assert intestazione.message_id == "<abc@acme.com>"
    assert intestazione.sender == "HR Acme <hr@acme.com>"
    assert intestazione.subject == "La tua candidatura"
    assert intestazione.date.year == 2025


def test_parse_header_senza_data_viene_scartato() -> None:
    grezzo = b"From: hr@acme.com\r\nSubject: Ciao\r\n\r\n"
    assert _parse_header("1", grezzo) is None


def test_parse_header_data_senza_fuso_diventa_utc() -> None:
    intestazione = _parse_header("1", _header_bytes(date="Mon, 1 Sep 2025 10:00:00"))
    assert intestazione is not None
    assert intestazione.date.tzinfo is not None


def test_decode_gestisce_l_encoded_word_mime() -> None:
    # "Città" in UTF-8 base64, come lo manderebbe un client che codifica gli accenti.
    assert _decode("=?UTF-8?B?Q2l0dMOgIFJlY3J1aXRlcg==?=") == "Città Recruiter"


def test_un_oggetto_con_accenti_non_codificati_si_legge_lo_stesso() -> None:
    """Python chiama quel charset ``unknown-8bit``, che non e' un codec: era un LookupError."""
    grezzo = _header_bytes().replace(b"La tua candidatura", b"Novit\xe0 da Acme")
    intestazione = _parse_header("1", grezzo)
    assert intestazione is not None
    assert "da Acme" in intestazione.subject


def test_extract_text_preferisce_il_plain() -> None:
    grezzo = (
        b"Content-Type: multipart/alternative; boundary=X\r\n\r\n"
        b"--X\r\nContent-Type: text/plain\r\n\r\nTesto semplice\r\n"
        b"--X\r\nContent-Type: text/html\r\n\r\n<p>Testo <b>html</b></p>\r\n--X--\r\n"
    )
    assert extract_text(grezzo).strip() == "Testo semplice"


def test_extract_text_ripiega_sull_html_ripulito() -> None:
    grezzo = b"Content-Type: text/html\r\n\r\n<p>Ciao <b>Filippo</b></p>\r\n"
    assert "Ciao Filippo" in extract_text(grezzo)


# --- select_related / pick_by_title ----------------------------------------------------


def _h(
    uid: str,
    *,
    days_ago: int = 0,
    sender: str,
    subject: str = "",
    in_reply_to: tuple[str, ...] = (),
) -> EmailHeader:
    return EmailHeader(
        uid=uid,
        message_id=f"<{uid}@x>",
        sender=sender,
        subject=subject,
        date=dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago),
        in_reply_to=in_reply_to,
    )


def _inviata(id_: int, company: str = "acme", title: str = "Dev", **patch: Any) -> SentApplication:
    ieri = dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)
    base: dict[str, Any] = {
        "application_id": id_,
        "job_title": title,
        "company": company.title(),
        "company_normalized": company,
        "waiting": True,
        "submitted": ieri,
        "since": ieri,
    }
    return SentApplication(**{**base, **patch})


def _ids(esito: tuple[list[SentApplication], bool]) -> tuple[list[int], bool]:
    return [c.application_id for c in esito[0]], esito[1]


def test_select_related_scarta_prima_dell_invio() -> None:
    assert _ids(select_related(_h("1", days_ago=10, sender="hr@acme.com"), [_inviata(1)]))[0] == []
    assert _ids(select_related(_h("2", sender="hr@acme.com"), [_inviata(1)])) == ([1], True)


def test_select_related_per_thread_anche_senza_dominio() -> None:
    """Un recruiter risponde da Gmail personale: il dominio non basta, il thread sì."""
    risposta = _h("2", sender="mario.rossi@gmail.com", in_reply_to=("<1@x>",))
    assert _ids(
        select_related(risposta, [_inviata(1, known_message_ids=frozenset({"<1@x>"}))])
    ) == ([1], True)


def test_un_thread_nato_da_una_mail_dubbia_resta_dubbio() -> None:
    risposta = _h("2", sender="mario.rossi@gmail.com", in_reply_to=("<1@x>",))
    candidatura = _inviata(1, uncertain_message_ids=frozenset({"<1@x>"}))
    assert _ids(select_related(risposta, [candidatura])) == ([1], False)


def test_select_related_scarta_senza_dominio_ne_thread() -> None:
    assert _ids(select_related(_h("3", sender="news@altrosito.it"), [_inviata(1)]))[0] == []


def test_il_thread_distingue_due_candidature_nella_stessa_azienda() -> None:
    mail = _h("2", sender="hr@acme.com", in_reply_to=("<1@x>",))
    candidature = [_inviata(1), _inviata(2, known_message_ids=frozenset({"<1@x>"}))]
    assert _ids(select_related(mail, candidature)) == ([2], True)


def test_vince_la_prova_piu_forte() -> None:
    mail = _h("1", sender="Marco Ferrari <m.ferrari@beta.it>")
    assert _ids(select_related(mail, [_inviata(1, "ferrari"), _inviata(2, "beta")])) == ([2], True)


def test_il_titolo_distingue_e_il_piu_lungo_non_nomina_il_piu_corto() -> None:
    corta = _inviata(1, title="Backend Developer")
    lunga = _inviata(2, title="Senior Backend Developer")
    scelta = pick_by_title([corta, lunga], "Candidatura", "Per Senior Backend Developer: no.")
    assert scelta is lunga
    assert pick_by_title([corta, lunga], "Backend Developer", "") is corta


def test_titoli_assenti_o_uguali_non_distinguono() -> None:
    uguali = [_inviata(1, title="Developer"), _inviata(2, title="Developer")]
    assert pick_by_title(uguali, "Developer", "") is None
    assert pick_by_title([_inviata(1, title="A1"), _inviata(2, title="B2")], "Ciao", "") is None
