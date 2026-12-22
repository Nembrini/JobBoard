"use client";

/**
 * Quando una pagina cade, di solito perché il database non risponde.
 *
 * Il messaggio dell'errore non si mostra: in produzione Next lo sostituisce con
 * uno generico. Il codice (`digest`) è quello che lo ritrova nei log di Vercel.
 */
export default function Errore({ error, retry }: { error: unknown; retry: () => void }) {
  const codice =
    error instanceof Error && "digest" in error && typeof error.digest === "string"
      ? error.digest
      : null;

  return (
    <main className="mx-auto w-full max-w-xl px-4 py-16 text-center">
      <h1 className="font-heading text-2xl font-semibold tracking-tight">Qualcosa non ha funzionato</h1>
      <p role="alert" className="text-muted-foreground mt-2 leading-relaxed">
        La pagina non si è caricata. Se il database non rispondeva, di solito basta riprovare.
      </p>
      {codice ? <p className="text-muted-foreground num mt-2 text-xs">Codice {codice}</p> : null}
      <button
        type="button"
        onClick={() => retry()}
        className="bg-primary text-primary-foreground hover:bg-primary/90 mt-6 inline-flex h-10 items-center rounded-lg px-4 text-sm font-medium"
      >
        Riprova
      </button>
    </main>
  );
}
