"use server";

import { revalidatePath } from "next/cache";

import {
  decidiProposta,
  idBoardSchema,
  insertBoard,
  nomeBoardSchema,
  pausaBoardSchema,
  rimettiDaVerificare,
  setBoardNome,
  setBoardPausa,
  urlBoardSchema,
} from "@/lib/boards";
import { requireApiSession } from "@/lib/dal";
import { enqueueTask } from "@/lib/tasks";

/**
 * Le azioni della pagina «Aziende». Come in `settings-actions.ts`: una Server
 * Action è un endpoint pubblico, quindi sessione e input si verificano prima di
 * ogni scrittura, anche se a chiamarla è un bottone nostro.
 */

export type Esito = { ok: true } | { ok: false; errore: string };

async function esegui(lavoro: () => Promise<string | null>): Promise<Esito> {
  if (!(await requireApiSession())) return { ok: false, errore: "non autorizzato" };
  try {
    const errore = await lavoro();
    if (errore) return { ok: false, errore };
  } catch (e) {
    return { ok: false, errore: e instanceof Error ? e.message : "operazione fallita" };
  }
  revalidatePath("/aziende");
  return { ok: true };
}

function primoErrore(e: { issues: { message: string }[] }): string {
  return e.issues[0]?.message ?? "dati non validi";
}

/** Salva l'URL «da verificare» e chiede al worker di riconoscerne l'ATS. */
export async function aggiungiBoard(dati: unknown): Promise<Esito> {
  return esegui(async () => {
    const input = urlBoardSchema.safeParse(dati);
    if (!input.success) return primoErrore(input.error);
    const id = await insertBoard(input.data.url);
    if (id === null) return "Questa board è già in elenco.";
    await enqueueTask("verify_board", { board_id: id });
    return null;
  });
}

export async function pausaBoard(dati: unknown): Promise<Esito> {
  return esegui(async () => {
    const input = pausaBoardSchema.safeParse(dati);
    if (!input.success) return primoErrore(input.error);
    const fatto = await setBoardPausa(input.data.id, input.data.pausa);
    return fatto ? null : "Lo stato della board è cambiato: ricarica la pagina.";
  });
}

/** Rilancia il riconoscimento dell'ATS. Con un task già in coda non ne crea un altro. */
export async function riverificaBoard(dati: unknown): Promise<Esito> {
  return esegui(async () => {
    const input = idBoardSchema.safeParse(dati);
    if (!input.success) return primoErrore(input.error);
    if (!(await rimettiDaVerificare(input.data.id))) {
      return "Lo stato della board è cambiato: ricarica la pagina.";
    }
    await enqueueTask("verify_board", { board_id: input.data.id });
    return null;
  });
}

export async function approvaBoard(dati: unknown): Promise<Esito> {
  return esegui(async () => {
    const input = idBoardSchema.safeParse(dati);
    if (!input.success) return primoErrore(input.error);
    if (!(await decidiProposta(input.data.id, true))) return "Proposta non più in attesa.";
    await enqueueTask("verify_board", { board_id: input.data.id });
    return null;
  });
}

export async function rifiutaBoard(dati: unknown): Promise<Esito> {
  return esegui(async () => {
    const input = idBoardSchema.safeParse(dati);
    if (!input.success) return primoErrore(input.error);
    return (await decidiProposta(input.data.id, false)) ? null : "Proposta non più in attesa.";
  });
}

export async function rinominaBoard(dati: unknown): Promise<Esito> {
  return esegui(async () => {
    const input = nomeBoardSchema.safeParse(dati);
    if (!input.success) return primoErrore(input.error);
    return (await setBoardNome(input.data.id, input.data.nome)) ? null : "Board non trovata.";
  });
}
