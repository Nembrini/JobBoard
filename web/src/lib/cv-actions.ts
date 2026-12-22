"use server";

import { revalidatePath } from "next/cache";

import { STATI_RIGENERABILI } from "@/components/cv/stati";
import {
  approveApplication,
  getApplicationStatus,
  getStatoInvio,
  markApplicationSubmitted,
} from "@/lib/applications";
import { requireApiSession } from "@/lib/dal";
import { enqueueTask } from "@/lib/tasks";

/**
 * Le due azioni della sezione CV di un annuncio: **Rigenera** e **Approva**.
 *
 * Come in `profile-actions.ts`, ogni azione verifica la sessione prima di
 * scrivere: una Server Action è un endpoint pubblico, e il bottone dietro il
 * login non la protegge.
 */

/** L'argomento arriva dalla rete: il tipo TypeScript non garantisce niente. */
function idValido(matchId: number): boolean {
  return Number.isInteger(matchId) && matchId > 0;
}

export type EsitoCv =
  | { ok: true; taskId: number; giaInCoda: boolean }
  | { ok: false; errore: string };

/**
 * Accoda la generazione del CV per un annuncio.
 *
 * La deduplica di `enqueueTask` conta anche il payload, quindi due click sullo
 * stesso annuncio danno un task solo, mentre due annunci diversi restano due
 * lavori distinti. È il caso che rende utile quella regola: qui il payload non
 * è vuoto.
 */
export async function generaCv(matchId: number): Promise<EsitoCv> {
  if (!(await requireApiSession())) return { ok: false, errore: "non autorizzato" };
  if (!idValido(matchId)) return { ok: false, errore: "annuncio non valido" };

  try {
    // Il worker rifiuta comunque: qui si evita di accodare un lavoro che fallirà.
    const stato = await getApplicationStatus(matchId);
    if (stato !== null && !STATI_RIGENERABILI.includes(stato)) {
      return {
        ok: false,
        errore: `la candidatura è in stato "${stato}": il CV inviato non si rigenera`,
      };
    }

    const { id, giaInCoda } = await enqueueTask("generate_cv", { match_id: matchId });
    revalidatePath(`/annuncio/${matchId}`);
    return { ok: true, taskId: id, giaInCoda };
  } catch (errore) {
    return {
      ok: false,
      errore: errore instanceof Error ? errore.message : "accodamento fallito",
    };
  }
}

export type EsitoApprovazione = { ok: true } | { ok: false; errore: string };

/**
 * Approva il CV generato: la candidatura entra in coda per l'invio.
 *
 * **Approvare non invia niente.** L'invio è la Fase 7, con i suoi guardrail —
 * dry-run globale, cap giornaliero, conferma alla prima candidatura verso ogni
 * azienda nuova. Qui si registra solo che il documento è stato letto e va bene,
 * che è la decisione che solo una persona può prendere.
 *
 * `versione` è l'`aggiornatoIl` del CV che la pagina sta mostrando.
 */
export async function approvaCandidatura(
  matchId: number,
  versione: Date,
): Promise<EsitoApprovazione> {
  if (!(await requireApiSession())) return { ok: false, errore: "non autorizzato" };

  if (!idValido(matchId)) return { ok: false, errore: "annuncio non valido" };
  if (!(versione instanceof Date) || Number.isNaN(versione.getTime())) {
    return { ok: false, errore: "versione del CV mancante: ricarica la pagina" };
  }

  try {
    if (!(await approveApplication(matchId, versione))) {
      // Rifiutare invece di riscrivere: se la candidatura è già stata inviata o
      // rifiutata, riportarla ad "approvata" nasconderebbe cos'è successo.
      const stato = await getApplicationStatus(matchId);
      return {
        ok: false,
        errore:
          stato === null
            ? "non c'è ancora un CV da approvare"
            : stato === "cv_ready"
              ? "il CV è stato rigenerato dopo che hai aperto questa pagina: rileggi quello nuovo, poi approvalo"
              : `la candidatura è in stato "${stato}": non si approva da qui`,
      };
    }
  } catch (errore) {
    return { ok: false, errore: errore instanceof Error ? errore.message : "approvazione fallita" };
  }

  revalidatePath(`/annuncio/${matchId}`);
  revalidatePath("/");
  return { ok: true };
}

export type EsitoInvio =
  | { ok: true; taskId: number; giaInCoda: boolean }
  | { ok: false; errore: string; richiedeConfermaAzienda?: boolean };

/**
 * Accoda la preparazione della candidatura (Fase 7): il worker apre il
 * browser, compila il form, si ferma. **Non spedisce niente da sola** — vedi
 * il docstring di `apply_to_job` nel worker.
 *
 * `confermaNuovaAzienda` arriva dal dialogo che la UI mostra solo quando
 * `getStatoInvio` dice che questa sarebbe la prima candidatura verso
 * l'azienda dell'annuncio: senza quella conferma il worker si ferma da solo
 * e il messaggio d'errore lo dice, cosi' il chiamante sa quando riproporre il
 * dialogo invece di limitarsi a mostrare un errore generico.
 */
export async function inviaCandidatura(
  matchId: number,
  confermaNuovaAzienda = false,
): Promise<EsitoInvio> {
  if (!(await requireApiSession())) return { ok: false, errore: "non autorizzato" };
  if (!idValido(matchId)) return { ok: false, errore: "annuncio non valido" };

  const stato = await getStatoInvio(matchId);
  if (stato === null) return { ok: false, errore: "non c'è ancora un CV approvato da inviare" };
  if (stato.status !== "approved" && stato.status !== "needs_human") {
    return { ok: false, errore: `la candidatura è in stato "${stato.status}": non si prepara da qui` };
  }
  if (stato.primaVoltaPerQuestaAzienda && confermaNuovaAzienda !== true) {
    return {
      ok: false,
      errore: "prima candidatura verso questa azienda: conferma per procedere",
      richiedeConfermaAzienda: true,
    };
  }

  try {
    const { id, giaInCoda } = await enqueueTask("apply", {
      match_id: matchId,
      confirmed_new_company: stato.primaVoltaPerQuestaAzienda && confermaNuovaAzienda === true,
    });
    revalidatePath(`/annuncio/${matchId}`);
    return { ok: true, taskId: id, giaInCoda };
  } catch (errore) {
    return {
      ok: false,
      errore: errore instanceof Error ? errore.message : "accodamento fallito",
    };
  }
}

export type EsitoConferma = { ok: true } | { ok: false; errore: string };

/**
 * Segna la candidatura come spedita, **dopo** che l'hai spedita tu premendo
 * invia nel browser che il worker ha aperto. Un click esplicito, mai un
 * effetto collaterale: vedi il docstring di `markApplicationSubmitted`.
 */
export async function segnaCandidaturaInviata(matchId: number): Promise<EsitoConferma> {
  if (!(await requireApiSession())) return { ok: false, errore: "non autorizzato" };
  if (!idValido(matchId)) return { ok: false, errore: "annuncio non valido" };

  try {
    const esito = await markApplicationSubmitted(matchId);
    if (esito === null) {
      return { ok: false, errore: "la candidatura non è pronta per essere segnata come inviata" };
    }
  } catch (errore) {
    return { ok: false, errore: errore instanceof Error ? errore.message : "operazione fallita" };
  }

  revalidatePath(`/annuncio/${matchId}`);
  revalidatePath("/");
  return { ok: true };
}
