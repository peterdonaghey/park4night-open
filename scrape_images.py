#!/usr/bin/env python3
"""
Parallel image downloader — extracts photo URLs from raw_json and downloads thumbnails.
Runs alongside the main places scraper.
"""

import asyncio
import aiohttp
import aiosqlite
import json
import os
from tqdm import tqdm

DB_PATH = "park4night.db"
IMAGES_DIR = "images"
MAX_CONCURRENT = 15  # CDN can handle more parallel downloads
RATE_LIMIT_DELAY = 0.05


async def download_image(session, url, filepath, semaphore):
    async with semaphore:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    with open(filepath, 'wb') as f:
                        f.write(data)
                    return True
                return False
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False


async def main():
    os.makedirs(IMAGES_DIR, exist_ok=True)

    db = await aiosqlite.connect(DB_PATH, timeout=30)
    await db.execute("PRAGMA journal_mode=WAL")

    # Get all places with photos in their raw_json
    async with db.execute("""
        SELECT id, raw_json FROM places
        WHERE raw_json LIKE '%link_thumb%'
    """) as cursor:
        rows = await cursor.fetchall()

    await db.close()

    # Extract photo URLs
    downloads = []  # (url, filepath, place_id)
    for pid, raw in rows:
        try:
            data = json.loads(raw)
            photos = data.get("photos", [])
            for photo in photos[:3]:  # Max 3 photos per place to save space
                thumb_url = photo.get("link_thumb", "")
                photo_id = photo.get("id", "")
                if thumb_url and photo_id:
                    # Organize by place ID buckets (1000 per dir)
                    bucket = (pid // 1000) * 1000
                    bucket_dir = os.path.join(IMAGES_DIR, f"{bucket}")
                    filepath = os.path.join(bucket_dir, f"{pid}_{photo_id}.jpg")
                    if not os.path.exists(filepath):
                        downloads.append((thumb_url, filepath, bucket_dir))
        except (json.JSONDecodeError, KeyError):
            continue

    if not downloads:
        print("All images already downloaded!")
        return

    print(f"Downloading {len(downloads):,} images from {len(rows):,} places...")

    # Ensure bucket dirs exist
    dirs = set(d for _, _, d in downloads)
    for d in dirs:
        os.makedirs(d, exist_ok=True)

    semaphore = asyncio.Semaphore(MAX_CONCURRENT)
    pbar = tqdm(total=len(downloads), desc="Images", unit="img")
    success = 0
    errors = 0

    async with aiohttp.ClientSession() as session:
        batch_size = MAX_CONCURRENT * 2
        for i in range(0, len(downloads), batch_size):
            batch = downloads[i:i + batch_size]
            tasks = [download_image(session, url, fp, semaphore) for url, fp, _ in batch]
            results = await asyncio.gather(*tasks)

            for ok in results:
                if ok:
                    success += 1
                else:
                    errors += 1
                pbar.update(1)

            pbar.set_postfix(ok=f"{success:,}", err=errors)
            await asyncio.sleep(RATE_LIMIT_DELAY)

    pbar.close()
    print(f"\nDone: {success:,} images downloaded, {errors} errors")
    # Show disk usage
    total_size = sum(
        os.path.getsize(os.path.join(dp, f))
        for dp, _, fns in os.walk(IMAGES_DIR)
        for f in fns
    )
    print(f"Total size: {total_size / 1024 / 1024:.1f} MB")


if __name__ == "__main__":
    asyncio.run(main())
