# /// script
# requires-python = ">=3.12"
# dependencies = ["fonttools==4.69.1", "brotli==1.2.1", "uharfbuzz==0.57.0"]
# ///
"""Build the tiles shown in the profile README.

    uv run scripts/build_profile.py            fetch fresh numbers, then draw
    uv run scripts/build_profile.py --offline  draw from data/stats.json only

Each source is fetched on its own: when one fails, its last saved numbers stay.
Text is drawn as outlines because GitHub does not load fonts inside SVG images.
"""

import argparse
import base64
import io
import json
import os
import sys
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

import uharfbuzz as hb
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "stats.json"
OUT = ROOT / "assets" / "profile"
FONT = ROOT / "assets" / "fonts" / "mona-sans-subset.woff2"

LOGIN = "francescogabrieli"
STARS_REPO = "Spectra"
PYPI_PACKAGE = "forecast-anything"
TIMEZONE = ZoneInfo("Europe/Rome")

THEMES = {
    "dark": dict(surface="#151b23", fg="#f0f6fc", muted="#9198a1", border="#3d444d", bar="#59636e", accent="#f0866a"),
    "light": dict(surface="#f6f8fa", fg="#1f2328", muted="#59636e", border="#d1d9e0", bar="#aeb8c2", accent="#d9593a"),
}
SPECTRUM = ["#f0866a", "#f2a963", "#ecd073", "#86c892", "#74aee0", "#a392dc"]
ON_SPECTRUM = "#1f2328"
CATEGORIES = ["Groceries", "Transport", "Shopping", "Food & Dining", "Travel", "Entertainment"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
GAP = 7  # below each tile; the line box GitHub puts around images adds about 5 px more
HOURS = ["0-6", "6-12", "12-18", "18-24"]


# ---------------------------------------------------------------- data


def get_json(url, headers=None, body=None):
    request = urllib.request.Request(url, data=body, headers={"User-Agent": "profile-readme", **(headers or {})})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def graphql(query, **variables):
    token = os.environ["GH_TOKEN"]
    body = json.dumps({"query": query, "variables": variables}).encode()
    result = get_json("https://api.github.com/graphql", {"Authorization": f"Bearer {token}"}, body)
    if result.get("errors"):
        # Messages can name private repositories, and Action logs are public.
        raise RuntimeError(f"GitHub returned {len(result['errors'])} GraphQL error(s)")
    return result["data"]


def fetch_stars():
    query = "query($o:String!,$n:String!){repository(owner:$o,name:$n){stargazerCount}}"
    return {"stars": graphql(query, o=LOGIN, n=STARS_REPO)["repository"]["stargazerCount"]}


def fetch_downloads():
    recent = get_json(f"https://pypistats.org/api/packages/{PYPI_PACKAGE}/recent")
    return {"downloads": recent["data"]["last_month"]}


def fetch_contributions():
    query = """query($l:String!){user(login:$l){contributionsCollection{contributionCalendar{
        weeks{contributionDays{date contributionCount}}}}}}"""
    weeks = graphql(query, l=LOGIN)["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
    days = [day for week in weeks for day in week["contributionDays"]]
    return {"first_day": days[0]["date"], "contributions": [day["contributionCount"] for day in days]}


def fetch_commits():
    """Count each commit once, on default branches, leaving out this repo and its nightly commits."""
    query = """{viewer{id
        repositories(first:100,ownerAffiliations:OWNER,isFork:false){nodes{nameWithOwner}}
        repositoriesContributedTo(first:100,contributionTypes:COMMIT){nodes{nameWithOwner}}}}"""
    viewer = graphql(query)["viewer"]
    names = {
        repo["nameWithOwner"]
        for key in ("repositories", "repositoriesContributedTo")
        for repo in viewer[key]["nodes"]
    } - {f"{LOGIN}/{LOGIN}"}
    history = """query($o:String!,$n:String!,$id:ID!,$after:String){repository(owner:$o,name:$n){
        defaultBranchRef{target{... on Commit{history(first:100,author:{id:$id},after:$after){
        pageInfo{hasNextPage endCursor} nodes{oid committedDate}}}}}}}"""

    def commits(name):
        owner, repo = name.split("/")
        found, after = {}, None
        while True:
            branch = graphql(history, o=owner, n=repo, id=viewer["id"], after=after)["repository"]["defaultBranchRef"]
            if not branch:
                return found
            page = branch["target"]["history"]
            found |= {node["oid"]: node["committedDate"] for node in page["nodes"]}
            if not page["pageInfo"]["hasNextPage"]:
                return found
            after = page["pageInfo"]["endCursor"]

    unique = {}
    with ThreadPoolExecutor(6) as pool:
        for found in pool.map(commits, sorted(names)):
            unique |= found
    if not unique:
        raise RuntimeError("no commits found")
    times = [datetime.fromisoformat(value).astimezone(TIMEZONE) for value in unique.values()]
    weekday, hour = Counter(t.weekday() for t in times), Counter(t.hour // 6 for t in times)
    return {"weekday": [weekday[i] for i in range(7)], "hour": [hour[i] for i in range(4)]}


def fetch_wakatime():
    key = base64.b64encode(os.environ["WAKATIME_API_KEY"].encode()).decode()
    stats = get_json(
        "https://wakatime.com/api/v1/users/current/stats/all_time", {"Authorization": f"Basic {key}"}
    )["data"]
    ai = next(c["total_seconds"] for c in stats["categories"] if c["name"] == "AI Coding")
    return {"coding_hours": round(stats["total_seconds"] / 3600), "ai_hours": round(ai / 3600)}


def refresh(stats):
    failed = []
    for fetch in (fetch_stars, fetch_downloads, fetch_contributions, fetch_commits, fetch_wakatime):
        try:
            stats |= fetch()
        except Exception as error:  # one source down must not blank the profile
            failed.append(fetch.__name__)
            print(f"::warning::{fetch.__name__} kept its old numbers ({type(error).__name__})", file=sys.stderr)
    DATA.parent.mkdir(exist_ok=True)
    DATA.write_text(json.dumps(stats) + "\n")
    return failed


# ---------------------------------------------------------------- drawing


class Type:
    """Shapes text with Mona Sans and returns it as an SVG path."""

    def __init__(self, path):
        font = TTFont(path)
        font.flavor = None
        plain = io.BytesIO()
        font.save(plain)
        self.face = hb.Face(plain.getvalue())
        self.fonts = {}

    def __call__(self, x, y, text, size, fill, weight=400, anchor="start", tracking=0.0):
        font = self.fonts.get(weight)
        if font is None:
            font = self.fonts[weight] = hb.Font(self.face)
            font.set_variations({"wght": weight, "wdth": 104})
        buffer = hb.Buffer()
        buffer.add_str(text)
        buffer.guess_segment_properties()
        hb.shape(font, buffer)
        if any(info.codepoint == 0 for info in buffer.glyph_infos):
            raise ValueError(f"the font subset has no glyph for some of {text!r}")
        scale = size / self.face.upem
        gap = tracking * self.face.upem
        advances = [position.x_advance + gap for position in buffer.glyph_positions]
        x -= {"start": 0, "middle": 0.5, "end": 1}[anchor] * (sum(advances) - gap) * scale
        path, pen = [], 0
        for info, position, advance in zip(buffer.glyph_infos, buffer.glyph_positions, advances):
            left, base = pen + position.x_offset, position.y_offset

            def point(px, py):
                return f"{x + (left + px) * scale:.2f} {y - (base + py) * scale:.2f}"

            funcs = hb.DrawFuncs()
            funcs.set_move_to_func(lambda a, b, _: path.append("M" + point(a, b)))
            funcs.set_line_to_func(lambda a, b, _: path.append("L" + point(a, b)))
            funcs.set_quadratic_to_func(lambda a, b, c, d, _: path.append(f"Q{point(a, b)} {point(c, d)}"))
            funcs.set_cubic_to_func(
                lambda a, b, c, d, e, f, _: path.append(f"C{point(a, b)} {point(c, d)} {point(e, f)}")
            )
            funcs.set_close_path_func(lambda _: path.append("Z"))
            font.draw_glyph(info.codepoint, funcs, None)
            pen += advance
        return f'<path fill="{fill}" d="{"".join(path)}"/>'


text = Type(FONT)


def tile(c, w, h, title, meta, lines, art, *, x=0, canvas=None, foot=0, style=""):
    """One card. `canvas`, `x` and `foot` bake the gutters in, since README images sit edge to edge."""
    canvas = canvas or w
    body = text(24, 42, title, 20, c["fg"], 650, tracking=-0.01) + text(24, 65, meta, 14.5, c["muted"])
    for i, line in enumerate(reversed(lines)):
        body += text(24, h - 24 - i * 22, line, 15.5, c["fg"])
    label = escape(f"{title}, {meta}. {' '.join(lines)}".strip())
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{canvas}" height="{h + foot}" '
        f'viewBox="{-x} 0 {canvas} {h + foot}" role="img" aria-label="{label}">{style}'
        f'<clipPath id="card"><rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="6"/></clipPath>'
        f'<g clip-path="url(#card)"><rect width="{w}" height="{h}" fill="{c["surface"]}"/>{art}</g>'
        f'<rect x=".5" y=".5" width="{w - 1}" height="{h - 1}" rx="6" fill="none" stroke="{c["border"]}"/>{body}</svg>\n'
    )


# The light crosses the prism once, when the page opens. The resting state is the full
# drawing, so viewers without animation, or with reduced motion, simply see that.
RAY = """<style>
@media (prefers-reduced-motion: no-preference) {
.beam{stroke-dasharray:1;animation:beam .7s .3s cubic-bezier(.5,0,.8,.6) backwards}
.inside{animation:show .25s .95s linear backwards}
.reveal{transform-origin:%spx 0;animation:grow 1.3s 1.1s cubic-bezier(.2,.7,.2,1) backwards}
}
@keyframes beam{from{stroke-dashoffset:1}to{stroke-dashoffset:0}}
@keyframes show{from{opacity:0}}
@keyframes grow{from{transform:scaleX(0)}}
</style>"""


def spectra(c, stats, narrow):
    if narrow:
        w, h, apex, half, prism, beam, exits = 320, 392, (88, 104), 52, 112, (0, 196), (150, 4)
        bar_x, bar_y, bar_h, step, ends, size = 178, 92, 26, 32, [300, 270, 284, 296, 262, 290], 13
        lines = ["Personal finance from your bank", "exports, kept on your computer."]
    else:
        w, h, apex, half, prism, beam, exits = 846, 340, (250, 84), 78, 166, (0, 214), (146, 6)
        bar_x, bar_y, bar_h, step, ends, size = 470, 48, 34, 42, [806, 706, 752, 672, 640, 612], 15
        lines = ["Personal finance from your bank", "exports, kept on your computer."]
    ax, ay = apex
    first, thick = exits
    middle = first + 3 * thick

    def face(y):
        return ax + (y - ay) * half / prism

    entry_y = middle + thick * 1.5
    entry_x = 2 * ax - face(entry_y)
    triangle = f"M{ax} {ay}L{ax + half} {ay + prism}H{ax - half}Z"
    art = f'<path class="beam" pathLength="1" d="M{beam[0]} {beam[1]}L{entry_x:.1f} {entry_y:.1f}" stroke="{c["fg"]}" stroke-width="2.5"/>'
    art += f'<path d="{triangle}" fill="{c["fg"]}" fill-opacity=".07"/>'
    last = first + 6 * thick
    art += (
        f'<path class="inside" d="M{entry_x:.1f} {entry_y:.1f}L{face(first):.1f} {first}L{face(last):.1f} {last}Z" '
        f'fill="{c["fg"]}" fill-opacity=".28"/>'
    )
    bands = ""
    for i, (color, label) in enumerate(zip(SPECTRUM, CATEGORIES)):
        y0, y1, top = first + i * thick, first + (i + 1) * thick, bar_y + i * step
        x0, x1 = face(y0), face(y1)
        near, far = x0 + (bar_x - x0) * 0.5, x0 + (bar_x - x0) * 0.55
        bands += (
            f'<path fill="{color}" d="M{x0:.1f} {y0}C{near:.1f} {y0} {far:.1f} {top} {bar_x} {top}H{ends[i]}V{top + bar_h}'
            f'H{bar_x}C{far:.1f} {top + bar_h} {near:.1f} {y1} {x1:.1f} {y1}Z"/>'
        )
        bands += text(bar_x + (8 if narrow else 14), top + bar_h / 2 + size * 0.36, label, size, ON_SPECTRUM, 600)
    left = round(face(first)) - 2
    art += f'<clipPath id="light"><rect class="reveal" x="{left}" width="{w - left}" height="{h}"/></clipPath>'
    art += f'<g clip-path="url(#light)">{bands}</g>'
    art += f'<path d="{triangle}" fill="none" stroke="{c["fg"]}" stroke-width="2.5" stroke-linejoin="round"/>'
    return tile(c, w, h, "Spectra", f"{stats['stars']:,} stars", lines, art, foot=GAP, style=RAY % left)


# The three cards below draw into a `w` px wide area; card() places it for each layout.


def forecast(c, stats, w):
    k = w / 274
    points = [(0, 168), (14, 156), (28, 164), (43, 146), (58, 160), (73, 172), (88, 158), (102, 136), (117, 130), (131, 146), (145, 138), (160, 148)]
    line = "L".join(f"{x * k:.1f} {y}" for x, y in points)
    cut = 160 * k
    art = (
        f'<path d="M{cut:.1f} 148L{w} 96V206Z" fill="{c["accent"]}" opacity=".22"/>'
        f'<path d="M{cut:.1f} 148L{w} 122V178Z" fill="{c["accent"]}" opacity=".35"/>'
        f'<path d="M{cut:.1f} 148L{w} 147" stroke="{c["accent"]}" stroke-width="2.5"/>'
        f'<path d="M{line}" fill="none" stroke="{c["fg"]}" stroke-width="2.5" stroke-linejoin="round"/>'
        f'<path d="M{cut:.1f} 98V200" stroke="{c["muted"]}" stroke-width="1.5"/>'
    )
    count = stats["downloads"]
    shown = f"{count / 1000:.1f}k" if count >= 1000 else str(count)
    return "Forecast Anything", f"{shown} downloads / month", ["Forecasts from your AI", "assistant, scored later."], art


def opendiff(c, stats, w):
    art = ""
    for i, (sign, length) in enumerate([("", 118), ("-", 92), ("+", 132), ("+", 106), ("", 82)]):
        y, color = 100 + i * 22, c["fg"] if sign == "+" else c["bar"]
        art += f'<rect x="42" y="{y}" width="{length}" height="8" fill="{color}"/>'
        if sign:
            upright = f"M29 {y - 1}V{y + 9}" if sign == "+" else ""
            art += f'<path d="M24 {y + 4}H34{upright}" stroke="{color}" stroke-width="2.5"/>'
    art += f'<path d="M184 142H192V176H184M192 159H202" fill="none" stroke="{c["accent"]}" stroke-width="2.5"/>'
    art += text(210, 164, "why", 16, c["accent"], 650)
    return "OpenDiff", "TypeScript", ["Guided reviews for code", "a coding agent wrote."], art


def oversight(c, stats, w):
    k = w / 274
    art = f'<path d="M0 148H{146 * k:.1f}" stroke="{c["fg"]}" stroke-width="2.5"/>'
    art += "".join(f'<circle cx="{x * k:.1f}" cy="148" r="8" fill="{c["fg"]}"/>' for x in (42, 86, 130))
    art += (
        f'<rect x="{158 * k:.1f}" y="98" width="6" height="100" fill="{c["accent"]}"/>'
        f'<path d="M{178 * k:.1f} 148H{w}" stroke="{c["bar"]}" stroke-width="2.5" stroke-dasharray="2.5 7"/>'
        f'<circle cx="{222 * k:.1f}" cy="148" r="8" fill="{c["surface"]}" stroke="{c["bar"]}" stroke-width="2.5"/>'
    )
    return "Human oversight", "M.Sc. thesis", ["Risky agent actions wait", "for a person to approve."], art


def card(kind, c, stats, layout, index):
    if layout == "narrow":
        return tile(c, 320, 280, *kind(c, stats, 320), foot=GAP)
    if layout == "row":
        width = 274 if kind is opendiff else 480
        title, meta, lines, art = kind(c, stats, width)
        return tile(c, 846, 168, title, meta, lines, f'<g transform="translate({846 - width} -65)">{art}</g>', foot=GAP)
    # Three 274 px cards with 12 px gutters fill the 846 px README column as 3 x 282 px images.
    return tile(c, 274, 280, *kind(c, stats, 274), foot=GAP, canvas=282, x=4 * index)


def columns(c, x, base, w, top, title, labels, values):
    step, peak = (w + 6) / len(values), max(max(values), 1)
    out = text(x, base - top - 20, title, 14.5, c["muted"])
    for i, (label, value) in enumerate(zip(labels, values)):
        height, best = value / peak * top, value == peak
        out += f'<rect x="{x + i * step:.1f}" y="{base - height:.1f}" width="{step - 6:.1f}" height="{height:.1f}" fill="{c["accent"] if best else c["bar"]}"/>'
        out += text(x + i * step + (step - 6) / 2, base + 20, label, 13, c["fg"] if best else c["muted"], 600 if best else 400, "middle")
    return out


def timeline(c, x, base, w, top, values, starts, every):
    """Contributions over the last year. `starts` holds the first date of each bar."""
    step, peak = w / len(values), max(max(values), 1)

    def bars(chosen):
        return "".join(
            f"M{x + i * step:.2f} {base}v{-max(1.5, values[i] / peak * top):.1f}h{step * 0.68:.2f}V{base}z" for i in chosen
        )

    best = values.index(max(values))
    out = f'<path fill="{c["fg"]}" d="{bars(i for i in range(len(values)) if i != best)}"/>'
    out += f'<path fill="{c["accent"]}" d="{bars([best])}"/>'
    ticks = [i for i in range(1, len(starts)) if starts[i].month != starts[i - 1].month]
    for i in ticks[::every]:
        if x + i * step < x + w - 20:
            out += text(x + i * step, base + 22, starts[i].strftime("%b"), 13, c["muted"])
    return out


def activity(c, stats, narrow):
    days = stats["contributions"]
    first = date.fromisoformat(stats["first_day"]).toordinal()

    def number(x, y, value, label):
        return text(x - 2, y, f"{value:,} h", 44, c["fg"], 650, tracking=-0.03) + text(x, y + 23, label, 14.5, c["muted"])

    art = number(24, 136, stats["coding_hours"], "coding time") + number(166, 136, stats["ai_hours"], "of it with AI")
    if narrow:
        w, h = 320, 664
        art += columns(c, 24, 296, 272, 76, "Commits by weekday", WEEKDAYS, stats["weekday"])
        art += columns(c, 24, 454, 272, 76, "Commits by hour", HOURS, stats["hour"])
        weeks = [sum(days[i : i + 7]) for i in range(0, len(days), 7)]
        starts = [date.fromordinal(first + i) for i in range(0, len(days), 7)]
        art += text(24, 524, "Contributions per week", 14.5, c["muted"])
        art += timeline(c, 24, 618, 272, 76, weeks, starts, 2)
    else:
        w, h = 846, 376
        art += columns(c, 336, 139, 232, 76, "Commits by weekday", WEEKDAYS, stats["weekday"])
        art += columns(c, 614, 139, 208, 76, "Commits by hour", HOURS, stats["hour"])
        starts = [date.fromordinal(first + i) for i in range(len(days))]
        art += text(24, 222, "Contributions per day, last 12 months", 14.5, c["muted"])
        art += timeline(c, 24, 330, 798, 112, days, starts, 1)
    return tile(c, w, h, "Coding activity", "WakaTime and GitHub", [], art)


def draw(stats):
    OUT.mkdir(parents=True, exist_ok=True)
    for theme, c in THEMES.items():
        for size in ("wide", "narrow"):
            narrow = size == "narrow"
            tiles = {"spectra": spectra(c, stats, narrow), "activity": activity(c, stats, narrow)}
            for name, svg in tiles.items():
                (OUT / f"{name}-{size}-{theme}.svg").write_text(svg)
        for index, kind in enumerate((forecast, opendiff, oversight)):
            for layout in ("wide", "row", "narrow"):
                (OUT / f"{kind.__name__}-{layout}-{theme}.svg").write_text(card(kind, c, stats, layout, index))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--offline", action="store_true", help="draw from the saved numbers")
    options = parser.parse_args()
    stats = json.loads(DATA.read_text()) if DATA.exists() else {}
    failed = [] if options.offline else refresh(stats)
    draw(stats)
    if len(failed) == 5:
        sys.exit("every source failed")


if __name__ == "__main__":
    main()
