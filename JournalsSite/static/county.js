(function () {
    "use strict";

    var grid = document.getElementById("grid");
    if (!grid) return;

    var county = grid.dataset.county;
    var cards = Array.prototype.slice.call(grid.querySelectorAll(".card"));
    var MAX_PARALLEL = 6;
    var rtf = typeof Intl !== "undefined" && Intl.RelativeTimeFormat
        ? new Intl.RelativeTimeFormat("en", { numeric: "auto" }) : null;

    // Only http(s) links are ever put into href attributes.
    function safeUrl(u) {
        try {
            var p = new URL(u);
            return (p.protocol === "https:" || p.protocol === "http:") ? p.href : null;
        } catch (e) { return null; }
    }

    function relTime(iso) {
        var t = Date.parse(iso);
        if (!rtf || isNaN(t)) return "";
        var s = Math.round((t - Date.now()) / 1000), a = Math.abs(s);
        if (a < 3600) return rtf.format(Math.round(s / 60), "minute");
        if (a < 86400) return rtf.format(Math.round(s / 3600), "hour");
        if (a < 2592000) return rtf.format(Math.round(s / 86400), "day");
        return new Date(t).toLocaleDateString("en", { year: "numeric", month: "short", day: "numeric" });
    }

    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text) e.textContent = text;       // textContent: never interpreted as HTML
        return e;
    }

    function render(card, data) {
        var body = card.querySelector(".card-body");
        var slot = card.querySelector(".rss-slot");
        body.textContent = "";

        var rss = data && data.rss_url && safeUrl(data.rss_url);
        if (rss) {
            var a = el("a", "rss-link", "RSS");
            a.href = rss;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.setAttribute("aria-label", "RSS feed");
            slot.appendChild(a);
        }

        var stories = (data && data.stories) || [];
        if (!stories.length) {
            card.classList.add("no-rss");
            body.appendChild(el("p", "no-feed", "No RSS feed found for this publication."));
        } else {
            var ul = el("ul", "story-list");
            stories.forEach(function (s) {
                var href = safeUrl(s.link);
                if (!href || !s.title) return;
                var li = el("li");
                var link = el("a", "", s.title);
                link.href = href;
                link.target = "_blank";
                link.rel = "noopener noreferrer";
                li.appendChild(link);
                var when = s.published && relTime(s.published);
                if (when) {
                    var time = el("time", "", when);
                    time.dateTime = s.published;
                    li.appendChild(time);
                }
                ul.appendChild(li);
            });
            body.appendChild(ul);
        }
        card.classList.remove("is-loading");
        card.removeAttribute("aria-busy");
    }

    function load(card) {
        var url = "/api/feed/" + encodeURIComponent(county) + "/" + card.dataset.index;
        return fetch(url, { credentials: "same-origin" })
            .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
            .then(function (d) { render(card, d); })
            .catch(function () { render(card, null); });
    }

    // Load cards that are visible first, with a small concurrency limit so the
    // browser and server are not flooded.
    var queue = cards.slice();
    function next() {
        var card = queue.shift();
        if (!card) return;
        load(card).then(next);
    }
    for (var i = 0; i < Math.min(MAX_PARALLEL, queue.length); i++) next();
})();
