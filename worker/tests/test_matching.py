"""Test dell'imbuto di matching: criteri, filtri, BM25, ordinamento, rubrica.

Nessun database e nessuna chiamata di rete. I modelli SQLAlchemy si istanziano
in memoria — i ``default=`` delle colonne li applica Postgres al momento della
INSERT, quindi qui ogni campo che il codice legge va valorizzato a mano, ed è la
ragione per cui esiste :func:`make_job`.
"""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest
from pydantic import SecretStr, ValidationError

from jobboard.ai import rubric
from jobboard.ai.client import (
    GeminiProvider,
    LLMError,
    LLMProvider,
    LLMResult,
    LLMTemporaryError,
    LLMUsage,
)
from jobboard.ai.rubric import (
    NEUTRAL,
    RUBRIC_WEIGHTS,
    JobAssessment,
    assess,
    build_prompt,
    neutralize_unknowable,
    weighted_total,
)
from jobboard.config import Settings
from jobboard.models import Job, JobRequirements, LLMUsageLog, Match
from jobboard.models.enums import (
    AtsType,
    ContractType,
    LlmUsagePurpose,
    SalaryPeriod,
    Seniority,
    WorkMode,
)
from jobboard.pipeline import criteria as criteria_mod
from jobboard.pipeline import match as match_mod
from jobboard.pipeline import rank as rank_mod
from jobboard.pipeline.bm25 import Bm25, ngrams, tokenize
from jobboard.pipeline.criteria import MatchCriteria, derive_seniority, experience_months
from jobboard.pipeline.filters import FilterResult, Rejection, apply_filters
from jobboard.pipeline.match import (
    MatchReport,
    Scored,
    _new_scored_ids,
    _row,
    _run_stage2,
    _write_stage1,
    persist,
    select_finalists,
)
from jobboard.pipeline.rank import Ranked
from jobboard.schemas import (
    Bullet,
    CandidateAnswers,
    Contact,
    Experience,
    MasterProfile,
    Project,
    Skills,
)

NOW = dt.datetime(2026, 8, 28, tzinfo=dt.UTC)


def make_job(**overrides: Any) -> Job:
    """Un annuncio completo di tutti i campi che i filtri leggono."""
    campi: dict[str, Any] = {
        "id": 1,
        "title": "Backend Developer",
        "company": "Acme",
        "company_normalized": "acme",
        "canonical_key": "acme|backend developer|milano",
        "content_hash": "x" * 64,
        "simhash": 0,
        "location_raw": "Milano",
        "city": "Milano",
        "region": None,
        "country": "IT",
        "work_mode": WorkMode.HYBRID,
        "salary_is_stated": False,
        "salary_min": None,
        "salary_max": None,
        "salary_currency": None,
        "salary_period": None,
        "salary_eur_year_min": None,
        "salary_eur_year_max": None,
        "contract_type": ContractType.PERMANENT,
        "seniority": Seniority.MID,
        "job_family": "Backend Developer",
        "description_raw": "",
        "description_clean": "Sviluppo di API REST in Java con Spring Boot e Oracle.",
        "lang": "it",
        "url": "https://example.com/1",
        "apply_url": None,
        "ats_type": AtsType.UNKNOWN,
        "ats_board_token": None,
        "ats_job_id": None,
        "posted_at": NOW - dt.timedelta(days=3),
        "first_seen_at": NOW,
        "last_seen_at": NOW,
        "is_active": True,
        "embedding": None,
        "embedding_model": None,
    }
    campi.update(overrides)
    return Job(**campi)


def make_profile(**overrides: Any) -> MasterProfile:
    dati: dict[str, Any] = {
        "contact": Contact(full_name="Filippo Nembrini", email="f@example.com", city="Milano"),
        "headline": "Software Developer",
        "experiences": [
            Experience(
                id="acme-backend",
                company="Acme",
                role="Backend Developer",
                start="2024-10",
                end="2025-08",
                tech=["Java", "Oracle"],
                bullets=[
                    Bullet(
                        id="acme-backend-1",
                        text="API REST in Java su database Oracle.",
                        skills=["REST API"],
                    )
                ],
            )
        ],
        "skills": Skills(hard=["Java", "Kotlin", "SQL", "Spring Boot"]),
    }
    dati.update(overrides)
    return MasterProfile(**dati)


# --- criteri ------------------------------------------------------------------


def test_experience_months_does_not_double_count_overlaps() -> None:
    """Due lavori sovrapposti non raddoppiano gli anni di esperienza.

    Succede davvero: si inizia il nuovo prima di chiudere il vecchio. Sommare le
    durate una per una promuoverebbe un junior a senior sulla carta.
    """
    profilo = make_profile(
        experiences=[
            Experience(id="a", company="A", role="Dev", start="2024-01", end="2024-12"),
            Experience(id="b", company="B", role="Dev", start="2024-06", end="2025-06"),
        ]
    )
    assert experience_months(profilo, today=dt.date(2026, 1, 1)) == 18


def test_experience_months_counts_an_ongoing_job_up_to_today() -> None:
    profilo = make_profile(
        experiences=[Experience(id="a", company="A", role="Dev", start="2025-01", end=None)]
    )
    assert experience_months(profilo, today=dt.date(2025, 6, 30)) == 6


def test_experience_months_merges_contiguous_periods() -> None:
    """Gennaio-giugno e luglio-dicembre sono un anno, non due tronconi da sommare a parte."""
    profilo = make_profile(
        experiences=[
            Experience(id="a", company="A", role="Dev", start="2024-01", end="2024-06"),
            Experience(id="b", company="B", role="Dev", start="2024-07", end="2024-12"),
        ]
    )
    assert experience_months(profilo, today=dt.date(2025, 1, 1)) == 12


def test_derive_seniority_from_months() -> None:
    def con_mesi(mesi: int) -> Seniority:
        fine = dt.date(2020, 1, 1)
        inizio_ordinale = fine.year * 12 + fine.month - mesi + 1
        inizio = f"{inizio_ordinale // 12:04d}-{inizio_ordinale % 12 or 12:02d}"
        profilo = make_profile(
            experiences=[Experience(id="a", company="A", role="Dev", start=inizio, end="2020-01")]
        )
        return derive_seniority(profilo)

    assert con_mesi(6) is Seniority.JUNIOR
    assert con_mesi(29) is Seniority.JUNIOR
    assert con_mesi(30) is Seniority.MID
    assert con_mesi(70) is Seniority.SENIOR
    assert con_mesi(120) is Seniority.LEAD


def test_derive_seniority_without_experience_is_intern() -> None:
    assert derive_seniority(make_profile(experiences=[])) is Seniority.INTERN


def test_unknown_seniority_never_excludes() -> None:
    """Da entrambi i lati: il silenzio dell'annuncio non è un rifiuto."""
    criteri = MatchCriteria(seniority=Seniority.JUNIOR)
    assert criteri.accepts_seniority(Seniority.UNKNOWN)
    assert MatchCriteria(seniority=Seniority.UNKNOWN).accepts_seniority(Seniority.PRINCIPAL)


def test_seniority_tolerance_is_symmetric() -> None:
    criteri = MatchCriteria(seniority=Seniority.MID, seniority_tolerance=1)
    assert criteri.accepts_seniority(Seniority.JUNIOR)
    assert criteri.accepts_seniority(Seniority.SENIOR)
    assert not criteri.accepts_seniority(Seniority.LEAD)
    assert not criteri.accepts_seniority(Seniority.INTERN)


def test_criteria_report_which_filters_are_off() -> None:
    """Un filtro spento per mancanza di dati deve dirlo, non fingere di aver lavorato."""
    criteri = criteria_mod._build({}, make_profile(), None)
    spenti = " ".join(criteri.inactive)
    assert "lingue" in spenti
    assert "work authorization" in spenti


def test_criteria_json_ignores_malformed_values() -> None:
    """La colonna è JSONB e la scrive la dashboard: non si può dare per scontato il tipo."""
    criteri = criteria_mod._build(
        {
            "countries": "IT",  # stringa invece di lista
            "seniority_tolerance": True,  # bool: in Python è un int, ma non è questo int
            "excluded_contract_types": ["internship", "inesistente"],
            "seniority": "arcimago",
        },
        make_profile(),
        None,
    )
    assert criteri.countries == frozenset(criteria_mod.DEFAULT_COUNTRIES)
    assert criteri.seniority_tolerance == 1
    assert criteri.excluded_contract_types == frozenset({ContractType.INTERNSHIP})
    assert criteri.seniority is not Seniority.UNKNOWN  # ridedotta dal profilo


# --- filtri (Stadio 0) --------------------------------------------------------


def _reasons(jobs: list[Job], criteri: MatchCriteria) -> list[str]:
    return [r.kind for r in apply_filters(jobs, criteri, today=NOW).rejected]


def test_missing_data_never_excludes() -> None:
    """Il caso più importante: un terzo degli annunci non dichiara il paese."""
    criteri = MatchCriteria(
        countries=frozenset({"IT"}),
        languages=frozenset({"it"}),
        seniority=Seniority.MID,
        authorized_countries=frozenset({"IT"}),
    )
    muto = make_job(country=None, lang=None, seniority=Seniority.UNKNOWN)
    risultato = apply_filters([muto], criteri, today=NOW)
    assert risultato.passed == [muto]


def test_blocked_company_is_rejected_by_normalized_name() -> None:
    criteri = MatchCriteria(blocked_companies=frozenset({"acme"}))
    assert _reasons([make_job(company="Acme S.r.l.")], criteri) == ["azienda"]


def test_language_not_spoken_is_rejected() -> None:
    criteri = MatchCriteria(languages=frozenset({"it", "en"}))
    assert _reasons([make_job(lang="de")], criteri) == ["lingua"]
    assert not _reasons([make_job(lang="en")], criteri)


def test_remote_job_escapes_the_market_filter_but_not_sponsorship() -> None:
    """Il remoto è il motivo per cui si guarda fuori dai propri mercati.

    Non però fuori dai paesi in cui si può lavorare: un remote da azienda
    statunitense chiede quasi sempre di essere autorizzati negli Stati Uniti.
    """
    criteri = MatchCriteria(
        countries=frozenset({"IT", "DE"}),
        authorized_countries=frozenset({"IT", "DE"}),
        remote_ignores_country=True,
    )
    remoto_us = make_job(country="US", work_mode=WorkMode.REMOTE)
    sede_us = make_job(country="US", work_mode=WorkMode.ON_SITE)

    assert _reasons([remoto_us], criteri) == ["sponsorship"]
    assert _reasons([sede_us], criteri) == ["paese"]


def test_market_filter_alone_lets_authorized_countries_through() -> None:
    criteri = MatchCriteria(countries=frozenset({"IT", "DE"}))
    assert not _reasons([make_job(country="DE", lang="de")], criteri)


# --- filtro sulla città --------------------------------------------------------


def test_a_declared_city_different_from_home_is_rejected() -> None:
    criteri = MatchCriteria(provinces=("MI",))
    assert _reasons([make_job(city="Roma", location_raw="Roma")], criteri) == ["città"]


def test_the_home_city_itself_is_never_rejected() -> None:
    criteri = MatchCriteria(provinces=("MI",))
    assert not _reasons([make_job(city="Milano")], criteri)


def test_the_city_comparison_ignores_case_and_accents() -> None:
    criteri = MatchCriteria(provinces=("MI",))
    assert not _reasons([make_job(city="CITTÀ DI MILANO", location_raw=None)], criteri)


def test_a_remote_job_escapes_the_city_filter() -> None:
    """È il motivo per cui lo si guarda: un remote non ha una sede da confrontare."""
    criteri = MatchCriteria(provinces=("MI",))
    assert not _reasons([make_job(city="Roma", work_mode=WorkMode.REMOTE)], criteri)


def test_a_job_without_a_declared_city_is_never_rejected_by_the_city_filter() -> None:
    """Come per il paese: il silenzio della fonte non è un rifiuto."""
    criteri = MatchCriteria(provinces=("MI",))
    assert not _reasons([make_job(city=None, location_raw=None)], criteri)


def test_the_city_filter_is_off_when_home_city_is_unknown() -> None:
    """Il default di MatchCriteria() non ha province: non deve inventarsi un rifiuto."""
    assert not _reasons([make_job(city="Roma")], MatchCriteria())


def test_the_city_filter_can_be_switched_off() -> None:
    criteri = MatchCriteria(provinces=("MI",), restrict_to_home_city=False)
    assert not _reasons([make_job(city="Roma")], criteri)


def test_saved_provinces_win_over_the_cv() -> None:
    contatto = Contact(full_name="Filippo", email="f@example.com", city="Vimercate")
    salvati = {"preferred_provinces": ["mi", "MB", "LC", "XX", "MB"]}
    criteri = criteria_mod._build(salvati, make_profile(contact=contatto), None)
    assert criteri.provinces == ("MI", "MB", "LC")
    assert criteri.to_json()["preferred_provinces"] == ["MI", "MB", "LC"]


def test_an_empty_list_falls_back_to_the_province_of_the_cv_city() -> None:
    """Candidate_profile prima del CV, come per le altre soglie."""
    contatto = Contact(full_name="Filippo", email="f@example.com", city="Milano")
    risposte = CandidateAnswers(full_name="Filippo", email="f@example.com", city="Vimercate")
    criteri = criteria_mod._build(
        {"preferred_provinces": []}, make_profile(contact=contatto), risposte
    )
    assert criteri.provinces == ("MB",)
    # Dedotta, non scelta: si salva vuota, così cambiando il CV cambia anche lei.
    assert criteri.to_json()["preferred_provinces"] == []
    assert "home_city" not in criteri.to_json()


def test_the_old_home_city_is_read_as_its_province() -> None:
    """La riga salvata prima delle province ha ``home_city: "Milano"``."""
    criteri = criteria_mod._build({"home_city": "Milano"}, None, None)
    assert criteri.provinces == ("MI",)
    assert criteri.to_json()["preferred_provinces"] == ["MI"]


def test_missing_home_city_is_reported_as_an_inactive_filter() -> None:
    profilo = make_profile(contact=Contact(full_name="Filippo", email="f@example.com", city=None))
    criteri = criteria_mod._build({}, profilo, None)
    assert criteri.provinces == ()
    assert any("province" in motivo for motivo in criteri.inactive)


def test_excluded_contract_and_work_mode() -> None:
    criteri = MatchCriteria(
        excluded_contract_types=frozenset({ContractType.INTERNSHIP}),
        excluded_work_modes=frozenset({WorkMode.ON_SITE}),
    )
    assert _reasons([make_job(contract_type=ContractType.INTERNSHIP)], criteri) == ["contratto"]
    assert _reasons([make_job(work_mode=WorkMode.ON_SITE)], criteri) == ["modalità"]


def test_stale_posting_is_rejected_but_an_undated_one_is_not() -> None:
    criteri = MatchCriteria(max_age_days=30)
    vecchio = make_job(posted_at=NOW - dt.timedelta(days=60))
    senza_data = make_job(posted_at=None)
    assert _reasons([vecchio], criteri) == ["età"]
    assert not _reasons([senza_data], criteri)


def test_salary_filter_only_bites_on_a_stated_salary() -> None:
    """Il silenzio sulla RAL non è una RAL bassa: è la regola di tutta la pipeline."""
    criteri = MatchCriteria(min_salary_eur_year=40_000)
    dichiarata = make_job(
        salary_is_stated=True,
        salary_eur_year_max=30_000,
        salary_currency="EUR",
        salary_period=SalaryPeriod.YEARLY,
    )
    stimata = make_job(salary_is_stated=False, salary_eur_year_max=30_000)
    assert _reasons([dichiarata], criteri) == ["retribuzione"]
    assert not _reasons([stimata], criteri)


def test_rejection_reason_fits_the_column() -> None:
    """``match.filtered_reason`` è ``String(200)``: un motivo più lungo la farebbe fallire."""
    criteri = MatchCriteria(blocked_companies=frozenset({"a" * 300}))
    scarto = apply_filters([make_job(company="a" * 300)], criteri, today=NOW).rejected[0]
    assert len(scarto.reason) <= 200


def test_filter_result_counts_by_kind() -> None:
    criteri = MatchCriteria(languages=frozenset({"it"}), seniority=Seniority.JUNIOR)
    jobs = [
        make_job(id=1, lang="de"),
        make_job(id=2, lang="de"),
        make_job(id=3, seniority=Seniority.PRINCIPAL),
        make_job(id=4),
    ]
    risultato = apply_filters(jobs, criteri, today=NOW)
    assert risultato.counts == {"lingua": 2, "livello": 1}
    assert len(risultato.passed) == 1
    assert risultato.examined == 4


# --- BM25 ---------------------------------------------------------------------


def test_tokenizer_keeps_technology_names_intact() -> None:
    """Spezzare "c++" o "ci/cd" li rende introvabili, ed è metà del punto di BM25.

    Le parole comuni restano fra i token: BM25 se ne difende da solo con la IDF,
    e toglierle richiederebbe una lista di stopword per ogni lingua trattata.
    """
    assert tokenize("C++, CI/CD e Node.js") == ["c++", "ci/cd", "e", "node.js"]
    assert tokenize("C# e F#") == ["c#", "e", "f#"]


def test_ngrams_include_phrases() -> None:
    contatore = ngrams(["spring", "boot", "java"], max_n=2)
    assert contatore["spring boot"] == 1
    assert contatore["spring"] == 1


def test_a_phrase_term_does_not_match_its_scattered_words() -> None:
    """ "Spring Boot" non deve prendere punti da un annuncio che dice "boot" altrove."""
    indice = Bm25.build(
        [
            "Sviluppo con Spring Boot e Java",
            "Bootstrap del progetto e spring cleaning del codice",
        ]
    )
    punteggi = indice.score(["spring boot"])
    assert punteggi[0] > 0
    assert punteggi[1] == 0


def test_idf_never_goes_negative() -> None:
    """La formula classica di Robertson diventa negativa sopra il 50% dei documenti.

    In un corpus di annunci per sviluppatori "developer" ci sta dentro, e un
    contributo negativo abbasserebbe il punteggio di un annuncio *perché*
    contiene la parola giusta.
    """
    indice = Bm25.build(["developer developer", "developer", "developer di cose"])
    assert all(p > 0 for p in indice.score(["developer"]))


def test_rare_terms_score_higher_than_common_ones() -> None:
    corpus = ["java spring", "java hibernate", "java jsf", "java kotlin android"]
    indice = Bm25.build(corpus)
    comune = indice.score(["java"])
    raro = indice.score(["kotlin"])
    assert raro[3] > comune[3]


def test_weights_scale_the_contribution() -> None:
    indice = Bm25.build(["java kotlin", "kotlin"])
    pieno = indice.score(["java"], [1.0])
    dimezzato = indice.score(["java"], [0.5])
    assert pieno[0] == pytest.approx(dimezzato[0] * 2)


def test_mismatched_weights_are_an_error_not_a_silent_truncation() -> None:
    indice = Bm25.build(["java"])
    with pytest.raises(ValueError, match="lunghezze diverse"):
        indice.score(["java", "kotlin"], [1.0])


def test_empty_corpus_and_empty_query_are_harmless() -> None:
    assert Bm25.build([]).score(["java"]).size == 0
    assert list(Bm25.build(["java"]).score([])) == [0.0]


def test_missing_term_contributes_nothing() -> None:
    indice = Bm25.build(["java", "kotlin"])
    assert list(indice.score(["cobol"])) == [0.0, 0.0]


# --- Stadio 1 -----------------------------------------------------------------


def test_embedding_text_leads_with_the_title() -> None:
    """Il modello legge 512 token e poi smette: l'ordine è una scelta, non estetica."""
    testo = rank_mod.job_embedding_text(make_job())
    assert testo.startswith("Backend Developer")
    assert "Acme" in testo.split("\n")[0]


def test_embedding_text_is_capped() -> None:
    lungo = make_job(description_clean="x" * 50_000)
    assert len(rank_mod.job_embedding_text(lungo)) < 5_000


def test_bm25_text_repeats_the_title() -> None:
    testo = rank_mod.bm25_text(make_job())
    assert testo.count("Backend Developer") == rank_mod.TITLE_BOOST + 1  # titolo + job_family


def test_profile_terms_keep_the_highest_weight_per_term() -> None:
    """Una tecnologia usata al lavoro e anche in un progetto vale il peso maggiore."""
    profilo = make_profile(
        skills=Skills(hard=["Java"]),
        projects=[Project(id="p", name="P", description="Un progetto", tech=["Java", "Qt"])],
    )
    termini, pesi = rank_mod.profile_terms(profilo)
    pesato = dict(zip(termini, pesi, strict=True))
    assert pesato["java"] == rank_mod._SKILL_WEIGHT
    assert pesato["qt"] == rank_mod._SKILL_WEIGHT / 2


def test_rank_orders_by_the_hybrid_score() -> None:
    from jobboard.ai.embeddings import to_bytes

    profilo = make_profile()
    vettore = np.array([1.0, 0.0], dtype=np.float32)

    vicino = make_job(
        id=1,
        title="Java Backend Developer",
        description_clean="Java, Spring Boot, Oracle",
        embedding=to_bytes(np.array([1.0, 0.0], dtype=np.float32)),
        embedding_model="m",
    )
    lontano = make_job(
        id=2,
        title="Chef de rang",
        description_clean="Servizio in sala, vini",
        embedding=to_bytes(np.array([0.0, 1.0], dtype=np.float32)),
        embedding_model="m",
    )

    classifica = rank_mod.rank([lontano, vicino], profilo, vettore)
    assert [r.job.id for r in classifica] == [1, 2]
    assert classifica[0].hybrid > classifica[1].hybrid


def test_rank_skips_jobs_without_an_embedding_instead_of_scoring_them_zero() -> None:
    """Uno zero li manderebbe in fondo come se fossero stati valutati e bocciati."""
    from jobboard.ai.embeddings import to_bytes

    con = make_job(id=1, embedding=to_bytes(np.array([1.0, 0.0], dtype=np.float32)))
    senza = make_job(id=2, embedding=None)
    classifica = rank_mod.rank([con, senza], make_profile(), np.array([1.0, 0.0], dtype=np.float32))
    assert [r.job.id for r in classifica] == [1]


# --- riserva per le fonti a budget (Stadio 1 -> 2) ----------------------------


def _ranked(*ids: int) -> list[Ranked]:
    """Una classifica gia' ordinata: id crescente, punteggio ibrido decrescente."""
    return [Ranked(job=make_job(id=i), semantic=0.0, keyword=0.0, hybrid=float(-i)) for i in ids]


def test_select_finalists_without_reserve_behaves_like_a_plain_slice() -> None:
    assert [r.job.id for r in select_finalists(_ranked(0, 1, 2, 3, 4), 3, 0, set())] == [0, 1, 2]


def test_select_finalists_with_no_budgeted_ids_behaves_like_a_plain_slice() -> None:
    """Una riserva impostata ma senza candidati a budget non cambia nulla."""
    assert [r.job.id for r in select_finalists(_ranked(0, 1, 2, 3, 4), 3, 2, set())] == [0, 1, 2]


def test_select_finalists_reserves_a_floor_for_budgeted_sources() -> None:
    """Un annuncio a budget fuori dal merito puro entra comunque, grazie alla riserva."""
    # id 4 e' l'ultimo per punteggio ibrido, l'unico a comparire fra le fonti a budget.
    scelti = select_finalists(_ranked(0, 1, 2, 3, 4), quanti=3, reserved_n=1, budget_ids={4})
    assert [r.job.id for r in scelti] == [0, 1, 4]


def test_select_finalists_does_not_duplicate_a_budgeted_job_already_on_merit() -> None:
    """Chi vince gia' un posto per merito non consuma la riserva, e non si duplica."""
    # id 0 e 1 sono a budget e gia' dentro il merito puro (i primi tre su cinque):
    # alla riserva non resta nessun candidato a budget da aggiungere.
    scelti = select_finalists(_ranked(0, 1, 2, 3, 4), quanti=5, reserved_n=2, budget_ids={0, 1})
    assert [r.job.id for r in scelti] == [0, 1, 2]


def test_select_finalists_does_not_pad_when_fewer_budgeted_jobs_exist_than_the_floor() -> None:
    """La riserva prende quel che c'e', non inventa posti per arrivare al numero."""
    scelti = select_finalists(_ranked(0, 1, 2, 3, 4), quanti=5, reserved_n=3, budget_ids={4})
    assert [r.job.id for r in scelti] == [0, 1, 4]


def test_select_finalists_never_exceeds_the_total_cap() -> None:
    """Il costo di una run resta prevedibile: mai piu' di ``quanti`` finalisti."""
    scelti = select_finalists(
        _ranked(*range(20)), quanti=10, reserved_n=4, budget_ids=set(range(20))
    )
    assert len(scelti) == 10


# --- rubrica (Stadio 2) -------------------------------------------------------


def test_rubric_weights_sum_to_one() -> None:
    assert sum(RUBRIC_WEIGHTS.values()) == pytest.approx(1.0)


def test_every_rubric_weight_has_a_field_and_viceversa() -> None:
    """I nomi dei pesi sono anche i nomi dei campi e le chiavi di ``match.subscores``."""
    campi = set(JobAssessment.model_fields)
    assert set(RUBRIC_WEIGHTS) <= campi


def test_requirements_are_generated_before_the_scores() -> None:
    """L'ordine dei campi è parte del prompt: il modello estrae, poi giudica.

    Spostare un punteggio prima dei requisiti gli farebbe dare un voto senza aver
    ancora scritto cosa sta valutando, e non è il genere di regressione che si
    nota guardando i numeri.
    """
    ordine = list(JobAssessment.model_fields)
    ultimo_requisito = max(ordine.index(n) for n in ("must_have", "nice_to_have", "red_flags"))
    primo_punteggio = min(ordine.index(n) for n in RUBRIC_WEIGHTS)
    assert ultimo_requisito < primo_punteggio


def _assessment(**overrides: Any) -> JobAssessment:
    dati: dict[str, Any] = {n: 50 for n in RUBRIC_WEIGHTS}
    dati["rationale"] = "Motivazione."
    dati["must_have"] = ["Java"]
    dati["nice_to_have"] = ["Kotlin"]
    dati.update(overrides)
    return JobAssessment.model_validate(dati)


def test_weighted_total_is_computed_by_us_not_by_the_model() -> None:
    assert weighted_total({n: 100 for n in RUBRIC_WEIGHTS}) == 100
    assert weighted_total({n: 0 for n in RUBRIC_WEIGHTS}) == 0
    assert weighted_total({n: 50 for n in RUBRIC_WEIGHTS}) == 50


def test_weighted_total_respects_the_weights() -> None:
    punteggi = {n: 0 for n in RUBRIC_WEIGHTS}
    punteggi["must_have_coverage"] = 100
    assert weighted_total(punteggi) == 40


def test_a_criterion_missing_from_old_data_counts_as_neutral() -> None:
    """Ricalcolando un punteggio salvato da una rubrica precedente, zero riscriverebbe
    la storia al ribasso."""
    assert weighted_total({"must_have_coverage": 100}) == round(100 * 0.40 + NEUTRAL * 0.60)


def test_out_of_range_scores_are_clamped_not_rejected() -> None:
    valutazione = _assessment(must_have_coverage=105, domain_fit=-3)
    assert valutazione.must_have_coverage == 100
    assert valutazione.domain_fit == 0


def test_an_extra_field_from_the_model_does_not_break_the_run() -> None:
    valutazione = JobAssessment.model_validate(
        {**{n: 50 for n in RUBRIC_WEIGHTS}, "rationale": "ok", "confidence": 0.9}
    )
    assert valutazione.rationale == "ok"


def test_a_missing_score_is_still_an_error() -> None:
    with pytest.raises(ValidationError):
        JobAssessment.model_validate({"rationale": "ok"})


class _FakeProvider:
    """Restituisce una valutazione fissa e registra il prompt ricevuto."""

    def __init__(self, valutazione: JobAssessment) -> None:
        self.valutazione = valutazione
        self.prompts: list[str] = []

    def generate_structured(self, prompt: str, schema: Any, **kwargs: Any) -> LLMResult[Any]:
        self.prompts.append(prompt)
        return LLMResult(self.valutazione, LLMUsage("fake", 10, 5))


def test_an_ad_with_no_requirements_cannot_score_full_coverage() -> None:
    """Il bug trovato alla prima run vera, in forma di test.

    Un annuncio da contabile a Pune con quattro righe di descrizione e nessun
    requisito: il modello ha estratto ``must_have = []`` e ne ha dedotto, con
    logica vacua impeccabile, una copertura del 100%. Quel criterio pesa il 40%,
    e quaranta punti nati dal nulla lo hanno portato primo in classifica.
    """
    valutazione = _assessment(
        must_have=[], must_have_coverage=100, nice_to_have=[], nice_to_have_coverage=80
    )
    corretti = neutralize_unknowable(valutazione, make_job(salary_is_stated=True))
    assert valutazione.must_have_coverage == NEUTRAL
    assert valutazione.nice_to_have_coverage == NEUTRAL
    assert set(corretti) == {"must_have_coverage", "nice_to_have_coverage"}


def test_a_stated_requirement_leaves_its_score_alone() -> None:
    valutazione = _assessment(
        must_have=["Java"], must_have_coverage=90, nice_to_have=["Kotlin"], nice_to_have_coverage=80
    )
    neutralize_unknowable(valutazione, make_job(salary_is_stated=True))
    assert valutazione.must_have_coverage == 90
    assert valutazione.nice_to_have_coverage == 80


def test_salary_fit_is_forced_neutral_when_the_ad_states_nothing() -> None:
    """Regola deterministica: non la si delega a chi risponde in modo probabilistico."""
    provider = _FakeProvider(_assessment(salary_fit=90))
    risultato = assess(provider, make_profile(), make_job(salary_is_stated=False))  # type: ignore[arg-type]
    assert risultato.value.salary_fit == NEUTRAL


def test_salary_fit_is_left_alone_when_the_ad_states_a_salary() -> None:
    provider = _FakeProvider(_assessment(salary_fit=90))
    job = make_job(salary_is_stated=True, salary_min=45_000, salary_currency="EUR")
    risultato = assess(provider, make_profile(), job)  # type: ignore[arg-type]
    assert risultato.value.salary_fit == 90


def test_the_prompt_carries_both_sides_of_the_comparison() -> None:
    prompt = build_prompt(make_profile(), make_job())
    assert "Backend Developer" in prompt  # ruolo del candidato e titolo dell'annuncio
    assert "Spring Boot" in prompt  # competenze dichiarate
    assert "Milano" in prompt
    assert "non dichiarata" in prompt  # la RAL assente viene detta, non taciuta


def test_requirement_fields_turn_languages_into_a_mapping() -> None:
    valutazione = _assessment(
        languages_required=[{"code": "DE", "level": "B2"}, {"code": "en", "level": "C1"}]
    )
    campi = valutazione.requirement_fields()
    assert campi["languages_required"] == {"de": "B2", "en": "C1"}


def test_remote_policy_entra_nella_sua_colonna() -> None:
    """Il modello scrive quanto vuole, la colonna no: un testo piu' lungo farebbe
    fallire il salvataggio di tutti gli annunci della stessa transazione."""
    lunghezza = JobRequirements.__table__.c.remote_policy.type.length
    campi = _assessment(remote_policy="x" * 1000).requirement_fields()
    assert campi["remote_policy"] == "x" * lunghezza
    assert _assessment(remote_policy=None).requirement_fields()["remote_policy"] is None


def test_un_elenco_null_e_anni_con_la_virgola_non_buttano_la_valutazione() -> None:
    valutazione = _assessment(must_have=None, gaps=None, min_years_experience=1.5)
    assert valutazione.must_have == []
    assert valutazione.gaps == []
    assert valutazione.min_years_experience == 1


# --- errori del provider --------------------------------------------------------


def _gemini(*testi: str, usage: Any = None) -> GeminiProvider:
    """Il provider vero con un client finto: risponde i testi dati, in ordine."""
    provider = GeminiProvider(Settings(gemini_api_key=SecretStr("finta")))
    risposte = iter(testi)
    provider._client = SimpleNamespace(  # type: ignore[assignment]
        models=SimpleNamespace(
            generate_content=lambda **_: SimpleNamespace(
                text=next(risposte), parsed=None, usage_metadata=usage
            )
        )
    )
    return provider


def test_un_json_troncato_e_un_llmerror() -> None:
    with pytest.raises(LLMError) as info:
        _gemini('{"must_have": ["Ja').generate_structured("x", JobAssessment)
    # Non transitorio: a temperatura zero la stessa domanda ha la stessa risposta.
    assert not isinstance(info.value, LLMTemporaryError)


def test_la_rete_muta_scade_e_viene_ritentata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passa dall'SDK vero: senza un timeout esplicito google-genai aspetta per sempre."""
    scadenze: list[Any] = []

    def _muta(self: httpx.Client, request: httpx.Request, **_: Any) -> httpx.Response:
        scadenze.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("nessuna risposta", request=request)

    monkeypatch.setattr(httpx.Client, "send", _muta)
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _: None)
    provider = GeminiProvider(Settings(gemini_api_key=SecretStr("finta")))
    with pytest.raises(LLMTemporaryError):
        provider.generate_structured("x", JobAssessment)
    assert len(scadenze) == 5
    assert all(scadenze)


def test_no_control_characters_in_the_source() -> None:
    """Guardia contro il bug che ha già ucciso trenta regex in questo progetto.

    Uno script di manutenzione ha scritto ``\\b`` dentro una stringa Python non
    raw: è diventato un **backspace** (0x08) invece del confine di parola. I
    pattern sono rimasti sintatticamente validi e semanticamente morti, senza un
    errore né un test rosso.
    """
    from pathlib import Path

    moduli = [
        Path(criteria_mod.__file__),
        Path(rank_mod.__file__),
        Path(rubric.__file__),
        Path(Bm25.__module__.replace(".", "/") + ".py"),
    ]
    for modulo in moduli:
        if not modulo.exists():  # il percorso ricostruito dal nome del modulo
            continue
        testo = modulo.read_text(encoding="utf-8")
        sospetti = {c for c in testo if ord(c) < 32 and c not in "\n\t"}
        assert not sospetti, f"{modulo.name} contiene caratteri di controllo: {sospetti!r}"


# --- persistenza --------------------------------------------------------------


class _FakeSession:
    """Solo quello che ``_row`` usa: raccogliere gli oggetti aggiunti."""

    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)


def test_a_new_match_row_is_usable_before_the_flush() -> None:
    """I ``default=`` delle colonne li applica Postgres alla INSERT, non il costruttore.

    Senza valorizzarli a mano, ``reached_stage`` vale ``None`` fino al flush e
    ``max(None, 1)`` solleva un ``TypeError`` **dopo** che la run ha gia' speso
    quaranta chiamate LLM. E' successo davvero, alla prima esecuzione con --commit.
    """
    sessione = _FakeSession()
    riga = _row(sessione, {}, 7)  # type: ignore[arg-type]
    assert riga.reached_stage == 0
    assert riga.gaps == []

    _write_stage1(
        sessione,  # type: ignore[arg-type]
        {},
        Ranked(job=make_job(), semantic=0.9, keyword=1.0, hybrid=0.8),
    )
    nuova = sessione.added[-1]
    assert nuova.reached_stage == 1
    assert nuova.hybrid_score == 0.8


def _scored(job_id: int, score: int = 80) -> Scored:
    return Scored(ranked=_ranked(job_id)[0], assessment=_assessment(), score=score, model="test")


def test_new_scored_ids_esclude_chi_aveva_gia_un_punteggio() -> None:
    """Il digest della Fase 8.3 segnala un annuncio una volta sola.

    Senza questa distinzione un ``--rescore``, che ripassa dalla rubrica anche
    gli annunci gia' visti, manderebbe una seconda notifica identica alla prima.
    """
    scored = [_scored(1), _scored(2)]
    assert _new_scored_ids(scored, already_scored_ids={1}) == {2}
    assert _new_scored_ids(scored, already_scored_ids=set()) == {1, 2}
    assert _new_scored_ids(scored, already_scored_ids={1, 2}) == set()


class _FakeDb(_FakeSession):
    """Tiene le righe fra una run e l'altra, con id diversi da quelli degli annunci."""

    def __init__(self) -> None:
        super().__init__()
        self.salvati: set[int] = set()
        #: ``(calls, input_tokens, output_tokens)`` delle righe di consumo all'ultimo commit.
        self.consumo: list[tuple[int, int, int]] = []

    def execute(self, stmt: Any) -> Any:
        entita = stmt.column_descriptions[0]["entity"]
        righe = [r for r in self.added if isinstance(r, entita)]
        return SimpleNamespace(
            scalars=lambda: iter(righe),
            # Solo `_write_requirements` la usa: qui i requisiti sono sempre nuovi.
            scalar_one_or_none=lambda: None,
        )

    def flush(self) -> None:
        for n, riga in enumerate(self._match(), start=1001):
            riga.id = n

    def commit(self) -> None:
        self.flush()
        self.salvati = {r.job_id for r in self._match() if r.score is not None}
        self.consumo = self._consumo()

    def _consumo(self) -> list[tuple[int, int, int]]:
        righe = [r for r in self.added if isinstance(r, LLMUsageLog)]
        return [(r.calls, r.input_tokens, r.output_tokens) for r in righe]

    def _match(self) -> list[Match]:
        return [r for r in self.added if isinstance(r, Match)]


def _persisti(db: _FakeDb, **campi: Any) -> MatchReport:
    report = MatchReport(criteria=MatchCriteria(), dry_run=False, **campi)
    persist(db, report)  # type: ignore[arg-type]
    return report


def test_chi_ieri_si_era_fermato_prima_della_rubrica_oggi_e_nuovo() -> None:
    """La riga ``match`` nasce gia' allo Stadio 0 o 1: averla non vuol dire essere
    stati valutati, e un 88 preso il secondo giorno va segnalato come gli altri."""
    db = _FakeDb()
    scarto = Rejection(make_job(id=2), "eta", "troppo vecchio")
    ieri = _persisti(db, ranked=_ranked(1), filtered=FilterResult(rejected=[scarto]))
    assert ieri.new_job_ids == set()

    valutati = [_scored(1, 88), _scored(2, 70)]
    oggi = _persisti(db, ranked=_ranked(1, 2), scored=valutati)
    assert oggi.new_job_ids == {1, 2}
    assert oggi.match_ids == {r.job_id: r.id for r in db._match()}
    assert set(oggi.match_ids.values()) == {1001, 1002}

    rivalutati = _persisti(db, ranked=_ranked(1, 2), scored=valutati)
    assert rivalutati.new_job_ids == set()


# --- stadio 2: un annuncio non costa gli altri ------------------------------------


def _stadio2(
    monkeypatch: pytest.MonkeyPatch, quanti: int, provider: LLMProvider, db: _FakeDb | None
) -> MatchReport:
    monkeypatch.setattr(match_mod, "MIN_SECONDS_BETWEEN_CALLS", 0.0)
    report = MatchReport(criteria=MatchCriteria(), dry_run=db is None)
    report.ranked = _ranked(*range(1, quanti + 1))
    _run_stage2(
        db or _FakeDb(),  # type: ignore[arg-type]
        report,
        report.ranked,
        make_profile(),
        Settings(),
        provider,
        None,
    )
    return report


def test_una_risposta_troncata_non_costa_gli_altri_annunci(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buona = _assessment().model_dump_json()
    strana = json.dumps({**json.loads(buona), "must_have": None, "min_years_experience": 1.5})
    provider = _gemini(buona, strana, buona[:40], buona)
    report = _stadio2(monkeypatch, 4, provider, None)
    assert [s.job.id for s in report.scored] == [1, 2, 4]
    assert [job_id for job_id, _ in report.errors] == [3]


def test_i_punteggi_si_salvano_ogni_dieci_annunci(monkeypatch: pytest.MonkeyPatch) -> None:
    """Un guasto al dodicesimo non butta le dieci chiamate gia' pagate."""
    db = _FakeDb()
    buona = _assessment().model_dump_json()

    with pytest.raises(StopIteration):  # il client finto ha solo undici risposte
        _stadio2(monkeypatch, 12, _gemini(*[buona] * 11), db)
    assert db.salvati == set(range(1, 11))


def test_i_salvataggi_intermedi_non_tolgono_annunci_al_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Al salvataggio finale i primi dieci hanno gia' un punteggio: restano nuovi."""
    db = _FakeDb()
    buona = _assessment().model_dump_json()
    report = _stadio2(monkeypatch, 12, _gemini(*[buona] * 12), db)
    assert persist(db, report) == 12  # type: ignore[arg-type]
    assert report.new_job_ids == set(range(1, 13))
    assert report.match_ids.keys() == report.new_job_ids
    assert len(db._match()) == 12


# --- il tetto dello stadio 2 --------------------------------------------------


def test_la_riserva_non_supera_il_tetto() -> None:
    """``jb match --top 5`` con la riserva a 10 faceva 10 chiamate."""
    finalisti = select_finalists(_ranked(*range(12)), 5, 10, set(range(12)))
    assert len(finalisti) == 5


@pytest.mark.parametrize(("annunci", "fuori"), [(130, 30), (40, 0)])
def test_il_report_dice_quanti_annunci_il_tetto_ha_lasciato_fuori(
    monkeypatch: pytest.MonkeyPatch, annunci: int, fuori: int
) -> None:
    """«Rivaluta tutto» si fermava a 100 e l'esito sembrava completo."""
    classifica = _ranked(*range(annunci))
    jobs = [r.job for r in classifica]
    for job in jobs:
        job.posted_at = None  # la data dei dati finti li farebbe scartare per età
    monkeypatch.setattr(match_mod, "_load_reviewed_profile", lambda *_: (make_profile(), None))
    monkeypatch.setattr(match_mod, "load_criteria", lambda *_, **__: MatchCriteria())
    monkeypatch.setattr(match_mod.filters, "candidates", lambda *_, **__: jobs)
    monkeypatch.setattr(match_mod, "ensure_embeddings", lambda *_: 0)
    monkeypatch.setattr(match_mod, "rank", lambda *_: classifica)
    monkeypatch.setattr(match_mod, "_budgeted_source_job_ids", lambda *_: set())

    report = match_mod.run_matching(
        None,  # type: ignore[arg-type]
        rescore=True,
        use_llm=False,
        settings=Settings(),
        embedder=object(),  # type: ignore[arg-type]
    )
    assert len(report.ranked) == annunci
    assert report.over_cap == fuori


# --- il consumo dello stadio 2 --------------------------------------------------


def _finge_imbuto(monkeypatch: pytest.MonkeyPatch, quanti: int) -> list[Ranked]:
    """``run_matching`` senza database: ``quanti`` annunci che arrivano allo Stadio 2."""
    classifica = _ranked(*range(1, quanti + 1))
    jobs = [r.job for r in classifica]
    for job in jobs:
        job.posted_at = None  # la data dei dati finti li farebbe scartare per età
    monkeypatch.setattr(match_mod, "MIN_SECONDS_BETWEEN_CALLS", 0.0)
    monkeypatch.setattr(match_mod, "_load_reviewed_profile", lambda *_: (make_profile(), None))
    monkeypatch.setattr(match_mod, "load_criteria", lambda *_, **__: MatchCriteria())
    monkeypatch.setattr(match_mod.filters, "candidates", lambda *_, **__: jobs)
    monkeypatch.setattr(match_mod, "ensure_embeddings", lambda *_: 0)
    monkeypatch.setattr(match_mod, "rank", lambda *_: classifica)
    monkeypatch.setattr(match_mod, "_budgeted_source_job_ids", lambda *_: set())
    return classifica


class _Contatore(LLMProvider):
    """Risponde sempre la stessa valutazione, a 100 token dentro e 10 fuori."""

    def __init__(self, fino_a: int = 1000) -> None:
        super().__init__(Settings())
        self.restano = fino_a

    def generate_structured(self, prompt: str, schema: Any, **_: Any) -> Any:
        if not self.restano:
            raise ConnectionError("database sparito")  # non un LLMError: la run cade
        self.restano -= 1
        return LLMResult(_assessment(), LLMUsage("finto", 100, 10))

    def generate_text(self, prompt: str, **_: Any) -> Any:
        raise NotImplementedError

    def generate_json(self, prompt: str, schema: Any, **_: Any) -> Any:
        raise NotImplementedError


def _run(db: _FakeDb, provider: LLMProvider, *, dry_run: bool = False) -> MatchReport:
    return match_mod.run_matching(
        db,  # type: ignore[arg-type]
        dry_run=dry_run,
        settings=Settings(),
        provider=provider,
        embedder=object(),  # type: ignore[arg-type]
        batch_id="batch-1",
    )


def test_una_run_registra_il_consumo_in_una_riga_sola(monkeypatch: pytest.MonkeyPatch) -> None:
    """``jb match --commit`` non lo registrava: stava nel gestore della dashboard. La
    riga e' una anche con i salvataggi intermedi, e non conta due volte niente."""
    _finge_imbuto(monkeypatch, 25)
    db = _FakeDb()
    _run(db, _Contatore())
    db.commit()
    assert db.consumo == [(25, 2500, 250)]
    riga = next(r for r in db.added if isinstance(r, LLMUsageLog))
    assert riga.purpose is LlmUsagePurpose.MATCH_SCORING
    assert riga.model == Settings().model_scoring
    assert riga.batch_id == "batch-1"


def test_una_run_caduta_a_meta_tiene_il_consumo_dei_punteggi_salvati(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _finge_imbuto(monkeypatch, 30)
    db = _FakeDb()
    with pytest.raises(ConnectionError):
        _run(db, _Contatore(fino_a=23))
    assert len(db.salvati) == 20
    assert db.consumo == [(20, 2000, 200)]


def test_in_dry_run_si_scrive_solo_il_consumo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Le chiamate di una prova a vuoto sono partite: si contano, e nient'altro."""
    _finge_imbuto(monkeypatch, 12)
    db = _FakeDb()
    report = _run(db, _Contatore(), dry_run=True)
    assert report.persisted == 0
    assert db.added == [report.usage_log]
    assert db._consumo() == [(12, 1200, 120)]


def test_in_dry_run_una_run_caduta_a_meta_tiene_il_consumo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _finge_imbuto(monkeypatch, 30)
    db = _FakeDb()
    with pytest.raises(ConnectionError):
        _run(db, _Contatore(fino_a=23), dry_run=True)
    assert db.consumo == [(20, 2000, 200)]
    assert db.salvati == set()


# --- lo stadio 2 con il modello giu' ------------------------------------------


class _AScatti(_Contatore):
    """Segue un copione, una lettera a chiamata; finito il copione risponde sempre.

    ``v`` valutazione, ``t`` errore temporaneo (503, quota, rete), ``x`` risposta
    inutilizzabile.
    """

    def __init__(self, copione: str) -> None:
        super().__init__()
        self.copione = copione
        self.chiamate = 0

    def generate_structured(self, prompt: str, schema: Any, **_: Any) -> Any:
        esito = self.copione[self.chiamate : self.chiamate + 1]
        self.chiamate += 1
        if esito == "t":
            raise LLMTemporaryError("503 high demand")
        if esito == "x":
            raise LLMError("risposta non valida")
        return super().generate_structured(prompt, schema)


def test_con_il_modello_giu_lo_stadio_2_si_ferma(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ogni errore temporaneo e' gia' cinque tentativi, dieci minuti a connessione muta:
    insistere su tutti portava al limite di tempo, che chiude il processo e rifa' la
    raccolta. I punteggi gia' ottenuti restano, gli altri annunci tornano domani."""
    _finge_imbuto(monkeypatch, 20)
    db = _FakeDb()
    provider = _AScatti("vv" + "t" * 18)
    report = _run(db, provider)
    db.commit()

    assert provider.chiamate == 5
    assert db.salvati == {1, 2}
    assert report.new_job_ids == {1, 2}
    # Sotto lo Stadio 2 ``filters.candidates`` li ripropone al giro dopo.
    assert {r.job_id for r in db._match() if r.reached_stage == 1} == set(range(3, 21))
    # E' il numero che finisce in ``task.result``: conta anche i mai tentati.
    assert [job_id for job_id, _ in report.errors] == list(range(3, 21))
    assert "503" in report.errors[0][1]
    assert "non tentato" in report.errors[-1][1]


@pytest.mark.parametrize("copione", ["ttvttvtt", "ttxttxtt", "x" * 8])
def test_errori_sparsi_o_non_temporanei_non_fermano_lo_stadio_2(
    monkeypatch: pytest.MonkeyPatch, copione: str
) -> None:
    """Una risposta, anche inutilizzabile, vuol dire che il modello c'e'."""
    provider = _AScatti(copione)
    report = _stadio2(monkeypatch, 10, provider, None)
    assert provider.chiamate == 10
    assert len(report.errors) == len(copione) - copione.count("v")


# --- il consumo degli annunci andati in errore ------------------------------------


_TOKEN = SimpleNamespace(prompt_token_count=100, candidates_token_count=10)


@pytest.mark.parametrize(
    ("metodo", "testo"),
    [
        ("generate_text", ""),
        ("generate_structured", ""),
        ("generate_structured", "{"),
        ("generate_json", ""),
        ("generate_json", "{"),
        ("generate_json", "[]"),
    ],
)
def test_una_risposta_inutilizzabile_porta_con_se_il_consumo(metodo: str, testo: str) -> None:
    """Il modello ha risposto, quindi i token sono spesi anche se la risposta si butta."""
    provider = _gemini(testo, usage=_TOKEN)
    schema = () if metodo == "generate_text" else (JobAssessment,)
    with pytest.raises(LLMError) as errore:
        getattr(provider, metodo)("prompt", *schema, model="m")
    assert errore.value.usage == LLMUsage("m", 100, 10)


def test_gli_annunci_in_errore_contano_nel_consumo(monkeypatch: pytest.MonkeyPatch) -> None:
    buona = _assessment().model_dump_json()
    provider = _gemini(buona, buona[:40], buona, usage=_TOKEN)
    report = _stadio2(monkeypatch, 3, provider, None)
    assert [job_id for job_id, _ in report.errors] == [2]
    assert (report.llm_calls, report.input_tokens, report.output_tokens) == (3, 300, 30)


@pytest.mark.parametrize("dry_run", [False, True])
def test_una_run_di_soli_errori_lascia_la_riga_di_consumo(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    _finge_imbuto(monkeypatch, 2)
    db = _FakeDb()
    report = _run(db, _gemini("{", "{", usage=_TOKEN), dry_run=dry_run)
    assert report.scored == []
    assert db._consumo() == [(2, 200, 20)]
