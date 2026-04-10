#!/usr/bin/env python3
"""
Migrate data from local SQLite to Fly.io Postgres.
Requires: pip install psycopg2-binary
Requires: flyctl proxy 15432:5432 -a open-camp-db (running in background)
"""

import sqlite3
import psycopg2
import psycopg2.extras
import json
import sys
from tqdm import tqdm

SQLITE_PATH = "park4night.db"
PG_DSN = "host=localhost port=15432 user=postgres password=j1LwdWRJAfa6C5K dbname=opencamp"

BASE32 = '0123456789bcdefghjkmnpqrstuvwxyz'

def encode_geohash(lat, lon, precision=6):
    lat_range = [-90.0, 90.0]
    lon_range = [-180.0, 180.0]
    geohash = []
    bit = 0
    ch = 0
    even = True
    while len(geohash) < precision:
        if even:
            mid = (lon_range[0] + lon_range[1]) / 2
            if lon >= mid:
                ch |= (1 << (4 - bit))
                lon_range[0] = mid
            else:
                lon_range[1] = mid
        else:
            mid = (lat_range[0] + lat_range[1]) / 2
            if lat >= mid:
                ch |= (1 << (4 - bit))
                lat_range[0] = mid
            else:
                lat_range[1] = mid
        even = not even
        bit += 1
        if bit == 5:
            geohash.append(BASE32[ch])
            bit = 0
            ch = 0
    return ''.join(geohash)


def migrate_places(sqlite_db, pg_conn):
    cur = pg_conn.cursor()
    total = sqlite_db.execute("SELECT COUNT(*) FROM places").fetchone()[0]
    print(f"Migrating {total:,} places...")

    batch_size = 1000
    offset = 0
    inserted = 0

    pbar = tqdm(total=total, desc="Places", unit="row")

    while True:
        rows = sqlite_db.execute("""
            SELECT id, name, code, description_en, description, address, country,
                   latitude, longitude, note_moyenne, nb_commentaires,
                   hauteur_limite, prix_nuit_basse, prix_nuit_haute, nb_places,
                   date_creation, raw_json
            FROM places
            WHERE latitude != 0 AND longitude != 0
            LIMIT ? OFFSET ?
        """, (batch_size, offset)).fetchall()

        if not rows:
            break

        values = []
        for r in rows:
            pid, name, code, desc_en, desc, addr, country, lat, lon, rating, \
                reviews, height, price_low, price_high, capacity, created, raw = r

            geohash = encode_geohash(lat, lon) if lat and lon else ''
            description = desc_en or desc or ''

            values.append((
                pid, name or '', code or '', description, addr or '', country or '',
                lat, lon, geohash,
                rating or 0, reviews or 0,
                height if height else None,
                price_low if price_low else None,
                price_high if price_high else None,
                capacity if capacity else None,
                created or None,
                json.dumps(json.loads(raw), ensure_ascii=False) if raw else None,
            ))

        psycopg2.extras.execute_values(cur, """
            INSERT INTO places (id, name, category, description, address, country,
                latitude, longitude, geohash, rating, reviews,
                height_limit, price_low, price_high, capacity, created_at, raw_json)
            VALUES %s
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                category = EXCLUDED.category,
                description = EXCLUDED.description,
                address = EXCLUDED.address,
                country = EXCLUDED.country,
                latitude = EXCLUDED.latitude,
                longitude = EXCLUDED.longitude,
                geohash = EXCLUDED.geohash,
                rating = EXCLUDED.rating,
                reviews = EXCLUDED.reviews,
                height_limit = EXCLUDED.height_limit,
                price_low = EXCLUDED.price_low,
                price_high = EXCLUDED.price_high,
                capacity = EXCLUDED.capacity,
                created_at = EXCLUDED.created_at,
                raw_json = EXCLUDED.raw_json
        """, values)

        pg_conn.commit()
        inserted += len(rows)
        offset += batch_size
        pbar.update(len(rows))

    pbar.close()
    print(f"Inserted {inserted:,} places")


def migrate_comments(sqlite_db, pg_conn):
    cur = pg_conn.cursor()
    total = sqlite_db.execute("SELECT COUNT(*) FROM comments").fetchone()[0]

    if total == 0:
        print("No comments to migrate yet")
        return

    print(f"Migrating {total:,} comments...")

    batch_size = 2000
    offset = 0
    inserted = 0

    pbar = tqdm(total=total, desc="Comments", unit="row")

    while True:
        rows = sqlite_db.execute("""
            SELECT id, lieu_id, user_name, note, description, date_creation, raw_json
            FROM comments
            LIMIT ? OFFSET ?
        """, (batch_size, offset)).fetchall()

        if not rows:
            break

        values = []
        for r in rows:
            cid, place_id, user_name, rating, body, created, raw = r
            values.append((
                cid, place_id, user_name or '', rating or 0, body or '',
                created or None,
                json.dumps(json.loads(raw), ensure_ascii=False) if raw else None,
            ))

        try:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO comments (id, place_id, user_name, rating, body, created_at, raw_json)
                VALUES %s
                ON CONFLICT (id) DO NOTHING
            """, values)
            pg_conn.commit()
        except psycopg2.errors.ForeignKeyViolation:
            pg_conn.rollback()
            # Insert one by one, skip orphans
            for v in values:
                try:
                    cur.execute("""
                        INSERT INTO comments (id, place_id, user_name, rating, body, created_at, raw_json)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (id) DO NOTHING
                    """, v)
                    pg_conn.commit()
                except psycopg2.errors.ForeignKeyViolation:
                    pg_conn.rollback()

        inserted += len(rows)
        offset += batch_size
        pbar.update(len(rows))

    pbar.close()
    print(f"Inserted {inserted:,} comments")


def main():
    sqlite_db = sqlite3.connect(SQLITE_PATH, timeout=30)
    sqlite_db.execute("PRAGMA journal_mode=WAL")

    pg_conn = psycopg2.connect(PG_DSN)

    what = sys.argv[1] if len(sys.argv) > 1 else "all"

    if what in ("all", "places"):
        migrate_places(sqlite_db, pg_conn)

    if what in ("all", "comments"):
        migrate_comments(sqlite_db, pg_conn)

    # Print stats
    cur = pg_conn.cursor()
    cur.execute("SELECT COUNT(*) FROM places")
    print(f"\nPostgres places: {cur.fetchone()[0]:,}")
    cur.execute("SELECT COUNT(*) FROM comments")
    print(f"Postgres comments: {cur.fetchone()[0]:,}")

    sqlite_db.close()
    pg_conn.close()


if __name__ == "__main__":
    main()
