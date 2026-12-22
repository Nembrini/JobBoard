"""Il validatore anti-invenzione: la Fase 6.2.

Il prompt chiede al modello di non inventare. Questo modulo lo **verifica**, e
una violazione blocca il render invece di produrre un PDF da rileggere. E' la
differenza fra un sistema che genera CV e uno di cui ci si puo' fidare abbastanza
da spedirli: senza, ogni documento andrebbe riletto riga per riga contro
l'originale, che e' esattamente il lavoro che il sistema doveva togliere.

**Sei regole, tutte deterministiche.**

1. *Ogni frase ha una fonte.* Ogni bullet dichiara il ``source_id`` del bullet del
   profilo da cui viene, e quell'id deve esistere e appartenere all'esperienza
   sotto cui e' stato messo. Un bullet giusto sotto il datore di lavoro sbagliato
   e' comunque un'affermazione falsa.
2. *Le cifre non si inventano.* Ogni numero del testo generato deve comparire nel
   testo di partenza, in cifre o a lettere, e misurare la stessa cosa: un "20%"
   non viene da "venti minuti". Valgono come numeri anche "millions of users" e
   "doubling", e gli anni di esperienza si calcolano dai periodi. E' la regola
   che conta di piu': un numero falso su un CV e' l'unico errore che in un
   colloquio non si recupera, e "ridotto del 40%" e' esattamente il tipo di frase
   che un modello scrive quando la fonte dice solo "ridotto".
3. *Le competenze si dichiarano solo se dichiarate.* Ogni voce di ``skills`` deve
   risalire al profilo.
4. *``additional_info`` segue le stesse regole 1 e 2, contro un'altra fonte.* Ogni
   voce dichiara il ``source_id`` di una voce del pool di informazioni applicante
   (``jobboard.schemas.applicant_info``), e le sue cifre devono comparire nel
   testo di quella voce. E' la stessa identita' di controllo del bullet, applicata
   a un materiale che non e' nel ``MasterProfile``: separarla dalla regola 1
   invece di farla convivere con ``per_esperienza`` tiene distinti due elenchi che
   nel dominio sono gia' due cose diverse.
5. *Le tecnologie dell'annuncio non si prendono in prestito.* Una tecnologia che
   l'annuncio chiede e il profilo non cita non puo' comparire in nessun testo del
   CV, qualunque fonte dichiari.
6. *La carriera non sparisce.* Se il profilo ha esperienze, il CV ne porta almeno
   una: un documento senza e' formalmente vero e non si puo' spedire.

**Un id e' un'affermazione, non una prova.** Il modello puo' scrivere qualunque
cosa e attribuirla a ``acme-be-1``: e' per questo che la regola 2 guarda il
contenuto e non si ferma alla provenienza dichiarata.

**Cosa questo modulo non fa.** Non giudica se il CV e' buono, non conta le parole
del summary, non verifica che le keyword siano cinque. Quelle sono questioni di
forma, le sistema il template o il loop di fit; qui si risponde a una domanda
sola — *c'e' dentro qualcosa che non e' vero?* — e ogni regola in piu' che non
risponda a quella domanda e' un'occasione di bloccare un CV corretto.

**Cosa non sa vedere.** Cio' che non e' ne' un numero ne' una tecnologia
dell'annuncio: un ruolo gonfiato ("led the team"), un risultato senza cifre
("significantly faster"), una tecnologia che l'annuncio non elenca, un concetto che
non e' un nome proprio ("project management", vedi ``_CONCETTI``). E un numero vero
attaccato al nome sbagliato: da "tre fornitori" passa "three clients".
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from typing import NamedTuple

from ..schemas import ApplicantInfoBank, MasterProfile
from ..schemas.profile import Bullet, Experience
from .tailor import TailoredCV, TailoredSkill

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Violazione:
    """Una affermazione del CV generato che il profilo non sostiene."""

    regola: str
    #: Dove si trova, in forma leggibile: ``experience[acme-be].bullet[2]``.
    dove: str
    dettaglio: str

    def __str__(self) -> str:
        return f"{self.dove}: {self.dettaglio}"


# --- regola 6: la carriera non sparisce ---------------------------------------


def _verifica_presenza(cv: TailoredCV, profile: MasterProfile) -> list[Violazione]:
    # Vale per la prima generazione come per una compressione: lo schema lascia
    # `experience` vuoto per difetto, e tagliare tutto "accorcia" benissimo.
    if cv.experience or not profile.experiences:
        return []
    ids = ", ".join(e.id for e in profile.experiences)
    return [
        Violazione(
            "esperienze-mancanti",
            "experience",
            f"il CV non riporta nessuna esperienza; nel profilo ci sono: {ids}",
        )
    ]


# --- regola 1: ogni frase ha una fonte ----------------------------------------


def _verifica_provenienza(cv: TailoredCV, profile: MasterProfile) -> list[Violazione]:
    per_esperienza = {e.id: {b.id for b in e.bullets} for e in profile.experiences}
    violazioni: list[Violazione] = []

    for esperienza in cv.experience:
        attesi = per_esperienza.get(esperienza.id)
        if attesi is None:
            violazioni.append(
                Violazione(
                    "esperienza-inesistente",
                    f"experience[{esperienza.id}]",
                    f"nel profilo non esiste un'esperienza con id {esperienza.id!r}",
                )
            )
            continue

        for indice, bullet in enumerate(esperienza.bullets):
            if bullet.source_id in attesi:
                continue
            # Distinguere i due casi non e' pedanteria: "id inesistente" e' un
            # errore di trascrizione del modello, "bullet di un'altra esperienza"
            # e' un'affermazione attribuita al datore di lavoro sbagliato. Il
            # secondo e' molto piu' grave e il messaggio deve dirlo.
            altrove = any(bullet.source_id in ids for ids in per_esperienza.values())
            violazioni.append(
                Violazione(
                    "bullet-di-un-altra-esperienza" if altrove else "bullet-inesistente",
                    f"experience[{esperienza.id}].bullet[{indice}]",
                    (
                        f"il bullet {bullet.source_id!r} appartiene a un'altra esperienza"
                        if altrove
                        else f"nel profilo non esiste un bullet con id {bullet.source_id!r}"
                    ),
                )
            )

    return violazioni


# --- regola 2: le cifre non si inventano --------------------------------------


def _elenco(parole: str) -> tuple[str, ...]:
    """Un vocabolario scritto su una riga: uno per riga sarebbero trecento righe."""
    return tuple(parole.split())


#: Che cosa misura un numero. Le unita' di tempo hanno per tipo il loro nome.
_PERCENTO = "%"
_VOLTE = "x"
_ALTRO = "altro"


class Quantita(NamedTuple):
    """Un numero trovato in un testo, con quello che misura.

    Il tipo serve perche' il valore da solo non basta: "20%" si giustificava con
    "venti minuti", "9 years" col mese di settembre. Si confrontano pero' solo
    percentuali, fattori e unita' di tempo, che sono elenchi chiusi. Il nome che
    segue ("clienti", "customers") no: confrontarlo vorrebbe dire tradurlo.
    """

    valore: float
    tipi: frozenset[str]
    #: Com'e' scritta, per dire al modello che cosa togliere.
    parola: str
    #: Posizione fra i token, per riconoscere gli intervalli ("da 40 a 80%").
    inizio: int = 0
    fine: int = 0
    #: "milioni di utenti": un ordine di grandezza, non un valore.
    vago: bool = False
    #: "5+ years", "oltre 5 anni".
    almeno: bool = False
    quasi: bool = False
    #: Un articolo, o "in coppia": nella fonte vale, nel CV non e' un numero.
    articolo: bool = False


_SCALE: dict[str, float] = {
    **dict.fromkeys(("k", "mila", "mille", "mil", "thousand", "thousands", "tausend"), 1e3),
    **dict.fromkeys(("m", "mn", "mln", "mio", "milione", "milioni", "million", "millions"), 1e6),
    **dict.fromkeys(("millionen", "millon", "millones"), 1e6),
    **dict.fromkeys(("b", "bn", "mrd", "mld", "miliardo", "miliardi", "billion", "billions"), 1e9),
    **dict.fromkeys(("milliard", "milliards", "milliarde", "milliarden"), 1e9),
    **dict.fromkeys(("dozen", "dozzina", "docena", "douzaine", "dutzend"), 12),
    **dict.fromkeys(("decina", "decena", "dizaine"), 10),
    **dict.fromkeys(("centinaio", "centenar", "centaine"), 100),
    **dict.fromkeys(("migliaio", "millar", "millier"), 1e3),
}
#: "A decade of experience": dieci, e sono anni.
_DECENNI = frozenset(
    _elenco(
        "decade decades decennio decenni jahrzehnt jahrzehnte decennie decennies decada decadas"
    )
)
_SCALE.update(dict.fromkeys(_DECENNI, 10))

_CENTO = frozenset({"cento", "cent", "cents", "hundred", "hundert", "cien", "ciento"})
#: Moltiplicano solo un numero gia' letto: da sole sono un'altra cosa ("50 cents",
#: "plan b", il nome Mila).
_SOLO_DOPO_UN_NUMERO = frozenset(_elenco("k m mn mln mio b bn mrd mld mila cents"))

#: Ordini di grandezza, quando davanti non c'e' un numero ("40 milioni").
_VAGHI: dict[str, float] = {
    **dict.fromkeys(("tens", "dozens", "decine", "dozzine", "decenas", "docenas"), 10),
    **dict.fromkeys(("dizaines", "douzaines", "dutzende", "dutzenden"), 10),
    **dict.fromkeys(("hundreds", "centinaia", "hunderte", "hunderten"), 100),
    **dict.fromkeys(("cientos", "centenares", "centaines"), 100),
    **dict.fromkeys(("thousands", "migliaia", "tausende", "tausenden", "millares"), 1e3),
    "milliers": 1e3,
    **dict.fromkeys(("zehntausende", "zehntausenden"), 1e4),
    **dict.fromkeys(("hunderttausende", "hunderttausenden"), 1e5),
    **dict.fromkeys(("millions", "milioni", "millionen", "millones"), 1e6),
    **dict.fromkeys(("billions", "miliardi", "milliarden", "milliards"), 1e9),
}

_TEMPO: dict[str, str] = {
    parola: tipo
    for tipo, parole in {
        "anni": "anno anni year years yr yrs jahr jahre jahren ano anos an ans annee annees",
        "mesi": "mese mesi month months monat monate monaten mes meses mois",
        "settimane": "settimana settimane week weeks woche wochen semana semanas semaine semaines",
        "giorni": "giorno giorni gg day days tag tage tagen dia dias jour jours",
        "ore": "ora ore hour hours hr hrs h stunde stunden std hora horas heure heures",
        "minuti": "minuto minuti minute minutes min mins minuten minutos",
        "secondi": (
            "secondo secondi second seconds sec secs s sekunde sekunden segundo segundos "
            "seconde secondes"
        ),
        "millisecondi": "ms millisecondi millisecond milliseconds millisekunden milisegundos",
    }.items()
    for parola in parole.split()
}

_ARTICOLI = frozenset(_elenco("un uno una one ein eine einen einem einer une a an"))
#: "3 days a month" e "un secondo servizio" non contano niente, neanche davanti a
#: un'unita' di tempo; "in one week" e "in una settimana" si'.
_ARTICOLI_INGLESI = frozenset({"a", "an"})
_ANCHE_ORDINALI = frozenset({"secondo", "second", "segundo", "seconde"})

_PAROLE_VOLTE = frozenset(_elenco("x volte times fois veces mal"))
#: "3 volte a settimana" e' una frequenza, non un fattore.
_FREQUENZA = frozenset(
    _elenco("a al all alla per ogni each every par pro por am im in an la daily weekly monthly")
)
_DI = frozenset({"of", "di", "de", "von"})
#: Lavorare "in coppia" sono due persone, una "coppia chiave-valore" no.
_IN_DUE = frozenset({("in", "coppia"), ("in", "pairs"), ("pair", "programming")})

_VERSO = frozenset(_elenco("a ad al all alla alle ai to bis auf hasta au aux"))
_CONNETTIVI = _VERSO | frozenset(
    ("e", "ed", "o", "and", "or", "und", "oder", "y", "et", "ou", "zu", "the", "over", "oltre", ",")
)

_ALMENO = frozenset(
    (
        *("over", "oltre", "almeno", "uber", "mindestens", "more than", "at least", "piu di"),
        *("mehr als", "mas de", "al menos", "plus de", "au moins"),
    )
)
_QUASI = frozenset(_elenco("almost nearly quasi fast casi presque"))

#: Verbi che sono una quantita': "doubling throughput" non ha cifre, ma e' un
#: numero quanto "+100%". "Duplicado" manca apposta: in un CV sono dati duplicati.
_FATTORI: tuple[tuple[re.Pattern[str], float], ...] = (
    (
        re.compile(
            r"doubl(?:e|ed|es|er|ing|ant)|raddoppi\w+|verdoppel\w+|duplicando|duplico"
            r"|dobl(?:ado|ando|ar)"
        ),
        2,
    ),
    (re.compile(r"halv(?:e|ed|es|ing)|dimezz\w+|halbier\w+|halfte|mitad|moitie"), 0.5),
    (re.compile(r"tripl(?:e|ed|es|er|ing|ant|ic\w+)|verdreifach\w+"), 3),
    (re.compile(r"quadrupl\w+|cuadruplic\w+|vervierfach\w+"), 4),
    (re.compile(r"decupl\w+"), 10),
)

_UNITA_IT = _elenco(
    "zero uno due tre quattro cinque sei sette otto nove dieci undici dodici tredici "
    "quattordici quindici sedici diciassette diciotto diciannove"
)
_DECINE_IT = _elenco("venti trenta quaranta cinquanta sessanta settanta ottanta novanta")
_UNITA_DE = _elenco(
    "null ein zwei drei vier funf sechs sieben acht neun zehn elf zwolf dreizehn vierzehn "
    "funfzehn sechzehn siebzehn achtzehn neunzehn"
)
_DECINE_DE = _elenco("zwanzig dreissig vierzig funfzig sechzig siebzig achtzig neunzig")
_UNITA_EN = _elenco(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen"
)
_DECINE_EN = _elenco("twenty thirty forty fifty sixty seventy eighty ninety")
#: "Once", undici, manca apposta: in un CV inglese e' l'avverbio.
_ALTRE_PAROLE: dict[str, float] = {
    **{"cero": 0, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8},
    **{"nueve": 9, "diez": 10, "doce": 12, "trece": 13, "catorce": 14, "quince": 15},
    **{"dieciseis": 16, "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20},
    **{"veintiuno": 21, "veintiun": 21, "veintidos": 22, "veintitres": 23, "veinticuatro": 24},
    **{"veinticinco": 25, "veintiseis": 26, "veintisiete": 27, "veintiocho": 28},
    **{"veintinueve": 29, "treinta": 30, "cuarenta": 40, "cincuenta": 50, "sesenta": 60},
    **{"setenta": 70, "ochenta": 80, "noventa": 90},
    **{"doscientos": 200, "trescientos": 300, "cuatrocientos": 400, "quinientos": 500},
    **{"seiscientos": 600, "setecientos": 700, "ochocientos": 800, "novecientos": 900},
    **{"doscientas": 200, "trescientas": 300, "cuatrocientas": 400, "quinientas": 500},
    **{"seiscientas": 600, "setecientas": 700, "ochocientas": 800, "novecientas": 900},
    **{"deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "six": 6, "sept": 7, "huit": 8, "neuf": 9},
    **{"dix": 10, "onze": 11, "douze": 12, "treize": 13, "quatorze": 14, "quinze": 15, "seize": 16},
    **{"vingt": 20, "trente": 30, "quarante": 40, "cinquante": 50, "soixante": 60},
    **{"septante": 70, "quatrevingt": 80, "huitante": 80, "nonante": 90},
}


def _numeri_a_parole() -> dict[str, float]:
    """Il vocabolario dei numeri scritti a lettere, nelle cinque lingue del CV.

    Serve perche' i due lati del confronto parlano lingue diverse. Il
    ``MasterProfile`` conserva il CV **come e' scritto**, e i CV italiani
    scrivono "da sei ore a venti minuti", "quaranta milioni di righe", "dal
    quaranta all'ottanta percento". Il CV generato usa le cifre, perche' e'
    quello che si fa in un CV moderno e quello che il prompt chiede.

    Senza questa tabella ogni riscrittura corretta risulterebbe un'invenzione:
    "80%" non compare da nessuna parte in "all'ottanta percento". Sarebbe il modo
    piu' rapido di rendere il validatore inutile — perche' un validatore che
    blocca i CV giusti viene spento. Vale anche al contrario: una parola che manca
    qui e' un'invenzione che passa, "trente pour cent" compreso.

    Italiano e tedesco scrivono attaccati tutti i numeri sotto il mille, quindi si
    generano; le altre lingue li compongono a parole, e a sommarle e' ``_leggi``.
    """
    vocabolario = dict(_ALTRE_PAROLE)
    vocabolario |= {p: float(v) for v, p in enumerate(_UNITA_EN)}
    vocabolario |= {p: 20.0 + 10 * i for i, p in enumerate(_DECINE_EN)}

    for n in range(1, 1000):
        centinaia, resto = divmod(n, 100)
        decina, unita = divmod(resto, 10)

        if resto < 20:
            italiano = _UNITA_IT[resto] if resto else ""
            tedesco = _UNITA_DE[resto] if resto else ""
        else:
            italiano = _DECINE_IT[decina - 2]
            tedesco = _DECINE_DE[decina - 2]
            if unita:
                # Davanti a "uno" e "otto" la decina perde la vocale finale.
                radice = italiano[:-1] if unita in (1, 8) else italiano
                italiano = radice + _UNITA_IT[unita]
                tedesco = f"{_UNITA_DE[unita]}und{tedesco}"
        if centinaia:
            italiano = (_UNITA_IT[centinaia] if centinaia > 1 else "") + "cento" + italiano
            # "Centoottanta" e "centottanta" si scrivono entrambi.
            vocabolario[italiano.replace("centoo", "cento")] = float(n)
            if centinaia == 1:
                vocabolario[f"hundert{tedesco}"] = float(n)
            tedesco = f"{_UNITA_DE[centinaia]}hundert{tedesco}"
        vocabolario[italiano] = vocabolario[tedesco] = float(n)

    # "Una ventina di clienti", come "una decina".
    for decina, parola in enumerate(_DECINE_IT, start=2):
        vocabolario[f"{parola[:-1]}ina"] = 10.0 * decina
    vocabolario["quindicina"] = 15.0

    # Da soli sono articoli: li tratta chi legge, guardando che cosa segue.
    for articolo in _ARTICOLI & vocabolario.keys():
        del vocabolario[articolo]
    return vocabolario


_PAROLE_NUMERO = _numeri_a_parole()

_FATTORI_ATTACCATI = (
    "two|three|four|five|six|seven|eight|nine|ten|hundred"
    "|zwei|drei|vier|funf|sechs|sieben|acht|neun|zehn|hundert"
)
#: Dopo "un terzo" e "un quarto" italiani: senza, "un terzo servizio" sarebbe il 33%.
_FRAZIONE = r"\b(?=\s*(?:$|[.,;:)]|(?:di|del|dei|dell|della|delle|degli|der|des|de|of)\b))"
#: Riscritture prima di dividere in parole: le locuzioni che valgono come un segno
#: solo, e quelle che contengono una parola-numero senza essere un numero.
_LOCUZIONI: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(schema), con)
    for schema, con in (
        # In "dal 40 all'80 per cento" non c'e' nessun cento. Senza, una
        # percentuale a parole introduce un 100 che la fonte non ha, e il CV viene
        # bloccato per un'invenzione che non esiste.
        (r"\b(?:per|pour|por) ?(?:cento|cent|ciento)\b", " % "),
        (r"\b(?:prozent(?:punkten?)?|pct|pp|percentage points?|punti percentuali)\b", " % "),
        (r"\bpuntos porcentuales\b", " % "),
        (r"\b(?:per|pro) mille\b", " permille "),
        # Parole che sono numeri solo in un'altra lingua, o solo fuori di qui.
        (r"\bdue (?=to\b|diligence\b|dates?\b)", " "),
        (r"\bsept\.? (?=\d)", " "),
        (r"\bzero[- ](?=downtime|trust|day)|\b(?:da|from) zero\b", " "),
        (r"\bdouble(?=[- ](?:entry|opt|check|click|sided|blind|byte))", " "),
        # Composti che cambiano valore letti a pezzi.
        (r"\b(?:multi|pluri)[- ]?mil+ion\w*", " millions "),
        (r"\b(?:half a million|mezzo milione|medio millon|halbe million)\b", " 500 k "),
        (r"\b(?:half a dozen|mezza dozzina)\b", " 6 "),
        (r"\bquatre[- ]vingts?\b", " quatrevingt "),
        (r"\bmiles (?=de\b)", " migliaia "),
        # "H24" sembra una sigla con dentro una cifra, come EC2.
        (r"\bh24\b", " 24 ore "),
        # Un "2" che e' una versione, come in "OAuth2".
        (r"\boauth[ -]?2(?:\.0)?\b", " oauth2 "),
        # Quantita' che non sembrano numeri. "A third service" non e' una frazione,
        # e "un tiers" si', "les tiers" no.
        (r"\b(?:a couple of|un paio di|un par de|une paire de)\b", " 2 "),
        (
            rf"\b(?:two[- ]thirds|due terzi|zwei drittel|deux tiers|dos tercios){_FRAZIONE}",
            " 67 % ",
        ),
        (r"\bthree[- ]quarters\b|\btre quarti\b", " 75 % "),
        (rf"\bby (?:a|one) third\b|\b(?:a|one) third of\b|\bun terzo{_FRAZIONE}", " 33 % "),
        (r"\bdrittel\b|\bun tiers\b|\bun tercio\b", " 33 % "),
        (rf"\bby (?:a|one) quarter\b|\b(?:a|one) quarter of\b|\bun quarto{_FRAZIONE}", " 25 % "),
        (r"\bviertel\b|\bun quart\b|\bun cuarto\b", " 25 % "),
        # Fattori.
        (r"\b(?:il|al|del) doppio\b|\bdas doppelte\b|\ble double\b|\bel doble\b", " raddoppio "),
        (r"\ban? orders? of magnitude\b|\bun ordine di grandezza\b", " 10 volte "),
        (r"\btwice\b", " two volte "),
        (rf"\b({_FATTORI_ATTACCATI})(?:fold|fach|mal)(?:e[nrs]?)?\b", r" \1 volte "),
        (r"\b(\d+)[- ]?(?:fold|fach(?:e[nrs]?)?)\b", r" \1 volte "),
        (r"\bx(\d+)\b", r" \1 volte "),
        (r"\b(?:by|in) half\b", " halved "),
        (r"(?<!first )(?<!second )\bhalf (?=(?:the|of|its|their|as) )", " halved "),
        # "EUR40k" e' una cifra, non una sigla come "EC2".
        (r"\b(eur|usd|gbp|chf)(?=\d)", r"\1 "),
        # Migliaia separate da spazio o apostrofo: "40 000", "40'000".
        (r"(?<![\w.,])(\d{1,3})[ '\u2019](?=\d{3}(?!\d))", r"\1"),
        (r"(?<=\d)[ '\u2019](?=000(?!\d))", ""),
    )
)

#: Le sigle con dentro una cifra (EC2, S3, HTML5, B2) sono un token solo, e non un
#: numero: bloccavano ogni CV che nominasse un servizio AWS.
_TOKEN = re.compile(r"[a-z]+\d\w*|\d+(?:[.,]\d+)*|[a-z]+|[%+,]|[.;:()!?\n]")


def _senza_accenti(testo: str) -> str:
    scomposto = unicodedata.normalize("NFKD", testo)
    return "".join(c for c in scomposto if not unicodedata.combining(c))


def _in_token(testo: str) -> list[str]:
    # Prima di perdere maiuscole e accenti: "DoS" non e' "dos", "très" non e'
    # "tres", e "metà" non e' ne' Meta ne' una meta.
    testo = re.sub(r"\bD[oO]S\b", " ", unicodedata.normalize("NFC", testo)).casefold()
    testo = re.sub(r"\bmet(?:à|a')", " dimezzato ", testo)
    testo = _senza_accenti(re.sub(r"\btrès\b", " ", testo))
    for schema, con in _LOCUZIONI:
        testo = schema.sub(con, testo)
    return _TOKEN.findall(testo)


def _valore_cifre(grezzo: str) -> float:
    """Interpreta un gruppo di cifre con separatori.

    La regola: un separatore seguito da **esattamente tre** cifre e' migliaia,
    altrimenti e' un decimale. Copre "1.000" e "1,000" come mille, "1,5" e "1.5"
    come uno virgola cinque, "1.234.567" come un milione e rotti. Non copre
    "1,500" inteso come uno virgola cinquecento, che in un CV non si scrive.
    """
    pezzi = re.split(r"[.,]", grezzo)
    if all(len(p) == 3 for p in pezzi[1:]):
        return float("".join(pezzi))
    return float(f"{''.join(pezzi[:-1])}.{pezzi[-1]}")


def _valore_parola(parola: str) -> float | None:
    """Il valore di una parola-numero, comprese quelle attaccate: "duemilacinquecento"."""
    if parola in _PAROLE_NUMERO:
        return _PAROLE_NUMERO[parola]
    for mille in ("mila", "mille", "tausend"):
        prima, trovato, dopo = parola.partition(mille)
        if not trovato or not (prima or dopo):
            continue
        migliaia = 1.0 if prima in ("", "ein") else _PAROLE_NUMERO.get(prima)
        resto = _PAROLE_NUMERO.get(dopo) if dopo else 0.0
        if migliaia is not None and resto is not None:
            return migliaia * 1000 + resto
    return None


def _si_somma(gruppo: float | None, totale: float, valore: float, parola: str) -> bool:
    """Se una parola-numero continua quella di prima: "twenty five", "cent vingt"."""
    if gruppo is None:
        return not totale or valore < 1000
    if not 1 <= valore < 100:
        return False
    resto = gruppo % 100
    return (
        (resto == 0 and gruppo >= 100)
        or (resto >= 20 and resto % 10 == 0 and valore < 10)
        # Il francese conta sopra il sessanta e l'ottanta: soixante-quinze, 75.
        or (resto in (60, 80) and valore < 20)
        or (resto in (10, 70, 90) and parola in ("sept", "huit", "neuf"))
    )


def _leggi(token: list[str], inizio: int) -> tuple[float, int] | None:
    """Il numero che comincia a ``inizio``, con la posizione del token successivo.

    Un moltiplicatore cambia il valore, non lo affianca: "40 milioni" e'
    40_000_000, e registrare anche 40 lascerebbe passare un "40" inventato solo
    perche' altrove si parlava di quaranta milioni.
    """
    i = inizio
    if token[i] in _ARTICOLI:
        # "Un milione", "a hundred": l'articolo fa parte del numero.
        i += 1
        if i == len(token) or not (token[i] in _SCALE or token[i] in _CENTO):
            return None
    primo = i
    totale, gruppo = 0.0, None
    in_cifre = token[i][0].isdigit()
    if in_cifre:
        gruppo = _valore_cifre(token[i])
        i += 1

    while i < len(token):
        t = token[i]
        if t in _SOLO_DOPO_UN_NUMERO and gruppo is None:
            break
        if t in _SCALE:
            if gruppo is None and totale:
                break
            totale += (1 if gruppo is None else gruppo) * _SCALE[t]
            gruppo = None
        elif in_cifre:
            break
        elif t in _CENTO:
            if gruppo is not None and not 1 <= gruppo < 100:
                break
            gruppo = 100 * (gruppo or 1)
        elif (valore := _valore_parola(t)) is not None:
            if not _si_somma(gruppo, totale, valore, t):
                break
            gruppo = (gruppo or 0) + valore
        elif gruppo and gruppo % 100 >= 20 and gruppo % 10 == 0 and t in _ARTICOLI:
            # "Twenty one", "vingt et un", ma non "venti una".
            if t != "one" and token[i - 1] not in ("et", "y"):
                break
            gruppo += 1
        elif i + 1 < len(token) and (
            (t == "and" and ((gruppo is None and totale) or (gruppo and gruppo % 100 == 0)))
            or (t in ("et", "y") and gruppo and gruppo >= 20 and gruppo % 10 == 0)
        ):
            # "Two hundred and fifty", "cuarenta y cinco": la congiunzione sta
            # dentro il numero solo se quello che segue lo continua.
            seguente = _valore_parola(token[i + 1])
            if not (
                (t != "and" and token[i + 1] in _ARTICOLI)
                or (seguente is not None and _si_somma(gruppo, totale, seguente, token[i + 1]))
            ):
                break
        else:
            break
        i += 1

    if i == primo:
        return None
    return round(totale + (gruppo or 0), 6), i


def _e_mezzo(token: list[str], i: int) -> tuple[float, int]:
    """La meta' in piu' di "un milione e mezzo" e "two and a half years".

    Vale mezza unita' dell'ultima parola letta: mezzo milione, mezzo anno.
    """
    for coda in (["e", "mezzo"], ["e", "mezza"], ["and", "a", "half"]):
        if token[i : i + len(coda)] == coda:
            return 0.5 * _SCALE.get(token[i - 1], 1), i + len(coda)
    return 0.0, i


def _tipo(token: list[str], i: int) -> tuple[frozenset[str], int]:
    """Che cosa misura il numero che finisce prima di ``i``."""
    if token[i - 1] in _DECENNI:
        return frozenset({"anni"}), i
    t, dopo = [*token[i : i + 2], "", ""][:2]
    if t == "%":
        return frozenset({_PERCENTO}), i + 1
    if t in _PAROLE_VOLTE:
        frequenza = dopo in _FREQUENZA or dopo[:1].isdigit()
        return frozenset({_ALTRO if frequenza else _VOLTE}), i + 1
    if t in _TEMPO:
        return frozenset({_TEMPO[t]}), i + 1
    if t.isalpha() and t not in _CONNETTIVI | _FREQUENZA and dopo in _TEMPO:
        # "20 working days": probabile, non certo ("3 deploy ore 9").
        return frozenset({_TEMPO[dopo], _ALTRO}), i
    return frozenset({_ALTRO}), i


def _quantita(testo: str) -> list[Quantita]:
    """Tutte le quantita' del testo, in cifre o a lettere, nelle cinque lingue."""
    token = _in_token(testo)
    trovate: list[Quantita] = []
    i = 0

    while i < len(token):
        t = token[i]
        nuova: Quantita | None = None

        if t in _VAGHI:
            valore, fine = _VAGHI[t], i + 1
            # "Centinaia di migliaia".
            if token[fine : fine + 1] and token[fine] in _DI:
                seguente = token[fine + 1] if fine + 1 < len(token) else ""
                if seguente in _VAGHI:
                    valore, fine = valore * _VAGHI[seguente], fine + 2
            # "Centinaia di ore": l'unita' sta dopo la preposizione.
            misura = next((p for p in token[fine : fine + 2] if p not in _DI), "")
            tipo = _TEMPO.get(misura, _ALTRO)
            nuova = Quantita(valore, frozenset({tipo}), "", i, fine, vago=True)
        elif fattore := next((f for schema, f in _FATTORI if schema.fullmatch(t)), None):
            nuova = Quantita(fattore, frozenset({_VOLTE}), "", i, i + 1)
        elif letto := _leggi(token, i):
            valore, fine = letto
            almeno = token[fine : fine + 1] == ["+"]
            mezzo, fine = _e_mezzo(token, fine + almeno)
            tipi, fine = _tipo(token, fine)
            if not mezzo:
                mezzo, fine = _e_mezzo(token, fine)
            valore += mezzo
            prima = token[i - 1] if i else ""
            almeno = almeno or prima in _ALMENO or " ".join(token[max(0, i - 2) : i]) in _ALMENO
            nuova = Quantita(valore, tipi, "", i, fine, almeno=almeno, quasi=prima in _QUASI)
        elif tuple(token[i : i + 2]) in _IN_DUE:
            nuova = Quantita(2, frozenset({_ALTRO}), "", i, i + 2, articolo=True)
        elif t in _ARTICOLI and (
            t not in _ARTICOLI_INGLESI or (token[i + 1 : i + 2] and token[i + 1] in _TEMPO)
        ):
            # "A" senza un'unita' dopo e' quasi sempre la preposizione italiana, e
            # presa per un numero spezzerebbe l'intervallo "da sei a quattro ore".
            unita = token[i + 1] if i + 1 < len(token) else ""
            conta = unita in _TEMPO and t not in _ARTICOLI_INGLESI and unita not in _ANCHE_ORDINALI
            tipo = _TEMPO.get(unita, _ALTRO)
            mezzo, fine = _e_mezzo(token, i + 2 if unita in _TEMPO else i + 1)
            nuova = Quantita(1 + mezzo, frozenset({tipo}), "", i, fine, articolo=not conta)

        if nuova is None:
            i += 1
            continue
        parola = " ".join(token[nuova.inizio : nuova.fine])
        trovate.append(nuova._replace(parola=parola.replace(" %", "%").replace(" +", "+")))
        i = nuova.fine

    # L'unita' di un intervallo si scrive una volta sola, in fondo: in "dal 40
    # all'80%" anche 40 e' una percentuale. Puo' esserlo, non lo e' di sicuro.
    for n in range(len(trovate) - 2, -1, -1):
        questa, seguente_q = trovate[n], trovate[n + 1]
        in_mezzo = token[questa.fine : seguente_q.inizio]
        if (
            questa.tipi == {_ALTRO}
            and not questa.articolo
            and len(in_mezzo) <= 3
            and _CONNETTIVI.issuperset(in_mezzo)
        ):
            trovate[n] = questa._replace(tipi=questa.tipi | seguente_q.tipi)

    # Il rapporto fra gli estremi: "da 40 a 80%" sostiene "raddoppiato".
    for prima_q, dopo_q in pairwise(list(trovate)):
        in_mezzo = token[prima_q.fine : dopo_q.inizio]
        if (
            prima_q.valore
            and prima_q.tipi & dopo_q.tipi
            and in_mezzo
            and _CONNETTIVI.issuperset(in_mezzo)
            and _VERSO.intersection(in_mezzo)
        ):
            rapporti = [dopo_q.valore / prima_q.valore]
            if 0 < dopo_q.valore < prima_q.valore:
                # Da 12 a 4 minuti si dice anche "tre volte piu' veloce".
                rapporti.append(prima_q.valore / dopo_q.valore)
            trovate += [
                Quantita(round(r, 6), frozenset({_VOLTE}), "", articolo=True) for r in rapporti
            ]

    return trovate


def numeri(testo: str) -> set[float]:
    """I valori numerici che un testo afferma, in cifre o a lettere."""
    return {q.valore for q in _quantita(testo) if not q.articolo}


def _sostiene(fonte: Quantita, q: Quantita) -> bool:
    """Se una quantita' della fonte giustifica una del CV."""
    if q.vago:
        if not fonte.tipi & q.tipi:
            return False
        if fonte.vago:
            return fonte.valore == q.valore
        # "Millions" da tre milioni si', da uno no: il plurale ne promette due.
        tetto = 1000 if q.valore in (1e3, 1e6, 1e9) else 10
        return 2 * q.valore <= fonte.valore < tetto * q.valore
    if fonte.vago or fonte.valore != q.valore:
        return False
    # Un numero del CV senza unita' riconosciuta si accontenta del valore: "8" per
    # "otto ore" puo' essere giusto. Non se nella fonte era una percentuale o un
    # fattore, che non contano niente: "80 servizi" non viene da "80%".
    return bool(fonte.tipi & q.tipi) or (_ALTRO in q.tipi and not fonte.tipi <= {_PERCENTO, _VOLTE})


def _equivalenti(fonte: list[Quantita]) -> list[Quantita]:
    """Lo stesso fatto detto come fattore e come percentuale.

    Dal 100% non si ricava il raddoppio: "copertura al 100%" non lo sostiene.
    """
    in_piu = []
    for q in fonte:
        if q.tipi == {_VOLTE} and not q.articolo:
            variazione = q.valore - 1 if q.valore > 1 else 1 - q.valore
            in_piu.append(q._replace(valore=round(variazione * 100, 6), tipi=frozenset("%")))
        elif _PERCENTO in q.tipi and q.valore == 50:
            in_piu.append(q._replace(valore=0.5, tipi=frozenset({_VOLTE})))
    return in_piu


def _fonte_del_bullet(bullet: Bullet) -> str:
    """Tutto il testo del bullet di partenza, compresi i campi ACR.

    ``result`` sta a parte nello schema ma nel CV originale era una frase sola:
    un numero che vive li' dentro e' dichiarato quanto uno nel testo.
    """
    # A capo e non spazio: due campi accostati formerebbero numeri mai scritti.
    return "\n".join(p for p in (bullet.text, bullet.action, bullet.context, bullet.result) if p)


def _testi_del_pool(applicant_info: ApplicantInfoBank | None) -> dict[str, str]:
    """Id -> etichetta e testo, che al modello arrivano insieme.

    Col solo testo, "Trasferte, 3 giorni al mese" scritto nell'etichetta
    risultava un numero inventato.
    """
    return {v.id: f"{v.label}\n{v.text}" for v in applicant_info.items} if applicant_info else {}


def _testo_intero(profile: MasterProfile, applicant_info: ApplicantInfoBank | None) -> str:
    """Il profilo come un unico blocco, per verificare il summary e le tecnologie.

    Il summary non ha un bullet di riferimento: e' prosa che riassume tutto,
    quindi il confronto e' contro tutto. Il pool di informazioni applicante entra
    nello stesso blocco per lo stesso motivo: il summary puo' riassumere anche un
    fatto che verra' scelto per ``additional_info``.

    Le date non ci sono: "2020-09" letto come testo dichiarava il numero nove, e
    "9 years of experience" passava. Le aggiunge ``_quantita_del_profilo``.
    """
    parti = [profile.summary, profile.headline]
    for esperienza in profile.experiences:
        parti += [esperienza.role, esperienza.company]
        parti += [_fonte_del_bullet(b) for b in esperienza.bullets]
    for progetto in profile.projects:
        parti += [progetto.name, progetto.description]
    for titolo in profile.education:
        parti += [titolo.degree, titolo.field_of_study, titolo.institution, titolo.grade]
        parti += titolo.highlights
    parti += [certificazione.name for certificazione in profile.certifications]
    parti += _testi_del_pool(applicant_info).values()
    return "\n".join(p for p in parti if p)


def _mesi_lavorati(esperienze: Iterable[Experience]) -> int:
    """Mesi coperti da almeno un'esperienza: due lavori insieme contano una volta."""
    oggi = date.today()
    mesi: set[int] = set()
    for esperienza in esperienze:
        estremi = (esperienza.start, esperienza.end or f"{oggi.year}-{oggi.month:02d}")
        inizio, fine = (int(e[:4]) * 12 + int(e[5:]) for e in estremi)
        mesi.update(range(inizio, fine + 1))
    return len(mesi)


def _quantita_del_profilo(
    profile: MasterProfile, applicant_info: ApplicantInfoBank | None
) -> list[Quantita]:
    """Le quantita' che il summary puo' citare: testi, anni delle date, durate."""
    date_scritte = [d for e in profile.experiences for d in (e.start, e.end)]
    date_scritte += [d for t in profile.education for d in (t.start, t.end)]
    date_scritte += [d for c in profile.certifications for d in (c.issued, c.expires)]
    mesi = [_mesi_lavorati([e]) for e in profile.experiences]
    mesi.append(_mesi_lavorati(profile.experiences))

    return [
        *_quantita(_testo_intero(profile, applicant_info)),
        *(Quantita(float(d[:4]), frozenset({_ALTRO}), d[:4]) for d in date_scritte if d),
        *(Quantita(float(m // 12), frozenset({"anni"}), "") for m in mesi if m >= 12),
        # Da gennaio a dicembre sono dodici mesi o undici, secondo chi conta.
        *(Quantita(float(n), frozenset({"mesi"}), "") for m in mesi for n in (m, m - 1) if n > 0),
    ]


def _senza_fonte(testo: str, fonte: list[Quantita], profile: MasterProfile) -> list[Quantita]:
    """Le quantita' di ``testo`` che ``fonte`` non sostiene."""
    # "Java 17" e' il nome di una competenza dichiarata: quel 17 ha una fonte
    # anche se il bullet non lo ripete.
    minuscolo = testo.lower()
    nomi = [s for s in profile.known_skills() if s in minuscolo]
    fonte = [*fonte, *_equivalenti(fonte), *(q for s in nomi for q in _quantita(s))]
    return [
        q for q in _quantita(testo) if not q.articolo and not any(_sostiene(f, q) for f in fonte)
    ]


def _cifra_inventata(
    dove: str, inventate: list[Quantita], fonte: list[Quantita], nome_fonte: str
) -> Violazione:
    parole = ", ".join(dict.fromkeys(f"«{q.parola}»" for q in inventate))
    dettaglio = f"{parole} non ha riscontro {nome_fonte}"
    if any(f.valore == q.valore for q in inventate for f in fonte if not f.articolo):
        dettaglio += " (il numero c'e', ma misura un'altra cosa)"
    return Violazione(
        "cifra-inventata", dove, f"{dettaglio}: togli la quantita', non sostituirla con un'altra"
    )


def _verifica_cifre(
    cv: TailoredCV, profile: MasterProfile, applicant_info: ApplicantInfoBank | None
) -> list[Violazione]:
    sorgenti = {b.id: b for e in profile.experiences for b in e.bullets}
    violazioni: list[Violazione] = []

    for esperienza in cv.experience:
        for indice, bullet in enumerate(esperienza.bullets):
            sorgente = sorgenti.get(bullet.source_id)
            if sorgente is None:
                # Gia' segnalato dalla regola 1: qui si tace invece di contare
                # due volte lo stesso errore.
                continue
            fonte = _quantita(_fonte_del_bullet(sorgente))
            if inventate := _senza_fonte(bullet.text, fonte, profile):
                violazioni.append(
                    _cifra_inventata(
                        f"experience[{esperienza.id}].bullet[{indice}]",
                        inventate,
                        fonte,
                        f"nel bullet {bullet.source_id!r}",
                    )
                )

    fonte = _quantita_del_profilo(profile, applicant_info)
    mesi = _mesi_lavorati(profile.experiences)
    inventate = [
        q for q in _senza_fonte(cv.summary, fonte, profile) if not _anni_sostenuti(q, mesi)
    ]
    # Gli anni hanno un messaggio loro: "togli" da solo farebbe perdere al summary
    # la frase piu' utile, e senza la cifra giusta il tentativo dopo ne indovina
    # un'altra.
    if anni := [q for q in inventate if "anni" in q.tipi]:
        parole = ", ".join(dict.fromkeys(f"«{q.parola}»" for q in anni))
        violazioni.append(
            Violazione(
                "cifra-inventata",
                "summary",
                f"{parole} non risulta dal profilo: le date delle esperienze coprono "
                f"{mesi // 12} anni. Togli la cifra o scrivi quella",
            )
        )
    if altre := [q for q in inventate if "anni" not in q.tipi]:
        violazioni.append(_cifra_inventata("summary", altre, fonte, "da nessuna parte nel profilo"))

    # Competenze e keyword sono nomi, e nei nomi i numeri sono versioni ("Web
    # 2.0"): qui conta solo cio' che e' di sicuro una misura, "Python (10 years)".
    brevi = [(f"top_keywords[{i}]", k) for i, k in enumerate(cv.top_keywords)]
    brevi += [(dove, skill.text) for dove, skill in _competenze(cv)]
    for dove, testo in brevi:
        inventate = [
            q
            for q in _senza_fonte(testo, fonte, profile)
            if _ALTRO not in q.tipi and not _anni_sostenuti(q, mesi)
        ]
        if inventate:
            violazioni.append(_cifra_inventata(dove, inventate, fonte, "nel profilo"))

    return violazioni


def _anni_sostenuti(q: Quantita, mesi: int) -> bool:
    """Se i periodi lavorati reggono «3+ years» o «almost 5 years».

    "3+ years" e' vero anche con sei anni, ed e' come lo chiede l'annuncio. Il
    "quasi" vale solo negli ultimi tre mesi: quattro anni e quattro mesi non sono
    quasi cinque. Gli anni esatti stanno gia' fra le quantita' del profilo.
    """
    if "anni" not in q.tipi:
        return False
    return (q.almeno and q.valore <= mesi // 12) or (q.quasi and q.valore == (mesi + 3) // 12)


# --- regola 4: additional_info segue le regole 1 e 2, contro il pool ----------


def _verifica_informazioni_aggiuntive(
    cv: TailoredCV, profile: MasterProfile, applicant_info: ApplicantInfoBank | None
) -> list[Violazione]:
    """Provenienza e cifre di ``additional_info``, contro il pool e non il profilo.

    Un ``additional_info`` non vuoto con un pool vuoto (o assente) e' sempre una
    violazione: non c'e' nessuna fonte a cui l'id potrebbe appartenere.
    """
    testi = _testi_del_pool(applicant_info)
    violazioni: list[Violazione] = []

    for indice, voce in enumerate(cv.additional_info):
        fonte = testi.get(voce.source_id)
        dove = f"additional_info[{indice}]"
        if fonte is None:
            violazioni.append(
                Violazione(
                    "informazione-inesistente",
                    dove,
                    f"nel pool di informazioni applicante non esiste una voce con id "
                    f"{voce.source_id!r}",
                )
            )
            continue
        quantita = _quantita(fonte)
        if inventate := _senza_fonte(voce.text, quantita, profile):
            violazioni.append(
                _cifra_inventata(
                    dove, inventate, quantita, f"nella voce {voce.source_id!r} del pool"
                )
            )

    return violazioni


# --- regola 3: le competenze si dichiarano solo se dichiarate -----------------


def _normalizza_skill(skill: str) -> str:
    """Toglie punteggiatura e maiuscole, tiene ``+`` e ``#``.

    ``Node.js`` e ``nodejs`` sono la stessa competenza scritta da due persone
    diverse; ``C++`` e ``C#`` non sono ``c``, ed e' l'unico motivo per cui questi
    due caratteri sopravvivono alla normalizzazione.
    """
    return re.sub(r"[^a-z0-9+#]", "", skill.lower())


def _competenze(cv: TailoredCV) -> list[tuple[str, TailoredSkill]]:
    """Le competenze del CV, ognuna con il punto in cui sta."""
    return [
        (f"skills.{campo}[{indice}]", skill)
        for campo, elenco in (("hard", cv.skills.hard), ("soft", cv.skills.soft))
        for indice, skill in enumerate(elenco)
    ]


def _verifica_competenze(cv: TailoredCV, profile: MasterProfile) -> list[Violazione]:
    """Ogni competenza deve dichiarare da quale voce del profilo viene.

    Il confronto e' **esatto** sulla provenienza dichiarata, non somigliante
    sulla parola stampata. La prima versione faceva il contrario — match per
    prefisso dai quattro caratteri, come il filtro delle fonti — e aveva due
    difetti opposti, entrambi gravi:

    * bloccava un CV corretto: un CV inglese scrive "Teamwork" dove il profilo
      italiano dice "Lavoro in team", e nessuna somiglianza di stringa lega le
      due cose;
    * lasciava passare un CV falso: ``"javascript".startswith("java")``, quindi
      un profilo che dichiara Java giustificava un CV che dichiara JavaScript.

    Con la provenienza dichiarata dal modello i due casi si separano: ``text``
    e' libero di essere tradotto o di usare la grafia dell'annuncio, ``source``
    deve esistere davvero.
    """
    dichiarate = {_normalizza_skill(s) for s in profile.known_skills()}
    dichiarate.discard("")

    violazioni: list[Violazione] = []
    for dove, skill in _competenze(cv):
        if _normalizza_skill(skill.source) in dichiarate:
            continue
        violazioni.append(
            Violazione(
                "skill-non-dichiarata",
                dove,
                (
                    f"{skill.text!r} dichiara di venire da {skill.source!r}, "
                    "che nel profilo non c'e'"
                    if skill.source
                    else f"{skill.text!r} non dichiara da quale competenza del profilo viene"
                ),
            )
        )
    return violazioni


# --- regola 5: niente tecnologie dell'annuncio che il profilo non ha ----------

#: Grafie della stessa cosa, gia' normalizzate; la prima fa da nome. Il confronto
#: resta esatto: una coppia che manca si aggiunge qui, non si indovina.
_GRAFIE = {
    grafia: riga.split()[0]
    for riga in (
        "postgresql postgres postgre psql",
        "kubernetes k8s",
        "javascript js",
        "typescript ts",
        "nodejs node",
        "react reactjs",
        "vue vuejs",
        "nextjs next",
        "nestjs nest",
        "go golang",
        "c# csharp",
        "c++ cpp",
        "net dotnet",
        "aws amazonwebservices",
        "gcp googlecloud googlecloudplatform",
        "azure microsoftazure",
        "elasticsearch elastic",
        "mongodb mongo",
        "sqlserver mssql microsoftsqlserver",
        "rest restful restapi restapis restfulapi restfulapis apirest apirestful",
        "api apis",
        "database databases datenbank datenbanken db basididati basedidati",
        "html html5",
        "css css3",
        "scikitlearn sklearn",
        "cicd integrazionecontinua continuousintegration",
        "ai ia ki artificialintelligence intelligenzaartificiale kunstlicheintelligenz",
        "ml machinelearning apprendimentoautomatico",
        "microservices microservizi microservice microservicios mikroservices",
        "unittesting unittest unittests testunitari testdiunita",
        "office microsoftoffice msoffice pacchettooffice pacchettomicrosoftoffice suiteoffice "
        "office365 microsoftoffice365 microsoft365",
        "relationaldatabase relationaldatabases databaserelazionale databaserelazionali rdbms "
        "basididatirelazionali relationaledatenbanken basesdedatosrelacionales",
        "nosql nosqldatabase nosqldatabases databasenosql",
        "container containers containerization containerisation containerizzazione "
        "containerisierung contenedores",
        "cloud cloudcomputing",
        # Specializzazioni: si traducono, ma vanno dichiarate (vedi ``_CONCETTI``).
        "softwareengineering ingegneriadelsoftware",
        "softwarearchitecture architetturasoftware architetturadelsoftware",
        "embeddedsystems sistemiembedded",
        "distributedsystems sistemidistribuiti",
        "containerorchestration orchestrazionecontainer orchestrazionedicontainer "
        "orchestrazionedeicontainer",
    )
    for grafia in riga.split()
}
#: Con o senza il nome di chi lo fa. Un elenco e non "si toglie Microsoft": da
#: "Microsoft Project" uscirebbe "Project", che sta in ogni CV.
_GRAFIE |= {
    f"{casa}{nome}": nome
    for casa, nomi in (
        ("apache", "airflow beam camel cassandra flink hadoop hive kafka maven spark tomcat"),
        ("microsoft", "access excel outlook powerpoint sharepoint teams word"),
        ("ms", "access excel outlook powerpoint sharepoint teams word"),
    )
    for nome in nomi.split()
}
#: Cio' che una tecnologia dichiarata rende vero da sola: chi ha PostgreSQL ha SQL.
_IMPLICA = {
    **dict.fromkeys(
        ("postgresql", "mysql", "mariadb", "sqlserver", "sqlite", "plsql", "tsql"),
        ("sql", "database", "relationaldatabase"),
    ),
    "oracle": ("database", "relationaldatabase"),
    **dict.fromkeys(("mongodb", "dynamodb", "redis", "cassandra"), ("database", "nosql")),
    **dict.fromkeys(("docker", "podman"), ("container",)),
    "kubernetes": ("container", "containerorchestration"),
    **dict.fromkeys(("ec2", "s3", "ecs", "eks", "rds", "cloudformation"), ("aws", "cloud")),
    **dict.fromkeys(("aws", "gcp", "azure"), ("cloud",)),
    **dict.fromkeys(("github", "gitlab"), ("git",)),
    **dict.fromkeys(("nodejs", "react", "vue", "angular", "nextjs", "nestjs"), ("javascript",)),
    "rest": ("api",),
    "graphql": ("api",),
}
#: Tecnologie che sono anche parole comuni ("larga scala", "ready to go", "servizi
#: ai clienti"): contano solo con la maiuscola, e non a inizio frase.
_PAROLE_COMUNI = frozenset(
    _elenco(
        "access ai beam c chef consul dart excel express flask flow go helm hive ia ki less linear "
        "make nest net next node notion office oracle puppet r react rest ruby rust salt scala "
        "slack spark spring storm swift teams unity vault word"
    )
)
#: Le parole con cui si scrivono i concetti. Finiscono nello stack estratto
#: dall'annuncio ma non sono nomi propri: si traducono ("Metodologie agili",
#: "Agile"), e il confronto esatto bloccherebbe una traduzione giusta.
#:
#: Una voce e' un concetto se **tutte** le sue parole stanno qui: poche parole
#: coprono le combinazioni ("Data analysis", "Analisi dei requisiti"), e basta un nome
#: proprio a tenerla fuori ("Google Analytics", "Spring Security"). Una parola che e'
#: anche il nome di un prodotto o di una specializzazione (cloud, embedded, mobile,
#: machine learning) non si aggiunge: scriverla e' dichiarare di saperla fare.
_CONCETTI = frozenset(
    _elenco(
        "automation backend debugging frontend fullstack monitoring networking programming "
        "security software test testing web "
        # Inglese.
        "administration agile algorithm algorithms analysis analytics application applications "
        "assurance automated code "
        "computer control cybersecurity data design development documentation functional "
        "information integration languages management methodologies methodology methods "
        "modeling modelling network networks object oop operating optimization oriented pattern "
        "patterns performance problem processing project protocol protocols quality reporting "
        "requirements review risk scripting solving spreadsheet spreadsheets statistical "
        "statistics structures support system systems teamwork technical troubleshooting "
        "version versioning virtualization visualization "
        # Italiano.
        "agili algoritmi amministrazione analisi applicazioni assistenza automatici automazione "
        "calcolo codice collaudo controllo dati documentazione elaborazione elettronici fogli "
        "foglio funzionale gestione informatica informatiche informatici integrazione lavoro "
        "linguaggi metodi metodologia metodologie modellazione monitoraggio oggetti operativi "
        "orientata ottimizzazione prestazioni problemi progettazione progetti programmazione "
        "protocolli qualita reportistica requisiti rete reti revisione rischio risoluzione "
        "sicurezza sistema sistemi statistica strutture sviluppo team tecnica versionamento "
        "versione versioni virtualizzazione visualizzazione "
        # Tedesco, spagnolo e francese: gli stessi, dove non coincidono.
        "agiles analisis analyse betriebssysteme calcul calculo datenanalyse datos desarrollo "
        "developpement donnees feuilles gestion hojas logiciel methoden methodes metodologias "
        "objektorientierte objet objetos operativos orientada orientee programacion "
        "programmation programmierung projektmanagement projets proyectos sistemas "
        "softwareentwicklung tabellenkalkulation versiones versions versionskontrolle "
        "versionsverwaltung virtualisation virtualisierung virtualizacion webentwicklung "
        # Legami.
        "a ai al and con de dei del delle des di e et for in las of per su the und with y"
    )
)
_PAROLA = re.compile(r"[A-Za-z0-9+#]+")
#: "Java programming" e "Amministrazione Linux" chiedono Java e Linux. Solo parole che
#: non chiudono il nome di un prodotto: "Spring Security" non e' Spring.
_ATTIVITA = re.compile(
    r"^\s*(?:amministrazione|sviluppo|progettazione|programmazione)(?:\s+(?:di|in|con))?\s+"
    r"|\s+(?:administration|containers|databases?|design|development|programming|scripting)\s*$",
    re.IGNORECASE,
)


def _nome(voce: str) -> str:
    """Il nome con cui una voce si confronta, qualunque grafia abbia."""
    nome = _normalizza_skill(_senza_accenti(voce))
    return _GRAFIE.get(nome, nome)


def _e_un_concetto(voce: str) -> bool:
    return _CONCETTI.issuperset(_PAROLA.findall(_senza_accenti(voce).lower()))


def _nota_a_pezzi(voce: str, note: set[str]) -> bool:
    """Se il profilo dichiara tutto cio' che la voce nomina, scritto in altro modo.

    "HTML/CSS" da chi ha HTML e CSS, "Java programming" da chi ha Java. I pezzi
    servono solo ad assolvere, mai a cercare: da "Client/Server" e "Product design"
    uscirebbero "client" e "product", e bloccherebbero ogni CV che li scrive.
    """
    pezzi = _ATTIVITA.sub("", voce).split("/")
    return all(_nome(p) in note or _e_un_concetto(p) for p in pezzi)


def _tecnologie_in(testo: str, *, prosa: bool) -> set[str]:
    """Ogni parola del testo, e ogni gruppo di parole vicine, come nome di tecnologia.

    A gruppi perche' "Node.js", "Node JS" e "nodejs" sono la stessa cosa, e
    confrontare parole intere e' cio' che tiene ``Java`` fuori da ``JavaScript``.

    Con ``prosa`` una parola comune a inizio frase non conta: li' la maiuscola non
    dice niente ("React to incidents").
    """
    testo = _senza_accenti(testo)
    parole = list(_PAROLA.finditer(testo))
    nomi: set[str] = set()
    for i, prima in enumerate(parole):
        nome = prima[0].lower()
        if nome == "js" and i and _nome_con_js(testo, parole[i - 1], prima):
            continue
        if nome not in _PAROLE_COMUNI or _e_un_nome(testo, prima, prosa=prosa):
            nomi.add(nome)
        for precedente, seguente in pairwise(parole[i : i + 4]):
            if not re.fullmatch(r"[\s./_-]{1,3}", testo[precedente.end() : seguente.start()]):
                break
            nome += seguente[0].lower()
            nomi.add(nome)
    return {_GRAFIE.get(n, n) for n in nomi}


def _nome_con_js(testo: str, prima: re.Match[str], js: re.Match[str]) -> bool:
    """Se "JS" e' la coda di un altro nome: "Node.js", "Vue JS"."""
    return testo[prima.end() : js.start()] == "." or f"{prima[0].lower()}js" in _GRAFIE


def _e_un_nome(testo: str, parola: re.Match[str], *, prosa: bool) -> bool:
    if not parola[0][0].isupper():
        return False
    if re.match(r"-(?:based|powered|driven|native|basiert)", testo[parola.end() :]):
        return True
    # "R&D", "Go-to-market", "C-level".
    if testo[parola.end() : parola.end() + 1] in ("&", "-", "'"):
        return False
    if testo[: parola.start()][-1:] in ("&", "-"):
        return False
    # "Back Office" e' un ufficio, non la suite.
    if re.search(r"\b(?:back|front|head) $", testo[: parola.start()], re.IGNORECASE):
        return False
    if len(parola[0]) > 1 and parola[0].isupper():
        return True
    return not (prosa and re.search(r"(?:^|[.!?]\s+|\n)$", testo[: parola.start()]))


def _verifica_tecnologie(
    cv: TailoredCV,
    profile: MasterProfile,
    applicant_info: ApplicantInfoBank | None,
    tecnologie_annuncio: Sequence[str],
) -> list[Violazione]:
    """Le tecnologie dell'annuncio che compaiono nel CV e non nel profilo.

    La regola 3 guarda la provenienza *dichiarata*, e un nome nella prosa non ne
    dichiara nessuna: "in Python, FastAPI, Kubernetes and AWS" passava. Passava
    anche ``{text: Kubernetes, source: Docker}``, perche' Docker nel profilo c'e'.

    Si parte dall'elenco dell'annuncio perche' una lista chiusa di nomi si puo'
    cercare, mentre "e' una tecnologia?" su una parola qualunque no — ed e' da li'
    che viene la tentazione: il modello aggiunge cio' che l'annuncio chiede.
    """
    # Un elenco scritto da un LLM contiene anche "AWS (EC2, S3)" e "C# / .NET".
    cercate = {
        nome: pezzo.strip()
        for voce in tecnologie_annuncio
        for pezzo in re.split(r"[(),;]|\s/\s", voce)
        if (nome := _nome(pezzo)) and not _e_un_concetto(pezzo)
    }
    if not cercate:
        return []

    note = _tecnologie_in(_testo_intero(profile, applicant_info), prosa=False)
    for skill in profile.known_skills():
        # ``known_skills`` e' in minuscolo: la voce intera vale comunque.
        note |= {_nome(skill)} | _tecnologie_in(skill, prosa=False)
    for nota in list(note):
        for implicata in _IMPLICA.get(nota, ()):
            # "aws" implica "cloud" anche quando e' a sua volta implicata da "ec2":
            # per questo la riga di "ec2" le nomina tutte e due.
            note.add(implicata)
    mancanti = {
        nome: scritta
        for nome, scritta in cercate.items()
        if nome not in note and not _nota_a_pezzi(scritta, note)
    }

    testi = [("summary", cv.summary, True)]
    testi += [(f"top_keywords[{i}]", k, False) for i, k in enumerate(cv.top_keywords)]
    testi += [
        (f"experience[{e.id}].bullet[{i}]", b.text, True)
        for e in cv.experience
        for i, b in enumerate(e.bullets)
    ]
    testi += [(dove, skill.text, False) for dove, skill in _competenze(cv)]
    testi += [(f"additional_info[{i}]", v.text, True) for i, v in enumerate(cv.additional_info)]

    violazioni: list[Violazione] = []
    for dove, testo, prosa in testi:
        citate = _tecnologie_in(testo, prosa=prosa)
        if inventate := [scritta for nome, scritta in mancanti.items() if nome in citate]:
            elenco = ", ".join(f"«{t}»" for t in inventate)
            violazioni.append(
                Violazione(
                    "tecnologia-non-dichiarata",
                    dove,
                    f"{elenco} non compare da nessuna parte nel profilo: togli il nome, "
                    "non sostituirlo con una tecnologia simile",
                )
            )
    return violazioni


# --- interfaccia --------------------------------------------------------------


def validate(
    cv: TailoredCV,
    profile: MasterProfile,
    applicant_info: ApplicantInfoBank | None = None,
    *,
    tecnologie_annuncio: Sequence[str] = (),
) -> list[Violazione]:
    """Le affermazioni del CV che il profilo non sostiene. Vuota = si puo' stampare.

    ``applicant_info`` e' facoltativo perche' il validatore serve anche dove il
    pool non esiste ancora (i test, un profilo senza nessuna voce salvata): in
    quel caso la regola 4 tratta ``additional_info`` non vuoto come una
    violazione invece di ignorarlo — il modello non puo' aver citato una fonte
    che non gli e' mai stata data.

    ``tecnologie_annuncio`` e' lo stack estratto dall'annuncio (``job.tech_stack``).
    Vuoto, la regola 5 non ha niente da cercare e tace.
    """
    violazioni = [
        *_verifica_presenza(cv, profile),
        *_verifica_provenienza(cv, profile),
        *_verifica_cifre(cv, profile, applicant_info),
        *_verifica_competenze(cv, profile),
        *_verifica_informazioni_aggiuntive(cv, profile, applicant_info),
        *_verifica_tecnologie(cv, profile, applicant_info, tecnologie_annuncio),
    ]
    if violazioni:
        log.warning("CV respinto: %d violazioni — %s", len(violazioni), violazioni[0])
    return violazioni


def feedback(violazioni: list[Violazione]) -> str:
    """Le violazioni come istruzioni di correzione da rimandare al modello.

    Rigenerare dicendo *cosa* era sbagliato costa una chiamata come rigenerare
    alla cieca, e la spende molto meglio: senza l'elenco, il tentativo successivo
    ripete lo stesso errore, perche' niente nella richiesta e' cambiato.
    """
    righe = [
        "## CORREZIONI OBBLIGATORIE",
        "",
        "Il tentativo precedente conteneva affermazioni che il profilo non sostiene.",
        "Il documento e' stato scartato. Rigeneralo correggendo questi punti:",
        "",
    ]
    righe += [f"- {v.dove} — {v.dettaglio}" for v in violazioni]
    righe += [
        "",
        "Ricorda: se un numero non c'e' nella fonte, la frase va scritta senza numero, "
        "nemmeno a parole («millions», «doubled»); "
        "se una competenza non c'e' nel profilo, va tolta e non sostituita con una simile.",
    ]
    return "\n".join(righe)
