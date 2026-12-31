import type { SearchStatus } from '../components/StatusMessage';
import { config } from '../config';
import type { FlightSearchQuery } from '../types/flight-search-query';
import type { FlightSearchResult } from '../types/flight-search-result';

/** Set by the backend when some routes of an otherwise answered search failed. */
export const SEARCH_INCOMPLETE_HEADER = 'X-Search-Incomplete';

const HTTP_UNPROCESSABLE_CONTENT = 422;
const HTTP_SERVICE_UNAVAILABLE = 503;

export interface SearchOutcome {
  results: FlightSearchResult[];
  status: SearchStatus;
}

export function getAnsweredStatus(resultCount: number, incomplete: boolean): SearchStatus {
  if (resultCount === 0) {
    return incomplete
      ? {
          variant: 'warning',
          message: 'No flights found, but some routes could not be checked. Trying again may help.',
        }
      : { variant: 'neutral', message: 'No flights found for this search.' };
  }

  const found = `${resultCount} route option${resultCount === 1 ? '' : 's'} found`;
  return incomplete
    ? {
        variant: 'warning',
        message: `${found}. Some routes could not be checked, so cheaper flights may be missing.`,
      }
    : { variant: 'success', message: found };
}

export function getFailedStatus(httpStatus: number): SearchStatus {
  switch (httpStatus) {
    case HTTP_UNPROCESSABLE_CONTENT:
      return {
        variant: 'error',
        message: 'This search could not be processed. Please check your airports and dates.',
      };
    case HTTP_SERVICE_UNAVAILABLE:
      return {
        variant: 'error',
        message: 'Flight search is currently unavailable. Please try again later.',
      };
    default:
      return { variant: 'error', message: 'Search failed. Please try again in a few minutes.' };
  }
}

const NO_RESPONSE_STATUS: SearchStatus = {
  variant: 'error',
  message: 'The flight search did not respond. Please check your connection and try again.',
};

/** Runs a search. Never rejects: every failure becomes a status without results. */
export async function searchFlights(query: FlightSearchQuery): Promise<SearchOutcome> {
  let response: Response;
  try {
    response = await fetch(`${config.apiUrl}/search`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(query),
    });
  } catch (error) {
    console.error('Search did not get a response', error);
    return { results: [], status: NO_RESPONSE_STATUS };
  }

  if (!response.ok) {
    console.error(`Search failed with HTTP ${response.status}`);
    return { results: [], status: getFailedStatus(response.status) };
  }

  try {
    const results: unknown = await response.json();
    if (!Array.isArray(results)) throw new TypeError('Expected a list of search results');
    const incomplete = response.headers.get(SEARCH_INCOMPLETE_HEADER) === 'true';
    return { results, status: getAnsweredStatus(results.length, incomplete) };
  } catch (error) {
    console.error('Search returned an unreadable response', error);
    return { results: [], status: getFailedStatus(response.status) };
  }
}
