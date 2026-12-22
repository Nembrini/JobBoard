"""Interfaccia comune a tutte le fonti di annunci.

Un adapter fa **una cosa sola**: interroga la sua API e restituisce dei
:class:`RawJob`. Non normalizza, non deduplica, non scrive sul database. Cosi' le
API di terzi — che cambiano senza preavviso — restano confinate qui, e la
pipeline a valle vede sempre la stessa forma.

Il rate limiting e i retry stanno in :class:`HttpClient` invece che nei singoli
adapter: sono sbagli che si fanno una volta per fonte, e con nove fonti diventano
nove occasioni di farli.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from ..config import Settings
from ..models.enums import AtsType, SalaryPeriod

log = logging.getLogger(__name__)

#: Lunghezza della colonna ``job_source_link.external_id``. Tenuta qui perche' e'
#: il punto in cui si puo' ancora rimediare: oltre, l'errore arriva da Postgres a
#: meta' scrittura e si porta via l'intera transazione.
_MAX_EXTERNAL_ID = 300

#: Il "giorno" dei budget e delle rotazioni e' quello di chi usa il sistema, non UTC
#: (in tabella le date sono UTC: alle 00:30 di Roma la' e' ancora ieri).
ROMA = ZoneInfo("Europe/Rome")


class SourceError(RuntimeError):
    """Errore non recuperabile: chiave sbagliata, endpoint sparito, risposta assurda."""


class SourceTemporaryError(SourceError):
    """Vale la pena ritentare: 429, 5xx, timeout, connessione caduta."""


#: NUL e surrogati isolati. Il primo lo rifiuta Postgres (testo e JSONB), i secondi
#: Pydantic e la codifica UTF-8. Le emoji intere non c'entrano: in Python sono un
#: carattere solo, quindi un surrogato che si vede qui e' per forza spaiato.
_NON_VALIDI = re.compile(r"[\x00\ud800-\udfff]")


def _ripulisci(valore: Any) -> Any:
    if isinstance(valore, str):
        return _NON_VALIDI.sub("", valore)
    if isinstance(valore, dict):
        return {_ripulisci(k): _ripulisci(v) for k, v in valore.items()}
    if isinstance(valore, list):
        return [_ripulisci(v) for v in valore]
    return valore


class RawJob(BaseModel):
    """Un annuncio come lo restituisce una fonte, prima di ogni normalizzazione.

    I campi ``*_hint`` contengono le parole della fonte cosi' come sono: la
    traduzione in enum e' un lavoro di :mod:`jobboard.pipeline.normalize`, che
    puo' cambiare idea senza toccare nove adapter.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: str
    #: Identificativo presso la fonte. Deve essere stabile fra due run, altrimenti
    #: lo stesso annuncio risulta nuovo ogni giorno.
    external_id: str
    title: str
    company: str
    url: str

    description: str = ""
    location: str | None = None
    #: ISO 3166-1 alpha-2, solo se la fonte lo dichiara.
    country: str | None = None
    #: ``None`` significa "la fonte non si esprime", che e' diverso da "non remoto".
    is_remote: bool | None = None

    posted_at: dt.datetime | None = None

    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: SalaryPeriod | None = None
    #: Retribuzione presente solo come testo ("40-50k RAL"): la interpreta
    #: :mod:`jobboard.pipeline.salary`.
    salary_text: str | None = None

    contract_hint: str | None = None
    seniority_hint: str | None = None

    #: Link diretto al form di candidatura, quando la fonte lo distingue dalla
    #: pagina dell'annuncio.
    apply_url: str | None = None
    ats_type: AtsType = AtsType.UNKNOWN
    ats_board_token: str | None = None
    ats_job_id: str | None = None

    #: Il portale su cui l'annuncio e' davvero pubblicato, quando la fonte e' un
    #: aggregatore: "LinkedIn", "Indeed", "hireskys.com".
    #:
    #: Serve perche' senza, in dashboard, un annuncio LinkedIn e uno Indeed
    #: compaiono entrambi come "jsearch" — il nome del tubo, non quello della
    #: sorgente. E' il nome del portale la cosa che si guarda per decidere se
    #: fidarsi di un annuncio e come candidarsi.
    publisher: str | None = None

    #: Payload originale, salvato in ``job_source_link.raw``: permette di
    #: riprocessare senza rifare la chiamata, che con JSearch pesa sul budget.
    raw: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _senza_caratteri_non_validi(cls, dati: Any) -> Any:
        """Un carattere rotto in un annuncio non deve costare l'intera fonte.

        E' successo: JSearch ha perso sette run per un solo testo. Anche ``raw`` va
        ripulito, perche' li' l'errore arriverebbe solo alla scrittura.
        """
        return _ripulisci(dati)

    @field_validator("external_id")
    @classmethod
    def _entra_nella_colonna(cls, v: str) -> str:
        """Un id piu' lungo della colonna diventa il suo hash, non il suo prefisso.

        La colonna e' ``VARCHAR(300)``, e un id piu' lungo fa **cadere l'intera
        run**: Postgres rifiuta l'INSERT, la transazione va in rollback e si perde
        anche il lavoro delle fonti che avevano funzionato. E' successo davvero,
        quando JSearch e' passato alla v5 e il suo ``job_id`` e' diventato un
        blob da 402 caratteri.

        Si potrebbe tagliare, ma tagliare degli id li fa collidere in silenzio:
        due annunci diversi con lo stesso prefisso diventerebbero lo stesso
        annuncio. Un hash e' invece stabile fra due run — che e' l'unico
        requisito vero di questo campo — e non collide.
        """
        if len(v) <= _MAX_EXTERNAL_ID:
            return v
        digest = hashlib.sha256(v.encode("utf-8")).hexdigest()
        log.warning(
            "external_id di %d caratteri sostituito dal suo hash: la fonte ha "
            "cambiato formato degli identificativi?",
            len(v),
        )
        return f"sha256:{digest}"

    @field_validator("posted_at")
    @classmethod
    def _aware(cls, v: dt.datetime | None) -> dt.datetime | None:
        """Le date senza fuso vanno considerate UTC.

        Meta' delle fonti restituisce ISO senza offset. Le colonne sono
        ``TIMESTAMPTZ``: scriverci un datetime naive lo fa interpretare nel fuso
        del server, e un annuncio pubblicato oggi risulterebbe di due ore fa o fra
        due ore a seconda di dove gira il processo.
        """
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=dt.UTC)
        return v


#: Parole che compaiono in mezzo titolo e non distinguono niente. Tenerle
#: renderebbe "senior" un criterio di pertinenza.
_STOPWORDS = frozenset(
    {
        "senior", "junior", "lead", "staff", "principal", "mid", "level", "entry",
        "and", "or", "the", "di", "de", "dei", "del", "der", "und", "con", "per", "in", "at",
        # "engineer" da solo porta dentro gli ingegneri meccanici e civili: i
        # mestieri informatici che lo usano li riconosce _RUOLI_TECH.
        "engineer", "ingegnere",
    }
)  # fmt: skip

_TOKENS = re.compile(r"[a-z0-9+#]+")

#: Sotto questa lunghezza un token va confrontato per intero: "qa" come prefisso
#: pescherebbe "qatar", "ai" pescherebbe "aircraft".
_MIN_PREFIX_LEN = 4

#: "Back-End", "back end" e "backend" sono la stessa parola. Spezzata, "full stack"
#: lasciava "full" come parola di ricerca, e passava ogni "Full-time accountant".
_COMPOSTE = re.compile(r"\b(full|back|front)[\s-]+(stack|end)\b")

#: Espressioni che contengono una parola di ricerca ma indicano un venditore. Si
#: toglie l'espressione e non si scarta il titolo: "Software Engineer, Sales
#: Platform" resta un annuncio da tenere.
_VENDITA = re.compile(r"\b(?:business|sales)\W+developer|\bsoftware\W+(?:sales|account)\b")

#: Titoli da sviluppatore che non contengono nessuna parola di ricerca. Valgono
#: solo se la ricerca riguarda lo sviluppo (``_RICERCA_SVILUPPO``).
_RUOLI_TECH = re.compile(
    r"\b(?:devops|sre)\b"
    r"|(?<!\w)(?:frontend|backend|fullstack|web|mobile|android|ios|java|javascript|typescript"
    r"|python|php|ruby|rust|go|golang|kotlin|scala|c\+\+|c#|\.net|node(?:\.?js)?|react|angular"
    r"|vue|data|cloud|platform|machine learning|ml|ai|embedded|firmware)"
    r"\W+(?:engineer|developer|programmer)"
)

#: Gli stessi, in italiano. Servono parole di ricerca italiane: il filtro non
#: traduce, e chi cerca solo in inglese non vuole annunci italiani.
_RUOLI_TECH_IT = re.compile(
    r"\bprogrammator|\bprogrammatric|\bsviluppat(?:or|ric)|\binformatic"
    r"|\bsviluppo\W+(?:\w+\W+)?(?:software|web|app|applica\w+|mobile|frontend|backend|fullstack)\b"
    r"|\b(?:stage|stagista|tirocini\w*)\W+(?:(?:in|ambito|area|settore|reparto)\W+)*it\b"
)

_RICERCA_SVILUPPO = re.compile(r"\b(?:software|developer|programmer|fullstack|backend|frontend)")
#: Serve anche a JSearch, per non cercare parole italiane all'estero.
RICERCA_ITALIANA = re.compile(r"\b(?:sviluppat|programmat|ingegner|informatic)")


def title_matches(title: str, keywords: Sequence[str], extra: str = "") -> bool:
    """Il titolo riguarda una delle ricerche?

    Serve alle fonti che restituiscono l'intera board e vanno filtrate qui: una
    sola azienda grande porterebbe centinaia di annunci di vendita e
    amministrazione dentro la pipeline, e ognuno costerebbe un embedding.

    Il confronto e' **per parola, non per frase**. La prima versione cercava la
    frase come sottostringa e non trovava nulla: "software developer" non compare
    dentro "Senior Software Engineer" ne' dentro "Backend Developer", che sono
    esattamente gli annunci da tenere. Basta che una parola significativa della
    ricerca compaia nel titolo.

    Da solo pero' non basta: "Java Engineer" e "Programmatore" non hanno parole in
    comune con nessuna ricerca, e un'azienda che intitola cosi' spariva. Quando la
    ricerca riguarda lo sviluppo valgono quindi anche ``_RUOLI_TECH`` e, se e' in
    italiano, ``_RUOLI_TECH_IT``.
    """
    if not keywords:
        return True

    titolo = _VENDITA.sub(" ", _unisci(title))
    ricerche = _unisci(" | ".join(keywords))
    italiana = RICERCA_ITALIANA.search(ricerche)
    if (italiana or _RICERCA_SVILUPPO.search(ricerche)) and _RUOLI_TECH.search(titolo):
        return True
    if italiana and _RUOLI_TECH_IT.search(titolo):
        return True

    parole = set(_TOKENS.findall(f"{titolo} {_unisci(extra)}"))
    for keyword in keywords:
        significative = [t for t in _TOKENS.findall(_unisci(keyword)) if t not in _STOPWORDS]
        if any(_present(token, parole) for token in significative):
            return True
    return False


def _unisci(testo: str) -> str:
    return _COMPOSTE.sub(r"\1\2", testo.lower())


def _present(token: str, parole: set[str]) -> bool:
    """Esatto, oppure per prefisso: "developer" deve trovare anche "developers"."""
    if token in parole:
        return True
    if len(token) < _MIN_PREFIX_LEN:
        return False
    return any(parola.startswith(token) for parola in parole)


def from_epoch(seconds: float | int | None) -> dt.datetime | None:
    """Epoch Unix in secondi -> datetime UTC."""
    if not seconds:
        return None
    return dt.datetime.fromtimestamp(float(seconds), tz=dt.UTC)


def from_epoch_ms(millis: float | int | None) -> dt.datetime | None:
    """Epoch in millisecondi -> datetime UTC. Lever li restituisce cosi'."""
    if not millis:
        return None
    return dt.datetime.fromtimestamp(float(millis) / 1000.0, tz=dt.UTC)


def parse_iso(value: str | None) -> dt.datetime | None:
    """ISO 8601 tollerante, con o senza fuso, con o senza ora."""
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


@dataclass(frozen=True)
class SearchQuery:
    """Cosa cercare. Volutamente povera: e' il minimo comune fra nove API diverse.

    Quello che una fonte sa fare in piu' (raggio in km, categoria, tipo di
    contratto) sta nel suo ``config``, non qui.
    """

    keywords: tuple[str, ...]
    #: ISO 3166-1 alpha-2. Le fonti solo-remote lo ignorano.
    countries: tuple[str, ...] = ("it",)
    max_results_per_keyword: int = 50
    posted_within_days: int = 21
    remote_only: bool = False
    #: I capoluoghi delle province preferite ("Milano", "Monza", "Lecco"), per le API
    #: che sanno cercare per luogo. Vuoto se non ce ne sono: la ricerca resta nazionale.
    cities: tuple[str, ...] = ()


#: Un guasto temporaneo (429, 5xx, timeout) si ritenta con backoff; uno definitivo no.
_ritenta = retry(
    retry=retry_if_exception_type(SourceTemporaryError),
    wait=wait_exponential(multiplier=1, min=2, max=20),
    stop=stop_after_attempt(4),
    reraise=True,
)


@dataclass
class HttpClient:
    """Client HTTP con limite di frequenza e retry, condiviso da tutti gli adapter.

    Il limite e' applicato come intervallo minimo fra due chiamate invece che come
    finestra scorrevole: gli adapter girano in sequenza in un solo processo, quindi
    e' equivalente e non richiede stato da mantenere.
    """

    rate_limit_per_min: int = 30
    timeout: float = 20.0
    headers: Mapping[str, str] = field(default_factory=dict)
    user_agent: str = "JobBoard/0.1 (uso personale)"

    #: Chiamate effettuate, per la riga ``run``.
    calls: int = 0
    #: Oltre questo valore di ``calls`` non parte piu' niente; ``None`` = nessun limite.
    #: Sta qui perche' i ritentativi avvengono qui dentro, dove l'adapter non vede:
    #: con un 503 sull'ultima ricerca partivano 9 richieste su un budget di 6.
    tetto: int | None = None
    #: Le chiavi della fonte, da togliere dai messaggi d'errore: finiscono in
    #: console e in ``run.error``. Jooble la vuole nel percorso dell'URL, e una
    #: pagina d'errore puo' ripeterla nel corpo. I token delle board ATS non stanno
    #: qui: devono restare leggibili.
    segreti: tuple[str, ...] = ()
    _last_call: float = 0.0
    _client: httpx.Client | None = None

    def __post_init__(self) -> None:
        if self.rate_limit_per_min <= 0:
            raise ValueError("rate_limit_per_min deve essere positivo")

    @property
    def _min_interval(self) -> float:
        return 60.0 / self.rate_limit_per_min

    def __enter__(self) -> HttpClient:
        self._client = httpx.Client(
            timeout=self.timeout,
            headers={"User-Agent": self.user_agent, **dict(self.headers)},
            follow_redirects=True,
        )
        return self

    def __exit__(self, *exc: object) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def get_json(self, url: str, params: Mapping[str, Any] | None = None) -> Any:
        return self._request("GET", url, params=params)

    def post_json(self, url: str, payload: Mapping[str, Any]) -> Any:
        return self._request("POST", url, json=payload)

    @_ritenta
    def get_text(self, url: str, params: Mapping[str, Any] | None = None) -> str:
        response = self._send("GET", url, params=params)
        return response.text

    @_ritenta
    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        response = self._send(method, url, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            # Capita quando una fonte risponde 200 con una pagina HTML di errore o
            # di manutenzione: e' un guasto temporaneo travestito da successo.
            tipo = response.headers.get("content-type")
            raise self._errore(SourceTemporaryError, url, f"risposta non JSON ({tipo})") from exc

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self._client is None:
            raise SourceError("HttpClient va usato come context manager")
        if self.tetto is not None and self.calls >= self.tetto:
            # ``SourceError`` e non temporaneo: tenacity smette di ritentare.
            raise self._errore(
                SourceError, url, "budget di chiamate esaurito, ritentativo non partito"
            )

        self._wait_for_slot()
        self.calls += 1
        try:
            response = self._client.request(method, url, **kwargs)
        # ``from None``: il messaggio di httpx puo' contenere l'URL intero, chiave compresa.
        except httpx.TimeoutException:
            motivo = f"timeout dopo {self.timeout}s"
            raise self._errore(SourceTemporaryError, url, motivo) from None
        # Un giro di redirect o un URL rotto non guariscono riprovando.
        except (httpx.TooManyRedirects, httpx.InvalidURL) as exc:
            raise self._errore(SourceError, url, type(exc).__name__) from None
        # Il resto (connessione caduta, corpo compresso male) passa. ``RequestError``
        # e non ``TransportError``: un errore che esce di qui senza essere un
        # ``SourceError`` sfugge a chi lo cattura e fa cadere l'intera fonte.
        except httpx.RequestError as exc:
            raise self._errore(SourceTemporaryError, url, type(exc).__name__) from None

        self._raise_for_status(url, response)
        return response

    def _oscura(self, testo: str) -> str:
        for segreto in self.segreti:
            testo = testo.replace(segreto, "***")
        return testo

    def _errore(self, tipo: type[SourceError], url: str, motivo: str) -> SourceError:
        """L'unico punto in cui un URL entra in un messaggio d'errore."""
        return tipo(f"{self._oscura(url)}: {motivo}")

    def _raise_for_status(self, url: str, response: httpx.Response) -> None:
        if response.is_success:
            return
        code = response.status_code
        # 429 e 5xx passano; un 404 su una board che non esiste piu' e' definitivo, e
        # ritentarlo quattro volte con backoff sprecherebbe solo tempo.
        if code == 429 or code >= 500:
            raise self._errore(SourceTemporaryError, url, f"HTTP {code}")
        # Prima si oscura e poi si taglia: il contrario lascia mezza chiave.
        corpo = self._oscura(response.text)[:200]
        raise self._errore(SourceError, url, f"HTTP {code} — {corpo}")

    def _wait_for_slot(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if self._last_call and elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)
        self._last_call = time.monotonic()


class SourceAdapter(ABC):
    """Una fonte di annunci."""

    #: Chiave nel registry e nella colonna ``source.adapter``.
    slug: ClassVar[str]
    display_name: ClassVar[str]
    #: Nomi dei campi di ``Settings`` senza i quali la fonte non puo' funzionare.
    #: Vuoto per le fonti che non richiedono autenticazione.
    required_settings: ClassVar[tuple[str, ...]] = ()
    default_rate_limit_per_min: ClassVar[int] = 30
    #: Tetto di chiamate al giorno imposto dal piano gratuito, se ce n'e' uno.
    default_daily_budget: ClassVar[int | None] = None
    #: ``True`` se la fonte spende una richiesta per ogni annuncio *nuovo* e ha quindi
    #: bisogno di sapere quali ``external_id`` sono gia' in database.
    usa_noti: ClassVar[bool] = False

    def __init__(
        self,
        settings: Settings,
        config: Mapping[str, Any] | None = None,
        *,
        rate_limit_per_min: int | None = None,
    ) -> None:
        self.settings = settings
        self.config = dict(config or {})
        self.rate_limit_per_min = rate_limit_per_min or self.default_rate_limit_per_min
        #: Guasti parziali: una board caduta, un paese che risponde 503. La fonte
        #: prosegue, ma la run li riporta e diventa ``partial``: scritti solo nel
        #: log, una board morta restava invisibile dentro una run ``ok``.
        self.warnings: list[str] = []
        #: Esito di ogni ricerca di ``fetch_each``: ``None`` se ha risposto, il
        #: messaggio se e' caduta. Per gli ATS una ricerca e' una board, e da qui
        #: la raccolta conta i giri falliti di ciascuna.
        self.ricerche: dict[str, str | None] = {}
        #: ``external_id`` gia' in database per questa fonte (anche degli scaduti:
        #: la riga resta). Li passa la raccolta, e solo se ``usa_noti``.
        self.noti: frozenset[str] = frozenset()
        #: Per le fonti a budget: il tetto del giorno (``source.daily_call_budget``)
        #: e quante chiamate ne restano oggi. Li passa la raccolta, che e' l'unica a
        #: leggere il database; ``None`` vale ``default_daily_budget`` per intero.
        self.budget: int | None = None
        self.residuo: int | None = None

    @abstractmethod
    def fetch(self, query: SearchQuery, http: HttpClient) -> Iterator[RawJob]:
        """Restituisce gli annunci della fonte.

        Riceve il client invece di crearlo: cosi' il conteggio delle chiamate e il
        rate limit valgono per l'intera sessione della fonte, e un adapter non puo'
        dimenticarsi di applicarli.
        """

    def fetch_each(self, ricerche: Iterable[tuple[str, Iterator[RawJob]]]) -> Iterator[RawJob]:
        """Esegue piu' ricerche indipendenti: quella che cade non ferma le altre.

        ``except Exception`` e non ``SourceError``: una risposta con una forma
        imprevista alza ``AttributeError``, e bastava quella a saltare tutto il
        resto. Se cadono **tutte** il guasto e' della fonte, e va detto.
        """
        totale = cadute = 0
        for nome, annunci in ricerche:
            totale += 1
            try:
                yield from annunci
            except Exception as exc:
                cadute += 1
                tipo = "" if isinstance(exc, SourceError) else f"{type(exc).__name__}: "
                # Il taglio ferma le risposte lunghe, ma deve lasciare intere le
                # spiegazioni di JSearch, che dicono come rimediare.
                messaggio = f"{self.slug}/{nome}: {tipo}{' '.join(str(exc).split())[:800]}"
                log.warning("%s", messaggio)
                self.warnings.append(messaggio)
                self.ricerche[nome] = messaggio
            else:
                self.ricerche[nome] = None
        if cadute and cadute == totale:
            raise SourceError(f"tutte le ricerche fallite ({totale}): {self.warnings[0]}")

    def is_configured(self) -> bool:
        """``True`` se ci sono tutte le chiavi necessarie."""
        return not self.missing_settings()

    def missing_settings(self) -> list[str]:
        return [name.upper() for name in self.required_settings if not self._chiave(name)]

    def _chiave(self, name: str) -> str:
        value: Any = getattr(self.settings, name, None)
        actual = value.get_secret_value() if isinstance(value, SecretStr) else value
        return str(actual or "")

    def new_client(self) -> HttpClient:
        return HttpClient(
            rate_limit_per_min=self.rate_limit_per_min,
            headers=self.http_headers(),
            segreti=tuple(filter(None, map(self._chiave, self.required_settings))),
        )

    def http_headers(self) -> dict[str, str]:
        return {}

    def __repr__(self) -> str:
        return f"<{type(self).__name__} slug={self.slug!r}>"


# --- registry ----------------------------------------------------------------

_ADAPTERS: dict[str, type[SourceAdapter]] = {}


def register(cls: type[SourceAdapter]) -> type[SourceAdapter]:
    """Decoratore: iscrive un adapter al registry."""
    if cls.slug in _ADAPTERS:
        raise SourceError(f"adapter duplicato: {cls.slug}")
    _ADAPTERS[cls.slug] = cls
    return cls


def get_adapter_class(slug: str) -> type[SourceAdapter]:
    try:
        return _ADAPTERS[slug]
    except KeyError:
        raise SourceError(
            f"fonte sconosciuta: {slug!r}. Disponibili: {', '.join(sorted(_ADAPTERS))}"
        ) from None


def all_adapter_classes() -> dict[str, type[SourceAdapter]]:
    return dict(_ADAPTERS)
