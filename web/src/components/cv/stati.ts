import type { ApplicationStatus } from "@/db/schema";

/**
 * Gli stati da cui il CV si può rigenerare, la stessa regola del worker.
 *
 * Da `submitted` in poi il PDF salvato è la copia che l'azienda ha ricevuto:
 * rigenerare la sovrascriverebbe. Sta in un file a sé perché serve sia alla
 * Server Action sia al bottone, che gira nel browser.
 */
export const STATI_RIGENERABILI: ApplicationStatus[] = [
  "draft",
  "cv_ready",
  "approved",
  "needs_human",
];
