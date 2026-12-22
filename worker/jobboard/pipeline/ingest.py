"""Orchestrazione della raccolta: dalle fonti al database.

Il flusso è: interroga le fonti attive, normalizza, raggruppa i duplicati,
scrivi. Ogni fonte è isolata — se Adzuna va giù, le altre otto finiscono
comunque il loro lavoro e la riga ``run`` dice quale ha fallito e perché. Una
run che fallisce del tutto perché una API di terzi ha singhiozzato sarebbe
inutilizzabile come processo notturno.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from sqlalchemy import ColumnElement, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session, defer

from ..config import Settings, get_settings
from ..models import (
    Application,
    Board,
    Job,
    JobRequirements,
    JobSourceLink,
    Match,
    Run,
    Setting,
    Source,
)
from ..models.base import utcnow
from ..models.enums import (
    AtsType,
    BoardStatus,
    ContractType,
    MatchStatus,
    RunStatus,
    Seniority,
    WorkMode,
)
from ..schemas import MasterProfile
from ..sources import SearchQuery, SourceError, all_adapter_classes, get_adapter_class
from ..sources.ats import AtsBoardAdapter
from ..sources.base import ROMA
from . import dedup
from .criteria import load_criteria
from .dedup import JobGroup, Known, Listing
from .normalize import NormalizedJob, canonical_key, job_family, normalize, split_location
from .places import capoluogo, city_key, in_zona
from .progress import Progress, avanza, fascia
from .text import from_signed_64, to_signed_64

log = logging.getLogger(__name__)

#: Giorni di vita di un annuncio, dalla prima volta visto (scelta di Filippo).
JOB_LIFETIME = dt.timedelta(days=30)

#: Fin qui una descrizione è l'estratto di un aggregatore, non il testo intero:
#: Adzuna taglia a 500 caratteri, Jooble prima. La dashboard usa la stessa soglia.
EXCERPT_MAX_CHARS = 520

#: Chiave della riga ``settings`` che contiene i parametri di ricerca.
SEARCH_SETTING_KEY = "search"

#: Usati solo se non c'è né una configurazione salvata né un profilo da cui
#: dedurli: il sistema deve poter girare anche prima della Fase 1.
FALLBACK_KEYWORDS = ("software developer", "backend developer")
FALLBACK_COUNTRIES = ("it", "de", "nl", "es")


@dataclass
class SourceOutcome:
    """Com'è andata una singola fonte."""

    slug: str
    status: RunStatus
    fetched: int = 0
    new: int = 0
    duplicate: int = 0
    api_calls: int = 0
    elapsed: float = 0.0
    error: str | None = None
    #: Board lette in questo giro -> ``None`` o l'errore (``SourceAdapter.ricerche``).
    ricerche: dict[str, str | None] = field(default_factory=dict)


@dataclass
class IngestReport:
    batch_id: str
    query: SearchQuery
    outcomes: list[SourceOutcome] = field(default_factory=list)
    groups: list[JobGroup] = field(default_factory=list)
    persisted_new: int = 0
    persisted_updated: int = 0
    #: Annunci arrivati alla fine del mese in questa run.
    expired: int = 0
    dry_run: bool = True

    @property
    def status(self) -> RunStatus:
        falliti = [o for o in self.outcomes if o.status is RunStatus.FAILED]
        if not falliti:
            parziali = any(o.status is RunStatus.PARTIAL for o in self.outcomes)
            return RunStatus.PARTIAL if parziali else RunStatus.OK
        return RunStatus.FAILED if len(falliti) == len(self.outcomes) else RunStatus.PARTIAL

    @property
    def fetched(self) -> int:
        return sum(o.fetched for o in self.outcomes)

    @property
    def api_calls(self) -> int:
        return sum(o.api_calls for o in self.outcomes)


# --- registrazione delle fonti ------------------------------------------------


def sync_sources(session: Session) -> list[Source]:
    """Allinea la tabella ``source`` agli adapter registrati nel codice.

    Le righe esistenti non vengono toccate: contengono il flag ``enabled``, che
    e' una scelta dell'utente. Qui si aggiungono soltanto
    gli adapter nuovi.
    """
    esistenti = {s.adapter: s for s in session.scalars(select(Source))}
    for slug, cls in sorted(all_adapter_classes().items()):
        if slug in esistenti:
            continue
        riga = Source(
            adapter=slug,
            display_name=cls.display_name,
            # Una fonte senza le sue chiavi resta spenta: accenderla produrrebbe
            # solo un errore a ogni run.
            enabled=not cls.required_settings,
            config={},
            rate_limit_per_min=cls.default_rate_limit_per_min,
            daily_call_budget=cls.default_daily_budget,
        )
        session.add(riga)
        esistenti[slug] = riga
        log.info("registrata la fonte %s", slug)

    session.flush()
    return sorted(esistenti.values(), key=lambda s: s.adapter)


# --- parametri di ricerca -----------------------------------------------------


def build_query(
    session: Session,
    *,
    keywords: Sequence[str] | None = None,
    countries: Sequence[str] | None = None,
    limit: int | None = None,
) -> SearchQuery:
    """Compone la ricerca: argomenti espliciti, poi impostazioni, poi profilo."""
    salvate = session.get(Setting, SEARCH_SETTING_KEY)
    valori: dict[str, object] = dict(salvate.value) if salvate else {}

    if not valori:
        valori = _seed_from_profile(session)
        session.add(
            Setting(
                key=SEARCH_SETTING_KEY,
                value=valori,
                description="Parametri della ricerca giornaliera, modificabili dalla dashboard",
            )
        )
        session.flush()
        log.info("parametri di ricerca inizializzati dal profilo: %s", valori)

    return SearchQuery(
        keywords=tuple(keywords)
        if keywords
        else _as_words(valori.get("keywords"), FALLBACK_KEYWORDS),
        countries=tuple(countries)
        if countries
        else _as_words(valori.get("countries"), FALLBACK_COUNTRIES),
        max_results_per_keyword=limit or _as_int(valori.get("max_results_per_keyword"), 50),
        posted_within_days=_as_int(valori.get("posted_within_days"), 21),
        remote_only=bool(valori.get("remote_only") or False),
        cities=tuple(c for s in load_criteria(session).provinces if (c := capoluogo(s))),
    )


def _as_words(value: object, fallback: tuple[str, ...]) -> tuple[str, ...]:
    """Il valore arriva da una colonna JSONB: puo' essere qualunque cosa."""
    if isinstance(value, list | tuple) and value:
        return tuple(str(v) for v in value)
    return fallback


def _as_int(value: object, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return fallback


def _seed_from_profile(session: Session) -> dict[str, object]:
    """Ricava i termini di ricerca dal CV, che è l'unica fonte di verità su cosa cercare."""
    from ..store import load_profile

    stored = load_profile(session)
    keywords = _keywords_from_profile(stored.profile) if stored else ()
    return {
        "keywords": list(keywords or FALLBACK_KEYWORDS),
        "countries": list(FALLBACK_COUNTRIES),
        "max_results_per_keyword": 50,
        "posted_within_days": 21,
        "remote_only": False,
    }


#: Equivalente italiano dei ruoli tecnici. Serve perché un annuncio milanese si
#: intitola "Sviluppatore Backend", non "Backend Developer": cercando solo in
#: inglese metà del mercato italiano — quello principale — resta invisibile.
_SYNONYMS_IT = {
    "software developer": "sviluppatore software",
    "backend developer": "sviluppatore backend",
    "frontend developer": "sviluppatore frontend",
    "fullstack developer": "sviluppatore full stack",
    "mobile developer": "sviluppatore mobile",
    "data engineer": "ingegnere dei dati",
}

#: Oltre questo numero le fonti a budget (JSearch, ~6 chiamate al giorno) si
#: esauriscono prima di aver coperto tutti i mercati.
_MAX_KEYWORDS = 6


def _keywords_from_profile(profile: MasterProfile) -> tuple[str, ...]:
    """Headline e famiglie dei ruoli svolti, che è ciò per cui si è candidabili."""
    inglesi: list[str] = []
    if profile.headline:
        inglesi.append(profile.headline.lower())
    for esperienza in profile.experiences:
        if famiglia := job_family(esperienza.role):
            inglesi.append(famiglia.lower())

    # I termini inglesi vengono prima: sono quelli che le fonti a budget
    # consumeranno per primi, e coprono i mercati non italiani.
    ordinati = list(dict.fromkeys(inglesi))
    italiani = [_SYNONYMS_IT[t] for t in ordinati if t in _SYNONYMS_IT]
    return tuple(dict.fromkeys([*ordinati, *italiani]))[:_MAX_KEYWORDS]


# --- budget giornaliero delle fonti -------------------------------------------


def _inizio_giorno(adesso: dt.datetime) -> dt.datetime:
    """La mezzanotte di Roma del giorno in cui cade ``adesso``."""
    return adesso.astimezone(ROMA).replace(hour=0, minute=0, second=0, microsecond=0)


def _prenota_chiamate(
    session: Session, sources: Sequence[Source], batch_id: str
) -> tuple[list[Source], dict[str, Run]]:
    """Scrive e **conferma** il residuo di oggi prima che parta la prima richiesta.

    Restituisce le fonti da interrogare e le righe ``run`` prenotate, per slug. Una
    riga scritta a fine raccolta si perdeva con il rollback della run fallita, e il
    ritentativo rispendeva tutto. Prenotare prima copre anche il processo ucciso a
    meta' (il budget resta speso) e due processi insieme (il lock sulla fonte li
    mette in fila). Chi ha finito il budget esce dall'elenco: un esito "ok" a zero
    chiamate farebbe risultare solo parziale una raccolta in cui il resto e' caduto.

    ponytail: la prenotazione vale per l'intera raccolta, quindi un processo ucciso
    mentre interroga un'altra fonte brucia il giorno. Se succede, prenotare fonte
    per fonte dentro ``collect``.
    """
    budget: dict[str, int] = {}
    for source in sources:
        tetto = source.daily_call_budget
        # ``all_adapter_classes`` e non ``get_adapter_class``: una riga rimasta senza
        # adapter deve fallire da sola in ``collect``, non far cadere la raccolta.
        if tetto is None and (cls := all_adapter_classes().get(source.adapter)):
            tetto = cls.default_daily_budget
        if tetto is not None:
            budget[source.adapter] = tetto
    a_budget = [s for s in sources if s.adapter in budget]
    if not a_budget:
        return list(sources), {}

    session.execute(
        select(Source.id).where(Source.id.in_([s.id for s in a_budget])).with_for_update()
    )
    adesso = utcnow()
    prenotate: dict[str, Run] = {}
    esaurite: set[str] = set()
    for source in a_budget:
        spese = session.scalar(
            select(func.coalesce(func.sum(Run.api_calls), 0)).where(
                Run.source_id == source.id,
                # La fine, se c'e': una run a cavallo di mezzanotte conta su oggi.
                func.coalesce(Run.finished_at, Run.started_at) >= _inizio_giorno(adesso),
            )
        )
        residuo = budget[source.adapter] - int(spese or 0)
        if residuo <= 0:
            log.warning("%s: budget di oggi gia' speso, riprende domani", source.adapter)
            esaurite.add(source.adapter)
            continue
        riga = Run(
            batch_id=batch_id,
            source_id=source.id,
            status=RunStatus.RUNNING,
            started_at=adesso,
            api_calls=residuo,
        )
        session.add(riga)
        prenotate[source.adapter] = riga
    session.commit()
    return [s for s in sources if s.adapter not in esaurite], prenotate


def _conferma_chiamate(
    session: Session,
    prenotate: Mapping[str, Run],
    esiti: Iterable[SourceOutcome],
    *,
    dry_run: bool,
) -> None:
    """Sostituisce la prenotazione con le chiamate partite davvero, e conferma.

    Fuori da una prova a vuoto la riga nasce ``failed``: la riscrive
    :func:`_write_run_rows`, e se quella transazione salta resta la verita'.
    """
    if not prenotate:
        return
    for esito in esiti:
        if riga := prenotate.get(esito.slug):
            riga.api_calls = esito.api_calls
            riga.finished_at = utcnow()
            riga.jobs_fetched = esito.fetched
            riga.status = esito.status if dry_run else RunStatus.FAILED
            riga.error = esito.error if dry_run else "raccolta interrotta: annunci non salvati"
    session.commit()


# --- raccolta -----------------------------------------------------------------


def collect(
    sources: Sequence[Source],
    query: SearchQuery,
    settings: Settings | None = None,
    progress: Progress | None = None,
    boards: Sequence[Board] = (),
    noti: Mapping[str, frozenset[str]] | None = None,
    prenotate: Mapping[str, Run] | None = None,
) -> tuple[list[NormalizedJob], list[SourceOutcome]]:
    """Interroga le fonti indicate. Nessuna scrittura sul database.

    ``noti`` sono gli ``external_id`` già in database, per slug della fonte: li
    ricevono solo gli adapter con ``usa_noti``, per non rifare una GET per annuncio.

    ``boards`` sono le righe della tabella ``board``: ogni adapter ATS riceve le
    seguite del suo tipo, le altre (in pausa, proposte, in attesa) non si leggono.

    ``prenotate`` porta il residuo di oggi delle fonti a budget (vedi
    :func:`_prenota_chiamate`).
    """
    settings = settings or get_settings()
    raccolti: list[NormalizedJob] = []
    esiti: list[SourceOutcome] = []

    for indice, source in enumerate(sources, start=1):
        # L'avanzamento si annuncia *prima* di interrogare la fonte, non dopo:
        # quello che serve sapere guardando la dashboard e' su chi si e' fermi,
        # e una fonte che non risponde tiene il turno per tutto il timeout.
        avanza(
            progress,
            round(100 * (indice - 1) / len(sources)),
            f"{source.adapter} ({indice}/{len(sources)})",
        )
        inizio = time.perf_counter()
        esito = SourceOutcome(slug=source.adapter, status=RunStatus.OK)
        http = None
        try:
            adapter = get_adapter_class(source.adapter)(
                settings, source.config, rate_limit_per_min=source.rate_limit_per_min
            )
            if missing := adapter.missing_settings():
                raise SourceError(f"configurazione incompleta: manca {', '.join(missing)}")
            if isinstance(adapter, AtsBoardAdapter):
                adapter.boards = {
                    b.token: b.company
                    for b in boards
                    if b.token
                    and b.ats_type == adapter.ats_type
                    and b.status == BoardStatus.FOLLOWED
                }
            adapter.noti = (
                (noti or {}).get(source.adapter, frozenset()) if adapter.usa_noti else frozenset()
            )
            adapter.budget = source.daily_call_budget
            if riga := (prenotate or {}).get(source.adapter):
                adapter.residuo = riga.api_calls

            with adapter.new_client() as http:
                try:
                    for grezzo in adapter.fetch(query, http):
                        raccolti.append(normalize(grezzo))
                        esito.fetched += 1
                finally:
                    # Anche quando cadono tutte: e' proprio il caso da contare.
                    esito.ricerche = dict(adapter.ricerche)
            if adapter.warnings:
                esito.status = RunStatus.PARTIAL
                esito.error = "; ".join(adapter.warnings)
        except Exception as exc:
            esito.status = RunStatus.FAILED
            esito.error = f"{type(exc).__name__}: {exc}"
            log.warning("fonte %s fallita: %s", source.adapter, esito.error)

        # Fuori dal try: una fonte caduta a metà le chiamate le ha spese comunque.
        esito.api_calls = http.calls if http else 0
        esito.elapsed = time.perf_counter() - inizio
        esiti.append(esito)
        log.info(
            "%s: %d annunci in %.1fs (%d chiamate)",
            source.adapter,
            esito.fetched,
            esito.elapsed,
            esito.api_calls,
        )

    return raccolti, esiti


def segna_esito_board(boards: Iterable[Board], esiti: Iterable[SourceOutcome]) -> None:
    """Conta i giri falliti di fila di ogni board letta; uno riuscito li azzera.

    Solo le board che la raccolta ha davvero interrogato: una fonte che non ha
    girato non dice niente sulle sue board. Nessuna pausa automatica — la board
    resta seguita e la dashboard la mostra «in errore» con l'ultimo messaggio.
    """
    per_fonte = {e.slug: e.ricerche for e in esiti}
    for board in boards:
        ricerche = per_fonte.get(board.ats_type.value, {})
        if board.token is None or board.token not in ricerche:
            continue
        if errore := ricerche[board.token]:
            board.failed_runs = (board.failed_runs or 0) + 1
            board.last_error = errore
        else:
            board.failed_runs = 0
            board.last_error = None


# --- persistenza --------------------------------------------------------------


def _load_known(session: Session, jobs: Iterable[NormalizedJob], linked: set[int]) -> list[Known]:
    """Gli annunci già noti di questo lotto: stessa azienda, oppure stesso id.

    L'id serve quando la fonte corregge il nome dell'azienda: cercando solo
    quello nuovo, la riga vecchia non si trova e l'annuncio diventa un doppione.
    """
    righe = session.execute(
        select(
            Job.id,
            Job.canonical_key,
            Job.company_normalized,
            Job.city,
            Job.country,
            Job.location_raw,
            Job.work_mode,
            func.coalesce(Job.salary_eur_year_max, Job.salary_eur_year_min, 0).label("ral"),
            Job.simhash,
            Job.content_hash,
            func.length(Job.description_clean).label("chars"),
            Job.is_active,
            Job.first_seen_at,
            Job.last_seen_at,
        )
        .where(
            or_(
                Job.company_normalized.in_({j.company_normalized for j in jobs}),
                Job.id.in_(linked),
            )
        )
        .order_by(Job.last_seen_at.desc())
    )
    return [
        Known(
            **{
                **r._mapping,
                "city": split_location(r.city, r.country)[0],
                "simhash": from_signed_64(r.simhash or 0),
            }
        )
        for r in righe
    ]


def _external_id_noti(session: Session, sources: Sequence[Source]) -> dict[str, frozenset[str]]:
    """Gli ``external_id`` già in database, per le sole fonti che li usano.

    Scaduti compresi: la riga resta con ``is_active = false``, ed è proprio per
    questo che un annuncio ancora online non deve costare di nuovo la sua GET.
    """
    noti: dict[str, frozenset[str]] = {}
    adapter = all_adapter_classes()
    for source in sources:
        # ``.get`` e non ``get_adapter_class``: una fonte sconosciuta deve cadere da
        # sola dentro ``collect``, non far saltare la raccolta di tutte le altre.
        cls = adapter.get(source.adapter)
        if cls is not None and cls.usa_noti:
            noti[source.adapter] = frozenset(
                session.scalars(
                    select(JobSourceLink.external_id).where(JobSourceLink.source_id == source.id)
                )
            )
    return noti


def _load_links(
    session: Session, jobs: Iterable[NormalizedJob], per_slug: dict[str, Source]
) -> dict[tuple[int, str], JobSourceLink]:
    """I link già salvati degli annunci di questo lotto, per (fonte, id esterno)."""
    ids = list({j.external_id for j in jobs})
    link: dict[tuple[int, str], JobSourceLink] = {}
    for inizio in range(0, len(ids), 1000):
        for riga in session.scalars(
            select(JobSourceLink)
            .where(
                JobSourceLink.external_id.in_(ids[inizio : inizio + 1000]),
                JobSourceLink.source_id.in_([s.id for s in per_slug.values()]),
            )
            .options(defer(JobSourceLink.raw))
        ):
            link[(riga.source_id, riga.external_id)] = riga
    return link


def without_expired(
    session: Session,
    jobs: Sequence[NormalizedJob],
    sources: Sequence[Source],
    provinces: Sequence[str] = (),
) -> list[NormalizedJob]:
    """Toglie dal lotto gli annunci già scaduti.

    Va fatto **prima** di raggruppare: "Java Developer" a Torino scaduto e lo
    stesso titolo appena uscito a Milano diventerebbero un gruppo solo, e la
    scadenza del primo nasconderebbe il secondo.

    L'id vale per sempre: un PC rimasto spento un mese non deve far tornare nuovo
    l'intero arretrato. Lo stesso testo nella stessa sede, arrivato con un altro
    id, vale solo entro un mese: dopo, è una posizione riaperta.
    """
    per_slug = {s.adapter: s for s in sources}
    adesso = utcnow()
    link = _load_links(session, jobs, per_slug)
    scaduti = {
        k.id: k
        for k in _load_known(session, jobs, {riga.job_id for riga in link.values()})
        if not k.is_active
    }
    per_titolo: dict[str, list[Known]] = {}
    for k in scaduti.values():
        if adesso - k.last_seen_at < JOB_LIFETIME:
            per_titolo.setdefault(dedup.title_key(k), []).append(k)

    tenuti: list[NormalizedJob] = []
    visti: set[int] = set()
    for job in jobs:
        source = per_slug.get(job.source)
        riga = link.get((source.id, job.external_id)) if source else None
        if riga is not None:
            scaduto = scaduti.get(riga.job_id)
        else:
            sede = dedup.merge([job], provinces)
            scaduto = next(
                (
                    k
                    for k in per_titolo.get(dedup.title_key(job), ())
                    if dedup.same_site(k, sede) and dedup.same_text(k, sede)
                ),
                None,
            )
        if scaduto is None:
            tenuti.append(job)
            continue
        visti.add(scaduto.id)
        if riga is None and source is not None:
            # Si ricorda anche questo id, senza testo: da domani basta lui.
            nuova = JobSourceLink(
                job_id=scaduto.id,
                source_id=source.id,
                external_id=job.external_id,
                url=job.url,
                fetched_at=adesso,
                publisher=job.publisher,
            )
            link[(source.id, job.external_id)] = nuova
            session.add(nuova)
    if visti:
        session.execute(update(Job).where(Job.id.in_(visti)).values(last_seen_at=adesso))
    return tenuti


def persist(
    session: Session,
    groups: Sequence[JobGroup],
    sources: Sequence[Source],
    provinces: Sequence[str] = (),
) -> tuple[Counter[str], int, int]:
    """Scrive i gruppi sul database. Ritorna (nuovi per fonte, nuovi, aggiornati)."""
    per_slug = {s.adapter: s for s in sources}
    adesso = utcnow()
    nuovi = aggiornati = 0
    per_fonte: Counter[str] = Counter()

    link = _load_links(session, (v for g in groups for v in g.variants), per_slug)
    collegati = [
        {
            riga.job_id
            for v in g.variants
            if (source := per_slug.get(v.source)) and (riga := link.get((source.id, v.external_id)))
        }
        for g in groups
    ]
    noti = _load_known(session, [g.canonical for g in groups], set().union(*collegati))
    trovati = _assign(groups, collegati, noti, adesso, provinces)

    # Le righe da aggiornare si leggono a blocchi: una query per annuncio, con il
    # database in un altro paese, sono minuti di sola attesa di rete.
    righe: dict[int, Job] = {}
    da_leggere = sorted(k.id for k in trovati.values())
    for inizio in range(0, len(da_leggere), 500):
        blocco = select(Job).where(Job.id.in_(da_leggere[inizio : inizio + 500]))
        righe.update((j.id, j) for j in session.scalars(blocco.options(defer(Job.embedding))))

    for i, gruppo in enumerate(groups):
        nuovo = gruppo.canonical
        noto = trovati.get(i)
        altra_sede = migliore = False
        if noto is not None:
            altra_sede = _is_other_site(noto, nuovo, noto.id in collegati[i])
            migliore = altra_sede and _site_rank(nuovo, provinces) > _site_rank(noto, provinces)

        if noto is None or (migliore and _has_application(session, noto.id)):
            # Su una sede per cui ci si è già candidati non si riscrive niente:
            # la sede migliore diventa un annuncio a sé.
            job = Job()
            _write_all(job, nuovo, adesso)
            session.add(job)
            session.flush()  # serve job.id per i link
            nuovi += 1
            per_fonte.update(gruppo.sources)
        else:
            job = righe[noto.id]
            aggiornati += 1
            if migliore:
                _restart(session, job, nuovo, adesso)
            elif altra_sede:
                # Da un'altra sede si impara solo che esiste: link, RAL e
                # modalità sono i suoi.
                job.last_seen_at = adesso
                _add_cities(job, {nuovo.city, *nuovo.other_cities})
            elif dedup.title_key(noto) != dedup.title_key(nuovo) and _has_application(
                session, noto.id
            ):
                # Il titolo è cambiato dopo la candidatura: resta scritto quello
                # per cui ci si è candidati.
                job.last_seen_at = adesso
            else:
                _refresh(job, nuovo, adesso)
                if noto.chars <= EXCERPT_MAX_CHARS < len(job.description_clean):
                    _reopen_for_scoring(session, job)

        for variante in gruppo.variants:
            if (source := per_slug.get(variante.source)) is not None:
                _upsert_link(session, link, job, source, variante, adesso)

    session.flush()
    return per_fonte, nuovi, aggiornati


def _assign(
    groups: Sequence[JobGroup],
    linked: Sequence[set[int]],
    known: Sequence[Known],
    now: dt.datetime,
    provinces: Sequence[str],
) -> dict[int, Known]:
    """A ogni gruppo la sua riga, e ogni riga a un gruppo solo.

    Alcune righe vecchie tengono insieme per errore due annunci diversi. Senza
    l'esclusiva, i due gruppi la riscrivevano a turno a ogni run, e uno dei due
    non si vedeva mai. Le prove più forti scelgono per prime.
    """
    per_azienda: dict[str, list[Known]] = {}
    per_id = {k.id: k for k in known}
    for k in known:
        per_azienda.setdefault(k.company_normalized, []).append(k)

    proposte: list[tuple[int, int, int, Known]] = []
    for i, gruppo in enumerate(groups):
        azienda = per_azienda.get(gruppo.canonical.company_normalized, [])
        altre = [per_id[j] for j in linked[i] if j in per_id and per_id[j] not in azienda]
        candidate = find_known(gruppo.canonical, [*azienda, *altre], linked[i], now, provinces)
        proposte += [(prova, n, i, k) for n, (prova, k) in enumerate(candidate)]

    trovati: dict[int, Known] = {}
    prese: set[int] = set()
    for _, _, i, k in sorted(proposte, key=lambda p: p[:3]):
        if i not in trovati and k.id not in prese:
            trovati[i] = k
            prese.add(k.id)
    return trovati


def find_known(
    job: NormalizedJob,
    known: Iterable[Known],
    linked_ids: set[int],
    now: dt.datetime,
    provinces: Sequence[str],
) -> list[tuple[int, Known]]:
    """Le righe che possono essere questo annuncio, dalla prova più forte.

    ``linked_ids`` sono le righe a cui puntano già gli id esterni del gruppo. Gli
    scaduti li ha già tolti ``without_expired``.
    """
    ignota = dedup.role_key(job) is None
    trovate: list[tuple[int, Known]] = []
    for k in known:
        if not k.is_active:
            continue
        # Una candidatura non scade, ma non deve nemmeno nascondere la stessa
        # posizione riaperta dall'azienda un anno dopo.
        recente = now - k.first_seen_at < JOB_LIFETIME
        stesso_titolo = dedup.title_key(k) == dedup.title_key(job)
        stessa_citta = dedup.same_city(k.city, job.city)
        if k.id in linked_ids and stesso_titolo and (stessa_citta or not ignota):
            prova = 0
        elif recente and stesso_titolo and not ignota and not dedup.other_text(k, job):
            prova = 1
        elif k.id in linked_ids and stessa_citta and not dedup.other_text(k, job):
            prova = 2  # titolo o nome dell'azienda ritoccati
        elif recente and not ignota and dedup.same_by_content(k, job):
            prova = 3
        elif recente and stesso_titolo and dedup.same_site(k, job) and dedup.same_text(k, job):
            prova = 4  # senza azienda, solo il testo dice che è lo stesso
        else:
            continue
        trovate.append((prova, k))
    return sorted(
        trovate,
        key=lambda t: (
            t[0],
            t[1].canonical_key != job.canonical_key,
            tuple(-x for x in _site_rank(t[1], provinces)),
        ),
    )


def _at_home(job: Listing, provinces: Sequence[str]) -> bool:
    return in_zona(provinces, job.city, job.location_raw)


def _site_rank(job: Listing, provinces: Sequence[str]) -> tuple[int, int, int, int]:
    """Quale sede mostrare, come ``dedup._chosen_site``.

    La preferita, poi un remoto, poi chi non dichiara la città. La RAL decide solo
    se non c'è una città preferita: con una preferenza, le altre sedi sono
    comunque fuori zona.
    """
    ral = job.ral if isinstance(job, Known) else _stated_salary(job)
    return (
        _at_home(job, provinces),
        job.work_mode is WorkMode.REMOTE,
        bool(provinces) and not job.city,
        0 if provinces else ral,
    )


def _stated_salary(job: NormalizedJob) -> int:
    return job.salary.eur_year_max or job.salary.eur_year_min or 0


def _is_other_site(known: Known, job: NormalizedJob, same_id: bool) -> bool:
    if same_id and dedup.same_city(known.city, job.city):
        return False  # la fonte ha solo precisato il luogo
    return not dedup.same_site(known, job)


def _restart(session: Session, existing: Job, job: NormalizedJob, now: dt.datetime) -> None:
    """La posizione si apre in una sede migliore: la riga riparte da capo.

    Si riscrive tutto, RAL e link compresi: la RAL di Torino accanto alla città
    Milano sarebbe un dato falso. Riparte anche il mese, e cade il voto: un
    annuncio nascosto perché a Torino non è un annuncio di Milano già rifiutato.
    """
    viste = {existing.city, *(existing.other_cities or ())}
    _write_all(existing, job, now)
    _add_cities(existing, viste)
    session.execute(delete(Match).where(Match.job_id == existing.id))
    session.execute(delete(JobRequirements).where(JobRequirements.job_id == existing.id))


def _reopen_for_scoring(session: Session, job: Job) -> None:
    """Il testo intero è arrivato dopo il voto: il voto va rifatto.

    Lo Stadio 1 lascia l'annuncio visibile con il punteggio vecchio, e
    ``filters.candidates`` lo riprende alla prossima valutazione.
    """
    job.embedding = None
    session.execute(
        update(Match)
        .where(Match.job_id == job.id, Match.reached_stage >= 2)
        .values(reached_stage=1)
    )


# --- scadenza -----------------------------------------------------------------


def _application_exists() -> ColumnElement[bool]:
    """Una candidatura avviata su questo annuncio, anche solo con il CV generato."""
    return exists().where(
        Match.job_id == Job.id,
        or_(
            Match.status == MatchStatus.APPLIED,
            exists().where(Application.match_id == Match.id),
        ),
    )


def _has_application(session: Session, job_id: int) -> bool:
    return bool(session.scalar(select(_application_exists()).where(Job.id == job_id)))


def expirable(adesso: dt.datetime) -> tuple[ColumnElement[bool], ...]:
    """Attivo, visto la prima volta oltre un mese fa, senza candidatura."""
    return (
        Job.is_active.is_(True),
        Job.first_seen_at < adesso - JOB_LIFETIME,
        ~_application_exists(),
    )


def expire(session: Session, adesso: dt.datetime) -> int:
    """Chiude gli annunci arrivati a un mese: via i testi, resta la riga.

    La riga resta perché senza di lei un annuncio ancora online tornerebbe
    domani come nuovo, con un'altra valutazione LLM. Le candidature non si
    toccano: ``match`` e ``application`` cadono in cascata con ``job``, e un
    annuncio per cui ci si è candidati deve restare leggibile.
    """
    ids = list(session.scalars(select(Job.id).where(*expirable(adesso))))
    for inizio in range(0, len(ids), 1000):
        lotto = ids[inizio : inizio + 1000]
        session.execute(
            update(Job)
            .where(Job.id.in_(lotto))
            .values(is_active=False, description_raw=None, description_clean="", embedding=None)
        )
        session.execute(
            update(JobSourceLink).where(JobSourceLink.job_id.in_(lotto)).values(raw=None)
        )
        session.execute(delete(JobRequirements).where(JobRequirements.job_id.in_(lotto)))
    return len(ids)


def _write_all(riga: Job, job: NormalizedJob, now: dt.datetime) -> None:
    """Scrive ogni campo: per una riga nuova, o per una che riparte da capo."""
    riga.title = job.title
    riga.company = job.company
    riga.company_normalized = job.company_normalized
    riga.canonical_key = job.canonical_key
    riga.simhash = to_signed_64(job.simhash)
    riga.content_hash = job.content_hash
    riga.location_raw = job.location_raw
    riga.city = job.city
    riga.region = job.region
    riga.country = job.country
    riga.other_cities = list(job.other_cities)
    riga.work_mode = job.work_mode
    riga.salary_is_stated = job.salary.is_stated
    riga.salary_min = job.salary.min
    riga.salary_max = job.salary.max
    riga.salary_currency = job.salary.currency
    riga.salary_period = job.salary.period
    riga.salary_eur_year_min = job.salary.eur_year_min
    riga.salary_eur_year_max = job.salary.eur_year_max
    riga.contract_type = job.contract_type
    riga.seniority = job.seniority
    riga.job_family = job.job_family
    riga.description_raw = job.description_raw
    riga.description_clean = job.description_clean
    riga.lang = job.lang
    riga.url = job.url
    riga.apply_url = job.apply_url
    riga.ats_type = job.ats_type
    riga.ats_board_token = job.ats_board_token
    riga.ats_job_id = job.ats_job_id
    riga.posted_at = job.posted_at
    riga.first_seen_at = now
    riga.last_seen_at = now
    riga.is_active = True
    riga.embedding = None


def _refresh(existing: Job, job: NormalizedJob, now: dt.datetime) -> Job:
    """Aggiorna un annuncio già noto senza perdere quello che si sa già.

    Si sovrascrive solo dove la versione nuova è **migliore**: una descrizione
    più lunga, un link ATS dove prima c'era un aggregatore, una RAL dove prima
    non c'era. Il contrario — un aggregatore povero che sovrascrive i dati buoni
    di una board ATS il giorno dopo — degraderebbe il database a ogni run.
    """
    existing.last_seen_at = now
    _refresh_location(existing, job)
    if job.company_normalized != existing.company_normalized and dedup.role_key(job):
        existing.company = job.company
        existing.company_normalized = job.company_normalized
    existing.canonical_key = canonical_key(existing.company, job.title, existing.city)
    _add_cities(existing, set(job.other_cities))

    if len(job.description_clean) > len(existing.description_clean or ""):
        existing.description_raw = job.description_raw
        existing.description_clean = job.description_clean
        existing.content_hash = job.content_hash
        existing.simhash = to_signed_64(job.simhash)
        existing.lang = job.lang

    if job.salary.is_stated and not existing.salary_is_stated:
        existing.salary_is_stated = True
        existing.salary_min = job.salary.min
        existing.salary_max = job.salary.max
        existing.salary_currency = job.salary.currency
        existing.salary_period = job.salary.period
        existing.salary_eur_year_min = job.salary.eur_year_min
        existing.salary_eur_year_max = job.salary.eur_year_max

    if job.ats_type is not AtsType.UNKNOWN and existing.ats_type is AtsType.UNKNOWN:
        existing.ats_type = job.ats_type
        existing.ats_board_token = job.ats_board_token
        existing.ats_job_id = job.ats_job_id
        existing.apply_url = job.apply_url or existing.apply_url
        existing.url = job.url

    if job.posted_at and (existing.posted_at is None or job.posted_at < existing.posted_at):
        existing.posted_at = job.posted_at
    _refresh_classification(existing, job)
    return existing


def _add_cities(existing: Job, viste: set[str | None]) -> None:
    """Accumula le sedi viste. Non ne toglie: una ricerca ne mostra solo una parte."""
    # ponytail: una sede chiusa resta elencata fino alla scadenza dell'annuncio.
    pulite = (split_location(c, None)[0] for c in {*(existing.other_cities or ()), *viste} if c)
    propria = city_key(existing.city)
    existing.other_cities = sorted({c for c in pulite if c and city_key(c) != propria})


def _refresh_location(existing: Job, job: NormalizedJob) -> None:
    """Riscrive la città con le regole di oggi, e la riempie se mancava.

    Le righe vecchie portano "Milano MI" o "Lombardia": senza riscriverle l'errore
    di lettura resterebbe per tutta la vita dell'annuncio.
    """
    if job.city:
        existing.city = job.city
        existing.region = job.region or existing.region
        existing.location_raw = job.location_raw
    else:
        existing.city = split_location(existing.city, existing.country)[0]
    existing.country = existing.country or job.country


def _refresh_classification(existing: Job, job: NormalizedJob) -> None:
    """Riporta le classificazioni a quello che dice il codice di oggi.

    Le regole di ``normalize`` cambiano — una famiglia aggiunta, un pattern
    corretto — e senza questo passaggio gli annunci gia' in tabella resterebbero
    classificati con le regole del giorno in cui sono stati visti la prima volta,
    finche' non scadono. E' successo davvero: dopo aver insegnato al classificatore
    i nomi composti tedeschi, ventidue annunci continuavano a non avere famiglia.

    Si sovrascrive solo con un valore **informativo**: un ``UNKNOWN`` di oggi non
    deve cancellare una modalita' di lavoro riconosciuta ieri.
    """
    if job.job_family:
        existing.job_family = job.job_family
    # "In sede" non cancella "remoto": molte fonti lo dichiarano per difetto, e un
    # remoto declassato sparisce dalla tabella perché è in un'altra città.
    if job.work_mode is not WorkMode.UNKNOWN and not (
        existing.work_mode is WorkMode.REMOTE and job.work_mode is WorkMode.ON_SITE
    ):
        existing.work_mode = job.work_mode
    if job.seniority is not Seniority.UNKNOWN:
        existing.seniority = job.seniority
    if job.contract_type is not ContractType.UNKNOWN:
        existing.contract_type = job.contract_type
    if job.title:
        existing.title = job.title


def _upsert_link(
    session: Session,
    links: dict[tuple[int, str], JobSourceLink],
    job: Job,
    source: Source,
    variant: NormalizedJob,
    now: dt.datetime,
) -> None:
    chiave = (source.id, variant.external_id)
    link = links.get(chiave)

    if link is None:
        links[chiave] = JobSourceLink(
            job_id=job.id,
            source_id=source.id,
            external_id=variant.external_id,
            url=variant.url,
            fetched_at=now,
            publisher=variant.publisher,
            raw=variant.raw or None,
        )
        session.add(links[chiave])
        return

    link.fetched_at = now
    link.url = variant.url
    link.publisher = variant.publisher or link.publisher
    if variant.raw:
        link.raw = variant.raw
    # Lo stesso external_id puntava a un altro Job: succede quando la dedup
    # unisce due annunci che prima erano separati. Una candidatura però tiene i
    # suoi: senza, resterebbe senza la fonte da cui si è partiti.
    if link.job_id != job.id and not _has_application(session, link.job_id):
        link.job_id = job.id


# --- pipeline completa --------------------------------------------------------


def ingest(
    session: Session,
    *,
    only: Sequence[str] | None = None,
    keywords: Sequence[str] | None = None,
    countries: Sequence[str] | None = None,
    limit: int | None = None,
    dry_run: bool = True,
    progress: Progress | None = None,
) -> IngestReport:
    """Raccolta completa: fonti -> normalizzazione -> dedup -> database.

    **Conferma la sessione** due volte, attorno alle richieste delle fonti a budget:
    il conteggio delle chiamate deve sopravvivere al rollback di tutto il resto,
    anche in una prova a vuoto (le richieste partono lo stesso).
    """
    sources = sync_sources(session)
    attive = [s for s in sources if s.enabled and (not only or s.adapter in set(only))]
    if only:
        sconosciute = set(only) - {s.adapter for s in sources}
        if sconosciute:
            raise SourceError(f"fonti sconosciute: {', '.join(sorted(sconosciute))}")

    query = build_query(session, keywords=keywords, countries=countries, limit=limit)
    province = load_criteria(session).provinces
    report = IngestReport(batch_id=str(uuid.uuid4()), query=query, dry_run=dry_run)

    boards = list(session.scalars(select(Board)))
    attive, prenotate = _prenota_chiamate(session, attive, report.batch_id)
    raccolti, report.outcomes = collect(
        attive,
        query,
        get_settings(),
        progress=fascia(progress, 0, 85),
        boards=boards,
        noti=_external_id_noti(session, attive),
        prenotate=prenotate,
    )
    _conferma_chiamate(session, prenotate, report.outcomes, dry_run=dry_run)
    avanza(progress, 90, "unisco i duplicati")
    if not dry_run:
        # Prima la scadenza, poi la scrittura: un annuncio appena uscito non deve
        # essere unito a una riga che sta per essere svuotata.
        report.expired = expire(session, utcnow())
        raccolti = without_expired(session, raccolti, sources, province)
    report.groups = dedup.group(raccolti, province)

    duplicati = len(raccolti) - len(report.groups)
    for esito in report.outcomes:
        # Il conteggio dei duplicati è di lotto, non di fonte: un annuncio è
        # duplicato *rispetto a un altro*, e attribuirlo a una delle due fonti
        # sarebbe arbitrario. Si distribuisce in proporzione a quanto raccolto.
        esito.duplicate = round(duplicati * esito.fetched / len(raccolti)) if raccolti else 0

    if not dry_run:
        per_fonte, report.persisted_new, report.persisted_updated = persist(
            session, report.groups, sources, province
        )
        for esito in report.outcomes:
            esito.new = per_fonte[esito.slug]
        _write_run_rows(session, report, attive, prenotate)
        segna_esito_board(boards, report.outcomes)
        for source in attive:
            ultimo = next((o for o in report.outcomes if o.slug == source.adapter), None)
            if ultimo is not None:
                source.last_run_at = utcnow()
                source.last_error = ultimo.error

    return report


def _write_run_rows(
    session: Session,
    report: IngestReport,
    sources: Sequence[Source],
    prenotate: Mapping[str, Run],
) -> None:
    per_slug = {s.adapter: s for s in sources}
    fine = utcnow()
    for esito in report.outcomes:
        source = per_slug.get(esito.slug)
        riga = prenotate.get(esito.slug)
        if riga is None:
            riga = Run(
                batch_id=report.batch_id,
                source_id=source.id if source else None,
                started_at=fine - dt.timedelta(seconds=esito.elapsed),
                api_calls=esito.api_calls,
            )
            session.add(riga)
        riga.status = esito.status
        riga.finished_at = fine
        riga.jobs_fetched = esito.fetched
        riga.jobs_new = esito.new
        riga.jobs_duplicate = esito.duplicate
        riga.error = esito.error
    session.flush()
