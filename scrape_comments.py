#!/usr/bin/env python3
"""
Parallel comments scraper — runs alongside the main places scraper.
Fetches comments for all places that have reviews but no comments stored yet.
"""

import asyncio
import aiohttp
import aiosqlite
import json
import sys
from tqdm import tqdm

DB_PATH = "park4night.db"
COMMENTS_ENDPOINT = "https://guest.park4night.com/services/V4.1/commGet.php"
MAX_CONCURRENT = 8
RATE_LIMIT_DELAY = 0.15


async def fetch_comments(session, lieu_id, semaphore):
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


async def upsert_comment(db, comment, lieu_id):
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


async def main():
    db = await aiosqlite.connect(DB_PATH, timeout=30)
    await db.execute("PRAGMA journal_mode=WAL")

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
        await db.close()
        return

    total_expected = sum(c for _, c in places_to_scrape)
    print(f"Scraping comments for {len(places_to_scrape):,} places (~{total_expected:,} expected comments)")

    semaphore = asyncio.Semaphore(MAX_CONCURRENT)
    pbar = tqdm(total=len(places_to_scrape), desc="Comments", unit="place")
    total_comments = 0
    errors = 0
    batch_size = MAX_CONCURRENT

    async with aiohttp.ClientSession() as session:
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
            pbar.set_postfix(comments=f"{total_comments:,}", errors=errors)
            await asyncio.sleep(RATE_LIMIT_DELAY)

    pbar.close()

    # Print stats
    async with db.execute("SELECT COUNT(*) FROM comments") as c:
        total = (await c.fetchone())[0]
    async with db.execute("SELECT COUNT(DISTINCT lieu_id) FROM comments") as c:
        places_with = (await c.fetchone())[0]
    print(f"\nDone: {total:,} comments across {places_with:,} places ({errors} errors)")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
