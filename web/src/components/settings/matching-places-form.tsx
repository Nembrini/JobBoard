"use client";

import { useState, useTransition } from "react";
import { CircleAlert, CircleCheck, Plus, X } from "lucide-react";

import { salvaProvince } from "@/lib/settings-actions";
import type { MatchingPlaces } from "@/lib/matching-settings";
import { PROVINCE } from "@/lib/province-istat";

const PER_SIGLA = new Map(PROVINCE.map((p) => [p.sigla, p]));

/** "MB", "mb", "Monza" o "Monza e della Brianza" -> la provincia; altrimenti null. */
function trovaProvincia(testo: string) {
  const t = testo.trim().toLowerCase();
  if (!t) return null;
  return (
    PER_SIGLA.get(t.toUpperCase()) ??
    PROVINCE.find((p) => p.nome.toLowerCase() === t || p.capoluogo.toLowerCase() === t) ??
    PROVINCE.find((p) => p.nome.toLowerCase().startsWith(t)) ??
    null
  );
}

/** La sezione «Dove lavorare in sede»: province preferite a gettoni e filtro sugli annunci fuori zona. */
export function MatchingPlacesForm({
  iniziale,
  daCv,
}: {
  iniziale: MatchingPlaces;
  daCv: { citta: string; sigla: string | null } | null;
}) {
  const [valori, setValori] = useState(iniziale);
  const [testo, setTesto] = useState("");
  const [erroreCampo, setErroreCampo] = useState<string | null>(null);
  const [pending, startTransition] = useTransition();
  const [esito, setEsito] = useState<{ ok: boolean; messaggio: string } | null>(null);

  const province = valori.preferred_provinces;

  function aggiungi() {
    const p = trovaProvincia(testo);
    if (!p) {
      setErroreCampo(`«${testo.trim()}» non è una provincia italiana. Scrivi la sigla (MB) o il nome (Monza).`);
      return;
    }
    if (province.includes(p.sigla)) {
      setErroreCampo(`${p.sigla} è già nella lista.`);
      return;
    }
    setValori((v) => ({ ...v, preferred_provinces: [...v.preferred_provinces, p.sigla] }));
    setTesto("");
    setErroreCampo(null);
  }

  function togli(sigla: string) {
    setValori((v) => ({ ...v, preferred_provinces: v.preferred_provinces.filter((s) => s !== sigla) }));
  }

  function salva() {
    setEsito(null);
    startTransition(async () => {
      const risultato = await salvaProvince(valori);
      setEsito(risultato.ok ? { ok: true, messaggio: "Salvato." } : { ok: false, messaggio: risultato.errore });
    });
  }

  const modificato = JSON.stringify(valori) !== JSON.stringify(iniziale);

  return (
    <div className="space-y-5 rounded-xl border p-5">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="font-medium">Dove lavorare in sede</p>
          <p className="text-muted-foreground mt-1 max-w-md text-sm leading-relaxed">
            Gli annunci in sede o ibridi fuori da queste province vengono scartati. I remoti restano sempre.
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={valori.restrict_to_home_city}
          aria-label="Scarta gli annunci fuori dalle mie province"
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

      <div className="flex flex-wrap gap-2">
        {province.map((sigla) => (
          <span key={sigla} className="bg-muted inline-flex items-center gap-2 rounded-full py-1 pr-1 pl-3 text-sm">
            <strong>{sigla}</strong>
            <span className="text-muted-foreground">{PER_SIGLA.get(sigla)?.nome}</span>
            <button
              type="button"
              onClick={() => togli(sigla)}
              aria-label={`Togli ${sigla}`}
              className="hover:bg-background rounded-full p-1"
            >
              <X className="size-3.5" />
            </button>
          </span>
        ))}
        {province.length === 0 ? (
          <span className="text-muted-foreground inline-flex items-center rounded-full border border-dashed px-3 py-1 text-sm">
            {daCv?.sigla
              ? `${daCv.sigla} dal CV (${daCv.citta}): finché la lista è vuota vale questa`
              : daCv
                ? `La città del CV (${daCv.citta}) non è un comune italiano: finché la lista è vuota il filtro è spento`
                : "Il CV non dichiara una città: finché la lista è vuota il filtro è spento"}
          </span>
        ) : null}
      </div>

      <div className="space-y-1.5">
        <div className="flex flex-wrap gap-2">
          <input
            list="province-istat"
            value={testo}
            onChange={(e) => {
              setTesto(e.target.value);
              setErroreCampo(null);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                aggiungi();
              }
            }}
            placeholder="Sigla o nome, es. MB o Monza"
            aria-label="Aggiungi provincia"
            className="bg-background h-10 w-64 rounded-lg border px-3 text-sm"
          />
          <button
            type="button"
            onClick={aggiungi}
            disabled={!testo.trim()}
            className="inline-flex h-10 items-center gap-1.5 rounded-lg border px-3 text-sm disabled:opacity-50"
          >
            <Plus className="size-4" /> Aggiungi
          </button>
          <datalist id="province-istat">
            {PROVINCE.map((p) => (
              <option key={p.sigla} value={p.sigla}>
                {p.nome}
              </option>
            ))}
          </datalist>
        </div>
        {erroreCampo ? <p className="text-destructive text-xs">{erroreCampo}</p> : null}
      </div>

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
