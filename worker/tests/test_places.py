"""Test su luoghi, sedi multiple e scadenza: i modi in cui si perdevano annunci di Milano."""

from __future__ import annotations

import datetime as dt

import pytest

from jobboard.models.enums import WorkMode
from jobboard.pipeline import dedup, places
from jobboard.pipeline import normalize as norm
from jobboard.pipeline.criteria import MatchCriteria
from jobboard.pipeline.dedup import Known
from jobboard.pipeline.filters import apply_filters
from jobboard.pipeline.ingest import _assign, _is_other_site, _site_rank, find_known
from jobboard.pipeline.places import in_zona, provincia_di
from tests.test_matching import make_job
from tests.test_pipeline import _normalized, _raw

MILANO = MatchCriteria(provinces=("MI",))
#: Le province di Filippo da quando vive a Vimercate.
ZONA = MatchCriteria(provinces=("MI", "MB", "LC"))


def _passa(location: str, country: str | None = "IT", criteri: MatchCriteria = MILANO) -> bool:
    """Come lo vede il filtro dopo la normalizzazione vera."""
    citta, regione, paese = norm.split_location(location, country)
    job = make_job(
        location_raw=location, city=citta, region=regione, country=paese, other_cities=[]
    )
    return not apply_filters([job], criteri, today=job.first_seen_at).rejected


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
    assert not in_zona(("MI",), "Detroit MI")


# --- province preferite --------------------------------------------------------


@pytest.mark.parametrize(
    "luogo",
    [
        "Vimercate (MB)",
        "Vimercate",
        "Osnago, LC, IT",
        "Osnago",
        "Arcore MB",
        "Monza",
        "Monza, Lombardy, Italy",
        "Lecco",
        "Valmadrera (LC)",
        "Provincia di Monza e della Brianza",
        "Monza e Brianza",
        "Milano MI",
        "Lanza, Milano",
        "Assago",
        "Lombardia",
        "Lombardy, Italy",
    ],
)
def test_the_preferred_provinces_pass(luogo: str) -> None:
    assert _passa(luogo, criteri=ZONA)


@pytest.mark.parametrize(
    "luogo",
    ["Roma", "Roma RM", "Bergamo, BG", "Torino, Piemonte", "Lazio, Italia", "Milano Marittima, RA"],
)
def test_outside_the_preferred_provinces_is_rejected(luogo: str) -> None:
    assert not _passa(luogo, criteri=ZONA)


def test_the_reason_names_the_provinces() -> None:
    job = make_job(city="Roma", location_raw="Roma", other_cities=[])
    [scarto] = apply_filters([job], ZONA, today=job.first_seen_at).rejected
    assert scarto.reason == "città: Roma non è in MI, MB, LC e l'annuncio non è remoto"


def test_a_region_passes_only_if_it_contains_a_preferred_province() -> None:
    roma = MatchCriteria(provinces=("RM",))
    assert not _passa("Lombardia, Italia", criteri=roma)
    assert _passa("Lazio, Italia", criteri=roma)


def test_hybrid_counts_as_on_site_and_remote_always_passes() -> None:
    for modo, scartato in (
        (WorkMode.HYBRID, True),
        (WorkMode.ON_SITE, True),
        (WorkMode.REMOTE, False),
    ):
        job = make_job(city="Roma", location_raw="Roma", work_mode=modo, other_cities=[])
        assert bool(apply_filters([job], ZONA, today=job.first_seen_at).rejected) is scartato


@pytest.mark.parametrize(
    ("province", "luogo", "atteso"),
    [
        # Una sigla da sola non dice niente: "Ruginello" è una frazione, non un comune.
        (("MB",), "Ruginello MB", False),
        (("MB",), "MB", False),
        # IT e IN non sono province, anche accanto a un comune.
        (("MI",), "Milano, IT", True),
        # Gli omonimi si distinguono solo con la sigla accanto.
        (("TO",), "Samone (TO)", True),
        (("TO",), "Samone (TN)", False),
        (("TN",), "Samone", True),
        # Una sigla che il comune non porta non lo sposta di provincia.
        (("MB",), "Vimercate (LC)", True),
        (("LC",), "Vimercate (LC)", False),
        # I comuni bilingui si riconoscono in tutte e due le lingue.
        (("BZ",), "Bozen", True),
        (("MI",), "Via Milano 12, Torino", False),
        (("MI",), "Hinterland milanese", True),
    ],
)
def test_in_zona(province: tuple[str, ...], luogo: str, atteso: bool) -> None:
    assert in_zona(province, luogo) is atteso


@pytest.mark.parametrize(
    ("citta", "sigla"),
    [
        ("Vimercate", "MB"),
        ("Milan", "MI"),
        ("Città di Milano", "MI"),
        ("Osnago", "LC"),
        ("Atlantide", None),
        (None, None),
    ],
)
def test_provincia_di(citta: str | None, sigla: str | None) -> None:
    assert provincia_di(citta) == sigla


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
    gruppi = dedup.group(_sedi("Torino", "Milano", "Roma"), ("MI",))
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
    assert dedup.group([torino, ricca, roma], ())[0].canonical.city == "Bologna"


def test_one_listing_with_many_locations_shows_the_preferred_one() -> None:
    job = _normalized(location="London, UK; Milan, Italy")
    scelto = dedup.group([job], ("MI",))[0].canonical
    assert (scelto.city, scelto.other_cities, scelto.country) == ("Milano", ("London",), "IT")


def test_a_different_role_in_another_city_is_not_merged() -> None:
    """Il testo uguale era la presentazione dell'azienda: ruoli diversi sparivano."""
    testo = "<p>" + "Siamo una multinazionale della consulenza informatica. " * 30 + "</p>"
    net, react = (
        _normalized(title=t, external_id=t, location=f"{c}, Italia", description=testo)
        for t, c in ((".NET Developer", "Torino"), ("React Developer", "Milano"))
    )
    assert len(dedup.group([net, react], ("MI",))) == 2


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
    trovate = find_known(job, [noto], set(ids), ORA, ("MI",))
    return trovate[0][1] if trovate else None


def test_the_same_title_with_another_full_text_is_another_job() -> None:
    """Le agenzie pubblicano "Java Developer" a Milano tutto l'anno, per clienti diversi.

    Uniti, il secondo annuncio spariva insieme al primo, alla scadenza del primo.
    """
    uno, due = _normalized(description=LUNGO), _normalized(external_id="2", description=ALTRO)
    assert len(dedup.group([uno, due], ("MI",))) == 2
    assert _cerca(due, _noto(uno)) is None


def test_two_groups_never_share_a_row() -> None:
    """Una riga vecchia con due annunci diversi: la riscrivevano a turno a ogni run."""
    uno, due = _normalized(description=LUNGO), _normalized(external_id="2", description=ALTRO)
    gruppi = dedup.group([uno, due], ("MI",))
    assert len(_assign(gruppi, [{1}, {1}], [_noto(uno)], ORA, ("MI",))) == 1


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
        _site_rank(nuovo, ("MI",)) > _site_rank(noto, ("MI",))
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
    assert dedup.group([torino, lombardia], ("MI",))[0].canonical.city is None
    # Lo stesso testo dice che è lo stesso posto: la città si conosce.
    muto = _normalized(location="Italia", description=LUNGO, is_remote=False)
    assert dedup.group([torino, muto], ("MI",))[0].canonical.city == "Torino"


def test_the_shown_site_is_in_any_preferred_province() -> None:
    gruppi = dedup.group(_sedi("Torino", "Vimercate", "Roma"), ("MI", "MB", "LC"))
    assert gruppi[0].canonical.city == "Vimercate"


# --- luoghi che non sono luoghi ----------------------------------------------


@pytest.mark.parametrize("paese", ["IT", None])
@pytest.mark.parametrize(
    "luogo",
    [
        "Da concordare",
        "Sedi varie",
        "Sede da definire",
        "Più sedi",
        "Su tutto il territorio nazionale",
        "Presso il cliente",
        "Sedi varie in tutta Italia",
        "N/D",
        "Varie sedi (Nord Italia)",
    ],
)
def test_a_place_that_is_not_a_place_counts_as_not_declared(luogo: str, paese: str | None) -> None:
    assert _passa(luogo, paese, ZONA)


@pytest.mark.parametrize("paese", ["IT", None])
@pytest.mark.parametrize(
    "luogo",
    [
        "Barcellona",
        "Barcelona",
        "Berlin",
        "Mestre",
        "Da concordare, Torino",
        "Sedi varie; Roma",
        "Sede di Roma",
        "Da concordare, Lazio",
    ],
)
def test_a_real_place_beside_the_filler_is_still_rejected(luogo: str, paese: str | None) -> None:
    if luogo.endswith("Lazio") and paese is None:
        pytest.skip("una regione scarta solo gli annunci italiani")
    assert not _passa(luogo, paese, ZONA)


def test_the_rejection_names_the_real_city_not_the_filler() -> None:
    job = make_job(location_raw="Da concordare, Torino", city="Da concordare", other_cities=[])
    scarto = apply_filters([job], ZONA, today=job.first_seen_at).rejected[0]
    assert scarto.detail.startswith("Torino ")


def test_no_comune_is_mistaken_for_filler() -> None:
    comuni, _ = places._tabelle()
    assert not [c for c in comuni if places.senza_non_luoghi(c) != c]
