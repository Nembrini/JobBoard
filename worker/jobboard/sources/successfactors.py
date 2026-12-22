"""SAP SuccessFactors (Career Site Builder): il feed Google Jobs del sito di carriere.

Ogni sito SuccessFactors pubblica ``/googlefeed.xml``: tutti gli annunci in una GET,
descrizione completa compresa, senza chiave e senza paginazione. Le misure su
Technoprobe e sugli altri otto siti provati sono in
``research_notes/Ricerca ampia/successfactors_technoprobe.md``. Quello che il feed
**non** dice, e come ci si rimedia:

- **la data di pubblicazione.** Il feed ha solo ``g:expiration_date``, un valore a
  scorrimento (30 giorni dopo il controllo, uguale su tutti gli annunci). L'unica data
  vera e' ``<meta itemprop="datePosted">`` sulla pagina dell'annuncio, una GET a testa:
  si paga solo per gli annunci che non sono ancora in database;
- **la retribuzione.** ``g:salary`` non coincide con la forbice scritta nel testo
  (Osnago: 50000 contro 30.000-45.000) e non si sa da dove venga: vale come non
  dichiarato. Si dichiara solo la forbice che l'annuncio scrive per esteso;
- **il paese.** Sta dentro ``g:location``, in due forme, vedi :func:`country_of`.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
from collections.abc import Iterator
from typing import ClassVar
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from ..models.enums import AtsType, SalaryPeriod
from .ats import SITO_AZIENDALE, AtsBoardAdapter
from .base import (
    HttpClient,
    RawJob,
    SearchQuery,
    SourceError,
    SourceTemporaryError,
    register,
)

log = logging.getLogger(__name__)

_NS_GOOGLE = "{http://base.google.com/ns/1.0}"

#: Gli asset che SuccessFactors carica su ogni sito di carriere, anche su dominio
#: aziendale. Bastano a decidere se vale la pena provare il feed, che poi e' la prova.
_SEGNALI = re.compile(r"rmkcdn\.successfactors\.com|/platform/csb/", re.IGNORECASE)

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")

_MESI = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
#: ``Date.toString()`` di Java: ``Wed Dec 02 00:00:00 UTC 2026``. Niente ``strptime``:
#: ``%a`` e ``%b`` dipendono dalla lingua del sistema.
_DATA_JAVA = re.compile(r"^\w{3}\s+(\w{3})\s+(\d{1,2})\s+\d{1,2}:\d{2}:\d{2}\s+\w+\s+(\d{4})$")

#: La riga con la retribuzione e quella dopo: "Retribuzione annua" sta su una riga e
#: la cifra sulla successiva. Serve il simbolo dell'euro: senza, un numero qualsiasi
#: vicino a "RAL" (anni di esperienza, mensilita') diventerebbe una RAL.
_RETRIBUZIONE = re.compile(
    r"\b(?:retribuzione|ral|stipendio|salary|compensation)\b[^\n]*(?:\n[^\n]*)?", re.IGNORECASE
)
_VALUTA = re.compile(r"€|\beur(?:o)?\b", re.IGNORECASE)
_NUM = r"(?:\d{1,3}(?:[.,]\d{3})+|\d+)(?:\s*[kK]\b)?"
_MONETA = rf"(?:(?:€|\beur(?:o)?\b)\s*)?{_NUM}(?:\s*(?:€|\beur(?:o)?\b))?"
#: Una cifra o una forbice ("30.000€ - 45.000€", "30.000 - 35.000 euro"); che abbia
#: la valuta lo si controlla dopo, sull'espressione intera.
_IMPORTO = re.compile(
    rf"{_MONETA}(?:\s*(?:[-\u2013\u2014]|\ba\b|\bto\b)\s*{_MONETA})?", re.IGNORECASE
)
#: Quello che sta prima dell'importo e lo toglie dalla retribuzione.
_NON_RETRIBUZIONE = re.compile(
    r"buon[oi]|ticket|welfare|benefit|bonus|premi|rimbors|fringe", re.IGNORECASE
)
_A_CAPO = re.compile(r"</?(?:p|div|h[1-6]|li|ul|ol|br|tr)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")


def parse_date_posted(testo: str) -> dt.datetime | None:
    """``Wed Dec 02 00:00:00 UTC 2026`` -> mezzanotte UTC di quel giorno."""
    trovato = _DATA_JAVA.match(testo.strip())
    if not trovato or trovato.group(1).lower() not in _MESI:
        return None
    mese = _MESI.index(trovato.group(1).lower()) + 1
    try:
        return dt.datetime(int(trovato.group(3)), mese, int(trovato.group(2)), tzinfo=dt.UTC)
    except ValueError:
        return None


def country_of(luogo: str) -> str | None:
    """Il paese di ``g:location``, che ha due forme.

    ``Città, SIGLA, IT`` per l'Italia e ``Città, PH, CAP`` all'estero: li' il terzo
    campo e' il codice postale e il paese sta al secondo posto. La sigla di provincia
    non e' un paese (e' l'errore descritto da Stapply, issue #674): per questo il
    secondo campo conta solo quando il terzo non e' di due lettere.
    """
    pezzi = [p.strip() for p in luogo.split(",")]

    def _codice(p: str) -> bool:
        return len(p) == 2 and p.isalpha()

    if len(pezzi) >= 3 and _codice(pezzi[2]):
        return pezzi[2].upper()
    # Con due soli campi il secondo e' una sigla di provincia ("Agrate, MB"), e
    # molte (LC, CO, NO, AL...) sono anche codici ISO: non e' un paese.
    if len(pezzi) >= 3 and _codice(pezzi[1]):
        return pezzi[1].upper()
    return None


def split_title_location(titolo: str, luogo: str) -> str:
    """Il titolo senza il luogo, che il feed ripete fra parentesi in coda.

    Si toglie solo se e' proprio quello di ``g:location``: "Dev (Junior)" non perde
    la sua parentesi.
    """
    if not luogo:
        return titolo
    return re.sub(rf"\s*\({re.escape(luogo)}\)\s*$", "", titolo)


def parse_feed(testo: str) -> list[dict[str, str]]:
    """Gli ``item`` del feed, ciascuno come ``{"title": ..., "g:id": ...}``."""
    try:
        radice = ElementTree.fromstring(testo)
    except ElementTree.ParseError as exc:
        raise SourceError(f"il feed non e' XML: {exc}") from exc
    # Una pagina di manutenzione in HTML ben formato e' XML valido: senza questo
    # controllo una board in manutenzione risulterebbe "senza annunci" e basta.
    if radice.tag != "rss":
        raise SourceError(f"il feed non e' un RSS (radice <{radice.tag}>)")

    voci = []
    for item in radice.iter("item"):
        voce = {}
        for figlio in item:
            if figlio.tag.startswith(_NS_GOOGLE):
                voce["g:" + figlio.tag.removeprefix(_NS_GOOGLE)] = (figlio.text or "").strip()
            elif "}" not in figlio.tag:
                voce[figlio.tag] = (figlio.text or "").strip()
        voci.append(voce)
    return voci


def _host(url: str) -> str | None:
    """L'host di una board incollata, minuscolo e senza porta ne' percorso."""
    grezzo = url.strip()
    if "://" not in grezzo:
        grezzo = f"https://{grezzo}"
    try:
        host = (urlsplit(grezzo).hostname or "").lower()
    except ValueError:
        return None
    return host if _HOST.match(host) else None


def riconosci_successfactors(url: str, http: HttpClient) -> tuple[str, str | None] | None:
    """``(token, nome azienda)`` se l'URL e' un sito SuccessFactors, altrimenti ``None``.

    Prima la pagina: se non ha gli asset di SuccessFactors il feed non si prova
    nemmeno, perche' ogni sito fatto in casa risponderebbe 404 a una richiesta in
    piu'. Poi il feed, che e' la prova vera: 200, un RSS, un ``g:id``. Il nome
    dell'azienda e' ``g:employer`` del primo annuncio.

    Un guasto temporaneo (timeout, 5xx) **non** diventa ``None``: la board non e'
    «in attesa», va solo riprovata. Lo propaga ``SourceTemporaryError``.
    """
    host = _host(url)
    if host is None:
        return None
    indirizzo = url.strip() if "://" in url else f"https://{url.strip()}"
    try:
        pagina = http.get_text(indirizzo)
        if not _SEGNALI.search(pagina):
            return None
        voci = parse_feed(http.get_text(f"https://{host}/googlefeed.xml"))
    except SourceTemporaryError:
        raise
    except SourceError:
        return None
    prima = next((v for v in voci if v.get("g:id")), None)
    if prima is None:
        return None
    return host, prima.get("g:employer") or None


def _ral_nel_testo(descrizione_html: str) -> str | None:
    """La forbice scritta accanto alla parola «retribuzione», solo quella.

    Al parser di sempre (``pipeline.salary``, che prende il primo numero che trova)
    si passa la sola espressione monetaria, mai la riga: "Buono pasto 7€" dopo
    "retribuzione da definire" sarebbe diventato una RAL di 7 euro l'ora. Una cifra
    non dichiarata non deve mai finire nella colonna RAL, quindi nel dubbio ``None``:
    un importo conta solo se ha la valuta attaccata, non sta in una riga di
    buoni/welfare/benefit e, letto da solo, e' compatibile con una RAL annua.
    """
    # Qui e non in testa al modulo: ``pipeline`` importa ``sources``, e il ciclo
    # farebbe cadere chi importa ``jobboard.sources`` per primo.
    from ..pipeline import salary

    testo = _TAG.sub("", _A_CAPO.sub("\n", descrizione_html))
    testo = re.sub(r"\n\s*", "\n", html.unescape(testo))
    for blocco in _RETRIBUZIONE.finditer(testo):
        for importo in _IMPORTO.finditer(blocco.group()):
            if not _VALUTA.search(importo.group()):
                continue
            prima = blocco.group()[: importo.start()].rsplit("\n", 1)[-1]
            if _NON_RETRIBUZIONE.search(prima):
                continue
            # Soglia della RAL annua: sotto i 10.000 il parser li prende per euro
            # l'ora o non sa dire il periodo, e non e' una RAL ("1.500€" di welfare).
            if salary.parse(importo.group()).period is SalaryPeriod.YEARLY:
                return importo.group()
    return None


def _link_della_board(link: str, token: str) -> bool:
    """``True`` se ``link`` e' una pagina http(s) dell'host della board.

    Il link finisce in una GET per la data e in ``apply_url``, che Playwright apre
    poi per davvero: un feed non puo' mandarci su un altro sito. Passa da
    ``httpx.URL`` perche' e' lo stesso parser che userebbe la GET: un link che lui
    rifiuta (``InvalidURL``) farebbe cadere l'intera fonte, non solo l'annuncio.
    """
    try:
        url = httpx.URL(link)
    except httpx.InvalidURL:
        return False
    return url.scheme in ("http", "https") and url.host.lower() == token.lower()


def _data_dalla_pagina(url: str, http: HttpClient) -> dt.datetime | None:
    try:
        pagina = http.get_text(url)
    except SourceError as exc:
        # Un annuncio senza data e' ancora un annuncio: non si butta per questo.
        log.info("successfactors: data non letta da %s (%s)", url, exc)
        return None
    for meta in re.finditer(r"<meta\b[^>]*>", pagina, re.IGNORECASE):
        if "datePosted" not in meta.group():
            continue
        if contenuto := re.search(r"content=[\"']([^\"']+)[\"']", meta.group()):
            return parse_date_posted(contenuto.group(1))
    return None


@register
class SuccessFactorsAdapter(AtsBoardAdapter):
    slug = "successfactors"
    display_name = "SAP SuccessFactors"
    ats_type = AtsType.SUCCESSFACTORS
    # Piu' lento degli altri ATS: oltre al feed c'e' una GET per ogni annuncio nuovo,
    # sul sito dell'azienda e non su un'API pensata per essere letta.
    default_rate_limit_per_min = 20
    usa_noti: ClassVar[bool] = True

    def fetch(self, query: SearchQuery, http: HttpClient) -> Iterator[RawJob]:
        # La data si legge dopo il filtro sul titolo, non dentro ``fetch_board``:
        # su una board da 360 annunci quelli pertinenti sono una frazione, e ogni
        # pagina in piu' costa una richiesta al sito dell'azienda.
        # ponytail: un annuncio la cui pagina non risponde resta senza data per sempre
        # (alla run dopo e' "noto"); riprovare richiede di sapere chi e' senza data.
        for annuncio in super().fetch(query, http):
            if annuncio.external_id not in self.noti:
                annuncio.posted_at = _data_dalla_pagina(annuncio.url, http)
            yield annuncio

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        for voce in parse_feed(http.get_text(f"https://{token}/googlefeed.xml")):
            job_id, titolo, link = voce.get("g:id"), voce.get("title"), voce.get("link")
            if not (job_id and titolo and link and _link_della_board(link, token)):
                continue
            luogo = voce.get("g:location", "")
            # Il feed dice due volte "escapato": una per il CDATA, una per l'HTML.
            descrizione = html.unescape(voce.get("description", ""))

            yield RawJob(
                source=self.slug,
                external_id=f"{token}:{job_id}",
                title=split_title_location(titolo, luogo),
                company=self.company_name(token, voce.get("g:employer")),
                url=link,
                description=descrizione,
                location=luogo or None,
                country=country_of(luogo),
                salary_text=_ral_nel_testo(descrizione),
                apply_url=link,
                ats_type=self.ats_type,
                publisher=SITO_AZIENDALE,
                ats_board_token=token,
                ats_job_id=job_id,
                raw=voce,
            )
