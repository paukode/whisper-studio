// A slow hydration must not undo a live event.
//
// Every (re)connect of the event channel reloads the waiting cards (GET
// /api/approval/agent-cards). The answer can come back after frames that are
// newer than the list it carries: a card that went out in the meantime, or a
// close of a card the answer still lists. The list after the answer is the
// server's list with those frames applied again, so a new card stays and a
// closed card does not come back, also one this window had never seen.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentApprovalWire } from '@/api/approval';

const wire = (cardId: string, sessionId = 'chat-a'): AgentApprovalWire => ({
  card_id: cardId,
  tool_use_id: `tu-${cardId}`,
  action: 'ws_edit_file',
  tool: 'Edit',
  category: 'write',
  preview: 'text',
  summary: `Edit ${cardId}.md`,
  payload: { path: `${cardId}.md` },
  always_asks: true,
  session_id: sessionId,
  agent_id: `agent-${cardId}`,
  agent_name: 'ledger-writer',
});

/** GET /api/approval/agent-cards answers held until the test releases them,
 *  in the order the requests were made. */
function deferredSnapshots() {
  const release: Array<(cards: AgentApprovalWire[]) => void> = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(
    () =>
      new Promise<Response>((resolve) => {
        release.push((cards) =>
          resolve(
            new Response(JSON.stringify({ cards }), {
              status: 200,
              headers: { 'Content-Type': 'application/json' },
            }),
          ),
        );
      }),
  );
  return release;
}

async function load() {
  vi.resetModules();
  const { useAgentApprovalStore, agentApprovalFromWire } = await import('./agentApprovalStore');
  return { store: useAgentApprovalStore, fromWire: agentApprovalFromWire };
}

const ids = (store: { getState: () => { cards: Array<{ cardId: string }> } }) =>
  store.getState().cards.map((c) => c.cardId);

beforeEach(() => vi.restoreAllMocks());
afterEach(() => vi.restoreAllMocks());

describe('a hydration that returns after live frames', () => {
  it('keeps a card that went out while the request was in flight', async () => {
    const release = deferredSnapshots();
    const { store, fromWire } = await load();

    const hydrated = store.getState().hydrate();
    store.getState().add(fromWire(wire('late')));
    // The server built this list before the late card went out.
    release[0]([wire('early')]);
    await hydrated;

    expect(ids(store).sort()).toEqual(['early', 'late']);
  });

  it('does not bring back a card that closed while the request was in flight', async () => {
    const release = deferredSnapshots();
    const { store, fromWire } = await load();
    store.getState().add(fromWire(wire('known')));

    const hydrated = store.getState().hydrate();
    store.getState().remove('known');
    // A card this window never listed closed too: its close frame came
    // first, and the list in flight still has it.
    store.getState().remove('unseen');
    release[0]([wire('known'), wire('unseen'), wire('waits')]);
    await hydrated;

    expect(ids(store)).toEqual(['waits']);
  });

  it('applies an add and its close in order, whatever the list says', async () => {
    const release = deferredSnapshots();
    const { store, fromWire } = await load();

    const hydrated = store.getState().hydrate();
    store.getState().add(fromWire(wire('brief')));
    store.getState().remove('brief');
    release[0]([wire('brief')]);
    await hydrated;

    expect(ids(store)).toEqual([]);
  });

  it('drops a card the server no longer lists when no frame said so', async () => {
    const release = deferredSnapshots();
    const { store, fromWire } = await load();
    // Its close frame was lost while the channel was down.
    store.getState().add(fromWire(wire('stale')));

    const hydrated = store.getState().hydrate();
    release[0]([wire('fresh')]);
    await hydrated;

    expect(ids(store)).toEqual(['fresh']);
  });

  it('forgets the frames of a finished hydration', async () => {
    const release = deferredSnapshots();
    const { store, fromWire } = await load();

    const first = store.getState().hydrate();
    store.getState().remove('gone-then');
    release[0]([]);
    await first;

    // A later list is the truth again: no old close filters it.
    const second = store.getState().hydrate();
    store.getState().add(fromWire(wire('new')));
    release[1]([wire('gone-then'), wire('other')]);
    await second;

    expect(ids(store).sort()).toEqual(['gone-then', 'new', 'other']);
  });

  it('gives two overlapping hydrations the same final list in either order', async () => {
    const release = deferredSnapshots();
    const { store, fromWire } = await load();

    const first = store.getState().hydrate();
    store.getState().add(fromWire(wire('a')));
    const second = store.getState().hydrate();
    store.getState().remove('a');
    store.getState().add(fromWire(wire('b')));
    // The newer answer lands first, then the older one.
    release[1]([wire('b')]);
    await second;
    release[0]([wire('a')]);
    await first;

    expect(ids(store)).toEqual(['b']);
  });
});

// Two reloads in flight at once (two quick reconnects): the list of the
// newer one wins, whatever order the answers land in. A failed reload does
// not count.
describe('overlapping hydrations with no live frames', () => {
  it('keeps a card the newer list holds when the older empty list lands last', async () => {
    const release = deferredSnapshots();
    const { store } = await load();

    const first = store.getState().hydrate();
    const second = store.getState().hydrate();
    release[1]([wire('x')]);
    await second;
    release[0]([]);
    await first;

    expect(ids(store)).toEqual(['x']);
  });

  it('does not bring back a card the newer list dropped', async () => {
    const release = deferredSnapshots();
    const { store } = await load();

    const first = store.getState().hydrate();
    const second = store.getState().hydrate();
    release[1]([]);
    await second;
    release[0]([wire('x')]);
    await first;

    expect(ids(store)).toEqual([]);
  });

  it('applies the older list first and the newer one after it, in order', async () => {
    const release = deferredSnapshots();
    const { store } = await load();

    const first = store.getState().hydrate();
    const second = store.getState().hydrate();
    release[0]([wire('old')]);
    await first;
    expect(ids(store)).toEqual(['old']);
    release[1]([wire('new')]);
    await second;

    expect(ids(store)).toEqual(['new']);
  });

  it('still applies the older list when the newer request fails', async () => {
    let call = 0;
    const releaseOld: Array<() => void> = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(() => {
      call += 1;
      if (call === 2) return Promise.reject(new Error('offline'));
      return new Promise<Response>((resolve) => {
        releaseOld.push(() =>
          resolve(
            new Response(JSON.stringify({ cards: [wire('x')] }), {
              status: 200,
              headers: { 'Content-Type': 'application/json' },
            }),
          ),
        );
      });
    });
    const { store } = await load();

    const first = store.getState().hydrate();
    await store.getState().hydrate();
    releaseOld[0]();
    await first;

    expect(ids(store)).toEqual(['x']);
  });
});
