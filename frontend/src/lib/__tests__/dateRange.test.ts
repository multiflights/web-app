import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getDatesInRange } from '../dateRange';

const TIME_ZONES = [
  {
    timeZone: 'Europe/Berlin',
    spring: ['2027-03-27', '2027-03-28', '2027-03-29', '2027-03-30'],
    autumn: ['2027-10-30', '2027-10-31', '2027-11-01', '2027-11-02'],
  },
  {
    timeZone: 'America/New_York',
    spring: ['2027-03-12', '2027-03-13', '2027-03-14', '2027-03-15', '2027-03-16'],
    autumn: ['2027-11-05', '2027-11-06', '2027-11-07', '2027-11-08', '2027-11-09'],
  },
];

describe.each(TIME_ZONES)('getDatesInRange in $timeZone', ({ timeZone, spring, autumn }) => {
  beforeEach(() => {
    vi.stubEnv('TZ', timeZone);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([
    ['spring', spring],
    ['autumn', autumn],
  ])('lists each date once across the %s clock change', (_season, expected) => {
    const start = expected[0];
    const end = expected[expected.length - 1];

    // Guard: the UTC offset must really change within the range, otherwise the
    // time zone did not take effect and this test would pass without testing it.
    expect(new Date(start).getTimezoneOffset()).not.toBe(new Date(end).getTimezoneOffset());

    expect(getDatesInRange(start, end)).toEqual(expected);
  });

  it('lists every date of a range without a clock change', () => {
    expect(getDatesInRange('2027-02-12', '2027-02-14')).toEqual([
      '2027-02-12',
      '2027-02-13',
      '2027-02-14',
    ]);
  });

  it('treats an empty end date as a single day', () => {
    expect(getDatesInRange('2027-03-28', '')).toEqual(['2027-03-28']);
  });

  it('returns an empty list for a reversed range', () => {
    expect(getDatesInRange('2027-03-30', '2027-03-27')).toEqual([]);
  });

  it('returns an empty list when either date is invalid', () => {
    expect(getDatesInRange('not-a-date', '2027-03-27')).toEqual([]);
    expect(getDatesInRange('2027-03-27', 'not-a-date')).toEqual([]);
  });
});
