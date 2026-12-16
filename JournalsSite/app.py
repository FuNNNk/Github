from flask import Flask, render_template, send_from_directory, jsonify
import json, feedparser

app = Flask(__name__)

# Load publications data
with open("data/publication.json", "r", encoding="utf-8") as f:
    publications_data = json.load(f)

# Load RSS feeds data
with open("data/rss_feeds.json", "r", encoding="utf-8") as f:
    rss_feeds_data = json.load(f)


# Serve the map page
@app.route("/")
def index():
    return render_template("romania_map.html")

# Serve the publications list page
@app.route("/publications/<county>")
def county_publications(county):
    publications = publications_data.get(county, [])
    rss_feeds = rss_feeds_data.get(county, {})
    feeds_with_stories = {}

    for pub_url, info in rss_feeds.items():
        rss_url = info.get("rss_url") if info else None
        if not rss_url:
            continue
        feed = feedparser.parse(rss_url)
        stories = [
            {"title": e.get("title"), "link": e.get("link")}
            for e in feed.entries[:5]
        ]
        feeds_with_stories[pub_url] = stories

    return render_template(
        "county_publications.html",
        county=county,
        publications=publications,
        rss_feeds=rss_feeds,
        feeds_with_stories=feeds_with_stories,
    )

# Serve GeoJSON file
@app.route("/static/romania_counties.json")
def serve_geojson():
    return send_from_directory("static", "romania_counties.json")

if __name__ == "__main__":
    app.run(debug=True, port=5000)