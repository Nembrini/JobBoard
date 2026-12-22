"""Test della preparazione vera (Fase 7.2/7.3): Chromium headless, form su 127.0.0.1.

La pagina interroga il server di prova ogni pochi istanti: e' cosi' che i test
sanno se la finestra e' ancora aperta, e il server le puo' rispondere di
chiudersi, come farebbe Filippo dopo aver inviato. Nessun sito vero, nessuna
finestra sullo schermo.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from jobboard.apply import browser
from jobboard.apply.browser import PrepareError, prepare_application
from jobboard.apply.fields import FieldPlan
from jobboard.apply.selectors import KnownField, known_fields
from jobboard.cv.render import render_pdf
from jobboard.models.enums import AtsType

WORKER = Path(__file__).resolve().parents[1]

_CAMPI = """
<label for="3f2e9c1a-77b0">First name</label><input id="3f2e9c1a-77b0">
<label for="question.phone">Phone</label><input id="question.phone" type="tel">
<label for="etn">Ethnicity</label><input id="etn">
<label for="rel">Would you consider yourself willing to travel?
  <select id="rel">
    <option>Prefer not to say</option><option>No</option><option>Yes</option>
  </select>
</label>
<div class="domanda">
  <div>Are you <b>willing</b> to relocate?</div>
  <ul>
    <li><label><input type="radio" name="d[0]" value="0"> No</label></li>
    <li><label><input type="radio" name="d[0]" value="1"> Yes</label></li>
  </ul>
</div>
<fieldset><legend>Will you now or in the future require visa sponsorship?</legend>
  <input type="radio" name="s" id="s.1" value="yes"><label for="s.1">Yes</label>
  <input type="radio" name="s" id="s.2" value="no"><label for="s.2">No</label>
</fieldset>
<label>Resume <input type="file" name="cv"></label>
"""

_PAGINA = """<!doctype html><meta charset="utf-8"><form>{campi}</form>
<script>
const stato = () => Object.fromEntries(
  [...document.querySelectorAll('input, select')].map((e, i) => [
    e.id || e.name + ':' + e.value.split('\\\\').pop(),
    ['radio', 'checkbox'].includes(e.type) ? e.checked : e.value.split('\\\\').pop(),
  ]));
setInterval(async () => {{
  const r = await fetch('/vivo', {{method: 'POST', body: JSON.stringify(stato())}});
  if ((await r.text()) === 'chiudi') window.close();
}}, 100);
</script>"""


class Sito:
    """Il sito di prova, e quello che si sa della finestra aperta sopra."""

    def __init__(self) -> None:
        self.campi = _CAMPI
        self.stato: dict[str, Any] = {}
        self.battiti: dict[str, float] = {}
        self.chiudi = False
        sito = self

        class Gestore(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/lento":
                    time.sleep(5)
                self._rispondi(_PAGINA.format(campi=sito.campi))

            def do_POST(self) -> None:
                corpo = self.rfile.read(int(self.headers["Content-Length"]))
                sito.stato = json.loads(corpo)
                sito.battiti[self.headers["Referer"]] = time.monotonic()
                self._rispondi("chiudi" if sito.chiudi else "resta")

            def _rispondi(self, testo: str) -> None:
                dati = testo.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(dati)))
                self.end_headers()
                self.wfile.write(dati)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Gestore)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def aperte(self) -> int:
        """Quante finestre si sono fatte sentire nel secondo che comincia adesso."""
        inizio = time.monotonic()
        time.sleep(1)
        return sum(1 for visto in self.battiti.values() if visto > inizio)

    def ferma(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def sito() -> Iterator[Sito]:
    s = Sito()
    yield s
    s.ferma()


@pytest.fixture
def figli(monkeypatch: pytest.MonkeyPatch, sito: Sito) -> Iterator[list[subprocess.Popen[bytes]]]:
    """I processi avviati dalla preparazione, chiusi comunque a fine test."""
    avviati: list[subprocess.Popen[bytes]] = []
    vero = subprocess.Popen

    def registra(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        processo = vero(*args, **kwargs)
        avviati.append(processo)
        return processo

    monkeypatch.setattr(browser.subprocess, "Popen", registra)
    yield avviati
    sito.chiudi = True
    for processo in avviati:
        try:
            processo.wait(timeout=15)
        except subprocess.TimeoutExpired:
            processo.kill()


def _piano(tmp_path: Path) -> FieldPlan:
    cv = tmp_path / "cv finto.pdf"
    cv.write_bytes(b"%PDF-1.4 finto")
    return FieldPlan(
        values={"first_name": "Zoë", "phone": "+39 333 0000000", "city": "Milano", "email": ""},
        booleans={
            "willing_to_relocate": True,
            "requires_sponsorship_now": False,
            "requires_sponsorship_future": False,
            "willing_to_travel": False,
        },
        resume_path=cv,
    )


def test_compila_il_form_e_riporta_i_mancanti(
    sito: Sito, figli: list[subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    foto = tmp_path / "foto" / "match.png"
    esito = prepare_application(sito.url, _piano(tmp_path), (), foto, headless=True)

    sito.stato = {}
    assert sito.aperte() == 1
    assert sito.stato == {
        "3f2e9c1a-77b0": "Zoë",
        "question.phone": "+39 333 0000000",
        "etn": "",
        "rel": "No",
        "d[0]:0": False,
        "d[0]:1": True,
        "s.1": False,
        "s.2": True,
        "cv:cv finto.pdf": "cv finto.pdf",
    }
    assert esito.resume_uploaded
    assert esito.unmatched == ["city"]
    assert set(esito.filled) == {
        "first_name",
        "phone",
        "willing_to_relocate",
        "willing_to_travel",
        "requires_sponsorship_now",
        "requires_sponsorship_future",
    }
    assert esito.screenshot_path == foto
    assert foto.stat().st_size > 0


def test_un_si_no_senza_risposta_certa_finisce_fra_i_mancanti(
    sito: Sito, figli: list[subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    sito.campi = """<div>Do you need relocation assistance?
      <label><input type="radio" name="r" value="a">Yes</label>
      <label><input type="radio" name="r" value="b">No</label></div>"""
    piano = FieldPlan(booleans={"willing_to_relocate": True})
    esito = prepare_application(sito.url, piano, (), tmp_path / "f.png", headless=True)
    assert esito.filled == []
    assert esito.unmatched == ["willing_to_relocate"]


def test_l_euristica_non_riscrive_un_campo_gia_compilato(
    sito: Sito, figli: list[subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    """Su Lever in italiano il nome completo diventava il solo nome."""
    sito.campi = '<label>Nome e cognome <input name="name"></label>'
    piano = FieldPlan(values={"full_name": "Zoë Prova", "first_name": "Zoë"})
    noti: tuple[KnownField, ...] = known_fields(AtsType.LEVER)
    esito = prepare_application(sito.url, piano, noti, tmp_path / "f.png", headless=True)
    assert sito.aperte() == 1
    assert sito.stato == {"name:Zoë Prova": "Zoë Prova"}
    assert esito.unmatched == ["first_name"]


def test_due_preparazioni_e_un_pdf_nello_stesso_processo(
    sito: Sito, figli: list[subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    """Con `jb work` acceso la prima candidatura bloccava tutte le altre, e i CV."""
    for n in (1, 2):
        prepare_application(
            f"{sito.url}/{n}", _piano(tmp_path), (), tmp_path / f"{n}.png", headless=True
        )
    render_pdf("<h1>CV</h1>", tmp_path / "cv.pdf")

    # Entrambe le finestre sono ancora li' ad aspettare...
    assert sito.aperte() == 2
    assert [f.poll() for f in figli] == [None, None]
    # ...e il processo di ognuna finisce quando la sua finestra si chiude.
    sito.chiudi = True
    assert [f.wait(timeout=15) for f in figli] == [0, 0]


def test_la_finestra_sopravvive_alla_fine_del_worker(sito: Sito, tmp_path: Path) -> None:
    """`jb work --once` finisce subito dopo aver compilato: e' il caso di Task Scheduler."""
    codice = (
        "import sys; from pathlib import Path\n"
        "from jobboard.apply.browser import prepare_application\n"
        "from jobboard.apply.fields import FieldPlan\n"
        "prepare_application(sys.argv[1], FieldPlan(), (), Path(sys.argv[2]), headless=True)\n"
    )
    subprocess.run(
        [sys.executable, "-c", codice, sito.url, str(tmp_path / "f.png")],
        cwd=WORKER,
        check=True,
        timeout=60,
    )
    try:
        assert sito.aperte() == 1
    finally:
        sito.chiudi = True
    time.sleep(1)
    assert sito.aperte() == 0


def test_i_dati_personali_non_stanno_sulla_riga_di_comando(
    sito: Sito, figli: list[subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    prepare_application(sito.url, _piano(tmp_path), (), tmp_path / "f.png", headless=True)
    riga = " ".join(map(str, figli[0].args))  # type: ignore[arg-type]
    assert "333" not in riga
    assert sito.url not in riga


def test_pagina_irraggiungibile_e_un_errore_leggibile(
    figli: list[subprocess.Popen[bytes]], tmp_path: Path
) -> None:
    with pytest.raises(PrepareError, match=r"apertura di http://127\.0\.0\.1:9/ fallita") as errore:
        prepare_application(
            "http://127.0.0.1:9/", FieldPlan(), (), tmp_path / "f.png", headless=True
        )
    assert not errore.value.finestra_aperta
    # Nessuna finestra da rivedere: il figlio non deve restare in giro.
    assert figli[0].wait(timeout=15) == 0


@pytest.mark.parametrize("link", ["file://host/x", "javascript:alert(1)", "x.example/lavora"])
def test_un_link_che_non_e_un_indirizzo_web_non_apre_il_browser(
    figli: list[subprocess.Popen[bytes]], tmp_path: Path, link: str
) -> None:
    with pytest.raises(PrepareError, match="non e' un indirizzo web"):
        prepare_application(link, FieldPlan(), (), tmp_path / "f.png", headless=True)
    assert figli == []


def test_un_figlio_che_non_risponde_viene_fermato(
    sito: Sito,
    figli: list[subprocess.Popen[bytes]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser, "ATTESA_MASSIMA_S", 2)
    with pytest.raises(PrepareError, match="non ha risposto entro 2 secondi"):
        prepare_application(f"{sito.url}/lento", FieldPlan(), (), tmp_path / "f.png", headless=True)
    figli[0].wait(timeout=5)
    time.sleep(4)
    assert sito.aperte() == 0


def test_un_figlio_che_muore_e_un_errore_leggibile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vero = subprocess.Popen

    def muore(_args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        return vero([sys.executable, "-c", "raise SystemExit('memoria finita')"], **kwargs)

    monkeypatch.setattr(browser.subprocess, "Popen", muore)
    with pytest.raises(PrepareError, match="memoria finita"):
        prepare_application("http://x/", FieldPlan(), (), tmp_path / "f.png", headless=True)


def _figlio_guasto(monkeypatch: pytest.MonkeyPatch, guasto: str) -> None:
    """Il figlio vero, con un pezzo rotto da ``guasto`` prima di partire.

    Si avvolge il ``Popen`` che c'e' gia' (quello di ``figli``), cosi' il processo
    viene comunque chiuso a fine test.
    """
    codice = (
        "from jobboard.apply import browser\n"
        "def rotto(*args, **kwargs):\n"
        "    raise TimeoutError('Timeout 30000ms exceeded')\n"
        f"{guasto}\n"
        "browser._figlio()\n"
    )
    registra = browser.subprocess.Popen

    def avvolto(_args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        return registra([sys.executable, "-c", codice], **kwargs)

    monkeypatch.setattr(browser.subprocess, "Popen", avvolto)


def test_uno_screenshot_che_non_riesce_non_butta_il_form_compilato(
    sito: Sito,
    figli: list[subprocess.Popen[bytes]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un font che non arriva blocca lo screenshot per 30 secondi, a form gia' scritto."""
    _figlio_guasto(monkeypatch, "from playwright.sync_api import Page; Page.screenshot = rotto")
    esito = prepare_application(sito.url, _piano(tmp_path), (), tmp_path / "f.png", headless=True)
    assert esito.screenshot_path is None
    assert "first_name" in esito.filled
    assert sito.aperte() == 1


def test_una_compilazione_caduta_a_meta_dice_che_la_finestra_e_aperta(
    sito: Sito,
    figli: list[subprocess.Popen[bytes]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _figlio_guasto(monkeypatch, "browser._upload_resume = rotto")
    with pytest.raises(PrepareError, match="compilazione fallita") as errore:
        prepare_application(sito.url, _piano(tmp_path), (), tmp_path / "f.png", headless=True)
    assert errore.value.finestra_aperta
    assert sito.aperte() == 1
