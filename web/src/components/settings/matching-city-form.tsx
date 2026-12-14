"use client";

import { useState, useTransition } from "react";
import { CircleCheck, CircleAlert } from "lucide-react";

import { salvaCitta } from "@/lib/settings-actions";
import type { MatchingCity } from "@/lib/matching-settings";

/** La sezione Città: città preferita e filtro sugli annunci in altre città. */
export function MatchingCityForm({ iniziale, daCv }: { iniziale: MatchingCity; daCv: string | null }) {
  const [valori, setValori] = useState(iniziale);
  const [pending, startTransition] = useTransition();
  const [esito, setEsito] = useState<{ ok: boolean; messaggio: string } | null>(null);

  function salva() {
    setEsito(null);
    startTransition(async () => {
      const risultato = await salvaCitta(valori);
      setEsito(
        risultato.ok
          ? { ok: true, messaggio: "Salvato." }
          : { ok: false, messaggio: risultato.errore },
      );
    });
  }

  const modificato = JSON.stringify(valori) !== JSON.stringify(iniziale);

  return (
    <div className="space-y-6 rounded-xl border p-5">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="font-medium">Città</p>
          <p className="text-muted-foreground mt-1 max-w-md text-sm leading-relaxed">
            Mostra solo annunci nella mia città e provincia (i remoti restano sempre).
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={valori.restrict_to_home_city}
          aria-label="Mostra solo annunci nella mia città e provincia"
          onClick={() => setValori((v) => ({ ...v, restrict_to_home_city: !v.restrict_to_home_city }))}
          className={`relative h-7 w-12 shrink-0 rounded-full transition-colors ${
            valori.restrict_to_home_city ? "bg-primary" : "bg-muted"
          }`}
        >
          <span
            className={`absolute top-1 left-0 size-5 rounded-full bg-white shadow transition-transform ${
              valori.restrict_to_home_city ? "translate-x-6" : "translate-x-1"
            }`}
          />
        </button>
      </div>

      <label className="block max-w-xs space-y-1.5 text-sm">
        <span className="font-medium">Città preferita</span>
        <input
          type="text"
          maxLength={120}
          value={valori.home_city}
          onChange={(e) => setValori((v) => ({ ...v, home_city: e.target.value }))}
          className="bg-background block h-10 w-full rounded-lg border px-3"
        />
        <span className="text-muted-foreground block text-xs">
          {daCv
            ? `Se lasci il campo vuoto il worker usa la città del CV: ${daCv}.`
            : "Se lasci il campo vuoto il worker usa la città del CV, che al momento non c'è."}
        </span>
      </label>

      <div className="flex items-center gap-3">
        <button
          type="button"
          onClick={salva}
          disabled={pending || !modificato}
          className="bg-primary text-primary-foreground inline-flex h-10 items-center rounded-lg px-4 text-sm font-medium disabled:opacity-50"
        >
          {pending ? "Salvo…" : "Salva"}
        </button>
        {esito ? (
          <span
            className={`inline-flex items-center gap-1.5 text-sm ${
              esito.ok ? "text-emerald-600 dark:text-emerald-400" : "text-destructive"
            }`}
          >
            {esito.ok ? <CircleCheck className="size-4" /> : <CircleAlert className="size-4" />}
            {esito.messaggio}
          </span>
        ) : null}
      </div>
    </div>
  );
}
