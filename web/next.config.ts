import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // `pg` parla il protocollo di Postgres su socket TCP: va caricato con il
  // `require` di Node e non impacchettato insieme al resto del server.
  serverExternalPackages: ["pg"],

  // HSTS manca di proposito: Vercel lo aggiunge già a ogni deployment. Della CSP
  // c'è solo `frame-ancestors`: una `script-src` richiede un nonce per richiesta,
  // e sbagliarla spegne la dashboard intera.
  headers: async () => [
    {
      source: "/:path*",
      headers: [
        { key: "X-Content-Type-Options", value: "nosniff" },
        // Gli annunci si aprono su siti di terzi, che non devono sapere da quale
        // pagina. Non `no-referrer`: toglierebbe anche l'`Origin` alle Server Action.
        { key: "Referrer-Policy", value: "same-origin" },
        // Nessun altro sito può incorniciare i bottoni che approvano e inviano.
        { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
      ],
    },
  ],
};

export default nextConfig;
