import array, asyncio, json, re, time
from urllib.parse import quote
from pathlib import Path
from aiohttp import web, ClientSession, ClientTimeout
from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

A2DP_SOURCE = "0000110a-0000-1000-8000-00805f9b34fb"
AVRCP_TARGET = "0000110c-0000-1000-8000-00805f9b34fb"  # the phone sends track details on this
REPAIR_WAIT = 5   # seconds between checks for missing track details
REPAIR_TRIES = 2  # repairs for one connection
JITTER = 1500  # ms. A smaller position change during a song is a delay or rounding, not a seek
DEVICE = re.compile(r"(/org/bluez/hci\d+/dev_[0-9A-F]{2}(?:_[0-9A-F]{2}){5})")
ITUNES = "https://itunes.apple.com/search"
# /art may fetch pictures from these hosts only: Apple, Bandcamp, Cover Art Archive
ART_HOST = re.compile(r"^https://(?:(?:[\w-]+\.)*(?:mzstatic|bcbits)\.com|(?:[\w-]+\.)*dzcdn\.net|i\.discogs\.com|coverartarchive\.org)/")
DEEZER = "https://api.deezer.com/search"
ART_MAX = 5_000_000  # bytes
BANDCAMP = "https://bandcamp.com/api/fuzzysearch/1/app_autocomplete"  # not an official API
MUSICBRAINZ = "https://musicbrainz.org/ws/2/recording"
DISCOGS = "https://api.discogs.com"
DISCOGS_TOKEN = "" #REMEMBER TO NOT PUT YOUR API KEY HERE!!! its in the .env
COVER_ART = "https://coverartarchive.org/release-group/{}/front-{}"
USER_AGENT = "NowPlayingPi/1.0 (https://bladeaxe.com/)"
MB_DELAY = 1.1  # seconds between MusicBrainz searches. The limit is one each second.
UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
# Noise words commonly found in video tags, remasters, and album releases
NOISE = {
    "remaster", "remastered", "version", "edit", "radio", "live", "bonus",
    "deluxe", "stereo", "mono", "audio", "video", "official", "visualiser",
    "visualizer", "original", "mix"
}
STOP = {"and", "the", "his", "her", "with", "feat", "ft", "featuring"} | NOISE

# Version tags. Reject a result that has one when the wanted title has none.
VERSION_TAG = re.compile(r"\b(?:live|remix|karaoke|instrumental|tribute|cover|acoustic|demo)\b",
                         re.IGNORECASE)

# Only strip brackets that contain noise, tags, features, or video info
TAG_BRACKETS = re.compile(
    r"\s*[\(\[](?:feat\.?|ft\.?|featuring|official|video|visualis|visualiz|lyric|audio|"
    r"remaster(?:ed)?|\d{4}|live|version|edit|bonus|deluxe|mono|stereo|mix|anniversary).*?[\)\]]",
    re.IGNORECASE
)

# Audio levels for the page background. parec records what the Pi sends to the amp.
CAPTURE = ["parec", "--device=@DEFAULT_MONITOR@", "--format=s16le",
           "--rate=22050", "--channels=1", "--latency-msec=20"]
CHUNK = 1024  # bytes: 512 samples, 23 ms
STEP = 256    # samples for one level: 86 levels each second. index.html uses this rate too.
MAX_MS = 36_000_000  # 10 hours. A bigger value means "unknown" (AVRCP uses 0xFFFFFFFF)
IDLE = dict(name="", connected=False, device="", status="stopped",
            title="", artist="", album="", duration=0, position=0,
            art="", art_small="", art_done=True)
state = dict(IDLE)
clients = set()
adapter = ""    # name of the Bluetooth adapter
devs = {}       # device path -> name, for connected audio devices
players = {}    # player path -> track fields from player()
hist = {}       # player path -> duration history, for the stale check
active = None   # player path that the TV shows
current = {}    # device path -> player path that the phone uses now
repairs = {}    # device path -> task that runs repair()
player_signals = 0  # number of player signals, so scan() can see that its data is old
art_cache = {}  # image URL -> (content type, bytes)
lookups = {}    # (artist, title) -> data from iTunes. {} means "not found"
hints = {}      # (artist, title) -> album name from the phone
MIN_SCORE = 70  # lower scores are rejected
SPIN_OFF = re.compile(
    r"soundtrack|motion picture|original score|\bost\b|music from|dj[- ]kicks|"
    r"greatest hits|best of|\bhits\b|collection|compilation|essentials|anthology|"
    r"\bmix(?:es)?\b|\bvarious\b", re.IGNORECASE)
SINGLE = re.compile(r"-\s*(?:single|ep)\s*$", re.IGNORECASE)
pending = set() # lookups that run now
NO_INFO = {"", "not provided"}  # titles that a phone sends when it has no track information
HEAD_START = 0.4  # seconds that the first iTunes search runs alone. iTunes limits the request rate.
GRACE = 1.0       # seconds to wait for a better source after one source finds art
broken = {}     # source name -> (failures in a row, skip until). A failing source rests.
mb_lock = asyncio.Lock()
mb_last = 0.0   # time of the last MusicBrainz search
# Spotify adds "• Recommended for you" or "• Video available" to the artist name.
SPOTIFY_TAG = re.compile(r"\s*[•·●∙⋅‧]\s*(?:Recommended for you|Video available|Lyrics available).*$",re.IGNORECASE)


def push(name="state", data=None):
    msg = (name, json.dumps(state if data is None else data))
    for q in clients:
        if name == "state" or q.qsize() < 50:  # drop level data for a slow page
            q.put_nowait(msg)


def valid(ms):
    return ms if isinstance(ms, int) and 0 < ms < MAX_MS else 0


def strip_spotify_tag(text):
    """Remove a dot symbol and all text after it."""
    return SPOTIFY_TAG.sub("", text).strip() or text.strip()


def player(props):
    p = {k: v.value for k, v in props.items()}
    out = {}
    if "Status" in p:
        out["status"] = p["Status"]
    if "Track" in p:
        t = {k: v.value for k, v in p["Track"].items()}
        artist = strip_spotify_tag(t.get("Artist", ""))
        title = t.get("Title", "")
        # If artist is missing and title looks like "Artist - Title", split them
        if not artist and " - " in title:
            parts = title.split(" - ", 1)
            artist, title = parts[0].strip(), parts[1].strip()

        out.update(title=title, artist=artist, album=t.get("Album", ""),
                   duration=valid(t.get("Duration", 0)))
    if "Position" in p and p["Position"] < MAX_MS:  # a bigger value means "unknown"
        out["position"] = p["Position"]
    return out


# ---- iTunes lookup: song length, album name, album art ----

def clean_title(title):
    """Strip only metadata/video tags and trailing remaster/version suffixes."""
    t = TAG_BRACKETS.sub(" ", title)
    # Match standard hyphens, en-dashes, em-dashes, and minus signs
    t = re.sub(
        r"\s*[-–—−]\s*(?:remaster(?:ed)?|\d{4}|live|version|edit|bonus|deluxe|mono|stereo|single|radio|official|video|visualis).*$",
        " ", t, flags=re.IGNORECASE
    )
    t = re.sub(r"\s+", " ", t).strip()
    return t or title.strip()


def clean_artist(artist):
    """Extract primary artist, removing channel tags and featured artist lists."""
    a = re.sub(r"\s*-\s*topic\s*$", "", artist, flags=re.IGNORECASE)
    primary = re.split(r",|\s+(?:feat\.?|ft\.?|featuring|&|vs\.?|x)\s+|/", a, flags=re.IGNORECASE)[0]
    return primary.strip() or artist.strip()


def sanitize_query(text):
    """Remove punctuation and parentheses so search APIs treat words as clean tokens."""
    t = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", t).strip()


def words(text):
    t = text.lower().replace("&", " and ")
    t = re.sub(r"\s*-\s*topic\s*$", "", t)
    t = TAG_BRACKETS.sub(" ", t)
    t = re.sub(
        r"\s*[-–—−]\s*(?:remaster(?:ed)?|\d{4}|live|version|edit|bonus|deluxe|mono|stereo|single|radio|official|video|visualis).*$",
        " ", t
    )
    return {w for w in re.findall(r"\w+", t) if w not in STOP}


def primary(name):
    """Words of the main artist only. Drop collaborators after a joiner."""
    n = re.sub(r"\s*-\s*topic\s*$", "", name, flags=re.IGNORECASE)
    n = re.split(r",|\s+(?:feat\.?|ft\.?|featuring|vs\.?|&|and)\s+|/", n,
                 flags=re.IGNORECASE)[0]
    return words(n)


def same_artist(a, b):
    if not a or not b:
        return True
    pa, pb = primary(a), primary(b)
    if not pa or not pb:
        return True
    return pa == pb


def same_title(a, b):
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return False
    small, big = sorted((wa, wb), key=len)
    return small <= big and len(small) >= 0.5 * len(big)


def proxied(url):
    return "/art?u=" + quote(url, safe="") if url else ""


def meta_of(r):
    art = r.get("artworkUrl100", "").replace("http://", "https://")
    return dict(duration=valid(r.get("trackTimeMillis", 0)),
                album=r.get("collectionName", ""),
                art=proxied(re.sub(r"\d+x\d+(bb|-\d+)", "600x600bb", art)),
                art_small=proxied(art))


def album_score(hint, collection, collection_artist, artist_name):
    """Bonus for the album that the phone names. Penalty for compilations and singles."""
    if hint and collection and (words(hint) == words(collection) or same_title(hint, collection)):
        return 20
    adj = 0
    if SPIN_OFF.search(collection):
        adj -= 40
    if collection_artist and not same_artist(artist_name, collection_artist):
        adj -= 40       # for example "Various Artists"
    if SINGLE.search(collection):
        adj -= 10
    return adj


def best_match(results, artist, title, album=""):
    """Pick the best artwork-bearing iTunes result without requiring one exact query form."""
    candidates = []
    wanted_artist = clean_artist(artist)
    wanted_title = clean_title(title)

    for r in results:
        name = r.get("artistName", "")
        track = r.get("trackName", "")
        art = r.get("artworkUrl100", "")
        if not art or not track:
            continue

        artist_ok = same_artist(wanted_artist, name)
        title_exact = words(track) == words(wanted_title)
        title_close = same_title(wanted_title, track)

        # Prefer exact title + matching artist, then close title + matching artist.
        # A title-only iTunes search can still be useful when the artist metadata
        # supplied by Bluetooth is slightly different.
        if not same_artist(wanted_artist, name):
            continue
                
        # Reject live, remix, karaoke... when the wanted title has no such tag
        if VERSION_TAG.search(track) and not VERSION_TAG.search(title):
            continue
        
        if words(track) == words(wanted_title):
            score = 100
        elif same_title(wanted_title, track):
            score = 80
        else:
            continue

        score += album_score(album, r.get("collectionName", ""),
                             r.get("collectionArtistName", ""), name)
        if score >= MIN_SCORE:
            candidates.append((score, r))

    if not candidates:
        return {}

    candidates.sort(key=lambda x: x[0], reverse=True)
    return meta_of(candidates[0][1])


async def itunes(term):
    async with ClientSession(timeout=ClientTimeout(total=8)) as http:
        params = dict(term=term, entity="song", limit=25)
        async with http.get(ITUNES, params=params) as r:
            return await r.json(content_type=None)


async def fetch_json(url, params=None, headers=None):
    async with ClientSession(timeout=ClientTimeout(total=5), headers=headers) as http:
        async with http.get(url, params=params) as r:
            r.raise_for_status()
            return await r.json(content_type=None)


async def head_status(url):
    async with ClientSession(timeout=ClientTimeout(total=5),
                             headers={"User-Agent": USER_AGENT}) as http:
        async with http.head(url, allow_redirects=False) as r:
            return r.status


def choose(items, artist, title, artist_key, title_key):
    found = [i for i in items if same_artist(artist, i.get(artist_key) or "")]
    exact = [i for i in found if words(i.get(title_key) or "") == words(title)]
    close = [i for i in found if same_title(title, i.get(title_key) or "")]
    return (exact + close or [None])[0]


async def find_bandcamp(artist, title):
    c_artist, c_title = clean_artist(artist), clean_title(title)
    q = sanitize_query(f"{c_artist} {c_title}")
    data = await fetch_json(BANDCAMP, params=dict(q=q))
    results = data.get("results") or data.get("auto", {}).get("results", [])
    tracks = [r for r in results if r.get("type") == "t"
              and (r.get("img") or "").startswith("http")]
    r = choose(tracks, artist, title, "band_name", "name")
    if not r:
        return {}
    img = r["img"].replace("http://", "https://")
    return dict(duration=0, album=r.get("album_name") or "",
                art=proxied(re.sub(r"_\d+(\.\w+)$", r"_16\1", img)),
                art_small=proxied(img))


async def find_caa(artist, title):
    global mb_last
    clean = lambda t: re.sub(r'["\\]', " ", t)
    c_artist = clean(clean_artist(artist))
    c_title = clean(clean_title(title))
    # Strip parentheses for Lucene query parser
    lucene_title = re.sub(r"[\(\)\[\]]", " ", c_title)
    lucene_title = re.sub(r"\s+", " ", lucene_title).strip()
    query = f'recording:"{lucene_title}" AND status:official'
    if c_artist:
        query += f' AND artist:"{c_artist}"'
    async with mb_lock:
        wait = MB_DELAY - (time.monotonic() - mb_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            data = await fetch_json(MUSICBRAINZ, headers={"User-Agent": USER_AGENT},
                                    params=dict(query=query, fmt="json", limit=25))
        finally:
            mb_last = time.monotonic()
    seen = set()
    for rec in data.get("recordings", []):
        credits = [c.get("name", "") for c in rec.get("artist-credit", [])]
        if not (any(same_artist(artist, c) for c in credits)
                and same_title(title, rec.get("title", ""))):
            continue
        for rel in rec.get("releases", []):
            rg = rel.get("release-group") or {}
            group = rg.get("id", "")
            if not UUID.match(group) or group in seen:
                continue
            # Skip live, compilation and bootleg albums
            if rg.get("secondary-types") or VERSION_TAG.search(rel.get("title", "")):
                continue
            seen.add(group)
            if await head_status(COVER_ART.format(group, 500)) in (200, 301, 302, 307, 308):
                return dict(duration=0, album=rel.get("title", ""),
                            art=proxied(COVER_ART.format(group, 500)),
                            art_small=proxied(COVER_ART.format(group, 250)))
            if len(seen) >= 10:
                return {}
    return {}


async def find_deezer(artist, title):
    album_hint = hints.get((artist, title), "")
    c_artist, c_title = clean_artist(artist), clean_title(title)
    queries = [f"{c_artist} {c_title}".strip(), c_title]
    for q in dict.fromkeys(queries):          # no repeated query
        data = await fetch_json(DEEZER, params=dict(q=q, limit=50))
        if "error" in data:                   # Deezer sends errors with HTTP 200
            raise RuntimeError(data["error"])
        rows = data.get("data", [])
        print("deezer", repr(q), len(rows),
              [((r.get("artist") or {}).get("name"), r.get("title")) for r in rows[:5]],
              flush=True)
        best = None
        for r in rows:
            name = (r.get("artist") or {}).get("name", "")
            track = r.get("title", "")
            if not same_artist(artist, name):
                continue
            if VERSION_TAG.search(track) and not VERSION_TAG.search(title):
                continue
            if words(track) == words(c_title):
                score = 100
            elif same_title(title, track):
                score = 80
            else:
                continue
            alb = r.get("album") or {}
            score += album_score(album_hint, alb.get("title", ""), "", name)
            big = alb.get("cover_xl") or alb.get("cover_big") or ""
            if score < MIN_SCORE or not big.startswith("https://") or "/cover//" in big:
                continue
            if best is None or score > best[0]:
                best = (score, r, alb, big)
        if best:
            _, r, alb, big = best
            small = alb.get("cover_medium") or big
            return dict(duration=valid(int(r.get("duration", 0)) * 1000),
                        album=alb.get("title", ""),
                        art=proxied(big), art_small=proxied(small))
    return {}


def discogs_artist(name):
    name = name.split(" - ", 1)[0]
    return re.sub(r"\s*\(\d+\)\s*$", "", name).replace("*", "").strip()


async def find_discogs(artist, title):
    if not DISCOGS_TOKEN:
        return {}
    headers = {"User-Agent": USER_AGENT, "Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    # A re-upload often has the channel as artist and "Artist - Song (HD)" as title.
    pairs = [(clean_artist(artist), title)]
    if " - " in title:
        a, t = title.split(" - ", 1)
        pairs.insert(0, (clean_artist(a), t))
    for p_artist, p_title in pairs:
        if not p_artist:
            continue
        track = clean_title(re.sub(r"\s*[\(\[]\s*(?:hd|hq|4k|1080p|720p|audio|lyrics?)\s*[\)\]]",
                                   " ", p_title, flags=re.IGNORECASE))
        for kind in ("master", "release"):
            data = await fetch_json(f"{DISCOGS}/database/search", headers=headers,
                                    params=dict(artist=p_artist, track=track, type=kind, per_page=5))
            for r in data.get("results", [])[:3]:
                if not r.get("resource_url") or not same_artist(p_artist, discogs_artist(r.get("title", ""))):
                    continue
                detail = await fetch_json(r["resource_url"], headers=headers)
                if not any(same_title(track, t.get("title", "")) for t in detail.get("tracklist", [])):
                    continue
                images = detail.get("images") or []
                img = next((i for i in images if i.get("type") == "primary"),
                           images[0] if images else {})
                big = img.get("uri", "")
                if not big.startswith("https://") or "spacer.gif" in big:
                    continue
                return dict(duration=0, album=detail.get("title", ""), art=proxied(big),
                            art_small=proxied(img.get("uri150") or big))
    return {}


FALLBACKS = (("deezer", find_deezer), ("coverartarchive", find_caa),("bandcamp", find_bandcamp), ("discogs", find_discogs))


async def guarded(name, find, artist, title):
    fails, until = broken.get(name, (0, 0.0))
    if time.time() < until:
        print(f"{name} is resting for {int(until - time.time())} s", flush=True)
        return {}
    try:
        meta = await find(artist, title)
    except Exception as e:
        fails += 1
        print(f"{name} failed ({fails}): {e}", flush=True)
        broken[name] = (fails, time.time() + 600 if fails >= 3 else 0.0)
        return {}
    broken[name] = (0, 0.0)
    return meta


async def search_itunes(q, key):
    """Return (data, failed) for one iTunes search."""
    try:
        res = await itunes(q)
        rows = res.get("results", [])
        print(q, [(r.get("artistName"), r.get("trackName")) for r in rows[:5]], flush=True)
        return best_match(rows, *key, hints.get(key, "")), False
    except Exception as e:
        print(f"itunes query failed ({q!r}): {e}", flush=True)
        return {}, True


async def search_fallback(name, find, key):
    meta = await guarded(name, find, *key)
    print(f"fallback {name}: {meta.get('album')!r} {meta.get('art')}", flush=True)
    return meta, False


async def first_art(tasks):
    """Return the data from the first task in the list that finds art.

    The tasks run at the same time. After one task finds art, the tasks before
    it in the list get GRACE seconds more, because they are better sources.
    """
    loop = asyncio.get_running_loop()
    deadline = None
    while True:
        for t in tasks:
            if not t.done():
                break                 # a better source can still answer
            if t.result()[0].get("art"):
                return t.result()[0]
        else:
            return {}
        hit = next((t for t in tasks if t.done() and t.result()[0].get("art")), None)
        if hit and deadline is None:
            deadline = loop.time() + GRACE
        left = None if deadline is None else deadline - loop.time()
        if left is not None and left <= 0:
            return hit.result()[0]
        await asyncio.wait([t for t in tasks if not t.done()], timeout=left,
                           return_when=asyncio.FIRST_COMPLETED)


async def lookup(key):
    artist, title = key
    c_artist, c_title = clean_artist(artist), clean_title(title)

    # Try several iTunes query shapes. Some catalogue entries are indexed
    # differently from the metadata exposed by Bluetooth (especially titles
    # containing parentheses).
    q1 = sanitize_query(f"{c_artist} {c_title}")
    base_title = re.sub(r"[\(\[].*?[\)\]]", " ", title)
    q2 = sanitize_query(f"{c_artist} {base_title}")
    # Title-only search is important: it lets iTunes find the track even when
    # the Bluetooth artist string differs from Apple's artist credit.
    q3 = sanitize_query(c_title)
    # Raw search is the final form, preserving punctuation and credits.
    q4 = f"{artist} {title}".strip()
    queries = [q for q in dict.fromkeys((q1, q2, q3, q4)) if q]

    # The first iTunes search finds most songs. If it has no art, or is slow,
    # all the other searches start together. The list is in order of preference.
    apple = [asyncio.create_task(search_itunes(queries[0], key))]
    tasks = list(apple)
    try:
        await asyncio.wait(apple, timeout=HEAD_START)
        if not (apple[0].done() and apple[0].result()[0].get("art")):
            apple += [asyncio.create_task(search_itunes(q, key)) for q in queries[1:]]
            tasks = apple + [asyncio.create_task(search_fallback(name, find, key))
                             for name, find in FALLBACKS]
        found = await first_art(tasks)
        errors = any(t.done() and t.result()[1] for t in apple)
    finally:
        for t in tasks:
            t.cancel()

    pending.discard(key)
    # Do not store "not found" when iTunes failed: the next track signal tries again
    if found or not errors:
        if len(lookups) > 200:
            lookups.pop(next(iter(lookups)))
        lookups[key] = found
    render()


def track_key(f):
    return (f.get("artist", "").strip().lower(), f.get("title", "").strip().lower())

async def safe_lookup(key):
    try:
        await lookup(key)
    except Exception:
        import traceback
        traceback.print_exc()
        pending.discard(key)
        render()

def want_lookup(key):
    # Allow lookup if at least the title exists (even if artist was omitted)
    # and is not the text that a phone sends when it has no track information.
    if key[1] not in NO_INFO and key not in lookups and key not in pending:
        pending.add(key)
        asyncio.create_task(safe_lookup(key))


# ---- player and display state ----

def device_of(path):
    m = DEVICE.match(path or "")
    return m.group(1) if m else None


def live_position(f):
    """Position now. BlueZ sends no updates during a song, so add the time that has passed."""
    pos = f.get("position", 0)
    if f.get("status") == "playing":
        pos += int((time.monotonic() - f["at"]) * 1000)
    return pos


def refresh():
    new = dict(IDLE, name=adapter)
    if devs:
        dev = device_of(active)
        if dev not in devs:
            dev = next(iter(devs))
        new.update(connected=True, device=devs[dev])
        if active in players and device_of(active) == dev:
            f = players[active]
            new.update({k: v for k, v in f.items() if k not in ("stale", "at")})
            new["position"] = live_position(f)
            key = track_key(f)
            meta = lookups.get(key, {})
            new["art_done"] = key not in pending  # False while the lookup runs
            if f.get("stale") or not f.get("duration"):
                new["duration"] = meta.get("duration", 0)
            if not f.get("album"):
                new["album"] = meta.get("album", "")
            new.update(art=meta.get("art", ""), art_small=meta.get("art_small", ""))
    state.clear()
    state.update(new)


def render():
    refresh()
    push()


def update_player(path, props):
    f = players.setdefault(path, {})
    old_key = track_key(f)
    # Save the live position before the status changes: a pause stops the count here
    f["position"], f["at"] = live_position(f), time.monotonic()
    new = player(props)
    # The position comes once a second from an iPhone. Do not let small errors move the bar.
    if set(new) == {"position"} and f.get("status") == "playing" \
            and abs(new["position"] - f["position"]) < JITTER:
        return
    f.update(new)
    if "Track" in props:
        key = track_key(f)
        h = hist.setdefault(path, dict(key=None, cur=0, prev=0))
        if key != h["key"]:                # a new song: the old duration moves to "prev"
            h["key"], h["prev"] = key, h["cur"]
        h["cur"] = f["duration"]
        # The same duration to the millisecond as the song before: BlueZ kept the old value
        f["stale"] = bool(f["duration"]) and f["duration"] == h["prev"]
        # BlueZ can send Track again for the same song. Go to 0 only for a new song or a repeat.
        ended = not f["stale"] and 0 < f["duration"] <= f["position"]
        if "position" not in new and (key != old_key or ended):
            f["position"] = 0
        hints[key] = f.get("album", "")
        want_lookup(key)


def in_use(path):
    """False for a player that the phone replaced. BlueZ can leave its status on "playing"."""
    cur = current.get(device_of(path))
    return cur not in players or cur == path


def choose_active():
    global active
    usable = [p for p in players if in_use(p)]
    playing = [p for p in usable if players[p].get("status") == "playing"]
    if active not in usable or (active not in playing and playing):
        active = playing[0] if playing else next(iter(usable), None)


def on_player(path, props):
    global active, player_signals
    player_signals += 1
    update_player(path, props)
    if players[path].get("status") == "playing" and in_use(path):
        active = path
    else:
        choose_active()


def on_control(path, props):
    """The phone changed to a different player."""
    global player_signals
    if "Player" in props:
        player_signals += 1
        current[path] = props["Player"].value
        choose_active()


def details_missing(dev):
    """True if BlueZ has no player for the device, or a player that plays with no title."""
    mine = [f for p, f in players.items() if device_of(p) == dev and in_use(p)]
    return not mine or any(f.get("status") == "playing" and not f.get("title") for f in mine)


async def repair(bus, dev):
    """Connect the track details channel (AVRCP) again if it gives nothing. Audio uses a
    different channel (A2DP), so music can play while this one is missing."""
    async def call(member):
        reply = await bus.call(Message(
            destination="org.bluez", path=dev, interface="org.bluez.Device1",
            member=member, signature="s", body=[AVRCP_TARGET]))
        failed = reply.message_type == MessageType.ERROR
        print(f"{dev}: {member} AVRCP: {reply.body if failed else 'ok'}", flush=True)

    tries = missing = 0
    while tries < REPAIR_TRIES:
        await asyncio.sleep(REPAIR_WAIT)
        missing = missing + 1 if details_missing(dev) else 0
        if missing < 2:  # a new connection or a new song can need some seconds
            continue
        print(f"{dev}: no track details, repair {tries + 1}", flush=True)
        if tries:        # a simple connect did not help: close the channel first
            await call("DisconnectProfile")
            await asyncio.sleep(1)
        await call("ConnectProfile")
        tries, missing = tries + 1, 0


async def scan(bus):
    global adapter
    for _ in range(5):
        before = player_signals
        reply = await bus.call(Message(
            destination="org.bluez", path="/",
            interface="org.freedesktop.DBus.ObjectManager",
            member="GetManagedObjects"))
        if before == player_signals:
            break  # else a track signal came during the call: this data can be old
    name, found, found_players, found_current, repairable = "", {}, {}, {}, set()
    for path, ifaces in reply.body[0].items():
        if "org.bluez.Adapter1" in ifaces:
            name = ifaces["org.bluez.Adapter1"]["Alias"].value
        dev = ifaces.get("org.bluez.Device1")
        if dev and dev["Connected"].value:
            uuids = dev["UUIDs"].value if "UUIDs" in dev else []
            if A2DP_SOURCE in uuids:
                found[path] = dev["Alias"].value
                if AVRCP_TARGET in uuids:
                    repairable.add(path)
        control = ifaces.get("org.bluez.MediaControl1", {})
        if "Player" in control:
            found_current[path] = control["Player"].value
        if "org.bluez.MediaPlayer1" in ifaces:
            found_players[path] = ifaces["org.bluez.MediaPlayer1"]
    adapter = name
    devs.clear()
    devs.update(found)
    current.clear()
    current.update(found_current)
    players.clear()
    for path, props in found_players.items():
        update_player(path, props)
    for path in [p for p in hist if p not in players]:
        del hist[path]
    choose_active()
    for dev in [d for d in repairs if d not in devs]:
        repairs.pop(dev).cancel()
    for dev in repairable - repairs.keys():
        repairs[dev] = asyncio.create_task(repair(bus, dev))
    render()


def levels(chunk, y):
    """Return (loudness list, bass list, filter state) for one chunk. Values are 0 to 1."""
    s = array.array("h")
    s.frombytes(chunk)
    loud, bass = [], []
    for i in range(0, len(s), STEP):
        part = s[i:i + STEP]
        total = low = 0.0
        for x in part:
            y += 0.0625 * (x - y)  # low-pass filter, about 230 Hz
            total += x * x
            low += y * y
        n = len(part)
        loud.append(round((total / n) ** 0.5 / 32768, 4))
        bass.append(round((low / n) ** 0.5 / 32768, 4))
    return loud, bass, y


async def capture():
    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                *CAPTURE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
        except FileNotFoundError:
            print(f"{CAPTURE[0]} not found: no audio levels", flush=True)
            return
        y = 0.0
        try:
            while True:
                chunk = await proc.stdout.readexactly(CHUNK)
                if clients:
                    loud, bass, y = levels(chunk, y)
                    push("levels", dict(l=loud, b=bass))
        except asyncio.IncompleteReadError:
            pass
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
        await asyncio.sleep(3)


async def art_proxy(request):
    url = request.query.get("u", "")
    if not ART_HOST.match(url):
        raise web.HTTPBadRequest()
    if url not in art_cache:
        async with ClientSession(timeout=ClientTimeout(total=8)) as http:
            async with http.get(url) as r:
                if r.status != 200 or (r.content_length or 0) > ART_MAX:
                    raise web.HTTPNotFound()
                body = await r.read()
                ctype = r.headers.get("Content-Type", "image/jpeg")
        if len(art_cache) >= 30:
            art_cache.pop(next(iter(art_cache)))
        art_cache[url] = (ctype, body)
    ctype, body = art_cache[url]
    return web.Response(body=body, headers={
        "Content-Type": ctype, "Cache-Control": "no-store"})


async def index(request):
    # no-cache: without it, the browser can show an old page after an update
    return web.FileResponse(Path(__file__).parent / "index.html",
                            headers={"Cache-Control": "no-cache"})


async def events(request):
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    q = asyncio.Queue()
    clients.add(q)
    refresh()  # a page that loads now needs the position now
    q.put_nowait(("state", json.dumps(state)))
    try:
        while True:
            name, data = await q.get()
            await resp.write(f"event: {name}\ndata: {data}\n\n".encode())
    finally:
        clients.discard(q)
    return resp


async def main():
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    await bus.call(Message(
        destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
        interface="org.freedesktop.DBus", member="AddMatch", signature="s",
        body=["type='signal',sender='org.bluez'"]))

    def on_signal(msg):
        if msg.message_type != MessageType.SIGNAL:
            return
        if msg.member == "PropertiesChanged":
            iface, changed, _ = msg.body
            if iface == "org.bluez.MediaPlayer1":
                on_player(msg.path, changed)
                render()
            elif iface == "org.bluez.MediaControl1":
                on_control(msg.path, changed)
                render()
            elif iface == "org.bluez.Device1" and "Connected" in changed:
                asyncio.create_task(scan(bus))
        elif msg.member in ("InterfacesAdded", "InterfacesRemoved"):
            asyncio.create_task(scan(bus))

    bus.add_message_handler(on_signal)

    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/events", events),
                    web.get("/art", art_proxy)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await scan(bus)
    levels_task = asyncio.create_task(capture())  # keep a reference
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())