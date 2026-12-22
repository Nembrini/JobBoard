import Link from "next/link";

export const metadata = { title: "Pagina non trovata" };

/** Un indirizzo che non esiste. Niente dati qui: la vede anche chi non ha una sessione. */
export default function NonTrovata() {
  return (
    <main className="mx-auto w-full max-w-xl px-4 py-16 text-center">
      <h1 className="font-heading text-2xl font-semibold tracking-tight">Pagina non trovata</h1>
      <p className="text-muted-foreground mt-2 leading-relaxed">
        L&apos;indirizzo non corrisponde a nessun annuncio né a una pagina della dashboard.
      </p>
      <Link href="/" className="mt-6 inline-block text-sm font-medium underline underline-offset-4">
        Tutti gli annunci
      </Link>
    </main>
  );
}
