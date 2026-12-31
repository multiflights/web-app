import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SEARCH_INCOMPLETE_HEADER, searchFlights } from '../searchStatus';

const query = { origins: ['JFK'], destinations: ['LAX'], departure_dates: ['2027-06-12'] };
const route = { date: '2027-06-12', origin: 'JFK', destination: 'LAX', flights: [] };
const incomplete = { headers: { [SEARCH_INCOMPLETE_HEADER]: 'true' } };

const stubResponse = (response: Response) =>
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response));

describe('searchFlights', () => {
  beforeEach(() => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it.each([
    ['one route', [route], {}, 'success', '1 route option found'],
    ['several routes', [route, route], {}, 'success', '2 route options found'],
    ['a genuine empty result', [], {}, 'neutral', 'No flights found for this search.'],
    [
      'an incomplete result with flights',
      [route, route],
      incomplete,
      'warning',
      '2 route options found. Some routes could not be checked, so cheaper flights may be missing.',
    ],
    [
      'an incomplete result without flights',
      [],
      incomplete,
      'warning',
      'No flights found, but some routes could not be checked. Trying again may help.',
    ],
  ])('describes %s', async (_name, results, init, variant, message) => {
    stubResponse(new Response(JSON.stringify(results), init));

    expect(await searchFlights(query)).toEqual({ results, status: { variant, message } });
  });

  it.each([
    [422, 'This search could not be processed. Please check your airports and dates.'],
    [500, 'Search failed. Please try again in a few minutes.'],
    [502, 'Search failed. Please try again in a few minutes.'],
    [503, 'Flight search is currently unavailable. Please try again later.'],
  ])('describes HTTP %i', async (httpStatus, message) => {
    stubResponse(new Response('{"detail":"internal"}', { status: httpStatus }));

    expect(await searchFlights(query)).toEqual({
      results: [],
      status: { variant: 'error', message },
    });
  });

  it.each(['<html>', '{"results":[]}'])('treats the unreadable body %s as a failure', async body => {
    stubResponse(new Response(body));

    expect(await searchFlights(query)).toEqual({
      results: [],
      status: { variant: 'error', message: 'Search failed. Please try again in a few minutes.' },
    });
  });

  it('describes a missing response', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));

    expect(await searchFlights(query)).toEqual({
      results: [],
      status: {
        variant: 'error',
        message: 'The flight search did not respond. Please check your connection and try again.',
      },
    });
  });
});
