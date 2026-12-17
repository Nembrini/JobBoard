import "server-only";

import { eq, sql } from "drizzle-orm";
import { z } from "zod";

import { getDb } from "@/db";
import { candidateProfile, settings } from "@/db/schema";
import { COMUNE_SIGLA } from "@/lib/comuni-istat";
import { requireApiSession } from "@/lib/dal";
import { getProfile } from "@/lib/profile";
import { PROVINCE } from "@/lib/province-istat";

/**
 * Le province preferite del matching, nella riga ``"matching"`` che legge il
 * worker (``pipeline.criteria``). Chiavi snake_case come nel JSON del worker.
 *
 * La riga contiene anche altri criteri (seniority, paesi, ...): si scrivono
 * solo le chiavi di questa sezione, con ``||`` di JSONB, così un salvataggio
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
const SIGLE = new Set(PROVINCE.map((p) => p.sigla));

export const matchingPlacesSchema = z.strictObject({
  preferred_provinces: z
    .array(z.string().refine((s) => SIGLE.has(s), "sigla di provincia sconosciuta"))
    .max(SIGLE.size)
    .refine((l) => new Set(l).size === l.length, "provincia ripetuta"),
  restrict_to_home_city: z.boolean(),
});

export type MatchingPlaces = z.infer<typeof matchingPlacesSchema>;

/** Come ``places.chiave_luogo`` del worker: "Cassina de' Pecchi" = "cassina de pecchi". */
function chiaveLuogo(testo: string): string {
  const ascii = testo.normalize("NFKD").replace(/[^\x00-\x7f]/g, "").toLowerCase();
  return (ascii.match(/[a-z0-9]+/g) ?? []).join(" ").replace(/^citta di /, "");
}

function provinciaDi(citta: string | null | undefined): string | null {
  return citta ? (COMUNE_SIGLA[chiaveLuogo(citta)] ?? null) : null;
}

export async function getMatchingPlaces(): Promise<{
  valori: MatchingPlaces;
  /** Quello che usa il worker a lista vuota: la provincia della città del CV. */
  daCv: { citta: string; sigla: string | null } | null;
}> {
  await guard();

  const righe = await getDb()
    .select()
    .from(settings)
    .where(eq(settings.key, MATCHING_SETTING_KEY))
    .limit(1);
  const v = (righe[0]?.value ?? {}) as Record<string, unknown>;

  const [cand] = await getDb().select({ city: candidateProfile.city }).from(candidateProfile).limit(1);
  const citta = cand?.city?.trim() || (await getProfile())?.masterProfile?.contact.city?.trim() || null;

  // La riga salvata prima delle province ha ``home_city``: il worker la legge come
  // la sua provincia finché da qui non si salva la lista, e la si mostra uguale.
  let province = Array.isArray(v.preferred_provinces)
    ? v.preferred_provinces.filter((s): s is string => typeof s === "string" && SIGLE.has(s))
    : [];
  if (!("preferred_provinces" in v) && typeof v.home_city === "string") {
    const vecchia = provinciaDi(v.home_city);
    if (vecchia) province = [vecchia];
  }

  return {
    valori: {
      preferred_provinces: province,
      restrict_to_home_city: typeof v.restrict_to_home_city === "boolean" ? v.restrict_to_home_city : true,
    },
    daCv: citta ? { citta, sigla: provinciaDi(citta) } : null,
  };
}

export async function saveMatchingPlaces(valori: MatchingPlaces): Promise<void> {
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
        // ``home_city`` è la chiave di prima delle province: salvata la lista, non serve più.
        value: sql`(coalesce(${settings.value}, '{}'::jsonb) - 'home_city') || ${JSON.stringify(valori)}::jsonb`,
        updatedAt: new Date(),
      },
    });
}
