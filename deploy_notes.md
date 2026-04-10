# Deploy Notes

## Architecture

```
GitHub (park4night-open) --push--> GitHub Actions --deploy--> Fly.io (park4night-scraper)
                                                                  |
                                                          Fly Postgres (open-camp-db)
                                                                  |
                                                          Vercel (mainfire-map)
```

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

## Fly.io Scraper (park4night-scraper)
- **App**: park4night-scraper
- **Region**: lhr
- **Type**: Worker (no HTTP service)
- **Processes**: scraper, comments, images
- **Volume**: `scraper_data` mounted at `/data`
- **Deploy**: Automatic on push to main via GitHub Actions

## CI/CD Pipeline
Pushing to `main` triggers `.github/workflows/deploy.yml`:
1. Checks out the code
2. Installs flyctl
3. Runs `flyctl deploy --remote-only` to build and deploy

### Setup (one-time)
```bash
# 1. Create a Fly API token
fly tokens create deploy -x 999999h

# 2. Add it as a GitHub secret
gh secret set FLY_API_TOKEN --body "<token>"

# 3. Create the Fly app (if not exists)
fly apps create park4night-scraper

# 4. Create persistent volume for DB/images
fly volumes create scraper_data --region lhr --size 10 -a park4night-scraper
```

## Scripts
- `scraper.py` — main places scraper (resumable grid-based)
- `scrape_comments.py` — parallel comments scraper
- `scrape_images.py` — parallel image downloader
- `migrate_to_postgres.py` — SQLite -> Fly Postgres migration
- `db_adapter.py` — framework-agnostic DB adapter
- `dashboard_server.py` — live progress dashboard

## Running locally
```bash
# Start all 3 scrapers in parallel
nohup python3 scraper.py places > scrape.log 2>&1 &
nohup python3 scrape_comments.py > comments.log 2>&1 &
nohup python3 scrape_images.py > images.log 2>&1 &

# Live dashboard
python3 dashboard_server.py  # http://localhost:8484

# Check stats
python3 scraper.py stats

# Migrate to Postgres (proxy must be running)
flyctl proxy 15432:5432 -a open-camp-db &
python3 migrate_to_postgres.py all
```

## Updating the map
```bash
# Export GeoJSON and copy to deploy repo
python3 scraper.py export
cp data/sample.geojson ../mainfire-map/public/data/
cd ../mainfire-map && git add -A && git commit -m "Update data" && git push
# Auto-deploys to Vercel
```
