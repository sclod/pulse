"""Сбор и сводка статистики каналов. Только стандартная библиотека, Python 3.10+. Общий код для сервера и GitHub (sbor.py).

На сервере run.py собирает TikTok (открытые страницы встраивания, без входа, редкие запросы), принимает YouTube от домашнего
компьютера (data/inbox/yt.json) и отдаёт сырые числа сборщику на GitHub по секретному адресу /<секрет>/syroe.json.

python3 run.py            — сервер и сбор
python3 run.py odin       — один круг сбора и выход (проверка)
"""
import calendar, contextlib, hmac, json, os, random, re, secrets, socket, sqlite3, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("STATA_DATA", HERE / "data"))
PORT = int(os.environ.get("STATA_PORT", "8090"))
CFGDIR = Path(os.environ.get("STATA_CFG", HERE))
CFG = json.loads((CFGDIR / "config.json").read_text(encoding="utf-8"))
UA = {"User-Agent": "Mozilla/5.0 (compatible; own-stats-dashboard/1.0)", "Accept-Language": "ru", "Connection": "close"}
CYCLE = {"tt": 7200, "ig": 7200}     # как часто ходить, секунд
SERVER = ("tt",)                      # остальное собирает GitHub: оттуда не открывается только TikTok
PAUSE = 6 * 3600                      # пауза после отказа площадки
DAY = 86400

_gai = socket.getaddrinfo             # IPv6 с сервера наружу не работает
socket.getaddrinfo = lambda h, p, f=0, *a, **k: _gai(h, p, socket.AF_INET if h not in (None, "") else f, *a, **k)


# ---------- база ----------
@contextlib.contextmanager
def db():
    c = sqlite3.connect(DATA / "stata.db", timeout=20)
    try:
        yield c
        c.commit()
    finally:
        c.close()                     # with sqlite3.connect() сам соединение НЕ закрывает


def init():
    (DATA / "inbox").mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS vid(pf TEXT, id TEXT, ch TEXT, title TEXT, pub INT, sec INT, url TEXT, PRIMARY KEY(pf,id));
        CREATE TABLE IF NOT EXISTS vsnap(t INT, pf TEXT, id TEXT, views INT, likes INT, comments INT);
        CREATE INDEX IF NOT EXISTS i1 ON vsnap(pf,id,t);
        CREATE TABLE IF NOT EXISTS csnap(t INT, pf TEXT, ch TEXT, subs INT);
        CREATE INDEX IF NOT EXISTS i2 ON csnap(pf,ch,t);
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);""")


def kv(c, k, v=None):
    if v is None:
        r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else None
    c.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v, ensure_ascii=False)))


def save_video(c, t, pf, ch, v):
    c.execute("""INSERT INTO vid VALUES(?,?,?,?,?,?,?) ON CONFLICT(pf,id) DO UPDATE SET ch=excluded.ch,
        title=COALESCE(excluded.title,title), pub=COALESCE(excluded.pub,pub), sec=COALESCE(excluded.sec,sec), url=excluded.url""",
              (pf, v["id"], ch, v.get("title"), v.get("pub"), v.get("sec"), v["url"]))
    new = (v.get("views"), v.get("likes"), v.get("comments"))
    old = c.execute("SELECT views,likes,comments,t FROM vsnap WHERE pf=? AND id=? ORDER BY t DESC LIMIT 1", (pf, v["id"])).fetchone()
    if old and t <= old[3]: return                                          # пришло старее, чем уже есть
    if old and v.get("lenta") and None not in (new[0], old[0]) and new[0] < old[0]: new = old[:2] + (new[2],)   # лента YouTube отстаёт от API: назад не откатываем
    if old: old = old[:3]; new = tuple(n if n is not None else o for n, o in zip(new, old))   # площадка не дала число — держим прежнее
    if new != old: c.execute("INSERT INTO vsnap VALUES(?,?,?,?,?,?)", (t, pf, v["id"], *new))


def save_subs(c, t, pf, ch, n):
    if n is None: return
    old = c.execute("SELECT subs FROM csnap WHERE pf=? AND ch=? ORDER BY t DESC LIMIT 1", (pf, ch)).fetchone()
    if not old or old[0] != n: c.execute("INSERT INTO csnap VALUES(?,?,?,?)", (t, pf, ch, n))


# ---------- сбор ----------
class Otkaz(Exception): pass


def get(url, pauza=(5, 10)):
    for n in (1, 2):                      # связь сервера иногда рвётся (400, обрыв на середине): один повтор
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429): raise Otkaz(f"площадка отказала: {e.code}")
            if e.code == 404 or n == 2: raise
        except Exception:
            if n == 2: raise
        time.sleep(random.uniform(*pauza))


def parse_tt(html):
    m = re.search(r'<script id="__FRONTITY_CONNECT_STATE__"[^>]*>(.*?)</script>', html, re.S)
    if not m: raise ValueError("TikTok сменил страницу: нет блока данных")
    for v in json.loads(m.group(1))["source"]["data"].values():
        if isinstance(v, dict) and "userInfo" in v:
            u = v["userInfo"]
            if u.get("code") not in (None, 200): raise ValueError(f"TikTok: код {u.get('code')}")
            vids = [dict(id=x["id"], title=x.get("desc"), pub=int(x["id"]) >> 32, views=x.get("playCount"),   # дата зашита в номер ролика
                         url=f"https://www.tiktok.com/@{u['uniqueId']}/video/{x['id']}")
                    for x in v.get("videoList") or [] if not x.get("privateItem")]
            return dict(subs=u.get("followerCount"), likes=u.get("heartCount"), videos=vids)
    raise ValueError("TikTok сменил страницу: нет профиля")


def ig_context(html):
    m = re.search(r'"contextJSON":"((?:\\.|[^"\\])*)"', html)
    if not m: raise ValueError("Instagram сменил страницу: нет блока данных")
    return json.loads(json.loads('"' + m.group(1) + '"'))


def parse_ig(html):
    x = ig_context(html).get("context") or {}
    vids = []
    for g in x.get("graphql_media") or []:
        s = g["shortcode_media"]
        cap = (s.get("edge_media_to_caption") or {}).get("edges") or []
        vids.append(dict(id=s["shortcode"], title=cap[0]["node"]["text"] if cap else None, pub=s.get("taken_at_timestamp"),
                         likes=(s.get("edge_liked_by") or {}).get("count"), comments=(s.get("edge_media_to_comment") or {}).get("count"),
                         url=f"https://www.instagram.com/reel/{s['shortcode']}/"))
    return dict(subs=x.get("followers_count") or None, videos=vids)     # 0 = Instagram не показал, а не «ноль подписчиков»


def parse_ig_views(html):
    m = re.search(r'video_view_count\\*"\s*:\s*(\d+)', html)
    return int(m.group(1)) if m else None


IG = {}                               # ключи официального доступа Instagram: {канал: ключ}
META, VER = "https://graph.instagram.com/", "v27.0/"


def graph(put, pauza=(3, 6), ver=VER, **a):
    """Запрос к Meta. В тексте ошибки нет адреса: в адресе лежит ключ."""
    for n in (1, 2):
        try:
            with urllib.request.urlopen(META + ver + put + "?" + urllib.parse.urlencode(a), timeout=25) as x: return json.loads(x.read())
        except urllib.error.HTTPError as e:
            try: k = json.loads(e.read())["error"].get("code")
            except Exception: k = e.code
            if e.code < 500 or n == 2: raise ValueError("ключ Instagram больше не действует" if k == 190 else f"Meta ответила ошибкой {k}") from None
        except (OSError, ValueError):
            if n == 2: raise ValueError("Meta не ответила") from None
        time.sleep(random.uniform(*pauza))


def graph_prodlit(key): return graph("refresh_access_token", ver="", grant_type="ig_refresh_token", access_token=key)["access_token"]


def ig_kto(key):
    x = graph("me", fields="user_id,username,followers_count", access_token=key)
    return x["data"][0] if x.get("data") else x


def ig_api(key):
    """Точные цифры своего аккаунта: просмотры как в приложении, подписчики и подробности роликов."""
    me, vids, more = ig_kto(key), [], {}
    for m in graph(f"{me['user_id']}/media", fields="id,caption,media_type,permalink,timestamp,like_count,comments_count", limit=50, access_token=key).get("data") or []:
        i = m["permalink"].rstrip("/").split("/")[-1]                     # тот же короткий код, что и на странице: история общая
        q = {}
        if m.get("media_type") == "VIDEO":
            for metric in ("views,reach,saved,shares,ig_reels_avg_watch_time,reels_skip_rate", "views"):
                try: q = {x["name"]: x["values"][0]["value"] for x in graph(f"{m['id']}/insights", metric=metric, access_token=key).get("data") or [] if x.get("values")}; break
                except ValueError as e:
                    if "больше не" in str(e): raise
        vids.append(dict(id=i, title=m.get("caption"), pub=calendar.timegm(time.strptime(m["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")), views=q.get("views"),
                         likes=m.get("like_count"), comments=m.get("comments_count"), url=f"https://www.instagram.com/reel/{i}/"))
        w = {"reach": q.get("reach"), "saved": q.get("saved"), "shares": q.get("shares"),
             "avg": round(q["ig_reels_avg_watch_time"] / 1000, 1) if q.get("ig_reels_avg_watch_time") else None,          # Meta отдаёт миллисекунды
             "skip": round(q["reels_skip_rate"]) if q.get("reels_skip_rate") is not None else None}
        if any(x is not None for x in w.values()): more[i] = w
    return dict(subs=me.get("followers_count"), videos=vids, more=more)


def ig_vse_tochno(): return all(k in IG for k, x in CFG["channels"].items() if x.get("ig"))


def sbor(pf, pauza=(2, 6)):
    """Один круг по площадке. Возвращает текст ошибки или None."""
    errs, good, t, stop = [], [], int(time.time()), None
    zhdat = lambda: time.sleep(random.uniform(*pauza))
    for key, ch in CFG["channels"].items():
        user = ch.get(pf)
        if not user: continue
        try:
            if pf == "tt":
                d = parse_tt(get(f"https://www.tiktok.com/embed/@{user}"))
            elif key in IG:
                d = ig_api(IG[key])
            else:
                d = parse_ig(get(f"https://www.instagram.com/{user}/embed/"))
                with db() as c:
                    known = [r[0] for r in c.execute("SELECT id FROM vid WHERE pf='ig' AND ch=? ORDER BY pub DESC", (key,))]
                ids = [v["id"] for v in d["videos"]]
                byid = {v["id"]: v for v in d["videos"]}
                full = random.random() < 1 / 6                          # старые ролики — примерно два раза в сутки
                for i in list(dict.fromkeys(ids + known))[: None if full else 5]:
                    zhdat()
                    v = byid.setdefault(i, dict(id=i, url=f"https://www.instagram.com/reel/{i}/"))
                    v["views"] = parse_ig_views(get(f"https://www.instagram.com/reel/{i}/embed/captioned/"))
                d["videos"] = list(byid.values())
            with db() as c:
                if d.get("more") is not None:
                    toch = kv(c, "ig_tochno") or []
                    if key not in toch:                                     # прежние числа со страницы были занижены: без этого вышел бы ложный скачок
                        c.execute("DELETE FROM vsnap WHERE pf='ig' AND id IN (SELECT id FROM vid WHERE pf='ig' AND ch=?)", (key,))
                        kv(c, "ig_tochno", toch + [key])
                    kv(c, "deep", {**(kv(c, "deep") or {}), **d["more"]})
                save_subs(c, t, pf, key, d["subs"])
                if pf == "tt": kv(c, "hearts", {**(kv(c, "hearts") or {}), key: d["likes"]})   # лайки TikTok отдаёт только суммой по аккаунту
                for v in d["videos"]: save_video(c, t, pf, key, v)
            good.append(key)
        except Otkaz as e:
            errs.append(f"{ch['name']}: {e}"); stop = t + PAUSE; break                            # отказ — дальше не стучимся
        except Exception as e:
            errs.append(f"{ch['name']}: {str(e)[:120]}")
        zhdat()
    err = "; ".join(errs) or None
    with db() as c:
        st = kv(c, "status") or {}
        s = st.setdefault(pf, {})
        s["try"], s["err"], s["until"] = t, err, stop                     # until: пауза после отказа, помним и после перезапуска
        s["ch"] = {**(s.get("ch") or {}), **{k: t for k in good}}         # когда каждый канал отвечал последний раз
        s["ok"] = min((s["ch"].get(k, 0) for k, x in CFG["channels"].items() if x.get(pf)), default=t)
        kv(c, "status", st)
    return err


def priem_yt():
    f = DATA / "inbox" / "yt.json"
    if not f.exists(): return False
    try:
        d = json.loads(f.read_text(encoding="utf-8")); t = int(d["t"])
        with db() as c:
            st = kv(c, "status") or {}
            deep = kv(c, "deep") or {}; daily = kv(c, "daily") or {}
            for key, x in d["channels"].items():
                save_subs(c, t, "yt", key, x.get("subs"))
                for v in x["videos"]: save_video(c, t, "yt", key, v)
                deep.update(x.get("deep") or {})
                if x.get("daily"): daily[key] = x["daily"]
            kv(c, "deep", deep); kv(c, "daily", daily)
            if d.get("plan") is not None: kv(c, "plan", d["plan"])
            st["yt"] = {"ok": t, "try": t, "err": d.get("err")}
            kv(c, "status", st)
        f.replace(DATA / "inbox" / "yt.last.json")
        return True
    except Exception as e:
        print("yt.json не принят:", repr(e)[:200], flush=True)
        f.replace(DATA / "inbox" / "yt.bad.json")
        return False


# ---------- сводка ----------
def slova(s): return set(re.findall(r"[а-яa-z0-9]{4,}", re.sub(r"#\S+", "", (s or "").lower().replace("ё", "е"))))


def svesti(rows):
    """Один ролик на трёх площадках → одна строка. Сначала roliki.json, потом похожесть подписей."""
    f = CFGDIR / "roliki.json"
    known = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    out = {}
    norm = lambda s: re.sub(r"\s+", " ", (s or "").lower().replace("ё", "е"))
    for v in sorted(rows, key=lambda v: {"yt": 0, "tt": 1, "ig": 2}[v["pf"]]):
        k = next((r for r in known if r["ch"] == v["ch"] and (v["id"] == r.get("yt") or (v["pf"] != "yt" and r.get("txt") and norm(r["txt"]) in norm(v["title"])))), None)
        key = k["slug"] if k else None
        if not key and v["pf"] != "yt":
            w, best = slova(v["title"]), (0.5, None)
            for kk, r in out.items():
                if r["ch"] != v["ch"] or v["pf"] in r["pf"]: continue
                u = slova(r["title"]); sc = len(w & u) / (min(len(w), len(u)) or 1)
                if sc >= best[0] and len(w & u) >= 2: best = (sc, kk)
            key = best[1]
        if not key or (key in out and v["pf"] in out[key]["pf"]): key = f"{v['pf']}:{v['id']}"
        r = out.setdefault(key, dict(key=key, ch=v["ch"], name=(k or {}).get("name"), title=v["title"] or "без подписи", pf={}))
        r["pf"][v["pf"]] = {a: v[a] for a in ("id", "url", "pub", "sec", "views", "likes", "comments", "d1", "d7", "h", "r", "dc", "st")}
    return list(out.values())


def skorost(sn, pub, t):
    """Просмотров в час за последние 6 часов; None, если наблюдаем меньше трёх."""
    s = [x for x in sn if x[1] is not None]
    if not s: return None
    t = max(t, s[-1][0]); a = t - 6 * 3600
    old = [x for x in s if x[0] <= a]
    if old: v0, t0 = old[-1][1], a
    elif pub and pub >= a: v0, t0 = 0, pub
    else: v0, t0 = s[0][1], s[0][0]
    if t - t0 < (3600 if pub and t0 == pub else 3 * 3600): return None
    return round((s[-1][1] - v0) * 3600 / (t - t0), 1)


def po_chasam(sn, pub, start, h0, n=48):
    """Сколько просмотров добавилось в каждый из n часов начиная с h0. start — начало сбора: у роликов старше него первый замер не прирост."""
    out, prev = [0.0] * n, None
    def plus(t, x):
        i = (t - h0) // 3600
        if 0 <= i < n: out[i] += x
    for t, v, *_ in sn:
        if v is None: continue
        if prev is not None: plus(t, v - prev)
        elif pub and start <= pub < t:                                    # новый ролик: первый замер делим поровну на часы от выхода
            k = (t - pub) // 3600 + 1
            for j in range(k): plus(t - j * 3600, v / k)
        prev = v
    return out


def ryad(sn, pub, n=48):
    """Точки для графика роста: не больше n, первая и последняя всегда на месте."""
    s = [[x[0], x[1]] for x in sn if x[1] is not None]
    if s and pub and s[0][0] - pub < 2 * DAY: s.insert(0, [pub, 0])
    return s if len(s) <= n else [s[round(i * (len(s) - 1) / (n - 1))] for i in range(n)]


def nachalo(sn, pub, t, n=48):
    """Просмотры к каждому часу первых двух суток: [0 ч, 1 ч, ...]. None, если первый замер был позже трёх часов от выхода."""
    s = [(x[0], x[1]) for x in sn if x[1] is not None]
    if not s or not pub or not 0 <= s[0][0] - pub <= 3 * 3600: return None
    s.insert(0, (pub, 0)); t = max(t, s[-1][0]); out, i = [], 0
    for h in range(min(n, (t - pub) // 3600) + 1):
        x = pub + h * 3600
        while i + 1 < len(s) and s[i + 1][0] <= x: i += 1
        (t0, v0), (t1, v1) = s[i], s[min(i + 1, len(s) - 1)]
        out.append(round(v0 + (v1 - v0) * (x - t0) / (t1 - t0)) if t1 > t0 else v0)
    return out


def syroe():
    """Последние числа и служебное как есть: это забирает сборщик на GitHub."""
    with db() as c:
        vid = [dict(zip(("pf", "id", "ch", "title", "pub", "sec", "url", "t", "views", "likes", "comments"), r)) for r in c.execute("""SELECT v.*,s.t,s.views,s.likes,s.comments
            FROM vid v JOIN vsnap s ON s.pf=v.pf AND s.id=v.id AND s.t=(SELECT MAX(t) FROM vsnap WHERE pf=v.pf AND id=v.id)""")]
        subs = [dict(zip(("pf", "ch", "t", "subs"), r)) for r in c.execute("SELECT pf,ch,MAX(t),subs FROM csnap GROUP BY pf,ch")]
        return dict(vid=vid, subs=subs, **{k: kv(c, k) or {} for k in ("status", "deep", "daily", "hearts")}, plan=kv(c, "plan") or [])


def svodka():
    now = int(time.time())
    with db() as c:
        st, deep, daily, hearts = (kv(c, k) or {} for k in ("status", "deep", "daily", "hearts"))
        plan = [x for x in kv(c, "plan") or [] if x["t"] > now - 3600]; toch = set(kv(c, "ig_tochno") or [])
        for p in CYCLE:                                                   # разовый сбой не показываем, долгий — да
            x = st.get(p) or {}
            if x.get("err") and "отказала" not in x["err"] and x.get("ok") and now - x["ok"] < 3 * CYCLE[p] + 600: x["err"] = None
        start = dict(c.execute("SELECT pf,MIN(t) FROM vsnap GROUP BY pf").fetchall())
        rows, h0, chasy = [], (now // 3600 - 47) * 3600, {}
        for pf, i, ch, title, pub, sec, url in c.execute("SELECT * FROM vid").fetchall():
            if ch not in CFG["channels"]: continue
            sn = c.execute("SELECT t,views,likes,comments FROM vsnap WHERE pf=? AND id=? ORDER BY t", (pf, i)).fetchall()
            if not sn: continue
            v = dict(pf=pf, id=i, ch=ch, title=title, pub=pub, sec=sec, url=url, views=sn[-1][1], likes=sn[-1][2], comments=sn[-1][3])
            for name, days in (("d1", 1), ("d7", 7)):
                cut = now - days * DAY
                old = [s for s in sn if s[0] <= cut and s[1] is not None]
                if v["views"] is None: v[name] = None
                elif old: v[name] = v["views"] - old[-1][1]
                elif pub and pub >= cut: v[name] = v["views"]             # вышел внутри периода: весь счёт — прирост
                else:
                    first = next((s for s in sn if s[1] is not None), None)
                    v[name] = v["views"] - first[1] if first else None    # истории меньше периода: прирост с начала сбора
            k = [s for s in sn if s[3] is not None]                       # новые комментарии за сутки
            v["dc"] = k[-1][3] - (next((s[3] for s in reversed(k) if s[0] <= now - DAY), 0 if pub and pub >= start[pf] else k[0][3])) if k else None
            chasy[ch] = [a + b for a, b in zip(chasy.get(ch) or [0] * 48, po_chasam(sn, pub, start[pf], h0))]
            v["h"], v["r"] = skorost(sn, pub, (st.get(pf) or {}).get("ok") or sn[-1][0]), ryad(sn, pub)
            v["st"] = nachalo(sn, pub, (st.get(pf) or {}).get("ok") or sn[-1][0]) if pf == "yt" and not (sec or 0) > 180 else None
            rows.append(v)
        subs = {}
        for pf, ch in c.execute("SELECT DISTINCT pf,ch FROM csnap").fetchall():
            s = c.execute("SELECT t,subs FROM csnap WHERE pf=? AND ch=? ORDER BY t", (pf, ch)).fetchall()
            f = lambda days: s[-1][1] - next((x[1] for x in reversed(s) if x[0] <= now - days * DAY), s[0][1])
            subs.setdefault(ch, {})[pf] = dict(n=s[-1][1], d1=f(1), d7=f(7))
    ids = {v["id"] for v in rows}
    return dict(now=now, hours=dict(t0=h0, ch={k: [max(0, round(x)) for x in v] for k, v in chasy.items()}), ig_tochno=all(k in toch for k, x in CFG["channels"].items() if x.get("ig")), plan=plan, hearts=hearts, status=st, start=start, subs=subs, daily=daily, deep={k: v for k, v in deep.items() if k in ids},
                channels=[dict(key=k, name=x["name"], pause=bool(x.get("pause")), about=x.get("about"), logo=x.get("logo"), links={p: x[p] for p in ("yt", "tt", "ig") if x.get(p)})
                          for k, x in CFG["channels"].items()], videos=svesti(rows))


def tekst(d):
    """Короткая сводка текстом: её читает Claude, чтобы не тратить токены."""
    PF = {"yt": "YouTube", "tt": "TikTok", "ig": "Instagram"}
    ago = lambda t: "никогда" if not t else f"{(d['now'] - t) // 3600} ч {(d['now'] - t) % 3600 // 60} мин назад"
    o = ["СТАТИСТИКА " + time.strftime("%d.%m.%Y %H:%M", time.localtime(d["now"]))]
    for p, n in PF.items():
        s = d["status"].get(p, {}); o.append(f"{n}: обновлён {ago(s.get('ok'))}" + (f" | ОШИБКА: {s['err']}" if s.get("err") else ""))
    o.append("Прирост: за 24 ч / 7 дней; у роликов старше начала сбора — от него: " +
             ", ".join(f"{PF[p]} {time.strftime('%d.%m %H:%M', time.localtime(t))}" for p, t in d["start"].items()))
    for ch in d["channels"]:
        vs = [v for v in d["videos"] if v["ch"] == ch["key"]]
        o.append(f"\n## {ch['name']}" + (" (пауза)" if ch["pause"] else ""))
        for p, n in PF.items():
            x = [v["pf"][p] for v in vs if p in v["pf"]]
            if not x: continue
            s = (d["subs"].get(ch["key"]) or {}).get(p)
            z = lambda a: sum(i[a] or 0 for i in x)
            o.append(f"{n}: {z('views')} просм. (+{z('d1')} / +{z('d7')}), роликов {len(x)}, подписчиков {s['n'] if s else '?'}")
        o.append("ролик | YouTube (+24ч) | TikTok | Instagram | YouTube в час | досмотр% | на 3-й с% | лайки YT")
        for v in sorted(vs, key=lambda v: -sum(i["views"] or 0 for i in v["pf"].values())):
            g = lambda p: (f"{v['pf'][p]['views']} (+{v['pf'][p]['d1']})" if p in v["pf"] else "—")
            y = v["pf"].get("yt") or {}; q = d["deep"].get(y.get("id")) or {}
            o.append(f"{v['name'] or v['title'][:40]} | {g('yt')} | {g('tt')} | {g('ig')} | {y['h'] if y.get('h') is not None else '—'} | {q.get('avgp', '—')} | {q.get('s3', '—')} | {y.get('likes', '—')}")
    k = [f"{v['name'] or v['title'][:40]} ({PF[p]}) +{x['dc']}" for v in d["videos"] for p, x in v["pf"].items() if (x.get("dc") or 0) > 0]
    if k: o.append("\nНовые комментарии за сутки: " + "; ".join(k))
    ig = [(v, d["deep"].get(v["pf"]["ig"]["id"])) for v in d["videos"] if "ig" in v["pf"]]
    if any(q for _, q in ig):
        o.append("\n## Instagram подробно\nролик | просмотры | охват | сохранили | переслали | смотрят в среднем, с | ушли в первые 3 с, %")
        o += [f"{v['name'] or v['title'][:40]} | {v['pf']['ig']['views']} | " + " | ".join(str(q[a]) if q.get(a) is not None else "—" for a in ("reach", "saved", "shares", "avg", "skip")) for v, q in ig if q]
    if not d.get("ig_tochno"): o.append("\nInstagram наружу отдаёт меньше просмотров, чем показывает в приложении (примерно вдвое).")
    return "\n".join(o)


# ---------- сайт ----------
def sekret():
    f = DATA / "secret.txt"
    if not f.exists():
        f.write_text(secrets.token_urlsafe(18), encoding="utf-8"); os.chmod(f, 0o600)
    return f.read_text(encoding="utf-8").strip()


_lock = threading.Lock()


class H(BaseHTTPRequestHandler):
    timeout = 10                        # медленные соединения не держим
    server_version, sys_version = "web", ""
    slots = threading.BoundedSemaphore(16)

    def log_message(self, *a): pass

    def out(self, code, body=b"", ct="text/plain; charset=utf-8", cache="no-store"):
        self.send_response(code)
        if code == 302: self.send_header("Location", CFG["site"])
        for k, v in (("Content-Type", ct), ("Content-Length", str(len(body))), ("Cache-Control", cache), ("X-Robots-Tag", "noindex, nofollow"),
                     ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                     ("Content-Security-Policy", "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'"),
                     ("Connection", "close")): self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        if not self.slots.acquire(blocking=False): return self.out(503)
        try:
            p = self.path.split("?")[0].split("/")
            if len(p) >= 2 and STARYY and hmac.compare_digest(p[1].encode(), STARYY.encode()): return self.out(302)   # прежняя ссылка ведёт на новый сайт
            if len(p) < 3 or not hmac.compare_digest(p[1].encode(), SEKRET.encode()): return self.out(404)
            q = "/".join(p[2:])
            if q == "syroe.json":
                with _lock: priem_yt(); d = syroe()
                self.out(200, json.dumps(d, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            else: self.out(404)
        except (BrokenPipeError, ConnectionResetError, socket.timeout): pass
        except Exception as e:
            print("ошибка страницы:", repr(e)[:200], flush=True)
            with contextlib.suppress(Exception): self.out(500)
        finally: self.slots.release()


STARYY = ""


def krug():
    with db() as c: st = kv(c, "status") or {}
    # после перезапуска не стучимся сразу, если недавно уже ходили
    sled = {p: max(time.time() + 5, (st.get(p) or {}).get("try", 0) + CYCLE[p], (st.get(p) or {}).get("until") or 0) for p in SERVER}
    while True:
        for p in SERVER:
            if time.time() < sled[p]: continue
            try: err = sbor(p)
            except Exception as e: err = repr(e)[:200]
            if err: print(time.strftime("%d.%m %H:%M"), p, err, flush=True)
            sled[p] = time.time() + (PAUSE if err and "отказала" in err else CYCLE[p] * random.uniform(.9, 1.1))
        with _lock: priem_yt()
        for f in ("out.log", "err.log"):                                # свои логи подрезаем на месте, как у соседних ботов
            with contextlib.suppress(Exception):
                if (DATA / f).stat().st_size > 1_000_000: os.truncate(DATA / f, 0)
        time.sleep(30)


if __name__ == "__main__":
    init()
    if sys.argv[1:] == ["odin"]:
        for p in SERVER: print(p, sbor(p, (1, 2)) or "хорошо")
        priem_yt(); print(tekst(svodka())); sys.exit()
    SEKRET = sekret()
    if (DATA / "secret_old.txt").exists(): STARYY = (DATA / "secret_old.txt").read_text().strip()
    threading.Thread(target=krug, daemon=True).start()
    ThreadingHTTPServer.daemon_threads = True
    print("порт", PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
