import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import App from '../../App';
import type { FlightSearchResult } from '../../types/flight-search-result';

const flightResults: FlightSearchResult[] = [
  {
    date: '2026-06-01',
    origin: 'JFK',
    destination: 'LAX',
    flights: [
      {
        airline: 'AA',
        airline_logo_url: null,
        booking_token: 'booking-token',
        price: 245.33,
        duration_minutes: 375,
        segments: [
          {
            origin: 'JFK',
            destination: 'LAX',
            start_time: '2026-06-01T08:00:00',
            end_time: '2026-06-01T11:15:00',
          },
        ],
      },
    ],
  },
];

const setUrl = (search: string) => {
  window.history.pushState({}, '', search || '/');
};

const seedDraft = (draft: {
  origins: string[];
  destinations: string[];
  dates: { start: string; end: string };
  returnDates?: { start: string; end: string };
}) => {
  window.localStorage.setItem(
    'flight-search:draft',
    JSON.stringify({ ...draft, returnDates: draft.returnDates ?? { start: '', end: '' } })
  );
};

const searchCalls = () =>
  (global.fetch as unknown as ReturnType<typeof vi.fn>).mock.calls.filter(([input]) =>
    String(input).includes('/search')
  );

const airports = [
  { iata: 'JFK', name: 'John F Kennedy' },
  { iata: 'LAX', name: 'Los Angeles' },
  { iata: 'ORD', name: "Chicago O'Hare" },
  { iata: 'SFO', name: 'San Francisco' },
];

const respondWithFlights = () => Promise.resolve(new Response(JSON.stringify(flightResults)));

let searchResponse: () => Promise<Response>;

describe('App URL-synced search state', () => {
  beforeEach(() => {
    // Only Date is faked, so waitFor and friends keep using real timers.
    vi.useFakeTimers({ toFake: ['Date'], now: new Date('2026-05-15T12:00:00') });
    searchResponse = respondWithFlights;
    setUrl('/');
    window.localStorage.clear();
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL) => {
        const url = typeof input === 'string' ? input : input.toString();
        if (url.includes('/airports.json')) {
          return Promise.resolve({ ok: true, json: () => Promise.resolve(airports) } as Response);
        }
        if (url.includes('/search')) {
          return searchResponse();
        }
        return Promise.reject(new Error(`unexpected fetch: ${url}`));
      })
    );
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    setUrl('/');
    window.localStorage.clear();
  });

  it('starts empty and does not auto-search when the URL has no query params', async () => {
    render(<App />);

    expect(screen.getByText('Enter a route to search.')).toBeInTheDocument();

    await waitFor(() => {
      expect(searchCalls()).toHaveLength(0);
    });
  });

  it('restores draft inputs (but never searches) when the URL has no params', async () => {
    // The user typed a full route but never pressed Search, so nothing was
    // committed to the URL. A refresh must keep those inputs without fetching.
    seedDraft({ origins: ['JFK'], destinations: ['LAX'], dates: { start: '2026-06-01', end: '2026-06-01' } });

    render(<App />);

    expect(await screen.findByText('JFK')).toBeInTheDocument();
    expect(screen.getByText('LAX')).toBeInTheDocument();
    expect(screen.getByText('Enter a route to search.')).toBeInTheDocument();

    await waitFor(() => {
      expect(searchCalls()).toHaveLength(0);
    });
  });

  it('hydrates inputs and auto-refetches when the URL carries a complete search', async () => {
    setUrl('/?origins=JFK&destinations=LAX&start=2026-06-01&end=2026-06-01');

    render(<App />);

    await waitFor(() => {
      expect(searchCalls()).not.toHaveLength(0);
    });

    await screen.findByText('1 route option found');
  });

  it('does not search when every departure date in the URL is in the past', async () => {
    setUrl('/?origins=JFK&destinations=LAX&start=2026-05-10&end=2026-05-14');

    render(<App />);

    expect(await screen.findByRole('alert')).toHaveTextContent('departure dates are in the past');
    expect(searchCalls()).toHaveLength(0);
    expect(window.location.search).toContain('start=2026-05-10&end=2026-05-14');
  });

  it('searches only today and later when the URL range starts in the past', async () => {
    setUrl('/?origins=JFK&destinations=LAX&start=2026-05-13&end=2026-05-16');

    render(<App />);

    await screen.findByText('1 route option found');
    const body = JSON.parse(String(searchCalls()[0][1]?.body));
    expect(body.departure_dates).toEqual(['2026-05-15', '2026-05-16']);
    expect(window.location.search).toContain('start=2026-05-15&end=2026-05-16');
    expect(screen.getByText(/May 15/)).toBeInTheDocument();
  });

  it('keeps a round trip valid when correcting a range that starts in the past', async () => {
    setUrl(
      '/?origins=JFK&destinations=LAX&start=2026-05-13&end=2026-05-16'
      + '&returnStart=2026-05-14&returnEnd=2026-05-17'
    );

    render(<App />);

    await screen.findByText('1 route option found');
    expect(window.location.search).toContain(
      'start=2026-05-15&end=2026-05-16&returnStart=2026-05-15&returnEnd=2026-05-17'
    );
  });

  it('hydrates and auto-refetches a single-day search (start only, no end)', async () => {
    setUrl('/?origins=JFK&destinations=LAX&start=2026-06-01');

    render(<App />);

    await waitFor(() => {
      expect(searchCalls()).not.toHaveLength(0);
    });

    await screen.findByText('1 route option found');
  });

  it('includes the optional return range in a round-trip search', async () => {
    setUrl(
      '/?origins=JFK&destinations=LAX&start=2026-06-01&end=2026-06-02'
      + '&returnStart=2026-06-10&returnEnd=2026-06-11'
    );

    render(<App />);

    await waitFor(() => {
      expect(searchCalls()).not.toHaveLength(0);
    });

    const body = JSON.parse(
      (searchCalls().at(-1)![1] as RequestInit).body as string
    );
    expect(body.departure_dates).toEqual(['2026-06-01', '2026-06-02']);
    expect(body.return_dates).toEqual(['2026-06-10', '2026-06-11']);
  });

  it('does not auto-search when the URL params are incomplete', async () => {
    // Only origins present (e.g. a hand-edited URL): the pre-search view stays.
    setUrl('/?origins=JFK');

    render(<App />);

    expect(screen.getByText('Enter a route to search.')).toBeInTheDocument();

    await waitFor(() => {
      expect(searchCalls()).toHaveLength(0);
    });
  });

  it('writes the URL params only once a search is actually triggered', async () => {
    // Complete draft, but no committed search yet: URL stays clean on load.
    seedDraft({ origins: ['JFK'], destinations: ['LAX'], dates: { start: '2026-06-01', end: '2026-06-01' } });

    render(<App />);

    await screen.findByText('JFK');
    expect(window.location.search).toBe('');

    fireEvent.click(screen.getByRole('button', { name: /^search$/i }));

    await waitFor(() => {
      expect(window.location.search).toContain('origins=JFK');
      expect(window.location.search).toContain('destinations=LAX');
      expect(window.location.search).toContain('start=2026-06-01');
    });
    await screen.findByText('1 route option found');
  });

  it('does not touch the URL when swap is clicked before searching', async () => {
    seedDraft({ origins: ['JFK'], destinations: ['LAX'], dates: { start: '2026-06-01', end: '2026-06-01' } });

    render(<App />);

    fireEvent.click(await screen.findByRole('button', { name: /swap departures and arrivals/i }));

    // Swap is an input edit, not a search, so the URL must remain empty...
    expect(window.location.search).toBe('');
    expect(searchCalls()).toHaveLength(0);

    // ...but a subsequent search commits the swapped route to the URL.
    fireEvent.click(screen.getByRole('button', { name: /^search$/i }));

    await waitFor(() => {
      expect(window.location.search).toContain('origins=LAX');
      expect(window.location.search).toContain('destinations=JFK');
    });
  });

  it('drops an unknown airport code from the URL but keeps the valid ones', async () => {
    setUrl('/?origins=JFK,ZZZ&destinations=LAX&start=2026-06-01&end=2026-06-01');

    render(<App />);

    // The surviving route (JFK only) is still complete, so it is searched...
    await screen.findByText('1 route option found');

    const lastSearch = searchCalls().at(-1)!;
    const body = JSON.parse((lastSearch[1] as RequestInit).body as string);
    expect(body.origins).toEqual(['JFK']);

    // ...and the invalid code has been scrubbed from the URL.
    expect(window.location.search).toContain('origins=JFK');
    expect(window.location.search).not.toContain('ZZZ');
  });

  it('clears the search when the only origin is an invalid airport code', async () => {
    setUrl('/?origins=ZZZ&destinations=LAX&start=2026-06-01&end=2026-06-01');

    render(<App />);

    // Origins becomes empty, so the search is no longer runnable: no fetch, no
    // results, and the invalid origin is dropped from the URL entirely.
    await waitFor(() => {
      expect(window.location.search).not.toContain('origins');
    });
    expect(screen.getByText('Enter a route to search.')).toBeInTheDocument();
    expect(searchCalls()).toHaveLength(0);
  });

  it('drops an unparseable date and does not search or crash', async () => {
    setUrl('/?origins=JFK&destinations=LAX&start=not-a-date');

    render(<App />);

    // The corrupt date is dropped, leaving an incomplete search: the page renders
    // normally (no crash), shows the empty date picker, and never fetches.
    expect(await screen.findByText('Departure date range')).toBeInTheDocument();
    expect(screen.getByText('Enter a route to search.')).toBeInTheDocument();
    await waitFor(() => {
      expect(searchCalls()).toHaveLength(0);
    });
    expect(window.location.search).not.toContain('start');
  });

  it('warns about an incomplete search but still shows its flights', async () => {
    searchResponse = () =>
      Promise.resolve(
        new Response(JSON.stringify(flightResults), { headers: { 'X-Search-Incomplete': 'true' } })
      );
    setUrl('/?origins=JFK&destinations=LAX&start=2026-06-01');

    render(<App />);

    expect(await screen.findByText(/^1 route option found\. Some routes/)).toBeInTheDocument();
    expect(screen.queryByText('No results yet.')).not.toBeInTheDocument();
  });

  it.each([
    [
      'the backend reports a failure',
      () => Promise.resolve(new Response('{}', { status: 503 })),
      'Flight search is currently unavailable. Please try again later.',
    ],
    [
      'the backend does not respond',
      () => Promise.reject(new TypeError('Failed to fetch')),
      'The flight search did not respond. Please check your connection and try again.',
    ],
  ])('clears the previous results when %s', async (_name, failingResponse, message) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    setUrl('/?origins=JFK&destinations=LAX&start=2026-06-01');
    render(<App />);
    await screen.findByText('1 route option found');
    expect(screen.queryByText('No results yet.')).not.toBeInTheDocument();

    searchResponse = failingResponse;
    fireEvent.click(screen.getByRole('button', { name: /^search$/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(screen.getByText('No results yet.')).toBeInTheDocument();
    // The user can retry right away.
    expect(screen.getByRole('button', { name: /^search$/i })).toBeEnabled();
    vi.mocked(console.error).mockRestore();
  });
});
