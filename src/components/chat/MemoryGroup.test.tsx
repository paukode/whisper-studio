/**
 * The composer's Memory capsule: it shows whether memory is on, and its panel
 * holds the switch, the memory files, and the project memory of the session's
 * folder. A session with no folder has no project memory.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

vi.mock('@/api/client', () => ({ get: vi.fn(), put: vi.fn(() => Promise.resolve({})), post: vi.fn(), del: vi.fn() }));

import { MemoryGroup } from './MemoryGroup';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';

function renderMemory(props: Partial<React.ComponentProps<typeof MemoryGroup>> = {}) {
  return render(<MemoryGroup open onToggle={vi.fn()} onClose={vi.fn()} folder="/Users/me/code/quiz" {...props} />);
}

afterEach(() => {
  useSettingsStore.setState({ memoryOn: true });
  useUIStore.setState({ memoryViewerOpen: false, memoryEditorOpen: false });
});

describe('MemoryGroup', () => {
  it('says whether memory is on', () => {
    useSettingsStore.setState({ memoryOn: false });
    renderMemory({ open: false });
    expect(screen.getByRole('button', { name: 'Memory off' })).toBeTruthy();
  });

  it('turns memory on and off from the switch', () => {
    const setMemoryOn = vi.fn();
    useSettingsStore.setState({ memoryOn: true, setMemoryOn });
    renderMemory();
    fireEvent.click(screen.getByTestId('memory-switch'));
    expect(setMemoryOn).toHaveBeenCalledWith(false);
  });

  it("opens the project memory of the session's folder", () => {
    const onClose = vi.fn();
    renderMemory({ onClose });
    expect(screen.getByTestId('project-memory').parentElement!.querySelector('[role="tooltip"]')).toHaveTextContent('quiz');
    fireEvent.click(screen.getByTestId('project-memory'));
    expect(useUIStore.getState().memoryEditorOpen).toBe(true);
    expect(onClose).toHaveBeenCalled();
  });

  it('has no project memory for a session with no folder', () => {
    renderMemory({ folder: '' });
    expect(screen.queryByTestId('project-memory')).toBeNull();
    expect(screen.getByTestId('no-project-memory')).toHaveTextContent('No project memory');
    expect(screen.getByTestId('no-project-memory').querySelector('[role="tooltip"]')).toHaveTextContent('has no folder');
  });

  it('opens the memory files', () => {
    renderMemory();
    fireEvent.click(screen.getByTestId('memory-files'));
    expect(useUIStore.getState().memoryViewerOpen).toBe(true);
  });
});
