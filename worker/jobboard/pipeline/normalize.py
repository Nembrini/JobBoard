"""Da :class:`RawJob` a annuncio canonico.

Ogni fonte descrive le stesse cose con parole proprie: "Full-time" e "Tempo
pieno", "Remote" e "Smart working", "Mid-Senior level" e "3+ years". Qui
diventano gli enum del dominio, una volta sola, così che il matching e la
dashboard non debbano mai più sapere da dove arriva un annuncio.

Regola trasversale: **quando il segnale non c'è, il valore è ``UNKNOWN``**. Un
annuncio senza modalità dichiarata non è on-site per default — quella sarebbe
un'invenzione che poi filtra via annunci buoni.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, cast

from sqlalchemy import String
from sqlalchemy.orm import InstrumentedAttribute

from ..models import Job, JobSourceLink
from ..models.enums import AtsType, ContractType, Seniority, WorkMode
from ..sources.base import RawJob
from . import salary as salary_mod
from .places import display_city, names_province, region_name
from .text import (
    content_hash,
    html_to_text,
    normalize_company,
    normalize_key,
    simhash,
    spell_languages,
)

#: Un luogo: ``(città, regione, paese)``. Ogni pezzo può mancare.
type Place = tuple[str | None, str | None, str | None]


@dataclass(frozen=True)
class NormalizedJob:
    """Un annuncio pronto per il database, indipendente dalla fonte."""

    source: str
    external_id: str

    title: str
    company: str
    company_normalized: str
    canonical_key: str
    content_hash: str
    simhash: int

    location_raw: str | None
    city: str | None
    region: str | None
    country: str | None
    work_mode: WorkMode

    salary: salary_mod.Salary

    contract_type: ContractType
    seniority: Seniority
    job_family: str | None

    description_raw: str
    description_clean: str
    lang: str | None

    url: str
    apply_url: str | None
    ats_type: AtsType
    ats_board_token: str | None
    ats_job_id: str | None

    posted_at: datetime | None
    #: Il portale che pubblica davvero l'annuncio, quando la fonte e' un
    #: aggregatore. Passa da qui senza essere toccato: e' un nome proprio, e
    #: normalizzarlo vorrebbe dire riscrivere "LinkedIn" a modo nostro.
    publisher: str | None = None
    #: Le altre sedi della stessa posizione, come ``(città, regione, paese)``.
    other_places: tuple[Place, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def other_cities(self) -> tuple[str, ...]:
        return tuple(sorted({p[0] for p in self.other_places if p[0]}))


def normalize(job: RawJob) -> NormalizedJob:
    """Traduce un annuncio grezzo nella forma canonica."""
    clean = html_to_text(job.description)
    title = _fit(tidy_title(job.title), Job.title)
    company = _fit(job.company.strip(), Job.company)
    sede, *altri = (_fit_place(p) for p in split_locations(job.location, job.country))
    city, region, country = sede
    salary = _salary(job)

    return NormalizedJob(
        source=job.source,
        external_id=job.external_id,
        title=title,
        company=company,
        company_normalized=_fit(normalize_company(company), Job.company_normalized),
        canonical_key=canonical_key(company, title, city),
        content_hash=content_hash(f"{title}\n{clean}"),
        simhash=simhash(clean or title),
        location_raw=_fit(job.location, Job.location_raw),
        city=city,
        region=region,
        country=country,
        work_mode=work_mode(job, clean),
        salary=replace(salary, currency=_fit(salary.currency, Job.salary_currency)),
        contract_type=contract_type(job, clean),
        seniority=seniority(job),
        job_family=job_family(title),
        description_raw=job.description,
        description_clean=clean,
        lang=detect_language(clean or title),
        url=job.url,
        apply_url=job.apply_url,
        ats_type=job.ats_type,
        ats_board_token=_fit(job.ats_board_token, Job.ats_board_token),
        ats_job_id=_fit(job.ats_job_id, Job.ats_job_id),
        posted_at=job.posted_at,
        publisher=_fit(job.publisher, JobSourceLink.publisher),
        other_places=tuple(altri),
        raw=job.raw,
    )


def _length(colonna: InstrumentedAttribute[Any]) -> int:
    return cast(int, cast(String, colonna.type).length)


def _fit[T: str | None](valore: T, colonna: InstrumentedAttribute[Any]) -> T:
    """Taglia alla larghezza della colonna, letta dal modello.

    Una stringa troppo lunga fa rifiutare l'INSERT, e il salvataggio è una
    transazione sola: un annuncio si portava via tutti gli altri.
    """
    if not valore:
        return valore
    return cast(T, str(valore)[: _length(colonna)].rstrip())


def _fit_place(place: Place) -> Place:
    citta, regione, paese = place
    return _fit(citta, Job.city), _fit(regione, Job.region), _fit(paese, Job.country)


def _or_hash(chiave: str, limite: int) -> str:
    """Oltre il limite un hash, non il prefisso: troncare farebbe collidere."""
    if len(chiave) <= limite:
        return chiave
    return f"sha256:{hashlib.sha256(chiave.encode()).hexdigest()}"


def canonical_key(company: str, title: str, city: str | None) -> str:
    """Chiave di primo livello per la dedup: azienda + ruolo + città.

    Non include la fonte, ovviamente: serve proprio a far collidere lo stesso
    annuncio visto da fonti diverse.
    """
    ruolo = "|".join((normalize_company(company), normalize_key(spell_languages(title))))
    # Ruolo e città hanno ciascuno il suo tetto: la dedup taglia la chiave
    # all'ultima barra, e la parte del ruolo non deve dipendere dalla città.
    spazio_citta = _length(Job.city)
    spazio_ruolo = _length(Job.canonical_key) - spazio_citta - 1
    return f"{_or_hash(ruolo, spazio_ruolo)}|{_or_hash(normalize_key(city), spazio_citta)}"


# --- titolo -------------------------------------------------------------------

#: Suffissi di genere obbligatori negli annunci in area tedesca e francese.
_TITLE_NOISE = re.compile(
    # Il separatore e' opzionale: "Softwareentwickler m/w/d" senza trattino ne'
    # parentesi e' altrettanto comune di "Softwareentwickler (m/w/d)".
    r"\s*[-–|(]?\s*(?:m/w/d|w/m/d|m/f/d|f/m/d|m/f/x|d/f/m|h/f|m/f|m/w)\s*\)?\s*$",  # noqa: RUF001
    re.IGNORECASE,
)


def tidy_title(title: str) -> str:
    """Toglie i suffissi di genere, che sporcano ogni confronto.

    "Softwareentwickler (m/w/d)" e "Softwareentwickler" sono lo stesso ruolo, ma
    con il suffisso la chiave canonica non collide e l'embedding spende token su
    una formula legale.
    """
    return _TITLE_NOISE.sub("", title).strip(" -–|")  # noqa: RUF001


# --- modalità di lavoro -------------------------------------------------------

#: "Hybrid app", "cloud ibrido": nomi di tecnologie, non il modo di lavorare.
_TECNOLOGIA_IBRIDA = re.compile(
    r"\bhybrid[- ](?:mobile|web|apps?|applications?|cloud|framework|search"
    r"|architectures?|infrastructures?)\b"
    r"|\b(?:app|applicazione|cloud|mobile|architettura|infrastruttura)\s+ibrid[oa]\b",
    re.IGNORECASE,
)
_HYBRID = re.compile(r"\b(hybrid|ibrid[oa]|misto|part[- ]?remote)\b", re.IGNORECASE)
_REMOTE = re.compile(
    r"\b(remote|remoto|da remoto|smart[- ]working|telelavoro|work from home)\b",
    re.IGNORECASE,
)
_FULL_REMOTE = re.compile(
    r"\b(full[- ]remote|fully[- ]remote|100 ?% (?:da )?remot[eo]|remote 100 ?%)\b", re.IGNORECASE
)
#: "Non è previsto il full remote": la negazione sta poco prima, nella stessa
#: frase. "Senza vincoli di sede" e "nessun obbligo" invece promettono, non negano.
_NEGAZIONE = re.compile(
    r"\b(?:(?:non?|not)(?!\s+solo\b|\s+only\b|[- ]?code\b)|cannot|\w+n['\u2019]t"
    r"|(?:senza|without|nessun\w*)(?!\s+(?:\w+\s+)?(?:vincol|obblig|limit|problem|constraint)))\b",
    re.IGNORECASE,
)
#: "Lo smart working non è previsto": la negazione può anche seguire.
_NEGAZIONE_DOPO = re.compile(
    r"\s*(?:(?:work|working)\s+)?(?:(?:è|e'|is)\s+)?(?:non|not|isn't)\s+(?:(?:è|e'|is)\s+)?"
    r"(?:previst|possibil|disponibil|consentit|ammess"
    r"|available|possible|offered|supported|an option)",
    re.IGNORECASE,
)
#: "Full remote dopo il primo anno", "riservato ai senior": non vale per tutti, o
#: non da subito. Conta solo se segue subito: "full remote e contratto a tempo
#: indeterminato dopo 6 mesi" è remoto dal primo giorno.
_CONDIZIONE = re.compile(r"\s*(?:\w+\s+){0,2}?(?:dopo|after|riservat\w*|reserved)\b", re.IGNORECASE)


def _dichiara(modalita: re.Pattern[str], testo: str) -> bool:
    """``True`` se il testo afferma la modalità senza negarla né condizionarla.

    Nel dubbio è ``False``: una modalità sbagliata decide il filtro sul luogo.
    """
    return any(
        not _NEGAZIONE.search(frase[max(0, m.start() - 40) : m.start()])
        and not _NEGAZIONE_DOPO.match(frase, m.end())
        and not _CONDIZIONE.match(frase, m.end())
        for frase in re.split(r"[.\n;:,!?]", _TECNOLOGIA_IBRIDA.sub(" ", testo))
        for m in modalita.finditer(frase)
    )


_ONSITE = re.compile(
    r"\b(on[- ]?site|in sede|in presenza|presso la sede|office[- ]based)\b",
    re.IGNORECASE,
)


def work_mode(job: RawJob, description: str) -> WorkMode:
    """Modalità di lavoro, in ordine di affidabilità del segnale.

    L'ordine conta: il campo strutturato della fonte batte il testo, e il titolo
    batte la descrizione. Cercare "remote" nella descrizione è l'ultima risorsa
    perché mezza Silicon Valley scrive "we are a remote-friendly company" in
    fondo ad annunci rigorosamente on-site.
    """
    testa = f"{job.title}\n{job.location or ''}"
    # JSearch dichiara ``false`` sul 97% degli annunci, anche su quelli che nel
    # testo scrivono "full remote": quel falso non e' un dato, e prenderlo per
    # buono faceva scartare per citta' dei lavori remoti.
    if (
        job.is_remote is False
        and not _dichiara(_HYBRID, testa)
        and _dichiara(_FULL_REMOTE, description)
    ):
        return WorkMode.REMOTE
    # Un annuncio marcato remoto che parla di ibrido è ibrido: è il caso comune
    # degli aggregatori, che appiattiscono tutto su una spunta sì/no.
    if _dichiara(_HYBRID, testa):
        return WorkMode.HYBRID
    if job.is_remote is True:
        return WorkMode.HYBRID if _dichiara(_HYBRID, description[:1500]) else WorkMode.REMOTE
    if _dichiara(_REMOTE, testa):
        return WorkMode.REMOTE
    if _ONSITE.search(testa):
        return WorkMode.ON_SITE
    if job.is_remote is False:
        return WorkMode.ON_SITE

    inizio = description[:1500]
    if _dichiara(_HYBRID, inizio):
        return WorkMode.HYBRID
    if _dichiara(_REMOTE, inizio):
        return WorkMode.REMOTE
    return WorkMode.UNKNOWN


# --- contratto ----------------------------------------------------------------

#: Ordine significativo: si ferma alla prima corrispondenza, e le voci più
#: specifiche vengono prima. "Full-time internship" è uno stage, non un
#: indeterminato. "Contract" da solo viene dopo i tipi dichiarati, altrimenti
#: "permanent contract" risulta freelance; "full-time" non basta a smentirlo.
_CONTRACT_PATTERNS: tuple[tuple[ContractType, str], ...] = (
    (ContractType.INTERNSHIP, r"\b(intern|internship|stage|tirocin\w*|praktikum)\b"),
    (ContractType.APPRENTICESHIP, r"\b(apprendistato|apprenticeship|ausbildung)\b"),
    (ContractType.CONTRACT, r"\b(freelance|contractor|partita iva|p\.? ?iva|b2b)\b"),
    (ContractType.FIXED_TERM, r"\b(fixed[- ]term|temporary|tempo determinato|befristet)\b"),
    (ContractType.PART_TIME, r"\b(part[- ]?time|tempo parziale|teilzeit)\b"),
    (ContractType.PERMANENT, r"\b(permanent|indeterminato|unbefristet)\b"),
    (ContractType.CONTRACT, r"\bcontract\b"),
    (ContractType.PERMANENT, r"\b(full[- ]?time|vollzeit)\b"),
)

_CONTRACTS = tuple((tipo, re.compile(p, re.IGNORECASE)) for tipo, p in _CONTRACT_PATTERNS)


def contract_type(job: RawJob, description: str) -> ContractType:
    testo = " ".join(filter(None, (job.contract_hint, job.title)))
    for tipo, pattern in _CONTRACTS:
        if pattern.search(testo):
            return tipo
    # La descrizione è meno affidabile: "possibilità di stage" in fondo a un
    # annuncio per senior non lo rende uno stage. Si guardano solo le prime righe.
    for tipo, pattern in _CONTRACTS:
        if pattern.search(description[:800]):
            return tipo
    return ContractType.UNKNOWN


# --- livello ------------------------------------------------------------------

_SENIORITY_PATTERNS: tuple[tuple[Seniority, str], ...] = (
    (Seniority.INTERN, r"\b(intern|internship|stage|tirocin\w*|working student|werkstudent)\b"),
    (Seniority.PRINCIPAL, r"\b(principal|distinguished|architect|director|vp|head of)\b"),
    (Seniority.LEAD, r"\b(lead|staff|manager|team lead|tech lead|responsabile)\b"),
    (Seniority.SENIOR, r"\b(senior|sr\.?|esperto|expert|mid[- ]senior)\b"),
    (Seniority.JUNIOR, r"\b(junior|jr\.?|entry[- ]level|graduate|neolaureat\w*|trainee)\b"),
    (Seniority.MID, r"\b(mid[- ]?level|intermediate|middle)\b"),
)

_SENIORITIES = tuple((livello, re.compile(p, re.IGNORECASE)) for livello, p in _SENIORITY_PATTERNS)


#: I gradi dello stesso mestiere: un testo che ne nomina due li accetta entrambi.
#: Il "mid" da solo conta solo qui, e "Mid-Senior" è un'etichetta sola. Stage e junior
#: sono un grado solo: "Junior Internship" è uno stage, non una scelta fra i due.
_GRADI = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        "|".join(p for v, p in _SENIORITY_PATTERNS if v in (Seniority.INTERN, Seniority.JUNIOR)),
        *(p for v, p in _SENIORITY_PATTERNS if v is Seniority.SENIOR),
        r"\b(mid(?![- ]?senior)|intermediate|middle)\b",
    )
)
#: "Senior/Lead", "Senior or Tech Lead": anche un grado e un ruolo in alternativa.
_ALTERNATIVA = re.compile(
    r"\b(?:mid|senior|sr)\.?\s*(?:/|\||\bor\b|\bo\b)\s*(?:(?:tech|team)\s+)?"
    r"(?:lead|principal|staff|architect)\b",
    re.IGNORECASE,
)


def _level(testo: str) -> Seniority | None:
    """Il livello nominato: ``None`` se il testo tace, ``UNKNOWN`` se ne ammette più d'uno.

    ``UNKNOWN`` è l'unico valore che il filtro sul livello non scarta mai.
    """
    livelli = [livello for livello, pattern in _SENIORITIES if pattern.search(testo)]
    if (
        sum(bool(grado.search(testo)) for grado in _GRADI) > 1
        or _ALTERNATIVA.search(testo)
        # "Junior Project Manager": il ruolo non dice il livello. Lo stage sì.
        or (
            Seniority.JUNIOR in livelli
            and Seniority.INTERN not in livelli
            and {Seniority.LEAD, Seniority.PRINCIPAL} & set(livelli)
        )
    ):
        return Seniority.UNKNOWN
    return livelli[0] if livelli else None


def seniority(job: RawJob) -> Seniority:
    """Livello dichiarato dalla fonte, altrimenti dedotto dal titolo.

    Il campo della fonte viene prima perché è un dato, mentre il titolo è una
    scelta di marketing: "Senior" nel titolo di un annuncio che poi chiede due
    anni di esperienza succede di continuo.
    """
    for testo in (job.seniority_hint, job.title):
        if testo and (livello := _level(testo)):
            return livello
    return Seniority.UNKNOWN


# --- famiglia di ruolo --------------------------------------------------------

#: È la colonna "tipo di lavoro" della dashboard. Ordine significativo: le
#: famiglie più specifiche vengono prima di quelle generiche, altrimenti
#: "Machine Learning Engineer" finirebbe fra i software developer.
_FAMILY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("Machine Learning Engineer", r"\b(machine learning|ml engineer|deep learning|nlp)\b"),
    ("Data Scientist", r"\b(data scientist|scienziat[oa] dei dati|statistician)\b"),
    ("Data Engineer", r"\b(data engineer|etl|data platform|analytics engineer)\b"),
    ("Data Analyst", r"\b(data analyst|business intelligence|bi analyst|analista dati)\b"),
    ("DevOps / SRE", r"\b(devops|sre|site reliability|platform engineer|cloud engineer)\b"),
    ("Security Engineer", r"\b(security|sicurezza informatica|appsec|cybersecurity)\b"),
    ("Mobile Developer", r"\b(mobile|android|ios|flutter|react native)\b"),
    ("Frontend Developer", r"\b(frontend|front[- ]end|react|angular|vue|ui engineer)\b"),
    ("Backend Developer", r"\b(backend|back[- ]end|server[- ]side|api engineer)\b"),
    ("Fullstack Developer", r"\b(full[- ]?stack)\b"),
    ("QA Engineer", r"\b(qa|quality assurance|test engineer|tester)\b"),
    ("Embedded Engineer", r"\b(embedded|firmware|rtos|plc)\b"),
    ("Product Manager", r"\b(product manager|product owner)\b"),
    # Nessun confine di parola in coda, di proposito: il tedesco compone i nomi e
    # "Softwareentwickler" e' una parola sola. Con "\bentwickler\b" nessun
    # annuncio tedesco veniva classificato, e la Germania e' uno dei mercati
    # scelti. Vale anche per "engineering" e "developers".
    ("Software Developer", r"\b(software|developer|engineer|sviluppat|programmier|programmat)"),
)

_FAMILIES = tuple((nome, re.compile(p, re.IGNORECASE)) for nome, p in _FAMILY_PATTERNS)


def job_family(title: str) -> str | None:
    """Categoria leggibile del ruolo, per la colonna "tipo" della dashboard."""
    for nome, pattern in _FAMILIES:
        if pattern.search(title):
            return nome
    return None


# --- luogo --------------------------------------------------------------------

#: Nomi di paese come compaiono negli annunci -> ISO alpha-2. Coperti i mercati
#: scelti più quelli che ricorrono negli annunci remote.
_COUNTRY_NAMES = {
    "italia": "IT", "italy": "IT", "italie": "IT", "italien": "IT",
    "italian republic": "IT", "repubblica italiana": "IT", "it": "IT",
    "germania": "DE", "germany": "DE", "deutschland": "DE", "allemagne": "DE",
    "paesi bassi": "NL", "netherlands": "NL", "nederland": "NL", "holland": "NL",
    "spagna": "ES", "spain": "ES", "espana": "ES",
    "francia": "FR", "france": "FR", "frankreich": "FR",
    "regno unito": "GB", "united kingdom": "GB", "uk": "GB", "england": "GB",
    "irlanda": "IE", "ireland": "IE", "portogallo": "PT", "portugal": "PT",
    "austria": "AT", "osterreich": "AT",
    "belgio": "BE", "belgium": "BE", "belgique": "BE",
    "svizzera": "CH", "switzerland": "CH", "schweiz": "CH", "suisse": "CH",
    "polonia": "PL", "poland": "PL", "polska": "PL",
    "svezia": "SE", "sweden": "SE", "danimarca": "DK", "denmark": "DK",
    "norvegia": "NO", "norway": "NO", "finlandia": "FI", "finland": "FI",
    "grecia": "GR", "greece": "GR", "romania": "RO",
    "repubblica ceca": "CZ", "czech republic": "CZ", "czechia": "CZ",
    "ungheria": "HU", "hungary": "HU",
    "stati uniti": "US", "united states": "US", "usa": "US", "u s a": "US",
    "canada": "CA", "india": "IN", "australia": "AU", "brasile": "BR", "brazil": "BR",
}  # fmt: skip

#: Valori che occupano il campo luogo senza indicare un luogo. Sono frequenti
#: sulle board remote, dove quel campo dice *da dove si può lavorare*.
_NON_PLACES = frozenset(
    {
        "remote", "remoto", "worldwide", "anywhere", "global", "europe", "emea",
        "eu", "europa", "multiple locations", "various", "n a", "unknown",
        "remote emea", "remote europe", "remote worldwide", "fully remote",
        "latam", "americas", "apac", "united states or canada",
        # "Ovunque" come lo scrive Google for Jobs nelle lingue dei mercati cercati.
        "varie sedi", "diverse sedi", "tutta italia", "nord italia", "centro italia",
        "sud italia", "italia settentrionale", "italia centrale", "italia meridionale",
        "sede da definire", "da definire",
        "ovunque", "beliebiger ort", "cualquier lugar", "cualquier ubicacion", "overal",
        "hybrid", "ibrido", "on-site", "onsite", "on site", "in sede", "full remote",
    }
)  # fmt: skip

_LOCATION_SPLIT = re.compile(r"[,/]|\s+[-–]\s+")  # noqa: RUF001


#: "(+ 1 altra)", "(MI)", "(Remote)": precisazioni, mai il nome del luogo.
_PARENTESI = re.compile(r"\([^)]*\)")
#: La sigla della provincia in coda: "Ivrea TO". Vale solo per l'Italia.
_SIGLA = re.compile(r"\s+[A-Z]{2}$")


def split_locations(raw: str | None, declared_country: str | None) -> list[Place]:
    """Tutte le sedi di un annuncio, la principale per prima. Mai vuota.

    Il punto e virgola separa le sedi ("London, UK; Milan, Italy"): prenderne
    una sola faceva sparire Milano ogni volta che non era la prima.
    """
    pezzi = [p for p in (raw or "").split(";") if p.strip()]
    if len(pezzi) < 2:
        return [split_location(raw, declared_country)]
    sedi = [split_location(p, declared_country if i == 0 else None) for i, p in enumerate(pezzi)]
    return list(dict.fromkeys(sedi))


def split_location(raw: str | None, declared_country: str | None) -> Place:
    """Da "Milano, Italia" a ``("Milano", None, "IT")``.

    Il paese dichiarato dalla fonte ha la precedenza sul testo: è un dato
    strutturato, mentre il testo è quello che ha scritto chi ha pubblicato.

    Paese, regione e provincia **non sono una città**: prendere il primo pezzo
    qualunque fosse salvava "Lombardia" e "Italian Republic" come città, e il
    filtro le scartava perché diverse da Milano.
    """
    country = declared_country.upper()[:2] if declared_country else None
    testo = _PARENTESI.sub(" ", raw or "").split(";")[0]

    citta = regione = None
    for pezzo in (p.strip() for p in _LOCATION_SPLIT.split(testo)):
        chiave = normalize_key(pezzo)
        if not chiave or chiave in _NON_PLACES or names_province(pezzo):
            continue
        if codice := _COUNTRY_NAMES.get(chiave):
            country = country or codice
        elif country in (None, "IT") and (nome := region_name(pezzo)):
            regione = nome
        elif citta is None:
            citta = pezzo
        elif regione is None:
            regione = pezzo

    if citta and country in (None, "IT"):
        if country == "IT":
            citta = _SIGLA.sub("", citta)
        citta = display_city(citta)
    return citta, regione, country


# --- retribuzione e lingua ----------------------------------------------------

#: Valuta implicita quando l'annuncio scrive una cifra senza simbolo.
_CURRENCY_BY_COUNTRY = {
    "IT": "EUR", "DE": "EUR", "NL": "EUR", "ES": "EUR", "FR": "EUR", "IE": "EUR",
    "PT": "EUR", "AT": "EUR", "BE": "EUR", "GR": "EUR", "FI": "EUR",
    "GB": "GBP", "CH": "CHF", "PL": "PLN", "SE": "SEK", "DK": "DKK", "NO": "NOK",
    "CZ": "CZK", "US": "USD", "CA": "CAD", "AU": "AUD",
}  # fmt: skip


def _salary(job: RawJob) -> salary_mod.Salary:
    """Preferisce i campi strutturati; ricade sul testo solo se non ce ne sono."""
    strutturata = salary_mod.from_structured(
        job.salary_min, job.salary_max, job.salary_currency, job.salary_period
    )
    if strutturata.is_stated:
        return strutturata
    if job.salary_text:
        valuta = _CURRENCY_BY_COUNTRY.get((job.country or "").upper())
        return salary_mod.parse(job.salary_text, default_currency=valuta, period=job.salary_period)
    return salary_mod.NOT_STATED


#: Parole di servizio delle lingue dei mercati cercati, senza quelle che stanno
#: anche nei nomi di tecnologie ("on", "as": "Ruby on Rails", "Infrastructure as Code").
_PAROLE_DI_SERVIZIO = frozenset(
    """
    the and of to in for with we you our are be will your an
    il la le di che per con del della dei nel nella un una gli siamo sono
    der die das und mit für wir sie ist sind ein eine einen zu auf den dem
    les des et pour avec nous vous est une dans aux
    el los las y para que
    de het een en van voor met wij je zijn
    os um uma com não em do da
    w z na do się oraz jest dla
    och att det som för med og til af
    """.split()  # noqa: SIM905
)
#: Sotto queste parole un testo deve mostrare la sua lingua; sopra, basta il modello.
_TESTO_BREVE = 80


def detect_language(text: str) -> str | None:
    """Lingua dell'annuncio: serve al filtro dello Stadio 0 e alla lingua del CV."""
    if len(text) < 40:
        return None
    # Il classificatore risponde anche a un elenco di tecnologie, e sicuro di sé
    # ("Java, Spring Boot, Docker" è tedesco al 99%): la lingua decide lo scarto
    # e la lingua del CV, quindi senza prove resta ignota.
    parole = re.findall(r"[^\W\d_]+", text[:4000].lower())
    if len(parole) < _TESTO_BREVE and len(_PAROLE_DI_SERVIZIO.intersection(parole)) < 2:
        return None
    try:
        import py3langid

        code, _ = py3langid.classify(text[:4000])
        return str(code)
    except Exception:  # pragma: no cover - la lingua non è mai bloccante
        return None
