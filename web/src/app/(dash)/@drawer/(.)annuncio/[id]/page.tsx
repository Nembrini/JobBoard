import { notFound } from "next/navigation";

import { DrawerShell } from "@/components/drawer-shell";
import { MatchDetail } from "@/components/match-detail";
import { SegnaVisto } from "@/components/segna-visto";
import { requireSession } from "@/lib/dal";
import { matchIdDaUrl } from "@/lib/match-id";

/**
 * L'annuncio aperto dalla lista: stessa rotta, disegnata come pannello.
 *
 * Il `(.)` intercetta `/annuncio/<id>` quando ci si arriva da dentro
 * l'applicazione. La lista sotto resta com'e' — non viene rinavigata e le sue
 * query non si rieseguono — e il tasto "indietro" chiude il pannello perche'
 * l'apertura e' stata una navigazione vera.
 */
export default async function AnnuncioInDrawer({ params }: PageProps<"/annuncio/[id]">) {
  await requireSession();
  const matchId = matchIdDaUrl((await params).id);
  if (matchId === null) notFound();

  return (
    <DrawerShell>
      <MatchDetail matchId={matchId} />
      <SegnaVisto matchId={matchId} />
    </DrawerShell>
  );
}
