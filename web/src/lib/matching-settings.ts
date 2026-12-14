import "server-only";

import { eq, sql } from "drizzle-orm";
import { z } from "zod";

import { getDb } from "@/db";
import { candidateProfile, settings } from "@/db/schema";
import { requireApiSession } from "@/lib/dal";
import { getProfile } from "@/lib/profile";

/**
 * Le preferenze di città del matching, nella riga ``"matching"`` che legge il
 * worker (``pipeline.criteria``). Chiavi snake_case come nel JSON del worker.
 *
 * La riga contiene anche altri criteri (seniority, paesi, ...): si scrivono
 * solo le due chiavi di questa sezione, con ``||`` di JSONB, così un salvataggio
 * da qui non cancella il resto e non c'è una lettura-modifica-scrittura da
 * perdere contro un'altra scrittura.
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

const MATCHING_SETTING_KEY = "matching";

export const matchingCitySchema = z.strictObject({
  home_city: z.string().trim().max(120, "massimo 120 caratteri"),
  restrict_to_home_city: z.boolean(),
});

export type MatchingCity = z.infer<typeof matchingCitySchema>;

export async function getMatchingCity(): Promise<{
  valori: MatchingCity;
  /** La città che userebbe il worker a campo vuoto: profilo candidato, poi CV. */
  daCv: string | null;
}> {
  await guard();

  const righe = await getDb()
    .select()
    .from(settings)
    .where(eq(settings.key, MATCHING_SETTING_KEY))
    .limit(1);
  const v = (righe[0]?.value ?? {}) as Record<string, unknown>;

  const [cand] = await getDb().select({ city: candidateProfile.city }).from(candidateProfile).limit(1);
  const daCv = cand?.city?.trim() || (await getProfile())?.masterProfile?.contact.city?.trim() || null;

  return {
    valori: {
      home_city: typeof v.home_city === "string" ? v.home_city : "",
      restrict_to_home_city: typeof v.restrict_to_home_city === "boolean" ? v.restrict_to_home_city : true,
    },
    daCv,
  };
}

export async function saveMatchingCity(valori: MatchingCity): Promise<void> {
  await guard();

  await getDb()
    .insert(settings)
    .values({
      key: MATCHING_SETTING_KEY,
      value: valori,
      description: "Criteri di matching del worker",
      updatedAt: new Date(),
    })
    .onConflictDoUpdate({
      target: settings.key,
      set: {
        value: sql`coalesce(${settings.value}, '{}'::jsonb) || ${JSON.stringify(valori)}::jsonb`,
        updatedAt: new Date(),
      },
    });
}
