/**
 * The approval cards of background agents (server/approval/agent_asks.py).
 *
 * A background agent that a chat started asks the person in that chat when
 * a call needs a card. The agent waits on the server; no turn of the chat is
 * paused, so these cards are not in the chat store's approval queue (that
 * queue belongs to the paused turn: a new message closes its cards, and its
 * Yes resumes the turn).
 *
 * The cards arrive on the app event channel (sessionRuntimes): an
 * `agent_approval` frame adds one, `agent_approval_closed` removes it (it was
 * answered, here or in another window, or its run ended). Every (re)connect
 * reloads the full list, so a card that went out while the channel was down
 * still shows. The list is app-wide: a card for a chat that is not open
 * shows when that chat opens, and marks the chat in the sidebar meanwhile.
 *
 * A reload can return after frames that are newer than its list. So each
 * reload in flight records the adds and closes that arrive meanwhile, and
 * the list it sets is the server's list with those applied again, in order:
 * a card that went out meanwhile stays, and a card that closed meanwhile
 * does not come back, also one this window never listed.
 *
 * Two reloads can overlap (two quick reconnects), and their answers can come
 * back in either order. Each reload takes a number when it starts, and its
 * list applies only when it is newer than the newest list that applied: an
 * older answer that lands last is dropped, so it cannot bring back a card
 * that closed or drop a card that went out. A reload that fails applies
 * nothing and does not count, so an older answer can still apply after it.
 */
import { create } from 'zustand';
import { answerAgentApproval, fetchAgentApprovals, type AgentApprovalWire } from '@/api/approval';
import type { PendingApproval } from './chatStore';

export interface AgentApproval extends Omit<PendingApproval, 'turnSettings'> {
  agentId: string;
  agentName: string;
}

export function agentApprovalFromWire(w: AgentApprovalWire): AgentApproval {
  return {
    cardId: w.card_id,
    toolUseId: w.tool_use_id,
    action: w.action,
    tool: w.tool,
    category: w.category,
    preview: w.preview,
    summary: w.summary,
    payload: w.payload ?? {},
    riskHint: w.risk_hint ?? null,
    explanation: w.explanation ?? null,
    alwaysAsks: true,
    sessionId: w.session_id,
    agentId: w.agent_id,
    agentName: w.agent_name,
  };
}

interface AgentApprovalState {
  cards: AgentApproval[];
  add: (card: AgentApproval) => void;
  remove: (cardId: string) => void;
  /** Replace the list with the server's (GET /api/approval/agent-cards). */
  hydrate: () => Promise<void>;
  /** Send the person's answer. Resolves to why it was not delivered, or
   *  null. The card leaves the list once the server replied; on a network
   *  failure it stays, so the person can answer again. */
  answer: (card: AgentApproval, approved: boolean) => Promise<string | null>;
}

/** A live change to the list: a card that went out, or the id of one that closed. */
type LiveChange = { add: AgentApproval } | { remove: string };

/** `cards` after `change`; the same array when the change does nothing. */
function applyChange(cards: AgentApproval[], change: LiveChange): AgentApproval[] {
  if ('add' in change) {
    return cards.some((c) => c.cardId === change.add.cardId) ? cards : [...cards, change.add];
  }
  return cards.some((c) => c.cardId === change.remove)
    ? cards.filter((c) => c.cardId !== change.remove)
    : cards;
}

/** One log per reload in flight: the changes that arrived since it started. */
const reloadsInFlight = new Set<LiveChange[]>();
/** The number of the newest reload that started, and of the newest whose list applied. */
let reloadsRequested = 0;
let reloadsApplied = 0;

export const useAgentApprovalStore = create<AgentApprovalState>()((set, get) => {
  /** Apply a live change now, and record it for each reload in flight (also
   *  a close of an id this list does not hold: the reload can still list it). */
  const live = (change: LiveChange) => {
    for (const since of reloadsInFlight) since.push(change);
    const cards = applyChange(get().cards, change);
    if (cards !== get().cards) set({ cards });
  };
  return {
    cards: [],
    add: (card) => live({ add: card }),
    remove: (cardId) => live({ remove: cardId }),
    hydrate: async () => {
      const since: LiveChange[] = [];
      const seq = ++reloadsRequested;
      reloadsInFlight.add(since);
      try {
        const { cards } = await fetchAgentApprovals();
        if (seq <= reloadsApplied) return;
        reloadsApplied = seq;
        set({ cards: since.reduce(applyChange, cards.map(agentApprovalFromWire)) });
      } catch {
        // The next (re)connect tries again; live frames still arrive.
      } finally {
        reloadsInFlight.delete(since);
      }
    },
    answer: async (card, approved) => {
      let reply: { ok: boolean; error?: string | null };
      try {
        reply = await answerAgentApproval(card.cardId, approved);
      } catch (e) {
        return e instanceof Error ? e.message : String(e);
      }
      get().remove(card.cardId);
      return reply.ok ? null : (reply.error ?? 'The answer was not delivered.');
    },
  };
});

/** The agent cards waiting in one chat, oldest first. */
export function agentApprovalsOf(cards: AgentApproval[], sessionId: string): AgentApproval[] {
  return cards.filter((c) => c.sessionId === sessionId);
}
