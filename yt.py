"""YouTube: официальный API через обычные запросы, без сторонних библиотек. Только чтение."""
import datetime as dt, html, json, re, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

DATA, AN = "https://www.googleapis.com/youtube/v3/", "https://youtubeanalytics.googleapis.com/v2/reports"


class NetVhoda(Exception): pass          # Google не принял сам вход: только тогда нужен новый


def _get(url, tok=None, body=None, pauzy=(2, 6)):
    r = urllib.request.Request(url, data=urllib.parse.urlencode(body).encode() if body else None, headers={"User-Agent": "Mozilla/5.0", **({"Authorization": "Bearer " + tok} if tok else {})})
    for p in (*pauzy, None):                                              # у Google бывают минутные сбои: пробуем ещё дважды
        try:
            with urllib.request.urlopen(r, timeout=25) as x: return x.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if p is None or not (e.code >= 500 or e.code == 429): raise
        except OSError:
            if p is None: raise
        time.sleep(p)


def vhod(t):
    """t — словарь с client_id, client_secret, refresh_token. Возвращает короткий ключ на час."""
    try: return json.loads(_get("https://oauth2.googleapis.com/token", body=dict(grant_type="refresh_token", client_id=t["client_id"], client_secret=t["client_secret"], refresh_token=t["refresh_token"])))["access_token"]
    except urllib.error.HTTPError as e:
        if e.code in (400, 401): raise NetVhoda from None
        raise


def api(tok, what, **p): return json.loads(_get(DATA + what + "?" + urllib.parse.urlencode(p), tok))
def an(tok, **p): return json.loads(_get(AN + "?" + urllib.parse.urlencode(dict(ids="channel==MINE", **p)), tok)).get("rows") or []
def unix(s): return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def sek(d):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    return sum(int(x or 0) * k for x, k in zip(m.groups(), (86400, 3600, 60, 1))) if m else 0


def kanal(tok, cid):
    """Подписчики, открытые ролики и то, что стоит в расписании."""
    ch = api(tok, "channels", part="statistics,contentDetails", id=cid)["items"][0]
    ids, pg = [], ""
    while True:
        r = api(tok, "playlistItems", part="contentDetails", playlistId=ch["contentDetails"]["relatedPlaylists"]["uploads"], maxResults=50, **({"pageToken": pg} if pg else {}))
        ids += [i["contentDetails"]["videoId"] for i in r["items"]]; pg = r.get("nextPageToken")
        if not pg: break
    vids, plan = [], []
    for i in range(0, len(ids), 50):
        for v in api(tok, "videos", part="snippet,contentDetails,status,statistics", id=",".join(ids[i:i + 50]))["items"]:
            if v["status"].get("publishAt"): plan.append(dict(t=unix(v["status"]["publishAt"]), id=v["id"], name=v["snippet"]["title"], pf=["yt"]))
            if v["status"]["privacyStatus"] != "public": continue
            s = v.get("statistics", {}); n = lambda k: int(s[k]) if k in s else None
            sec = sek(v["contentDetails"]["duration"])
            vids.append(dict(id=v["id"], title=v["snippet"]["title"], pub=unix(v["snippet"]["publishedAt"]), sec=sec, views=n("viewCount"), likes=n("likeCount"),
                             comments=n("commentCount"), url=f"https://www.youtube.com/{'shorts/' if sec <= 180 else 'watch?v='}{v['id']}"))
    return dict(subs=int(ch["statistics"].get("subscriberCount", 0)), videos=vids, plan=plan)


def lenta(cid):
    """Без входа: последние 15 роликов, просмотры и лайки."""
    out = []
    for e in re.findall(r"<entry>(.*?)</entry>", _get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"), re.S):
        g = lambda p: (re.search(p, e, re.S) or [None, None])[1]
        out.append(dict(id=g(r"<yt:videoId>(.*?)<"), title=html.unescape(g(r"<title>(.*?)</title>")), pub=unix(g(r"<published>(.*?)<")), sec=None, views=int(g(r'views="(\d+)"')),
                        likes=int(g(r'starRating count="(\d+)"') or 0), comments=None, lenta=True, url=g(r'<link rel="alternate" href="(.*?)"')))
    return dict(subs=None, videos=out)


def svoy(tok): return ((api(tok, "channels", part="id", mine="true").get("items") or [{}])[0]).get("id")


def krivaya(rows, sec):
    """rows: [доля ролика, доля зрителей]. Удержание на 3-й секунде, в конце и три самых резких ухода."""
    pts = [(x[0] * sec, x[1]) for x in rows]
    if not pts: return {}
    win = max(2, round(sec / 15))

    def ost(t):
        for a, b in zip(pts, pts[1:]):
            if a[0] <= t <= b[0]: return a[1] + (b[1] - a[1]) * ((t - a[0]) / ((b[0] - a[0]) or 1))
        return pts[-1][1] if t > pts[-1][0] else pts[0][1]
    drops, used = [], []
    for d, t in sorted(((ost(t) - ost(t + win), t) for t in range(max(1, int(sec) - win + 1))), reverse=True):
        if d <= .02 or len(drops) == 3: break
        if all(abs(t - u) >= win for u in used): drops.append((t, d)); used.append(t)
    return dict(s3=round(min(pts, key=lambda p: abs(p[0] - 3))[1] * 100), end=round(pts[-1][1] * 100),
                drops=[f"{t}–{t + win} с: −{100 * d:.0f}%" for t, d in sorted(drops)], curve=[[round(t, 1), round(v * 100)] for t, v in pts][::2])


def podrobno(tok, vids):
    """Просмотры по дням и удержание. YouTube считает их с опозданием на 2–3 дня."""
    p = dict(startDate="2026-12-01", endDate=str(dt.date.today()))
    daily = [dict(zip(("t", "views", "engaged", "minutes", "gained", "lost"), x)) for x in
             an(tok, dimensions="day", sort="day", metrics="views,engagedViews,estimatedMinutesWatched,subscribersGained,subscribersLost", **p)]
    sec = {v["id"]: v["sec"] for v in vids}

    def one(x):
        i, views, avg, avgp, shares, gained = x
        d = dict(avg=avg, avgp=round(avgp), shares=shares, gained=gained)
        if views >= 100: d.update(krivaya(an(tok, startDate="2020-01-01", endDate=p["endDate"], metrics="audienceWatchRatio", dimensions="elapsedVideoTimeRatio", filters=f"video=={i}"), sec[i] or 1))
        return i, d
    rows = an(tok, dimensions="video", sort="-views", maxResults=200, metrics="views,averageViewDuration,averageViewPercentage,shares,subscribersGained", **p)
    with ThreadPoolExecutor(5) as ex: return daily, dict(ex.map(one, [x for x in rows if x[0] in sec]))


def vse(channels, tokens, deep):
    """channels: {ключ: id канала}, tokens: {ключ: словарь входа}. Нет входа или он устарел — лента без входа."""
    errs, last = [], threading.Lock()

    def one(key):
        cid, own = channels[key], tokens.get(key)
        for t in ([own] if own else list(tokens.values())[:1]):
            try:
                tok = vhod(t); x = kanal(tok, cid)
                for y in x["plan"]: y["ch"] = key
                if deep and own:
                    if svoy(tok) == cid: x["daily"], x["deep"] = podrobno(tok, x["videos"])
                    else:                                                 # удержание YouTube отдаёт только по каналу входа: чужое сюда не пишем
                        with last: errs.append((key, "вход сделан не в тот канал"))
                return key, x
            except Exception as e:
                with last: errs.append((key, "нужен новый вход в YouTube" if isinstance(e, NetVhoda) else type(e).__name__ + (f"-{e.code}" if getattr(e, "code", None) else "")))
        try: return key, lenta(cid)
        except Exception as e:
            with last: errs.append((key, "лента: " + type(e).__name__))
            return key, None
    with ThreadPoolExecutor(4) as ex: res = dict(ex.map(one, channels))
    return dict(t=int(time.time()), err=errs, channels={k: v for k, v in res.items() if v})
