export interface FlightSegment {
  origin: string;
  destination: string;
  start_time: string;
  end_time: string;
}

export interface Flight {
  /** Represents a single flight route that can consist of multiple segments */
  airline: string;
  airline_logo_url?: string | null;
  price: number;
  segments: FlightSegment[];
  return_segments?: FlightSegment[] | null;
  duration_minutes: number;
  /** Exchanged for a booking link by the backend when the user selects the flight */
  booking_token?: string | null;
}

export interface FlightSearchResult {
  /** 
   * Contains all flight results for a specific (date, origin, destination) combination 
   */
  date: string;
  return_date?: string | null;
  origin: string;
  destination: string;
  flights: Flight[];
}
