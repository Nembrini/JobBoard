"""Riconoscimento degli annunci ripetuti.

Lo stesso posto di lavoro compare su Adzuna, su JSearch e sulla board Greenhouse
dell'azienda. Sono tre righe della stessa cosa: mostrarle tutte e tre in
dashboard rende la tabella inutile, e candidarsi tre volte è peggio.

La dedup è a due livelli, perché i due problemi sono diversi:

1. **Chiave canonica** — azienda + ruolo + città, normalizzati. Cattura i casi
   in cui il titolo è identico. Costa una lettura indicizzata.
2. **SimHash della descrizione** — cattura i casi in cui il titolo differisce
   ("Backend Developer" contro "Backend Developer (Java)") ma il testo è lo
   stesso annuncio. Serve perché la chiave canonica, da sola, è troppo rigida.

La stessa posizione aperta in più città (stessa azienda, stesso titolo) è **una
riga sola**: la città mostrata è quella preferita da Filippo, e le altre restano
elencate in ``other_places``. Prima vinceva la prima città incontrata, e 26
annunci milanesi erano spariti sotto Torino o Roma.

Quando due annunci sono la stessa cosa, si tiene **la versione migliore**: quella
con il link ATS diretto, perché è l'unica che abilita la candidatura automatica.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from ..models.enums import TIER_A_ATS, AtsType, WorkMode
from .normalize import NormalizedJob, Place, canonical_key
from .places import city_key, in_home_area
from .text import hamming, normalize_company

#: Bit di differenza sotto i quali due descrizioni sono lo stesso annuncio.
#: Su 64 bit, 10 corrisponde all'85% di somiglianza. Due testi indipendenti ne
#: differiscono di una trentina: la soglia non è delicata.
MAX_HAMMING_DISTANCE = 10

#: Bit di differenza sopra i quali due descrizioni intere parlano di posti
#: diversi, anche a parità di azienda e titolo: le agenzie pubblicano "Java
#: Developer" a Milano tutto l'anno, per clienti diversi. Misurato sui dati veri:
#: lo stesso annuncio ripreso da due fonti arriva fino a 24.
MIN_DISTANCE_FOR_OTHER_JOB = 24

#: Sotto questa lunghezza il SimHash non è affidabile: un estratto di due righe
#: da Jooble produce impronte casuali, e i 500 caratteri di Adzuna sono spesso la
#: sola presentazione dell'azienda, uguale per ruoli diversi — un annuncio .NET si
#: era preso React, Python e Java. Per quegli annunci vale solo la chiave.
_MIN_CHARS_FOR_SIMHASH = 600

#: Le fonti scrivono così quando l'azienda manca: non è un nome, e due annunci
#: con questa dicitura non sono della stessa azienda.
_AZIENDA_IGNOTA = normalize_company("Azienda non dichiarata")


@dataclass
class JobGroup:
    """Un annuncio e tutte le sue apparizioni."""

    canonical: NormalizedJob
    variants: list[NormalizedJob]

    @property
    def sources(self) -> list[str]:
        return sorted({v.source for v in self.variants})


@dataclass(frozen=True)
class Known:
    """Un annuncio già in tabella, senza i testi.

    Il confronto con l'arretrato ha bisogno di una riga di identificativi, non di
    centinaia di megabyte di descrizioni ed embedding riletti a ogni run.
    """

    id: int
    canonical_key: str
    company_normalized: str
    #: Già riletta con le regole di oggi: in tabella c'è ancora "Milano MI".
    city: str | None
    country: str | None
    location_raw: str | None
    work_mode: WorkMode
    ral: int
    simhash: int
    content_hash: str
    chars: int
    is_active: bool
    first_seen_at: dt.datetime
    last_seen_at: dt.datetime


#: Un annuncio appena raccolto o già in tabella: si confrontano allo stesso modo.
type Listing = NormalizedJob | Known


def is_same(a: NormalizedJob, b: NormalizedJob) -> bool:
    """``True`` se i due annunci sono lo stesso posto di lavoro."""
    if ruolo := role_key(a):
        stesso_ruolo = ruolo == role_key(b) and not other_text(a, b)
        return stesso_ruolo or same_by_content(a, b)
    # Senza azienda il titolo non basta: tre annunci anonimi "Java Developer" a
    # Milano sono tre posti diversi, finché il testo non dice il contrario.
    return a.canonical_key == b.canonical_key and same_text(a, b)


def same_text(a: Listing, b: Listing) -> bool:
    """Lo stesso testo, per annunci che hanno già in comune il titolo."""
    return a.content_hash == b.content_hash or hamming(a.simhash, b.simhash) <= MAX_HAMMING_DISTANCE


def other_text(a: Listing, b: Listing) -> bool:
    """Due descrizioni intere che non si somigliano: due posti diversi.

    Vale solo fra testi lunghi. Gli estratti di Adzuna prendono ogni volta un
    pezzo diverso dello stesso annuncio, e il confronto li direbbe tutti nuovi.
    """
    # ponytail: due clienti diversi della stessa agenzia, entrambi visti solo come
    # estratto, restano uniti. Serve il testo intero per distinguerli.
    return _both_long(a, b) and hamming(a.simhash, b.simhash) > MIN_DISTANCE_FOR_OTHER_JOB


def _both_long(a: Listing, b: Listing) -> bool:
    return all(
        (x.chars if isinstance(x, Known) else len(x.description_clean)) >= _MIN_CHARS_FOR_SIMHASH
        for x in (a, b)
    )


def title_key(job: Listing) -> str:
    """Azienda + titolo, cioè la chiave canonica senza la città."""
    return job.canonical_key.rpartition("|")[0]


def role_key(job: Listing) -> str | None:
    """La stessa posizione aperta in più sedi. ``None`` se l'azienda non è dichiarata."""
    if not job.company_normalized or job.company_normalized == _AZIENDA_IGNOTA:
        return None
    return title_key(job)


def same_city(a: str | None, b: str | None) -> bool:
    """``False`` solo se le due città sono dichiarate e diverse."""
    return not a or not b or city_key(a) == city_key(b)


def same_site(a: Listing, b: Listing) -> bool:
    """``True`` se i due annunci parlano dello stesso posto di lavoro fisico.

    Una città che manca non è una città uguale. "Remote, Italy" unito a Torino in
    sede prendeva il link di Torino, e "Lombardia" diventava Torino e veniva
    scartato. Con una città sola decide il testo.
    """
    if a.city and b.city:
        return city_key(a.city) == city_key(b.city)
    stessa_modalita = (a.work_mode is WorkMode.REMOTE) == (b.work_mode is WorkMode.REMOTE)
    if a.city or b.city:
        return stessa_modalita and same_text(a, b)
    return stessa_modalita or same_text(a, b)


def same_by_content(a: Listing, b: Listing) -> bool:
    """Confronto sul testo, ma solo fra annunci della stessa azienda.

    Il vincolo sull'azienda non è un'ottimizzazione: due offerte di aziende
    diverse possono avere descrizioni quasi identiche — le agenzie ripubblicano
    lo stesso testo per clienti diversi — e unirle nasconderebbe un annuncio
    vero.
    """
    if not a.company_normalized or a.company_normalized != b.company_normalized:
        return False
    # Titolo diverso *e* città diversa: il testo in comune è la presentazione
    # dell'azienda, non lo stesso posto.
    if not same_city(a.city, b.city):
        return False
    return _both_long(a, b) and hamming(a.simhash, b.simhash) <= MAX_HAMMING_DISTANCE


def group(jobs: Iterable[NormalizedJob], home_city: str | None = None) -> list[JobGroup]:
    """Raggruppa gli annunci di un lotto, unendo i duplicati."""
    gruppi: list[JobGroup] = []
    per_ruolo: defaultdict[str, list[JobGroup]] = defaultdict(list)
    per_azienda: defaultdict[str, list[JobGroup]] = defaultdict(list)

    for job in jobs:
        ruolo = role_key(job)
        stesso_ruolo = per_ruolo[ruolo] if ruolo else []
        esistente = next((g for g in stesso_ruolo if not other_text(g.canonical, job)), None)
        if esistente is None:
            # La chiave non basta: si cerca anche per contenuto fra i gruppi
            # della stessa azienda, dove i titoli potrebbero differire.
            esistente = next(
                (g for g in per_azienda[job.company_normalized] if is_same(g.canonical, job)),
                None,
            )
        if esistente is None:
            esistente = JobGroup(canonical=merge([job], home_city), variants=[job])
            gruppi.append(esistente)
            per_azienda[job.company_normalized].append(esistente)
        else:
            esistente.variants.append(job)
            esistente.canonical = merge(esistente.variants, home_city)

        if ruolo and not any(g is esistente for g in stesso_ruolo):
            stesso_ruolo.append(esistente)

    return gruppi


def merge(variants: Sequence[NormalizedJob], home_city: str | None = None) -> NormalizedJob:
    """Compone la versione migliore a partire da tutte le apparizioni.

    Non si sceglie una variante e si buttano le altre: ognuna può avere il pezzo
    che manca alle altre. L'aggregatore conosce la RAL, la board ATS ha la
    descrizione completa e il link al form vero.

    Link, RAL e data vengono però solo dalle varianti della **sede scelta**: il
    link di Torino accanto alla città Milano porterebbe alla candidatura sbagliata.
    """
    variants = [_prefer_home(v, home_city) for v in variants]
    if len(variants) == 1:
        return variants[0]

    sede = _chosen_site(variants, home_city)
    base = max(sede, key=_richness)

    migliore_ats = next(
        (v for v in sede if v.ats_type in TIER_A_ATS),
        next((v for v in sede if v.ats_type is not AtsType.UNKNOWN), None),
    )
    con_ral = next((v for v in sede if v.salary.is_stated), None)
    # Il testo della sede scelta, se è intero; altrimenti quello di una sorella.
    intere = [v for v in sede if len(v.description_clean) >= _MIN_CHARS_FOR_SIMHASH]
    piu_lunga = max(intere or variants, key=lambda v: len(v.description_clean))
    con_data = [v for v in sede if v.posted_at]
    citta = base.city or next((v.city for v in sede if v.city), None)

    return replace(
        base,
        canonical_key=canonical_key(base.company, base.title, citta),
        description_raw=piu_lunga.description_raw,
        description_clean=piu_lunga.description_clean,
        simhash=piu_lunga.simhash,
        content_hash=piu_lunga.content_hash,
        salary=con_ral.salary if con_ral else base.salary,
        # Il link ATS vince sempre su quello dell'aggregatore: è l'unico che
        # porta al form vero invece che a una pagina di reindirizzamento.
        apply_url=(migliore_ats.apply_url if migliore_ats else None) or base.apply_url,
        ats_type=migliore_ats.ats_type if migliore_ats else base.ats_type,
        ats_board_token=migliore_ats.ats_board_token if migliore_ats else base.ats_board_token,
        ats_job_id=migliore_ats.ats_job_id if migliore_ats else base.ats_job_id,
        url=migliore_ats.url if migliore_ats else base.url,
        # La data più vecchia è quella vera: gli aggregatori usano la data in cui
        # hanno indicizzato l'annuncio, non quella in cui è stato pubblicato.
        posted_at=min((v.posted_at for v in con_data), default=None),  # type: ignore[type-var]
        city=citta,
        country=base.country or next((v.country for v in sede if v.country), None),
        other_places=_other_places(citta, variants),
    )


def _is_home(job: NormalizedJob, home_city: str | None) -> bool:
    return bool(home_city) and in_home_area(
        home_city or "", job.country, job.city, job.location_raw
    )


def _prefer_home(job: NormalizedJob, home_city: str | None) -> NormalizedJob:
    """Per un annuncio con più sedi, mette davanti quella preferita."""
    if not home_city or not job.other_places or in_home_area(home_city, job.country, job.city):
        return job
    casa = next((p for p in job.other_places if in_home_area(home_city, p[2], p[0])), None)
    if casa is None:
        return job
    citta, regione, paese = casa
    altre: tuple[Place, ...] = (
        (job.city, job.region, job.country),
        *(p for p in job.other_places if p != casa),
    )
    return replace(
        job,
        city=citta,
        region=regione,
        country=paese,
        canonical_key=canonical_key(job.company, job.title, citta),
        other_places=altre,
    )


def _chosen_site(variants: Sequence[NormalizedJob], home_city: str | None) -> list[NormalizedJob]:
    """Le varianti della sede da mostrare.

    In ordine: la città preferita; un remoto, che vale ovunque e che sparirebbe
    dietro una sede lontana; chi non dichiara la città, che potrebbe essere quella
    preferita; la RAL dichiarata più alta; la variante più completa.
    """
    if casa := [v for v in variants if _is_home(v, home_city)]:
        return casa
    if remote := [v for v in variants if v.work_mode is WorkMode.REMOTE]:
        return remote
    if home_city and (
        mute := [
            v
            for v in variants
            if not v.city and not any(a.city and same_site(v, a) for a in variants)
        ]
    ):
        return mute

    def ral(v: NormalizedJob) -> int:
        return (v.salary.eur_year_max or v.salary.eur_year_min or 0) if v.salary.is_stated else 0

    scelta = max(variants, key=lambda v: (ral(v), _richness(v)))
    return [v for v in variants if same_site(v, scelta)]


def _other_places(citta: str | None, variants: Sequence[NormalizedJob]) -> tuple[Place, ...]:
    luoghi = {
        city_key(p[0]): p
        for v in variants
        for p in ((v.city, v.region, v.country), *v.other_places)
        if p[0] and city_key(p[0]) != city_key(citta)
    }
    return tuple(luoghi.values())


def _richness(job: NormalizedJob) -> tuple[int, int, int, int]:
    """Quanto è completa una variante. Decide quale fa da base alla fusione."""
    return (
        2 if job.ats_type in TIER_A_ATS else 1 if job.ats_type is not AtsType.UNKNOWN else 0,
        1 if job.salary.is_stated else 0,
        1 if job.city else 0,
        len(job.description_clean),
    )
