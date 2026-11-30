import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render } from '@testing-library/react';
import { useRef } from 'react';
import { useSlidingIndicator } from './useSlidingIndicator';

/** jsdom has no layout, so each item reports the box its data attributes name. */
function stubLayout() {
  const num = (el: HTMLElement, key: string) => Number(el.dataset[key] ?? 0);
  const spies = [
    vi.spyOn(HTMLElement.prototype, 'offsetTop', 'get').mockImplementation(function (this: HTMLElement) {
      return num(this, 'top');
    }),
    vi.spyOn(HTMLElement.prototype, 'offsetLeft', 'get').mockImplementation(function (this: HTMLElement) {
      return num(this, 'left');
    }),
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return num(this, 'width');
    }),
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return num(this, 'height');
    }),
    vi.spyOn(HTMLElement.prototype, 'offsetParent', 'get').mockImplementation(function (this: HTMLElement) {
      return this.parentElement;
    }),
  ];
  return () => spies.forEach((s) => s.mockRestore());
}

const ITEMS = ['a', 'b', 'c'];
const ITEM_H = 30;

function List({ active, stretch }: { active: string | null; stretch?: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  useSlidingIndicator(ref, '.on', [active], { stretch });
  return (
    <div ref={ref} data-testid="list">
      {ITEMS.map((id, i) => (
        <button
          key={id}
          className={id === active ? 'on' : ''}
          data-top={i * 40}
          data-left={8}
          data-width={120}
          data-height={ITEM_H}
        />
      ))}
    </div>
  );
}

const box = (el: HTMLElement) =>
  ['--ind-x', '--ind-y', '--ind-w', '--ind-h'].map((v) => el.style.getPropertyValue(v));

describe('useSlidingIndicator', () => {
  let restore: () => void;
  beforeEach(() => {
    vi.useFakeTimers();
    restore = stubLayout();
  });
  afterEach(() => {
    restore();
    vi.useRealTimers();
  });

  it('puts the indicator on the active item and follows it', () => {
    const { getByTestId, rerender } = render(<List active="a" />);
    const list = getByTestId('list');
    expect(box(list)).toEqual(['8px', '0px', '120px', '30px']);

    rerender(<List active="c" />);
    expect(box(list)).toEqual(['8px', '80px', '120px', '30px']);
  });

  it('turns transitions on only after the first placement', () => {
    const { getByTestId } = render(<List active="a" />);
    const list = getByTestId('list');
    expect(list).not.toHaveAttribute('data-ind');
    act(() => {
      vi.advanceTimersToNextFrame();
    });
    expect(list).toHaveAttribute('data-ind', 'on');
  });

  it('covers both items first, then settles on the new one', () => {
    const { getByTestId, rerender } = render(<List active="a" stretch />);
    const list = getByTestId('list');

    rerender(<List active="c" stretch />);
    // From the top of the first item to the bottom of the third.
    expect(box(list)).toEqual(['8px', '0px', '120px', `${80 + ITEM_H}px`]);

    act(() => {
      vi.runOnlyPendingTimers();
    });
    expect(box(list)).toEqual(['8px', '80px', '120px', '30px']);
  });

  it('settles on the last item when the selection moves again mid-stretch', () => {
    const { getByTestId, rerender } = render(<List active="a" stretch />);
    const list = getByTestId('list');

    rerender(<List active="c" stretch />);
    rerender(<List active="b" stretch />);
    act(() => {
      vi.runAllTimers();
    });
    expect(box(list)).toEqual(['8px', '40px', '120px', '30px']);
  });

  it('hides the indicator when nothing is active', () => {
    const { getByTestId, rerender } = render(<List active="a" />);
    const list = getByTestId('list');
    act(() => {
      vi.advanceTimersToNextFrame();
    });
    rerender(<List active={null} />);
    expect(list).not.toHaveAttribute('data-ind');
  });
});
