"""Riconoscere un luogo comunque lo scriva la fonte.

Il filtro sulla città confrontava due stringhe per uguaglianza, e "Milano MI",
"Milan, Italy", "Lanza, Milano" e "Lombardia" risultavano tutte diverse da
"Milano": 150 annunci buoni scartati in tre mesi e mezzo. Qui il confronto è per
parola e sull'intero testo del luogo, e un paese o una regione da soli valgono
come città **non dichiarata**, non come una città diversa.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from .text import normalize_key

_REGIONI = {
    "abruzzo": "Abruzzo", "basilicata": "Basilicata", "calabria": "Calabria",
    "campania": "Campania", "emilia romagna": "Emilia-Romagna",
    "emilia-romagna": "Emilia-Romagna", "friuli venezia giulia": "Friuli-Venezia Giulia",
    "friuli-venezia giulia": "Friuli-Venezia Giulia", "lazio": "Lazio", "liguria": "Liguria",
    "lombardia": "Lombardia", "lombardy": "Lombardia", "marche": "Marche", "molise": "Molise",
    "piemonte": "Piemonte", "piedmont": "Piemonte", "puglia": "Puglia", "apulia": "Puglia",
    "sardegna": "Sardegna", "sardinia": "Sardegna", "sicilia": "Sicilia", "sicily": "Sicilia",
    "toscana": "Toscana", "tuscany": "Toscana", "trentino alto adige": "Trentino-Alto Adige",
    "trentino-alto adige": "Trentino-Alto Adige", "umbria": "Umbria",
    "valle d'aosta": "Valle d'Aosta", "veneto": "Veneto",
}  # fmt: skip

#: Parole con cui un annuncio dice che la sede non c'è ancora, o che non è una sola.
#: Parole e non frasi: "Sedi varie" e "Varie sedi" sono la stessa cosa. I comuni
#: ISTAT non bastano a distinguerle, perché nemmeno "Berlin" o "Mestre" lo sono.
_RIEMPITIVI = frozenset(
    {
        "da", "di", "in", "su", "il", "la", "presso", "concordare", "concordarsi", "definire",
        "definirsi", "destinare", "stabilire", "sede", "sedi", "varie", "varia", "diverse", "piu",
        "multiple", "multisede", "various", "several", "location", "locations", "tutta", "tutto",
        "italia", "italy", "territorio", "nazionale", "nord", "centro", "sud", "cliente",
        "clienti", "smart", "working", "remoto", "remote", "ibrido", "hybrid", "n", "d", "nd",
    }
)  # fmt: skip
_SEPARATORI = re.compile(r"[,;/|]|\s[-\u2013\u2014]\s")


def _riempitivo(pezzo: str) -> bool:
    parole = normalize_key(re.sub(r"\([^)]*\)", " ", pezzo)).split()
    return bool(parole) and _RIEMPITIVI.issuperset(parole)


def senza_non_luoghi(testo: str | None) -> str | None:
    """Il testo del luogo senza i pezzi che non nominano un posto ("Da concordare").

    ``None`` se non resta niente: la città non è dichiarata. Un testo senza pezzi
    del genere torna identico.
    """
    if testo is None:
        return None
    pezzi = _SEPARATORI.split(testo)
    veri = [p for p in pezzi if not _riempitivo(p)]
    if len(veri) == len(pezzi):
        return testo
    return ", ".join(p.strip() for p in veri if p.strip()) or None


#: Come altre lingue scrivono le città italiane più frequenti negli annunci.
_ALIAS = {
    "milan": "milano", "mailand": "milano", "rome": "roma", "rom": "roma",
    "turin": "torino", "naples": "napoli", "florence": "firenze", "genoa": "genova",
    "venice": "venezia", "padua": "padova",
}  # fmt: skip

_PROVINCIA = re.compile(r"\b(provincia|citta metropolitana|province|metropolitan city) (di|of) ")


def names_province(value: str | None) -> bool:
    """``True`` per "Provincia di Bergamo": non è una città, ma un luogo lo dichiara."""
    return bool(_PROVINCIA.search(normalize_key(value)))


def region_name(value: str | None) -> str | None:
    """Il nome canonico se il testo è una regione italiana, altrimenti ``None``."""
    return _REGIONI.get(normalize_key(value).removeprefix("regione "))


def city_key(city: str | None) -> str:
    """Chiave di confronto di una città: "Milan" e "Milano" sono la stessa."""
    chiave = normalize_key(city)
    return _ALIAS.get(chiave, chiave)


def display_city(city: str) -> str:
    """Il nome italiano di una città italiana: in tabella "Milan" e "Milano" si confondono."""
    vera = _ALIAS.get(normalize_key(city))
    return vera.capitalize() if vera else city


# --- province preferite (elenco ISTAT) ------------------------------------------
# Il confronto per provincia, su ``comuni.csv`` (ISTAT, CC BY 4.0, rigenerato da
# scripts/comuni_istat.py). Sostituisce l'elenco a mano dei comuni di Milano.

_PREFISSO_PROVINCIA = re.compile(
    r"^(?:provincia|citta metropolitana|province|metropolitan city) (?:di|of) "
)
#: Come gli annunci scrivono una provincia senza il suo nome ufficiale.
_ALIAS_PROVINCE = {"monza e brianza": "MB", "monza brianza": "MB", "brianza": "MB"}
#: Aggettivi che bastano da soli: "Hinterland milanese", "S. Donato Milanese".
_AGGETTIVI = {"milanese": "MI"}
_SIGLA_IN_CODA = re.compile(r"^(.*?)\s*\(?\b([A-Z]{2})\)?\s*$")
_VIE = re.compile(r"\bmilano marittima\b|\b(?:via|viale|corso|piazza|piazzale|largo) \w+")


def chiave_luogo(testo: str | None) -> str:
    """Chiave di confronto di un nome di luogo: "Cassina de' Pecchi" = "Cassina de Pecchi"."""
    return " ".join(re.findall(r"[a-z0-9]+", normalize_key((testo or "").replace("\u2019", "'"))))


@lru_cache(maxsize=1)
def _tabelle() -> tuple[dict[str, frozenset[str]], dict[str, tuple[str, str, str]]]:
    """``(comune -> sigle, sigla -> (provincia, regione, capoluogo))`` dal file ISTAT."""
    import csv
    from pathlib import Path

    comuni: dict[str, set[str]] = {}
    province: dict[str, tuple[str, str, str]] = {}
    with (Path(__file__).with_name("comuni.csv")).open(encoding="utf-8", newline="") as f:
        righe = csv.DictReader((r for r in f if not r.startswith("#")), delimiter=";")
        for r in righe:
            for nome in (r["comune"], r["altra_lingua"]):
                if nome:
                    comuni.setdefault(chiave_luogo(nome), set()).add(r["sigla"])
            vecchia = province.get(r["sigla"])
            if vecchia is None or (r["capoluogo"] == "1" and not vecchia[2]):
                capo = r["comune"] if r["capoluogo"] == "1" else ""
                province[r["sigla"]] = (r["provincia"], r["regione"], capo)
    for alias, vero in _ALIAS.items():
        comuni.setdefault(alias, set()).update(comuni.get(vero, ()))
    # "Cinisello", "San Donato": come si abbreviano i comuni di Milano negli annunci.
    for corto in (
        "cinisello",
        "cernusco",
        "cernusco s n",
        "san donato",
        "sesto s giovanni",
        "trezzano s n",
    ):
        comuni.setdefault(corto, set()).add("MI")
    return {k: frozenset(v) for k, v in comuni.items()}, province


def sigle_province() -> frozenset[str]:
    return frozenset(_tabelle()[1])


def capoluogo(sigla: str) -> str | None:
    voce = _tabelle()[1].get(sigla.upper())
    return voce[2] if voce else None


def regioni_di(province: Iterable[str]) -> frozenset[str]:
    tabella = _tabelle()[1]
    return frozenset(tabella[s][1] for s in province if s in tabella)


def provincia_di(citta: str | None) -> str | None:
    """La sigla di un comune ("Vimercate" -> MB). Fra omonimi, la prima in ordine."""
    sigle = _sigle_del_pezzo(citta or "")
    return min(sigle) if sigle else None


def _sigle_del_pezzo(pezzo: str) -> frozenset[str]:
    comuni, province = _tabelle()
    chiave = _PREFISSO_PROVINCIA.sub("", chiave_luogo(pezzo))
    chiave = chiave.removeprefix("citta di ")
    if trovate := comuni.get(chiave):
        return trovate
    if chiave in _ALIAS_PROVINCE:
        return frozenset({_ALIAS_PROVINCE[chiave]})
    return frozenset(s for s, (nome, _, _) in province.items() if chiave_luogo(nome) == chiave)


def in_zona(province: Iterable[str], *testi: str | None) -> bool:
    """``True`` se un testo nomina un comune (o la provincia stessa) fra quelle preferite.

    Una sigla da sola non conta mai — AL, TO, CO, NO sono anche parole, IT e IN
    non sono province —: serve solo a scegliere fra due comuni omonimi.
    """
    preferite = frozenset(s.upper() for s in province)
    if not preferite:
        return False
    tabella = _tabelle()[1]
    capoluoghi = {chiave_luogo(tabella[s][2]) for s in preferite if s in tabella}
    capoluoghi |= {a for a, v in _ALIAS.items() if v in capoluoghi}
    capoluoghi |= {a for a, s in _AGGETTIVI.items() if s in preferite}
    parole = (
        re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(capoluoghi)))})\b")
        if capoluoghi
        else None
    )

    for testo in testi:
        # Il trattino separa: "Milano-Bicocca". Va tolto prima della normalizzazione.
        testo = re.sub(r"[-\u2013\u2014]", " - ", testo or "")
        pezzi = [p.strip() for p in re.split(r"[,;()/]|\s-\s", testo)]
        for i, pezzo in enumerate(pezzi):
            accanto = pezzi[i + 1] if i + 1 < len(pezzi) else ""
            if m := _SIGLA_IN_CODA.match(pezzo):
                nome, sigla = m.groups()
                if nome and sigla in _sigle_del_pezzo(nome):
                    pezzo, accanto = nome, sigla
            sigle = _sigle_del_pezzo(pezzo)
            if accanto in sigle:
                sigle = frozenset({accanto})
            if sigle & preferite:
                return True
        if parole and parole.search(_VIE.sub(" ", chiave_luogo(testo))):
            return True
    return False
