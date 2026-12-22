"""I gestori dei task accodati dalla dashboard.

Uno per tipo, registrati con ``@handler``. Importare questo modulo li iscrive:
lo fa :func:`jobboard.queue.serve` all'avvio, non l'import di ``queue``, cosi'
importare la coda per leggere un battito non tira dentro fastembed e il client
LLM.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .apply.router import decide_tier
from .db import session_scope
from .models import Application, ApplicationEvent, Board, Job, Match, WorkerHeartbeat
from .models.base import utcnow
from .models.enums import (
    ApplicationEventType,
    ApplicationStatus,
    ApplicationTier,
    AtsType,
    BoardStatus,
    LlmUsagePurpose,
    RunStatus,
    TaskType,
)
from .queue import Contesto, TaskError, handler
from .store import load_applicant_info, load_candidate, load_profile, record_llm_usage, save_profile
from .store.llm_usage import record_cv_usage
from .store.objects import download, upload

if TYPE_CHECKING:
    from .ai.client import LLMUsage
    from .config import Settings
    from .cv.generate import GeneratedCV
    from .pipeline.ingest import IngestReport
    from .pipeline.match import MatchReport
    from .sources import HttpClient
    from .tracking.imap_reader import EmailHeader, SentApplication

log = logging.getLogger(__name__)


@handler(TaskType.REPARSE_PROFILE)
def reparse_profile(ctx: Contesto) -> dict[str, Any]:
    """Rilegge un CV caricato dalla dashboard e ne rifa' il profilo.

    E' la meta' locale del bottone "Sostituisci": la dashboard mette il file su
    Supabase e accoda: estrarre il testo da un PDF, farlo strutturare a un LLM e
    calcolare l'embedding sono le tre cose che su una funzione serverless non ci
    stanno, ne' come dipendenze ne' come tempo.

    **Il profilo esce ``reviewed=False``.** Un'estrazione automatica non e' una
    revisione, e il matching si rifiuta di girare su un profilo non rivisto: e'
    il guardrail della Fase 1.3, e vale anche quando a innescare l'estrazione e'
    stato un click invece di un comando. La revisione ora pero' si fa dalla
    pagina CV invece che su un file JSON.
    """
    percorso = str(ctx.payload.get("storage_path") or "")
    nome = str(ctx.payload.get("file_name") or "").strip() or "cv"
    if not percorso:
        raise TaskError("payload senza storage_path", definitivo=True)

    # Import ritardati: fastembed carica un modello ONNX da 120 MB e il client
    # LLM legge la configurazione. Nessuna delle due cose serve a un worker che
    # sta solo scrivendo il battito.
    from .ai.client import LLMError
    from .ai.embeddings import get_embedder
    from .cv import extract, structure

    suffisso = Path(nome).suffix.lower() or ".pdf"

    with tempfile.TemporaryDirectory(prefix="jobboard-cv-") as cartella:
        locale = Path(cartella) / f"cv{suffisso}"

        ctx.avanza(10, "scarico il file")
        download(percorso, locale)

        ctx.avanza(25, "estraggo il testo")
        documento = extract(locale)
        if documento.char_count < 200:
            # Un PDF fatto di immagini scansionate estrae quattro caratteri di
            # metadati. Fermarsi qui e dirlo e' molto meglio che far strutturare
            # il nulla a un LLM e salvare un profilo vuoto sopra quello buono.
            raise TaskError(
                f"dal file sono usciti solo {documento.char_count} caratteri: "
                "e' una scansione senza testo selezionabile? Serve un PDF con testo vero.",
                # Lo stesso file dara' lo stesso risultato al secondo e al terzo
                # tentativo: quello che manca e' un altro file, non un'altra presa.
                definitivo=True,
            )

        ctx.avanza(45, f"{documento.char_count} caratteri estratti, struttura in corso")
        try:
            profilo, avvisi, usage = structure(documento)
        except LLMError as exc:
            if exc.usage:  # il modello ha risposto: la chiamata si paga lo stesso
                with session_scope() as session:
                    record_llm_usage(
                        session,
                        purpose=LlmUsagePurpose.CV_STRUCTURE,
                        model=exc.usage.model,
                        calls=1,
                        input_tokens=exc.usage.input_tokens,
                        output_tokens=exc.usage.output_tokens,
                    )
            raise

        ctx.avanza(80, "calcolo il vettore del profilo")
        embedder = get_embedder()
        embedding = embedder.embed_profile(profilo.to_embedding_text())

        ctx.avanza(95, "salvo")
        with session_scope() as session:
            precedente = load_profile(session)
            save_profile(
                session,
                profile=profilo,
                embedding=embedding,
                embedding_model=embedder.model_name,
                reviewed=False,
                raw_text=documento.text,
                # Il nome vero del file caricato, non quello del temporaneo.
                source_file_name=nome[:255],
                source_storage_path=percorso[:512],
            )
            record_llm_usage(
                session,
                purpose=LlmUsagePurpose.CV_STRUCTURE,
                model=usage.model,
                calls=1,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
            )

    log.info("profilo rigenerato da %s (%d avvisi)", nome, len(avvisi))
    return {
        "file_name": nome,
        "characters": documento.char_count,
        "experiences": len(profilo.experiences),
        "bullets": sum(len(e.bullets) for e in profilo.experiences),
        "warnings": avvisi,
        "replaced": precedente is not None,
        # Detto qui perche' finisce in `task.result` e la dashboard lo mostra:
        # il matching resta fermo finche' il profilo non e' confermato.
        "next": "Rivedi il profilo nella pagina CV: il matching riparte quando e' confermato.",
    }


@handler(TaskType.RUN_PIPELINE)
def run_pipeline(ctx: Contesto) -> dict[str, Any]:
    """La run completa — raccolta e poi matching — chiesta dal bottone della dashboard.

    E' lo stesso lavoro di ``jb ingest --commit`` seguito da ``jb match --commit``,
    e resta scritto in due passaggi separati per la stessa ragione per cui i
    comandi sono due: **la raccolta e' utile anche se il matching non parte**. Se
    il profilo non e' confermato gli annunci nuovi restano comunque in banca
    dati, pronti per essere valutati appena lo sara'.

    Le due meta' girano in **due transazioni distinte**. Tenerne una sola aperta
    dall'inizio della raccolta alla fine dello Stadio 2 vorrebbe dire un lock su
    Supabase per i cinque minuti buoni della rubrica LLM, e il battito che non
    riesce a scriversi: l'indicatore in testata direbbe "offline" proprio mentre
    il worker sta lavorando.

    ``payload["rescore"]`` e' quello che distingue "Aggiorna adesso" da
    "Rivaluta tutto" in dashboard: senza, ``run_matching`` valuta solo gli
    annunci che non erano ancora arrivati allo Stadio 2 (vedi
    ``filters.candidates``), quindi un annuncio gia' valutato prima di un
    cambio di filtri o profilo resta con il punteggio vecchio. Con
    ``rescore=True`` li ripassa tutti dalla rubrica — e' la stessa spesa di
    ``jb match --rescore`` da terminale, chiesta col click invece che dal PC
    del worker. Il digest non duplica le notifiche in nessuno dei due casi:
    distingue gia' da solo un annuncio davvero nuovo da uno rivalutato (vedi
    ``notify.digest``).
    """
    # Import ritardati come sopra: fastembed e il client LLM non devono pesare
    # su un worker che sta solo scrivendo il battito.
    from .config import get_settings
    from .notify.digest import send_digest
    from .notify.settings import load_notification_settings
    from .pipeline.ingest import ingest
    from .pipeline.match import MatchingError, run_matching
    from .pipeline.progress import fascia

    settings = get_settings()
    rescore = bool(ctx.payload.get("rescore", False))

    ctx.avanza(2, "raccolgo dalle fonti attive")
    with session_scope() as session:
        raccolta = ingest(session, dry_run=False, progress=fascia(ctx.avanza, 2, 55))

    if raccolta.status is RunStatus.FAILED:
        # Tutte le fonti giu' insieme e' quasi sempre la rete di casa, non nove
        # API rotte contemporaneamente: questo e' il caso in cui il ritentativo
        # automatico della coda serve davvero, quindi non e' definitivo.
        _segna_run(RunStatus.FAILED)
        raise TaskError(f"nessuna fonte ha risposto: {_primo_errore(raccolta)}")

    log.info(
        "raccolta: %d annunci, %d nuovi, %d aggiornati, %d chiamate",
        raccolta.fetched,
        raccolta.persisted_new,
        raccolta.persisted_updated,
        raccolta.api_calls,
    )

    messaggio_stadio2 = (
        "rivaluto gli annunci attivi, fino al tetto"
        if rescore
        else f"{raccolta.persisted_new} annunci nuovi, valuto la compatibilita'"
    )
    ctx.avanza(57, messaggio_stadio2)
    try:
        with session_scope() as session:
            valutazione = run_matching(
                session,
                rescore=rescore,
                dry_run=False,
                progress=fascia(ctx.avanza, 57, 100),
                batch_id=raccolta.batch_id,
            )
            notifiche = load_notification_settings(
                session,
                default_threshold=settings.match_threshold,
                default_hour=settings.daily_run_hour,
            )
    except MatchingError as exc:
        # Manca il profilo o non e' stato confermato. Il messaggio e' gia'
        # scritto per essere letto da chi guarda la dashboard, e ripetere il
        # tentativo lo troverebbe identico: la raccolta pero' e' salva, ed e'
        # quello che dice la seconda meta' del messaggio.
        _segna_run(RunStatus.PARTIAL)
        raise TaskError(
            f"{exc}. La raccolta e' comunque riuscita: "
            f"{raccolta.persisted_new} annunci nuovi sono gia' in banca dati.",
            definitivo=True,
        ) from exc

    _segna_run(raccolta.status)

    # Il digest e' un effetto collaterale, non il lavoro: una mail non partita
    # non deve far fallire un task che ha gia' salvato raccolta e punteggi. Vale
    # lo stesso principio di `valutazione.errors` per lo Stadio 2 — si registra
    # e si va avanti. Qualunque eccezione, non solo quelle previste: la coda
    # ritenta il task intero, e ogni presa rifa' la raccolta e le sue chiamate
    # JSearch per un guasto che con la raccolta non c'entra.
    inviate = 0
    errore_digest: str | None = None
    try:
        digest = send_digest(notifiche, valutazione, settings)
        inviate = digest.count if digest else 0
    except Exception as exc:
        errore_digest = _errore_leggibile(exc)
        log.warning("digest non inviato: %s", exc, exc_info=True)

    # Stesso principio del digest: il controllo email e' un effetto
    # collaterale della run giornaliera, non il lavoro. Un IMAP giu' o una
    # chiave LLM scaduta non devono far fallire un task che ha gia' salvato
    # raccolta, punteggi e (se e' andata bene) il digest.
    controllo_email: dict[str, Any] | None = None
    errore_email: str | None = None
    try:
        controllo_email = run_email_check(settings)
    except Exception as exc:
        errore_email = _errore_leggibile(exc)
        log.warning("controllo email non riuscito: %s", exc, exc_info=True)

    return _riepilogo(
        raccolta,
        valutazione,
        settings.match_threshold,
        inviate,
        errore_digest,
        controllo_email,
        errore_email,
    )


def _riepilogo(
    raccolta: IngestReport,
    valutazione: MatchReport,
    soglia: int,
    notifica_annunci: int,
    notifica_errore: str | None,
    controllo_email: dict[str, Any] | None,
    errore_email: str | None,
) -> dict[str, Any]:
    """Quello che finisce in ``task.result`` e che la dashboard mostra a fine run.

    Numeri, non frasi: la frase la compone la UI, che sa quanto spazio ha. Le
    fonti fallite si nominano tutte — una raccolta "parziale" senza dire *quale*
    fonte e' caduta manda a cercare la differenza confrontando due elenchi.
    """
    cadute = [o.slug for o in raccolta.outcomes if o.status is RunStatus.FAILED]
    return {
        "fonti": len(raccolta.outcomes),
        "fonti_fallite": cadute,
        "annunci_raccolti": raccolta.fetched,
        "annunci_nuovi": raccolta.persisted_new,
        "annunci_aggiornati": raccolta.persisted_updated,
        "chiamate_api": raccolta.api_calls,
        "esaminati": valutazione.examined,
        "valutati": len(valutazione.scored),
        "sopra_soglia": len(valutazione.above(soglia)),
        "soglia": soglia,
        "chiamate_llm": valutazione.llm_calls,
        "token": valutazione.input_tokens + valutazione.output_tokens,
        "non_valutati": len(valutazione.errors),
        "oltre_il_tetto": valutazione.over_cap,
        # Puo' essere 0 anche a notifiche accese: nessun annuncio nuovo sopra
        # soglia non e' un errore, e' il caso comune di una run tranquilla.
        "notifica_annunci": notifica_annunci,
        "notifica_errore": notifica_errore,
        # None quando il tracciamento e' disattivato nelle Impostazioni: non e'
        # lo stesso di "controllato, zero mail nuove" (un dizionario con gli
        # zeri dentro), e la dashboard deve poter distinguere i due casi.
        "controllo_email": controllo_email,
        "controllo_email_errore": errore_email,
    }


def _errore_leggibile(exc: Exception) -> str:
    """Come in ``queue.run_once``: il tipo si dice solo quando il messaggio non basta.

    ``TaskError``, ``MailError`` e ``ImapError`` sono scritti per essere letti in
    dashboard; di un ``LookupError`` il nome e' meta' della diagnosi.
    """
    from .notify.mailer import MailError
    from .tracking.imap_reader import ImapError

    if isinstance(exc, (TaskError, MailError, ImapError)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def _primo_errore(raccolta: IngestReport) -> str:
    for esito in raccolta.outcomes:
        if esito.error:
            return esito.error
    return "nessuna fonte attiva"


def _segna_run(esito: RunStatus) -> None:
    """Scrive esito e ora dell'ultima run sul battito.

    Sta sulla riga del battito e non su ``run`` perche' risponde a una domanda
    diversa: ``run`` e' il registro per fonte, questa e' l'unica riga che la
    testata legge gia' per l'indicatore online. Una query in meno per la
    dashboard, che le fa a ogni caricamento.
    """
    with session_scope() as session:
        riga = session.get(WorkerHeartbeat, 1)
        if riga is None:
            riga = WorkerHeartbeat(id=1, last_seen_at=utcnow())
            session.add(riga)
        riga.last_run_at = utcnow()
        riga.last_run_status = esito


#: Gli stati in cui il CV si puo' ancora riscrivere. Un elenco degli ammessi e non
#: degli esclusi: uno stato nuovo, finche' nessuno ci pensa, protegge il PDF.
_CV_RIGENERABILE = frozenset(
    {
        ApplicationStatus.DRAFT,
        ApplicationStatus.CV_READY,
        ApplicationStatus.APPROVED,
        ApplicationStatus.NEEDS_HUMAN,
    }
)


def cv_bloccato(session: Session, match_id: int) -> str | None:
    """Perche' il CV di questo match non si puo' rigenerare, o ``None``.

    Dall'invio in poi il PDF nel bucket e' la copia di quello che l'azienda ha
    ricevuto, e il percorso e' sempre lo stesso: rigenerarlo la cancellerebbe.
    """
    candidatura = session.query(Application).filter(Application.match_id == match_id).one_or_none()
    if candidatura is None or candidatura.status in _CV_RIGENERABILE:
        return None
    return (
        f"la candidatura e' in stato '{candidatura.status.value}': il CV non si rigenera piu', "
        "perche' sostituirebbe la copia di quello inviato all'azienda"
    )


def registra_consumo_cv(match_id: int, model: str, usi: list[LLMUsage]) -> None:
    """``record_cv_usage`` in una transazione sua, che non solleva.

    Si chiama da un ``finally``: con il database che non risponde, il suo errore
    sostituirebbe il ``TaskError`` definitivo e il task rifarebbe tutte le chiamate.
    """
    try:
        with session_scope() as session:
            record_cv_usage(session, match_id=match_id, model=model, usi=usi)
    except Exception:
        # I numeri restano almeno nel log.
        log.warning(
            "consumo del CV per il match %d non registrato: %d chiamate, %d token in, %d out",
            match_id,
            len(usi),
            sum(u.input_tokens for u in usi),
            sum(u.output_tokens for u in usi),
            exc_info=True,
        )


@handler(TaskType.GENERATE_CV)
def generate_cv(ctx: Contesto) -> dict[str, Any]:
    """Scrive il CV su misura per un annuncio e lo mette nel bucket (Fase 6).

    E' la meta' locale del bottone "Candidati": una chiamata LLM da decine di
    secondi, un browser che impagina e un PDF da caricare, cioe' tre cose che su
    una funzione serverless non stanno.

    **Il documento non parte se il validatore lo boccia.** Un CV con
    un'affermazione che il profilo non sostiene non e' un CV imperfetto: e' un
    CV che non si puo' spedire, e produrlo lo stesso vorrebbe dire rimettere a
    Filippo il lavoro di rileggerlo riga per riga contro l'originale.

    **Tre transazioni separate**, per la stessa ragione di ``run_pipeline``: fra
    la lettura e la scrittura ci sono minuti di chiamate LLM e di rendering, e
    tenere aperta una transazione per tutto quel tempo bloccherebbe le righe su
    Supabase e impedirebbe al battito di scriversi.
    """
    match_id = ctx.payload.get("match_id")
    if not isinstance(match_id, int):
        raise TaskError("payload senza match_id", definitivo=True)

    # Import ritardati: Jinja2, Playwright e il client LLM non devono pesare su
    # un worker che sta solo scrivendo il battito.
    from .ai.client import get_provider
    from .config import get_settings
    from .cv.generate import GenerationError, generate, storage_path_for

    settings = get_settings()

    ctx.avanza(5, "leggo annuncio e profilo")
    with session_scope() as session:
        # Prima di spendere una sola chiamata LLM.
        bloccato = cv_bloccato(session, match_id)
        if bloccato:
            raise TaskError(bloccato, definitivo=True)

        match = session.get(Match, match_id)
        if match is None:
            raise TaskError(f"il match {match_id} non esiste", definitivo=True)
        job = session.get(Job, match.job_id)
        if job is None:  # pragma: no cover - la FK lo impedisce
            raise TaskError(f"il match {match_id} punta a un annuncio sparito", definitivo=True)

        salvato = load_profile(session)
        if salvato is None:
            raise TaskError("nessun profilo sul database: carica prima un CV", definitivo=True)
        if not salvato.reviewed:
            # Stesso guardrail del matching: un profilo non confermato genera un
            # CV che afferma cose mai rilette da nessuno.
            raise TaskError(
                "il profilo non e' stato confermato: aprilo nella pagina CV e premi Conferma",
                definitivo=True,
            )
        profilo = salvato.profile
        gaps = list(match.gaps or [])
        tecnologie = list(job.requirements.tech_stack) if job.requirements else []
        # Facoltativo: nessuna voce salvata e' un pool vuoto, non un errore. Il
        # prompt lo tratta allo stesso modo (blocco assente se non ci sono voci).
        pool_salvato = load_applicant_info(session)
        pool = pool_salvato.bank if pool_salvato else None

    # Gli oggetti restano leggibili fuori dalla sessione: la factory e'
    # configurata con expire_on_commit=False proprio per questo.
    percorso_locale = settings.data_dir / "cv" / f"match-{match_id}.pdf"

    usi: list[LLMUsage] = []
    try:
        risultato = generate(
            get_provider(settings),
            profilo,
            job,
            percorso_locale,
            gaps=gaps,
            applicant_info=pool,
            tecnologie_annuncio=tecnologie,
            settings=settings,
            avanza=ctx.avanza,
            usi=usi,
        )
    except GenerationError as exc:
        # Definitivo: il tentativo successivo ripartirebbe dallo stesso profilo e
        # dallo stesso annuncio. Se il modello ha inventato tre volte di fila
        # sapendo cosa aveva sbagliato, a cambiare deve essere il profilo o il
        # prompt, non il numero di tentativi.
        raise TaskError(str(exc), definitivo=True) from exc
    finally:
        # Comunque sia finita, e prima di caricare: le chiamate sono gia' state fatte.
        registra_consumo_cv(match_id, settings.model_cv, usi)

    with session_scope() as session:
        # Ricontrollato: fra la prima lettura e qui sono passati minuti, e il
        # caricamento sovrascrive il PDF che nel frattempo puo' essere partito.
        bloccato = cv_bloccato(session, match_id)
    if bloccato:
        raise TaskError(bloccato, definitivo=True)

    ctx.avanza(85, "carico il PDF")
    percorso_remoto = storage_path_for(job.id, profilo)
    upload(percorso_remoto, risultato.pdf)

    ctx.avanza(95, "salvo")
    with session_scope() as session:
        salva_cv(session, match_id, job, percorso_remoto, risultato)

    log.info(
        "CV per il match %d: %d pagine, %d tentativi, %d chiamate",
        match_id,
        risultato.pagine,
        risultato.tentativi,
        risultato.llm_calls,
    )
    return {
        "match_id": match_id,
        "job_id": job.id,
        "title": job.title,
        "company": job.company,
        "storage_path": percorso_remoto,
        "language": risultato.lingua,
        "pages": risultato.pagine,
        "attempts": risultato.tentativi,
        "compressions": risultato.fit.compressioni,
        "llm_calls": risultato.llm_calls,
        "tokens": risultato.input_tokens + risultato.output_tokens,
        "top_keywords": list(risultato.cv.top_keywords[:5]),
        # Detto qui perche' finisce in `task.result` e la dashboard lo mostra.
        "next": "Rivedi il CV nella pagina dell'annuncio, poi approvalo.",
    }


def salva_cv(
    session: Session, match_id: int, job: Job, percorso_remoto: str, risultato: GeneratedCV
) -> None:
    """La riga ``application`` di un CV appena caricato nel bucket.

    Una scrittura sola per la dashboard e per ``jb cv generate --upload``: sostituire il
    PDF senza toccare la riga lasciava valida un'approvazione data su un altro documento,
    perche' la dashboard la confronta con ``updated_at``.
    """
    candidatura = _application_per(session, match_id, job)
    candidatura.cv_storage_path = percorso_remoto[:512]
    candidatura.cv_payload = risultato.cv.model_dump()
    candidatura.cv_language = risultato.lingua[:5]
    candidatura.cv_fit_iterations = risultato.fit.compressioni
    candidatura.error = None
    if candidatura.status in _CV_RIGENERABILE:
        # Anche da "approvata" e da "form aperto": l'approvazione valeva per
        # il documento di prima, e questo non l'ha ancora letto nessuno.
        candidatura.status = ApplicationStatus.CV_READY
    session.flush()

    session.add(
        ApplicationEvent(
            application_id=candidatura.id,
            event_type=ApplicationEventType.CV_GENERATED,
            occurred_at=utcnow(),
            note=f"{risultato.pagine} pagina/e, {risultato.lingua}",
            payload={
                "tentativi": risultato.tentativi,
                "compressioni": risultato.fit.compressioni,
                "densita_pt": risultato.fit.densita.punto,
                "llm_calls": risultato.llm_calls,
            },
        )
    )


#: Gli stati da cui una candidatura si prepara, e gli unici che la preparazione
#: puo' portare a ``needs_human``.
_PREPARABILE = frozenset({ApplicationStatus.APPROVED, ApplicationStatus.NEEDS_HUMAN})


def _ha_contattato(candidatura: Application) -> bool:
    """Se con questa candidatura l'azienda e' gia' stata contattata davvero.

    Vale se e' stata spedita, o se il suo form e' stato aperto e compilato. Non
    vale un CV generato e mai mandato, ne' un ``PREPARED`` che non ha aperto
    niente: la prova a vuoto e il Tier C, che da' solo un link. La dashboard
    decide con la stessa regola se chiedere conferma (``getStatoInvio`` in
    ``web/src/lib/applications.ts``): cambiandone una, cambia anche l'altra.
    """
    return candidatura.submitted_at is not None or any(
        e.event_type == ApplicationEventType.PREPARED
        and e.payload is not None
        and e.payload.get("dry_run") is False
        and e.payload.get("tier") != ApplicationTier.C_MANUAL.value
        for e in candidatura.events
    )


@handler(TaskType.APPLY)
def apply_to_job(ctx: Contesto) -> dict[str, Any]:
    """Prepara la candidatura nel browser: compila il form, fotografa, si ferma (Fase 7).

    **Non spedisce niente.** Con Tier A e B che condividono lo stesso motore
    Playwright e si fermano entrambi prima del submit (vedi
    ``jobboard.apply``), questo gestore porta una candidatura da ``approved``
    a ``needs_human`` — mai a ``submitted``, che lo scrive solo un click nella
    dashboard dopo che l'invio e' avvenuto davvero nel browser.

    Guardrail in ordine: **cap giornaliero** (quante preparazioni oggi, anche
    fallite, non quanti invii — e' l'azione automatica da limitare), poi
    **azienda nuova** (la prima verso ogni azienda richiede la conferma
    esplicita che arriva nel payload; vedi ``_ha_contattato``). Il **dry-run
    globale** non blocca: simula, senza aprire un browser ne' contattare il sito
    dell'ATS.
    """
    match_id = ctx.payload.get("match_id")
    if not isinstance(match_id, int):
        raise TaskError("payload senza match_id", definitivo=True)
    confermata_nuova_azienda = bool(ctx.payload.get("confirmed_new_company", False))

    # Import ritardati: Playwright non deve pesare su un worker che sta solo
    # scrivendo il battito, come per Jinja2 e il client LLM in generate_cv.
    from .apply.browser import PrepareError, prepare_application
    from .apply.fields import build_plan
    from .apply.guardrails import check_daily_cap, check_new_company
    from .config import get_settings
    from .pipeline.ingest import _inizio_giorno

    settings = get_settings()

    ctx.avanza(5, "leggo candidatura, annuncio e profilo")
    with session_scope() as session:
        candidatura = (
            session.query(Application).filter(Application.match_id == match_id).one_or_none()
        )
        if candidatura is None:
            raise TaskError(
                f"nessuna candidatura per il match {match_id}: genera prima il CV", definitivo=True
            )
        if candidatura.status not in _PREPARABILE:
            # Idempotenza: gia' spedita, respinta in modo definitivo, o non
            # ancora approvata. Un secondo tentativo non cambierebbe niente
            # di questi tre casi, e ritentarlo aprirebbe un browser a vuoto.
            raise TaskError(
                f"la candidatura e' in stato '{candidatura.status.value}': non si prepara da qui",
                definitivo=True,
            )

        match = session.get(Match, match_id)
        job = session.get(Job, match.job_id) if match else None
        if job is None:  # pragma: no cover - la FK lo impedisce
            raise TaskError(f"il match {match_id} punta a un annuncio sparito", definitivo=True)

        salvato = load_profile(session)
        if salvato is None or not salvato.reviewed:
            raise TaskError(
                "il profilo non e' stato confermato: aprilo nella pagina CV e premi Conferma",
                definitivo=True,
            )
        candidato = load_candidate(session)
        if candidato is None:
            raise TaskError(
                "nessuna risposta ai form di candidatura salvata: compilala nelle Impostazioni",
                definitivo=True,
            )

        tier = decide_tier(job)
        candidatura.tier = tier

        # La mezzanotte di Roma, come per i budget delle fonti.
        mezzanotte = _inizio_giorno(utcnow())
        preparate_oggi = (
            session.scalar(
                select(func.count())
                .select_from(ApplicationEvent)
                .where(
                    # Anche le preparazioni fallite: il browser si e' aperto sul
                    # sito dell'azienda lo stesso, ed e' quello che il tetto limita.
                    ApplicationEvent.event_type.in_(
                        (ApplicationEventType.PREPARED, ApplicationEventType.PREPARE_FAILED)
                    ),
                    ApplicationEvent.occurred_at >= mezzanotte,
                )
            )
            or 0
        )
        esito_cap = check_daily_cap(preparate_oggi, settings.daily_application_cap)
        if not esito_cap.ok:
            # Definitivo: il tetto non cambia fra un tentativo e il successivo
            # nello stesso giorno, quindi ritentare subito fallirebbe uguale e
            # consumerebbe solo i tentativi rimasti. Domani il conteggio
            # riparte da zero, ma il task va accodato di nuovo a mano.
            raise TaskError(esito_cap.reason or "tetto giornaliero raggiunto", definitivo=True)

        # Questa candidatura compresa: riaprire un form gia' aperto non chiede
        # una seconda volta la conferma data la prima.
        verso_azienda = (
            session.query(Application)
            .join(Match, Match.id == Application.match_id)
            .join(Job, Job.id == Match.job_id)
            .filter(Job.company_normalized == job.company_normalized)
            .all()
        )
        esito_azienda = check_new_company(
            sum(_ha_contattato(c) for c in verso_azienda),
            confirmed=confermata_nuova_azienda,
        )
        if not esito_azienda.ok:
            # Definitivo: ritentare da solo non produce la conferma che manca,
            # deve arrivare di nuovo dalla dashboard con il flag impostato.
            raise TaskError(esito_azienda.reason or "conferma richiesta", definitivo=True)

        # ``job`` resta leggibile dopo la chiusura della sessione — la
        # factory e' configurata con ``expire_on_commit=False`` — e serve
        # tale e quale a ``build_plan`` piu' sotto, oltre che per titolo e
        # azienda nel risultato finale.
        ats_type = job.ats_type
        apply_url = job.apply_url or job.url
        cv_percorso_remoto = candidatura.cv_storage_path
        candidato_answers = candidato.answers
        profilo = salvato.profile

    if not cv_percorso_remoto:
        raise TaskError(
            "nessun CV generato per questa candidatura: genera prima il CV", definitivo=True
        )

    if settings.dry_run:
        ctx.avanza(90, "dry-run: simulo senza aprire un browser")
        risultato: dict[str, Any] = {
            "tier": tier.value,
            "dry_run": True,
            "note": "dry-run globale attivo (DRY_RUN in worker/.env): nessun browser aperto",
        }
        nota = f"dry-run, tier {tier.value}"
    else:
        ctx.avanza(20, f"scarico il CV (tier {tier.value})")
        percorso_cv_locale = settings.data_dir / "cv" / f"apply-{match_id}.pdf"
        download(cv_percorso_remoto, percorso_cv_locale)

        piano = build_plan(candidato_answers, profilo, job, resume_path=percorso_cv_locale)

        if tier is ApplicationTier.C_MANUAL:
            ctx.avanza(90, "nessun form diretto: solo apertura manuale")
            risultato = {
                "tier": tier.value,
                "dry_run": False,
                "apply_url": apply_url,
                "note": "nessun apply_url diretto: apri il link e candidati a mano",
            }
            nota = "Tier C: nessun form diretto"
        else:
            from .apply.selectors import known_fields

            ctx.avanza(40, "apro il browser e compilo il form")
            screenshot = settings.data_dir / "apply" / f"match-{match_id}.png"
            try:
                preparato = prepare_application(
                    apply_url,
                    piano,
                    known_fields(ats_type),
                    screenshot,
                    headless=False,
                )
            except PrepareError as exc:
                messaggio = str(exc)
                if exc.finestra_aperta:
                    messaggio = (
                        "la finestra del browser e' rimasta aperta con quello che era gia' "
                        "scritto: controllala sul PC, completa a mano e, dopo l'invio, premi "
                        "«Segna come inviata». Non ritento, ne aprirei un'altra. "
                        f"Motivo: {exc}"
                    )
                with session_scope() as session:
                    riga = session.get(Application, candidatura.id)
                    if riga is not None:
                        riga.error = messaggio[:4000]
                        if exc.finestra_aperta and riga.status in _PREPARABILE:
                            # «Segna come inviata» la dashboard la offre solo da
                            # qui, e non a una riga che risulta prova a vuoto.
                            riga.status = ApplicationStatus.NEEDS_HUMAN
                            riga.was_dry_run = False
                        session.add(
                            ApplicationEvent(
                                application_id=riga.id,
                                event_type=ApplicationEventType.PREPARE_FAILED,
                                occurred_at=utcnow(),
                                note=messaggio[:500],
                                payload={"tier": tier.value},
                            )
                        )
                raise TaskError(messaggio, definitivo=exc.finestra_aperta) from exc

            ctx.avanza(90, "form pronto, salvo lo screenshot")
            risultato = {
                "tier": tier.value,
                "dry_run": False,
                "apply_url": apply_url,
                "fields_filled": preparato.filled,
                "fields_unmatched": preparato.unmatched,
                "resume_uploaded": preparato.resume_uploaded,
                "screenshot_path": (
                    str(preparato.screenshot_path) if preparato.screenshot_path else None
                ),
                # Detto qui perche' finisce in `task.result` e la dashboard lo mostra.
                "next": "Apri il browser sul PC, controlla il form e premi invia tu.",
            }
            nota = f"tier {tier.value}, {len(preparato.filled)} campi compilati"

    ctx.avanza(97, "salvo")
    with session_scope() as session:
        riga = session.get(Application, candidatura.id)
        if riga is None:  # pragma: no cover - difensivo
            raise TaskError("la candidatura e' sparita durante la preparazione")
        riga.tier = tier
        riga.was_dry_run = settings.dry_run
        riga.error = None
        if riga.status in _PREPARABILE:
            # Riletto adesso: mentre il form si preparava la dashboard puo' averla
            # segnata come inviata, e riportarla indietro cancellerebbe l'invio.
            riga.status = ApplicationStatus.NEEDS_HUMAN
        riga.ats_response = {**(riga.ats_response or {}), "prepare": risultato}
        if risultato.get("screenshot_path"):
            riga.screenshots = [*riga.screenshots, risultato["screenshot_path"]]
        session.add(
            ApplicationEvent(
                application_id=riga.id,
                event_type=ApplicationEventType.PREPARED,
                occurred_at=utcnow(),
                note=nota,
                payload=risultato,
            )
        )

    log.info("candidatura per il match %d preparata (tier %s)", match_id, tier.value)
    return {
        "match_id": match_id,
        "job_id": job.id,
        "title": job.title,
        "company": job.company,
        **risultato,
    }


def _application_per(session: Session, match_id: int, job: Job) -> Application:
    """La candidatura di questo match, creata se non c'e'.

    Il vincolo di unicita' su ``match_id`` e' l'idempotenza della Fase 7: qui la
    si rispetta cercando prima e inserendo solo se serve, cosi' rigenerare un CV
    aggiorna la riga esistente invece di far fallire il task su una violazione
    di vincolo.
    """
    candidatura = session.query(Application).filter(Application.match_id == match_id).one_or_none()
    if candidatura is not None:
        return candidatura

    # ``status`` esplicito e non lasciato al ``default=`` del modello. In
    # SQLAlchemy quel default e' lato Python e lo applica il *flush*: fino ad
    # allora l'attributo vale ``None``, quindi il controllo "promuovi solo se
    # e' uno stato rigenerabile" che sta nel chiamante non scattava mai e ogni CV appena
    # generato restava `draft`. Effetto visibile: il bottone Approva della
    # dashboard non si accendeva.
    #
    # Il tier e' provvisorio: ``apply_to_job`` lo ricalcola con
    # ``apply.router.decide_tier`` appena la candidatura viene preparata, e a
    # quel punto e' definitivo. Qui serve solo perche' la colonna e' NOT NULL.
    candidatura = Application(
        match_id=match_id,
        tier=decide_tier(job),
        status=ApplicationStatus.DRAFT,
    )
    session.add(candidatura)
    return candidatura


@handler(TaskType.VERIFY_BOARD)
def verify_board(ctx: Contesto) -> dict[str, Any]:
    """Riconosce l'ATS di una board incollata nella pagina «Aziende».

    Sta nel worker e non in dashboard perche' le firme degli ATS vivono solo in
    Python, e quella di SuccessFactors (ticket 08) richiede di scaricare la
    pagina. La board diventa «seguita» o «in attesa».
    """
    from .config import get_settings
    from .sources import HttpClient

    board_id = ctx.payload.get("board_id")
    if not isinstance(board_id, int):
        raise TaskError("payload senza board_id", definitivo=True)

    with session_scope() as session:
        board = session.get(Board, board_id)
        if board is None:
            raise TaskError(f"board {board_id} inesistente", definitivo=True)
        with HttpClient() as http:
            verifica_board(
                board, http, get_settings(), ultimo_tentativo=ctx.attempts >= ctx.max_attempts
            )

        # Senza no_autoflush la query scriverebbe prima ATS e token della board,
        # e contro una gemella cadrebbe sul vincolo unico prima di trovarla.
        with session.no_autoflush:
            gemella = board.token and session.scalar(
                select(Board).where(
                    Board.id != board.id,
                    Board.ats_type == board.ats_type,
                    Board.token == board.token,
                )
            )
        if gemella:
            # La stessa board sotto un altro URL: resta la riga che c'era. Se era
            # una proposta (scartata o no), incollarla vale come approvarla.
            if gemella.status in (BoardStatus.PROPOSED, BoardStatus.REJECTED):
                gemella.status = BoardStatus.FOLLOWED
            session.delete(board)
            return {"board_id": gemella.id, "doppione": True, "status": gemella.status.value}
        return {
            "board_id": board.id,
            "status": board.status.value,
            "ats_type": board.ats_type.value,
        }


def verifica_board(
    board: Board, http: HttpClient, settings: Settings, *, ultimo_tentativo: bool = False
) -> None:
    """ATS, token, nome e stato di una board, a partire dal suo URL.

    All'``ultimo_tentativo`` un guasto temporaneo non si rilancia piu': il task
    resterebbe FAILED con la board «da verificare» e nessun messaggio. Diventa «in
    attesa» con il motivo in ``last_error``, che la pagina «Aziende» mostra.

    Solo se e' ancora «da verificare»: una board messa in pausa mentre il worker
    era spento resta in pausa, perche' quella e' una scelta di Filippo.
    """
    from .sources import SourceError, SourceTemporaryError, get_adapter_class
    from .sources.ats import AtsBoardAdapter, riconosci_board
    from .sources.successfactors import riconosci_successfactors

    if board.status != BoardStatus.TO_VERIFY:
        return

    riconosciuto = riconosci_board(board.url)
    if riconosciuto is None:
        # Un sito SuccessFactors su dominio aziendale si riconosce solo scaricando
        # la pagina. Un guasto temporaneo si rilancia: il task torna in coda e la
        # board resta «da verificare» invece di finire «in attesa» per un 503
        # passeggero. Solo all'ultimo giro si arrende.
        try:
            sf = riconosci_successfactors(board.url, http)
        except SourceTemporaryError as exc:
            if not ultimo_tentativo:
                raise
            board.ats_type = AtsType.UNKNOWN
            board.token = None
            board.status = BoardStatus.PENDING
            board.last_error = f"riconoscimento non riuscito: {exc}"
            return
        if sf is not None:
            board.ats_type = AtsType.SUCCESSFACTORS
            board.token, nome = sf
            board.status = BoardStatus.FOLLOWED
            board.last_error = None
            # Il nome del feed e' un ripiego: quello corretto da Filippo resta.
            if not board.company and nome:
                board.company = nome
            return
        board.ats_type = AtsType.UNKNOWN
        board.token = None
        board.status = BoardStatus.PENDING
        return

    board.ats_type, board.token = riconosciuto
    board.status = BoardStatus.FOLLOWED
    board.last_error = None
    if board.company:
        return
    adapter = get_adapter_class(board.ats_type.value)(settings)
    assert isinstance(adapter, AtsBoardAdapter)
    try:
        board.company = adapter.nome_board(board.token, http)
    except SourceError as exc:
        # Resta seguita: e' la prima raccolta a dire se la board e' sparita,
        # e la pagina «Aziende» mostra intanto il messaggio.
        board.last_error = f"{board.ats_type.value}/{board.token}: {exc}"


@handler(TaskType.CHECK_EMAIL)
def check_email(ctx: Contesto) -> dict[str, Any]:
    """Legge la posta, classifica le risposte, aggiorna gli stati (Fase 9).

    Stessa funzione dietro il bottone "Controlla posta adesso" in dashboard e
    dietro la run giornaliera (``run_pipeline``, subito dopo il digest): due
    strade non devono produrre due risultati diversi, lo stesso principio di
    ``generate_cv``/``jb cv generate``.
    """
    from .config import get_settings

    ctx.avanza(2, "leggo le candidature in attesa di risposta")
    return run_email_check(get_settings(), avanza=ctx.avanza)


def run_email_check(
    settings: Settings, *, avanza: Callable[[int, str], None] | None = None
) -> dict[str, Any]:
    """Il lavoro vero: tre fasi, come ``generate_cv``/``apply_to_job``.

    Una lettura breve (chi e' in attesa, da quando, cosa e' gia' stato letto),
    il lavoro lento senza nessuna sessione aperta (una ricerca IMAP piu' un
    giudizio LLM per ogni mail nuova), poi una scrittura breve. Il digest e il
    promemoria restano fuori dalla sessione di scrittura per lo stesso motivo
    del digest in ``run_pipeline``: una mail non partita non deve far fallire
    quello che e' gia' stato salvato.

    **Se la seconda fase si interrompe, la terza gira lo stesso** e l'errore si
    solleva alla fine: le mail gia' classificate e i token gia' spesi si salvano.
    Le candidature con mail rimaste da leggere tengono la finestra di ricerca di
    prima, cosi' il prossimo controllo le ritrova.
    """
    # Import ritardati: il client LLM e imaplib non devono pesare su un
    # worker che sta solo scrivendo il battito.
    from .ai.client import LLMError, LLMTemporaryError, get_provider
    from .models.enums import EmailClass
    from .tracking.classifier import classify, is_new_message, next_status
    from .tracking.followup import find_due, send_followup_reminders
    from .tracking.imap_reader import ImapError, ImapMailbox, pick_by_title, select_related
    from .tracking.settings import load_tracking_settings

    def _step(percentuale: int, messaggio: str) -> None:
        if avanza:
            avanza(percentuale, messaggio)

    vuoto = {
        "attivo": False,
        "candidature_controllate": 0,
        "mail_nuove": 0,
        "mail_dubbie": 0,
        "cambi_stato": 0,
        "promemoria_dovuti": 0,
        "promemoria_inviati": 0,
    }

    with session_scope() as session:
        tracking = load_tracking_settings(session)
        if not tracking.enabled:
            return vuoto

        # Tutte quelle spedite, non solo quelle in attesa: una mail sulla
        # candidatura A, gia' chiusa, altrimenti sembrerebbe riguardare l'unica
        # rimasta aperta nella stessa azienda.
        righe = (
            session.query(Application, Job)
            .join(Match, Match.id == Application.match_id)
            .join(Job, Job.id == Match.job_id)
            .filter(Application.submitted_at.is_not(None))
            .all()
        )
        inviate = [c for c in (_inviata(a, job) for a, job in righe) if c is not None]
        job_di = {candidatura.id: job for candidatura, job in righe}

    in_attesa = [c for c in inviate if c.waiting]
    if not in_attesa:
        return {**vuoto, "attivo": True}

    _step(15, f"{len(in_attesa)} candidature in attesa, apro la casella")
    try:
        mailbox = ImapMailbox(settings)
    except ImapError as exc:
        # Definitivo: una casella irraggiungibile o una password sbagliata non
        # si aggiusta ritentando lo stesso task subito dopo, e il prossimo
        # controllo utile arriva comunque da solo (il bottone, o la run di
        # domani) senza bisogno di tenere questo in coda.
        raise TaskError(str(exc), definitivo=True) from exc

    # Una mail gia' attribuita non si riguarda per nessun'altra candidatura: la
    # ricerca IMAP ha la granularita' del giorno, e la stessa torna due volte.
    gia_lette = frozenset[str]().union(
        *(c.known_message_ids | c.uncertain_message_ids for c in inviate)
    )
    # Classe ``None``: il modello ha rifiutato la mail, la legge Filippo.
    esiti: list[tuple[EmailHeader, list[int], bool, EmailClass | None, str]] = []
    rimandate: set[int] = set()
    errore: Exception | None = None
    chiamate_llm = 0
    token_in = 0
    token_out = 0
    try:
        headers = mailbox.search_since(min(c.since for c in in_attesa))
        _step(30, f"{len(headers)} messaggi nella finestra, correlo per candidatura")

        da_leggere: list[tuple[EmailHeader, list[SentApplication], bool]] = []
        for intestazione in headers:
            if not is_new_message(intestazione.message_id, gia_lette):
                continue
            correlate, certa = select_related(intestazione, inviate)
            if any(c.awaits(intestazione) for c in correlate):
                da_leggere.append((intestazione, correlate, certa))

        provider = get_provider(settings)
        for indice, (intestazione, correlate, certa) in enumerate(da_leggere):
            try:
                corpo = mailbox.fetch_body(intestazione.uid)
            except ImapError as exc:
                errore = exc
                rimandate |= _ids_in_attesa(da_leggere[indice:])
                break
            except Exception:
                # Una mail malformata lo e' anche domani: si scarta lei, non le altre.
                log.warning("mail %s illeggibile, scartata", intestazione.uid, exc_info=True)
                continue

            if certa and len(correlate) > 1:
                scelta = pick_by_title(correlate, intestazione.subject, corpo)
                correlate, certa = ([scelta], True) if scelta else (correlate, False)
            destinatarie = [c for c in correlate if c.awaits(intestazione)]
            if not destinatarie:
                continue

            try:
                # Una chiamata per mail anche quando le candidature sono due: che
                # tipo di risposta sia non dipende da quale delle due riguarda.
                risultato = classify(
                    provider,
                    company=" / ".join(dict.fromkeys(c.company for c in destinatarie)),
                    job_title=" / ".join(dict.fromkeys(c.job_title for c in destinatarie)),
                    subject=intestazione.subject,
                    body=corpo,
                    model=settings.model_classify,
                )
            except LLMTemporaryError as exc:
                # Quota finita o modello giu': le prossime fallirebbero uguale,
                # ciascuna dopo cinque tentativi.
                errore = exc
                rimandate |= _ids_in_attesa(da_leggere[indice:])
                break
            except Exception as exc:
                log.warning("mail %s non classificata", intestazione.uid, exc_info=True)
                usage = exc.usage if isinstance(exc, LLMError) else None
                if usage is None:
                    # Nessuna risposta (chiave, modello, guasto imprevisto): la
                    # colpa puo' non essere della mail, che si rilegge.
                    errore = exc
                    rimandate |= {c.application_id for c in destinatarie}
                    continue
                # Ha risposto e la risposta si butta (filtro, JSON rotto): al giro
                # dopo succederebbe uguale, e la data non avanzerebbe mai.
                classe, riassunto = None, "Mail non classificata, leggila tu"
            else:
                usage = risultato.usage
                classe, riassunto = risultato.value.classification, risultato.value.summary
            chiamate_llm += 1
            token_in += usage.input_tokens
            token_out += usage.output_tokens
            esiti.append(
                (
                    intestazione,
                    [c.application_id for c in destinatarie],
                    certa and classe is not None,
                    classe,
                    riassunto,
                )
            )
            _step(
                30 + int(55 * (indice + 1) / len(da_leggere)),
                f"{indice + 1} mail lette su {len(da_leggere)}",
            )
    finally:
        mailbox.close()

    _step(88, "salvo gli stati aggiornati")
    ora = utcnow()
    mail_dubbie = 0
    cambi_stato = 0
    promemoria_dovuti: list[Any] = []

    with session_scope() as session:
        record_llm_usage(
            session,
            purpose=LlmUsagePurpose.EMAIL_CLASSIFY,
            model=settings.model_classify,
            calls=chiamate_llm,
            input_tokens=token_in,
            output_tokens=token_out,
        )

        for intestazione, destinatari, certa, classe, riassunto in sorted(
            esiti, key=lambda e: e[0].date
        ):
            mail_dubbie += not certa
            for application_id in destinatari:
                riga = session.get(Application, application_id)
                if riga is None:  # pragma: no cover - difensivo, non sparisce fra le due sessioni
                    continue
                nota = (
                    riassunto
                    if certa or classe is None
                    else f"Abbinamento incerto, stato non modificato: {riassunto}"
                )
                payload: dict[str, Any] = {
                    "message_id": intestazione.message_id,
                    "from": intestazione.sender,
                    "subject": intestazione.subject,
                }
                if classe is not None:
                    # Senza, ``ultimo_contatto`` la conta: meglio di una ``other``,
                    # che farebbe scrivere «nessuna risposta» con una risposta in casella.
                    payload["classification"] = classe.value
                if not certa:
                    # Letto da ``_inviata``: una risposta nello stesso thread non
                    # deve diventare certa perche' il dubbio e' stato registrato.
                    payload["uncertain"] = True
                session.add(
                    ApplicationEvent(
                        application_id=riga.id,
                        event_type=ApplicationEventType.EMAIL_RECEIVED,
                        occurred_at=intestazione.date,
                        note=nota[:500],
                        payload=payload,
                    )
                )
                if classe is not EmailClass.OTHER:
                    # Il silenzio e' finito: la data in dashboard parlava di quello, e
                    # finche' resta non se ne segnala un altro. Anche se la mail e'
                    # dubbia: meglio un promemoria in ritardo di uno falso.
                    riga.follow_up_due_at = None
                precedente = riga.status
                if certa and classe is not None:
                    riga.status = next_status(riga.status, classe)
                if riga.status is not precedente and classe is not None:
                    cambi_stato += 1
                    session.add(
                        ApplicationEvent(
                            application_id=riga.id,
                            event_type=ApplicationEventType.STATUS_CHANGED,
                            occurred_at=ora,
                            note=(
                                f"{precedente.value} -> {riga.status.value}, da una mail "
                                f"classificata {classe.value}"
                            ),
                            payload={"from": precedente.value, "to": riga.status.value},
                        )
                    )

        # Anche le candidature senza mail nuove hanno appena avuto una ricerca
        # che copriva la loro finestra: aggiornare ``last_email_checked_at``
        # restringe quella di domani. Quelle rimandate no, e nemmeno il
        # promemoria: la risposta che manca potrebbe essere fra le non lette.
        controllate: list[tuple[Application, Job]] = []
        for contesto in in_attesa:
            if contesto.application_id in rimandate:
                continue
            riga = session.get(Application, contesto.application_id)
            if riga is not None:
                riga.last_email_checked_at = ora
                controllate.append((riga, job_di[riga.id]))

        promemoria_dovuti = find_due(controllate, tracking=tracking, now=ora)

    promemoria_inviati = 0
    errore_promemoria: str | None = None
    if promemoria_dovuti:
        try:
            promemoria = send_followup_reminders(tracking, promemoria_dovuti, settings)
            promemoria_inviati = promemoria.count if promemoria else 0
        except Exception as exc:
            errore_promemoria = _errore_leggibile(exc)
            log.warning("promemoria di follow-up non inviato: %s", exc, exc_info=True)

    if promemoria_inviati:
        # Solo dopo l'invio: segnate prima, con l'SMTP giu' risultavano gia'
        # sollecitate e il promemoria non partiva piu'. Cosi' ci riprova il
        # prossimo controllo.
        with session_scope() as session:
            for dovuto in promemoria_dovuti:
                riga = session.get(Application, dovuto.application_id)
                if riga is not None:
                    riga.follow_up_due_at = ora
                    session.add(
                        ApplicationEvent(
                            application_id=riga.id,
                            event_type=ApplicationEventType.FOLLOW_UP_DUE,
                            occurred_at=ora,
                            note=f"{dovuto.days_silent} giorni senza risposta",
                        )
                    )

    log.info(
        "controllo email: %d candidature, %d mail nuove (%d dubbie), %d cambi di stato, "
        "%d promemoria",
        len(in_attesa),
        len(esiti),
        mail_dubbie,
        cambi_stato,
        promemoria_inviati,
    )
    if errore is not None:
        # Ritentabile: quello che e' stato letto e' salvato, quindi una seconda
        # presa riparte dalle mail rimaste e non ne paga due volte nessuna.
        raise TaskError(
            f"controllo posta incompleto: {_errore_leggibile(errore)}. "
            f"Mail salvate: {len(esiti)}; le altre si leggono al prossimo controllo."
        ) from errore
    return {
        "attivo": True,
        "candidature_controllate": len(in_attesa),
        "mail_nuove": len(esiti),
        "mail_dubbie": mail_dubbie,
        "cambi_stato": cambi_stato,
        "promemoria_dovuti": len(promemoria_dovuti),
        "promemoria_inviati": promemoria_inviati,
        "promemoria_errore": errore_promemoria,
    }


def _ids_in_attesa(mail: list[tuple[EmailHeader, list[SentApplication], bool]]) -> set[int]:
    return {c.application_id for h, correlate, _ in mail for c in correlate if c.awaits(h)}


def _inviata(candidatura: Application, job: Job) -> SentApplication | None:
    """Quel poco che serve della candidatura per la fase IMAP+LLM.

    Letta dentro una sessione e usata fuori: la fase lenta (una connessione
    IMAP piu' un giudizio LLM per ogni mail nuova) non deve tenerne una
    aperta, stesso motivo delle "tre transazioni separate" di ``generate_cv``.
    """
    from .tracking.followup import WAITING_STATUSES
    from .tracking.imap_reader import SentApplication

    if candidatura.submitted_at is None:  # pragma: no cover - lo esclude gia' la query
        return None
    certi: set[str] = set()
    incerti: set[str] = set()
    for evento in candidatura.events:
        if evento.event_type is not ApplicationEventType.EMAIL_RECEIVED or not evento.payload:
            continue
        message_id = evento.payload.get("message_id")
        if message_id:
            (incerti if evento.payload.get("uncertain") else certi).add(str(message_id))
    return SentApplication(
        application_id=candidatura.id,
        job_title=job.title,
        company=job.company,
        company_normalized=job.company_normalized,
        waiting=candidatura.status in WAITING_STATUSES,
        submitted=candidatura.submitted_at.date(),
        since=(candidatura.last_email_checked_at or candidatura.submitted_at).date(),
        known_message_ids=frozenset(certi),
        uncertain_message_ids=frozenset(incerti),
    )
