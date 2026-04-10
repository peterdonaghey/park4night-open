# Deploy Notes

## Live Map
- **URL**: https://opencampmap.vercel.app
- **Also**: https://mainfire-map.vercel.app
- **Repo**: https://github.com/peterdonaghey/mainfire-map (private)
- **Auto-deploys** on push to main via Vercel GitHub integration

## Fly.io Postgres
- **App**: open-camp-db
- **Region**: lhr (London)
- **Database**: opencamp
- **User**: postgres
- **Internal**: open-camp-db.internal:5432
- **Proxy**: `flyctl proxy 15432:5432 -a open-camp-db`
- **Connect**: `psycopg2.connect(host='localhost', port=15432, user='postgres', password='<see fly secrets>', dbname='opencamp')`

## Scripts
- `scraper.py` — main places scraper (resumable)
- `scrape_comments.py` — parallel comments scraper
- `scrape_images.py` — parallel image downloader
- `migrate_to_postgres.py` — SQLite -> Fly Postgres migration
- `db_adapter.py` — framework-agnostic DB adapter (DynamoDB version, Postgres coming)

## Running scrapes
```bash
# Start all 3 in parallel
nohup python3 scraper.py places > scrape.log 2>&1 &
nohup python3 scrape_comments.py > comments.log 2>&1 &
nohup python3 scrape_images.py > images.log 2>&1 &

# Check stats
python3 scraper.py stats

# Migrate to Postgres (proxy must be running)
flyctl proxy 15432:5432 -a open-camp-db &
python3 migrate_to_postgres.py all
```

## Updating the map
```bash
# Regenerate sample data and copy to deploy repo
python3 -c "..." # (regenerate sample.geojson)
cp data/sample.geojson ../mainfire-map/public/data/
cd ../mainfire-map && git add -A && git commit -m "Update data" && git push
# Auto-deploys to Vercel
```
