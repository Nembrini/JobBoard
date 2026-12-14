"""Riconoscere un luogo comunque lo scriva la fonte.

Il filtro sulla città confrontava due stringhe per uguaglianza, e "Milano MI",
"Milan, Italy", "Lanza, Milano" e "Lombardia" risultavano tutte diverse da
"Milano": 150 annunci buoni scartati in tre mesi e mezzo. Qui il confronto è per
parola e sull'intero testo del luogo, e un paese o una regione da soli valgono
come città **non dichiarata**, non come una città diversa.
"""

from __future__ import annotations

import re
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

#: Come altre lingue scrivono le città italiane più frequenti negli annunci.
_ALIAS = {
    "milan": "milano", "mailand": "milano", "rome": "roma", "rom": "roma",
    "turin": "torino", "naples": "napoli", "florence": "firenze", "genoa": "genova",
    "venice": "venezia", "padua": "padova",
}  # fmt: skip

#: Comuni della città metropolitana di Milano. Servono per "Assago" scritto da
#: solo: con la provincia accanto basta la parola "Milano". Monza e Brianza
#: resta fuori per scelta di Filippo.
_COMUNI_MILANO = frozenset((
    "abbiategrasso", "albairate", "arconate", "arese", "arluno", "assago", "baranzate",
    "bareggio", "basiano", "basiglio", "bellinzago lombardo", "bernate ticino", "besate",
    "binasco", "boffalora sopra ticino", "bollate", "bresso", "bubbiano", "buccinasco",
    "buscate", "bussero", "busto garolfo", "calvignasco", "cambiago", "canegrate", "carpiano",
    "carugate", "casarile", "casorezzo", "cassano d'adda", "cassina de' pecchi",
    "cassina de pecchi", "cassinetta di lugagnano", "castano primo",
    "cernusco sul naviglio", "cerro al lambro", "cerro maggiore", "cesano boscone", "cesate",
    "cinisello balsamo", "cisliano", "cologno monzese", "colturano", "corbetta", "cormano",
    "cornaredo", "corsico", "cuggiono", "cusago", "cusano milanino", "dairago", "dresano",
    "gaggiano", "garbagnate milanese", "gessate", "gorgonzola", "grezzago", "gudo visconti",
    "inveruno", "inzago", "lacchiarella", "lainate", "legnano", "liscate", "locate di triulzi",
    "magenta", "magnago", "marcallo con casone", "masate", "mediglia", "melegnano", "melzo",
    "mesero", "morimondo", "motta visconti", "nerviano", "nosate", "novate milanese",
    "noviglio", "opera", "ossona", "ozzero", "paderno dugnano", "pantigliate", "parabiago",
    "paullo", "pero",
    "peschiera borromeo", "pessano con bornago", "pieve emanuele", "pioltello",
    "pogliano milanese", "pozzo d'adda", "pozzuolo martesana", "pregnana milanese", "rescaldina",
    "rho", "robecchetto con induno", "robecco sul naviglio", "rodano", "rosate", "rozzano",
    "san colombano al lambro", "san donato milanese", "san giorgio su legnano",
    "san giuliano milanese", "san vittore olona", "san zenone al lambro",
    "santo stefano ticino", "sedriano", "segrate", "senago", "sesto san giovanni", "settala",
    "settimo milanese", "solaro", "trezzano rosa", "trezzano sul naviglio", "trezzo sull'adda",
    "tribiano", "truccazzano", "turbigo", "vanzaghello", "vanzago", "vaprio d'adda",
    "vermezzo con zelo", "vernate", "vignate", "villa cortese", "vimodrone", "vittuone",
    "vizzolo predabissi", "zibido san giacomo",
    # Come si abbreviano negli annunci.
    "cinisello", "cernusco", "cernusco s n", "san donato", "sesto s giovanni", "trezzano s n",
))  # fmt: skip

#: Luoghi che contengono la parola "Milano" e non sono Milano: la riviera
#: romagnola e le strade di altre città ("Via Milano 12, Torino").
_FALSI_MILANO = re.compile(
    r"\bmilano marittima\b|\b(?:via|viale|corso|piazza|piazzale|largo) milano\b"
)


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


# ponytail: la provincia è nota solo per Milano. Per un'altra città preferita
# vale il solo nome: se Filippo si trasferisce, aggiungere qui i suoi comuni.
def in_home_area(home_city: str, country: str | None, *testi: str | None) -> bool:
    """``True`` se uno dei testi nomina la città preferita o la sua provincia."""
    casa = city_key(home_city)
    if not casa:
        return False
    nomi = _nomi_di_casa(casa)

    for testo in testi:
        # Il trattino qui separa: "Milano-Bicocca", "Torino-Milano". La lineetta
        # va tolta prima, perché la normalizzazione ASCII fonderebbe le due parole.
        testo = re.sub(r"[-\u2013\u2014]", " - ", testo or "")
        chiave = normalize_key(testo)
        if casa == "milano":
            chiave = _FALSI_MILANO.sub(" ", chiave)
            # "Assago MI". La sigla conta solo in maiuscolo e in Italia: MI è
            # anche il Michigan.
            if country == "IT" and re.search(r"\bMI\b", testo):
                return True
            # Il comune deve essere il pezzo intero: cercato come parola,
            # "Magnago" prendeva "Cassano Magnago", che è in provincia di Varese.
            pezzi = re.split(r"[,;()]|\s-\s", testo)
            if any(normalize_key(p) in _COMUNI_MILANO for p in pezzi):
                return True
        if nomi.search(chiave):
            return True
    return False


@lru_cache(maxsize=8)
def _nomi_di_casa(casa: str) -> re.Pattern[str]:
    nomi = {casa, *(alias for alias, vera in _ALIAS.items() if vera == casa)}
    if casa == "milano":
        nomi.add("milanese")  # "Hinterland milanese", "S. Donato Milanese"
    return re.compile(rf"(?<![\w'-])(?:{'|'.join(map(re.escape, sorted(nomi)))})(?![\w'-])")


def display_city(city: str) -> str:
    """Il nome italiano di una città italiana: in tabella "Milan" e "Milano" si confondono."""
    vera = _ALIAS.get(normalize_key(city))
    return vera.capitalize() if vera else city


def home_region(home_city: str) -> str | None:
    return "Lombardia" if city_key(home_city) == "milano" else None
