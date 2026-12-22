import "server-only";

import { and, asc, eq, inArray, ne, sql } from "drizzle-orm";
import { z } from "zod";

import { getDb } from "@/db";
import { board, type AtsType, type BoardStatus } from "@/db/schema";
import { requireApiSession, requireSession } from "@/lib/dal";

/**
 * Le board aziendali della pagina «Aziende»: la tabella `board` letta e scritta
 * dalla dashboard.
 *
 * La dashboard non riconosce l'ATS: salva l'URL «da verificare» e accoda
 * `verify_board`, perché le firme degli ATS vivono solo nel worker
 * (`sources/ats.py::riconosci_board`) e quella di SuccessFactors richiede di
 * scaricare la pagina. Qui si cambia solo lo stato che decide Filippo: pausa,
 * approvazione, rifiuto, nome.
 */

export class NotAuthorized extends Error {
  constructor() {
    super("non autorizzato");
  }
}

async function guard() {
  if (!(await requireApiSession())) throw new NotAuthorized();
}

export type BoardVista = {
  id: number;
  url: string;
  atsType: AtsType;
  nome: string;
  nomeCorretto: string | null;
  status: BoardStatus;
  origin: "manual" | "proposed";
  lastError: string | null;
  failedRuns: number;
};

/** Le board da mostrare: tutte tranne le proposte rifiutate. */
export async function getBoards(): Promise<BoardVista[]> {
  await requireSession();
  const righe = await getDb()
    .select()
    .from(board)
    .where(ne(board.status, "rejected"))
    .orderBy(asc(board.createdAt));
  return righe.map((r) => ({
    id: r.id,
    url: r.url,
    atsType: r.atsType,
    nome: r.company ?? nomeDaToken(r.token) ?? hostname(r.url),
    nomeCorretto: r.company,
    status: r.status,
    origin: r.origin,
    lastError: r.lastError,
    failedRuns: r.failedRuns,
  }));
}

/** Come `AtsBoardAdapter.company_name` lato worker, quando l'ATS non dà il nome. */
function nomeDaToken(token: string | null): string | null {
  if (!token) return null;
  return token.replace(/-/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

function hostname(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return url;
  }
}

/** Un URL incollato com'è: senza schema si assume https, come fa il browser. */
export const urlBoardSchema = z.strictObject({
  url: z
    .string()
    .trim()
    .min(1, "Incolla l'indirizzo della pagina lavora-con-noi.")
    .max(500, "Indirizzo troppo lungo.")
    .transform((v) => (/^https?:\/\//i.test(v) ? v : `https://${v}`))
    .pipe(z.httpUrl({ error: "Non sembra un indirizzo web." })),
});

export const idBoardSchema = z.strictObject({ id: z.number().int().positive() });

export const pausaBoardSchema = z.strictObject({
  id: z.number().int().positive(),
  pausa: z.boolean(),
});

export const nomeBoardSchema = z.strictObject({
  id: z.number().int().positive(),
  nome: z.string().trim().max(300, "Nome troppo lungo."),
});

/** Una board nuova, «da verificare». `null` se l'URL c'era già. */
export async function insertBoard(url: string): Promise<number | null> {
  await guard();
  const righe = await getDb()
    .insert(board)
    .values({ url, status: "to_verify", origin: "manual" })
    .onConflictDoNothing({ target: board.url })
    .returning({ id: board.id });
  return righe[0]?.id ?? null;
}

/**
 * Pausa e ripresa. Riprendendo, una board torna seguita se l'ATS è noto e in
 * attesa se no: è lo stesso giudizio del worker, già scritto in `ats_type`.
 */
export async function setBoardPausa(id: number, pausa: boolean): Promise<boolean> {
  await guard();
  const righe = await getDb()
    .update(board)
    .set(
      pausa
        ? { status: "paused", updatedAt: new Date() }
        : {
            status: sql`case when ${board.atsType} = 'unknown' then 'pending' else 'followed' end`,
            updatedAt: new Date(),
          },
    )
    .where(
      and(
        eq(board.id, id),
        inArray(board.status, pausa ? ["followed", "pending"] : ["paused"]),
      ),
    )
    .returning({ id: board.id });
  return righe.length > 0;
}

/**
 * Rimanda al worker una board «in attesa»: ci finisce anche per un sito giù al
 * momento della verifica, e reincollare l'URL non serve perché c'è già. Vale pure
 * per una «da verificare», rimasta tale se il suo task è fallito. L'errore vecchio
 * si azzera qui: il worker non lo fa quando l'ATS resta sconosciuto.
 */
export async function rimettiDaVerificare(id: number): Promise<boolean> {
  await guard();
  const righe = await getDb()
    .update(board)
    .set({ status: "to_verify", lastError: null, updatedAt: new Date() })
    .where(and(eq(board.id, id), inArray(board.status, ["pending", "to_verify"])))
    .returning({ id: board.id });
  return righe.length > 0;
}

/**
 * Esito di Filippo su una board proposta. Approvata torna «da verificare»: è il
 * worker a decidere se diventa seguita o in attesa, come per una incollata.
 */
export async function decidiProposta(id: number, approvata: boolean): Promise<boolean> {
  await guard();
  const righe = await getDb()
    .update(board)
    .set({ status: approvata ? "to_verify" : "rejected", updatedAt: new Date() })
    .where(and(eq(board.id, id), eq(board.status, "proposed")))
    .returning({ id: board.id });
  return righe.length > 0;
}

/** Il nome corretto a mano. Vuoto torna al nome dato dall'ATS o dal token. */
export async function setBoardNome(id: number, nome: string): Promise<boolean> {
  await guard();
  const righe = await getDb()
    .update(board)
    .set({ company: nome || null, updatedAt: new Date() })
    .where(eq(board.id, id))
    .returning({ id: board.id });
  return righe.length > 0;
}
