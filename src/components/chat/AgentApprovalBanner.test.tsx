/**
 * A background agent's approval card in the chat that started it.
 *
 * The real store, the real API client and the real card are used; only the
 * network is faked, answering as server/approval/router.py does. The agent
 * waits on the server, so the card's answer is one POST: no turn resumes.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useSessionStore } from '@/stores/sessionStore';
import { agentApprovalFromWire, useAgentApprovalStore } from '@/stores/agentApprovalStore';
import { useUIStore } from '@/stores/uiStore';
import type { AgentApprovalWire } from '@/api/approval';
import { AgentApprovalBanner } from './AgentApprovalBanner';

const SID = 'sess-northwind';

function wire(cardId: string, over: Partial<AgentApprovalWire> = {}): AgentApprovalWire {
  return {
    card_id: cardId,
    tool_use_id: `tu-${cardId}`,
    action: 'ws_edit_file',
    tool: 'Edit',
    category: 'write',
    preview: 'text',
    summary: `Edit notes.md (${cardId})`,
    payload: { path: 'notes.md' },
    risk_hint: null,
    explanation: null,
    always_asks: true,
    session_id: SID,
    agent_id: 'a1b2c3',
    agent_name: 'notes-writer',
    ...over,
  };
}

type Answer = { card_id: string; approved: boolean };

function fakeServer(reply: (body: Answer) => Response | Promise<Response>): Answer[] {
  const answers: Answer[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    if (!String(input).endsWith('/api/approval/agent-answer')) throw new Error(`unexpected ${String(input)}`);
    const body = JSON.parse(String(init?.body)) as Answer;
    answers.push(body);
    return reply(body);
  });
  return answers;
}

const json = (data: unknown) =>
  new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });

describe('AgentApprovalBanner', () => {
  beforeEach(() => {
    useSessionStore.setState({ currentSessionId: SID });
    useAgentApprovalStore.setState({ cards: [] });
    useUIStore.setState({ toasts: [], toastQueue: [] });
  });
  afterEach(() => vi.restoreAllMocks());

  it('names the agent, offers only Yes and No, and shows only this chat\'s cards', () => {
    const { add } = useAgentApprovalStore.getState();
    add(agentApprovalFromWire(wire('other', { session_id: 'sess-other', agent_name: 'elsewhere' })));
    add(agentApprovalFromWire(wire('c1')));

    render(<AgentApprovalBanner />);

    expect(screen.getByText('Approval needed: agent notes-writer')).toBeTruthy();
    expect(screen.getAllByText('Edit notes.md (c1)').length).toBeGreaterThan(0);
    expect(screen.queryByText(/elsewhere/)).toBeNull();
    expect(screen.queryByText(/Yes, all/)).toBeNull();
    expect(screen.queryByText(/Block/)).toBeNull();
    expect(screen.getByText('A background agent waits for this answer.')).toBeTruthy();
  });

  it('sends No for the card it shows, then shows the next card of the chat', async () => {
    const answers = fakeServer(() => json({ ok: true, error: null }));
    const { add } = useAgentApprovalStore.getState();
    add(agentApprovalFromWire(wire('c1')));
    add(agentApprovalFromWire(wire('c2')));

    render(<AgentApprovalBanner />);
    expect(screen.getByText('1 more pending')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /No/ }));

    await waitFor(() => expect(screen.getAllByText('Edit notes.md (c2)').length).toBeGreaterThan(0));
    expect(answers).toEqual([{ card_id: 'c1', approved: false }]);
    expect(useAgentApprovalStore.getState().cards.map((c) => c.cardId)).toEqual(['c2']);

    fireEvent.click(screen.getByRole('button', { name: /Yes/ }));
    await waitFor(() => expect(useAgentApprovalStore.getState().cards).toEqual([]));
    expect(answers[1]).toEqual({ card_id: 'c2', approved: true });
  });

  it('drops a card whose agent already stopped and says so', async () => {
    fakeServer(() => json({ ok: false, error: 'The agent stopped before the card was answered, so nothing ran.' }));
    useAgentApprovalStore.getState().add(agentApprovalFromWire(wire('c1')));

    render(<AgentApprovalBanner />);
    fireEvent.click(screen.getByRole('button', { name: /Yes/ }));

    await waitFor(() => expect(useAgentApprovalStore.getState().cards).toEqual([]));
    const toast = [...useUIStore.getState().toasts, ...useUIStore.getState().toastQueue][0];
    expect(toast.message).toBe('Agent notes-writer: The agent stopped before the card was answered, so nothing ran.');
  });

  it('keeps the card when the answer did not reach the server', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'));
    useAgentApprovalStore.getState().add(agentApprovalFromWire(wire('c1')));

    render(<AgentApprovalBanner />);
    fireEvent.click(screen.getByRole('button', { name: /No/ }));

    await waitFor(() => expect([...useUIStore.getState().toasts, ...useUIStore.getState().toastQueue]).toHaveLength(1));
    expect(useAgentApprovalStore.getState().cards.map((c) => c.cardId)).toEqual(['c1']);
    expect(screen.getByRole('button', { name: /No/ }).hasAttribute('disabled')).toBe(false);
  });
});
