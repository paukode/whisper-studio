import { describe, it, expect, beforeEach } from 'vitest';
import { useSendQueueStore } from './sendQueueStore';

const msg = (id: string) => ({ id, text: id, run: () => {} });

describe('sendQueueStore', () => {
  beforeEach(() => useSendQueueStore.setState({ bySession: {} }));

  it('enqueues to the back and dequeues in order', () => {
    const q = useSendQueueStore.getState();
    q.enqueue('s', msg('a'));
    q.enqueue('s', msg('b'));
    expect(useSendQueueStore.getState().dequeue('s')?.id).toBe('a');
    expect(useSendQueueStore.getState().dequeue('s')?.id).toBe('b');
    expect(useSendQueueStore.getState().dequeue('s')).toBeUndefined();
  });

  it('a push send jumps the queue (enqueueFront runs next)', () => {
    const q = useSendQueueStore.getState();
    q.enqueue('s', msg('a'));
    q.enqueueFront('s', msg('push'));
    expect(useSendQueueStore.getState().dequeue('s')?.id).toBe('push');
    expect(useSendQueueStore.getState().dequeue('s')?.id).toBe('a');
  });

  it('keeps each session queue separate', () => {
    const q = useSendQueueStore.getState();
    q.enqueue('s1', msg('x'));
    q.enqueue('s2', msg('y'));
    expect(useSendQueueStore.getState().dequeue('s1')?.id).toBe('x');
    expect(useSendQueueStore.getState().bySession['s2']).toHaveLength(1);
  });

  it('removes one queued message by id, keeping the rest in order', () => {
    const q = useSendQueueStore.getState();
    q.enqueue('s', msg('a'));
    q.enqueue('s', msg('b'));
    q.enqueue('s', msg('c'));
    q.remove('s', 'b');
    expect(useSendQueueStore.getState().bySession['s'].map((m) => m.id)).toEqual(['a', 'c']);
  });

  it('runs the queued dispatch closure when drained', () => {
    let ran = 0;
    useSendQueueStore.getState().enqueue('s', { id: 'a', text: 'a', run: () => { ran += 1; } });
    useSendQueueStore.getState().dequeue('s')?.run();
    expect(ran).toBe(1);
  });

  it('clear empties a session queue', () => {
    const q = useSendQueueStore.getState();
    q.enqueue('s', msg('a'));
    q.clear('s');
    expect(useSendQueueStore.getState().dequeue('s')).toBeUndefined();
  });
});
