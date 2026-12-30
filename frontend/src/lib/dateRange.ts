/**
 * Lists every calendar date from start to end (inclusive) as `YYYY-MM-DD`.
 * An empty end date means a single day; invalid or reversed ranges yield [].
 */
export function getDatesInRange(startDateStr: string, endDateStr: string): string[] {
  const datesArr: string[] = [];
  const curr = new Date(startDateStr);
  // An empty end date means a single-day search: fall back to the start date.
  const end = new Date(endDateStr || startDateStr);

  if (isNaN(curr.getTime()) || isNaN(end.getTime()) || curr > end) return [];

  while (curr <= end) {
    datesArr.push(curr.toISOString().split('T')[0]);
    // Date-only strings parse as UTC and toISOString() formats in UTC, so step in
    // UTC too: local days are 23 or 25 hours long when the clocks change.
    curr.setUTCDate(curr.getUTCDate() + 1);
  }
  return datesArr;
}
