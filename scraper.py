#!/usr/bin/env python3
"""
Park4Night Open Scraper
Scrapes community-contributed locations from park4night's unauthenticated API
and exports to GeoJSON + SQLite for the open-source map project.
"""

import asyncio
import aiohttp
import aiosqlite
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from typing import Optional
from tqdm import tqdm

# --- Config ---
DB_PATH = "park4night.db"
GEOJSON_DIR = "data"
BASE_URL = "https://guest.park4night.com/services/V4.1"
PLACES_ENDPOINT = f"{BASE_URL}/lieuxGetFilter.php"
COMMENTS_ENDPOINT = f"{BASE_URL}/commGet.php"

MAX_CONCURRENT = 10  # concurrent API requests
RATE_LIMIT_DELAY = 0.2  # seconds between batches
MAX_RESULTS_PER_QUERY = 200  # API limit per coordinate query

# Grid step in degrees — ~30km at mid-latitudes.
# The API returns places within ~50km radius, so 0.3° gives overlap for dedup.
GRID_STEP = 0.3

# --- Regions to scrape ---
# Each region: (name, min_lat, max_lat, min_lon, max_lon)
REGIONS = [
    # Europe (main coverage)
    ("europe_west", 36.0, 71.0, -11.0, 30.0),
    # UK & Ireland
    ("uk_ireland", 49.5, 60.0, -11.0, 2.0),
    # Scandinavia & Baltics
    ("scandinavia", 54.0, 71.5, 5.0, 32.0),
    # Eastern Europe
    ("europe_east", 36.0, 55.0, 20.0, 45.0),
    # Turkey
    ("turkey", 36.0, 42.5, 26.0, 45.0),
    # Morocco / North Africa
    ("north_africa", 27.0, 38.0, -14.0, 12.0),
    # USA (lower 48)
    ("usa_lower48", 24.0, 50.0, -125.0, -66.0),
    # Canada south
    ("canada_south", 42.0, 55.0, -140.0, -52.0),
    # Australia
    ("australia", -44.0, -10.0, 112.0, 154.0),
    # New Zealand
    ("new_zealand", -47.5, -34.0, 166.0, 179.0),
    # South America (popular vanlife areas)
    ("south_america", -56.0, 13.0, -82.0, -34.0),
    # Japan / South Korea
    ("japan_korea", 30.0, 46.0, 125.0, 146.0),
]


def generate_grid(min_lat, max_lat, min_lon, max_lon, step):
    """Generate grid of coordinate points to query."""
    points = []
    lat = min_lat
    while lat <= max_lat:
        lon = min_lon
        while lon <= max_lon:
            points.append((round(lat, 4), round(lon, 4)))
            lon += step
        lat += step
    return points


def generate_all_grid_points():
    """Generate grid points for all regions, deduped."""
    seen = set()
    all_points = []
    for name, min_lat, max_lat, min_lon, max_lon in REGIONS:
        points = generate_grid(min_lat, max_lat, min_lon, max_lon, GRID_STEP)
        for p in points:
            # Round to avoid float dupes
            key = (round(p[0], 2), round(p[1], 2))
            if key not in seen:
                seen.add(key)
                all_points.append(p)
    return all_points


# --- Database ---

async def init_db(db):
    """Create tables if they don't exist."""
    await db.executescript("""
        CREATE TABLE IF NOT EXISTS places (
            id INTEGER PRIMARY KEY,
            latitude REAL,
            longitude REAL,
            code TEXT,
            description TEXT,
            description_en TEXT,
            name TEXT,
            address TEXT,
            country TEXT,
            note_moyenne REAL,
            nb_commentaires INTEGER,
            hauteur_limite REAL,
            publique INTEGER,
            prix_nuit_basse REAL,
            prix_nuit_haute REAL,
            nb_places INTEGER,
            date_creation TEXT,
            date_verification TEXT,
            user_id INTEGER,
            user_name TEXT,
            raw_json TEXT
        );

        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY,
            lieu_id INTEGER,
            user_id INTEGER,
            user_name TEXT,
            note REAL,
            description TEXT,
            date_creation TEXT,
            raw_json TEXT,
            FOREIGN KEY (lieu_id) REFERENCES places(id)
        );

        CREATE TABLE IF NOT EXISTS scrape_progress (
            lat REAL,
            lon REAL,
            scraped_at TEXT,
            result_count INTEGER,
            PRIMARY KEY (lat, lon)
        );

        CREATE INDEX IF NOT EXISTS idx_places_coords ON places(latitude, longitude);
        CREATE INDEX IF NOT EXISTS idx_comments_lieu ON comments(lieu_id);
    """)
    await db.commit()


async def is_grid_scraped(db, lat, lon):
    """Check if we already scraped this grid point."""
    async with db.execute(
        "SELECT 1 FROM scrape_progress WHERE lat=? AND lon=?",
        (round(lat, 4), round(lon, 4))
    ) as cursor:
        return await cursor.fetchone() is not None


async def mark_grid_scraped(db, lat, lon, count):
    """Mark a grid point as scraped."""
    await db.execute(
        "INSERT OR REPLACE INTO scrape_progress (lat, lon, scraped_at, result_count) VALUES (?, ?, datetime('now'), ?)",
        (round(lat, 4), round(lon, 4), count)
    )


async def upsert_place(db, place: dict):
    """Insert or update a place."""
    await db.execute("""
        INSERT OR REPLACE INTO places
        (id, latitude, longitude, code, description, description_en, name, address,
         country, note_moyenne, nb_commentaires, hauteur_limite, publique,
         prix_nuit_basse, prix_nuit_haute, nb_places, date_creation, date_verification,
         user_id, user_name, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        int(place.get("id", 0)),
        float(place.get("latitude", 0)),
        float(place.get("longitude", 0)),
        place.get("code", ""),
        place.get("description", ""),
        place.get("description_en", ""),
        place.get("titre", "") or place.get("name", ""),
        place.get("adresse", "") or f"{place.get('ville', '')}, {place.get('route', '')}".strip(', '),
        place.get("pays", place.get("country", "")),
        float(place.get("note_moyenne", 0) or 0),
        int(place.get("nb_commentaires", 0) or 0),
        float(place.get("hauteur_limite", 0) or 0),
        int(place.get("publique", 0) or 0),
        float(place.get("prix_nuit_basse", 0) or 0),
        float(place.get("prix_nuit_haute", 0) or 0),
        int(place.get("nb_places", 0) or 0),
        place.get("date_creation", ""),
        place.get("date_verification", ""),
        int(place.get("id_user", 0) or 0),
        place.get("user_name", ""),
        json.dumps(place, ensure_ascii=False),
    ))


async def upsert_comment(db, comment: dict, lieu_id: int):
    """Insert or update a comment."""
    await db.execute("""
        INSERT OR REPLACE INTO comments
        (id, lieu_id, user_id, user_name, note, description, date_creation, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        int(comment.get("id", 0)),
        lieu_id,
        int(comment.get("id_user", 0) or 0),
        comment.get("user_name", comment.get("pseudo", "")),
        float(comment.get("note", 0) or 0),
        comment.get("description", comment.get("commentaire", "")),
        comment.get("date_creation", ""),
        json.dumps(comment, ensure_ascii=False),
    ))


# --- API calls ---

async def fetch_places(session, lat, lon, semaphore):
    """Fetch places near a coordinate."""
    async with semaphore:
        try:
            params = {"latitude": lat, "longitude": lon}
            async with session.get(PLACES_ENDPOINT, params=params, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict) and data.get("status") == "OK":
                        return data.get("lieux", [])
                    elif isinstance(data, list):
                        return data
                elif resp.status == 429:
                    # Rate limited — back off
                    await asyncio.sleep(5)
                    return None
                else:
                    return []
        except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError) as e:
            return None


async def fetch_comments(session, lieu_id, semaphore):
    """Fetch comments for a place."""
    async with semaphore:
        try:
            params = {"lieu_id": lieu_id}
            async with session.get(COMMENTS_ENDPOINT, params=params, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        return data.get("commentaires", data.get("comments", []))
                    elif isinstance(data, list):
                        return data
                elif resp.status == 429:
                    await asyncio.sleep(5)
                    return None
                return []
        except (aiohttp.ClientError, asyncio.TimeoutError, json.JSONDecodeError):
            return None


# --- Main scraping logic ---

async def scrape_places(db, session, grid_points):
    """Scrape all places from grid points."""
    semaphore = asyncio.Semaphore(MAX_CONCURRENT)
    total = len(grid_points)

    # Filter out already-scraped points
    remaining = []
    for lat, lon in grid_points:
        if not await is_grid_scraped(db, lat, lon):
            remaining.append((lat, lon))

    print(f"\nGrid points: {total} total, {total - len(remaining)} already done, {len(remaining)} remaining")

    if not remaining:
        print("All grid points already scraped!")
        return

    pbar = tqdm(total=len(remaining), desc="Scraping grid", unit="cell")
    new_places = 0
    errors = 0
    batch_size = MAX_CONCURRENT

    for i in range(0, len(remaining), batch_size):
        batch = remaining[i:i + batch_size]
        tasks = [fetch_places(session, lat, lon, semaphore) for lat, lon in batch]
        results = await asyncio.gather(*tasks)

        for (lat, lon), places in zip(batch, results):
            if places is None:
                errors += 1
                pbar.update(1)
                continue

            for place in places:
                await upsert_place(db, place)
                new_places += 1

            await mark_grid_scraped(db, lat, lon, len(places))
            pbar.update(1)

        await db.commit()
        pbar.set_postfix(places=new_places, errors=errors)

        # Rate limiting
        await asyncio.sleep(RATE_LIMIT_DELAY)

    pbar.close()
    print(f"\nPlaces scraping complete: {new_places} place records saved, {errors} errors")


async def scrape_comments(db, session):
    """Scrape comments for all places that don't have comments yet."""
    # Get places with comments but not yet scraped
    async with db.execute("""
        SELECT p.id, p.nb_commentaires FROM places p
        WHERE p.nb_commentaires > 0
        AND p.id NOT IN (SELECT DISTINCT lieu_id FROM comments)
        ORDER BY p.nb_commentaires DESC
    """) as cursor:
        places_to_scrape = await cursor.fetchall()

    if not places_to_scrape:
        print("All comments already scraped!")
        return

    print(f"\nScraping comments for {len(places_to_scrape)} places...")

    semaphore = asyncio.Semaphore(MAX_CONCURRENT)
    pbar = tqdm(total=len(places_to_scrape), desc="Scraping comments", unit="place")
    total_comments = 0
    errors = 0
    batch_size = MAX_CONCURRENT

    for i in range(0, len(places_to_scrape), batch_size):
        batch = places_to_scrape[i:i + batch_size]
        tasks = [fetch_comments(session, pid, semaphore) for pid, _ in batch]
        results = await asyncio.gather(*tasks)

        for (pid, _), comments in zip(batch, results):
            if comments is None:
                errors += 1
                pbar.update(1)
                continue

            if isinstance(comments, list):
                for comment in comments:
                    await upsert_comment(db, comment, pid)
                    total_comments += 1

            pbar.update(1)

        await db.commit()
        pbar.set_postfix(comments=total_comments, errors=errors)
        await asyncio.sleep(RATE_LIMIT_DELAY)

    pbar.close()
    print(f"\nComments scraping complete: {total_comments} comments saved, {errors} errors")


# --- Export ---

CATEGORY_NAMES = {
    "PN": "Free overnight parking",
    "P": "Parking (day only)",
    "AR": "Motorhome service area",
    "CC": "Campsite",
    "AC": "Private camper parking",
    "EP": "Picnic area",
    "APN": "Paid overnight parking",
    "OFF": "Off-road / 4x4",
    "SN": "On the road",
    "FE": "Farm / Vineyard",
    "PJ": "Day parking (beautiful)",
    "DS": "Dump station",
    "C": "Campsite",
    "F": "Farm stay",
    "ASS": "Motorhome dealer / service",
    "ACC_P": "Paid camper area",
    "OR": "Rest area",
    "ACC_G": "Free camper area",
}


async def export_geojson(db):
    """Export all places to GeoJSON files, split by country."""
    os.makedirs(GEOJSON_DIR, exist_ok=True)

    # Get all places
    async with db.execute("SELECT COUNT(*) FROM places") as cursor:
        total = (await cursor.fetchone())[0]

    print(f"\nExporting {total} places to GeoJSON...")

    # Get distinct countries
    async with db.execute("SELECT DISTINCT country FROM places WHERE country != ''") as cursor:
        countries = [row[0] for row in await cursor.fetchall()]

    # Also create one big file
    all_features = []

    for country in tqdm(countries, desc="Exporting countries"):
        async with db.execute(
            "SELECT id, latitude, longitude, code, name, description, description_en, "
            "address, note_moyenne, nb_commentaires, hauteur_limite, publique, "
            "prix_nuit_basse, prix_nuit_haute, nb_places, date_creation, raw_json "
            "FROM places WHERE country = ?",
            (country,)
        ) as cursor:
            rows = await cursor.fetchall()

        features = []
        for row in rows:
            pid, lat, lon, code, name, desc, desc_en, addr, rating, n_comments, \
                height, public, price_low, price_high, capacity, created, raw = row

            # Try to extract extra fields from raw JSON
            extra = {}
            try:
                raw_data = json.loads(raw) if raw else {}
                extra = {k: v for k, v in raw_data.items()
                         if k not in ("id", "latitude", "longitude", "code", "description")}
            except json.JSONDecodeError:
                pass

            feature = {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [lon, lat]
                },
                "properties": {
                    "id": pid,
                    "name": name or "",
                    "category": code,
                    "category_name": CATEGORY_NAMES.get(code, code),
                    "description": desc_en or desc or "",
                    "address": addr or "",
                    "country": country,
                    "rating": rating,
                    "reviews": n_comments,
                    "height_limit_m": height if height else None,
                    "price_low": price_low if price_low else None,
                    "price_high": price_high if price_high else None,
                    "capacity": capacity if capacity else None,
                    "created": created or "",
                }
            }
            features.append(feature)
            all_features.append(feature)

        if features:
            geojson = {
                "type": "FeatureCollection",
                "features": features
            }
            safe_country = country.replace(" ", "_").replace("/", "_").lower()
            filepath = os.path.join(GEOJSON_DIR, f"{safe_country}.geojson")
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(geojson, f, ensure_ascii=False)

    # Write combined file
    combined = {
        "type": "FeatureCollection",
        "features": all_features
    }
    with open(os.path.join(GEOJSON_DIR, "all_places.geojson"), "w", encoding="utf-8") as f:
        json.dump(combined, f, ensure_ascii=False)

    print(f"Exported {len(all_features)} places across {len(countries)} countries")
    print(f"Files in {GEOJSON_DIR}/")


async def print_stats(db):
    """Print database statistics."""
    async with db.execute("SELECT COUNT(*) FROM places") as c:
        places = (await c.fetchone())[0]
    async with db.execute("SELECT COUNT(*) FROM comments") as c:
        comments = (await c.fetchone())[0]
    async with db.execute("SELECT COUNT(*) FROM scrape_progress") as c:
        grid_done = (await c.fetchone())[0]
    async with db.execute("SELECT COUNT(DISTINCT country) FROM places") as c:
        countries = (await c.fetchone())[0]

    print(f"\n--- Database Stats ---")
    print(f"Places:      {places:,}")
    print(f"Comments:    {comments:,}")
    print(f"Countries:   {countries}")
    print(f"Grid cells:  {grid_done:,} scraped")

    # Top countries
    print(f"\nTop 10 countries:")
    async with db.execute(
        "SELECT country, COUNT(*) as cnt FROM places GROUP BY country ORDER BY cnt DESC LIMIT 10"
    ) as cursor:
        async for row in cursor:
            print(f"  {row[0]:20s} {row[1]:>8,}")

    # Category breakdown
    print(f"\nBy category:")
    async with db.execute(
        "SELECT code, COUNT(*) as cnt FROM places GROUP BY code ORDER BY cnt DESC"
    ) as cursor:
        async for row in cursor:
            name = CATEGORY_NAMES.get(row[0], row[0])
            print(f"  {name:30s} {row[1]:>8,}")


# --- CLI ---

async def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"

    db = await aiosqlite.connect(DB_PATH)
    await init_db(db)

    if cmd == "stats":
        await print_stats(db)
        await db.close()
        return

    if cmd == "export":
        await export_geojson(db)
        await db.close()
        return

    if cmd == "test":
        # Quick test: scrape a small area around Paris
        print("Test mode: scraping small area around Paris...")
        grid = generate_grid(48.5, 49.0, 2.0, 2.8, GRID_STEP)
        print(f"Test grid: {len(grid)} points")
        async with aiohttp.ClientSession() as session:
            await scrape_places(db, session, grid)
        await print_stats(db)
        await db.close()
        return

    if cmd in ("all", "places"):
        grid = generate_all_grid_points()
        print(f"Total grid points to cover: {len(grid)}")
        async with aiohttp.ClientSession() as session:
            await scrape_places(db, session, grid)

    if cmd in ("all", "comments"):
        async with aiohttp.ClientSession() as session:
            await scrape_comments(db, session)

    if cmd in ("all",):
        await export_geojson(db)

    await print_stats(db)
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
