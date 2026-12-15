import { BoardsPanel } from "@/components/aziende/boards-panel";
import { SiteHeader } from "@/components/site-header";
import { getBoards } from "@/lib/boards";
import { requireSession } from "@/lib/dal";

export const metadata = { title: "Aziende" };

/**
 * Le board aziendali: quelle seguite, lette a ogni raccolta, e quelle proposte
 * dal sistema, che aspettano un sì o un no.
 *
 * Si incolla solo l'URL: ATS, token e nome li ricava il worker col task
 * `verify_board`, appena è acceso. A PC spento la board resta «da verificare».
 */
export default async function AziendePage() {
  await requireSession();
  const boards = await getBoards();

  return (
    <>
      <SiteHeader current="aziende" />

      <main className="mx-auto w-full max-w-4xl space-y-8 px-4 py-6 sm:px-6 lg:px-8">
        <div>
          <h1 className="font-heading text-2xl font-semibold tracking-tight">Aziende</h1>
          <p className="text-muted-foreground mt-1.5 max-w-2xl leading-relaxed">
            Le pagine lavora-con-noi lette ogni giorno, oltre ai portali. Gli annunci arrivano in
            tabella con la fonte «Sito aziendale».
          </p>
        </div>

        <BoardsPanel boards={boards} />
      </main>
    </>
  );
}
