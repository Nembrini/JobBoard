"use server";

import { revalidatePath } from "next/cache";

import { requireApiSession } from "@/lib/dal";
import { markMatchSeen } from "@/lib/queries";

/** Una Server Action è un endpoint pubblico: sessione e id si verificano anche qui. */
export async function segnaVisto(matchId: number): Promise<void> {
  if (!(await requireApiSession())) return;
  if (!Number.isInteger(matchId) || matchId <= 0) return;
  // La lista si rinfresca solo se qualcosa è cambiato: riaprire un annuncio già
  // visto non deve rifare le sue query.
  if (await markMatchSeen(matchId)) revalidatePath("/");
}
