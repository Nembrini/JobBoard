"""Rigenera l'elenco dei comuni dal file ISTAT, a mano, quando ISTAT lo aggiorna.

Il file ufficiale sta a un indirizzo che non cambia:

    https://www.istat.it/storage/codici-unita-amministrative/Elenco-comuni-italiani.csv

È in cp1252, con il separatore ``;`` e due intestazioni che vanno a capo dentro le
virgolette: rileggerlo a ogni run sarebbe un guasto di rete in più e un formato fragile.
Per questo se ne versiona un derivato UTF-8, e questo script lo riscrive::

    .venv\\Scripts\\python.exe scripts\\comuni_istat.py <Elenco-comuni-italiani.csv>

Scrive tre file: ``jobboard/pipeline/comuni.csv`` per il worker e, per la dashboard,
``web/src/lib/province-istat.ts`` (le 107 province, usabile nel browser) e
``web/src/lib/comuni-istat.ts`` (comune -> sigla, solo lato server: pesa 150 KB).
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import sys
from pathlib import Path

from jobboard.pipeline.places import chiave_luogo

WORKER = Path(__file__).resolve().parents[1]
WEB_LIB = WORKER.parent / "web" / "src" / "lib"

# Indici a base 0 nel CSV ISTAT.
NOME, ALTRA_LINGUA, REGIONE, PROVINCIA, CAPOLUOGO, SIGLA = 6, 7, 10, 11, 13, 14

ATTRIBUZIONE = (
    "Fonte: ISTAT, Elenco dei comuni italiani "
    "(https://www.istat.it/classificazione/codici-dei-comuni-delle-province-e-delle-regioni/), "
    "licenza CC BY 4.0. Derivato: solo alcune colonne, in UTF-8."
)


def main(origine: Path) -> None:
    with origine.open(encoding="cp1252", newline="") as f:
        righe = list(csv.reader(f, delimiter=";"))[1:]
    if not 7000 < len(righe) < 9000 or len(righe[0]) < 15:
        sys.exit(f"{origine} non sembra l'elenco ISTAT: {len(righe)} righe")

    oggi = dt.date.today().isoformat()
    comuni = [
        (
            r[NOME].strip(),
            r[ALTRA_LINGUA].strip(),
            r[SIGLA].strip(),
            r[PROVINCIA].strip(),
            # "Trentino-Alto Adige/Südtirol": la parte italiana, come la scrivono gli annunci.
            r[REGIONE].split("/")[0].strip(),
            r[CAPOLUOGO].strip(),
        )
        for r in righe
    ]

    with (WORKER / "jobboard" / "pipeline" / "comuni.csv").open(
        "w", encoding="utf-8", newline=""
    ) as f:
        f.write(
            f"# {ATTRIBUZIONE}\n# Aggiornato al {oggi}. Rigenerato da scripts/comuni_istat.py.\n"
        )
        scrittore = csv.writer(f, delimiter=";", lineterminator="\n")
        scrittore.writerow(("comune", "altra_lingua", "sigla", "provincia", "regione", "capoluogo"))
        scrittore.writerows(comuni)

    province: dict[str, dict[str, str]] = {}
    for nome, _, sigla, provincia, regione, capoluogo in comuni:
        voce = province.setdefault(sigla, {"sigla": sigla, "nome": provincia, "regione": regione})
        if capoluogo == "1":
            voce.setdefault("capoluogo", nome)
    elenco = sorted(province.values(), key=lambda p: p["sigla"])

    intestazione = (
        f"// {ATTRIBUZIONE}\n// Aggiornato al {oggi}. "
        "Generato da worker/scripts/comuni_istat.py: non modificare a mano.\n"
    )
    (WEB_LIB / "province-istat.ts").write_text(
        intestazione
        + "\nexport type Provincia = "
        + "{ sigla: string; nome: string; regione: string; capoluogo: string };\n\n"
        + "export const PROVINCE: Provincia[] = "
        + f"{json.dumps(elenco, ensure_ascii=False, indent=2)};\n",
        encoding="utf-8",
    )

    # Fra omonimi (Samone TN/TO) vince il primo: serve solo a dedurre la provincia
    # dalla città del CV, che Filippo può sempre correggere scegliendo la lista.
    per_chiave: dict[str, str] = {}
    for nome, altra, sigla, *_ in comuni:
        for n in (nome, altra):
            if n:
                per_chiave.setdefault(chiave_luogo(n), sigla)
    (WEB_LIB / "comuni-istat.ts").write_text(
        intestazione
        + '\nimport "server-only";\n\n'
        + "/** Comune (chiave di `chiaveLuogo`) -> sigla della provincia. */\n"
        + "export const COMUNE_SIGLA: Record<string, string> = "
        + f"{json.dumps(per_chiave, ensure_ascii=False, separators=(',', ':'))};\n",
        encoding="utf-8",
    )
    print(f"{len(comuni)} comuni, {len(elenco)} province")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(Path(sys.argv[1]))
