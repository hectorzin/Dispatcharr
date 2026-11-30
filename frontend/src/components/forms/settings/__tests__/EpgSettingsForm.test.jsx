import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import EpgSettingsForm from '../EpgSettingsForm';

vi.mock('../../../../store/settings.jsx', () => {
  const mock = vi.fn();
  mock.getState = vi.fn();
  return { default: mock };
});

// Real parse/diff helpers; only the network save is stubbed.
vi.mock('../../../../utils/pages/SettingsUtils.js', async (importOriginal) => ({
  ...(await importOriginal()),
  saveGroupSettings: vi.fn(),
}));

vi.mock('@mantine/core', () => ({
  Alert: ({ title }) => <div data-testid="alert">{title}</div>,
  Button: ({ children, type, disabled, onClick }) => (
    <button type={type || 'button'} disabled={disabled} onClick={onClick}>
      {children}
    </button>
  ),
  Flex: ({ children }) => <div>{children}</div>,
  Stack: ({ children }) => <div>{children}</div>,
  Text: ({ children }) => <div>{children}</div>,
  Checkbox: ({ label, checked, onChange }) => (
    <label>{label}<input type="checkbox" aria-label={label} checked={checked || false} onChange={onChange} /></label>
  ),
  NumberInput: ({ label, value, onChange, error }) => (
    <label>
      {label}
      <input
        aria-label={label}
        type="number"
        value={value ?? ''}
        onChange={(e) =>
          onChange(e.target.value === '' ? '' : Number(e.target.value))
        }
      />
      {error && <span role="alert">{error}</span>}
    </label>
  ),
}));

import useSettingsStore from '../../../../store/settings.jsx';
import { saveGroupSettings } from '../../../../utils/pages/SettingsUtils.js';

const storedSettings = (value) => ({
  epg_settings: { id: 7, key: 'epg_settings', value },
});

const setStore = (settings) => {
  useSettingsStore.mockImplementation((selector) => selector({ settings }));
  useSettingsStore.getState.mockReturnValue({ settings });
};

const field = (label) => screen.getByLabelText(label);

describe('EpgSettingsForm', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    saveGroupSettings.mockResolvedValue(undefined);
  });

  it('shows the defaults when nothing is stored', () => {
    setStore({});
    render(<EpgSettingsForm active />);

    expect(field('Minimum guide history (days)').value).toBe('1');
    expect(field('Maximum guide history (days)').value).toBe('30');
    expect(field('Default days back').value).toBe('0');
    expect(field('Default days forward').value).toBe('0');
    expect(screen.getAllByLabelText('Fuzzy high confidence').map((input) => input.value)).toEqual(['90', '85', '98']);
    expect(screen.getAllByLabelText('ML high confidence').map((input) => input.value)).toEqual(['75', '65', '95']);
    expect(screen.getAllByLabelText('Fuzzy minimum for ML last resort').map((input) => input.value)).toEqual(['50', '20', '95']);
  });

  it('shows the conservative unattended profile in percentage units', () => {
    setStore({});
    render(<EpgSettingsForm active />);
    const scores = screen.getAllByLabelText('ML high confidence');
    expect(scores.map((input) => input.value)).toEqual(['75', '65', '95']);
    expect(screen.getAllByLabelText('Enable Machine Learning').map((input) => input.checked)).toEqual([true, true, false]);
  });

  it('restores the original manual and conservative automatic defaults', () => {
    setStore({});
    render(<EpgSettingsForm active />);
    fireEvent.change(screen.getAllByLabelText('Fuzzy high confidence')[0], {
      target: { value: '40' },
    });
    fireEvent.click(screen.getByText('Restore default matching thresholds'));
    expect(screen.getAllByLabelText('Fuzzy high confidence').map((input) => input.value)).toEqual(['90', '85', '98']);
  });

  it('stores ML percentage inputs as 0-to-1 scores', async () => {
    const settings = storedSettings({
      epg_match_automatic_ml_high_confidence: 0.95,
      epg_match_automatic_ml_last_resort: 0.95,
    });
    setStore(settings);
    render(<EpgSettingsForm active />);
    fireEvent.change(screen.getAllByLabelText('ML high confidence')[2], {
      target: { value: '94' },
    });
    fireEvent.change(screen.getAllByLabelText('ML last resort')[2], {
      target: { value: '94' },
    });
    fireEvent.click(screen.getByText('Save'));

    await waitFor(() => expect(saveGroupSettings).toHaveBeenCalledTimes(1));
    expect(saveGroupSettings).toHaveBeenCalledWith(settings, 'epg_settings', {
      epg_match_automatic_ml_high_confidence: 0.94,
      epg_match_automatic_ml_last_resort: 0.94,
    });
  });

  it('loads stored values, including a stored 0', () => {
    setStore(
      storedSettings({
        epg_history_min_days: 0,
        epg_history_max_days: 14,
        epg_default_prev_days: 3,
        epg_default_days: 0,
      })
    );
    render(<EpgSettingsForm active />);

    expect(field('Minimum guide history (days)').value).toBe('0');
    expect(field('Maximum guide history (days)').value).toBe('14');
    expect(field('Default days back').value).toBe('3');
  });

  it('saves only the fields that changed', async () => {
    const settings = storedSettings({
      epg_history_min_days: 1,
      epg_history_max_days: 30,
      epg_default_prev_days: 0,
      epg_default_days: 0,
    });
    setStore(settings);
    render(<EpgSettingsForm active />);

    fireEvent.change(field('Maximum guide history (days)'), {
      target: { value: '14' },
    });
    fireEvent.click(screen.getByText('Save'));

    await waitFor(() => expect(saveGroupSettings).toHaveBeenCalledTimes(1));
    expect(saveGroupSettings).toHaveBeenCalledWith(
      settings,
      'epg_settings',
      { epg_history_max_days: 14 }
    );
    expect(await screen.findByTestId('alert')).toHaveTextContent(
      'Saved Successfully'
    );
  });

  it('rejects a minimum above the maximum', async () => {
    setStore({});
    render(<EpgSettingsForm active />);

    fireEvent.change(field('Minimum guide history (days)'), {
      target: { value: '40' },
    });
    fireEvent.click(screen.getByText('Save'));

    expect(
      await screen.findByText('Minimum cannot be greater than the maximum')
    ).toBeInTheDocument();
    expect(saveGroupSettings).not.toHaveBeenCalled();
  });

  it('rejects default days back above the maximum', async () => {
    setStore({});
    render(<EpgSettingsForm active />);

    fireEvent.change(field('Default days back'), { target: { value: '31' } });
    fireEvent.click(screen.getByText('Save'));

    expect(
      await screen.findByText('Cannot be greater than the maximum guide history')
    ).toBeInTheDocument();
    expect(saveGroupSettings).not.toHaveBeenCalled();
  });

  it('does not save an emptied field', async () => {
    setStore({});
    render(<EpgSettingsForm active />);

    fireEvent.change(field('Default days forward'), { target: { value: '' } });
    fireEvent.click(screen.getByText('Save'));

    expect(
      await screen.findByText('Enter a whole number of days')
    ).toBeInTheDocument();
    expect(saveGroupSettings).not.toHaveBeenCalled();
  });
});
