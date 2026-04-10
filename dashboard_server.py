#!/usr/bin/env python3
"""Live dashboard server for park4night scrapers."""
import json, os, re, sqlite3, subprocess
from http.server import HTTPServer, SimpleHTTPRequestHandler

DB_PATH = os.path.join(os.path.dirname(__file__), "park4night.db")
LOG_DIR = os.path.dirname(__file__)
LOGS = {
    "scraper": os.path.join(LOG_DIR, "scrape.log"),
    "images": os.path.join(LOG_DIR, "images.log"),
    "comments": os.path.join(LOG_DIR, "comments.log"),
}
TOTAL_GRID = 112946
TOTAL_IMAGES = 649733


def parse_tqdm_line(raw):
    """Extract progress info from a TQDM log line."""
    # Get the last \r-separated chunk
    parts = raw.split("\r")
    line = parts[-1].strip() if parts else raw.strip()
    if not line:
        return {"raw": "", "current": 0, "total": 0, "rate": "", "eta": ""}

    m = re.search(r"(\d+)/(\d+)\s+\[([^\]]+)\]", line)
    if not m:
        return {"raw": line, "current": 0, "total": 0, "rate": "", "eta": ""}

    current, total = int(m.group(1)), int(m.group(2))
    timing = m.group(3)  # e.g. "00:43<1:07:40, 23.72cell/s"

    rate_m = re.search(r"[\d.]+\w+/s", timing)
    eta_m = re.search(r"<([\d:]+)", timing)

    # Extract postfix stats
    postfix = {}
    for pm in re.finditer(r"(\w+)=([\d,.e+]+)", line):
        postfix[pm.group(1)] = pm.group(2)

    return {
        "raw": line,
        "current": current,
        "total": total,
        "rate": rate_m.group(0) if rate_m else "",
        "eta": eta_m.group(1) if eta_m else "",
        "postfix": postfix,
    }


def get_last_tqdm_line(path):
    """Read the last meaningful TQDM line from a log file."""
    try:
        result = subprocess.run(
            ["tail", "-c", "5000", path], capture_output=True, text=True, timeout=2
        )
        # TQDM uses \r to overwrite lines, split on that and get last non-empty
        chunks = result.stdout.replace("\r", "\n").split("\n")
        for line in reversed(chunks):
            line = line.strip()
            if line and ("%" in line or "/" in line):
                return line
        return chunks[-1].strip() if chunks else ""
    except Exception:
        return ""


def get_db_stats():
    """Get current counts from the database."""
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
        c = conn.cursor()
        places = c.execute("SELECT COUNT(*) FROM places").fetchone()[0]
        comments = c.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        grid_done = c.execute("SELECT COUNT(*) FROM scrape_progress").fetchone()[0]
        total_with_comments = c.execute(
            "SELECT COUNT(*) FROM places WHERE nb_commentaires > 0"
        ).fetchone()[0]
        comments_places_done = c.execute(
            "SELECT COUNT(DISTINCT lieu_id) FROM comments"
        ).fetchone()[0]
        conn.close()
        return {
            "places": places,
            "comments": comments,
            "grid_done": grid_done,
            "total_with_comments": total_with_comments,
            "comments_places_done": comments_places_done,
        }
    except Exception as e:
        return {"error": str(e)}


def count_images():
    """Count downloaded images."""
    img_dir = os.path.join(LOG_DIR, "images")
    try:
        result = subprocess.run(
            ["find", img_dir, "-name", "*.jpg"],
            capture_output=True, text=True, timeout=10,
        )
        return len(result.stdout.strip().split("\n")) if result.stdout.strip() else 0
    except Exception:
        return 0


class DashboardHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/status":
            self.send_json(self.get_status())
        elif self.path == "/":
            self.path = "/dashboard.html"
            return SimpleHTTPRequestHandler.do_GET(self)
        else:
            return SimpleHTTPRequestHandler.do_GET(self)

    def get_status(self):
        db = get_db_stats()
        scrapers = {}

        # Main scraper
        raw = get_last_tqdm_line(LOGS["scraper"])
        parsed = parse_tqdm_line(raw)
        grid_done = db.get("grid_done", 0)
        scrapers["scraper"] = {
            **parsed,
            "grid_done": grid_done,
            "grid_total": TOTAL_GRID,
            "pct": round(grid_done / TOTAL_GRID * 100, 1) if TOTAL_GRID else 0,
            "places_found": db.get("places", 0),
        }

        # Images
        raw = get_last_tqdm_line(LOGS["images"])
        parsed = parse_tqdm_line(raw)
        img_count = count_images()
        scrapers["images"] = {
            **parsed,
            "downloaded": img_count,
            "total": TOTAL_IMAGES,
            "pct": round(img_count / TOTAL_IMAGES * 100, 1) if TOTAL_IMAGES else 0,
        }

        # Comments
        raw = get_last_tqdm_line(LOGS["comments"])
        parsed = parse_tqdm_line(raw)
        total_with = db.get("total_with_comments", 1)
        done = db.get("comments_places_done", 0)
        scrapers["comments"] = {
            **parsed,
            "comments_total": db.get("comments", 0),
            "places_done": done,
            "places_total": total_with,
            "pct": round(done / total_with * 100, 1) if total_with else 0,
        }

        return {"scrapers": scrapers, "db": db}

    def send_json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # suppress logs


if __name__ == "__main__":
    os.chdir(os.path.dirname(__file__))
    port = 8484
    server = HTTPServer(("0.0.0.0", port), DashboardHandler)
    print(f"\n  >>> DASHBOARD: http://localhost:{port}\n")
    server.serve_forever()
