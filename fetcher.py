#!/usr/bin/env python3
"""Fetcher IG/Threads untuk RTmbot: deteksi dari GitHub Actions, antrean di Mongo.

Satu request ringan per target per siklus (dipicu cron-job tiap 5 menit).
Bot di Railway hanya membaca antrean; IP Railway berhenti menembak IG/Threads.
Secret hanya dari environment (Actions secrets): MONGO_URI, IG_SESSION_ID (opsional).
"""
import html as html_lib
import json
import os
import random
import re
import sys
import time
from html.parser import HTMLParser

PUBLISH_WINDOW_SEC = 7200  # toleransi hingga 2 jam agar retry breaker tidak membuang post baru
IG_FETCH_INTERVAL_SEC = 300  # IG maksimal 1 request per 5 menit per akun
RESET_CUTOFF_GRACE_SEC = 1800  # pasca !resetcache: maksimal 30 menit terakhir
DB_NAME = "reSwan"

# Threads dua jalur bergantian antar-siklus (bukan berurutan dalam satu siklus,
# itu menambah tekanan pemicu 429): satu request per target per siklus,
# breaker terpisah per jalur. Jalur .net memakai nama breaker lama.
THREADS_LANES = (
    {"lane": "threads_fetcher", "label": "threads.net crawler",
     "url": "https://www.threads.net/@{ident}",
     "headers": {"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
                 "Accept": "text/html,application/xhtml+xml",
                 "Accept-Language": "en-US,en;q=0.9"}},
    {"lane": "threads_fetcher_com", "label": "threads.com browser",
     "url": "https://www.threads.com/@{ident}",
     "headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
                 "Accept": "text/html,application/xhtml+xml",
                 "Accept-Language": "en-US,en;q=0.9",
                 "Referer": "https://www.threads.com/"}},
)


def threads_lane_for_cycle(cycle):
    """Jalur Threads untuk siklus ini; bergantian tiap siklus."""
    return THREADS_LANES[int(cycle or 0) % len(THREADS_LANES)]


# ---------- fungsi murni (diuji --self-test) ----------
def is_too_old(ts, now=None):
    try:
        val = float(ts or 0)
    except (TypeError, ValueError):
        return False
    return val > 0 and ((now if now is not None else time.time()) - val) > PUBLISH_WINDOW_SEC


def breaker_next(doc, now=None):
    """3x 429 beruntun -> tutup 15, lalu 30, lalu 60 menit (jitter +-20%)."""
    now = now if now is not None else time.time()
    failures = int((doc or {}).get("failures") or 0) + 1
    step = int((doc or {}).get("step") or 0)
    open_until = float((doc or {}).get("open_until") or 0)
    if failures >= 3:
        delay = (900.0, 1800.0, 3600.0)[min(step, 2)] * random.uniform(0.8, 1.2)
        open_until = max(open_until, now + delay)
        step = min(step + 1, 2)
        failures = 0
    return {"failures": failures, "step": step, "open_until": open_until, "last_429_at": now}


class _Meta(HTMLParser):
    def __init__(self, targets):
        super().__init__(convert_charrefs=True)
        self.targets, self.values = targets, {}

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "meta":
            return
        a = {k.lower(): (v or "") for k, v in attrs if k}
        key = (a.get("property") or a.get("name") or "").strip().lower()
        if key in self.targets and a.get("content") and key not in self.values:
            self.values[key] = html_lib.unescape(a["content"].strip())


def extract_meta(html_text, *props):
    if not html_text:
        return ""
    head = html_text[: html_text.find("</head>") + 7] if "</head>" in html_text else html_text[:131072]
    p = _Meta({x.lower() for x in props})
    try:
        p.feed(head[:131072])
    except Exception:
        pass
    for prop in props:
        if p.values.get(prop.lower()):
            return p.values[prop.lower()]
    return ""


def ig_username_from_og(title, desc):
    for text in (title or "", desc or ""):
        m = re.search(r"\(@([A-Za-z0-9_.-]+)\)", text)
        if m:
            return m.group(1).lower()
    for text in (desc or "", title or ""):
        m = re.search(r"-\s*([A-Za-z0-9_.-]+)\s+on\s+(?:Instagram|January|February|March|April|May|June|July|August|September|October|November|December)", text)
        if m:
            return m.group(1).lower()
        m = re.search(r"^([A-Za-z0-9_.-]+)\s+on Instagram", text)
        if m:
            return m.group(1).lower()
    return ""


def is_before_reset_cutoff(ts, reset_at, grace_sec=RESET_CUTOFF_GRACE_SEC):
    if not reset_at or float(reset_at) <= 0:
        return False
    try:
        val = float(ts or 0)
    except (TypeError, ValueError):
        return False
    return val > 0 and val < (float(reset_at) - grace_sec)


def clean_caption(desc):
    desc = html_lib.unescape(str(desc or "")).strip()
    m = re.search(r':\s*"(.*)"\s*\.?\s*$', desc, re.DOTALL)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return desc


def parse_ig_embed(html_text, clean_user):
    """Postingan dari halaman /{user}/embed/ (graphql_media), sama seperti parser bot."""
    posts, seen = [], set()
    decoder = json.JSONDecoder()

    def collect(obj, out):
        if isinstance(obj, str) and "graphql_media" in obj:
            try:
                collect(json.loads(obj), out)
            except Exception:
                pass
        elif isinstance(obj, dict):
            if isinstance(obj.get("graphql_media"), list):
                out.extend(obj["graphql_media"])
            for v in obj.values():
                collect(v, out)
        elif isinstance(obj, list):
            for it in obj:
                collect(it, out)

    entries = []
    for scr in re.findall(r"<script[^>]*>(.*?)</script>", html_text or "", re.DOTALL):
        if "graphql_media" not in scr or "s.handle(" not in scr:
            continue
        try:
            payload, _ = decoder.raw_decode(scr[scr.find("s.handle(") + 9:])
            collect(payload, entries)
        except Exception:
            pass
    for entry in entries:
        sm = entry.get("shortcode_media") if isinstance(entry, dict) and isinstance(entry.get("shortcode_media"), dict) else entry
        if not isinstance(sm, dict):
            continue
        code = sm.get("shortcode") or sm.get("code")
        if not code or code in seen:
            continue
        seen.add(code)
        owner = sm.get("owner") if isinstance(sm.get("owner"), dict) else {}
        username = owner.get("username") or clean_user
        cap_edges = (sm.get("edge_media_to_caption") or {}).get("edges") or []
        caption = ""
        if cap_edges and isinstance(cap_edges[0], dict):
            caption = (cap_edges[0].get("node") or {}).get("text", "")
        if not caption and isinstance(sm.get("caption"), dict):
            caption = sm["caption"].get("text", "")
        is_video = bool(sm.get("is_video") or sm.get("__typename") == "GraphVideo")
        posts.append({
            "video_id": f"ig_{code}", "shortcode": code,
            "title": html_lib.unescape(caption) or ("Reels Baru" if is_video else "Postingan Baru"),
            "creator": username,
            "url": f"https://www.instagram.com/reel/{code}/" if is_video else f"https://www.instagram.com/p/{code}/",
            "thumbnail": sm.get("display_url") or sm.get("display_uri"),
            "video_url": sm.get("video_url"),
            "description": html_lib.unescape(caption or ""),
            "timestamp": int(sm.get("taken_at_timestamp") or sm.get("taken_at") or 0),
            "is_live": False, "is_story": False, "is_reel": is_video,
        })
    posts.sort(key=lambda x: x.get("timestamp") or 0, reverse=True)
    return posts


def parse_threads_posts(html_text, default_user):
    posts, seen = [], set()

    def find(obj, out):
        if isinstance(obj, dict):
            if isinstance(obj.get("post"), dict) and ("pk" in obj["post"] or "code" in obj["post"]):
                out.append(obj["post"])
            for v in obj.values():
                find(v, out)
        elif isinstance(obj, list):
            for it in obj:
                find(it, out)

    for m in re.findall(r'<script type="application/json"[^>]*data-sjs[^>]*>(.*?)</script>', html_text or "", re.DOTALL):
        if "thread_items" not in m and '"post"' not in m:
            continue
        try:
            raw = []
            find(json.loads(m), raw)
        except Exception:
            continue
        for p in raw:
            code = p.get("code")
            if not code or code in seen:
                continue
            seen.add(code)
            user = p.get("user") if isinstance(p.get("user"), dict) else {}
            author = user.get("username") or default_user
            if default_user and author.lower() != default_user.lower():
                continue
            cap = p.get("caption") if isinstance(p.get("caption"), dict) else {}
            txt = html_lib.unescape(cap.get("text", "") if cap else "")
            imgs = (p.get("image_versions2") or {}).get("candidates") or []
            vids = p.get("video_versions") or []
            media_url = imgs[0].get("url") if imgs else None
            info = p.get("text_post_app_info") or {}
            posts.append({
                "video_id": f"threads_{code}", "code": code,
                "url": f"https://www.threads.net/@{author}/post/{code}",
                "creator": author, "username": author,
                "avatar_url": user.get("profile_pic_url"),
                "description": txt, "title": f"Threads Baru dari @{author}",
                "timestamp": int(p.get("taken_at") or 0),
                "thumbnail": media_url or user.get("profile_pic_url"),
                "media_url": media_url, "media_list": [],
                "video_url": vids[0].get("url") if vids else None,
                "likes_str": f"{int(p.get('like_count') or 0):,}",
                "replies_str": f"{int(info.get('direct_reply_count') or p.get('reply_count') or 0):,}",
                "platform": "threads", "is_live": False, "is_story": False,
            })
    posts.sort(key=lambda x: x.get("timestamp") or 0, reverse=True)
    return posts


# ---------- Mongo ----------
class Store:
    def __init__(self, uri):
        import pymongo
        self.db = pymongo.MongoClient(uri, serverSelectionTimeoutMS=15000)[DB_NAME]
        self.config = self.db["social_checker_config"]
        self.cache = self.db["social_checker_cache"]
        self.queue = self.db["social_post_queue"]
        self.meta = self.db["social_meta_cache"]
        self.breakers = self.db["social_circuit_breakers"]
        self.state = self.db["social_fetcher_state"]

    def targets(self):
        doc = self.config.find_one({"_id": "social_checker_config"}) or {}
        data = doc.get("data") or {}
        return [t for t in data.get("targets", [])
                if t.get("enabled", True) and t.get("platform") in ("instagram", "threads")]

    def cache_state(self):
        doc = self.cache.find_one({"_id": "social_checker_cache"}) or {}
        data = doc.get("data") or {}
        reset_at = float(data.get("cache_reset_at") or 0) if isinstance(data.get("cache_reset_at"), (int, float)) else 0.0
        return set(data.get("posted_ids", [])), reset_at

    def posted_ids(self):
        posted, _ = self.cache_state()
        return posted

    def should_fetch_ig(self, ident, now=None, min_interval=IG_FETCH_INTERVAL_SEC):
        now = now if now is not None else time.time()
        doc = self.state.find_one({"_id": f"ig_last:{ident}"}) or {}
        last_at = float(doc.get("last_fetch_at") or 0)
        return (now - last_at) >= min_interval

    def mark_ig_fetch(self, ident, now=None):
        now = now if now is not None else time.time()
        self.state.replace_one(
            {"_id": f"ig_last:{ident}"},
            {"_id": f"ig_last:{ident}", "last_fetch_at": now},
            upsert=True,
        )

    def mark_posted(self, vid):
        self.cache.update_one(
            {"_id": "social_checker_cache"},
            {"$push": {"data.posted_ids": {"$each": [vid], "$slice": -1000}}}, upsert=True)

    def breaker_open(self, lane):
        doc = self.breakers.find_one({"_id": lane}) or {}
        return float(doc.get("open_until") or 0) > time.time()

    def record_429(self, lane):
        doc = self.breakers.find_one({"_id": lane}) or {}
        nxt = breaker_next(doc)
        self.breakers.replace_one({"_id": lane}, {"_id": lane, **nxt}, upsert=True)
        if nxt["open_until"] > time.time():
            print(f"[fetcher] breaker {lane} terbuka sampai epoch {int(nxt['open_until'])}")

    def record_success(self, lane):
        self.breakers.replace_one(
            {"_id": lane},
            {"_id": lane, "failures": 0, "step": 0, "open_until": 0, "last_ok_at": time.time()},
            upsert=True)

    def meta_get(self, key):
        doc = self.meta.find_one({"_id": key}) or {}
        if float(doc.get("expires_at") or 0) > time.time() and isinstance(doc.get("meta"), dict):
            return doc["meta"]
        return None

    def negative_until(self, key):
        doc = self.meta.find_one({"_id": key}) or {}
        until = float(doc.get("negative_until") or 0)
        return until if until > time.time() else 0

    def meta_put(self, key, meta):
        self.meta.replace_one({"_id": key}, {
            "_id": key, "meta": meta, "expires_at": time.time() + 7 * 24 * 3600,
            "negative_until": 0}, upsert=True)

    def negative_put(self, key, minutes=45):
        self.meta.replace_one({"_id": key}, {
            "_id": key, "meta": None, "expires_at": 0,
            "negative_until": time.time() + minutes * 60}, upsert=True)

    def enqueue(self, target, content):
        doc_id = f"{target['platform']}:{content['video_id']}:{target.get('id') or target.get('target_channel_id')}"
        res = self.queue.update_one({"_id": doc_id}, {"$setOnInsert": {
            "_id": doc_id, "platform": target["platform"], "video_id": content["video_id"],
            "target": target, "content": content, "status": "pending", "attempts": 0,
            "next_retry_at": 0, "detected_at": time.time()}}, upsert=True)
        return bool(res.upserted_id)

    def next_threads_cycle(self):
        """Nomor siklus Threads berikutnya (persisten, untuk giliran jalur)."""
        import pymongo
        doc = self.state.find_one_and_update(
            {"_id": "threads_lane"}, {"$inc": {"cycle": 1}},
            upsert=True, return_document=pymongo.ReturnDocument.AFTER) or {}
        return int(doc.get("cycle") or 1) - 1

    def heartbeat(self, note):
        self.state.replace_one({"_id": "heartbeat"}, {
            "_id": "heartbeat", "last_run_at": time.time(), "note": note}, upsert=True)


# ---------- fetch ----------
def http_get(url, headers):
    """Satu request. Return (status, text, final_url)."""
    try:
        from curl_cffi import requests as cffi
        sess = cffi.Session(impersonate="chrome")
        try:
            session_id = os.getenv("IG_SESSION_ID")
            if session_id and "instagram.com" in url:
                sess.cookies.set("sessionid", session_id, domain=".instagram.com")
            r = sess.get(url, headers=headers, timeout=12, allow_redirects=True)
            return r.status_code, r.text, str(r.url)
        finally:
            sess.close()
    except ImportError:
        import urllib.request
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                return resp.status, resp.read().decode("utf-8", "replace"), resp.url
        except Exception as e:
            return getattr(e, "code", 0) or 0, "", url


def ytdlp_video_url(store, url):
    """Sekali coba, format dibatasi <=10MB; hasil video_url atau None."""
    if store.breaker_open("ytdlp"):
        return None
    try:
        import yt_dlp
        opts = {"quiet": True, "skip_download": True, "no_warnings": True,
                "format": "b[ext=mp4][filesize<=10485760]/b[filesize<=10485760]/b[ext=mp4]/b"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        store.record_success("ytdlp")
        if info.get("ext") == "mp4" or info.get("vcodec") not in (None, "none"):
            return info.get("url")
        for fmt in reversed(info.get("formats") or []):
            if fmt.get("ext") == "mp4" and fmt.get("url"):
                return fmt["url"]
    except Exception as e:
        if "429" in str(e) or "Too Many Requests" in str(e):
            store.record_429("ytdlp")
    return None


def process_target_group(store, platform, ident, group_targets, posted, reset_at=0.0, threads_cycle=0):
    if not ident or not group_targets:
        return 0
    lane, lane_label = "ig_fetcher", ""
    if platform == "threads":
        chosen = threads_lane_for_cycle(threads_cycle)
        other = threads_lane_for_cycle(threads_cycle + 1)
        picked = chosen if not store.breaker_open(chosen["lane"]) else other
        lane, lane_label = picked["lane"], f" [{picked['label']}]"
    if store.breaker_open(lane):
        print(f"[fetcher] {platform} @{ident}{lane_label}: breaker terbuka, dilewati")
        return 0
    if platform == "instagram":
        if not store.should_fetch_ig(ident):
            print(f"[fetcher] instagram @{ident}: belum 5 menit sejak cek terakhir, dilewati")
            return 0
        store.mark_ig_fetch(ident)
        status, text, _ = http_get(
            f"https://www.instagram.com/{ident}/embed/",
            {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
             "Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.instagram.com/"})
    else:
        status, text, _ = http_get(picked["url"].format(ident=ident), picked["headers"])
    if status == 429:
        store.record_429(lane)
        print(f"[fetcher] {platform} @{ident}{lane_label}: HTTP 429, berhenti untuk jalur ini")
        return -1
    if status != 200 or not text:
        print(f"[fetcher] {platform} @{ident}{lane_label}: HTTP {status}")
        return 0
    posts = parse_ig_embed(text, ident) if platform == "instagram" else parse_threads_posts(text, ident)
    if not posts and platform == "threads":
        desc = extract_meta(text, "og:description", "description")
        og_url = extract_meta(text, "og:url")
        m = re.search(r"/(?:post|t)/([A-Za-z0-9_-]+)", og_url or "")
        if desc and m:
            posts = [{"video_id": f"threads_{m.group(1)}", "code": m.group(1), "url": og_url,
                      "creator": ident, "username": ident, "description": clean_caption(desc),
                      "title": f"Threads Baru dari @{ident}", "timestamp": 0,
                      "thumbnail": extract_meta(text, "og:image") or None,
                      "media_url": None, "media_list": [], "platform": "threads",
                      "is_live": False, "is_story": False, "likes_str": "0", "replies_str": "0"}]
    if posts:
        store.record_success(lane)
    else:
        # HTTP 200 kosong (login wall/halaman generik) bukan bukti jalur sehat: breaker tidak di-reset.
        print(f"[fetcher] {platform} @{ident}{lane_label}: HTTP 200 kosong, breaker tidak di-reset")
    queued = 0
    enqueued_keys = set()
    for post in posts[:3]:
        vid = post["video_id"]
        if vid in posted:
            continue
        post_ts = post.get("timestamp")
        if is_too_old(post_ts) or is_before_reset_cutoff(post_ts, reset_at):
            store.mark_posted(vid)  # dicatat lewat, tidak diterbitkan
            posted.add(vid)
            continue
        key = f"ig:{post['shortcode']}" if platform == "instagram" else f"threads:{post['code']}"
        cached = store.meta_get(key)
        if cached:
            post = {**cached, **{k: v for k, v in post.items() if v not in (None, "", 0)}}
        elif platform == "instagram" and post.get("is_reel") and not post.get("video_url") \
                and not store.negative_until(key):
            video_url = ytdlp_video_url(store, post["url"])
            if video_url:
                post["video_url"] = video_url
            else:
                store.negative_put(key, 45)
        for target in group_targets:
            t_key = (str(target.get("id") or target.get("target_channel_id") or ""), vid)
            if t_key in enqueued_keys:
                continue
            if store.enqueue(target, post):
                store.meta_put(key, post)
                queued += 1
                enqueued_keys.add(t_key)
                print(f"[fetcher] antre {platform} @{ident}{lane_label} {vid} -> ch={target.get('target_channel_id')}")
    return queued


def process_target(store, target, posted, threads_cycle=0):
    ident = str(target.get("identifier") or "").lstrip("@").strip().lower()
    return process_target_group(store, target["platform"], ident, [target], posted, 0.0, threads_cycle)


def main():
    if "--self-test" in sys.argv:
        return self_test()
    uri = os.getenv("MONGO_URI") or os.getenv("MONGODB_URI")
    if not uri:
        print("[fetcher] MONGO_URI belum diset di Actions secrets")
        return 2
    store = Store(uri)
    targets = store.targets()
    posted, reset_at = store.cache_state()
    threads_cycle = store.next_threads_cycle() if any(
        t["platform"] == "threads" for t in targets) else 0

    grouped = {}
    for t in targets:
        ident = str(t.get("identifier") or "").lstrip("@").strip().lower()
        if not ident:
            continue
        grouped.setdefault((t["platform"], ident), []).append(t)
    group_items = list(grouped.items())
    random.shuffle(group_items)  # stagger urutan antar siklus

    total, stopped = 0, set()
    for i, ((platform, ident), group_targets) in enumerate(group_items):
        if platform in stopped:
            continue
        if i:
            time.sleep(random.uniform(2.0, 4.0))
        try:
            res = process_target_group(store, platform, ident, group_targets, posted, reset_at, threads_cycle)
        except Exception as e:
            print(f"[fetcher] error {platform} {ident}: {type(e).__name__}")
            res = 0
        if res < 0:
            stopped.add(platform)
        else:
            total += res
    store.heartbeat(f"targets={len(targets)} groups={len(group_items)} queued={total}")
    print(f"[fetcher] selesai: {len(targets)} target ({len(group_items)} akun unik), {total} antre baru")
    return 0


def self_test():
    now = 1_700_000_000
    assert not is_too_old(now - PUBLISH_WINDOW_SEC, now) and is_too_old(now - PUBLISH_WINDOW_SEC - 1, now)
    assert not is_too_old(0, now)
    assert is_before_reset_cutoff(now - 1801, now) and not is_before_reset_cutoff(now - 1799, now)
    doc = {}
    for _ in range(3):
        doc = breaker_next(doc, now)
    assert doc["open_until"] > now + 700 and doc["failures"] == 0
    assert extract_meta('<meta property="og:title" content="A &quot;B&quot; &amp; C">', "og:title") == 'A "B" & C'
    assert ig_username_from_og("Nama (@user.name) • Instagram", "") == "user.name"
    assert ig_username_from_og("", '10 likes, 2 comments - budi_1 on January 1, 2026: "halo"') == "budi_1"
    assert clean_caption('10 likes - budi on January 1, 2026: "halo &amp; hai"') == "halo & hai"
    assert clean_caption('2,846 likes, 82 comments - rizwanfadilah.a.s on December 14, 2026: "kecintaan &amp; biar kita jadi kenangan &#064;manpaularo".') == "kecintaan & biar kita jadi kenangan @manpaularo"
    ig_html = '<script>s.handle({"x":"{\\"graphql_media\\":[{\\"shortcode_media\\":{\\"shortcode\\":\\"ABC123\\",\\"is_video\\":true,\\"taken_at_timestamp\\":%d,\\"display_url\\":\\"https://x/y.jpg\\",\\"owner\\":{\\"username\\":\\"budi\\"},\\"edge_media_to_caption\\":{\\"edges\\":[{\\"node\\":{\\"text\\":\\"halo\\"}}]}}}]}"})</script>' % now
    posts = parse_ig_embed(ig_html, "budi")
    assert posts and posts[0]["video_id"] == "ig_ABC123" and posts[0]["creator"] == "budi", posts
    th = '<script type="application/json" data-sjs>{"thread_items":[{"post":{"code":"XYZ","taken_at":%d,"user":{"username":"budi"},"caption":{"text":"hai &amp; halo"}}}]}</script>' % now
    posts = parse_threads_posts(th, "budi")
    assert posts and posts[0]["video_id"] == "threads_XYZ" and posts[0]["description"] == "hai & halo", posts
    # Dua jalur Threads bergantian antar-siklus, breaker terpisah.
    lane0, lane1 = threads_lane_for_cycle(0), threads_lane_for_cycle(1)
    assert lane0["label"] == "threads.net crawler" and "threads.net" in lane0["url"]
    assert lane1["label"] == "threads.com browser" and "threads.com" in lane1["url"]
    assert lane0["lane"] != lane1["lane"]
    assert threads_lane_for_cycle(2) is lane0 and threads_lane_for_cycle(3) is lane1
    assert "facebookexternalhit" in lane0["headers"]["User-Agent"]
    assert "Chrome" in lane1["headers"]["User-Agent"]
    print("SELF-TEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
