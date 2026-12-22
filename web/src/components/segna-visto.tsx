"use client";

import { useEffect } from "react";

import { segnaVisto } from "@/lib/visto-actions";

/**
 * Segna l'annuncio come visto quando il dettaglio è aperto **davvero**.
 *
 * Non si scrive durante il render sul server: Next preleva le pagine in
 * anticipo, e tutta la lista risulterebbe letta. Un effetto gira solo quando la
 * pagina è montata nel browser — dal drawer, da un link nella mail o in una
 * scheda nuova.
 */
export function SegnaVisto({ matchId }: { matchId: number }) {
  useEffect(() => {
    // Se fallisce resta «nuovo»: non vale un errore sopra l'annuncio che si sta leggendo.
    void segnaVisto(matchId).catch(() => {});
  }, [matchId]);

  return null;
}
