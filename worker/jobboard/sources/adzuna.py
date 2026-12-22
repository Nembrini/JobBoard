"""Adzuna — aggregatore con copertura europea, chiave gratuita.

È la fonte più importante per il mercato italiano ed europeo on-site: copre
IT, DE, NL, ES, FR, UK e altri con un piano gratuito ampio.

**Il campo `salary_is_predicted` è la ragione per cui questo adapter esiste così
com'è.** Adzuna restituisce una retribuzione anche quando l'annuncio non ne
dichiara alcuna, stimandola dal titolo e dalla zona. È un dato utile per loro e
velenoso per noi: la dashboard promette *"RAL se dichiarata"*, e mostrare una
stima come se fosse dichiarata è esattamente il genere di bugia che rende
inutilizzabile una tabella. Quando `salary_is_predicted` vale `"1"`, la
retribuzione viene scartata.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

from ..models.enums import SalaryPeriod
from .base import (
    HttpClient,
    RawJob,
    SearchQuery,
    SourceAdapter,
    SourceError,
    parse_iso,
    register,
)

log = logging.getLogger(__name__)

_ENDPOINT = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"

#: Paesi serviti da Adzuna, in ISO alpha-2 minuscolo. Chiederne uno fuori elenco
#: restituisce 404, e il messaggio dell'API non dice perché.
SUPPORTED_COUNTRIES = frozenset(
    {
        "at", "au", "be", "br", "ca", "ch", "de", "es", "fr", "gb",
        "in", "it", "mx", "nl", "nz", "pl", "sg", "us", "za",
    }
)  # fmt: skip

#: Valuta per paese: l'API restituisce gli importi senza dichiararla.
_CURRENCY_BY_COUNTRY = {
    "at": "EUR", "be": "EUR", "de": "EUR", "es": "EUR", "fr": "EUR",
    "it": "EUR", "nl": "EUR", "gb": "GBP", "us": "USD", "ca": "CAD",
    "au": "AUD", "ch": "CHF", "pl": "PLN", "br": "BRL", "in": "INR",
    "mx": "MXN", "nz": "NZD", "sg": "SGD", "za": "ZAR",
}  # fmt: skip

#: Massimo consentito dall'API per pagina.
_MAX_PER_PAGE = 50

#: Raggio della ricerca in citta': copre l'hinterland, non le province vicine.
_DISTANCE_KM = 20


@register
class AdzunaAdapter(SourceAdapter):
    slug = "adzuna"
    display_name = "Adzuna"
    required_settings = ("adzuna_app_id", "adzuna_app_key")
    default_rate_limit_per_min = 25

    def fetch(self, query: SearchQuery, http: HttpClient) -> Iterator[RawJob]:
        if missing := self.missing_settings():
            raise SourceError(f"Adzuna non configurato: manca {', '.join(missing)}")

        countries = [c.lower() for c in query.countries if c.lower() in SUPPORTED_COUNTRIES]
        if skipped := sorted({c.lower() for c in query.countries} - set(countries)):
            # Non è un errore: alcuni mercati semplicemente non sono su Adzuna.
            # Ma va detto, altrimenti sembra che la fonte non trovi nulla lì.
            log.info(
                "Adzuna non copre %s: quei mercati vanno cercati con le altre fonti",
                ", ".join(skipped),
            )

        # In Italia ogni parola si cerca a livello nazionale e poi una volta per
        # provincia preferita: la ricerca nazionale da sola dava a Milano un annuncio
        # su dieci, quella in citta' da sola perderebbe i remoti.
        yield from self.fetch_each(
            (
                f"{country} {keyword}" + (f" ({where})" if where else ""),
                self._search(http, country, keyword, query, where),
            )
            for country in countries
            for keyword in query.keywords
            for where in ((None, *query.cities) if country == "it" else (None,))
        )

    def _search(
        self,
        http: HttpClient,
        country: str,
        keyword: str,
        query: SearchQuery,
        where: str | None = None,
    ) -> Iterator[RawJob]:
        per_page = min(query.max_results_per_keyword, _MAX_PER_PAGE)
        params = {
            "app_id": self.settings.adzuna_app_id,
            "app_key": self.settings.adzuna_app_key.get_secret_value(),
            "results_per_page": per_page,
            "what": keyword,
            "max_days_old": query.posted_within_days,
            "content-type": "application/json",
        }
        if where:
            params |= {"where": where, "distance": _DISTANCE_KM}
        if query.remote_only:
            params["what_or"] = "remote smart working telelavoro"

        payload = http.get_json(_ENDPOINT.format(country=country, page=1), params=params)
        for entry in payload.get("results") or []:
            job = _to_raw_job(entry, country)
            if job is not None:
                yield job


def _to_raw_job(entry: dict[str, Any], country: str) -> RawJob | None:
    job_id = entry.get("id")
    title = entry.get("title")
    if not (job_id and title):
        return None

    company = (entry.get("company") or {}).get("display_name") or "Azienda non dichiarata"
    location = _location(entry.get("location") or {}, country)

    # "1" come stringa, non True: l'API restituisce i booleani come stringhe.
    predicted = str(entry.get("salary_is_predicted", "0")) == "1"
    salary_min = None if predicted else _number(entry.get("salary_min"))
    salary_max = None if predicted else _number(entry.get("salary_max"))

    if country == "it":
        salary_min, salary_max = _da_migliaia(salary_min, salary_max)

    return RawJob(
        source=AdzunaAdapter.slug,
        external_id=str(job_id),
        title=str(title),
        company=str(company),
        url=str(entry.get("redirect_url") or ""),
        description=str(entry.get("description") or ""),
        location=location,
        country=country.upper(),
        posted_at=parse_iso(entry.get("created")),
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=_CURRENCY_BY_COUNTRY.get(country) if salary_min or salary_max else None,
        # Adzuna normalizza tutto ad annuo, quindi il periodo è noto per costruzione.
        salary_period=SalaryPeriod.YEARLY if salary_min or salary_max else None,
        contract_hint=" ".join(
            str(entry.get(field) or "") for field in ("contract_type", "contract_time")
        ).strip()
        or None,
        raw=entry,
    )


def _da_migliaia(minimo: float | None, massimo: float | None) -> tuple[float | None, float | None]:
    """In Italia Adzuna a volte manda 28 e 35 al posto di 28.000 e 35.000.

    Non è una stima ma l'unità di misura, letta sui dati (dicembre 2026, 221
    annunci): dove il testo riporta la cifra è sempre in migliaia (7 su 7), e la
    mediana (40) è vicina a quella delle RAL intere (37.250). Solo Italia e solo fra 20 e
    99: in Germania 25-32 può essere una paga oraria, e sopra 100 si trovano paghe
    al giorno o orarie moltiplicate per 12. Quelle le scarta ``pipeline.salary``.
    """
    importi = [importo for importo in (minimo, massimo) if importo]
    if not importi or not all(20 <= importo < 100 for importo in importi):
        return minimo, massimo
    return minimo and minimo * 1000, massimo and massimo * 1000


def _location(luogo: dict[str, Any], country: str) -> str | None:
    """Il comune, non il quartiere.

    ``display_name`` mette il quartiere per primo ("Lanza, Milano"), e la citta'
    risultava "Lanza". In Italia ``area`` va dal paese al quartiere: il comune e'
    il quarto elemento, la regione il secondo.
    """
    area = luogo.get("area") or []
    if country == "it" and len(area) >= 4:
        return f"{area[3]}, {area[1]}"
    return str(luogo.get("display_name") or "") or None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None
