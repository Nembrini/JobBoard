/** Il massimo della colonna `integer` di Postgres. */
const MASSIMO = 2_147_483_647;

/**
 * L'id di un match preso dall'URL, o `null` se non può esserlo.
 *
 * `/annuncio/abc` passava `NaN` alla query, e un numero oltre il massimo della
 * colonna la fa fallire allo stesso modo: un errore 500 al posto di un 404.
 */
export function matchIdDaUrl(id: string): number | null {
  const numero = Number(id);
  return /^[1-9]\d*$/.test(id) && numero <= MASSIMO ? numero : null;
}
