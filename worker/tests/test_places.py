"""Test su luoghi, sedi multiple e scadenza: i modi in cui si perdevano annunci di Milano."""

from __future__ import annotations

import datetime as dt

import pytest

from jobboard.models.enums import WorkMode
from jobboard.pipeline import dedup
from jobboard.pipeline import normalize as norm
from jobboard.pipeline.criteria import MatchCriteria
from jobboard.pipeline.dedup import Known
from jobboard.pipeline.filters import apply_filters
from jobboard.pipeline.ingest import _assign, _is_other_site, _site_rank, find_known
from jobboard.pipeline.places import in_home_area
from tests.test_matching import make_job
from tests.test_pipeline import _normalized, _raw

MILANO = MatchCriteria(home_city="Milano")


def _passa(location: str, country: str | None = "IT") -> bool:
    """Come lo vede il filtro dopo la normalizzazione vera."""
    citta, regione, paese = norm.split_location(location, country)
    job = make_job(
        location_raw=location, city=citta, region=regione, country=paese, other_cities=[]
    )
    return not apply_filters([job], MILANO, today=job.first_seen_at).rejected


@pytest.mark.parametrize(
    "luogo",
    [
        "Milano",
        "Milano MI",
        "Milano (MI)",
        "Milano MI  (+ 1 altra)",
        "Milan",
        "Milan, Italy",
        "Italy - Milan",
        "Hybrid - Milan",
        "Milan; Rome",
        "London, UK; Milan, Italy",
        "Lanza, Milano",
        "Provincia di Milano, Lombardia",
        "Assago",
        "Assago MI",
        "Sesto San Giovanni, Lombardia",
        "Cassano d'Adda",
        # La città non è dichiarata: il silenzio non esclude.
        "Italian Republic",
        "Lombardia, Italia",
        "Lombardy, Italy",
        "Italy",
        "Italy (Remote)",
        "Varie sedi",
        "Tutta Italia",
        # Le forme che il nome esatto non riconosce.
        "Milano-Bicocca",
        "Torino-Milano",
        "Hinterland milanese",
        "S. Donato Milanese",
    ],
)
def test_milano_and_silent_places_pass(luogo: str) -> None:
    assert _passa(luogo)


@pytest.mark.parametrize(
    "luogo",
    [
        "Roma",
        "Germany - Munich",
        "Cassano Magnago, Provincia di Varese",
        "Roma RM",
        "Torino, Piemonte",
        "Monza MB",
        "Lazio, Italia",
        "Milano Marittima, RA",
        "Via Milano 12, Torino",
        "Corso Milano, Verona",
    ],
)
def test_other_places_are_still_rejected(luogo: str) -> None:
    assert not _passa(luogo)


def test_rows_saved_with_the_old_rules_are_repaired_by_the_filter() -> None:
    """Le righe già in tabella hanno "Milano MI" o "Italian Republic" nella colonna."""
    for citta in ("Milano MI", "Italian Republic", "Lombardia"):
        job = make_job(city=citta, location_raw=citta)
        assert not apply_filters([job], MILANO, today=job.first_seen_at).rejected


def test_mi_is_not_milano_outside_italy() -> None:
    assert not in_home_area("Milano", "US", "Detroit MI")


@pytest.mark.parametrize(
    ("grezzo", "atteso"),
    [
        ("Milano MI", ("Milano", None, "IT")),
        ("Milan, Italy", ("Milano", None, "IT")),
        ("Ivrea TO", ("Ivrea", None, "IT")),
        ("Lombardia, Italia", (None, "Lombardia", "IT")),
        ("Provincia di Milano, Lombardia", (None, "Lombardia", "IT")),
        ("Italian Republic", (None, None, "IT")),
    ],
)
def test_split_location_italian_forms(
    grezzo: str, atteso: tuple[str | None, str | None, str | None]
) -> None:
    assert norm.split_location(grezzo, "IT") == atteso


# --- la stessa posizione in più città -----------------------------------------


def _sedi(*citta: str, **altro: object) -> list[norm.NormalizedJob]:
    return [
        _normalized(external_id=c, location=f"{c}, Italia", url=f"https://x/{c}", **altro)
        for c in citta
    ]


def test_same_job_in_many_cities_is_one_row_in_the_preferred_city() -> None:
    gruppi = dedup.group(_sedi("Torino", "Milano", "Roma"), "Milano")
    assert len(gruppi) == 1
    scelto = gruppi[0].canonical
    assert scelto.city == "Milano"
    assert scelto.url == "https://x/Milano"
    assert scelto.canonical_key.endswith("|milano")
    assert scelto.other_cities == ("Roma", "Torino")


def test_without_a_preferred_city_the_highest_stated_salary_wins() -> None:
    torino, roma = _sedi("Torino", "Roma")
    ricca = _normalized(
        external_id="b", location="Bologna, Italia", salary_min=40000, salary_currency="EUR"
    )
    assert dedup.group([torino, ricca, roma], None)[0].canonical.city == "Bologna"


def test_one_listing_with_many_locations_shows_the_preferred_one() -> None:
    job = _normalized(location="London, UK; Milan, Italy")
    scelto = dedup.group([job], "Milano")[0].canonical
    assert (scelto.city, scelto.other_cities, scelto.country) == ("Milano", ("London",), "IT")


def test_a_different_role_in_another_city_is_not_merged() -> None:
    """Il testo uguale era la presentazione dell'azienda: ruoli diversi sparivano."""
    testo = "<p>" + "Siamo una multinazionale della consulenza informatica. " * 30 + "</p>"
    net, react = (
        _normalized(title=t, external_id=t, location=f"{c}, Italia", description=testo)
        for t, c in ((".NET Developer", "Torino"), ("React Developer", "Milano"))
    )
    assert len(dedup.group([net, react], "Milano")) == 2


def test_undeclared_companies_are_never_merged_across_cities() -> None:
    assert len(dedup.group(_sedi("Torino", "Milano", company="Azienda non dichiarata"))) == 2


# --- remoto -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("testo", "atteso"),
    [
        ("Offriamo contratto full remote in tutta Italia.", WorkMode.REMOTE),
        ("Lavoro 100% da remoto.", WorkMode.REMOTE),
        ("La posizione non è full remote.", WorkMode.ON_SITE),
        ("Non è previsto il full remote.", WorkMode.ON_SITE),
        ("Full remote dopo il primo anno.", WorkMode.ON_SITE),
        ("Full remote e contratto a tempo indeterminato dopo 6 mesi.", WorkMode.REMOTE),
        ("Nessun vincolo di sede, full remote.", WorkMode.REMOTE),
        ("Senza vincoli di sede e full remote.", WorkMode.REMOTE),
        ("Ral riservata, full remote.", WorkMode.REMOTE),
        ("Siamo una remote-friendly company.", WorkMode.ON_SITE),
    ],
)
def test_full_remote_in_the_text_beats_a_false_flag(testo: str, atteso: WorkMode) -> None:
    """JSearch dichiara ``false`` su quasi tutto, anche sugli annunci full remote."""
    assert norm.work_mode(_raw(is_remote=False), testo) is atteso


# --- scadenza -----------------------------------------------------------------

ORA = dt.datetime(2026, 12, 14, tzinfo=dt.UTC)


LUNGO = "Cerchiamo uno sviluppatore Java per un cliente bancario di Milano. " * 20
ALTRO = "Il team mobile costruisce app Kotlin con Compose e rilasci settimanali. " * 20


def _noto(job: norm.NormalizedJob, *, giorni: int = 1, **altro: object) -> Known:
    """La riga già in tabella per ``job``, vista l'ultima volta ``giorni`` fa."""
    visto = ORA - dt.timedelta(days=giorni)
    campi: dict[str, object] = {
        "id": 1,
        "canonical_key": job.canonical_key,
        "company_normalized": job.company_normalized,
        "city": job.city,
        "country": job.country,
        "location_raw": job.location_raw,
        "work_mode": job.work_mode,
        "ral": 0,
        "simhash": job.simhash,
        "content_hash": job.content_hash,
        "chars": len(job.description_clean),
        "is_active": True,
        "first_seen_at": visto,
        "last_seen_at": visto,
    }
    return Known(**{**campi, **altro})  # type: ignore[arg-type]


def _cerca(job: norm.NormalizedJob, noto: Known, *ids: int) -> Known | None:
    trovate = find_known(job, [noto], set(ids), ORA, "Milano")
    return trovate[0][1] if trovate else None


def test_the_same_title_with_another_full_text_is_another_job() -> None:
    """Le agenzie pubblicano "Java Developer" a Milano tutto l'anno, per clienti diversi.

    Uniti, il secondo annuncio spariva insieme al primo, alla scadenza del primo.
    """
    uno, due = _normalized(description=LUNGO), _normalized(external_id="2", description=ALTRO)
    assert len(dedup.group([uno, due], "Milano")) == 2
    assert _cerca(due, _noto(uno)) is None


def test_two_groups_never_share_a_row() -> None:
    """Una riga vecchia con due annunci diversi: la riscrivevano a turno a ogni run."""
    uno, due = _normalized(description=LUNGO), _normalized(external_id="2", description=ALTRO)
    gruppi = dedup.group([uno, due], "Milano")
    assert len(_assign(gruppi, [{1}, {1}], [_noto(uno)], ORA, "Milano")) == 1


def test_anonymous_listings_match_only_on_the_same_text() -> None:
    ignota = "Azienda non dichiarata"
    noto = _noto(_normalized(company=ignota, description=LUNGO))
    assert _cerca(_normalized(company=ignota, description=LUNGO), noto) is noto
    assert _cerca(_normalized(company=ignota, description=ALTRO), noto) is None


def test_a_known_id_survives_a_retouched_title_but_not_another_city() -> None:
    noto = _noto(_normalized(title="Java Developer", location="Milano, Italia"))
    assert _cerca(_normalized(title="Java Guru", location="Milano, Italia"), noto, 1) is noto
    assert _cerca(_normalized(title="Java Guru", location="Roma, Italia"), noto, 1) is None


def test_a_known_id_survives_a_corrected_company_name() -> None:
    noto = _noto(_normalized(company="Azienda non dichiarata", location="Milano, Italia"))
    assert _cerca(_normalized(company="Acme", location="Milano, Italia"), noto, 1) is noto


def test_an_old_application_does_not_hide_the_reopened_position() -> None:
    """Una candidatura non scade: resta attiva, ma dopo un mese non assorbe più niente."""
    vecchia = _normalized(description=LUNGO)
    assert _cerca(_normalized(description=ALTRO), _noto(vecchia, giorni=40)) is None


def _vince(nuovo: norm.NormalizedJob, vecchio: norm.NormalizedJob) -> bool:
    noto = _noto(vecchio)
    return _is_other_site(noto, nuovo, False) and (
        _site_rank(nuovo, "Milano") > _site_rank(noto, "Milano")
    )


def test_home_beats_remote_and_remote_beats_another_city() -> None:
    torino, milano, roma = _sedi("Torino", "Milano", "Roma")
    roma_remota = _normalized(location="Roma, Italia", is_remote=True)
    assert _vince(milano, torino)
    assert _vince(milano, roma_remota)
    assert _vince(roma_remota, torino)
    assert not _vince(roma, roma_remota)


def test_a_missing_city_is_not_the_same_city() -> None:
    """ "Remote, Italy" prendeva il link di Torino; "Lombardia" diventava Torino e spariva."""
    torino = _normalized(location="Torino, Italia", description=LUNGO, is_remote=False)
    remoto = _normalized(location="Remote, Italy", description=LUNGO, is_remote=True)
    lombardia = _normalized(location="Lombardia, Italia", description="breve", is_remote=False)
    assert _vince(remoto, torino)
    assert _vince(lombardia, torino)
    assert not _vince(torino, lombardia)
    assert dedup.group([torino, lombardia], "Milano")[0].canonical.city is None
    # Lo stesso testo dice che è lo stesso posto: la città si conosce.
    muto = _normalized(location="Italia", description=LUNGO, is_remote=False)
    assert dedup.group([torino, muto], "Milano")[0].canonical.city == "Torino"
