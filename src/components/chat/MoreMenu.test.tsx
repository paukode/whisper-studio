import { beforeEach, describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MoreMenu } from './MoreMenu';
import { useSettingsStore } from '@/stores/settingsStore';

function renderMenu() {
  render(
    <MoreMenu
      open
      section={null}
      setSection={() => {}}
      onToggle={() => {}}
      onClose={() => {}}
      indexes={[]}
      selectedIndexes={[]}
      toggleIndex={() => {}}
      wsConnected={false}
      onInsertSkill={() => {}}
    />,
  );
}

describe('MoreMenu Memory row', () => {
  beforeEach(() => {
    useSettingsStore.setState({ memoryOn: true });
  });

  it('reads On when memory is on', () => {
    renderMenu();
    const row = screen.getByText('Memory').closest('button')!;
    expect(row).toHaveTextContent('On');
  });

  it('reads Off when memory is off', () => {
    useSettingsStore.setState({ memoryOn: false });
    renderMenu();
    const row = screen.getByText('Memory').closest('button')!;
    expect(row).toHaveTextContent('Off');
  });
});

describe('MoreMenu count badge', () => {
  it('counts the hidden settings that are switched on', () => {
    useSettingsStore.setState({ memoryOn: true });
    render(
      <MoreMenu
        open={false}
        section={null}
        setSection={() => {}}
        onToggle={() => {}}
        onClose={() => {}}
        indexes={[{ path: '/a', name: 'a', files: 1, chunks: 1 }, { path: '/b', name: 'b', files: 1, chunks: 1 }] as never}
        selectedIndexes={['/a']}
        toggleIndex={() => {}}
        wsConnected={false}
        onInsertSkill={() => {}}
      />,
    );
    expect(screen.getByTestId('more-badge')).toHaveTextContent('2');
    expect(screen.getByRole('button', { name: /More controls, 2 on/ })).toBeTruthy();
  });

  it('shows no badge when nothing hidden is on', () => {
    useSettingsStore.setState({ memoryOn: false });
    renderMenu();
    expect(screen.queryByTestId('more-badge')).toBeNull();
  });
});
