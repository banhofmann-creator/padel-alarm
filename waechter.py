#!/usr/bin/env python3
"""
Padel-Alarm: der Wächter.

Liest die öffentlich sichtbaren freien Plätze deiner Playtomic-Clubs, vergleicht sie mit
deinen Suchzeiten und schickt eine Push-Nachricht (ntfy), sobald ein passender Platz frei wird.
Gebucht wird nie automatisch: die Nachricht öffnet Playtomics eigene Buchungsseite.

Läuft ohne Zusatzpakete mit Python 3.9+. Aufruf (macht GitHub Actions von selbst):

    NTFY_TOPIC=dein-kanalname python3 waechter.py --state state.json

Rücksicht auf Playtomic: höchstens eine Anfrage pro Sekunde, höchstens 24 Anfragen pro Lauf,
ehrliche Kennung, und bei der ersten Ablehnung (Sperre) legt der Wächter eine Pause ein.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    print("Python 3.9 oder neuer wird gebraucht.")
    sys.exit(1)

VERSION = "1.0"
PLAYTOMIC = "https://playtomic.com"
MAX_CLUBS = 8
MAX_REGELN = 12
MAX_TAGE = 14
MAX_ANFRAGEN = 24          # Anfragen an Playtomic pro Lauf
ABSTAND_S = 1.0            # Pause zwischen zwei Anfragen an Playtomic
FERN_ABSTAND_MIN = 14      # Tage ab übermorgen+1 nur etwa jede Viertelstunde
CLUB_FRISCH_TAGE = 7       # Clubseite (Name, Plätze) so lange behalten
PAUSEN_MIN = [30, 120, 360, 1440]   # Pause nach der 1., 2., 3., jeder weiteren Sperre
MAX_PUSH_PRO_LAUF = 6
MAX_LAUF_S = 150           # danach in diesem Lauf keine weiteren Anfragen an Playtomic
WOCHENTAGE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_RE = re.compile(UUID, re.I)
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,120}$", re.I)
SPRACHE_RE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2})?$", re.I)
ZEIT_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DATUM_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ----------------------------------------------------------------------------- Netz

class NetzFehler(Exception):
    """Keine Antwort bekommen (Zeitüberschreitung, keine Verbindung)."""


class Antwort:
    def __init__(self, status, headers, text):
        self.status = status
        self.headers = {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}
        self.text = text


class Welt:
    """Alles, was nach außen geht: Uhr, Warten, Netz. Die Tests ersetzen diese Klasse."""

    def __init__(self, kennung):
        self.kennung = kennung

    def jetzt(self):
        return datetime.now(timezone.utc)

    def warte(self, sekunden):
        time.sleep(sekunden)

    def hole(self, methode, url, kopf=None, daten=None, timeout=12):
        kopf = dict(kopf or {})
        kopf.setdefault("User-Agent", self.kennung)
        anfrage = urllib.request.Request(url, data=daten, headers=kopf, method=methode)
        try:
            with urllib.request.urlopen(anfrage, timeout=timeout) as r:
                return Antwort(r.status, r.headers, r.read(3_000_000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            try:
                text = e.read(200_000).decode("utf-8", "replace")
            except Exception:
                text = ""
            return Antwort(e.code, e.headers, text)
        except Exception as e:  # URLError, Zeitüberschreitung, Verbindungsabbruch
            raise NetzFehler(type(e).__name__)


# ----------------------------------------------------------------------------- Zeit

def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def von_iso(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def zone(name, ersatz="Europe/Berlin"):
    for n in (name, ersatz, "UTC"):
        try:
            if n:
                return ZoneInfo(n)
        except Exception:
            continue
    return timezone.utc


def zone_gueltig(name):
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return False


def minuten(hhmm):
    m = ZEIT_RE.match(hhmm or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def tag_text(d):
    return "%s %d.%d." % (WOCHENTAGE[d.weekday()], d.day, d.month)


# ----------------------------------------------------------------------------- Playtomic lesen

def club_ref(roh):
    """
    Macht aus einem eingefügten Club-Link einen Verweis, den der Wächter lesen darf.
    Erlaubt sind nur Adressen von playtomic.com / playtomic.io:
      playtomic.com/clubs/<name>          -> {"key": "slug:<name>", "slug": ...}
      playtomic.io/<name>/<kennung>       -> dazu noch die Kennung
      andere Playtomic-Links mit Kennung  -> {"key": "id:<kennung>", "tenant": ...}
    Alles andere: None.
    """
    if not isinstance(roh, str):
        return None
    roh = roh.strip()
    if not roh or len(roh) > 400:
        return None
    if "://" not in roh:
        roh = "https://" + roh
    try:
        u = urllib.parse.urlsplit(roh)
    except Exception:
        return None
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https"):
        return None
    if not (host in ("playtomic.com", "playtomic.io") or host.endswith(".playtomic.com") or host.endswith(".playtomic.io")):
        return None
    teile = [t for t in u.path.split("/") if t]
    haupt = host in ("playtomic.com", "www.playtomic.com", "playtomic.io", "www.playtomic.io")
    if haupt:
        i = 0 if teile[:1] == ["clubs"] else (1 if len(teile) > 1 and SPRACHE_RE.match(teile[0]) and teile[1] == "clubs" else -1)
        if i >= 0 and len(teile) > i + 1 and SLUG_RE.match(teile[i + 1]):
            slug = teile[i + 1].lower()
            return {"key": "slug:" + slug, "slug": slug}
        if len(teile) == 2 and SLUG_RE.match(teile[0]) and UUID_RE.fullmatch(teile[1]):
            slug = teile[0].lower()
            return {"key": "slug:" + slug, "slug": slug, "tenant": teile[1].lower()}
    m = UUID_RE.search(u.path + "?" + u.query)
    if m:
        return {"key": "id:" + m.group(0).lower(), "tenant": m.group(0).lower()}
    return None


def lies_clubseite(html):
    """
    Club, Zeitzone und Plätze aus der öffentlichen Clubseite, oder None, wenn die Seite sie nicht
    mehr so enthält. Die Seite trägt sie als Daten ihres Seitengerüsts (Next.js):
    "tenant":{"tenant_id":…,"tenant_name":…,"slug":…,"address":{"timezone":…},"resources":[…]}
    """
    teile = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\[\s\S])*")\]\)', html):
        try:
            teile.append(json.loads(m.group(1)))
        except Exception:
            pass
    daten = "".join(t for t in teile if isinstance(t, str))
    dekoder = json.JSONDecoder()
    for quelle in (daten, html):
        for m in re.finditer(r'"tenant":\s*\{\s*"tenant_id"', quelle):
            try:
                t, _ = dekoder.raw_decode(quelle, m.start() + len('"tenant":'))
            except Exception:
                continue
            club = _club_aus(t)
            if club:
                return club
    # Notweg: wenigstens die Kennung, wenn sich der Aufbau geändert hat.
    m = re.search(r'\\?"tenant_id\\?":\s*\\?"(' + UUID + r')\\?"', html, re.I)
    if m:
        z = re.search(r'\\?"timezone\\?":\s*\\?"([A-Za-z_]+/[A-Za-z_/+-]+)\\?"', html)
        return {"tenant": m.group(1).lower(), "name": None, "slug": None,
                "tz": z.group(1) if z and zone_gueltig(z.group(1)) else None, "courts": {}}
    return None


def _club_aus(t):
    if not isinstance(t, dict) or not isinstance(t.get("tenant_id"), str) or not UUID_RE.fullmatch(t["tenant_id"]):
        return None
    courts = {}
    for r in t.get("resources") or []:
        if not isinstance(r, dict):
            continue
        rid = r.get("resourceId") or r.get("resource_id")
        if not isinstance(rid, str):
            continue
        merkmale = [str(f).lower()[:20] for f in (r.get("features") or []) if isinstance(f, str)][:6]
        courts[rid.lower()] = {
            "n": str(r.get("name") or "").strip()[:60] or "Platz",
            "f": merkmale,
            "s": str(r.get("sport") or "")[:20],
        }
    adresse = t.get("address") if isinstance(t.get("address"), dict) else {}
    tz = adresse.get("timezone")
    return {
        "tenant": t["tenant_id"].lower(),
        "name": (str(t.get("tenant_name") or "").strip()[:80] or None),
        "slug": (t.get("slug") if isinstance(t.get("slug"), str) and SLUG_RE.match(t.get("slug")) else None),
        "tz": tz if isinstance(tz, str) and zone_gueltig(tz) else None,
        "ort": str(adresse.get("city") or "")[:60] or None,
        "courts": courts,
    }


def verfuegbar_url(tenant, tag, sport):
    return PLAYTOMIC + "/api/clubs/availability?" + urllib.parse.urlencode(
        {"tenant_id": tenant, "date": tag, "sport_id": sport})


def lies_verfuegbarkeit(text):
    """
    Die freien Startzeiten einer Antwort als Liste (platz, start_utc, minuten, preis),
    oder None, wenn die Antwort nicht mehr die erwarteten Felder hat (dann gilt "geändert",
    nie "nichts frei"). Playtomic nennt Datum und Uhrzeit in Weltzeit (UTC).
    """
    try:
        daten = json.loads(text)
    except Exception:
        return None
    if not isinstance(daten, list):
        return None
    aus = []
    for e in daten:
        if not isinstance(e, dict) or not isinstance(e.get("resource_id"), str):
            return None
        if not isinstance(e.get("start_date"), str) or not DATUM_RE.match(e["start_date"]) or not isinstance(e.get("slots"), list):
            return None
        for s in e["slots"]:
            if not isinstance(s, dict) or not isinstance(s.get("start_time"), str) or isinstance(s.get("duration"), bool) \
                    or not isinstance(s.get("duration"), (int, float)):
                return None
            m = re.match(r"^(\d{2}):(\d{2})(?::\d{2})?$", s["start_time"])
            dauer = int(s["duration"])
            if not m or dauer < 15 or dauer > 600:
                return None
            try:
                start = datetime.strptime(e["start_date"] + " " + m.group(1) + ":" + m.group(2), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
            preis = s.get("price")
            aus.append((e["resource_id"].lower(), start, dauer, preis.strip()[:30] if isinstance(preis, str) else ""))
            if len(aus) >= 5000:
                return aus
    return aus


def ist_sperre(a):
    """Playtomic (hinter Amazon CloudFront) will diesen Besucher gerade nicht: aufhören, nicht umgehen."""
    if a.status in (401, 403, 429):
        return True
    if "x-amzn-waf-action" in a.headers or "cf-mitigated" in a.headers:
        return True
    return a.status in (202, 405)


def buch_url(tenant, platz, start_utc, dauer, sport):
    """Der Link, den Playtomics eigene Clubseite hinter "Weiter" öffnet: die Kasse mit Platz, Zeit und Dauer."""
    return PLAYTOMIC + "/api/web-app/payments?" + urllib.parse.urlencode({
        "type": "CUSTOMER_MATCH", "tenant_id": tenant, "resource_id": platz,
        "start": start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "duration": str(dauer), "sport_id": sport})


def tages_url(slug, tag, sport):
    return "%s/clubs/%s?%s" % (PLAYTOMIC, slug, urllib.parse.urlencode({"date": tag, "sport": sport}))


# ----------------------------------------------------------------------------- Einstellungen

def pruefe_config(o):
    """Bringt Einstellungen aus der App in eine sichere, feste Form. None, wenn es keine sind."""
    if not isinstance(o, dict) or not isinstance(o.get("clubs"), list) or not isinstance(o.get("rules"), list):
        return None
    clubs, gesehen = [], set()
    for c in o["clubs"]:
        ref = club_ref(c)
        if ref and ref["key"] not in gesehen and len(clubs) < MAX_CLUBS:
            gesehen.add(ref["key"])
            clubs.append(c.strip()[:400])
    regeln = []
    for r in o["rules"]:
        if not isinstance(r, dict) or len(regeln) >= MAX_REGELN:
            continue
        von, bis = minuten(r.get("from")), minuten(r.get("to"))
        if von is None or bis is None:
            continue
        if bis < von:
            von, bis = bis, von
        tage = sorted({int(t) for t in (r.get("days") or []) if isinstance(t, int) and not isinstance(t, bool) and 1 <= t <= 7})
        dauern = sorted({int(d) for d in (r.get("dur") or []) if isinstance(d, int) and not isinstance(d, bool) and 15 <= d <= 600})[:6]
        regel = {"days": tage, "from": "%02d:%02d" % divmod(von, 60), "to": "%02d:%02d" % divmod(bis, 60), "dur": dauern}
        for feld in ("start", "end"):
            w = r.get(feld)
            if isinstance(w, str) and DATUM_RE.match(w):
                try:
                    datetime.strptime(w, "%Y-%m-%d")
                    regel[feld] = w
                except ValueError:
                    pass
        regeln.append(regel)

    def zahl(name, lo, hi, standard):
        w = o.get(name)
        return max(lo, min(hi, int(w))) if isinstance(w, (int, float)) and not isinstance(w, bool) else standard

    ruhe = o.get("quiet")
    if not (isinstance(ruhe, list) and len(ruhe) == 2 and minuten(ruhe[0]) is not None and minuten(ruhe[1]) is not None and ruhe[0] != ruhe[1]):
        ruhe = None
    sport = o.get("sport") if isinstance(o.get("sport"), str) and re.match(r"^[A-Z_]{3,20}$", o.get("sport")) else "PADEL"
    return {
        "v": 1,
        "sport": sport,
        "clubs": clubs,
        "rules": regeln,
        "ahead": zahl("ahead", 0, MAX_TAGE, 7),
        "lead": zahl("lead", 0, 1440, 30),
        "court": o.get("court") if o.get("court") in ("indoor", "outdoor") else "any",
        "quiet": ruhe,
        "paused": o.get("paused") is True,
        "tz": o.get("tz") if isinstance(o.get("tz"), str) and zone_gueltig(o.get("tz")) else "Europe/Berlin",
        "link": "club" if o.get("link") == "club" else "checkout",
        "prio": zahl("prio", 3, 5, 4),
        "ts": zahl("ts", 0, 10 ** 14, 0),
    }


def such_hash(cfg):
    """Ändert sich nur, wenn sich ändert, WAS gesucht wird. Dann beginnt der Vergleich neu."""
    kern = {k: cfg[k] for k in ("sport", "clubs", "rules", "court", "lead")}
    return hashlib.sha256(json.dumps(kern, sort_keys=True).encode()).hexdigest()[:16]


def regel_passt_tag(regel, tag):
    if regel["days"] and tag.isoweekday() not in regel["days"]:
        return False
    t = tag.isoformat()
    if regel.get("start") and t < regel["start"]:
        return False
    if regel.get("end") and t > regel["end"]:
        return False
    return True


def regel_passt(regel, lokal, dauer):
    if not regel_passt_tag(regel, lokal.date()):
        return False
    m = lokal.hour * 60 + lokal.minute
    if m < minuten(regel["from"]) or m > minuten(regel["to"]):
        return False
    return not regel["dur"] or dauer in regel["dur"]


def in_ruhe(cfg, jetzt):
    if not cfg.get("quiet"):
        return False
    lokal = jetzt.astimezone(zone(cfg.get("tz")))
    m = lokal.hour * 60 + lokal.minute
    a, b = minuten(cfg["quiet"][0]), minuten(cfg["quiet"][1])
    return (a <= m < b) if a < b else (m >= a or m < b)


# ----------------------------------------------------------------------------- Nachrichten

def preis_text(p):
    m = re.match(r"^\s*(\d+(?:[.,]\d+)?)\s*([A-Z]{3})\s*$", p or "")
    if not m:
        return (p or "").strip()
    wert = float(m.group(1).replace(",", "."))
    zahl = ("%d" % wert) if wert == int(wert) else ("%.2f" % wert).replace(".", ",")
    return zahl + (" €" if m.group(2) == "EUR" else " " + m.group(2))


def platz_name(club, rid):
    c = (club.get("courts") or {}).get(rid)
    return c["n"] if c else "Platz"


def buendel(slots):
    """Gleiche Startzeit auf gleichem Platz = ein Angebot mit mehreren möglichen Längen."""
    nach = {}
    for s in slots:
        nach.setdefault((s["lokal"], s["platz"]), []).append(s)
    aus = []
    for (lokal, platz), liste in sorted(nach.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        liste.sort(key=lambda s: s["dauer"])
        wahl = next((s for s in liste if s["dauer"] == 90), liste[-1])   # 90 Minuten sind beim Padel üblich
        aus.append({"lokal": lokal, "platz": platz, "dauern": [s["dauer"] for s in liste], "wahl": wahl,
                    "preis": min((s["preis"] for s in liste if s["preis"]), key=_preis_zahl, default="")})
    return aus


def _preis_zahl(p):
    m = re.match(r"^\s*(\d+(?:[.,]\d+)?)", p or "")
    return float(m.group(1).replace(",", ".")) if m else 1e9


def ziel(cfg, club, s):
    if cfg.get("link") == "club" and club.get("slug"):
        return tages_url(club["slug"], s["lokal"].date().isoformat(), cfg["sport"])
    return buch_url(club["tenant"], s["platz"], s["start"], s["dauer"], cfg["sport"])


def zeilen(club, angebote, grenze=6):
    aus = []
    for a in angebote[:grenze]:
        teil = "%s Uhr, %s, %s Min" % (a["lokal"].strftime("%H:%M"), platz_name(club, a["platz"]), "/".join(str(d) for d in a["dauern"]))
        if a["preis"]:
            teil += (", ab " if len(a["dauern"]) > 1 else ", ") + preis_text(a["preis"])
        aus.append(teil)
    if len(angebote) > grenze:
        aus.append("und %d weitere, siehe App" % (len(angebote) - grenze))
    return aus


def knoepfe(cfg, club, angebote):
    return [{"action": "view", "clear": True,
             "label": "%s buchen (%d Min)" % (a["lokal"].strftime("%H:%M"), a["wahl"]["dauer"]),
             "url": ziel(cfg, club, a["wahl"])} for a in angebote[:3]]


def sende(welt, server, topic, push):
    """Eine Push-Nachricht über ntfy. True, wenn sie angenommen wurde."""
    daten = {"topic": topic, "title": push["title"][:200], "message": push["message"][:3500],
             "priority": push.get("priority", 3), "tags": push.get("tags", ["tennis"])}
    for feld in ("click", "actions"):
        if push.get(feld):
            daten[feld] = push[feld]
    koerper = json.dumps(daten, ensure_ascii=False).encode("utf-8")
    for versuch in range(3):
        try:
            a = welt.hole("POST", server + "/", {"Content-Type": "application/json"}, koerper)
            if a.status == 200:
                return True
            if a.status not in (429, 500, 502, 503, 504):
                print("Push abgelehnt: HTTP %s" % a.status)
                return False
        except NetzFehler as e:
            print("Push nicht zugestellt: %s" % e)
        if versuch < 2:
            welt.warte(2 + 3 * versuch)
    return False


# ----------------------------------------------------------------------------- Post aus der App

def hole_post(welt, st, server, topic):
    """
    Die App legt Einstellungen und Aufträge im Kanal "<kanalname>-cfg" ab; hier werden sie abgeholt.
    Gibt (neue_einstellungen_uebernommen, auftraege) zurück.
    """
    try:
        a = welt.hole("GET", "%s/%s-cfg/json?poll=1&since=all" % (server, urllib.parse.quote(topic, safe="")))
    except NetzFehler:
        return False, set()
    if a.status != 200:
        return False, set()
    kandidat, auftraege = None, set()
    erledigt = st.setdefault("cmd_ids", [])
    jetzt_s = welt.jetzt().timestamp()
    for zeile in a.text.splitlines():
        try:
            n = json.loads(zeile)
            if n.get("event") != "message":
                continue
            inhalt = json.loads(n.get("message") or "")
        except Exception:
            continue
        if not isinstance(inhalt, dict):
            continue
        nid, zeit = str(n.get("id") or ""), int(n.get("time") or 0)
        if isinstance(inhalt.get("cmd"), str):
            if nid not in erledigt and zeit > jetzt_s - 3600:
                erledigt.append(nid)
                auftraege.add(inhalt["cmd"])
            continue
        cfg = pruefe_config(inhalt)
        if cfg:
            kandidat = (zeit, nid, cfg)
    del erledigt[:-30]
    if not kandidat:
        return False, auftraege
    zeit, nid, cfg = kandidat
    if nid == st.get("cfg_id") or zeit < st.get("cfg_zeit", 0):
        return False, auftraege
    alt = st.get("config")
    st["config"], st["cfg_id"], st["cfg_zeit"] = cfg, nid, zeit
    if not alt or such_hash(alt) != such_hash(cfg):
        st["seen"], st["offen"], st["versucht"] = {}, {}, {}
        st["basis"] = True     # der nächste Blick ist der Ausgangsstand, keine Alarme
    return True, auftraege


# ----------------------------------------------------------------------------- ein Lauf

def app_url(repo):
    if "/" not in (repo or ""):
        return None
    besitzer, name = repo.split("/", 1)
    if name.lower() == besitzer.lower() + ".github.io":
        return "https://%s.github.io/" % besitzer.lower()
    return "https://%s.github.io/%s/" % (besitzer.lower(), name)


def merke(st, jetzt, text):
    st.setdefault("log", []).append({"t": iso(jetzt), "m": text[:200]})
    del st["log"][:-40]
    print(text)


def lauf(welt, st, topic, repo="", server="https://ntfy.sh"):
    """Ein Durchgang. Verändert `st` (wird danach gespeichert) und gibt den Status zurück."""
    jetzt = welt.jetzt()
    app = app_url(repo)
    st["v"] = 1
    st.setdefault("clubs", {})
    st.setdefault("seen", {})
    st.setdefault("offen", {})
    st.setdefault("versucht", {})     # wann jeder Tag zuletzt angefragt wurde, ob mit oder ohne Antwort
    gesund = st.setdefault("health", {"sperren": 0, "pause_bis": None, "gemeldet": None, "leer": 0})
    post = []            # Nachrichten, die am Ende hinausgehen: (push, bei_misserfolg_zurueck)
    anfragen = 0

    def status(art, text, **mehr):
        st["status"] = dict({"t": iso(jetzt), "art": art, "text": text, "anfragen": anfragen, "version": VERSION}, **mehr)
        return st["status"]

    def basis(titel, text, prio=3):
        post.append(({"title": titel, "message": text, "priority": prio, "click": app, "tags": ["tennis"]}, None))

    neu_cfg, auftraege = hole_post(welt, st, server, topic)
    cfg = st.get("config")
    diagnose = "diagnose" in auftraege

    if not cfg:
        if not st.get("hallo"):
            basis("Der Wächter läuft", "Die Verbindung zu deinem Handy steht. Öffne jetzt die App und trage Clubs und Suchzeiten ein."
                  + ("\n" + app if app else ""))
            st["hallo"] = _raus(welt, server, topic, post)
        elif diagnose:
            basis("Diagnose", "Der Wächter läuft, hat aber noch keine Einstellungen aus der App bekommen. Tippe in der App auf Speichern.")
            _raus(welt, server, topic, post)
        return status("leer", "Wartet auf Einstellungen aus der App")
    st["hallo"] = True

    if neu_cfg:
        merke(st, jetzt, "Neue Einstellungen übernommen")

    def fertig(art, text):
        if neu_cfg:
            basis("Einstellungen übernommen", "%d Clubs, %d Suchzeiten. %s" % (len(cfg["clubs"]), len(cfg["rules"]), text))
        if diagnose:
            basis("Diagnose", text)
        _raus(welt, server, topic, post)
        return status(art, text)

    if not cfg["clubs"] or not cfg["rules"]:
        return fertig("leer", "Es fehlen noch Clubs oder Suchzeiten.")
    if cfg["paused"] and not diagnose:
        return fertig("pause", "Der Alarm ist pausiert.")
    if in_ruhe(cfg, jetzt) and not diagnose and not neu_cfg:
        return status("ruhe", "Nachtruhe bis %s Uhr" % cfg["quiet"][1])
    pause_bis = von_iso(gesund.get("pause_bis") or "")
    if pause_bis and pause_bis > jetzt:
        lokal = pause_bis.astimezone(zone(cfg["tz"])).strftime("%H:%M")
        return fertig("sperre", "Playtomic hat die Abfragen abgelehnt. Der Wächter wartet bis %s Uhr und versucht es dann wieder." % lokal)

    erster = [True]

    def playtomic(url, annahme):
        nonlocal anfragen
        if not erster[0]:
            welt.warte(ABSTAND_S)
        erster[0] = False
        anfragen += 1
        return welt.hole("GET", url, {"Accept": annahme})

    gestoppt = None      # "sperre" | "geaendert": für diesen Lauf keine weiteren Anfragen

    def sperre(a):
        nonlocal gestoppt
        gestoppt = "sperre"
        gesund["sperren"] = gesund.get("sperren", 0) + 1
        dauer = PAUSEN_MIN[min(gesund["sperren"], len(PAUSEN_MIN)) - 1]
        gesund["pause_bis"] = iso(jetzt + timedelta(minutes=dauer))
        merke(st, jetzt, "Playtomic lehnt die Abfrage ab (HTTP %s). Pause: %d Minuten." % (a.status, dauer))
        if gesund.get("gemeldet") != "sperre":
            gesund["gemeldet"] = "sperre"
            basis("Playtomic lehnt die Abfragen ab",
                  "Antwort: HTTP %s. Der Wächter macht %d Minuten Pause und versucht es dann von selbst wieder. "
                  "Passiert das dauerhaft, lässt Playtomic Abfragen von GitHub nicht zu." % (a.status, dauer))

    # --- 1. Clubs kennenlernen (Name, Zeitzone, Plätze) ------------------------------------
    clubs = []
    for roh in cfg["clubs"]:
        ref = club_ref(roh)
        info = st["clubs"].get(ref["key"]) or {}
        geholt = von_iso(info.get("t") or "")
        alt = not geholt or (jetzt - geholt) > (timedelta(hours=1) if info.get("err") else timedelta(days=CLUB_FRISCH_TAGE))
        if ref.get("slug") and (alt or (neu_cfg and info.get("err"))) and not gestoppt and anfragen < MAX_ANFRAGEN:
            fehler, gelesen, endgueltig = None, None, False
            try:
                a = playtomic("%s/clubs/%s" % (PLAYTOMIC, ref["slug"]), "text/html")
                if ist_sperre(a):
                    sperre(a)
                    fehler = "abgelehnt (HTTP %s)" % a.status
                elif a.status in (404, 410):
                    fehler, endgueltig = "Diesen Club gibt es unter dem Link nicht (HTTP %s)" % a.status, True
                elif a.status != 200:
                    fehler = "HTTP %s" % a.status
                else:
                    gelesen = lies_clubseite(a.text)
                    if not gelesen:
                        fehler, endgueltig = "Die Clubseite ließ sich nicht lesen", True
            except NetzFehler as e:
                fehler = "keine Antwort (%s)" % e
            if gelesen:
                info = dict(gelesen, key=ref["key"], t=iso(jetzt), err=None)
                info["slug"] = info.get("slug") or ref["slug"]
            else:
                war = info.get("err")
                info = dict(info, key=ref["key"], slug=ref["slug"], t=iso(jetzt), err=fehler)
                if ref.get("tenant"):
                    info.setdefault("tenant", ref["tenant"])
                if fehler != war:
                    merke(st, jetzt, "Club %s: %s" % (ref["slug"], fehler))
                    if endgueltig:
                        basis("Ein Club-Link funktioniert nicht", "%s\n%s" % (roh, fehler))
        elif not ref.get("slug") and not info.get("tenant"):
            info = {"key": ref["key"], "tenant": ref["tenant"], "name": None, "slug": None, "tz": None, "courts": {}, "t": iso(jetzt), "err": None}
        if info:
            st["clubs"][ref["key"]] = info
        if info.get("tenant"):
            clubs.append(dict(info, anzeige=info.get("name") or (info.get("slug") or "Club").replace("-", " ").title()))
    gewollt = {club_ref(c)["key"] for c in cfg["clubs"]}
    for k in [k for k in st["clubs"] if k not in gewollt]:
        del st["clubs"][k]

    # --- 2. Welche Tage sind dran? --------------------------------------------------------
    faellig, alle = [], set()
    for club in clubs:
        tz = zone(club.get("tz"), cfg["tz"])
        heute = jetzt.astimezone(tz).date()
        for versatz in range(cfg["ahead"] + 1):
            tag = heute + timedelta(days=versatz)
            if not any(regel_passt_tag(r, tag) for r in cfg["rules"]):
                continue
            schluessel = "%s|%s" % (club["key"], tag.isoformat())
            alle.add(schluessel)
            zuletzt = von_iso(st["versucht"].get(schluessel) or "")
            if versatz > 2 and zuletzt and (jetzt - zuletzt) < timedelta(minutes=FERN_ABSTAND_MIN) and not diagnose:
                continue
            # Dringlichkeit: wie lange der Tag schon wartet, gemessen an seinem Takt (nahe Tage 5, ferne 15 Minuten).
            # Noch nie gelesene Tage zuerst. So kommt bei vielen Clubs jeder Tag an die Reihe, nahe Tage öfter.
            takt = 5.0 if versatz <= 2 else 15.0
            dringend = float("inf") if not zuletzt else (jetzt - zuletzt).total_seconds() / 60.0 / takt
            faellig.append((dringend, versatz, schluessel, club, tag, tz))
    faellig.sort(key=lambda f: (-f[0], f[1]))
    if diagnose and not faellig and clubs:      # die Diagnose soll immer eine echte Antwort von Playtomic zeigen
        tz = zone(clubs[0].get("tz"), cfg["tz"])
        heute = jetzt.astimezone(tz).date()
        faellig.append((0.0, 0, "%s|%s" % (clubs[0]["key"], heute.isoformat()), clubs[0], heute, tz))
    gueltig = set()
    for club in clubs:
        tz = zone(club.get("tz"), cfg["tz"])
        heute = jetzt.astimezone(tz).date()
        gueltig |= {"%s|%s" % (club["key"], (heute + timedelta(days=v)).isoformat()) for v in range(cfg["ahead"] + 1)}
    for speicher in (st["seen"], st["offen"], st["versucht"]):
        for k in [k for k in speicher if k not in gueltig]:
            del speicher[k]

    # --- 3. Freie Plätze lesen und vergleichen ---------------------------------------------
    gelesen_ok, beispiel, stumm = 0, None, 0
    neue_tage, frei = [], []       # (club, tag, schluessel, [slots])
    war_basis = bool(st.get("basis"))
    for _, versatz, schluessel, club, tag, tz in faellig:
        if gestoppt or anfragen >= MAX_ANFRAGEN or stumm >= 3 or (welt.jetzt() - jetzt).total_seconds() > MAX_LAUF_S:
            break
        st["versucht"][schluessel] = iso(jetzt)
        try:
            a = playtomic(verfuegbar_url(club["tenant"], tag.isoformat(), cfg["sport"]), "application/json")
        except NetzFehler as e:
            stumm += 1
            print("Keine Antwort für %s am %s (%s)" % (club["anzeige"], tag, e))
            continue
        if ist_sperre(a):
            sperre(a)
            break
        if a.status != 200:
            print("HTTP %s für %s am %s" % (a.status, club["anzeige"], tag))
            continue
        roh = lies_verfuegbarkeit(a.text)
        if roh is None:
            gestoppt = "geaendert"
            merke(st, jetzt, "Playtomic antwortet in einer unbekannten Form.")
            if gesund.get("gemeldet") != "geaendert":
                gesund["gemeldet"] = "geaendert"
                basis("Playtomic hat etwas geändert", "Die Antwort von Playtomic sieht anders aus als erwartet. "
                      "Der Wächter braucht vermutlich eine Anpassung. Bis dahin kommen keine Alarme.")
            break
        gelesen_ok += 1
        passend = []
        for platz, start, dauer, preis in roh:
            lokal = start.astimezone(tz)
            if beispiel is None and start > jetzt:
                beispiel = "%s %s Uhr, %d Min, %s (%s)" % (tag_text(lokal.date()), lokal.strftime("%H:%M"), dauer, platz_name(club, platz), club["anzeige"])
            if lokal.date() != tag or start < jetzt + timedelta(minutes=cfg["lead"]):
                continue
            merkmale = ((club.get("courts") or {}).get(platz) or {}).get("f") or []
            if cfg["court"] != "any" and merkmale and cfg["court"] not in merkmale:
                continue
            if any(regel_passt(r, lokal, dauer) for r in cfg["rules"]):
                passend.append({"platz": platz, "start": start, "lokal": lokal.replace(tzinfo=None), "dauer": dauer, "preis": preis,
                                "id": "%s|%s|%d" % (platz, start.strftime("%Y-%m-%dT%H:%M"), dauer)})
        vorher = st["seen"].get(schluessel)
        st["seen"][schluessel] = {"t": iso(jetzt), "s": sorted(s["id"] for s in passend)}
        st["offen"][schluessel] = [[s["platz"], s["start"].strftime("%Y-%m-%dT%H:%M"), s["dauer"], s["preis"]] for s in passend][:300]
        if vorher is None:
            if passend:
                neue_tage.append((club, tag, schluessel, passend))
        else:
            alt = set(vorher.get("s") or [])
            dazu = [s for s in passend if s["id"] not in alt]
            if dazu:
                frei.append((club, tag, schluessel, dazu))

    if gelesen_ok:
        gesund["leer"] = 0
        if gesund.get("gemeldet"):
            basis("Die Abfragen laufen wieder", "Playtomic antwortet wieder. Der Alarm ist aktiv.")
            merke(st, jetzt, "Abfragen laufen wieder")
        gesund.update({"sperren": 0, "pause_bis": None, "gemeldet": None})
    elif faellig and not gestoppt:
        gesund["leer"] = gesund.get("leer", 0) + 1
        if gesund["leer"] == 6 and not gesund.get("gemeldet"):
            gesund["gemeldet"] = "still"
            basis("Seit einer halben Stunde keine Antwort", "Playtomic antwortet dem Wächter gerade nicht. Er versucht es weiter und meldet sich, wenn es wieder klappt.")
    if st.get("basis") and alle and all(k in st["versucht"] for k in alle):
        st["basis"] = False        # jeder passende Tag wurde einmal gelesen: ab jetzt wird verglichen

    # --- 4. Nachrichten bauen --------------------------------------------------------------
    offen_zahl = sum(len(buendel_roh(v)) for v in st["offen"].values())
    for club, tag, schluessel, dazu in frei[:MAX_PUSH_PRO_LAUF]:
        angebote = buendel(dazu)
        erste = angebote[0]["lokal"].strftime("%H:%M")
        titel = ("Frei: %s um %s Uhr, %s" % (tag_text(tag), erste, club["anzeige"]) if len(angebote) == 1
                 else "%d Zeiten frei: %s ab %s Uhr, %s" % (len(angebote), tag_text(tag), erste, club["anzeige"]))
        push = {"title": titel, "message": "\n".join(zeilen(club, angebote)), "priority": cfg["prio"], "tags": ["tennis"],
                "click": ziel(cfg, club, angebote[0]["wahl"]), "actions": knoepfe(cfg, club, angebote)}
        post.append((push, (schluessel, [s["id"] for s in dazu])))
        merke(st, jetzt, "Gemeldet: " + titel)
    if len(frei) > MAX_PUSH_PRO_LAUF:
        basis("Noch mehr ist frei geworden", "An %d weiteren Tagen oder Clubs ist etwas frei geworden. Alle Zeiten stehen in der App." % (len(frei) - MAX_PUSH_PRO_LAUF), cfg["prio"])

    if neue_tage and not war_basis and not neu_cfg:
        teile, erste_knoepfe, erstes_ziel = [], [], None
        for club, tag, _, slots in neue_tage[:4]:
            angebote = buendel(slots)
            teile.append("%s, %s:" % (tag_text(tag), club["anzeige"]))
            teile += zeilen(club, angebote, 4)
            if not erste_knoepfe:
                erste_knoepfe, erstes_ziel = knoepfe(cfg, club, angebote), ziel(cfg, club, angebote[0]["wahl"])
        post.append(({"title": "Neuer Tag im Suchzeitraum: " + ", ".join(tag_text(t) for t in sorted({t for _, t, _, _ in neue_tage})[:3]),
                      "message": "\n".join(teile), "priority": 3, "tags": ["calendar"], "click": erstes_ziel, "actions": erste_knoepfe}, None))

    if gestoppt == "sperre":
        text = "Playtomic hat die Abfragen abgelehnt. Der Wächter macht eine Pause und versucht es dann wieder."
        art = "sperre"
    elif gestoppt == "geaendert":
        text, art = "Playtomic antwortet in einer unbekannten Form. Der Wächter braucht eine Anpassung.", "geaendert"
    elif faellig and not gelesen_ok:
        text, art = "Playtomic hat gerade nicht geantwortet. Nächster Versuch beim nächsten Lauf.", "fehler"
    else:
        art = "ok"
        text = ("Aktiv. Passend frei: %d." % offen_zahl) if offen_zahl else "Aktiv. Im Moment ist nichts Passendes frei."
    kaputt = [c for c in st["clubs"].values() if c.get("err")]
    if kaputt and art == "ok":
        text += " %d Club-Link%s nicht lesbar." % (len(kaputt), "" if len(kaputt) == 1 else "s")

    if neu_cfg:
        zusatz = "Du bekommst eine Nachricht, sobald etwas Passendes frei wird." if art == "ok" else ""
        if art == "ok" and offen_zahl:
            zusatz = "Schon jetzt passend frei: %d. Die Liste steht in der App. Ab jetzt melde ich nur, was neu frei wird." % offen_zahl
        basis("Einstellungen übernommen", "%d Club%s, %d Suchzeit%s, %d Tage voraus. %s" % (
            len(cfg["clubs"]), "" if len(cfg["clubs"]) == 1 else "s", len(cfg["rules"]), "" if len(cfg["rules"]) == 1 else "en",
            cfg["ahead"], zusatz if art == "ok" else text))
    if diagnose:
        z = ["Wächter %s, %d Anfragen in diesem Lauf." % (VERSION, anfragen)]
        for c in st["clubs"].values():
            z.append(("Nicht lesbar: %s (%s)" % (c.get("slug") or c["key"], c["err"])) if c.get("err") else
                     "Club ok: %s, %d Plätze, Zeitzone %s" % (c.get("name") or c.get("slug") or c["key"], len(c.get("courts") or {}), c.get("tz") or cfg["tz"]))
        z.append(text)
        if beispiel:
            z.append("Beispiel aus Playtomic: %s. Stimmt die Uhrzeit mit der Playtomic-App überein?" % beispiel)
        basis("Diagnose", "\n".join(z))

    # --- 5. Senden. Was nicht ankam, gilt als nicht gemeldet und kommt beim nächsten Lauf wieder. ---
    for push, zurueck in post:
        ok = sende(welt, server, topic, push)
        if not ok and zurueck:
            schluessel, ids = zurueck
            eintrag = st["seen"].get(schluessel)
            if eintrag:
                eintrag["s"] = [i for i in eintrag["s"] if i not in set(ids)]
    post.clear()
    return status(art, text, frei=offen_zahl, gelesen=gelesen_ok)


def buendel_roh(eintraege):
    """Zählt Angebote (Startzeit auf einem Platz), nicht jede Länge einzeln."""
    return {(e[0], e[1]) for e in eintraege}


def _raus(welt, server, topic, post):
    ok = True
    for push, _ in post:
        ok = sende(welt, server, topic, push) and ok
    post.clear()
    return ok


# ----------------------------------------------------------------------------- Start

def lade(pfad):
    try:
        with open(pfad, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print("Gespeicherter Stand unlesbar (%s), beginne neu." % type(e).__name__)
        return {}


def speichere(pfad, st):
    os.makedirs(os.path.dirname(os.path.abspath(pfad)), exist_ok=True)
    tmp = pfad + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, pfad)


def main():
    p = argparse.ArgumentParser(description="Padel-Alarm: prüft Playtomic auf frei gewordene Plätze.")
    p.add_argument("--state", default="state.json", help="Datei für den gespeicherten Stand")
    args = p.parse_args()
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    manuell = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    st = lade(args.state)
    jetzt = datetime.now(timezone.utc)

    if not re.match(r"^[A-Za-z0-9_-]{8,60}$", topic):
        grund = "Das Geheimnis NTFY_TOPIC fehlt." if not topic else "NTFY_TOPIC darf nur Buchstaben, Ziffern, - und _ enthalten (8 bis 60 Zeichen)."
        print("::error::" + grund + " Anleitung, Schritt 5: Settings > Secrets and variables > Actions.")
        st["status"] = {"t": iso(jetzt), "art": "fehler", "text": grund + " Siehe Anleitung, Schritt 5.", "version": VERSION}
        speichere(args.state, st)
        return 1 if manuell else 0

    welt = Welt("padel-alarm/%s (privater Platz-Alarm, 1 Anfrage pro Sekunde%s)" % (VERSION, "; github.com/" + repo if repo else ""))
    try:
        s = lauf(welt, st, topic, repo, server)
        st.pop("panne", None)
        print("Status: %s (%s Anfragen an Playtomic)" % (s["text"], s.get("anfragen", 0)))
        code = 0
    except Exception:
        traceback.print_exc()
        zeile = traceback.format_exc().strip().splitlines()[-1][:160]
        st["status"] = {"t": iso(jetzt), "art": "fehler", "text": "Fehler im Wächter: " + zeile, "version": VERSION}
        if st.get("panne") != zeile:      # einmal melden, nicht bei jedem Lauf
            st["panne"] = zeile
            sende(welt, server, topic, {"title": "Der Wächter hat einen Fehler", "priority": 3, "tags": ["warning"],
                                        "message": zeile + "\nBis das behoben ist, kommen keine Alarme."})
        code = 1 if manuell else 0
    speichere(args.state, st)
    return code


if __name__ == "__main__":
    sys.exit(main())
