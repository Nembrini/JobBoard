"""Il consumer della coda: il ponte fra la dashboard e questo PC.

La dashboard su Vercel non puo' chiamare il PC di casa — non ha un indirizzo, e
meta' del tempo e' spento. Inserisce quindi una riga in ``task`` e questo
processo la raccoglie.

**Quattro proprieta' che non sono dettagli.**

*Il prelievo e' esclusivo.* ``SELECT ... FOR UPDATE SKIP LOCKED`` fa si' che due
processi che partono insieme prendano due task diversi invece dello stesso.
Serve gia' oggi: basta lanciare ``jb work`` due volte per sbaglio, o averlo sia
in Task Scheduler sia in un terminale.

*Il prelievo e' una transazione a se'.* Si marca ``running`` e si chiude subito.
Tenere aperta la transazione per tutta la durata del lavoro — che per un CV vuol
dire una chiamata LLM da decine di secondi — significa tenere un lock di riga su
Supabase per tutto quel tempo, e impedire al battito di scriversi: durante il
lavoro ``_battito`` tocca proprio quella riga ogni mezzo minuto.

*Il fallimento non e' definitivo al primo colpo.* ``attempts`` cresce a ogni
presa; finche' resta sotto ``max_attempts`` il task torna in coda. Una API che
risponde 503 una volta non deve costare il ricaricamento manuale di un CV.

*Un worker morto non lascia un task ``running`` per sempre.* ``serve()`` aspetta
apposta la fine del task in corso prima di fermarsi con Ctrl+C, ma un secondo
Ctrl+C forzato, una finestra chiusa o un PC spento a meta' generazione bypassano
quella cautela: il processo sparisce e nessuno marca piu' la riga. Senza
``_recupera_orfani`` resterebbe ``running`` all'infinito — non e' un'ipotesi, e'
il task 14 del 1 settembre 2026: un 503 "high demand" di Gemini ritentato in
silenzio (vedi ``ai.client._log_prima_di_riprovare``) ha lasciato il log fermo
per una trentina di secondi subito dopo un WARNING innocuo dell'SDK, ed e'
bastato a far pensare che il processo si fosse bloccato.
"""

from __future__ import annotations

import datetime as dt
import logging
import platform
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import __version__
from .db import session_scope
from .models import Task, WorkerHeartbeat
from .models.base import utcnow
from .models.enums import TaskStatus, TaskType

log = logging.getLogger(__name__)

#: Firma di un gestore: riceve il payload, restituisce quello che finira' in
#: ``task.result``. Il progresso si scrive con ``avanza``.
Handler = Callable[["Contesto"], dict[str, Any]]

#: Ogni quanto il battito viene riscritto. La dashboard considera offline un
#: worker fermo da due minuti: trenta secondi lasciano margine a un ritardo di
#: rete senza dichiarare acceso un PC spento.
HEARTBEAT_SECONDS = 30

#: Un task ``running`` che non da' segni di vita da piu' di questo e' stato
#: abbandonato: il processo che l'aveva preso e' morto senza dirlo — Ctrl+C
#: forzato, finestra chiusa, PC spento a meta' generazione — e senza un
#: controllo esplicito nessuno lo riprenderebbe piu': la dashboard mostrerebbe
#: una barra di progresso ferma li' per sempre, con il log che si interrompe
#: senza un errore da leggere.
#:
#: Si misura da ``updated_at``, che ``_battito`` rinnova ogni trenta secondi
#: finche' il gestore lavora, e non da ``claimed_at``: quanto dura un lavoro non
#: dice se qualcuno lo sta ancora facendo, e una soglia sulla durata doveva stare
#: sopra la run piu' lunga — un'ora in cui i bottoni restavano bloccati. Quindici
#: minuti sono trenta battiti persi di fila: una rete che cade per un po' ci sta.
TASK_ORFANO_DOPO = dt.timedelta(minutes=15)


class TaskError(RuntimeError):
    """Errore del gestore che vale la pena mostrare in dashboard.

    ``definitivo`` spegne il ritentativo. Serve perche' il criterio "riprova tre
    volte" e' giusto solo per i guasti passeggeri: una API che risponde 503 va
    ritentata, un profilo non ancora confermato no — la seconda e la terza presa
    troverebbero lo stesso profilo e fallirebbero allo stesso modo. Su
    ``run_pipeline`` non e' nemmeno gratis: ogni ritentativo rifa' la raccolta,
    e le chiamate JSearch sono ~200 al mese.
    """

    def __init__(self, messaggio: str, *, definitivo: bool = False) -> None:
        super().__init__(messaggio)
        self.definitivo = definitivo


class Contesto:
    """Quello che un gestore riceve: il payload e un modo per dire a che punto e'."""

    def __init__(
        self,
        task_id: int,
        task_type: TaskType,
        payload: dict[str, Any],
        attempts: int = 1,
        max_attempts: int = 1,
    ) -> None:
        self.task_id = task_id
        self.task_type = task_type
        self.payload = payload
        #: Tentativo in corso e massimo: all'ultimo un gestore non puo' piu' contare
        #: su un nuovo giro e deve lasciare uno stato che la dashboard sappia mostrare.
        self.attempts = attempts
        self.max_attempts = max_attempts

    def avanza(self, percentuale: int, messaggio: str) -> None:
        """Aggiorna la barra in dashboard, in una transazione tutta sua.

        Breve e separata di proposito: il progresso deve essere visibile *mentre*
        il lavoro e' in corso, e una scrittura dentro la transazione del lavoro
        si vedrebbe solo alla fine, cioe' quando non serve piu'.
        """
        with session_scope() as session:
            riga = session.get(Task, self.task_id)
            if riga is not None:
                riga.progress = max(0, min(100, percentuale))
                riga.progress_message = messaggio[:300]
        log.info("task %d: %d%% — %s", self.task_id, percentuale, messaggio)


HANDLERS: dict[TaskType, Handler] = {}


def handler(tipo: TaskType) -> Callable[[Handler], Handler]:
    """Registra il gestore di un tipo di task."""

    def decoratore(fn: Handler) -> Handler:
        HANDLERS[tipo] = fn
        return fn

    return decoratore


# --- accodamento ----------------------------------------------------------------


def enqueue_task(
    session: Session, task_type: TaskType, payload: dict[str, Any] | None = None
) -> tuple[Task, bool]:
    """Accoda un task, a meno che uno identico non sia gia' in attesa o in corso.

    Specchio Python di ``web/src/lib/tasks.ts::enqueueTask``: stessa regola,
    stesso motivo. Chi accoda da qui non e' solo il bottone della dashboard —
    e' anche ``jb work trigger``, pensato per un trigger giornaliero di Task
    Scheduler che potrebbe sovrapporsi a un run gia' in corso (un catch-up dopo
    il PC spento, o un "Aggiorna adesso" premuto a mano lo stesso giorno).
    Restituisce ``(task, True)`` se ne ha trovato uno esistente invece di
    inserirne un secondo.

    Il confronto sul payload e' nella ``WHERE``, non fatto in Python dopo aver
    letto la riga: JSONB in Postgres confronta per struttura, non per byte, e
    l'uguaglianza a livello di query e' quindi gia' insensibile all'ordine delle
    chiavi — la stessa proprieta' che il lato web sfrutta con ``::jsonb =``.
    """
    payload = payload or {}
    aperto = session.scalars(
        select(Task)
        .where(
            Task.task_type == task_type,
            Task.status.in_((TaskStatus.PENDING, TaskStatus.RUNNING)),
            Task.payload == payload,
        )
        .order_by(Task.created_at.desc())
        .limit(1)
    ).first()
    if aperto is not None:
        return aperto, True

    nuovo = Task(task_type=task_type, status=TaskStatus.PENDING, payload=payload)
    session.add(nuovo)
    session.flush()
    return nuovo, False


# --- prelievo -----------------------------------------------------------------


def claim(session: Session, tipi: tuple[TaskType, ...] | None = None) -> Contesto | None:
    """Prende un task in attesa e lo marca ``running``. ``None`` se non ce n'e'."""
    query = (
        select(Task)
        .where(
            Task.status == TaskStatus.PENDING,
            Task.attempts < Task.max_attempts,
        )
        .order_by(Task.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if tipi:
        query = query.where(Task.task_type.in_(tipi))

    riga = session.scalars(query).first()
    if riga is None:
        return None

    riga.status = TaskStatus.RUNNING
    riga.claimed_at = utcnow()
    riga.attempts += 1
    riga.error = None
    riga.progress = 0
    riga.progress_message = "in avvio"

    return Contesto(
        riga.id, riga.task_type, dict(riga.payload or {}), riga.attempts, riga.max_attempts
    )


def _concludi(task_id: int, risultato: dict[str, Any]) -> None:
    with session_scope() as session:
        riga = session.get(Task, task_id)
        if riga is None:
            return
        riga.status = TaskStatus.DONE
        riga.result = risultato
        riga.progress = 100
        riga.progress_message = "fatto"
        riga.finished_at = utcnow()


def _fallisci(task_id: int, errore: str, *, definitivo: bool = False) -> bool:
    """Segna l'errore. Restituisce ``True`` se il task tornera' in coda."""
    with session_scope() as session:
        riga = session.get(Task, task_id)
        return riga is not None and _segna_fallito(riga, errore, definitivo=definitivo)


def _segna_fallito(riga: Task, errore: str, *, definitivo: bool = False) -> bool:
    riga.error = errore[:4000]
    if not definitivo and riga.attempts < riga.max_attempts:
        riga.status = TaskStatus.PENDING
        riga.progress_message = f"tentativo {riga.attempts} fallito, riprova"
        return True

    riga.status = TaskStatus.FAILED
    riga.progress_message = "non riuscito"
    riga.finished_at = utcnow()
    return False


# --- battito ------------------------------------------------------------------


def heartbeat(session: Session) -> None:
    """Scrive il battito. E' quello che accende il pallino in dashboard."""
    riga = session.get(WorkerHeartbeat, 1)
    if riga is None:
        riga = WorkerHeartbeat(id=1, last_seen_at=utcnow())
        session.add(riga)
    riga.last_seen_at = utcnow()
    riga.version = __version__[:32]
    riga.hostname = platform.node()[:128]


def _batti(task_id: int) -> None:
    """Il battito durante un lavoro: tocca il worker e la riga del task.

    La seconda e' quella che dice agli altri processi che il task non e'
    abbandonato (vedi ``TASK_ORFANO_DOPO``). Solo finche' e' ``running``: un
    battito partito in ritardo non deve riscrivere un task gia' concluso.
    """
    with session_scope() as session:
        heartbeat(session)
        session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.RUNNING)
            .values(updated_at=func.now())
        )


@contextmanager
def _battito(task_id: int) -> Iterator[None]:
    """Continua a battere, da un thread a parte, finche' il lavoro e' in corso.

    Un thread e non una riga in ``Contesto.avanza``: fra due chiamate ad
    ``avanza`` possono passare dieci minuti — una chiamata LLM ne aspetta due e
    si ritenta cinque volte — e la dashboard dichiara offline dopo due.
    """
    finito = threading.Event()

    def ciclo() -> None:
        while True:
            try:
                _batti(task_id)
            except Exception:
                log.warning("battito non scritto, riprovo", exc_info=True)
            if finito.wait(HEARTBEAT_SECONDS):
                return

    filo = threading.Thread(target=ciclo, name=f"battito-{task_id}", daemon=True)
    filo.start()
    try:
        yield
    finally:
        finito.set()
        # Con una scadenza: se il database non risponde, il lavoro gia' fatto non
        # deve restare fermo ad aspettare l'ultimo battito.
        filo.join(timeout=10)


# --- recupero di task abbandonati ----------------------------------------------


def _task_e_orfano(ultimo_segno: dt.datetime, *, adesso: dt.datetime) -> bool:
    """Decisione pura, testabile senza database: vedi ``TASK_ORFANO_DOPO``."""
    return adesso - ultimo_segno > TASK_ORFANO_DOPO


def _task_orfani() -> list[Task]:
    """I task ``running`` il cui worker non puo' piu' essere vivo.

    In pratica e' quasi sempre vuota: la coda serve un solo utente, un worker
    alla volta. Interrogarla a ogni giro (non solo all'avvio di ``serve()``)
    e' quello che fa funzionare il recupero anche per ``jb work --once``, che
    Task Scheduler rilancia come processo nuovo ogni minuto e non ha un
    "avvio" distinto da un giro qualsiasi.
    """
    with session_scope() as session:
        # L'ora del database, la stessa che scrive ``updated_at``: l'orologio del
        # PC puo' essere indietro o avanti di minuti.
        adesso = session.scalar(select(func.now())) or utcnow()
        righe = session.scalars(select(Task).where(Task.status == TaskStatus.RUNNING)).all()
        return [r for r in righe if _task_e_orfano(r.updated_at, adesso=adesso)]


def _recupera_orfani() -> None:
    """Rimette in coda (o fallisce, secondo ``attempts``) i task abbandonati.

    Passa dalla stessa ``_segna_fallito`` di un errore qualunque apposta: un task
    orfano non e' diverso da un task il cui worker e' morto durante la
    chiamata — merita lo stesso ritentativo fino a ``max_attempts``, non un
    fallimento immediato.

    **Prima di toccarlo aspetta tre battiti e ricontrolla.** Quando il portatile
    si risveglia l'ultimo segno e' vecchio di ore, ma il processo che teneva il
    task e' ancora vivo e ricomincia a battere appena torna la rete. Riprenderlo
    subito farebbe girare due raccolte insieme, con il doppio delle chiamate
    JSearch.
    """
    sospetti = _task_orfani()
    if not sospetti:
        return
    log.info("%d task senza segni di vita, ricontrollo fra poco", len(sospetti))
    time.sleep(3 * HEARTBEAT_SECONDS)

    minuti = int(TASK_ORFANO_DOPO.total_seconds() // 60)
    for orfano in sospetti:
        with session_scope() as session:
            # Bloccata: nel frattempo un altro processo puo' averlo gia' rimesso in
            # coda, o preso, e un secondo ripristino lo farebbe girare due volte.
            riga = session.get(Task, orfano.id, with_for_update=True)
            if (
                riga is None
                or riga.status != TaskStatus.RUNNING
                or riga.updated_at != orfano.updated_at
            ):
                continue
            riprova = _segna_fallito(
                riga,
                f"il worker si e' interrotto mentre lo eseguiva "
                f"(nessun segno di vita per piu' di {minuti} minuti)",
            )
        log.warning(
            "task %d (%s) abbandonato da un worker interrotto: %s",
            orfano.id,
            orfano.task_type,
            "torna in coda" if riprova else "segnato fallito",
        )


# --- ciclo --------------------------------------------------------------------


def run_once(tipi: tuple[TaskType, ...] | None = None) -> bool:
    """Esegue al piu' un task. ``True`` se ne ha trovato uno."""
    # Importato qui e non in testa al modulo: ``handlers`` importa ``queue`` per
    # il decoratore, quindi in testa sarebbe un ciclo. Importarlo dentro la
    # funzione registra i gestori la prima volta che servono davvero, e lascia
    # che chi importa la coda solo per leggere un battito non si tiri dietro
    # fastembed e il client LLM.
    from . import handlers  # noqa: F401

    _recupera_orfani()

    with session_scope() as session:
        contesto = claim(session, tipi)
    if contesto is None:
        return False

    gestore = HANDLERS.get(contesto.task_type)
    if gestore is None:
        # Un tipo che il codice non conosce non e' un errore da ritentare tre
        # volte: e' una fase non ancora scritta, e ritentarla non la scrivera'.
        with session_scope() as session:
            riga = session.get(Task, contesto.task_id)
            if riga is not None:
                riga.status = TaskStatus.FAILED
                riga.error = f"nessun gestore per {contesto.task_type}: fase non ancora sviluppata"
                riga.finished_at = utcnow()
        log.warning("task %d di tipo %s senza gestore", contesto.task_id, contesto.task_type)
        return True

    log.info("task %d (%s) preso in carico", contesto.task_id, contesto.task_type)
    try:
        with _battito(contesto.task_id):
            risultato = gestore(contesto)
    except Exception as exc:
        log.exception("task %d fallito", contesto.task_id)
        # Il messaggio di un TaskError e' scritto per essere letto in dashboard:
        # anteporgli "TaskError:" aggiungerebbe al lettore l'unico dettaglio che
        # non lo riguarda. Per tutto il resto il tipo dell'eccezione e' meta'
        # della diagnosi e resta.
        riprova = _fallisci(
            contesto.task_id,
            str(exc) if isinstance(exc, TaskError) else f"{type(exc).__name__}: {exc}",
            definitivo=isinstance(exc, TaskError) and exc.definitivo,
        )
        log.info("task %d: %s", contesto.task_id, "torna in coda" if riprova else "abbandonato")
    else:
        _concludi(contesto.task_id, risultato)
        log.info("task %d concluso", contesto.task_id)
    return True


def serve(poll_seconds: int = 30, tipi: tuple[TaskType, ...] | None = None) -> None:
    """Il ciclo: batte, svuota la coda, aspetta, ricomincia.

    Si ferma con Ctrl+C **al termine del task in corso**, non a meta': un CV
    interrotto fra l'estrazione e il salvataggio lascerebbe la coda con un task
    ``running`` che nessuno riprendera' piu'.
    """
    fermati = False

    def chiedi_stop(_signum: int, _frame: FrameType | None) -> None:
        nonlocal fermati
        if fermati:
            raise KeyboardInterrupt
        fermati = True
        log.info("arresto richiesto: finisco il task in corso e mi fermo (Ctrl+C di nuovo forza)")

    signal.signal(signal.SIGINT, chiedi_stop)

    ultimo_battito = 0.0
    log.info("worker in ascolto, polling ogni %d s", poll_seconds)

    while not fermati:
        adesso = time.monotonic()
        if adesso - ultimo_battito >= HEARTBEAT_SECONDS:
            try:
                with session_scope() as session:
                    heartbeat(session)
                ultimo_battito = adesso
            except Exception:
                # Il battito e' un'informazione, non il lavoro: se il database
                # non risponde si riprova al giro dopo invece di uscire.
                log.warning("battito non scritto, riprovo", exc_info=True)

        try:
            lavorato = run_once(tipi)
        except Exception:
            log.exception("errore nel ciclo, continuo")
            lavorato = False

        if not lavorato and not fermati:
            # Il sonno e' spezzettato per poter rispondere a Ctrl+C entro un
            # secondo invece che entro mezzo minuto.
            for _ in range(poll_seconds):
                if fermati:
                    break
                time.sleep(1)

    log.info("worker fermo")


def ultimo_battito() -> dt.datetime | None:
    with session_scope() as session:
        riga = session.get(WorkerHeartbeat, 1)
        return riga.last_seen_at if riga else None
