"use client";

import { useState, useTransition } from "react";
import { CircleAlert } from "lucide-react";

import {
  aggiungiBoard,
  approvaBoard,
  pausaBoard,
  rifiutaBoard,
  rinominaBoard,
  riverificaBoard,
  type Esito,
} from "@/lib/board-actions";
import type { BoardVista } from "@/lib/boards";

/**
 * Il contenuto della pagina «Aziende»: il campo per incollare un URL e i due
 * elenchi, seguite e proposte.
 *
 * «In errore» non è uno stato salvato: è una board seguita con giri falliti.
 * Resta seguita — nessuna pausa automatica — e mostra l'ultimo messaggio.
 */
export function BoardsPanel({ boards }: { boards: BoardVista[] }) {
  const [pending, startTransition] = useTransition();
  const [errore, setErrore] = useState<string | null>(null);
  const [url, setUrl] = useState("");

  function esegui(azione: () => Promise<Esito>, dopo?: () => void) {
    setErrore(null);
    startTransition(async () => {
      const esito = await azione();
      if (esito.ok) dopo?.();
      else setErrore(esito.errore);
    });
  }

  const seguite = boards.filter((b) => b.status !== "proposed");
  const proposte = boards.filter((b) => b.status === "proposed");

  return (
    <div className="space-y-8">
      <form
        className="space-y-2 rounded-xl border p-5"
        onSubmit={(e) => {
          e.preventDefault();
          esegui(() => aggiungiBoard({ url }), () => setUrl(""));
        }}
      >
        <label htmlFor="url-board" className="font-medium">
          Segui una board
        </label>
        <p className="text-muted-foreground text-sm leading-relaxed">
          L&apos;indirizzo della pagina lavora-con-noi, per esempio{" "}
          <span className="num">jobs.lever.co/azienda</span>. Il worker ne riconosce l&apos;ATS
          appena è acceso.
        </p>
        <div className="flex gap-2">
          <input
            id="url-board"
            type="text"
            inputMode="url"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://…"
            className="border-input bg-background h-10 min-w-0 flex-1 rounded-lg border px-3 text-sm"
          />
          <button
            type="submit"
            disabled={pending || !url.trim()}
            className="bg-primary text-primary-foreground inline-flex h-10 items-center rounded-lg px-4 text-sm font-medium disabled:opacity-50"
          >
            Aggiungi
          </button>
        </div>
        {errore ? (
          <p role="alert" className="text-destructive inline-flex items-center gap-1.5 text-sm">
            <CircleAlert className="size-4" />
            {errore}
          </p>
        ) : null}
      </form>

      <section className="space-y-3">
        <h2 className="font-medium">Board seguite</h2>
        {seguite.length === 0 ? (
          <p className="text-muted-foreground text-sm">Nessuna board seguita.</p>
        ) : (
          <ul className="divide-y rounded-xl border">
            {seguite.map((b) => (
              <li key={b.id} className="flex flex-wrap items-start gap-4 p-4">
                <Intestazione board={b} disabilitato={pending} esegui={esegui} />
                {b.status === "pending" || b.status === "to_verify" ? (
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => esegui(() => riverificaBoard({ id: b.id }))}
                    className="border-border inline-flex h-8 items-center rounded-lg border px-3 text-sm font-medium disabled:opacity-50"
                  >
                    Riverifica
                  </button>
                ) : null}
                {b.status === "followed" || b.status === "pending" || b.status === "paused" ? (
                  <button
                    type="button"
                    role="switch"
                    aria-checked={b.status !== "paused"}
                    aria-label={`Leggi ${b.nome}`}
                    title={b.status === "paused" ? "In pausa: riprendi" : "Metti in pausa"}
                    disabled={pending}
                    onClick={() => esegui(() => pausaBoard({ id: b.id, pausa: b.status !== "paused" }))}
                    className={`relative ml-auto h-7 w-12 shrink-0 rounded-full transition-colors disabled:opacity-50 ${
                      b.status !== "paused" ? "bg-primary" : "bg-muted"
                    }`}
                  >
                    <span
                      className={`absolute top-1 left-0 size-5 rounded-full bg-white shadow transition-transform ${
                        b.status !== "paused" ? "translate-x-6" : "translate-x-1"
                      }`}
                    />
                  </button>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="space-y-3">
        <h2 className="font-medium">Board proposte</h2>
        {proposte.length === 0 ? (
          <p className="text-muted-foreground text-sm">Nessuna proposta in attesa.</p>
        ) : (
          <ul className="divide-y rounded-xl border">
            {proposte.map((b) => (
              <li key={b.id} className="flex flex-wrap items-start gap-4 p-4">
                <Intestazione board={b} disabilitato={pending} esegui={esegui} />
                <div className="ml-auto flex gap-2">
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => esegui(() => approvaBoard({ id: b.id }))}
                    className="bg-primary text-primary-foreground inline-flex h-8 items-center rounded-lg px-3 text-sm font-medium disabled:opacity-50"
                  >
                    Approva
                  </button>
                  <button
                    type="button"
                    disabled={pending}
                    onClick={() => esegui(() => rifiutaBoard({ id: b.id }))}
                    className="border-border inline-flex h-8 items-center rounded-lg border px-3 text-sm font-medium disabled:opacity-50"
                  >
                    Rifiuta
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

const STATO: Record<BoardVista["status"], string> = {
  to_verify: "da verificare",
  followed: "seguita",
  pending: "in attesa",
  paused: "in pausa",
  proposed: "proposta",
  rejected: "rifiutata",
};

const ATS: Partial<Record<BoardVista["atsType"], string>> = {
  greenhouse: "Greenhouse",
  lever: "Lever",
  ashby: "Ashby",
  workable: "Workable",
  successfactors: "SuccessFactors",
};

function Intestazione({
  board: b,
  disabilitato,
  esegui,
}: {
  board: BoardVista;
  disabilitato: boolean;
  esegui: (azione: () => Promise<Esito>, dopo?: () => void) => void;
}) {
  const [modifica, setModifica] = useState(false);
  const [nome, setNome] = useState(b.nomeCorretto ?? "");
  const inErrore = b.status === "followed" && b.lastError !== null;

  return (
    <div className="min-w-0 flex-1 space-y-1">
      {modifica ? (
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            esegui(() => rinominaBoard({ id: b.id, nome }), () => setModifica(false));
          }}
        >
          <input
            aria-label="Nome dell'azienda"
            value={nome}
            onChange={(e) => setNome(e.target.value)}
            placeholder={b.nome}
            autoFocus
            className="border-input bg-background h-8 min-w-0 flex-1 rounded-lg border px-2 text-sm"
          />
          <button type="submit" disabled={disabilitato} className="text-sm font-medium">
            Salva
          </button>
          <button type="button" onClick={() => setModifica(false)} className="text-muted-foreground text-sm">
            Annulla
          </button>
        </form>
      ) : (
        <p className="flex items-baseline gap-2">
          <span className="font-medium">{b.nome}</span>
          <button
            type="button"
            onClick={() => setModifica(true)}
            className="text-muted-foreground text-xs underline-offset-2 hover:underline"
          >
            correggi nome
          </button>
        </p>
      )}
      <p className="text-muted-foreground text-sm">
        <a href={b.url} target="_blank" rel="noreferrer" className="hover:underline">
          {b.url}
        </a>
      </p>
      <p className="text-sm">
        <span className={inErrore ? "text-destructive font-medium" : "text-muted-foreground"}>
          {inErrore ? "in errore" : STATO[b.status]}
        </span>
        {ATS[b.atsType] ? <span className="text-muted-foreground"> · {ATS[b.atsType]}</span> : null}
        {b.status === "pending" ? (
          <span className="text-muted-foreground break-all">
            {" · "}
            {b.lastError ?? "ATS non ancora leggibile"}
          </span>
        ) : null}
      </p>
      {inErrore ? (
        <p className="text-destructive text-sm">
          {b.failedRuns > 0
            ? `Da ${b.failedRuns} ${b.failedRuns === 1 ? "giro" : "giri"}: `
            : "Alla verifica: "}
          <span className="break-all">{b.lastError}</span>
        </p>
      ) : null}
    </div>
  );
}
