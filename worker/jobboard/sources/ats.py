"""Board ATS delle singole aziende: Greenhouse, Lever, Ashby, Workable.

Sono le fonti con i dati migliori dell'intero sistema, per tre motivi:

1. **La descrizione è completa**, non un estratto da aggregatore.
2. **Il link è quello del form vero**, non un reindirizzamento: è la condizione
   che abilita la candidatura automatica di Tier A (Fase 7).
3. **Nessuna chiave API**: gli endpoint delle job board sono pubblici perché
   servono a far girare il sito di carriere dell'azienda.

Il prezzo è che vanno seguite azienda per azienda: le board seguite stanno nella
tabella ``board`` (pagina «Aziende» in dashboard), e ognuna ha il suo *board
token*, cioè il nome dell'azienda nell'URL della sua pagina lavora-con-noi. Una
board che sparisce non deve fermare le altre, quindi ogni token è isolato (vedi
``SourceAdapter.fetch_each``).
"""

from __future__ import annotations

import html
import logging
import re
from abc import abstractmethod
from collections.abc import Iterable, Iterator
from typing import Any, ClassVar

from ..models.enums import AtsType
from .base import (
    HttpClient,
    RawJob,
    SearchQuery,
    SourceAdapter,
    SourceError,
    from_epoch_ms,
    parse_iso,
    register,
    title_matches,
)

log = logging.getLogger(__name__)

#: Lunghezza della colonna ``job.location_raw``.
_MAX_LOCATION = 400

#: ``publisher`` di ogni annuncio letto da una board diretta, qualunque ATS ci sia
#: dietro: la colonna Fonte dice *dove* vive l'annuncio, l'ATS resta in
#: ``ats_type`` e decide come ci si candida.
SITO_AZIENDALE = "Sito aziendale"


def join_locations(sedi: Iterable[object]) -> str | None:
    """Tutte le sedi in una stringa, separate da "; ", la principale per prima.

    Tenere solo la principale faceva sparire Milano da ogni annuncio di un'azienda
    con la sede a Londra. Una sede che non entra nella colonna si salta intera:
    tagliata a meta' diventerebbe un luogo che non esiste.
    """
    uniche: dict[str, str] = {}
    for sede in sedi:
        # Greenhouse elenca gia' piu' sedi in un campo solo, con lo stesso separatore.
        for pezzo in str(sede or "").split(";"):
            if luogo := pezzo.strip():
                uniche.setdefault(luogo.lower(), luogo)

    testo = ""
    for luogo in uniche.values():
        nuovo = f"{testo}; {luogo}" if testo else luogo
        if len(nuovo) <= _MAX_LOCATION:
            testo = nuovo
    return testo or None


#: Firme degli ATS letti oggi, sull'URL che Filippo incolla: host e posizione del
#: token. Bastano gli URL, senza scaricare la pagina, perche' questi quattro ATS
#: tengono il token nel percorso o nel sottodominio. Le firme sono in
#: ``research_notes/Monitoraggio siti career aziende/ats_endpoint_pubblici.md`` §4.
_FIRME: tuple[tuple[AtsType, re.Pattern[str]], ...] = (
    (
        AtsType.GREENHOUSE,
        re.compile(
            r"^(?:job-)?boards(?:\.eu)?\.greenhouse\.io/embed/job_board(?:/js)?\?(?:.*&)?for=([\w-]+)"
        ),
    ),
    (AtsType.GREENHOUSE, re.compile(r"^boards-api(?:\.eu)?\.greenhouse\.io/v1/boards/([\w-]+)")),
    (
        AtsType.GREENHOUSE,
        re.compile(r"^(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?!embed\b)([\w-]+)"),
    ),
    (AtsType.LEVER, re.compile(r"^jobs(?:\.eu)?\.lever\.co/([\w-]+)")),
    (AtsType.LEVER, re.compile(r"^api(?:\.eu)?\.lever\.co/v0/postings/([\w-]+)")),
    (AtsType.ASHBY, re.compile(r"^jobs\.ashbyhq\.com/([\w-]+(?:\.[\w-]+)*)")),
    (AtsType.ASHBY, re.compile(r"^api\.ashbyhq\.com/posting-api/job-board/([\w-]+(?:\.[\w-]+)*)")),
    (AtsType.WORKABLE, re.compile(r"^apply\.workable\.com/(?!api\b|j\b)([\w-]+)")),
    (AtsType.WORKABLE, re.compile(r"^(?!(?:www|apply|api)\.)([\w-]+)\.workable\.com(?:/|$)")),
)


def riconosci_board(url: str) -> tuple[AtsType, str] | None:
    """ATS e token di una board, se l'URL ha la firma di un ATS che si sa leggere.

    ``None`` non vuol dire "board sbagliata": vuol dire che l'ATS va cercato
    dentro la pagina (SuccessFactors su dominio aziendale, ticket 08) o che la
    pagina e' fatta in casa. Chi chiama la mette "in attesa".
    """
    indirizzo = re.sub(r"^https?://", "", url.strip(), flags=re.IGNORECASE)
    host, _, resto = indirizzo.partition("/")
    indirizzo = f"{host.lower()}/{resto}"
    for ats, firma in _FIRME:
        if trovato := firma.match(indirizzo):
            return ats, trovato.group(1)
    return None


class AtsBoardAdapter(SourceAdapter):
    """Base comune ai quattro ATS. Cambia l'endpoint, non la struttura."""

    ats_type: ClassVar[AtsType]
    default_rate_limit_per_min = 30

    #: Board seguite, token -> nome dell'azienda corretto da Filippo (o ``None``).
    #: Le passa la raccolta leggendo la tabella ``board``: l'adapter non tocca il
    #: database. ``config["boards"]`` non si legge piu', vedi ARCHITECTURE.md.
    boards: dict[str, str | None]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.boards = {}

    def fetch(self, query: SearchQuery, http: HttpClient) -> Iterator[RawJob]:
        tokens = list(self.boards)
        if not tokens:
            log.info("%s: nessuna board configurata, niente da fare", self.slug)
            return

        wanted = tuple(k.lower() for k in query.keywords)
        # Un'azienda che chiude la board o cambia nome non deve far fallire la
        # run: le altre board hanno ancora annunci validi.
        for job in self.fetch_each((token, self.fetch_board(token, http)) for token in tokens):
            if title_matches(job.title, wanted):
                yield job

    @abstractmethod
    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        """Annunci di una singola board."""

    def nome_board(self, token: str, http: HttpClient) -> str | None:
        """Il nome dell'azienda secondo l'ATS, per una board appena aggiunta.

        ``None`` dove l'ATS non lo espone (Lever, Ashby): vale allora il token.
        """
        return None

    def company_name(self, token: str, fallback: str | None = None) -> str:
        """Nome leggibile dell'azienda.

        Gli ATS espongono il token, non il nome: ``acme-inc`` invece di "Acme
        Inc.". Il nome della board, corretto dalla pagina «Aziende», vince dove
        conta, cioè sulla riga della tabella e dentro il CV generato.
        """
        return str(self.boards.get(token) or fallback or token.replace("-", " ").title())


# --- Greenhouse ---------------------------------------------------------------


@register
class GreenhouseAdapter(AtsBoardAdapter):
    slug = "greenhouse"
    display_name = "Greenhouse"
    ats_type = AtsType.GREENHOUSE

    def nome_board(self, token: str, http: HttpClient) -> str | None:
        payload = http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}")
        return str(payload.get("name") or "") or None

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
        payload = http.get_json(url, params={"content": "true"})

        for entry in payload.get("jobs") or []:
            job_id = entry.get("id")
            title = entry.get("title")
            absolute_url = entry.get("absolute_url")
            if not (job_id and title and absolute_url):
                continue

            yield RawJob(
                source=self.slug,
                external_id=f"{token}:{job_id}",
                title=str(title),
                company=self.company_name(token, entry.get("company_name")),
                url=str(absolute_url),
                # Greenhouse restituisce l'HTML con le entità codificate: senza
                # unescape la descrizione è un muro di &lt;p&gt;.
                description=html.unescape(str(entry.get("content") or "")),
                # Non si aggiungono gli ``offices``: sono un'etichetta interna, non
                # un luogo di lavoro. Databricks tiene un posto "Milan, Italy" sotto
                # l'ufficio "Remote - France". Le sedi multiple stanno gia' qui.
                location=join_locations([(entry.get("location") or {}).get("name")]),
                posted_at=parse_iso(entry.get("first_published") or entry.get("updated_at")),
                apply_url=str(absolute_url),
                ats_type=self.ats_type,
                publisher=SITO_AZIENDALE,
                ats_board_token=token,
                ats_job_id=str(job_id),
                raw=entry,
            )


# --- Lever --------------------------------------------------------------------


@register
class LeverAdapter(AtsBoardAdapter):
    slug = "lever"
    display_name = "Lever"
    ats_type = AtsType.LEVER

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        percorso = f"/v0/postings/{token}"
        try:
            payload = http.get_json(f"https://api.lever.co{percorso}", params={"mode": "json"})
        except SourceError as exc:
            # I clienti europei stanno su un altro server, e quello principale
            # risponde 404 come se la board non esistesse (verificato su "prima").
            if "HTTP 404" not in str(exc):
                raise
            payload = http.get_json(f"https://api.eu.lever.co{percorso}", params={"mode": "json"})
        if not isinstance(payload, list):
            raise SourceError(f"lever/{token}: risposta inattesa")

        for entry in payload:
            job_id = entry.get("id")
            title = entry.get("text")
            hosted = entry.get("hostedUrl")
            if not (job_id and title and hosted):
                continue

            categories = entry.get("categories") or {}
            location = join_locations(
                [categories.get("location"), *(categories.get("allLocations") or [])]
            )
            # ``country`` e' quello della sede principale, e delle altre Lever dà solo
            # il nome: con piu' sedi dichiararlo metterebbe Milano in Spagna.
            country = None if ";" in (location or "") else str(entry.get("country") or "")
            yield RawJob(
                source=self.slug,
                external_id=f"{token}:{job_id}",
                title=str(title),
                company=self.company_name(token),
                url=str(hosted),
                description=_lever_description(entry),
                location=location,
                country=(country or "").upper()[:2] or None,
                is_remote=_declared_remote(entry),
                posted_at=from_epoch_ms(entry.get("createdAt")),
                contract_hint=categories.get("commitment"),
                apply_url=str(entry.get("applyUrl") or hosted),
                ats_type=self.ats_type,
                publisher=SITO_AZIENDALE,
                ats_board_token=token,
                ats_job_id=str(job_id),
                raw=entry,
            )


def _lever_description(entry: dict[str, Any]) -> str:
    """Ricompone la descrizione, che Lever spezza in tre campi.

    ``description`` è l'introduzione, ``lists`` sono le sezioni a punti — dove
    stanno i requisiti, cioè la parte che conta per il matching — e ``additional``
    le note finali. Prendere solo il primo campo perderebbe proprio i requisiti.
    """
    parti = [str(entry.get("description") or "")]
    for blocco in entry.get("lists") or []:
        titolo = str(blocco.get("text") or "")
        contenuto = str(blocco.get("content") or "")
        parti.append(f"<h3>{titolo}</h3><ul>{contenuto}</ul>" if titolo else contenuto)
    parti.append(str(entry.get("additional") or ""))
    return "\n".join(p for p in parti if p.strip())


def _declared_remote(entry: dict[str, Any]) -> bool | None:
    workplace = str(entry.get("workplaceType") or "").lower()
    if not workplace:
        return None
    return workplace == "remote"


# --- Ashby --------------------------------------------------------------------


@register
class AshbyAdapter(AtsBoardAdapter):
    slug = "ashby"
    display_name = "Ashby"
    ats_type = AtsType.ASHBY

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        url = f"https://api.ashbyhq.com/posting-api/job-board/{token}"
        payload = http.get_json(url, params={"includeCompensation": "true"})

        for entry in payload.get("jobs") or []:
            job_id = entry.get("id")
            title = entry.get("title")
            job_url = entry.get("jobUrl")
            if not (job_id and title and job_url):
                continue
            # Ashby restituisce anche gli annunci ritirati: pubblicarli
            # produrrebbe candidature verso posizioni che non esistono più.
            if entry.get("isListed") is False:
                continue

            compensation = entry.get("compensation") or {}
            yield RawJob(
                source=self.slug,
                external_id=f"{token}:{job_id}",
                title=str(title),
                company=self.company_name(token),
                url=str(job_url),
                description=str(
                    entry.get("descriptionHtml") or entry.get("descriptionPlain") or ""
                ),
                location=join_locations(
                    [
                        entry.get("location"),
                        *(s.get("location") for s in entry.get("secondaryLocations") or []),
                    ]
                ),
                # ``isRemote`` è vero anche per gli ibridi (tutti e 58 gli annunci
                # di Satispay a Milano): vale solo se manca ``workplaceType``.
                is_remote=(
                    entry.get("isRemote")
                    if entry.get("workplaceType") is None
                    else _declared_remote(entry)
                ),
                posted_at=parse_iso(entry.get("publishedAt")),
                # Stringa gia' formattata, es. "$211.4K - $290.6K - Offers Equity":
                # la interpreta il parser della retribuzione.
                salary_text=str(compensation.get("compensationTierSummary") or "") or None,
                contract_hint=entry.get("employmentType"),
                apply_url=str(entry.get("applyUrl") or job_url),
                ats_type=self.ats_type,
                publisher=SITO_AZIENDALE,
                ats_board_token=token,
                ats_job_id=str(job_id),
                raw=entry,
            )


# --- Workable -----------------------------------------------------------------


@register
class WorkableAdapter(AtsBoardAdapter):
    slug = "workable"
    display_name = "Workable"
    ats_type = AtsType.WORKABLE

    def nome_board(self, token: str, http: HttpClient) -> str | None:
        payload = http.get_json(f"https://apply.workable.com/api/v1/widget/accounts/{token}")
        return str(payload.get("name") or "") or None

    def fetch_board(self, token: str, http: HttpClient) -> Iterator[RawJob]:
        url = f"https://apply.workable.com/api/v1/widget/accounts/{token}"
        payload = http.get_json(url, params={"details": "true"})
        company = self.company_name(token, payload.get("name"))

        for entry in payload.get("jobs") or []:
            shortcode = entry.get("shortcode")
            title = entry.get("title")
            job_url = entry.get("url") or entry.get("shortlink")
            if not (shortcode and title and job_url):
                continue

            locations = entry.get("locations") or []
            # Con sedi in paesi diversi non se ne dichiara nessuno: il primo
            # varrebbe anche per le altre.
            country_codes = {str(s.get("countryCode") or "").upper()[:2] for s in locations}

            yield RawJob(
                source=self.slug,
                external_id=f"{token}:{shortcode}",
                title=str(title),
                company=company,
                url=str(job_url),
                description=_workable_description(entry),
                location=join_locations(
                    ", ".join(str(p) for p in (sede.get("city"), sede.get("country")) if p)
                    for sede in (entry, *locations)
                ),
                country=(country_codes.pop() or None) if len(country_codes) == 1 else None,
                is_remote=bool(entry["telecommuting"]) if "telecommuting" in entry else None,
                posted_at=parse_iso(entry.get("published_on") or entry.get("created_at")),
                contract_hint=entry.get("employment_type"),
                # Workable dichiara il livello con parole sue ("Mid-Senior level"),
                # che è più affidabile di dedurlo dal titolo.
                seniority_hint=entry.get("experience"),
                apply_url=str(entry.get("application_url") or job_url),
                ats_type=self.ats_type,
                publisher=SITO_AZIENDALE,
                ats_board_token=token,
                ats_job_id=str(shortcode),
                raw=entry,
            )


def _workable_description(entry: dict[str, Any]) -> str:
    """Workable tiene requisiti e benefit in campi separati dalla descrizione."""
    return "\n".join(
        str(entry.get(campo) or "")
        for campo in ("description", "requirements", "benefits")
        if entry.get(campo)
    )
