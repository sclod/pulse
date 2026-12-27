"""Один круг сбора на GitHub. История и настройки лежат зашифрованными, страница получает зашифрованную сводку.

Журнал запусков открыт всем, поэтому сюда не печатаем ни имён, ни адресов, ни текста ошибок: только вид ошибки.
python sbor.py <папка с прошлой историей> <папка сайта>
"""
import io, json, os, sys, tarfile, tempfile, time, traceback, urllib.request
from pathlib import Path
import shifr

HERE = Path(__file__).resolve().parent


def krug(proshloe, sayt, S, D, tokens, ig=None):
    tmp = Path(tempfile.mkdtemp())
    with tarfile.open(fileobj=io.BytesIO(shifr.otkryt(S, (HERE / "nastroyki.enc").read_bytes()))) as t: t.extractall(tmp, filter="data")
    os.environ["STATA_CFG"], os.environ["STATA_DATA"] = str(tmp), str(tmp / "data")
    (tmp / "data").mkdir()
    if (proshloe / "stata.enc").exists(): (tmp / "data" / "stata.db").write_bytes(shifr.otkryt(S, (proshloe / "stata.enc").read_bytes()))
    elif os.environ.get("NOVAYA") != "1": raise RuntimeError("history missing")      # не начинать историю заново молча
    import yadro as r, yt
    r.IG = ig or {}; r.init(); now = int(time.time()); ch = r.CFG["channels"]; itog = {}

    # 1. сервер: TikTok и то, что прислал компьютер
    try:
        d = json.loads(urllib.request.urlopen(r.CFG["server"] + "syroe.json", timeout=25).read())
        with r.db() as c:
            for v in d["vid"]:
                if v["pf"] != "ig" and v["ch"] in ch: r.save_video(c, v["t"], v["pf"], v["ch"], v)
            for x in d["subs"]:
                if x["ch"] in ch and x["pf"] != "ig": novye_subs(r, c, x)
            st = r.kv(c, "status") or {}
            st["tt"] = d["status"].get("tt") or {}
            if (d["status"].get("yt") or {}).get("ok", 0) > (st.get("deep") or {}).get("ok", 0):
                st["deep"] = d["status"]["yt"]
                for k in ("deep", "daily", "plan"): r.kv(c, k, d[k])
            r.kv(c, "hearts", d["hearts"]); st["srv"] = {"ok": now}
            r.kv(c, "status", st)
        itog["server"] = "ok"
    except Exception as e: itog["server"] = type(e).__name__

    # 2. YouTube: с входом — всё, без входа — лента
    with r.db() as c: st = r.kv(c, "status") or {}
    deep = bool(tokens) and now - (st.get("deep_try") or 0) > 6 * 3600 - 900
    y = yt.vse({k: x["yt"] for k, x in ch.items()}, tokens, deep)
    with r.db() as c:
        plan = []
        for k, x in y["channels"].items():
            r.save_subs(c, now, "yt", k, x.get("subs"))
            for v in x["videos"]: r.save_video(c, now, "yt", k, v)
            plan += x.get("plan") or []
            if x.get("deep"): r.kv(c, "deep", {**(r.kv(c, "deep") or {}), **x["deep"]}); r.kv(c, "daily", {**(r.kv(c, "daily") or {}), k: x["daily"]})
        st = r.kv(c, "status") or {}
        if y["channels"]: st["yt"] = {"ok": now, "err": None}
        if tokens:
            st["vhod"] = [k for k, e in y["err"] if "вход" in e]               # разовый сбой Google не повод просить новый вход
            if not y["err"]:
                st["deep"] = {"ok": now}
                if deep: st["deep_try"] = now
                r.kv(c, "plan", [p for p in r.kv(c, "plan") or [] if "yt" not in p["pf"]] + plan)
        r.kv(c, "status", st)
    itog["youtube"] = "ok" if not y["err"] else ",".join(sorted({"login" if "вход" in e else e.split()[-1] for _, e in y["err"]}))

    # 3. Instagram: с ключами Meta — каждый круг, без них — страница раз в два часа, после отказа — пауза
    s = st.get("ig") or {}
    if now >= (s.get("try", 0) + 1200 if r.ig_vse_tochno() else max(s.get("try", 0) + r.CYCLE["ig"] - 900, s.get("until") or 0)): itog["instagram"] = "ok" if not r.sbor("ig") else "retry later"
    else: itog["instagram"] = "skip"

    sv = r.svodka()
    sayt.mkdir(parents=True, exist_ok=True); proshloe.mkdir(parents=True, exist_ok=True)
    (sayt / "data.enc").write_bytes(shifr.zakryt(D, json.dumps(sv, ensure_ascii=False).encode()))
    db = (tmp / "data" / "stata.db").read_bytes()
    (proshloe / "stata.enc").write_bytes(shifr.zakryt(S, db))
    (proshloe / f"kopiya-{time.gmtime().tm_wday}.enc").write_bytes(shifr.zakryt(S, db))      # семь копий по дням недели
    return itog, sv


def novye_subs(r, c, x):
    old = c.execute("SELECT MAX(t) FROM csnap WHERE pf=? AND ch=?", (x["pf"], x["ch"])).fetchone()[0]
    if not old or x["t"] > old: r.save_subs(c, x["t"], x["pf"], x["ch"], x["subs"])


if __name__ == "__main__":
    try:
        k = json.loads(os.environ["KLYUCHI"]); t, g = (json.loads(os.environ.get(x) or "{}") for x in ("YT_TOKENS", "IG_TOKENS"))
        itog, _ = krug(Path(sys.argv[1]), Path(sys.argv[2]), shifr.raz(k["S"]), shifr.raz(k["D"]), t, g)
        print(" | ".join(f"{a}: {b}" for a, b in itog.items()))
    except Exception as e:
        print("error:", type(e).__name__, "line", traceback.extract_tb(e.__traceback__)[-1].lineno); sys.exit(1)
