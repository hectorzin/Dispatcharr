import useSettingsStore from '../../../store/settings.jsx';
import React, { useEffect, useState } from 'react';
import {
  getChangedGroupSettings,
  parseGroupSettings,
  saveGroupSettings,
} from '../../../utils/pages/SettingsUtils.js';
import useSettingsSaveGuard from '../../../hooks/useSettingsSaveGuard.jsx';
import { Alert, Button, Checkbox, Flex, NumberInput, Stack, Text } from '@mantine/core';
import { useForm } from '@mantine/form';

const EPG_GROUP = 'epg_settings';
const ABSOLUTE_MAX_DAYS = 365;
const PROFILES = {
  manual_bulk: { fuzzy_high_confidence: 90, fuzzy_skip_ml: 80, fuzzy_medium_confidence: 70, ml_high_confidence: 75, ml_last_resort: 65, fuzzy_last_resort_min: 50, fuzzy_enabled: true, ml_enabled: true },
  manual_individual: { fuzzy_high_confidence: 85, fuzzy_skip_ml: 75, fuzzy_medium_confidence: 40, ml_high_confidence: 65, ml_last_resort: 50, fuzzy_last_resort_min: 20, fuzzy_enabled: true, ml_enabled: true },
  automatic: { fuzzy_high_confidence: 98, fuzzy_skip_ml: 98, fuzzy_medium_confidence: 95, ml_high_confidence: 95, ml_last_resort: 95, fuzzy_last_resort_min: 95, fuzzy_enabled: true, ml_enabled: false },
};
const PROFILE_LABELS = { manual_bulk: 'Manual bulk matching', manual_individual: 'Manual single-channel matching', automatic: 'Automatic matching after XMLTV refresh' };
const PROFILE_FIELDS = Object.entries(PROFILES).flatMap(([profile, values]) => Object.keys(values).map((field) => `epg_match_${profile}_${field}`));

// epg_settings is shared with the EPG match dialog. Load and save only the
// fields this form owns so it never rewrites the match settings.
const OWN_FIELDS = [
  'epg_history_min_days',
  'epg_history_max_days',
  'epg_default_prev_days',
  'epg_default_days',
  ...PROFILE_FIELDS,
];

const toFormValues = (settings) => {
  const parsed = parseGroupSettings(settings, EPG_GROUP);
  const result = Object.fromEntries(OWN_FIELDS.map((field) => [field, parsed[field]]));
  for (const [profile, defaults] of Object.entries(PROFILES)) {
    for (const [field, defaultValue] of Object.entries(defaults)) {
      const key = `epg_match_${profile}_${field}`;
      const raw = parsed[key];
      result[key] = raw == null ? defaultValue : raw;
      if (['ml_high_confidence', 'ml_last_resort'].includes(field)) result[key] *= 100;
    }
  }
  return result;
};

const restoreMatchDefaults = () => Object.fromEntries(
  Object.entries(PROFILES).flatMap(([profile, values]) =>
    Object.entries(values).map(([field, value]) => [
      `epg_match_${profile}_${field}`, ['ml_high_confidence', 'ml_last_resort'].includes(field) ? value * 100 : value,
    ])
  )
);
const MATCH_STORAGE_DEFAULTS = Object.fromEntries(
  Object.entries(PROFILES).flatMap(([profile, values]) =>
    Object.entries(values).map(([field, value]) => [
      `epg_match_${profile}_${field}`,
      ['ml_high_confidence', 'ml_last_resort'].includes(field) ? value / 100 : value,
    ])
  ).concat([
    ['epg_history_min_days', 1],
    ['epg_history_max_days', 30],
    ['epg_default_prev_days', 0],
    ['epg_default_days', 0],
  ])
);

const validateMatchProfile = (profile, field, value, values) => {
  if (field.endsWith('_enabled')) return null;
  const score = Number(value);
  if (value === '' || !Number.isFinite(score) || score < 0 || score > 100) {
    return 'Enter a score from 0 to 100';
  }
  const get = (name) => Number(values[`epg_match_${profile}_${name}`]);
  if (field === 'fuzzy_high_confidence' && score < get('fuzzy_skip_ml')) return 'Must be at least the Fuzzy score accepted without ML';
  if (field === 'fuzzy_skip_ml' && (score > get('fuzzy_high_confidence') || score < get('fuzzy_medium_confidence'))) return 'Must be between Fuzzy high confidence and the minimum score for ML';
  if (field === 'fuzzy_medium_confidence' && score > get('fuzzy_skip_ml')) return 'Cannot exceed the Fuzzy score accepted without ML';
  if (field === 'fuzzy_last_resort_min' && score > get('fuzzy_medium_confidence')) return 'Cannot exceed the minimum score for ML validation';
  if (field === 'ml_high_confidence' && score < get('ml_last_resort')) return 'Must be at least the ML last-resort score';
  if (field === 'ml_last_resort' && score > get('ml_high_confidence')) return 'Cannot exceed ML high confidence';
  return null;
};

// An emptied field would be saved as null and silently fall back to the default.
const requireDays = (value) =>
  value === '' || value == null || !Number.isInteger(Number(value))
    ? 'Enter a whole number of days'
    : null;

const EpgSettingsForm = React.memo(({ active }) => {
  const settings = useSettingsStore((s) => s.settings);
  const [saved, setSaved] = useState(false);
  const { isSavingRef, runSave } = useSettingsSaveGuard();

  const form = useForm({
    mode: 'controlled',
    initialValues: {
      epg_history_min_days: 1,
      epg_history_max_days: 30,
      epg_default_prev_days: 0,
      epg_default_days: 0,
      ...restoreMatchDefaults(),
    },
    validate: {
      epg_history_min_days: (value, values) =>
        requireDays(value) ??
        (Number(value) > Number(values.epg_history_max_days)
          ? 'Minimum cannot be greater than the maximum'
          : null),
      epg_history_max_days: requireDays,
      epg_default_prev_days: (value, values) =>
        requireDays(value) ??
        (Number(value) > Number(values.epg_history_max_days)
          ? 'Cannot be greater than the maximum guide history'
          : null),
      epg_default_days: requireDays,
      ...Object.entries(PROFILES).flatMap(([profile, profileValues]) =>
        Object.keys(profileValues).map((field) => [
          `epg_match_${profile}_${field}`,
          (value, values) => validateMatchProfile(profile, field, value, values),
        ])
      ).reduce((validators, [field, validator]) => ({ ...validators, [field]: validator }), {}),
    },
  });

  useEffect(() => {
    if (!active) setSaved(false);
  }, [active]);

  useEffect(() => {
    if (settings && !isSavingRef.current) {
      form.setValues(toFormValues(settings));
    }
    // form / isSavingRef are stable; re-running on every form identity would
    // wipe in-progress edits whenever Mantine recreates the form object.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settings]);

  const onSubmit = async () => {
    setSaved(false);
    const formValues = { ...form.getValues() };
    for (const [profile, values] of Object.entries(PROFILES)) {
      for (const field of Object.keys(values).filter((key) => ['ml_high_confidence', 'ml_last_resort'].includes(key))) {
        const key = `epg_match_${profile}_${field}`;
        formValues[key] = Number(formValues[key]) / 100;
      }
    }
    const storedGroup = settings?.[EPG_GROUP];
    const compareSettings = {
      ...settings,
      [EPG_GROUP]: {
        ...storedGroup,
        value: { ...MATCH_STORAGE_DEFAULTS, ...(storedGroup?.value || {}) },
      },
    };
    const changedSettings = getChangedGroupSettings(
      formValues,
      compareSettings,
      EPG_GROUP
    );

    try {
      await runSave(async () => {
        await saveGroupSettings(settings, EPG_GROUP, changedSettings);
        const latestSettings = useSettingsStore.getState().settings;
        if (latestSettings) {
          form.setValues(toFormValues(latestSettings));
        }
        setSaved(true);
      });
    } catch (error) {
      console.error('Error saving EPG settings:', error);
    }
  };

  return (
    <form onSubmit={form.onSubmit(onSubmit)}>
      <Stack gap="sm">
        {saved && (
          <Alert variant="light" color="green" title="Saved Successfully" />
        )}
        <NumberInput
          label="Minimum guide history (days)"
          description="Every channel keeps at least this many days of programmes that have already ended. 0 keeps none, unless that channel's catch-up days are higher."
          min={0}
          max={ABSOLUTE_MAX_DAYS}
          allowDecimal={false}
          {...form.getInputProps('epg_history_min_days')}
        />
        <NumberInput
          label="Maximum guide history (days)"
          description="Hard cap on how many days of ended programmes are kept, and how far back an EPG client can request."
          min={0}
          max={ABSOLUTE_MAX_DAYS}
          allowDecimal={false}
          {...form.getInputProps('epg_history_max_days')}
        />
        <NumberInput
          label="Default days back"
          description="Past days included when a client does not ask and the user has not set Days back. 0 means no past programmes. Cannot exceed the maximum."
          min={0}
          max={Number(form.values.epg_history_max_days) || 0}
          allowDecimal={false}
          {...form.getInputProps('epg_default_prev_days')}
        />
        <NumberInput
          label="Default days forward"
          description="Future days included when a client does not ask and the user has not set Days forward. 0 means all stored future programmes."
          min={0}
          max={ABSOLUTE_MAX_DAYS}
          allowDecimal={false}
          {...form.getInputProps('epg_default_days')}
        />
        <Text fw={600} mt="md">EPG name matching</Text>
        <Text size="sm" c="dimmed">Exact TVG-ID, Gracenote, exact names and accredited schedule equivalences are independent of these settings. Machine learning scores are entered as percentages and stored as 0–1 values.</Text>
        {Object.entries(PROFILES).map(([profile]) => (
          <Stack key={profile} gap="xs" p="sm" style={{ border: '1px solid var(--mantine-color-default-border)', borderRadius: 'var(--mantine-radius-sm)' }}>
            <Text fw={600}>{PROFILE_LABELS[profile]}</Text>
            <Checkbox label="Enable Fuzzy matching" {...form.getInputProps(`epg_match_${profile}_fuzzy_enabled`, { type: 'checkbox' })} />
            <Checkbox label="Enable Machine Learning" {...form.getInputProps(`epg_match_${profile}_ml_enabled`, { type: 'checkbox' })} />
            {[
              ['fuzzy_high_confidence', 'Fuzzy high confidence', 'Accept a Fuzzy match immediately at or above this score.'],
              ['fuzzy_skip_ml', 'Fuzzy score accepted without ML', 'Accept at or above this score without asking ML to validate it.'],
              ['fuzzy_medium_confidence', 'Minimum score for ML validation', 'Below this Fuzzy score, the single-candidate ML check is skipped.'],
              ['ml_high_confidence', 'ML high confidence', 'Accept an ML validation at or above this score.'],
              ['ml_last_resort', 'ML last resort', 'Minimum ML score accepted for the last-resort candidate check.'],
              ['fuzzy_last_resort_min', 'Fuzzy minimum for ML last resort', 'Minimum Fuzzy score for the last-resort ML candidate check.'],
            ].map(([field, label, description]) => (
              <NumberInput key={field} label={label} description={description} suffix="%" min={0} max={100} decimalScale={2} {...form.getInputProps(`epg_match_${profile}_${field}`)} />
            ))}
          </Stack>
        ))}
        <Button type="button" variant="light" onClick={() => form.setValues(restoreMatchDefaults())}>Restore default matching thresholds</Button>
        <Flex mih={50} gap="xs" justify="flex-end" align="flex-end">
          <Button
            type="submit"
            disabled={form.submitting}
            variant="default"
          >
            Save
          </Button>
        </Flex>
      </Stack>
    </form>
  );
});

EpgSettingsForm.displayName = 'EpgSettingsForm';

export default EpgSettingsForm;
