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

export const useAgentApprovalStore = create<AgentApprovalState>()((set, get) => ({
  cards: [],
  add: (card) => {
    if (get().cards.some((c) => c.cardId === card.cardId)) return;
    set((s) => ({ cards: [...s.cards, card] }));
  },
  remove: (cardId) => {
    if (!get().cards.some((c) => c.cardId === cardId)) return;
    set((s) => ({ cards: s.cards.filter((c) => c.cardId !== cardId) }));
  },
  hydrate: async () => {
    try {
      const { cards } = await fetchAgentApprovals();
      set({ cards: cards.map(agentApprovalFromWire) });
    } catch {
      // The next (re)connect tries again; live frames still arrive.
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
}));

/** The agent cards waiting in one chat, oldest first. */
export function agentApprovalsOf(cards: AgentApproval[], sessionId: string): AgentApproval[] {
  return cards.filter((c) => c.sessionId === sessionId);
}
