import "server-only";

import { and, count, eq, exists, isNotNull, or, sql } from "drizzle-orm";

import { getDb } from "@/db";
import {
  application,
  applicationEvent,
  job,
  match,
  type ApplicationStatus,
  type ApplicationTier,
} from "@/db/schema";
import { getApplicantInfo } from "@/lib/applicant-info-store";
import { requireApiSession } from "@/lib/dal";
import { getProfile } from "@/lib/profile";

/**
 * Il CV su misura come lo legge la dashboard.
 *
 * Il documento lo scrive il worker (Fase 6), qui si fa una cosa sola: mostrarlo
 * in modo che si possa **decidere se spedirlo**. Da qui il diff: il PDF da solo
 * si può leggere, ma per fidarsi serve vedere accanto a ogni frase riscritta
 * quella del CV originale da cui viene. Il validatore garantisce che una fonte
 * ci sia; il diff è come si controlla, in dieci secondi invece che rileggendo
 * due documenti.
 */

export class NotAuthorized extends Error {
  constructor() {
    super("non autorizzato");
  }
}

async function guard() {
  const session = await requireApiSession();
  if (!session) throw new NotAuthorized();
}

/** La forma di `application.cv_payload`, cioè l'output di `ai/tailor.py`. */
type CvPayload = {
  top_keywords?: unknown;
  summary?: unknown;
  experience?: unknown;
  skills?: { hard?: unknown; soft?: unknown };
  additional_info?: unknown;
};

export type BulletRiscritto = {
  /** Il testo generato, quello che finisce nel PDF. */
  testo: string;
  /** Il bullet del profilo da cui dichiara di venire, se esiste ancora. */
  originale: string | null;
  sourceId: string;
};

export type EsperienzaRiscritta = {
  id: string;
  ruolo: string;
  azienda: string;
  bullets: BulletRiscritto[];
};

export type CompetenzaScritta = {
  /** Come compare nel PDF. */
  testo: string;
  /** La voce del profilo che la giustifica, solo se scritta diversamente. */
  fonte: string | null;
};

export type InformazioneAggiuntiva = {
  testo: string;
  sourceId: string;
  /** La voce del pool da cui dichiara di venire, `null` se non c'è più. */
  fonte: string | null;
};

export type CvGenerato = {
  status: ApplicationStatus;
  storagePath: string | null;
  lingua: string | null;
  /** Quante compressioni sono servite per stare in una pagina. */
  compressioni: number | null;
  keywords: string[];
  summary: string;
  /** Il summary del profilo master, per confronto. Può non esserci. */
  summaryOriginale: string | null;
  esperienze: EsperienzaRiscritta[];
  skills: { hard: CompetenzaScritta[]; soft: CompetenzaScritta[] };
  informazioni: InformazioneAggiuntiva[];
  /** Il pool non supera la validazione: una fonte assente non vuol dire cancellata. */
  poolIllegibile: boolean;
  /** Anche la versione del documento: l'approvazione la riporta indietro. */
  aggiornatoIl: Date;
};

/**
 * Il CV generato per un annuncio, già ricucito con il profilo master.
 *
 * La ricucitura avviene qui e non nel componente perché richiede una seconda
 * lettura dal database — il profilo — e i componenti non interrogano il
 * database: lo fa questo livello, che è anche quello che verifica la sessione.
 */
export async function getGeneratedCv(matchId: number): Promise<CvGenerato | null> {
  await guard();

  const righe = await getDb()
    .select()
    .from(application)
    .where(eq(application.matchId, matchId))
    .limit(1);

  const riga = righe[0];
  if (!riga?.cvPayload) return null;

  const payload = riga.cvPayload as CvPayload;
  const [profilo, pool] = await Promise.all([getProfile(), getApplicantInfo()]);
  const master = profilo?.masterProfile ?? null;

  // Indici per il diff. Un id che non c'è più significa che il profilo è stato
  // modificato dopo la generazione: si mostra il testo generato senza originale
  // a fianco, invece di far sparire la riga.
  const bulletOriginali = new Map<string, string>();
  const esperienzeOriginali = new Map<string, { ruolo: string; azienda: string }>();
  for (const esperienza of master?.experiences ?? []) {
    esperienzeOriginali.set(esperienza.id, {
      ruolo: esperienza.role,
      azienda: esperienza.company,
    });
    for (const bullet of esperienza.bullets ?? []) {
      bulletOriginali.set(bullet.id, bullet.text);
    }
  }

  return {
    status: riga.status,
    storagePath: riga.cvStoragePath,
    lingua: riga.cvLanguage,
    compressioni: riga.cvFitIterations,
    keywords: stringhe(payload.top_keywords).slice(0, 5),
    summary: typeof payload.summary === "string" ? payload.summary : "",
    summaryOriginale: master?.summary ?? null,
    esperienze: esperienze(payload.experience, bulletOriginali, esperienzeOriginali),
    skills: {
      hard: skill(payload.skills?.hard),
      soft: skill(payload.skills?.soft),
    },
    informazioni: informazioni(
      payload.additional_info,
      new Map(pool.bank.items.map((voce) => [voce.id, `${voce.label}: ${voce.text}`])),
    ),
    poolIllegibile: pool.invalido !== null,
    aggiornatoIl: riga.updatedAt,
  };
}

/**
 * Approva il CV: la candidatura passa in coda per l'invio (Fase 7).
 *
 * Solo da `cv_ready`. Approvare una candidatura già inviata non vuol dire
 * niente, e riportarla indietro nel ciclo di vita nasconderebbe il fatto che è
 * partita davvero. La condizione sta nella query: fra una lettura e la
 * scrittura il worker può aver cambiato lo stato. `false` se non ha aggiornato.
 *
 * `versione` è l'`aggiornatoIl` del CV mostrato: una scheda rimasta aperta mentre
 * il CV veniva rigenerato altrove approverebbe un documento mai letto. In
 * `cv_ready` tocca la riga solo la generazione. Il confronto è al millisecondo
 * perché `updated_at` ha i microsecondi e `Date` li perde: con un'uguaglianza
 * secca non si approverebbe mai niente.
 */
export async function approveApplication(matchId: number, versione: Date): Promise<boolean> {
  await guard();

  const aggiornate = await getDb()
    .update(application)
    .set({ status: "approved", updatedAt: new Date() })
    .where(
      and(
        eq(application.matchId, matchId),
        eq(application.status, "cv_ready"),
        sql`date_trunc('milliseconds', ${application.updatedAt}) = ${versione.toISOString()}::timestamptz`,
      ),
    )
    .returning({ id: application.id });

  return aggiornate.length > 0;
}

/** Lo stato attuale, per decidere se l'approvazione è ancora possibile. */
export async function getApplicationStatus(matchId: number): Promise<ApplicationStatus | null> {
  await guard();

  const righe = await getDb()
    .select({ status: application.status })
    .from(application)
    .where(eq(application.matchId, matchId))
    .limit(1);

  return righe[0]?.status ?? null;
}

export type StatoInvio = {
  status: ApplicationStatus;
  tier: ApplicationTier;
  /** `true` finché verso questa azienda non è partita una candidatura né è stato
   *  aperto un form: la UI mostra il dialogo di conferma solo in questo caso. */
  primaVoltaPerQuestaAzienda: boolean;
  /** L'ultima preparazione era in `DRY_RUN`: nessun browser è stato aperto. */
  provaAVuoto: boolean;
  /** Da aprire a mano quando non c'è un form (Tier C). */
  linkAnnuncio: string;
  /** L'indirizzo che il worker apre e compila, `null` se non c'è un form diretto. */
  linkForm: string | null;
};

/**
 * Quello che serve alla UI per decidere quale bottone mostrare e se chiedere
 * conferma prima di accodare la preparazione (Fase 7.5): stato, tier deciso
 * dal worker all'ultima preparazione, e se questa sarebbe la prima
 * candidatura verso l'azienda dell'annuncio.
 */
export async function getStatoInvio(matchId: number): Promise<StatoInvio | null> {
  await guard();

  const righe = await getDb()
    .select({
      status: application.status,
      tier: application.tier,
      companyNormalized: job.companyNormalized,
      wasDryRun: application.wasDryRun,
      applyUrl: job.applyUrl,
      url: job.url,
    })
    .from(application)
    .innerJoin(match, eq(match.id, application.matchId))
    .innerJoin(job, eq(job.id, match.jobId))
    .where(eq(application.matchId, matchId))
    .limit(1);

  const riga = righe[0];
  if (!riga) return null;

  // La stessa regola del worker (`apply_to_job`): un CV generato e mai spedito
  // non è un contatto con l'azienda, e nemmeno una prova a vuoto o un Tier C,
  // che scrivono `prepared` senza aprire nessun form. Questa candidatura conta
  // come le altre: per riaprire il suo form non serve una seconda conferma.
  const formAperto = getDb()
    .select({ id: applicationEvent.id })
    .from(applicationEvent)
    .where(
      and(
        eq(applicationEvent.applicationId, application.id),
        eq(applicationEvent.eventType, "prepared"),
        sql`${applicationEvent.payload} ->> 'dry_run' = 'false'`,
        sql`${applicationEvent.payload} ->> 'tier' <> 'c_manual'`,
      ),
    );
  const precedenti = await getDb()
    .select({ n: count() })
    .from(application)
    .innerJoin(match, eq(match.id, application.matchId))
    .innerJoin(job, eq(job.id, match.jobId))
    .where(
      and(
        eq(job.companyNormalized, riga.companyNormalized),
        or(isNotNull(application.submittedAt), exists(formAperto)),
      ),
    );

  return {
    status: riga.status,
    tier: riga.tier,
    primaVoltaPerQuestaAzienda: (precedenti[0]?.n ?? 0) === 0,
    provaAVuoto: riga.wasDryRun,
    linkAnnuncio: riga.applyUrl ?? riga.url,
    // `||` come il router del worker: un link vuoto è un Tier C, non un form.
    linkForm: riga.applyUrl || null,
  };
}

/**
 * Segna la candidatura come spedita **dopo che l'hai spedita tu**, cliccando
 * invia nel browser che il worker ha aperto e precompilato. Nessun codice
 * automatico chiama questa funzione: è l'unico punto che scrive
 * `application.status = 'submitted'` e `match.status = 'applied'`, ed è
 * apposta un click esplicito e non un effetto collaterale di un'altra azione.
 *
 * Solo da `needs_human`: da `draft` o `approved` vorrebbe dire dichiarare
 * spedito qualcosa che il worker non ha nemmeno preparato, da uno stato
 * terminale riscriverebbe una storia già chiusa. E non dopo una prova a vuoto,
 * dove nessun form è stato aperto; il Tier C fa eccezione perché lì ci si
 * candida comunque a mano. Le condizioni stanno nella query di aggiornamento.
 */
export async function markApplicationSubmitted(
  matchId: number,
): Promise<ApplicationStatus | null> {
  await guard();

  return getDb().transaction(async (tx) => {
    const adesso = new Date();
    const [riga] = await tx
      .update(application)
      .set({ status: "submitted", submittedAt: adesso, updatedAt: adesso })
      .where(
        and(
          eq(application.matchId, matchId),
          eq(application.status, "needs_human"),
          or(eq(application.wasDryRun, false), eq(application.tier, "c_manual")),
        ),
      )
      .returning({ id: application.id });
    if (!riga) return null;

    await tx.insert(applicationEvent).values({
      applicationId: riga.id,
      eventType: "submitted",
      occurredAt: adesso,
      note: "confermato dalla dashboard dopo l'invio nel browser",
    });
    await tx.update(match).set({ status: "applied", updatedAt: adesso }).where(eq(match.id, matchId));

    return "submitted";
  });
}

function stringhe(valore: unknown): string[] {
  return Array.isArray(valore) ? valore.filter((v): v is string => typeof v === "string") : [];
}

/**
 * Le competenze si stampano come `text`, non come `source`.
 *
 * `source` è la voce del profilo che le giustifica e nel PDF non compare. Si
 * mostra solo quando differisce: ripeterla identica farebbe leggere due volte
 * la stessa cosa, mentre "Teamwork" da "Lavoro in team" va visto.
 */
function skill(valore: unknown): CompetenzaScritta[] {
  if (!Array.isArray(valore)) return [];
  return valore.flatMap((voce) => {
    const { text, source } = (typeof voce === "string" ? { text: voce } : (voce ?? {})) as {
      text?: unknown;
      source?: unknown;
    };
    if (typeof text !== "string") return [];
    return [{ testo: text, fonte: typeof source === "string" && source !== text ? source : null }];
  });
}

function informazioni(valore: unknown, pool: Map<string, string>): InformazioneAggiuntiva[] {
  if (!Array.isArray(valore)) return [];
  return valore.flatMap((voce) => {
    const { text, source_id: sourceId } = (voce ?? {}) as { text?: unknown; source_id?: unknown };
    if (typeof text !== "string") return [];
    // Il PDF stampa la frase anche senza un id leggibile: si mostra comunque.
    const id = typeof sourceId === "string" ? sourceId : "";
    return [{ testo: text, sourceId: id, fonte: pool.get(id) ?? null }];
  });
}

function esperienze(
  valore: unknown,
  bulletOriginali: Map<string, string>,
  esperienzeOriginali: Map<string, { ruolo: string; azienda: string }>,
): EsperienzaRiscritta[] {
  if (!Array.isArray(valore)) return [];

  const voci: EsperienzaRiscritta[] = [];
  for (const grezza of valore) {
    if (typeof grezza !== "object" || grezza === null) continue;
    const id = (grezza as { id?: unknown }).id;
    if (typeof id !== "string") continue;

    const fonte = esperienzeOriginali.get(id);
    const bullets = Array.isArray((grezza as { bullets?: unknown }).bullets)
      ? ((grezza as { bullets: unknown[] }).bullets)
      : [];

    voci.push({
      id,
      ruolo: fonte?.ruolo ?? id,
      azienda: fonte?.azienda ?? "",
      bullets: bullets.flatMap((b) => {
        if (typeof b !== "object" || b === null) return [];
        const testo = (b as { text?: unknown }).text;
        const sourceId = (b as { source_id?: unknown }).source_id;
        if (typeof testo !== "string" || typeof sourceId !== "string") return [];
        return [{ testo, sourceId, originale: bulletOriginali.get(sourceId) ?? null }];
      }),
    });
  }
  return voci;
}
