import { isEqual } from "lodash-es";
import type { TIssue } from "@plane/types";
import { IssueService } from "@/services/issue";

const issueService = new IssueService();

type TIssuesStoreForRefresh = {
  getIssueById: (issueId: string) => TIssue | undefined;
  updateIssue: (issueId: string, data: Partial<TIssue>) => void;
};

/**
 * Pole, která dopočítává backend v Issue.save():
 *  - budget_complete ("Náklady celkem") = součet nákladových polí
 *  - cost_order_calling = 1200 a cost_administration = 1300 při zaškrtnutí "Závazně objednáno"
 *  - cost_postproduction = hodiny z řádku "postprodukce" tabulky "Časová náročnost" v popisu × 669
 *  - firmly_ordered_at = dnešní datum při zaškrtnutí "Závazně objednáno", smaže se při odškrtnutí
 *  - invoice_date (DUZP) = dnešní datum při přesunu do sloupce "Odevzdáno, čekáme na zaplacení"
 *  - label_ids: štítek oblasti ("Oblast Sankot" …) podle GPS souřadnic / odkazu na mapu v popisu
 *
 * PATCH vrací 204 bez dat a store nerefetchuje, proto po uložení issue načteme a do store
 * propíšeme JEN tyhle hodnoty - ne celé issue, aby refresh nepřepsal jinou úpravu, která
 * mezitím proběhla. Štítky edituje i uživatel, proto se label_ids zapíšou jen když se ve store
 * během požadavku nezměnily (jinak by pozdní odpověď vrátila ruční úpravu zpět).
 * Chyba refreshe nevadí - data jsou uložená.
 */
export const refreshServerComputedIssueFields = async (
  workspaceSlug: string,
  projectId: string,
  issueId: string,
  issuesStore: TIssuesStoreForRefresh
) => {
  const labelIdsBefore = issuesStore.getIssueById(issueId)?.label_ids;
  try {
    const fresh = await issueService.retrieve(workspaceSlug, projectId, issueId);
    if (!fresh) return;
    const labelIdsNow = issuesStore.getIssueById(issueId)?.label_ids;
    const labelsUntouched = isEqual(labelIdsNow, labelIdsBefore);
    issuesStore.updateIssue(issueId, {
      budget_complete: fresh.budget_complete,
      cost_order_calling: fresh.cost_order_calling,
      cost_administration: fresh.cost_administration,
      cost_postproduction: fresh.cost_postproduction,
      firmly_ordered_at: fresh.firmly_ordered_at,
      invoice_date: fresh.invoice_date,
      ...(labelsUntouched && fresh.label_ids ? { label_ids: fresh.label_ids } : {}),
    });
  } catch (err) {
    console.error("Refresh of server-computed issue fields failed", err);
  }
};

/**
 * Může backend z popisu něco dopočítat? (jinak refresh není potřeba)
 * - tabulka "Časová náročnost" -> Postprodukce
 * - GPS souřadnice / odkaz na mapu -> štítek oblasti
 */
const DESCRIPTION_TRIGGERS_RE =
  /postprodukce|sou[řr]adnice|gps|maps|mapy\.|-?\d{1,3}\.\d{3,}\s*°?\s*[NS]?\s*[,;\s]\s*-?\d{1,3}\.\d{3,}/i;

export const descriptionAffectsServerComputedFields = (descriptionHtml: string | null | undefined) =>
  !!descriptionHtml && DESCRIPTION_TRIGGERS_RE.test(descriptionHtml);
