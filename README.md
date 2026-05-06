# Remote Backend Django Engineer Assessment

This project exposes a Django API that:
- accepts `start` and `finish` locations in the USA,
- computes a road route,
- selects cost-effective fuel stops for a vehicle with 500-mile max range,
- and returns estimated total fuel spend at 10 MPG.

## Tech Stack

- Django 5.2 (latest stable)
- Django REST Framework
- OSRM public routing API (free) for route geometry and distance
- US Census geocoder (free), with ArcGIS fallback and OpenStreetMap Nominatim as final fallback

## API Endpoint

- `POST /api/route-fuel-plan/`
- Content-Type: `application/json`

Request body:

```json
{
  "start": "Dallas, TX",
  "finish": "Atlanta, GA"
}
```

Response includes:
- route polyline (for map rendering),
- total distance/duration,
- recommended fuel stops,
- estimated total fuel cost.

## Project Setup

1. Create virtual environment (optional but recommended)
2. Install dependencies:
   - `pip install django djangorestframework requests`
3. Place the provided file at project root:
   - `fuel-prices-for-be-assessment.csv`
4. Apply migrations:
   - `python manage.py migrate`
5. Run server:
   - `python manage.py runserver`

## Postman Test

1. Create `POST http://127.0.0.1:8000/api/route-fuel-plan/`
2. Set Body -> raw -> JSON
3. Paste:

```json
{
  "start": "Dallas, TX",
  "finish": "Atlanta, GA"
}
```

4. Send request and verify:
   - `route_polyline` exists
   - `fuel_stops` array exists
   - `estimated_total_fuel_cost` exists

## How Stop Selection Works

- Vehicle range is treated as 500 miles.
- Number of required stops = `ceil(total_distance / 500) - 1`.
- For each stop interval, we find a low-price station candidate from the CSV.
- Geocoding is cached in `station_geocode_cache.json` so later requests are faster.
- Route and final plan are cached in memory to avoid repeated API calls.

## Notes for Submission

- Mention the free routing API used: OSRM (`https://router.project-osrm.org`).
- Mention fuel price source: `fuel-prices-for-be-assessment.csv`.
- Keep loom under 5 minutes:
  1. show project structure,
  2. explain route + fuel stop logic in `routing/services.py`,
  3. run one Postman request and show JSON response.
