"""Apre il form vero, lo precompila, si ferma (Fase 7.2/7.3).

L'unico modulo della Fase 7 che parla con Playwright. Quello che si puo'
testare senza un browser sta altrove — ``fields.py``, ``heuristics.py``,
``selectors.py``; il resto lo prova ``tests/test_apply_browser.py``, headless e
su pagine locali. **Resta aperto** il form di un ATS vero, che nessun test di
questo repository puo' aprire.

**La finestra vive in un processo a parte.** Il punto di tutta la Fase 7 e' che
nessuna candidatura parte senza che tu l'abbia vista: si compila, si fotografa e
la finestra resta sullo schermo per il tuo click. Task Scheduler pero' lancia
``jb work --once``, che finisce un attimo dopo aver compilato e si portava via il
browser; e con ``jb work`` sempre acceso succedeva l'opposto: Playwright, mai
fermato, faceva fallire nello stesso processo la candidatura successiva e i PDF
dei CV. Quindi :func:`prepare_application` avvia questo stesso modulo come
processo figlio, ne aspetta l'esito e ritorna; il figlio resta vivo finche' la
finestra e' aperta, e finisce con lei.
"""

from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .fields import FieldPlan
from .heuristics import DetectedField, FieldKind, find_resume_field, match_fields
from .selectors import KnownField

if TYPE_CHECKING:
    from playwright.sync_api import ElementHandle, Page

log = logging.getLogger(__name__)

#: Quanto si aspetta l'esito del figlio. Largo: 30 secondi li puo' prendere la
#: sola apertura della pagina, e ogni campo che non si lascia scrivere ne costa 3.
ATTESA_MASSIMA_S = 180

#: Tag HTML che possono ospitare un campo compilabile, con il tipo logico che
#: rappresentano quando non hanno un attributo ``type`` esplicito.
_INPUT_TYPE_TO_KIND: dict[str, FieldKind] = {
    "email": "email",
    "tel": "tel",
    "file": "file",
    "checkbox": "checkbox",
    "radio": "radio",
    "text": "text",
    "": "text",
}


class PrepareError(RuntimeError):
    """Il form non e' stato aperto o compilato: pagina irraggiungibile, timeout.

    ``finestra_aperta`` dice se sullo schermo e' rimasta la finestra, con quello
    che era gia' stato scritto: chi chiama non deve aprirne un'altra.
    """

    def __init__(self, messaggio: str, *, finestra_aperta: bool = False) -> None:
        super().__init__(messaggio)
        self.finestra_aperta = finestra_aperta


@dataclass(frozen=True)
class PrepareResult:
    filled: list[str] = field(default_factory=list)
    #: Chiavi del piano che avevano un valore ma non hanno trovato un campo
    #: nel form: non e' un errore, e' quello che resta da compilare a mano.
    unmatched: list[str] = field(default_factory=list)
    resume_uploaded: bool = False
    screenshot_path: Path | None = None
    fields_on_page: int = 0


#: Descrive i campi ricevuti, uno per uno. ``null`` per quelli gia' scritti.
_DESCRIVI = r"""
([elementi, scritti]) => {
  const CAMPI = 'input, textarea, select';
  // Il testo di un nodo senza quello che ci sta dentro ma non lo descrive: le
  // opzioni di una select, le etichette delle singole risposte.
  const testo = (nodo, gruppo = []) => {
    const daSaltare = new Set(gruppo.flatMap(c => Array.from(c.labels || [])));
    const pezzi = [];
    const visita = n => {
      if (n.nodeType === Node.TEXT_NODE) { pezzi.push(n.textContent); return; }
      if (n.nodeType !== Node.ELEMENT_NODE || daSaltare.has(n)) return;
      if (n.matches(CAMPI + ', button, script, style')) return;
      n.childNodes.forEach(visita);
    };
    visita(nodo);
    return pezzi.join(' ').replace(/\s+/g, ' ').trim();
  };
  const aria = nodo => {
    const ids = (nodo.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    const citati = ids.map(id => document.getElementById(id)).filter(Boolean);
    return citati.map(n => testo(n)).join(' ') || nodo.getAttribute('aria-label') || '';
  };
  // La domanda a cui risponde un gruppo di opzioni: si risale finche' un blocco
  // dice qualcosa oltre alle opzioni stesse. Se quel blocco contiene gia' altri
  // campi non si sa di chi parli, e si preferisce non saperlo.
  const domanda = el => {
    const gruppo = el.name
      ? elementi.filter(c => c.type === el.type && c.name === el.name && c.form === el.form)
      : [el];
    for (let n = el.parentElement; n && n !== document.body; n = n.parentElement) {
      const altri = Array.from(n.querySelectorAll(CAMPI))
        .some(c => c.type !== 'hidden' && !gruppo.includes(c));
      if (altri) return '';
      if (!gruppo.every(c => n.contains(c))) continue;
      const trovata = aria(n) || testo(n, gruppo);
      if (trovata) return trovata;
    }
    return '';
  };
  return elementi.map((el, i) => {
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) return null;
    if (scritti.includes(el)) return null;
    const scelta = ['radio', 'checkbox'].includes(type);
    const label = el.labels && el.labels.length
      ? Array.from(el.labels).map(l => testo(l)).join(' ')
      : (aria(el) || el.getAttribute('placeholder') || '');
    return {
      tag: el.tagName.toLowerCase(),
      type,
      label: label.trim() || (scelta ? el.getAttribute('value') || '' : ''),
      name: el.getAttribute('name') || '',
      id: el.id || '',
      order: i,
      question: scelta || el.tagName === 'SELECT' ? domanda(el) : '',
      options: el.tagName === 'SELECT' ? Array.from(el.options).map(o => o.label) : [],
    };
  }).filter(Boolean);
}
"""


def _scan_fields(
    page: Page, scritti: list[ElementHandle]
) -> tuple[list[DetectedField], list[ElementHandle]]:
    """Elenca i campi compilabili della pagina, con la label che li descrive.

    La descrizione gira nel browser stesso via ``page.evaluate``: risalire da un
    elemento alla sua label (``<label for>``, un ``<label>`` che lo contiene,
    ``aria-label``, ``aria-labelledby``, ``placeholder``) e' una traversata
    del DOM che ha senso fare in JavaScript, non elemento per elemento da
    Python — su un form con settanta campi la differenza si sente.

    Insieme ai campi tornano gli elementi stessi, indicizzati da ``order``: si
    scrive su quelli e non su un selettore ricostruito da id e name, che con un
    id come ``3f2e9c1a`` o ``question.phone`` non era CSS valido, e che per i
    radio — stesso ``name`` per tutto il gruppo — indicava sempre il primo.

    ``scritti`` sono i campi gia' compilati dai selettori dedicati: restano
    fuori, altrimenti l'euristica ci riscrive sopra.
    """
    elementi = page.query_selector_all("input, textarea, select")
    campi = []
    for grezzo in page.evaluate(_DESCRIVI, [elementi, scritti]):
        if grezzo["tag"] == "textarea":
            kind: FieldKind = "textarea"
        elif grezzo["tag"] == "select":
            kind = "select"
        else:
            kind = _INPUT_TYPE_TO_KIND.get(grezzo["type"], "text")
        campi.append(
            DetectedField(
                kind=kind,
                label=grezzo["label"],
                name=grezzo["name"],
                element_id=grezzo["id"],
                order=grezzo["order"],
                question=grezzo["question"],
                options=tuple(grezzo["options"]),
            )
        )
    return campi, elementi


def _fill(elemento: ElementHandle, campo: DetectedField, valore: str) -> bool:
    """Scrive un valore nel campo individuato. ``False`` se non ci e' riuscita.

    Un solo punto di fallimento non deve far cadere l'intera preparazione: un
    campo select con opzioni impreviste resta vuoto, gli altri si compilano
    lo stesso.
    """
    try:
        if campo.kind in ("checkbox", "radio"):
            elemento.set_checked(valore == "true", timeout=3000)
        elif campo.kind == "select":
            elemento.select_option(label=valore, timeout=3000)
        else:
            elemento.fill(valore, timeout=3000)
        return True
    except Exception:
        log.warning("campo %r (%s) non compilato", campo.label, campo.kind, exc_info=True)
        return False


def _fill_known(
    page: Page, known: tuple[KnownField, ...], plan: FieldPlan
) -> dict[str, ElementHandle]:
    """Selettori dedicati del Tier A. Ritorna le chiavi logiche gia' scritte, e dove."""
    scritte: dict[str, ElementHandle] = {}
    for voce in known:
        if voce.logical_key == "resume":
            continue  # caricato a parte, serve un percorso di file non un valore
        valore = plan.values.get(voce.logical_key)
        if not valore:
            continue
        for selettore in voce.css:
            elemento = page.query_selector(selettore)
            if elemento is None:
                continue
            try:
                if voce.kind == "select":
                    elemento.select_option(label=valore, timeout=3000)
                else:
                    elemento.fill(valore, timeout=3000)
                scritte[voce.logical_key] = elemento
            except Exception:
                log.warning("selettore noto %s non compilabile", selettore, exc_info=True)
            break
    return scritte


def _upload_resume(page: Page, known: tuple[KnownField, ...], plan: FieldPlan) -> bool:
    if plan.resume_path is None:
        return False

    for voce in known:
        if voce.logical_key != "resume":
            continue
        for selettore in voce.css:
            elemento = page.query_selector(selettore)
            if elemento is None:
                continue
            try:
                elemento.set_input_files(str(plan.resume_path), timeout=5000)
                return True
            except Exception:
                log.warning("upload CV su %s fallito", selettore, exc_info=True)

    # Nessun selettore noto ha funzionato (o l'ATS non ne ha, Tier B): cerca
    # per euristica fra i campi file rimasti.
    campi, elementi = _scan_fields(page, [])
    campo = find_resume_field(campi)
    if campo is None:
        return False
    try:
        elementi[campo.order].set_input_files(str(plan.resume_path), timeout=5000)
        return True
    except Exception:
        log.warning("upload CV su %r (euristico) fallito", campo.label, exc_info=True)
        return False


def _compila(
    page: Page, plan: FieldPlan, known: tuple[KnownField, ...], screenshot_path: Path
) -> PrepareResult:
    scritte_note = _fill_known(page, known, plan)
    curriculum_caricato = _upload_resume(page, known, plan)

    residuo = FieldPlan(
        values={k: v for k, v in plan.values.items() if k not in scritte_note},
        booleans=plan.booleans,
    )
    rilevati, elementi = _scan_fields(page, list(scritte_note.values()))
    azioni = match_fields(rilevati, residuo)
    scritte_euristica = {
        a.logical_key for a in azioni if _fill(elementi[a.field.order], a.field, a.value)
    }

    foto: Path | None = screenshot_path
    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
    except Exception:
        # Aspetta i font: uno che non arriva la blocca per 30 secondi. Il form e'
        # gia' compilato, e una foto mancata non e' una preparazione fallita.
        log.warning("screenshot non riuscito", exc_info=True)
        foto = None

    compilate = scritte_note.keys() | scritte_euristica
    con_valore = [k for k, v in plan.values.items() if v]
    return PrepareResult(
        filled=sorted(compilate),
        # Anche i si'/no: una domanda lasciata vuota perche' la risposta non era
        # certa va detta, altrimenti sembra che il form non la facesse.
        unmatched=sorted(k for k in (*con_valore, *plan.booleans) if k not in compilate),
        resume_uploaded=curriculum_caricato,
        screenshot_path=foto,
        fields_on_page=len(rilevati) + len(scritte_note),
    )


def prepare_application(
    apply_url: str,
    plan: FieldPlan,
    known: tuple[KnownField, ...],
    screenshot_path: Path,
    *,
    headless: bool = False,
) -> PrepareResult:
    """Apre ``apply_url``, compila quello che sa, fotografa, **non invia**.

    Il lavoro lo fa un processo figlio (:func:`_figlio`) che sopravvive a questo:
    vedi il docstring del modulo. Quello che il figlio ha da dire oltre
    all'esito — campi non scritti, traceback — sta nel ``.log`` accanto allo
    screenshot.

    ``headless`` esiste solo per i test: nell'uso vero resta sempre ``False``,
    la finestra deve essere visibile perche' e' li' che avviene la revisione.
    """
    # Il link viene da un annuncio scritto da altri: Chromium apre anche ``file://``,
    # e su Windows un ``file://host/x`` si collega a quell'host come disco di rete.
    if urlsplit(apply_url).scheme.lower() not in ("http", "https"):
        raise PrepareError(f"il link del form non e' un indirizzo web: {apply_url[:200]}")

    # Percorsi assoluti: il figlio parte da un'altra cartella.
    screenshot_path = screenshot_path.resolve()
    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
    diario = screenshot_path.with_suffix(".log")
    richiesta = {
        "apply_url": apply_url,
        "plan": {
            **asdict(plan),
            "resume_path": str(plan.resume_path.resolve()) if plan.resume_path else None,
        },
        "known": [asdict(k) for k in known],
        "screenshot_path": str(screenshot_path),
        "headless": headless,
    }

    try:
        processo = _avvia_figlio(diario)
    except OSError as exc:
        raise PrepareError(f"processo del browser non avviato: {exc}") from exc
    assert processo.stdin is not None and processo.stdout is not None

    # I dati personali passano da stdin: la riga di comando di un processo la
    # legge qualunque altro programma del PC. Se il figlio e' gia' morto la
    # scrittura fallisce, ma il motivo lo dice il suo diario, qui sotto.
    with contextlib.suppress(OSError):
        processo.stdin.write(json.dumps(richiesta).encode())
    with contextlib.suppress(OSError):
        processo.stdin.close()

    # In un thread perche' su Windows una pipe non si puo' leggere con una
    # scadenza. Una riga sola e non fino in fondo: il figlio resta vivo.
    righe: list[bytes] = []
    uscita = processo.stdout
    lettore = threading.Thread(target=lambda: righe.append(uscita.readline()), daemon=True)
    lettore.start()
    lettore.join(ATTESA_MASSIMA_S)
    if not righe:
        # Non lo si lascia lavorare: il task verra' ritentato, e le finestre
        # sullo stesso annuncio diventerebbero due.
        processo.kill()
        raise PrepareError(
            f"il browser non ha risposto entro {ATTESA_MASSIMA_S} secondi, vedi {diario}"
        )
    uscita.close()
    if not righe[0].strip():
        coda = diario.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1:]
        raise PrepareError(f"processo del browser finito senza esito: {' '.join(coda)}")

    risposta = json.loads(righe[0])
    if "errore" in risposta:
        raise PrepareError(
            risposta["errore"], finestra_aperta=risposta.get("finestra_aperta", False)
        )
    foto = risposta["esito"]["screenshot_path"]
    return PrepareResult(**{**risposta["esito"], "screenshot_path": Path(foto) if foto else None})


def _avvia_figlio(diario: Path) -> subprocess.Popen[bytes]:
    """Avvia questo modulo in un processo che sopravvive a chi lo lancia."""

    def avvia(flag: int) -> subprocess.Popen[bytes]:
        with diario.open("wb") as errori:
            return subprocess.Popen(
                [sys.executable, "-m", __name__],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errori,
                # La cartella da cui `-m` trova questo stesso pacchetto: sotto
                # Task Scheduler quella di partenza e' System32.
                cwd=Path(__file__).resolve().parents[2],
                creationflags=flag,
                start_new_session=sys.platform != "win32",
            )

    if sys.platform != "win32":
        return avvia(0)

    # Una console propria e invisibile: quella del worker si chiude con lui, e
    # chiudendosi termina chi la condivide. Non DETACHED_PROCESS, che lascia il
    # figlio senza console: ogni programma avviato da li' ne aprirebbe una sua,
    # nera e visibile. Il flag riguarda le console, non la finestra di Chromium.
    senza_console = subprocess.CREATE_NO_WINDOW
    try:
        # Task Scheduler tiene i suoi processi in un job object: uscirne evita
        # che la finestra venga chiusa insieme all'attivita'.
        return avvia(senza_console | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except PermissionError:
        # Il job non lascia uscire nessuno. Si parte lo stesso: la finestra
        # rischia di chiudersi col worker, ma senza partire non ci sarebbe.
        log.warning("il browser resta nel job del worker: potrebbe chiudersi con lui")
        return avvia(senza_console)


def _rispondi(messaggio: dict[str, Any]) -> None:
    print(json.dumps(messaggio), flush=True)


def _figlio() -> None:
    """Il processo della finestra: compila, risponde, aspetta che la si chiuda."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    richiesta = json.loads(sys.stdin.buffer.read())
    apply_url = richiesta["apply_url"]
    grezzo = richiesta["plan"]
    plan = FieldPlan(
        **{**grezzo, "resume_path": Path(grezzo["resume_path"]) if grezzo["resume_path"] else None}
    )
    known = tuple(KnownField(**{**k, "css": tuple(k["css"])}) for k in richiesta["known"])

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            headless = richiesta["headless"]
            # Nei test non c'e' nessuno che chiuda la finestra: lo fa la pagina,
            # cosa che Chromium di norma vieta a quelle non aperte da uno script.
            args = ["--blink-settings=allowScriptsToCloseWindows=true"] if headless else []
            # Playwright di suo parte senza sandbox: qui si aprono siti di terzi, su
            # un PC che ha accanto il ``.env`` e i CV.
            browser = p.chromium.launch(headless=headless, args=args, chromium_sandbox=True)
            page = browser.new_page()
            page.goto(apply_url, wait_until="load", timeout=30000)
        except Exception as exc:
            log.exception("apertura fallita")
            _rispondi({"errore": f"apertura di {apply_url} fallita: {exc}"})
            return

        try:
            esito = _compila(page, plan, known, Path(richiesta["screenshot_path"]))
            foto = str(esito.screenshot_path) if esito.screenshot_path else None
            _rispondi({"esito": {**asdict(esito), "screenshot_path": foto}})
        except Exception as exc:
            # A differenza dell'apertura, un errore qui non chiude il browser: la
            # pagina e' comunque visibile, e vedere a che punto si e' fermata
            # aiuta piu' di una finestra chiusa e un messaggio d'errore.
            log.exception("preparazione del form fallita a meta'")
            # Se nel frattempo e' stata chiusa (o il browser e' morto) si puo' riprovare.
            aperta = bool(page.context.pages) and browser.is_connected()
            _rispondi({"errore": f"compilazione fallita: {exc}", "finestra_aperta": aperta})

        contesto = page.context
        # Senza un ascoltatore Playwright annulla da solo ogni finestra di
        # conferma: un "Confermi l'invio?" risponderebbe no al posto tuo.
        contesto.on("dialog", lambda _dialogo: None)
        # Le pagine e non il browser: chiusa l'ultima finestra Chromium resta
        # acceso, e il form puo' proseguire in una scheda nuova.
        while contesto.pages and browser.is_connected():
            contesto.pages[0].wait_for_event("close", timeout=0)


if __name__ == "__main__":
    _figlio()
