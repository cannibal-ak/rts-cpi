import React, { useEffect, useMemo, useRef, useState, type MutableRefObject } from 'react';
import {
  Box, Button, ToggleButton, ToggleButtonGroup,
  Select, MenuItem,
  TextField, Stack, Tooltip, Typography,
} from '@mui/material';
import { darken } from '@mui/material/styles';
import { CalendarToday, DateRange } from '@mui/icons-material';
import type { DashboardDateFilter } from '../../api/client';

// ── Presets ─────────────────────────────────────────────────
//   "anchor" is the most recent available date — when no data
//   exists yet we fall back to today's date.
type PresetKey = 'custom' | '7' | '14' | '30' | '90';
const PRESETS: { key: PresetKey; label: string; days: number | null }[] = [
  { key: 'custom', label: 'Custom range',  days: null },
  { key: '7',      label: 'Last 7 days',   days: 7   },
  { key: '14',     label: 'Last 14 days',  days: 14  },
  { key: '30',     label: 'Last 30 days',  days: 30  },
  { key: '90',     label: 'Last quarter',  days: 90  },
];

function fmt(d: Date): string {
  // YYYY-MM-DD in local time (matches backend's DATE column semantics).
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function rangeFromPreset(preset: PresetKey, anchor: string): { from: string; to: string } {
  const to = anchor;
  const days = PRESETS.find(p => p.key === preset)?.days ?? 7;
  const toDate = new Date(`${anchor}T00:00:00`);
  const fromDate = new Date(toDate);
  fromDate.setDate(toDate.getDate() - days + 1);
  return { from: fmt(fromDate), to };
}

const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;

/** A whole date. Years below 2000 are the half-typed ones Chrome emits on the
 *  way to the real year (0002, 0020, 0202), never a date anyone means. */
function isFullDate(value: string): boolean {
  return ISO_DAY.test(value) && value >= '2000-01-01';
}

/**
 * Why a typed From/To pair cannot be applied, or null when it can.
 *
 * Every edit of a native date input fires onChange — including the half-typed
 * states in between (a cleared segment is '', and typing a year digit by digit
 * passes through 0002, 0020 and 0202). Those used to go straight to the
 * dashboard: '' minted an UNSCOPED guest token (every capture date, while the
 * chip read "—"), a reversed pair was refused by the API and blanked the whole
 * dashboard, and each keystroke re-ran every chart. So typed dates stay a draft
 * until they form a range that can actually be shown, and the user applies it.
 *
 * Ends outside the captured span are fine — a preset reaches back before the
 * first capture on a young tenant, and the window simply holds fewer days —
 * so long as at least one capture falls inside. `availableDates` is
 * newest-first; with none known (still loading) only the dates themselves and
 * their order are checked.
 */
export function customRangeProblem(
  from: string,
  to: string,
  availableDates: string[],
): string | null {
  if (!isFullDate(from) || !isFullDate(to)) return 'Enter both dates.';
  if (from > to) return 'From must be on or before To.';
  if (availableDates.length > 0 && !availableDates.some(d => d >= from && d <= to)) {
    return 'No capture dates in this range.';
  }
  return null;
}

// ── Component ──────────────────────────────────────────────

export interface DateFilterToggleProps {
  availableDates: string[];           // newest first; may be empty while loading
  value: DashboardDateFilter;
  onChange: (next: DashboardDateFilter) => void;
  disabled?: boolean;
  /**
   * Drop the wrapper's own padding and top rule.
   *
   * The default wrapper is sized to sit directly under a page header, where
   * that rule separates it from the content above. Inside a popover the
   * surrounding Paper already owns both, and the rule just draws a stray line
   * across the top of the panel.
   */
  bare?: boolean;
  /**
   * Tenant-brand focus color (a literal color, not a theme path). The default
   * focus ring is theme-primary navy, which clashes inside brand-accented
   * hosts like WinAir's red cap-date popover. Omitted, nothing changes.
   */
  accent?: string;
  /**
   * Filled after every render with a function that applies the pending custom
   * range when it is valid and changed, else null. Lets a host apply it on its
   * own gesture — CapDateChip does on a click outside the popover, so a picked
   * range is not silently dropped (Escape still cancels).
   */
  commitRef?: MutableRefObject<(() => void) | null>;
}

export default function DateFilterToggle({
  availableDates, value, onChange, disabled, bare = false, accent, commitRef,
}: DateFilterToggleProps) {
  const anchor = availableDates[0] ?? fmt(new Date());
  const oldest = availableDates[availableDates.length - 1];
  const toInputRef = useRef<HTMLInputElement | null>(null);

  // ── Custom range draft ──
  // What the From/To inputs show. It only reaches onChange through Apply (or
  // Enter), and only when customRangeProblem finds nothing wrong — see there
  // for why half-typed dates must never be applied.
  const appliedFrom = value.mode === 'range' ? value.capDateFrom ?? '' : '';
  const appliedTo = value.mode === 'range' ? value.capDateTo ?? '' : '';
  const [draftFrom, setDraftFrom] = useState(appliedFrom);
  const [draftTo, setDraftTo] = useState(appliedTo);
  // "Custom range" picked from the preset list: show it even while the dates
  // still match a preset, until the user edits them or something is applied.
  const [customPicked, setCustomPicked] = useState(false);

  // Whatever is applied (a preset, a mode switch, Apply itself, or another
  // dashboard's dates) becomes the new starting point for the inputs.
  useEffect(() => {
    setDraftFrom(appliedFrom);
    setDraftTo(appliedTo);
    setCustomPicked(false);
  }, [appliedFrom, appliedTo]);

  const dirty = draftFrom !== appliedFrom || draftTo !== appliedTo;
  const problem = value.mode === 'range'
    ? customRangeProblem(draftFrom, draftTo, availableDates)
    : null;
  const canApply = !disabled && dirty && problem === null;

  const applyDraft = () => {
    if (!canApply) return;
    onChange({ mode: 'range', capDateFrom: draftFrom, capDateTo: draftTo });
  };

  // The preset the APPLIED range is. A preset ends at the newest capture, so a
  // 7-day window ending earlier is a custom range, not "Last 7 days". While
  // edits are pending it reads "Custom range": naming a preset then would claim
  // a range nothing has applied, and re-picking the preset shown would be a
  // silent no-op (MUI fires no onChange for the selected value).
  const currentPreset: PresetKey = useMemo(() => {
    if (customPicked || dirty || value.mode !== 'range' || !appliedFrom || !appliedTo) return 'custom';
    if (appliedTo !== anchor) return 'custom';
    for (const p of PRESETS) {
      if (p.days == null) continue;
      if (rangeFromPreset(p.key, anchor).from === appliedFrom) return p.key;
    }
    return 'custom';
  }, [customPicked, dirty, value.mode, appliedFrom, appliedTo, anchor]);

  // Seeds the inputs in the same event as the change it applies, so they
  // never show a frame of the previous dates (the resync effect only catches
  // changes made elsewhere, such as a dashboard switch).
  const applyRange = (from: string, to: string) => {
    setDraftFrom(from);
    setDraftTo(to);
    setCustomPicked(false);
    onChange({ mode: 'range', capDateFrom: from, capDateTo: to });
  };

  const handleMode = (_e: unknown, next: 'single' | 'range' | null) => {
    if (!next || next === value.mode) return;
    if (next === 'single') {
      onChange({ mode: 'single', capDateEq: anchor });
    } else {
      const { from, to } = rangeFromPreset('7', anchor);
      applyRange(from, to);
    }
  };

  const handleDayPick = (date: string) => {
    if (date === value.capDateEq) return;
    onChange({ mode: 'single', capDateEq: date });
  };

  const handlePreset = (preset: PresetKey) => {
    if (preset === 'custom') {
      // Nothing to apply yet: the dates are edited beside it. Re-applying the
      // current range here re-ran every chart for no change.
      setCustomPicked(true);
      return;
    }
    const { from, to } = rangeFromPreset(preset, anchor);
    if (value.mode === 'range' && from === appliedFrom && to === appliedTo) {
      // Already applied — just drop any unapplied edits.
      setDraftFrom(from);
      setDraftTo(to);
      setCustomPicked(false);
      return;
    }
    applyRange(from, to);
  };

  const handleDraftKey = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      applyDraft();
    }
  };

  // ── Shared sx for compact inputs (Select / TextField) — keeps the bar ~32px tall.
  const compactInputSx = {
    '& .MuiOutlinedInput-root': { height: 28, fontSize: 12 },
    '& .MuiOutlinedInput-input': { py: 0, fontSize: 12 },
    '& input[type="date"]': { py: 0, fontSize: 12, height: 28, boxSizing: 'border-box' as const },
    // Both selector forms on purpose: on a bare <Select> the sx host IS the
    // OutlinedInput root, so the descendant form alone silently misses it.
    ...(accent && {
      '&.MuiOutlinedInput-root.Mui-focused .MuiOutlinedInput-notchedOutline, & .MuiOutlinedInput-root.Mui-focused .MuiOutlinedInput-notchedOutline':
        { borderColor: accent },
    }),
  };
  const inlineLabelSx = { fontSize: 12, color: 'text.secondary', whiteSpace: 'nowrap' as const };

  const toggleGroupSx = {
    '& .MuiToggleButton-root': {
      py: '4px', px: '12px',
      fontSize: 12,
      lineHeight: 1.2,
      textTransform: 'none',
    },
  };

  // Shown only once the inputs differ from what is applied: an applied range
  // is always valid, and an untouched form has nothing to explain.
  const showProblem = value.mode === 'range' && dirty && problem !== null;
  const message = showProblem
    ? problem
    : value.mode === 'range' && dirty ? 'Press Apply to update the charts.' : null;
  const messageColor = showProblem ? 'error.main' : 'text.secondary';
  // min/max grey out days outside the captured span in the browser's picker;
  // advisory only (a range may reach past it, see customRangeProblem).
  const dateInputProps = {
    min: oldest,
    max: availableDates[0],
    'aria-describedby': message ? 'cpi-range-message' : undefined,
  };
  // Always mounted in range mode, so a screen reader announces each change
  // (a live region inserted together with its text is often missed). Inline
  // it stays on the control row — the bar must not grow and push the page
  // down while editing; in the popover it takes a line of its own.
  const messageNode = value.mode === 'range' ? (
    <Typography
      id="cpi-range-message"
      role="status"
      aria-live="polite"
      noWrap={!bare}
      title={!bare && message ? message : undefined}
      sx={{
        fontSize: 12,
        color: messageColor,
        ...(bare ? { mt: message ? 0.75 : 0 } : { maxWidth: 320, minWidth: 0 }),
      }}
    >
      {message ?? ''}
    </Typography>
  ) : null;

  // The popover's host applies a valid, changed draft on a click outside
  // (CapDateChip); Escape still cancels.
  useEffect(() => {
    if (commitRef) commitRef.current = canApply ? applyDraft : null;
  });

  return (
    <Box
      sx={bare ? undefined : {
        px: '12px', py: '4px',
        borderTop: '0.5px solid',
        borderColor: 'divider',
      }}
    >
      {/* Rows wrap rather than overflow: the popover is capped at the viewport
          and the inline bar shares its width with the sidebar. */}
      <Stack
        direction={{ xs: 'column', md: 'row' }}
        spacing={1.5}
        useFlexGap
        flexWrap="wrap"
        alignItems={{ xs: 'stretch', md: 'center' }}
      >
        <ToggleButtonGroup
          exclusive
          size="small"
          value={value.mode}
          onChange={handleMode}
          disabled={disabled}
          aria-label="Date filter mode"
          sx={toggleGroupSx}
        >
          <ToggleButton value="single" aria-label="Single day">
            <CalendarToday sx={{ fontSize: 14, mr: 0.5 }} />
            Single day
          </ToggleButton>
          <ToggleButton value="range" aria-label="Date range">
            <DateRange sx={{ fontSize: 14, mr: 0.5 }} />
            Date range
          </ToggleButton>
        </ToggleButtonGroup>

        {value.mode === 'single' && (
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography component="label" htmlFor="cpi-cap-date-select" sx={inlineLabelSx}>
              Cap Date:
            </Typography>
            <Select
              id="cpi-cap-date-select"
              size="small"
              disabled={disabled}
              value={value.capDateEq && availableDates.includes(value.capDateEq) ? value.capDateEq : ''}
              onChange={(e) => handleDayPick(String(e.target.value))}
              sx={{ minWidth: 150, ...compactInputSx }}
            >
              {availableDates.length === 0 && (
                <MenuItem value="" disabled>No dates available</MenuItem>
              )}
              {availableDates.map(d => (
                <MenuItem key={d} value={d}>{d}</MenuItem>
              ))}
            </Select>
          </Stack>
        )}

        {value.mode === 'range' && (
          <Stack
            direction={{ xs: 'column', sm: 'row' }}
            spacing={1.5}
            useFlexGap
            flexWrap="wrap"
            alignItems="center"
            flexGrow={1}
          >
            <Stack direction="row" spacing={1} alignItems="center">
              <Typography component="label" htmlFor="cpi-range-preset" sx={inlineLabelSx}>
                Preset:
              </Typography>
              <Select
                id="cpi-range-preset"
                size="small"
                disabled={disabled}
                value={currentPreset}
                onChange={(e) => handlePreset(e.target.value as PresetKey)}
                sx={{ minWidth: 130, ...compactInputSx }}
              >
                {PRESETS.map(p => (
                  <MenuItem key={p.key} value={p.key}>{p.label}</MenuItem>
                ))}
              </Select>
            </Stack>

            <Stack direction="row" spacing={1} alignItems="center">
              <Typography component="label" htmlFor="cpi-range-from" sx={inlineLabelSx}>
                From:
              </Typography>
              <Tooltip title="From (inclusive)">
                <TextField
                  id="cpi-range-from"
                  size="small"
                  type="date"
                  disabled={disabled}
                  value={draftFrom}
                  inputProps={dateInputProps}
                  error={showProblem}
                  onChange={(e) => { setDraftFrom(e.target.value); setCustomPicked(false); }}
                  onKeyDown={handleDraftKey}
                  sx={{ minWidth: 140, ...compactInputSx }}
                />
              </Tooltip>
            </Stack>

            <Stack direction="row" spacing={1} alignItems="center">
              <Typography component="label" htmlFor="cpi-range-to" sx={inlineLabelSx}>
                To:
              </Typography>
              <Tooltip title="To (inclusive)">
                <TextField
                  id="cpi-range-to"
                  size="small"
                  type="date"
                  disabled={disabled}
                  value={draftTo}
                  inputRef={toInputRef}
                  inputProps={dateInputProps}
                  error={showProblem}
                  onChange={(e) => { setDraftTo(e.target.value); setCustomPicked(false); }}
                  onKeyDown={handleDraftKey}
                  sx={{ minWidth: 140, ...compactInputSx }}
                />
              </Tooltip>
            </Stack>

            <Button
              size="small"
              variant="contained"
              disableElevation
              disabled={!canApply}
              onClick={() => {
                applyDraft();
                // The button disables itself once applied; without this the
                // keyboard focus would fall back to the page.
                toInputRef.current?.focus();
              }}
              sx={{
                height: 28,
                minWidth: 64,
                fontSize: 12,
                textTransform: 'none',
                ...(accent && {
                  bgcolor: accent,
                  '&:hover': { bgcolor: darken(accent, 0.2) },
                }),
              }}
            >
              Apply
            </Button>
            {!bare && messageNode}
          </Stack>
        )}

      </Stack>

      {bare && messageNode}
    </Box>
  );
}
