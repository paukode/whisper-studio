import { describe, expect, it, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { HelpTip } from './HelpTip';

describe('HelpTip', () => {
  it('is a real button described by its tooltip text', () => {
    render(<HelpTip text="Balanced detail." />);
    const btn = screen.getByRole('button', { name: 'Help' });
    const tip = screen.getByText('Balanced detail.');
    expect(tip.getAttribute('role')).toBe('tooltip');
    expect(btn.getAttribute('aria-describedby')).toBe(tip.id);
  });

  it('swallows clicks so a tip inside a selectable row never triggers it', () => {
    const onRowClick = vi.fn();
    render(
      <div onClick={onRowClick}>
        <HelpTip text="Short, direct answers." />
      </div>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Help' }));
    expect(onRowClick).not.toHaveBeenCalled();
  });

  it('dismisses on Escape by dropping focus, without bubbling to global ESC handlers', () => {
    render(<HelpTip text="Thorough, expansive answers." />);
    const btn = screen.getByRole('button', { name: 'Help' });
    btn.focus();
    expect(document.activeElement).toBe(btn);
    fireEvent.keyDown(btn, { key: 'Escape' });
    expect(document.activeElement).not.toBe(btn);
  });

  it('shows the bubble on the page body while hovered, and none while hidden', () => {
    const { container } = render(<div style={{ overflow: 'auto' }}><HelpTip text="Plan first." /></div>);
    const btn = screen.getByRole('button', { name: 'Help' });
    // Hidden: no bubble anywhere, so a scrolling panel gets no extra width.
    expect(document.querySelector('.help-tip-bubble')).toBeNull();
    fireEvent.mouseEnter(btn);
    const bubble = document.querySelector('.help-tip-bubble') as HTMLElement;
    expect(bubble).toHaveTextContent('Plan first.');
    expect(container.contains(bubble)).toBe(false);
    fireEvent.keyDown(btn, { key: 'Escape' });
    expect(document.querySelector('.help-tip-bubble')).toBeNull();
  });
});
