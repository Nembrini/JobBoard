# Roadmap — fasi e sottofasi

> Per le scelte tecniche e il perché di ognuna vedi [ARCHITECTURE.md](./ARCHITECTURE.md).

**Stima totale: ~17 giorni-uomo.**
**MVP online e navigabile alla fine della Fase 4** (~5 giorni): dashboard pubblica con
tabella e punteggi di compatibilità, candidatura ancora manuale.

Ogni fase si chiude con un criterio di verifica osservabile. Se il criterio non passa,
la fase non è finita: non si prosegue accumulando debito.

---

## Prerequisiti — cose che può fare solo Filippo

Vanno completate prima della Fase 0.2. Sono azioni su account personali e richiedono
credenziali, quindi non sono automatizzabili.

- [x] **Installare Python 3.12** da [python.org](https://www.python.org/downloads/release/python-31210/)
      selezionando "Add python.exe to PATH". Non rimuovere il 3.14 già presente: convivono.
- [x] Creare un progetto **Supabase** gratuito, region `eu-central-1` (Francoforte).
      Annotare: connection string diretta, connection string pooler, project URL, service role key.
- [x] Creare nel progetto Supabase un bucket Storage **privato** chiamato `resumes`.
- [x] Creare un account **Vercel** e collegarlo al repository.
- [x] Creare credenziali **Google OAuth** su Google Cloud Console (tipo "Web application"),
      con redirect URI `https://<dominio-vercel>/api/auth/callback/google`.
- [x] Ottenere una **API key Gemini** (free tier) su [aistudio.google.com](https://aistudio.google.com).
      Quella **Anthropic** (a consumo, separata dall'abbonamento Claude Code) serve solo con
      `LLM_PROVIDER=anthropic`.
- [x] Registrare le chiavi gratuite delle fonti: **Adzuna** (app id + key), **Jooble**,
      **RapidAPI** per JSearch.
- [ ] **Iscriversi alla API JSearch su RapidAPI**, piano Basic (gratuito, ~200 chiamate
      al mese): [rapidapi.com/letscrape-6bRBa3QguO5/api/jsearch](https://rapidapi.com/letscrape-6bRBa3QguO5/api/jsearch)
      → *Subscribe to Test*. Su RapidAPI la chiave dell'account e l'abbonamento alla
      singola API sono due cose separate: con la chiave e senza iscrizione la fonte
      risponde `403 You are not subscribed to this API`. **È l'unico passo che manca
      per vedere gli annunci LinkedIn e Indeed in tabella.**
- [x] Attivare la verifica in due passaggi su Gmail e generare una **App Password** per
      SMTP/IMAP. Serve solo dalla Fase 8 in poi.

Tutte queste chiavi vanno in `worker/.env` (mai committato) e nelle Environment
Variables del progetto Vercel. Il template è in `.env.example`.

---

## Fase 0 — Fondamenta e infrastruttura · 1 gg

- [x] **0.1** Python 3.12, `worker/.venv`, `git init`, struttura cartelle
- [x] **0.2** Progetto Supabase region EU: Postgres + bucket privato `resumes`; **session pooler** per il worker (porta 5432) e transaction pooler per Vercel (6543)
- [x] **0.3** SQLAlchemy + Alembic nel worker, migration applicate su Supabase: 13 tabelle, 14 indici, 16 vincoli CHECK
- [x] **0.4** `create-next-app` in `web/`, Tailwind + shadcn/ui, tipi TypeScript generati da `jobboard gen-web-schema` *(non da `drizzle-kit pull`: va in crash sui pseudo-CHECK dei NOT NULL)*
- [x] **0.5** Progetto Vercel collegato al repo, environment variables, primo deploy — live su [job-board-official.vercel.app](https://job-board-official.vercel.app)
- [x] **0.6** `.env.example`, `.gitignore`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md`
- [x] **0.7** `playwright install chromium` sul worker (~150 MB, una volta sola)

**Verifica:** ✅ sito live su https://job-board-official.vercel.app (HTTP 200), database Supabase raggiungibile dal worker, 13 tabelle create.

---

## Fase 1 — Profilo e CV master · 1 gg

- [x] **1.1** Estrazione testo da PDF/DOCX: doppio estrattore con scelta gerarchica — integrità delle parole, poi cifre conservate, poi qualità della prosa
- [x] **1.2** Schema Pydantic `MasterProfile` con id stabili e bullet in forma ACR
- [x] **1.3** Structuring LLM testo → `MasterProfile`, con normalizzazione deterministica delle date e id assegnati dal codice
- [x] **1.4** `CandidateAnswers`: le risposte standard ai form ATS (telefono, LinkedIn, GitHub, work authorization, preavviso, RAL attesa)
- [x] **1.5** Embedding del profilo con fastembed, in locale su CPU
- [x] **1.6** Persistenza su Supabase e comandi `profile import` / `load` / `embed` / `show`, `candidate init` / `load` / `show`
- [~] **1.7** Revisione campo per campo in dashboard — *rimandata alla Fase 4, dove la UI esiste già. Per ora la revisione si fa sul JSON in VS Code*

> **1.3 è il punto critico dell'intero progetto.** Ogni punteggio di compatibilità e ogni
> CV generato derivano da questo JSON. Va corretto a mano una volta sola, ma va corretto bene.
> Il flag `reviewed` sulla tabella `profile` esiste apposta: la pipeline di matching non
> parte finché è `false`.

**Verifica:** `jobboard profile import CV.pdf` → correggi il JSON → `jobboard profile load`
→ `jobboard profile show` rilegge dal database profilo, flag di revisione ed embedding.

---

## Fase 2 — Ingestione · 2 gg

- [x] **2.1** Interfaccia `SourceAdapter` con registry, rate limiter e retry con backoff, tutti nel client HTTP condiviso invece che in ogni adapter
- [x] **2.2** Adapter gratuiti: **Adzuna** (IT/DE/NL/ES/FR/UK), **Jooble**, **Arbeitnow**, **Remotive**, **RemoteOK**
- [x] **2.3** Adapter ATS sulle company board seguite: **Greenhouse**, **Lever**, **Ashby**, **Workable**, seguite dalla pagina «Aziende» della dashboard (tabella `board`; fino a dicembre 2026 era `jobboard sources boards`)
- [x] **2.4** Adapter **JSearch** (Google for Jobs, quindi LinkedIn/Indeed/Glassdoor), con budget giornaliero esplicito e ricerche che ruotano di giorno in giorno
- [x] **2.5** Normalizzazione: work_mode, seniority, tipo contratto, famiglia di ruolo, **parsing RAL multi-valuta e multi-periodo** con mensilità italiane, rilevamento lingua
- [x] **2.6** Dedup canonico + SimHash, con fusione delle varianti: vince il link ATS, la descrizione più lunga, la RAL dichiarata e la data più vecchia
- [x] **2.7** Tabella `run` con esito, conteggi e chiamate API per fonte
- [~] **2.8** Chiavi Adzuna e Jooble in `worker/.env` — *le fonti restano spente finché non ci sono*

> **La retribuzione predetta va scartata.** Adzuna restituisce una RAL anche quando
> l'annuncio non ne dichiara alcuna, marcandola con `salary_is_predicted`. La dashboard
> promette *"RAL se dichiarata"*: una stima esibita come dato la renderebbe inaffidabile.

**Verifica:** `jobboard ingest --dry-run` stampa gli annunci normalizzati fonte per
fonte senza scrivere nulla. Misurato sulle sole fonti senza chiave: **181 annunci
raccolti, 154 distinti, 13 chiamate API**, di cui 73 con link ATS diretto.

---

## Fase 3 — Matching · 1.5 gg

- [x] **3.1** Stadio 0: filtri duri configurabili da `settings`, con il motivo di ogni
      scarto salvato in `match.filtered_reason`. Regola trasversale: **un dato mancante
      non esclude mai** — un terzo degli annunci non dichiara il paese e due quinti non
      dichiarano il livello.
- [x] **3.2** Stadio 1: coseno su embedding + BM25 sulle competenze, combinati come
      `0.6*spread(coseno) + 0.4*spread(bm25)`. BM25 cerca le competenze come **frasi**
      (n-grammi fino a tre parole) e usa la IDF smussata, che non diventa mai negativa.
- [x] **3.3** Stadio 2: estrazione `job_requirements` e rubrica pesata in **una sola
      chiamata** per annuncio. La Message Batches API era una feature Anthropic: sul
      provider attivo non esiste, quindi le chiamate sono sequenziali con 4 secondi di
      pausa per restare dentro il rate limit del free tier.
- [x] **3.4** Persistenza `match` con sotto-punteggi, motivazione e gap. La media pesata
      la calcola il codice, non il modello: è l'unico modo di poterla ritarare dopo.
- [x] **3.5** `scripts/calibrate.py`: esporta un CSV da etichettare, cerca i pesi
      migliori su 53 130 combinazioni e **verifica su una metà quello che ha imparato
      sull'altra**, perché sei pesi liberi su trenta esempi trovano sempre qualcosa.
- [x] **3.6** Comandi `jobboard match`, `jobboard matches list|show|criteria`.
- [x] **3.7** Riserva per le fonti a budget: `stage2_top_n` 40 → 100, e
      `stage2_reserved_floor` (default 10) garantisce agli annunci di una fonte con un
      tetto di chiamate (oggi JSearch/LinkedIn) un minimo di posti allo Stadio 2 anche
      quando il loro punteggio ibrido da solo non basterebbe a competere con l'arretrato
      delle fonti senza tetto. La riserva è tolta dal totale, non aggiunta sopra: il costo
      di una run resta prevedibile.

**Verifica:** eseguita sui 153 annunci in banca dati. L'imbuto ha fatto
**153 -> 44 -> 40**, gli scarti dello Stadio 0 sono livello 85, età 21, paese 3, e i
primi dodici punteggi sono tutti ruoli da sviluppatore coerenti con il profilo. Costo di
una run completa: **40 chiamate, 101k token, circa 5 minuti**.

> **Il bug che ha richiesto la correzione più importante.** Alla prima run vera il
> punteggio più alto dell'intero raccolto — 65, primo in classifica — è andato a un
> annuncio da contabile a Pune con quattro righe di descrizione. La motivazione scritta
> dal modello stesso diceva "ruolo completamente slegato dal profilo tecnico", e
> `domain_fit` valeva 0. Il colpevole era `must_have_coverage: 100`: l'annuncio non
> elencava nessun requisito, e coprire il 100% di zero requisiti è vero quanto è inutile.
> Quel criterio pesa il 40%. Ora un elenco di requisiti vuoto vale **neutro**, non
> perfetto, e quell'annuncio è sceso a 25.

> **Il tetto condiviso che teneva fuori LinkedIn (3.7, molto più tardi di questa fase).**
> Filippo ha segnalato pochissimi annunci LinkedIn in dashboard nonostante una ricerca
> manuale su LinkedIn stesso ne trovasse molti di più. La causa non era il budget di
> JSearch (~6 chiamate/giorno, invariato): `stage2_top_n` è un tetto **unico e condiviso
> da tutte le fonti insieme**, applicato all'intero arretrato non ancora valutato — non
> "quaranta al giorno fra i nuovi di oggi". JSearch è l'unica delle otto fonti con un
> `daily_call_budget`; le altre sette non ne hanno, riempiono l'arretrato molto più in
> fretta, e i pochi annunci LinkedIn perdevano quasi sempre quella competizione. La
> riserva di 3.7 garantisce un minimo indipendente dal punteggio ibrido.

**Resta aperto:** i punteggi non superano 65 perché `location_fit` e `salary_fit` restano
neutri finché `candidate_profile.json` non dichiara lingue, autorizzazione al lavoro e
RAL attesa. Con `MATCH_THRESHOLD=65` passa un annuncio solo.

---

## Fase 4 — Dashboard pubblica su Vercel · 2 gg

- [x] **4.1** **Auth.js + Google OAuth**, allowlist a una sola email, e **due** livelli di
      protezione: `src/proxy.ts` reindirizza chi non ha un cookie, `src/lib/dal.ts`
      verifica la sessione accanto ai dati. Il secondo non è ridondanza: il proxy gira
      anche sulle rotte prelevate in anticipo dal browser, quindi legge solo il cookie e
      non può interrogare il database.
- [x] **4.2** Filtri, ordinamento e paginazione **lato Postgres**, letti da un server
      component senza far fare a Next una richiesta HTTP verso sé stesso. La rotta
      `GET /api/matches` prevista in origine è stata tolta: non la chiamava nessuno.
- [x] **4.3** Tabella **Ruolo · Azienda · Luogo · Modalità · RAL · Tipo · Match % · Fonte ·
      Azioni**, renderizzata dal server. Niente TanStack Table: con ordinamento e filtri
      su Postgres resterebbe solo la definizione delle colonne, in cambio di una tabella
      interamente client.
- [x] **4.4** Badge per modalità e fascia di punteggio; **RAL "n.d." quando non
      dichiarata**, mai la stima. Le soglie delle fasce sono basse di proposito: con più
      criteri della rubrica a 50 — il valore che significa "non ci sono elementi per
      giudicare" — un annuncio buono si ferma sotto 70.
- [x] **4.5** Filtri: soglia, modalità, paese, fonte, solo nuovi, shortlist, nascondi già
      visti. Vivono nella query string e non in uno stato React, così un elenco filtrato
      è un URL che si può mandare al telefono e il tasto "indietro" fa quel che deve.
- [x] **4.6** Drawer di dettaglio: rubrica con i pesi, motivazione, **gap evidenziati**,
      requisiti estratti, annuncio integrale. Aperto da `?open=<id>`, quindi il tasto
      "indietro" del telefono lo chiude.
- [x] **4.7** Azioni di riga: shortlist, nascondi, apri. Aprire un annuncio lo segna come
      visto da solo. `applied` non è assegnabile dalla UI: lo scrive il worker quando una
      candidatura parte davvero.
- [x] **4.8** Su mobile la tabella diventa lista di card, commutata dalle media query e
      non da JavaScript: niente da idratare e nessun salto di layout.
- [x] **4.9** Deploy in produzione e verifica che il login respinga ogni altro account
      Google. Confermato da Filippo: il sito è online su Vercel e un account Google
      diverso da quello autorizzato viene respinto.

**Verifica:** eseguita in locale sulla build di produzione, con i 153 match veri. La
tabella mostra i punteggi ordinati, i filtri girano su Postgres (`mode=remote` 19,
`min=50` 7, `mode=remote&min=40` 5), la paginazione tiene, il drawer mostra rubrica e
gap, il `PATCH` cambia stato e rifiuta `applied`. Senza sessione: le pagine
reindirizzano al login, le API rispondono `401 {"error":"non autorizzato"}`.

> **Due bug che solo l'esecuzione poteva far emergere.**
>
> Il driver `postgres` (postgres-js) sotto Next.js 16 serve **una sola richiesta** e poi
> smette: la prima query risponde in 150 ms, dalla seconda la connessione riutilizzata
> non restituisce più niente. Nessun errore, nessun timeout — la richiesta si chiude solo
> quando è il browser a rinunciare, e da fuori sembra un database lento. Identico in
> sviluppo e in produzione. Fuori da Next lo stesso client fa quattro query di fila senza
> un intoppo. Sostituito con `pg`: 164 ms la prima, 18 ms le successive.
>
> E `pg`, senza configurazione TLS esplicita, si collega **in chiaro** — la connection
> string di Supabase non contiene `sslmode`. Il CV, i dati personali e ogni query
> attraversavano internet senza cifratura. Con la sola `rejectUnauthorized` la
> connessione invece fallisce, perché la catena si chiude su una CA privata di Supabase:
> il certificato radice è ora fissato in `src/db/supabase-ca.ts`, verificato byte per byte contro quello scaricato dalla dashboard Supabase.

---

## Fase 4bis — Sezione CV, tipografia, prestazioni

Lavori chiesti a Fase 4 conclusa, tutti verificati in locale sui dati veri.

- [x] **4b.1** **Sezione CV** (`/cv`): quale CV è caricato, sostituzione, rimozione con
      conferma digitata, e download dell'originale via signed URL.
- [x] **4b.2** **Editor del `MasterProfile`**: contatti, presentazione, esperienze con i
      punti scomposti in ACR, formazione, progetti, certificazioni, competenze, lingue.
      Aggiunta, modifica ed eliminazione di ogni voce, con validazione Zod che rispecchia
      il Pydantic del worker — il round trip dashboard → JSONB → `model_validate` è
      stato verificato sul profilo vero.
- [x] **4b.3** **Scala tipografica ridefinita** (~+7% su ogni gradino, interlinee
      rialzate) e tabella respirabile: padding orizzontale su ogni cella, larghezza
      minima che fa scorrere invece di comprimere, numeri in monospaziato a larghezza
      fissa. Il tema scuro ora segue davvero il sistema: la variante `dark:` rispondeva
      a una classe che nessuno applicava.
- [x] **4b.4** **Dettaglio annuncio come rotta intercettata** (`/annuncio/<id>` +
      slot `@drawer`): aprire un annuncio non rinaviga più la lista, quindi non
      riesegue le sue tre query. Con `loading.tsx` la rotta torna anche prefetchabile.
- [x] **4b.5** Colonna **Fonte** con il nome del portale (`publisher`) invece dello slug
      dell'adapter, filtro per portale, e `jsearch` acceso.

---

## Fase 5 — Ponte UI verso worker · 0.5 gg

- [x] **5.1** Tabella `task` e enum dei tipi: `generate_cv`, `apply`, `run_pipeline`, `reparse_profile`
- [x] **5.2** Consumer nel worker (`jb work`) con `FOR UPDATE SKIP LOCKED`, polling
      configurabile, retry fino a `max_attempts` ed errori persistiti. Anticipato dalla
      Fase 5 perché senza di lui il bottone "Sostituisci" della pagina CV accoderebbe
      un lavoro che nessuno esegue.
- [x] **5.3** `worker_heartbeat` scritto ogni 30 s dal consumer; l'indicatore in testata
      c'era già dalla Fase 4 e ora ha qualcosa da leggere.
- [x] **5.4** Componente di progresso generico (`TaskProgress`): in coda / in corso /
      fatto / errore, uno per tutti i tipi di task. Le quattro frasi difficili sono
      sempre le stesse — «in coda a worker spento non è un errore», «un tentativo
      fallito che tornerà in coda non è un fallimento» — e scritte due volte
      divergerebbero alla prima correzione. Lo usano la pagina CV e la dashboard.
- [x] **5.5** Bottone **"Aggiorna adesso"** che accoda `run_pipeline`, con l'ora
      dell'ultima raccolta accanto. Il polling interroga `/api/tasks`, non ricarica la
      pagina: la dashboard fa cinque query e rifarle ogni quattro secondi per muovere una
      barra sarebbe un carico ricorrente su Supabase. Il ricaricamento vero avviene **una
      volta**, a lavoro concluso, quando c'è davvero qualcosa di nuovo da mostrare. Una
      scheda in secondo piano smette di interrogare.
- [x] **5.6** Gestore `run_pipeline` nel worker: raccolta e poi matching, in **due
      transazioni distinte** — tenerne una sola aperta per i cinque minuti della rubrica
      LLM significherebbe un lock su Supabase per tutto quel tempo e il battito che non
      riesce a scriversi, cioè l'indicatore in testata che dice "offline" proprio mentre
      il worker lavora. A fine run scrive `worker_heartbeat.last_run_at` e
      `last_run_status`, che erano colonne mai popolate.
- [x] **5.7** `TaskError(definitivo=True)`: un errore che non può cambiare esito non
      torna in coda. Su `run_pipeline` il ritentativo rifà l'intera raccolta, e il piano
      JSearch è di ~200 chiamate al mese.

**Verifica:** eseguita end-to-end su Postgres locale con le migration vere.
Premendo il bottone viene inserita **una** riga `run_pipeline` (una seconda pressione da
un altro dispositivo non ne aggiunge una copia), il bottone si spegne e compare
"Raccolta in coda". Muovendo il task a `running` la barra segue l'avanzamento senza
ricaricare la pagina — `remotive (3/9) 22%` → `stadio 2: 12/40 71%` — e alla conclusione
si riaccende il bottone e compare il riepilogo *"7 annunci nuovi · 31 valutati · 2 sopra
la soglia di 65"*. `jb work --once` su un profilo mancante chiude il task come `failed`
con **un solo tentativo** e `last_run_status = partial`; lo stesso errore su un guasto di
rete lo lascia `pending` con `attempts = 1`. Un successo sparisce dalla UI dopo 30
minuti, un errore resta 24 ore.

---

## Fase 6 — Generazione CV su misura · 2 gg

- [~] **6.1** Prompt in `ai/prompts/cv_writer.md` (career coach / executive resume
      writer / ATS specialist, framework ACR, divieto assoluto di inventare), con output
      strutturato `top_keywords[5]`, `summary`, `experience[]`, `skills{hard, soft}`.
      *Il testo "fornito" non è mai arrivato nel repository:* questo è scritto dalla
      specifica di ARCHITECTURE §9 e sta in un file a sé apposta perché sostituirlo sia
      un `git diff` e non una modifica al codice. **Dal modello passa solo la prosa**:
      date, aziende, titoli di studio e recapiti li copia il template dal `MasterProfile`
      e non entrano nemmeno nella richiesta.
- [x] **6.2** **Validatore anti-invenzione** (`ai/validator.py`): ogni bullet dichiara il
      `source_id` da cui viene, ogni competenza la `source`, e ogni cifra del testo
      generato deve comparire nella fonte. Le violazioni bloccano il render; la
      rigenerazione riceve l'elenco degli errori invece di ripartire alla cieca. Le regole
      oggi sono sei, vedi ARCHITECTURE.md §9.
- [x] **6.3** Template Jinja2 ATS-safe: colonna singola, nessuna tabella, icona o
      immagine, font di sistema, heading canonici per lingua, date numeriche.
- [x] **6.4** Render Playwright con **loop fit-a-una-pagina**: prima si taglia contenuto
      (max 3 compressioni), solo dopo si stringe interlinea e margini, entro tre gradini
      che restano leggibili. Ogni compressione ripassa dal validatore.
- [x] **6.5** Upload su Supabase Storage in `{job_id}/Filippo_Nembrini_Resume.pdf`, con
      `x-upsert` perché rigenerare deve sostituire, non fallire con 409.
- [x] **6.6** UI di preview nella pagina dell'annuncio: PDF via signed URL, **diff frase
      per frase** contro il CV master, le 5 keyword evidenziate nel testo, e i pulsanti
      Rigenera e Approva.
- [x] **6.7** Lingua del CV dedotta da `job.lang` (it/en/de/es/fr), con l'inglese come
      ripiego: è la lingua che ogni ATS europeo processa.
- [x] **6.8** Gestore `generate_cv` e comandi `jb cv generate` / `jb cv check`, che
      eseguono lo stesso codice: due strade non devono produrre due CV diversi.

**Verifica:** eseguita end-to-end su Postgres locale con le migration vere e un provider
LLM finto. Dal gestore `generate_cv` esce un PDF di **una pagina** con **1276 caratteri
estraibili**, heading riconosciuti da `jb cv check`, ordine cronologico inverso e
recapiti intatti dopo l'estrazione; la riga `application` esce `cv_ready` con percorso,
lingua e payload, e un evento `cv_generated` in timeline. In dashboard: il diff mostra
l'originale italiano accanto al riscritto inglese, Approva porta a `approved`, Rigenera
accoda `generate_cv` con `{"match_id": N}`, e il CV di un altro annuncio non compare su
questa pagina. Suite worker: **337 test**.

**Resta aperto:** il PDF non è ancora stato provato con un LLM vero — serve una
`GEMINI_API_KEY` valida e un profilo confermato — né caricato su Supabase, che richiede
le chiavi di Filippo. Il percorso è verificato fino all'upload compreso, con la chiamata
di rete sostituita.

---

## Fase 7 — Candidatura · 2.5 gg

> **Il Tier A non invia più via API.** Il piano qui sotto lo prevedeva; scritto il
> client contro la documentazione ufficiale delle quattro API, nessuna delle
> quattro permette una `POST` da un candidato esterno — Greenhouse la blocca con
> reCAPTCHA Enterprise, le altre tre richiedono una chiave che genera solo
> l'azienda. Il perché per esteso, con le fonti, è in `docs/ARCHITECTURE.md` §10.
> Tier A e B condividono ora lo stesso motore Playwright e si fermano entrambi
> prima del submit; cambia solo se il form si compila con selettori dedicati
> (A) o con un'euristica su label e attributi (B).

- [x] **7.1** Router per tier in base a `ats_type` **e** `apply_url` — `jobboard/apply/router.py`
- [x] **7.2** **Tier A**: selettori dedicati per Greenhouse / Lever / Ashby / Workable (`jobboard/apply/selectors.py`), piano di campi da `CandidateAnswers` + `MasterProfile` (`jobboard/apply/fields.py`), upload del PDF nel campo curriculum. **Non invia via API** — vedi la nota sopra
- [x] **7.3** **Tier B**: Playwright headful sul PC (`jobboard/apply/browser.py`), autofill euristico su label e attributi (`jobboard/apply/heuristics.py`), **stop prima del submit**, candidatura a `needs_human` con screenshot salvato su disco
- [x] **7.4** **Tier C**: nessun `apply_url` diretto — nessun browser, solo il link pronto da aprire a mano
- [x] **7.5** Guardrail (`jobboard/apply/guardrails.py`): dry-run globale (simula, non apre un browser), cap giornaliero sulle candidature **preparate**, fallite comprese (non spedite — è l'azione automatica da limitare), conferma esplicita alla prima candidatura verso ogni azienda nuova (dialogo in dashboard, payload `confirmed_new_company`), idempotenza sul vincolo `UNIQUE` di `application.match_id`
- [x] **7.6** Timeline `application_event`: due voci nuove, `prepared` e `prepare_failed`, per il momento in cui il worker si ferma prima del submit; `submitted` la scrive solo `markApplicationSubmitted` in dashboard, con un click esplicito **dopo** l'invio vero nel browser

**Verifica fatta:** suite worker (337 → **377 test**, i 40 nuovi senza database né
browser reale — coprono router, piano dei campi, motore euristico, selettori
noti, guardrail), `ruff`, `mypy --strict` puliti. Lato web: `tsc --noEmit`,
`eslint` e `next build` puliti con i tipi generati da `next typegen`; la
migration del nuovo CHECK constraint è scritta ma non applicata a un database
vero in questo ambiente (nessuna credenziale Supabase qui).

**Resta aperto:** nessun selettore o euristica è stato provato contro un form
vero — serve un annuncio reale, uno schermo e il PC di Filippo acceso, che
questo ambiente non ha. Prima verifica end-to-end suggerita: approvare un CV,
premere "Invia candidatura" su un annuncio Greenhouse vero, controllare che il
browser si apra precompilato e fermo prima del submit, poi premere "Segna come
inviata" a mano dopo averla spedita davvero.

---

## Fase 8 — Run giornaliera e notifiche · 1 gg

- [x] **8.1/8.2** Raccolta automatica una volta al giorno, con recupero se il PC era
      spento all'ora prevista. *Non con APScheduler nel processo*: con **Windows Task
      Scheduler**, che orchestra due pezzi già scritti per l'occasione —
      1. `jb work --once` ripetuto ogni minuto, la stessa forma "che userebbe Task
         Scheduler" già documentata in tre punti del codice (`cli.py`, `queue.py`,
         `commands/worker.py`) ben prima di questa fase;
      2. `jb work trigger`, comando nuovo che accoda un `run_pipeline` — la stessa riga
         che accoda il bottone "Aggiorna adesso" — usando `queue.enqueue_task()`, lo
         specchio Python di `web/src/lib/tasks.ts::enqueueTask`: stessa deduplica, stesso
         motivo, cosi' un catch-up dopo il PC spento non raddoppia la raccolta se un run
         manuale era già in coda.

      Il "recupero se saltata" lo dà gratis l'opzione nativa di Task Scheduler ("esegui
      appena possibile se un avvio pianificato viene ignorato"): zero codice per quella
      parte. Risultato pratico identico a quanto descritto qui sopra, con zero dipendenze
      nuove — `apscheduler` resta in `pyproject.toml` inutilizzato, per ora. Il perché è
      in `ARCHITECTURE.md`.

      **Le due attività restavano da creare a mano** — il codice era pronto, ma
      compilare due schede di Task Scheduler è un passo che si rimanda. `setup-scheduler.cmd`
      alla radice le crea con un comando solo, compresa la spunta "esegui appena possibile
      se un avvio pianificato viene ignorato", che imposta via PowerShell perché `schtasks`
      non la espone.

      **Il testo "PC di casa è spento" era fuorviante quando il PC era acceso** ma
      `jb work` non era mai partito: l'indicatore verifica un battito recente, non lo
      stato di alimentazione, e diceva un fatto diverso da quello che sapeva davvero.
      Corretto in `worker-status.tsx`, `cv-panel.tsx` e `task-progress.tsx` per parlare
      del worker, non del PC.
- [x] **8.3** Digest email HTML via SMTP Gmail (`jobboard.notify`), con i nuovi match sopra
      soglia e link diretto a `/annuncio/<id>` sul sito Vercel. Spedito da
      `handlers.run_pipeline` a fine matching, non da una rotta Vercel: le credenziali SMTP
      stanno solo in `worker/.env`, e a quel punto il worker ha già in memoria i `Match`
      appena valutati — nessuna chiamata HTTP verso sé stesso, nessuna sessione da
      inventare. "Nuovo" è `MatchReport.new_job_ids` (annunci che non avevano ancora un
      punteggio), non "valutato in questa run": un `--rescore` non deve rimandare la
      stessa notifica. Nessuna mail se non c'è un solo annuncio nuovo sopra soglia — il
      silenzio è l'informazione corretta. Una mail non partita (SMTP giù, credenziali
      scadute) non fa fallire la run: raccolta e punteggi sono già salvi, l'errore finisce
      in `task.result.notifica_errore`. Il perché per esteso è in `ARCHITECTURE.md`.
- [x] **8.4** **Toggle notifiche on/off in UI** nella pagina `/impostazioni`, con soglia e
      orario, persistiti in `settings` (chiave `"notifications"`) — stesso pattern di
      `pipeline.criteria` e `pipeline.ingest`. Notifiche **spente di default**, come
      `DRY_RUN`: la riga nasce dal worker al primo `run_pipeline` utile, dai valori di
      `.env`; finché quello non è successo la pagina mostra semplicemente quei default,
      senza scrivere nulla a un semplice caricamento. **L'orario è solo la preferenza
      registrata**: la raccolta parte davvero all'orario fissato in
      `setup-scheduler.cmd` (07:00), e la pagina lo dice esplicitamente — cambiarlo qui
      non risveglia Task Scheduler.
- [x] **8.5** Pagina `/cronologia` (Run History): la tabella `run`, un blocco per batch e
      una riga per fonte — esito, annunci raccolti/nuovi/duplicati, chiamate API, errore.
      Paginata per batch (15 a pagina), non per riga, così una run con nove fonti e una
      con una sola restano due pagine ugualmente leggibili.

**Verifica (8.1/8.2):** eseguita a mano su Postgres locale — `jb work trigger` due volte
di fila accoda **un solo** `run_pipeline` (la seconda chiamata trova quello in coda,
`enqueue_task` restituisce `gia_in_coda=True`); `jb work --once` lo prende ed esegue, fino
alla chiamata LLM (bloccata solo dal proxy di rete del sandbox usato per la verifica, non
un difetto del meccanismo). `ruff`, `mypy --strict` e la suite (337 test, invariata: la
funzione richiede un database vero per essere provata, e questo repository non aggiunge
test a database senza prima costruire la fixture) restano puliti.

**Verifica (8.3-8.5):** eseguita in locale senza database né rete, sullo stesso principio
delle fasi precedenti — `_new_scored_ids`, `build_digest` e `load_notification_settings`
sono pure una volta tolta la sessione, testate con lo stesso stile `_FakeSession`/
`_FakeSmtp` di `test_matching.py`. Suite worker: **391 test** (377 + 14 nuove), `ruff`,
`ruff format` e `mypy --strict` puliti. Lato web: `tsc --noEmit`, `eslint` e `next build`
puliti con i tipi generati da `next typegen`, incluse le due rotte nuove.

**Verificato end-to-end da Filippo** con un `GMAIL_APP_PASSWORD` reale sul suo PC: la
raccolta automatica parte, il digest arriva con i link giusti, `/cronologia` mostra le
run vere.

---

## Fase 9 — Tracking post-candidatura · 1.5 gg

- [x] **9.1** Vista stati: inviata, in attesa, colloquio, rifiutata, offerta — aggiornabili a mano.
      Pagina `/candidature`, con un sesto stato (ritirata) aggiunto alla lista modificabile
      perché l'enum lo prevedeva già e un ritiro è un esito reale che vale la pena registrare
- [x] **9.2** Reader IMAP Gmail **con scope ristretto**: solo mail successive alla data della
      candidatura (o dell'ultimo controllo) e correlate per dominio azienda o thread. Non
      scansiona la casella intera — `SEARCH SINCE` — e non conserva il corpo delle mail non
      correlate — due chiamate `BODY.PEEK` separate, la seconda solo per chi supera
      `select_related()` (`jobboard/tracking/imap_reader.py`); solo una prova certa cambia stato
- [x] **9.3** Classificatore: `interview` / `rejection` / `ack` / `request_info` / `other`, che
      aggiorna lo stato con una regola deterministica nel codice
      (`tracking/classifier.py::STATUS_BY_CLASS`, `next_status`) e notifica via
      `ApplicationEvent`. **"Haiku" del piano è diventato il provider attivo** (Gemini, un
      modello dedicato `model_classify`): il perché è in `ARCHITECTURE.md` §10bis
- [x] **9.4** Promemoria di follow-up dopo N giorni di silenzio dall'ultimo contatto (non dall'ultimo
      controllo email — il perché è in `ARCHITECTURE.md` §10bis), soglia impostabile in
      `/impostazioni`, mail via lo stesso mailer del digest (`tracking/followup.py`)
- [x] **9.5** Metriche: tasso di risposta per fonte, per fascia di punteggio, per tier, in un
      pannello sulla pagina Candidature (`web/src/lib/candidature.ts::getResponseMetrics`)

**Verifica fatta:** suite worker **430 test** (391 + 39 nuove, sui moduli
`jobboard/tracking/`: correlazione IMAP, parsing header/corpo MIME, classificatore,
promemoria — nessuno tocca rete o database, stesso principio delle fasi precedenti),
`ruff` e `mypy --strict` puliti su tutto il package. Lato web: `tsc --noEmit`, `eslint` e
`next build` puliti con i tipi generati da `next typegen`, `/candidature` compare fra le
rotte compilate. Nessuna migration nuova: `follow_up_due_at`, `last_email_checked_at`,
gli stati post-candidatura di `ApplicationStatus` ed `EmailClass` erano già nello schema
iniziale (Fase 0), scritti in anticipo per questa fase.

**Resta aperto:** il gestore `check_email` (`jobboard.handlers.run_email_check`) non è
stato provato end-to-end con una casella Gmail vera, un `GMAIL_APP_PASSWORD` reale e un
LLM vero — questo ambiente non ha nessuno dei tre, e nessun test di questo repository
tocca un database vero senza prima costruire la fixture (vedi `CLAUDE.md`). Il percorso è
verificato fino alla chiamata IMAP/LLM compresa, con entrambe sostituite da finti nei
test. Prima verifica end-to-end suggerita: manda una candidatura vera, rispondi da un
altro account con un "colloquio confermato", premi **Controlla posta adesso** nella
pagina Candidature e controlla che lo stato passi a "Colloquio" e che l'evento compaia
in timeline; poi accorcia `follow_up_after_days` a 3 su una candidatura senza risposta e
verifica che compaia il promemoria, sia in pagina sia via mail.

---

## Fase 10 — Rifinitura · 1 gg

- [ ] **10.1** Ricalibrazione dei pesi su dati reali dopo circa due settimane d'uso —
      *non fattibile in questo ambiente: richiede due settimane di match veri
      etichettati da Filippo, che `scripts/calibrate.py` (Fase 3.5) già sa consumare.
      Resta l'unico punto aperto della fase.*
- [x] **10.2** Dashboard di consumo token e costo API: tabella `llm_usage_log`, una
      riga per invocazione **aggregata** (una run di matching, una generazione CV,
      una lettura profilo, un giro di classificazione email — non una per singola
      chiamata, che sono già gli aggregati che pipeline e gestori calcolano da soli),
      scritta da `jobboard.store.llm_usage.record_llm_usage` nei quattro punti dove
      un gestore chiama un LLM. Il prezzo è **"n.d." finché non lo si imposta**: nessun
      listino scritto a memoria nel codice — i nomi dei modelli in `config.py` sono
      successivi a questa fase, e un prezzo sbagliato sarebbe peggio di nessun prezzo,
      stessa regola della RAL non dichiarata. Si registra dal worker con
      `jb costs price set <modello> --input X --output Y`, letto dalla console del
      provider attivo; si legge con `jb costs show` o dalla pagina **`/costi`**, che
      mostra token e costo per scopo e modello sugli ultimi 30 giorni.
- [x] **10.3** Backup automatico del database come CSV, con rotazione:
      `jb backup run` legge ogni tabella (colonne binarie escluse — l'embedding di
      profilo e annunci è ricalcolabile, non vale la pena portarselo dietro come byte
      illeggibili), scrive un `.csv` per tabella, comprime in uno `.zip` dentro
      `data/backups/` e tiene solo gli ultimi `BACKUP_KEEP_COUNT` (default 14, per
      **conteggio** non per età — un PC spento per settimane non deve ritrovarsi a
      zero backup). `setup-scheduler.cmd` aggiunge una terza attività, alle 03:00,
      prima del trigger di raccolta delle 07:00. Solo su disco locale: nessun bucket
      Supabase nuovo, che sarebbe un passo in più solo di Filippo.
- [x] **10.4** README con setup da zero: worker, dashboard, migration, Vercel,
      Task Scheduler — vedi la sezione **Setup** del README, che ora collega ogni
      passo ai Prerequisiti qui sopra invece di darli per scontati.

**Verifica fatta:** suite worker **446 test** (430 + 16 nuove, su
`jobboard.store.llm_usage`, `jobboard.ai.pricing` e le parti di `jobboard.backup` che
non toccano Postgres — stesso principio delle fasi precedenti), `ruff`, `ruff format`
e `mypy --strict` puliti. Lato web: `tsc` (via `next build`), `eslint` e `next build`
puliti con i tipi generati da `next typegen`, inclusa la rotta `/costi`.

**Resta aperto:** **10.1** — la ricalibrazione ha bisogno di match veri giudicati da
Filippo su almeno due settimane d'uso, che questo ambiente non ha. Il resto della
fase è verificato fino alla lettura dal database compresa: nessuno dei tre punti
seguenti è stato provato contro un Postgres vero — `record_llm_usage` non è mai
stata chiamata da un `run_pipeline` reale, `jb backup run` non ha mai letto una
tabella con righe vere, e la pagina `/costi` non ha mai mostrato un costo diverso da
"n.d." perché nessun prezzo è stato ancora registrato. Prima verifica end-to-end
suggerita: dopo una run reale, `jb costs show` deve elencare almeno una riga
`match_scoring`; `jb costs price set gemini-3.5-flash-lite --input … --output …`
(prezzo dalla console del provider) deve far comparire un costo in `/costi` invece
di "n.d."; `jb backup run` deve produrre uno `.zip` in `data/backups/` apribile e
con un CSV per ogni tabella.

---

## Fase 11 — Filtro sulla città e pool di informazioni applicante · 1 gg

- [x] **11.1** Filtro sulla città allo Stadio 0 (`filters._city_reject`,
      `criteria.MatchCriteria.home_city`/`restrict_to_home_city`): un annuncio non remoto
      **dichiarato** in una città diversa da `home_city` (da `candidate_profile.city`,
      altrimenti `master_profile.contact.city`) viene scartato con motivo `"città"`. Un
      annuncio senza città dichiarata non viene toccato — stessa regola "un dato mancante
      non esclude" del resto dello Stadio 0. Spegnibile da `restrict_to_home_city`
      (default acceso) nella riga `settings` di tipo `matching`. *La città è poi diventata
      una lista di province, vedi 14.1.*
- [x] **11.2** Pool di informazioni applicante: tabella singleton `applicant_info`
      (migration `9c4a1e6f0b32`), schema Pydantic `jobboard.schemas.applicant_info` e il suo
      specchio Zod `web/src/lib/applicant-info.ts`, store
      `jobboard.store.applicant_info.{load,save}_applicant_info`, comandi
      `jb info show|add|remove|clear`. Voci libere (etichetta + testo, id kebab-case
      stabile), separate sia dal `MasterProfile` sia da `CandidateAnswers` — vedi
      ARCHITECTURE.md per il perché di una terza tabella e non un'estensione delle due
      esistenti.
- [x] **11.3** La Fase 6 pesca dal pool: `ai/tailor.py` aggiunge un blocco facoltativo al
      prompt (solo se il pool non è vuoto) e un campo `TailoredCV.additional_info` — al
      massimo tre voci, scelte solo se pertinenti per l'annuncio, ognuna con `source_id`.
      Quarta regola del validatore anti-invenzione
      (`ai/validator._verifica_informazioni_aggiuntive`): stessa identità di controllo dei
      bullet, `source_id` deve esistere nel pool e le cifre devono comparire nella voce
      citata. Il template (`resume.html.j2`) stampa una sezione "Informazioni aggiuntive"
      (nome tradotto per lingua in `render.HEADINGS`) solo quando il modello ne ha scelta
      almeno una. Il loop di fit (`cv/fit.py`) toglie prima le voci di `additional_info`,
      poi i bullet: è materiale facoltativo, va via per primo.
- [x] **11.4** Sezione **Informazioni applicante** nella pagina `/cv`
      (`components/cv/applicant-info-editor.tsx`): elenco modificabile con lo stesso
      modello "un solo stato, un solo salvataggio" del resto dell'editor del profilo,
      cancellazione di una singola voce o di tutte, e un riquadro a parte con le voci che
      certificazioni e progetti del CV rivisto suggeriscono e il pool non ha ancora —
      derivazione deterministica (`derivaInformazioniDalProfilo`), senza chiamata LLM,
      ognuna salvabile con un bottone dedicato.

**Verifica fatta:** suite worker **474 test** (446 + 28 nuove, su schema e validatore del
pool e sul filtro città in `pipeline.criteria`/`pipeline.filters`), `ruff`, `ruff format` e
`mypy --strict` puliti. Lato web: `tsc` (via `next build`), `eslint` e `next build` puliti
con i tipi generati da `next typegen`, inclusa la sezione Informazioni applicante.

**Resta aperto:** nessuna prova contro un Postgres vero — questo ambiente non ha un
database, quindi la migration `9c4a1e6f0b32` non è mai stata applicata a uno schema reale
né la tabella `applicant_info` è mai stata letta o scritta davvero, e il filtro sulla
città non ha mai scartato un annuncio vero dalla tabella `job`. Nessuna generazione di CV
con un LLM vero che scelga (o scarti) una voce di `additional_info`: il comportamento è
verificato solo con il provider finto dei test. Prima verifica end-to-end suggerita: dopo
`alembic upgrade head`, `jb info add` seguito da `jb cv generate` su un annuncio la cui
job description nomina esplicitamente un fatto presente nel pool deve produrre un PDF con
la sezione "Informazioni aggiuntive"; un CV generato con `restrict_to_home_city` acceso e
un `home_city` impostato non deve più mostrare in dashboard annunci on-site fuori da
quella città dopo la prossima `jb match --commit`.

---

## Fase 12 — Rivalutazione a richiesta e avvio automatico del worker

Lavori chiesti dopo la Fase 11, non pianificati in origine.

- [x] **12.1** Bottone **"Rivaluta tutto"** accanto ad "Aggiorna adesso": accoda lo stesso
      `run_pipeline` con `{rescore: true}` nel payload, che `handlers.run_pipeline`
      inoltra a `run_matching()`. Fa rivalutare dalla rubrica LLM anche gli annunci già
      arrivati allo Stadio 2 — non solo i nuovi, fino al tetto `stage2_top_n` — così un annuncio che con i criteri
      aggiornati (filtri, profilo) non passerebbe più i filtri duri sparisce dalla
      dashboard (`reached_stage` torna a 0) invece di restare fermo al punteggio di
      allora. Chiede conferma prima di partire: il costo è una chiamata LLM anche per gli
      annunci già valutati, molto più della raccolta incrementale di sempre. Il digest
      non duplica le notifiche: `MatchReport.new_job_ids` distingue già un annuncio
      davvero nuovo da uno rivalutato. Vedi ARCHITECTURE.md §7.5.
- [x] **12.2** **Avvio automatico del worker** per entrambi i bottoni: "JobBoard -
      worker", l'attività di Task Scheduler già creata da `.\setup-scheduler`
      (`jb work --once` ogni minuto, Fase 8.1/8.2), resta l'unico meccanismo — nessun
      processo nuovo. Prima di reclamare un task, `--once` legge un interruttore nuovo in
      `settings` (`jobboard.queue_settings`, chiave `"auto_worker"`, **acceso di
      default**) modificabile dalla nuova sezione "Avvio automatico" in `/impostazioni`.
      Spento, il tick non scrive nemmeno il battito, così l'indicatore online/offline
      resta coerente col suo significato — "un bottone premuto verrà preso in carico a
      breve" — e con l'automazione ferma non lo è più. `jb work` lanciato a mano
      (`serve()`) non è toccato: resta un'azione esplicita, non soggetta
      all'interruttore. Vedi ARCHITECTURE.md, sezione "L'avvio automatico è un
      interruttore in `settings`".

**Verifica fatta:** suite worker **475 test raccolti** (471 passati, 4 falliti solo per
l'assenza del binario Chromium in questo sandbox — pre-esistente, indipendente da questa
fase; 3 nuovi su `jobboard.queue_settings`, stesso stile `_FakeSession` di
`test_tracking_settings.py` — nessuno su `run_matching(rescore=True)` o
`handlers.run_pipeline`, che restano provati solo con provider e sessione finti, mai con
un database vero), `mypy --strict` pulito su tutto `jobboard` (87 file), `ruff check`
pulito. `ruff format --check` pulito sui file toccati da questa fase — segnala un file
preesistente e indipendente ancora da riformattare (`jobboard/apply/guardrails.py`), non
toccato qui. Lato web: `eslint` e `tsc --noEmit` puliti su tutti i file toccati, inclusi i
due form nuovi in `/impostazioni`.

**Resta aperto:** nessuna prova contro un Postgres, un worker o un Task Scheduler veri —
questo ambiente non ha né database né Windows. Non è mai stato osservato un annuncio
davvero sparire da `/annunci` dopo un "Rivaluta tutto" innescato dal bottone, né un tick
di "JobBoard - worker" rifiutarsi davvero di reclamare un task con l'interruttore spento.
Prima verifica end-to-end suggerita: cambiare un filtro che esclude un annuncio già
valutato (per esempio `home_city`), premere "Rivaluta tutto" e osservarlo sparire dalla
tabella; poi spegnere "Avvio automatico" in Impostazioni, premere "Aggiorna adesso" e
verificare che il task resti `pending` finché non si rilancia `jb work` a mano o non si
riaccende l'interruttore.

**Aggiornamento — verificato su Postgres e Windows veri, non simulati:** il tick di
"JobBoard - worker" con l'interruttore spento è esattamente quello osservato, non solo
previsto dal codice — la riga `settings` per `"auto_worker"` è stata trovata **spenta per
davvero** sul PC di Filippo (`enabled: false`), verosimilmente residuo della verifica
suggerita qui sopra fatta a metà: spenta per il test, mai riaccesa. Nello stesso giro un
`run_pipeline` e due `generate_cv` erano fermi da un giorno e mezzo per una causa distinta
e precedente — "JobBoard - worker" risultava **disabilitato in Task Scheduler**, non solo
fermato dall'interruttore — scoperta confrontando `worker_heartbeat.last_seen_at` con lo
stato reale dell'attività. Corrette entrambe le cause (interruttore riacceso, attività
riabilitata): i tre task sospesi sono stati ripresi ed eseguiti da `jb work` senza alcun
comando manuale, `run_pipeline` incluso — riepilogo reale: 1212 annunci raccolti da 10
fonti, 131 nuovi, 40 valutati, 7 sopra soglia. `jb doctor` controlla ora entrambe le cause
(attività di Task Scheduler e interruttore `auto_worker`), e non è più vero che
un'attività disabilitata "non produce un errore da nessuna parte" — lo produce in
`jobboard doctor`. Resta da osservare per davvero solo la sparizione di un annuncio da
`/annunci` dopo "Rivaluta tutto" con un cambio di filtro.

**Aggiornamento — 1 settembre 2026, una terza causa distinta:** lo stesso "un bottone
premuto non viene preso in carico" ha una terza causa, indipendente dalle prime due.
`generate_cv` (task 14) è rimasto `running` al 20% per oltre venti minuti senza alcun
errore in `task.error`: Gemini ha risposto **503 "high demand"** al primo tentativo,
`tenacity` lo ha ritentato in silenzio come da progetto (nessun log fra un tentativo e
l'altro), il tentativo ripetuto ha impiegato ~40s a rispondere, e in quella finestra di
silenzio totale — subito dopo il WARNING innocuo dell'SDK Gemini sulla "automatic function
calling", che compare a ogni chiamata, riuscita o no — il processo che teneva il task è
stato interrotto da fuori (Ctrl+C forzato o finestra chiusa: `serve()` previene solo il
*primo* Ctrl+C, non il secondo). Nessun gestore d'eccezione ha visto l'interruzione, quindi
nessuno ha scritto `status = failed`: la riga è rimasta `running` per sempre, senza un
errore da leggere in nessun log né in `task.error`.

Due correzioni, entrambe verificate sul task 14 vero prima di rimetterlo in coda a mano e
rieseguirlo con successo (stesso 503 iniziale, stesso ritentativo, questa volta col log a
mostrarlo — CV generato, PDF caricato, task concluso): `ai/client.py` ora logga anche
nell'attesa fra un tentativo e l'altro invece di restare muto, e silenzia il WARNING
dell'SDK che non è mai stato l'errore vero; `queue._recupera_orfani()` gira a ogni
`run_once()` — sia dentro `serve()` sia a ogni tick di `jb work --once` — e recupera un
task `running` da più di un'ora (`TASK_ORFANO_DOPO`; oggi 15 minuti senza segni di vita)
con la stessa `_fallisci` di un qualunque altro errore. `jb doctor` lo segnala anche prima che scatti da solo. Vedi
ARCHITECTURE.md, sezione "Un task `running` sopravvive al worker che lo teneva". Suite
worker: **493 test**, `mypy --strict` e `ruff check`/`format` puliti su tutto `jobboard`.

---

## Fase 13 — Attività pianificate senza finestra e interruttori dedicati

Due richieste dirette di Filippo dopo la Fase 12, non un'altra causa dello stesso guasto:
la prima è un difetto notato a occhio ("ogni minuto compare la schermata cmd"), la seconda
un'estensione esplicita dell'interruttore unico della Fase 12.2 a tutte e tre le attività.

- [x] **13.1** **Nessuna finestra visibile.** Le tre attività lanciano `jobboard.exe`
      tramite un nuovo `run-hidden.vbs` alla radice (`WshShell.Run(comando, 0, True)`)
      invece di invocarlo direttamente: né `schtasks` né Task Scheduler hanno un'opzione
      per farlo — la spunta "Nascosta" nelle Proprietà nasconde solo la voce nell'elenco,
      non la finestra del processo, un equivoco facile perché il nome suggerisce il
      contrario. Le attività restano "solo se l'utente ha eseguito l'accesso": Session 0
      (l'alternativa "sia connesso o no") non ha un desktop su cui Playwright potrebbe
      mostrare davvero un browser a Filippo per "jb apply". Vedi ARCHITECTURE.md, sezione
      "Le tre attività non aprono più una finestra sullo schermo".
- [x] **13.2** **Un interruttore per attività, non uno solo.** `jobboard.queue_settings`
      guadagna `TriggerSettings`/`scheduled_trigger` e `BackupSettings`/`scheduled_backup`,
      stesso pattern di `AutoWorkerSettings`/`auto_worker` (Fase 12.2) — accesi di default,
      una riga `settings` ciascuno. `jb work trigger` e `jb backup run` guadagnano un flag
      `--scheduled`, che `setup-scheduler.cmd` passa nelle loro attività: solo con quel
      flag leggono l'interruttore, così un'invocazione manuale (un backup prima di una
      migration, un trigger per forzare una raccolta) resta un'azione esplicita che non
      dipende da un interruttore pensato per il tick automatico — stesso principio già
      valido per `--once`/`serve()`. Lato web, `auto-worker-settings.ts`/
      `auto-worker-form.tsx` diventano `scheduler-settings.ts`/`scheduler-tasks-form.tsx`:
      una sezione "Attività pianificate" con tre switch e un solo "Salva", non tre form
      separati. `jobboard doctor` (Fase 12) controlla ora tutti e tre gli interruttori, non
      solo quello del worker. Vedi ARCHITECTURE.md, sezione "Ognuna delle tre attività ha
      un interruttore in `settings`".

**Verifica fatta:** suite worker **493 test** (il conteggio è condiviso con la Fase 12: i
dieci nuovi di questa fase sono parametrizzati sui tre interruttori, stesso stile
`_FakeSession`), `mypy --strict` e `ruff check` puliti. Lato web: `tsc --noEmit` (dopo
`next typegen`, che ha risolto due errori preesistenti e indipendenti sui tipi di rotta di
`/candidature` e `/cronologia`), `eslint` e `next build` puliti, inclusa la sezione nuova.

**Verificato end-to-end su Windows e Postgres veri, non simulati** — quello che alla Fase
12 mancava per la parte di Task Scheduler: `schtasks /create` con la riga d'azione avvolta
da `run-hidden.vbs`, poi `schtasks /run` forzato a mano sulle tre attività vere, battito e
riga `backup` verificati aggiornarsi, **nessun processo `wscript`/`jobboard` rimasto
visibile o in esecuzione** al termine. `jb work trigger --scheduled` e
`jb backup run --scheduled` provati sia con l'interruttore spento (non fanno nulla, un solo
messaggio) sia acceso (accodano/eseguono davvero — il backup di prova è il primo mai
scritto in `data/backups/`, l'attività non era mai stata eseguita prima d'ora); lo stesso
comando senza `--scheduled` accoda/esegue comunque, confermando che l'uso manuale non
dipende dall'interruttore. Il primo tentativo di `setup-scheduler.cmd` è fallito con un
errore di `schtasks` che non c'entrava nulla (`"M" non riconosciuto...`): causa un trattino
lungo Unicode in un commento — i file `.cmd` di questo repository restano ASCII per
questo, non per stile.

---

## Fase 14 — Province preferite, board aziendali e SuccessFactors

- [x] **14.1** **Province preferite** al posto della città (`preferred_provinces`,
      `pipeline/places.py`, elenco ISTAT in `pipeline/comuni.csv`): filtro allo Stadio 0 e
      ricerca per capoluogo su Adzuna e JSearch. Si scelgono in Impostazioni, «Dove lavorare
      in sede». ARCHITECTURE.md §11quater e §11quinquies.
- [x] **14.2** **Board aziendali** in una tabella `board`, aggiunte dalla pagina «Aziende»
      incollando un URL: il task `verify_board` ne riconosce l'ATS. ARCHITECTURE.md §8bis.
- [x] **14.3** Adapter **SuccessFactors** (feed `googlefeed.xml`), con Technoprobe come prima
      board.
- [x] **14.4** CI su GitHub (`.github/workflows/ci.yml`): lint, tipi e test del worker su
      Windows, lint e tipi del web su Linux, `schema.ts` allineato ai modelli.

**Verifica:** la suite del worker copre le tre funzionalità (`test_places.py`,
`test_boards.py`, `test_successfactors.py`) senza database né rete.

---

## Verifica end-to-end

Al termine della Fase 8, il test completo si fa **dal telefono, con il PC acceso in
un'altra stanza**:

1. Apri l'URL Vercel e fai login con Google. Un account diverso deve essere respinto.
2. Verifica l'indicatore **worker online**.
3. In `/impostazioni`, accendi il toggle "Digest email". Premi "Aggiorna adesso". Entro
   un minuto parte la run: ingest da tutte le fonti attive, dedup, scoring, riga in `run`
   (visibile in `/cronologia`), digest inviato se almeno un annuncio nuovo supera la soglia.
4. Ordina per Match %, apri il drawer del primo risultato, controlla i gap evidenziati.
5. Premi **Candidati**. Il worker genera il CV: verifica che il PDF sia **di una pagina**,
   si chiami `Filippo_Nembrini_Resume.pdf` e sia scaricabile dal telefono via signed URL.
6. Approva il CV, poi premi **Invia candidatura** su un annuncio Greenhouse (Tier A):
   entro un minuto si apre sul PC un browser con il form precompilato, fermo prima
   del submit. Controllalo, premilo tu, poi torna sul telefono e premi **Segna come
   inviata**: solo a quel punto lo stato diventa "inviata" in tabella.
7. Spegni il worker e premi di nuovo **Invia candidatura** su un altro annuncio: il task
   deve restare in coda, l'indicatore diventare **offline**, e il task partire da solo
   alla riaccensione.
