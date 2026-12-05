import { act, fireEvent, render } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { postMock } = vi.hoisted(() => ({ postMock: vi.fn() }));
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  post: postMock,
}));

import { useSettingsStore } from '@/stores/settingsStore';
import { UserMessageText } from './UserMessageText';

/**
 * A sent user message renders as the markdown the composer wrote: lists and
 * marks are formatted, a single newline is a line break, raw HTML is text,
 * and each `/skill-name` of an enabled skill is a link that shows the skill.
 */
describe('UserMessageText', () => {
  beforeEach(() => {
    postMock.mockReset();
    postMock.mockResolvedValue({});
    useSettingsStore.setState({
      skills: [
        { name: 'meeting_notes', description: 'Notes', enabled: true },
        { name: 'old-skill', description: 'Off', enabled: false },
      ],
    });
  });

  it('renders a list and bold text as formatted markup', () => {
    const { container } = render(<UserMessageText text={'Plan:\n\n- **first** step\n- second step'} />);
    const items = container.querySelectorAll('ul > li');
    expect(Array.from(items, (li) => li.textContent)).toEqual(['first step', 'second step']);
    expect(container.querySelector('li strong')?.textContent).toBe('first');
  });

  it('renders a single newline as a line break between the two lines', () => {
    const { container } = render(<UserMessageText text={'line one\nline two'} />);
    const p = container.querySelector('p');
    expect(p?.querySelector('br')).not.toBeNull();
    expect(p?.textContent).toContain('line one');
    expect(p?.textContent).toContain('line two');
  });

  it('shows raw HTML as text, never as markup', () => {
    const { container } = render(
      <UserMessageText text={'say <b>x</b> and <script>alert(1)</script>'} />,
    );
    expect(container.querySelector('b')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.textContent).toContain('<b>x</b>');
    expect(container.textContent).toContain('<script>');
  });

  it('links an enabled skill, and a click asks the server to reveal that skill', () => {
    const { container } = render(<UserMessageText text={'please run /meeting-notes now'} />);
    const links = container.querySelectorAll<HTMLButtonElement>('button.skill-link');
    expect(links).toHaveLength(1);
    expect(links[0].textContent).toBe('/meeting-notes');
    fireEvent.click(links[0]);
    expect(postMock).toHaveBeenCalledTimes(1);
    expect(postMock.mock.calls[0][0]).toBe('/api/skills/meeting_notes/reveal');
  });

  it('does not link a disabled skill, an unknown name, a name in inline code, or a path', () => {
    const { container } = render(
      <UserMessageText text={'/old-skill and /nope and `/meeting-notes` and src/meeting-notes and a/b'} />,
    );
    expect(container.querySelector('button.skill-link')).toBeNull();
    expect(container.querySelector('code')?.textContent).toBe('/meeting-notes');
    expect(container.textContent).toContain('/old-skill');
    expect(container.textContent).toContain('/nope');
    fireEvent.click(container.firstElementChild as Element);
    expect(postMock).not.toHaveBeenCalled();
  });

  it('drops the link of a skill that is turned off after the message rendered', () => {
    const { container } = render(<UserMessageText text={'use /meeting_notes please'} />);
    expect(container.querySelectorAll('.skill-link')).toHaveLength(1);
    act(() => {
      useSettingsStore.setState({ skills: [{ name: 'meeting_notes', description: 'Notes', enabled: false }] });
    });
    expect(container.querySelectorAll('.skill-link')).toHaveLength(0);
    expect(container.textContent).toContain('use /meeting_notes please');
  });
});
