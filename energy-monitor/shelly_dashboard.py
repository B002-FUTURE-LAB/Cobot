#!/usr/bin/env python3
"""
Shelly Plug PM Gen3 - energy logger and consumption dashboards for one or more plugs.

Polls every configured plug's local RPC API (PM1.GetStatus) in the same cycle,
stores every reading in SQLite and serves:
    /            combined dashboard (all plugs added up)
    /plug/<id>   one dashboard per plug

Only the Python standard library is used. Python 3.8+.
Settings live in shelly.env next to this script (see shelly.env.example).

Examples
  python3 shelly_dashboard.py                      # plugs from shelly.env
  python3 shelly_dashboard.py --plug "Extension board,192.168.0.250" --plug "Robot cell,192.168.0.249"
  python3 shelly_dashboard.py --demo               # two simulated plugs
"""
import argparse
import csv
import hashlib
import io
import itertools
import json
import math
import os
import random
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------- #
# Shelly client
# --------------------------------------------------------------------------- #


class ShellyClient:
    """Minimal Gen2/Gen3 RPC-over-HTTP client with optional SHA-256 digest auth."""

    def __init__(self, ip, user="admin", password=None, timeout=4):
        self.base = f"http://{ip}"
        self.user = user
        self.password = password
        self.timeout = timeout
        self._nc = 0

    def call(self, method, **params):
        path = f"/rpc/{method}"
        if params:
            path += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(self.base + path)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code != 401 or not self.password:
                raise
            challenge = e.headers.get("WWW-Authenticate", "")
            req.add_header("Authorization", self._digest(challenge, path))
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode())

    def _digest(self, challenge, uri):
        # Shelly Gen2+ uses HTTP digest with SHA-256, user "admin", realm = device id
        fields = {}
        for part in challenge.replace("Digest ", "", 1).split(","):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                fields[k] = v.strip('"')
        h = lambda s: hashlib.sha256(s.encode()).hexdigest()
        realm, nonce = fields.get("realm", ""), fields.get("nonce", "")
        self._nc += 1
        nc = f"{self._nc:08x}"
        cnonce = os.urandom(8).hex()
        ha1 = h(f"{self.user}:{realm}:{self.password}")
        ha2 = h(f"GET:{uri}")
        resp = h(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
        return (f'Digest username="{self.user}", realm="{realm}", nonce="{nonce}", '
                f'uri="{uri}", algorithm=SHA-256, response="{resp}", qop=auth, '
                f'nc={nc}, cnonce="{cnonce}"')

    def status(self):
        return self.call("PM1.GetStatus", id=0)

    def info(self):
        return self.call("Shelly.GetDeviceInfo")



class DemoClient:
    """Fake plug. Profile 0: extension board with a cyclic machine; 1: robot cell."""

    def __init__(self, profile=0):
        self.profile = profile
        self.energy = 1234.5 if profile == 0 else 456.7
        self.last = time.time()

    def status(self):
        now = time.time()
        t = now / 60
        if self.profile == 0:
            base = 18 + 4 * math.sin(t / 7)
            load = 140 if math.sin(t / 3) > 0.2 else 6
            spike = 900 if random.random() < 0.03 else 0
        else:
            base = 35 + 3 * math.sin(t / 11)
            load = 60 + 50 * abs(math.sin(t * 2.5)) if math.sin(t / 5) > -0.3 else 0
            spike = 0
        p = max(0, base + load + spike + random.gauss(0, 2))
        v = 230 + random.gauss(0, 1.2)
        pf = 0.93 if self.profile == 0 else 0.81
        self.energy += p * (now - self.last) / 3600
        self.last = now
        return {"id": 0, "voltage": round(v, 1), "current": round(p / v / pf, 3),
                "apower": round(p, 1), "aprtpower": round(p / pf, 1), "pf": pf,
                "freq": 50.0, "aenergy": {"total": round(self.energy, 3)}}

    def info(self):
        return {"name": f"Demo plug {self.profile + 1}", "model": "S3PL-00112EU",
                "id": f"demo{self.profile + 1}", "ver": "demo", "gen": 3}


class Plug:
    """One configured plug. `id` (p1, p2, ...) is what the database stores, so the
    display name can be changed at any time without touching the history."""

    def __init__(self, pid, name, client, address=""):
        self.id, self.name, self.client, self.address = pid, name, client, address
        self.latest = None
        self.latest_ts = 0
        self.error = None
        self.info = {}

    def public(self, interval):
        online = self.latest is not None and time.time() - self.latest_ts < max(10, 4 * interval)
        return {"id": self.id, "name": self.name, "address": self.address, "online": online,
                "ts": self.latest_ts, "status": self.latest, "error": self.error, "device": self.info}


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    plug      TEXT NOT NULL,      -- plug id from the settings (p1, p2, ...)
    ts        REAL NOT NULL,      -- unix seconds, same value for all plugs of one poll cycle
    apower    REAL,               -- W
    voltage   REAL,               -- V
    current   REAL,               -- A
    pf        REAL,
    freq      REAL,               -- Hz
    aprtpower REAL,               -- VA
    energy_wh REAL,               -- plug's lifetime counter, Wh
    delta_wh  REAL,               -- energy since previous reading of this plug, Wh
    ret_energy_wh REAL,           -- returned-energy counter, Wh
    errors    TEXT,               -- comma separated error flags from the plug, if any
    raw       TEXT,               -- full JSON reply, so nothing the plug sends is lost
    PRIMARY KEY (plug, ts)
);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts);
"""
COLS = ("ts", "apower", "voltage", "current", "pf", "freq", "aprtpower", "energy_wh",
        "delta_wh", "ret_energy_wh", "errors", "raw")


class Store:
    def __init__(self, path, legacy_plug="p1"):
        self.path = path
        self.lock = threading.Lock()
        self.prev = {}                     # plug -> (ts, energy_wh)
        self._life = {}                    # scope -> incremental lifetime totals
        self._life_lock = threading.Lock()
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")       # safe concurrent read while logging
            self._migrate(c, legacy_plug)
            c.executescript(SCHEMA)

    def _migrate(self, c, legacy_plug):
        """Databases from the single-plug version have no plug column: move them over."""
        have = {r[1] for r in c.execute("PRAGMA table_info(readings)")}
        if not have or "plug" in have:
            return
        log(f"Upgrading database to multi-plug format, existing readings are assigned to '{legacy_plug}'")
        for col, typ in (("ret_energy_wh", "REAL"), ("errors", "TEXT"), ("raw", "TEXT")):
            if col not in have:
                c.execute(f"ALTER TABLE readings ADD COLUMN {col} {typ}")
        c.execute("ALTER TABLE readings RENAME TO readings_v1")
        c.execute("DROP INDEX IF EXISTS idx_ts")
        c.executescript(SCHEMA)
        c.execute(f"INSERT INTO readings (plug, {', '.join(COLS)}) "
                  f"SELECT ?, {', '.join(COLS)} FROM readings_v1", (legacy_plug,))
        c.execute("DROP TABLE readings_v1")
        c.commit()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        return c

    def _prev(self, plug):
        if plug not in self.prev:
            with self._conn() as c:
                r = c.execute("SELECT ts, energy_wh FROM readings WHERE plug=? AND energy_wh IS NOT NULL "
                              "ORDER BY ts DESC LIMIT 1", (plug,)).fetchone()
            self.prev[plug] = (r["ts"], r["energy_wh"]) if r else (None, None)
        return self.prev[plug]

    def insert_cycle(self, ts, results):
        """results: list of (plug_id, status_dict) polled in the same cycle."""
        rows = []
        for plug, s in results:
            e = (s.get("aenergy") or {}).get("total")
            pts, pe = self._prev(plug)
            delta = 0.0
            if e is not None and pe is not None:
                delta = e - pe
                # most the plug can meter in the gap: 3680 W rating, plus 10 % and 1 Wh slack
                limit = 3680 * 1.1 * max(ts - pts, 1) / 3600 + 1
                if delta < 0 or delta > limit:   # counter reset or a different device
                    delta = 0.0
            if e is not None:
                self.prev[plug] = (ts, e)
            rows.append((plug, ts, s.get("apower"), s.get("voltage"), s.get("current"), s.get("pf"),
                         s.get("freq"), s.get("aprtpower"), e, delta,
                         (s.get("ret_aenergy") or {}).get("total"),
                         ",".join(s.get("errors") or []) or None,
                         json.dumps(s, separators=(",", ":"))))
        if not rows:
            return
        with self.lock, self._conn() as c:
            c.executemany(f"INSERT OR REPLACE INTO readings (plug, {', '.join(COLS)}) "
                          f"VALUES ({','.join('?' * (len(COLS) + 1))})", rows)

    def query(self, sql, args=()):
        with self._conn() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def iterate(self, sql, args=()):
        c = self._conn()
        try:
            for r in c.execute(sql, args):
                yield r
        finally:
            c.close()

    @staticmethod
    def src(scope, start=0, end=1e12):
        """A sub-query with one row per poll cycle for `scope` ('all' or a plug id),
        plus its arguments. 'all' adds the plugs up per cycle, so sums are exact."""
        if scope == "all":
            return ("(SELECT ts, SUM(apower) apower, SUM(aprtpower) aprtpower, AVG(voltage) voltage, "
                    "SUM(current) current, AVG(freq) freq, SUM(delta_wh) delta_wh, "
                    "SUM(apower)/NULLIF(SUM(aprtpower),0) pf, COUNT(*) nplugs "
                    "FROM readings WHERE ts>=? AND ts<? GROUP BY ts)", (start, end))
        return ("(SELECT ts, apower, aprtpower, voltage, current, freq, delta_wh, pf, energy_wh, "
                "ret_energy_wh, errors FROM readings WHERE plug=? AND ts>=? AND ts<?)", (scope, start, end))

    def lifetime(self, scope, interval):
        """Totals since the first reading, updated incrementally (only new rows are read)."""
        gap_ok = max(120, 10 * interval)
        with self._life_lock:
            L = self._life.setdefault(scope, {"last": -1, "wh": 0.0, "n": 0, "peak": None, "peak_ts": None,
                                              "first": None, "covered_s": 0.0})
            src, args = self.src(scope, L["last"] + 1e-6)
            for ts, p, wh in self.iterate(f"SELECT ts, apower, delta_wh FROM {src} ORDER BY ts", args):
                if L["first"] is None:
                    L["first"] = ts
                elif ts - L["last"] <= gap_ok:
                    L["covered_s"] += ts - L["last"]
                L["last"] = ts
                L["n"] += 1
                L["wh"] += wh or 0
                if p is not None and (L["peak"] is None or p > L["peak"]):
                    L["peak"], L["peak_ts"] = p, ts
            out = dict(L)
        out["last_ts"] = out.pop("last") if out["first"] is not None else None
        hours = (out["covered_s"] or 0) / 3600
        out["avg"] = out["wh"] / hours if hours > 0.01 else None
        return out


# --------------------------------------------------------------------------- #
# Poller
# --------------------------------------------------------------------------- #


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def complete_status(s):
    """Some firmware versions leave out apparent power and power factor. Work them out
    from voltage x current, so the dashboard and the database always have them."""
    v, i, p = s.get("voltage"), s.get("current"), s.get("apower")
    if s.get("aprtpower") is None and v is not None and i is not None:
        s["aprtpower"] = round(v * i, 1)
    if s.get("pf") is None and p is not None and s.get("aprtpower"):
        s["pf"] = round(min(1.0, abs(p) / s["aprtpower"]), 2)
    return s


class Poller(threading.Thread):
    """Polls all plugs at the same moment each cycle and stores them under one timestamp."""

    def __init__(self, plugs, store, interval):
        super().__init__(daemon=True)
        self.plugs, self.store, self.interval = plugs, store, interval
        self.pool = ThreadPoolExecutor(max_workers=max(1, len(plugs)))

    def _poll(self, plug):
        try:
            if not plug.info:
                plug.info = plug.client.info()
            s = complete_status(plug.client.status())
            if plug.error or plug.latest is None:
                log(f"{plug.name} ({plug.id}): reachable, power {s.get('apower')} W")
            plug.error = None
            return s
        except Exception as e:  # keep running through Wi-Fi drops
            if plug.error is None:
                log(f"{plug.name} ({plug.id}): not reachable: {type(e).__name__}: {e} (retrying)")
            plug.error = f"{type(e).__name__}: {e}"
            return None

    def run(self):
        while True:
            t0 = round(time.time(), 3)
            statuses = list(self.pool.map(self._poll, self.plugs))
            results = []
            for plug, s in zip(self.plugs, statuses):
                if s is not None:
                    plug.latest, plug.latest_ts = s, t0
                    results.append((plug.id, s))
            try:
                self.store.insert_cycle(t0, results)
            except Exception as e:
                log(f"Database write failed: {e}")
            time.sleep(max(0.2, self.interval - (time.time() - t0)))


# --------------------------------------------------------------------------- #
# Excel export (.xlsx written with the standard library, rows streamed)
# --------------------------------------------------------------------------- #

import datetime as _dt
import re as _re
import tempfile
import zipfile

EXCEL_MAX_ROWS = 1_048_575          # data rows per sheet (one row is the header)
_BAD_XML = _re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_STYLE = {"s": 0, "n": 0, "h": 1, "dt": 2, "date": 3, "n3": 4, "n2": 5, "n1": 6, "dtm": 7, "b": 8}
_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _col(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _esc(v):
    v = _BAD_XML.sub("", str(v))
    return v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def excel_time(ts):
    """Unix seconds -> Excel serial number in local time."""
    return (ts + time.localtime(ts).tm_gmtoff) / 86400 + 25569


def excel_date(text):
    """'YYYY-MM-DD' or 'YYYY-MM-DD HH' -> Excel serial number."""
    d = _dt.datetime.strptime(text, "%Y-%m-%d %H" if len(text) > 10 else "%Y-%m-%d")
    return (d - _dt.datetime(1899, 12, 30)).total_seconds() / 86400


class XlsxWriter:
    def __init__(self, path):
        self.zf = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED)
        self.sheets = []            # (name, last_col_letter, n_rows, autofilter)

    def add_sheet(self, name, header, rows, types, widths, autofilter=True):
        """rows: iterable of lists. A cell can be a plain value (typed by `types`)
        or a (value, type) tuple to override. None leaves the cell empty."""
        idx = len(self.sheets) + 1
        cols = [_col(i) for i in range(len(header))]
        with self.zf.open(f"xl/worksheets/sheet{idx}.xml", "w", force_zip64=True) as f:
            w = lambda s: f.write(s.encode("utf-8"))
            w(f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<worksheet xmlns="{_NS}">'
              '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
              'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>')
            for i, wd in enumerate(widths):
                w(f'<col min="{i+1}" max="{i+1}" width="{wd}" customWidth="1"/>')
            w('</cols><sheetData><row r="1">')
            for c, h in zip(cols, header):
                w(f'<c r="{c}1" s="1" t="inlineStr"><is><t>{_esc(h)}</t></is></c>')
            w("</row>")
            n = 1
            buf = []
            for row in rows:
                n += 1
                buf.append(f'<row r="{n}">')
                for c, t, v in zip(cols, types, row):
                    if isinstance(v, tuple):
                        v, t = v
                    if v is None or v == "":
                        continue
                    st = _STYLE[t]
                    if t in ("s", "b") or isinstance(v, str):
                        buf.append(f'<c r="{c}{n}" s="{st}" t="inlineStr"><is><t>{_esc(v)}</t></is></c>')
                    else:
                        buf.append(f'<c r="{c}{n}" s="{st}"><v>{float(v)!r}</v></c>'
                                   if isinstance(v, float) else f'<c r="{c}{n}" s="{st}"><v>{v}</v></c>')
                buf.append("</row>")
                if len(buf) > 5000:
                    w("".join(buf))
                    buf = []
            w("".join(buf))
            w("</sheetData>")
            if autofilter and n > 1:
                w(f'<autoFilter ref="A1:{cols[-1]}{n}"/>')
            w("</worksheet>")
        self.sheets.append((name, cols[-1], n, autofilter and n > 1))
        return n - 1

    def close(self):
        z, n = self.zf, len(self.sheets)
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                             for i in range(1, n + 1)) + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rId1" Type="{_RNS}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="{_RNS}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                             for i in range(1, n + 1))
                   + f'<Relationship Id="rId{n+1}" Type="{_RNS}/styles" Target="styles.xml"/></Relationships>')
        names = "".join(f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">'
                        f"'{_esc(nm)}'!$A$1:${lc}${rows}</definedName>"
                        for i, (nm, lc, rows, af) in enumerate(self.sheets) if af)
        z.writestr("xl/workbook.xml",
                   f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<workbook xmlns="{_NS}" xmlns:r="{_RNS}"><sheets>'
                   + "".join(f'<sheet name="{_esc(nm)}" sheetId="{i}" r:id="rId{i}"/>'
                             for i, (nm, *_r) in enumerate(self.sheets, 1))
                   + "</sheets>" + (f"<definedNames>{names}</definedNames>" if names else "") + "</workbook>")
        z.writestr("xl/styles.xml",
                   f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<styleSheet xmlns="{_NS}">'
                   '<numFmts count="6"><numFmt numFmtId="164" formatCode="yyyy-mm-dd hh:mm:ss"/>'
                   '<numFmt numFmtId="165" formatCode="yyyy-mm-dd"/><numFmt numFmtId="166" formatCode="0.000"/>'
                   '<numFmt numFmtId="167" formatCode="0.00"/><numFmt numFmtId="168" formatCode="0.0"/>'
                   '<numFmt numFmtId="169" formatCode="yyyy-mm-dd hh:mm"/></numFmts>'
                   '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
                   '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
                   '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
                   '<fill><patternFill patternType="solid"><fgColor rgb="FFDDEBF7"/><bgColor indexed="64"/></patternFill></fill></fills>'
                   '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                   '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="9"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
                   + "".join(f'<xf numFmtId="{i}" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
                             for i in (164, 165, 166, 167, 168, 169))
                   + '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
                   '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        z.close()


RESOLUTIONS = {"raw": 0, "1m": 60, "15m": 900, "1h": 3600}


def parse_day(text, end=False):
    """'YYYY-MM-DD' -> unix seconds at local midnight (end=True: next midnight)."""
    d = _dt.datetime.strptime(text, "%Y-%m-%d")
    if end:
        d += _dt.timedelta(days=1)
    return time.mktime(d.timetuple())


def slug(text):
    s = "".join(ch.lower() if ch.isalnum() else "-" for ch in text).strip("-")
    while "--" in s:
        s = s.replace("--", "-")
    return s or "plug"


def build_excel(store, path, start, end, res, cfg, plugs, scope="all"):
    """Write the workbook for one plug or for all plugs combined.
    Returns (resolution actually used, number of rows in the Readings sheet)."""
    names = {p.id: p.name for p in plugs}
    found = [r["plug"] for r in store.query(
        "SELECT DISTINCT plug FROM readings WHERE ts>=? AND ts<? ORDER BY plug", (start, end))]
    ids = [p.id for p in plugs] + [i for i in found if i not in names]
    label = lambda i: names.get(i, i)
    combined = scope == "all"
    src, sargs = store.src(scope, start, end)

    n_cycles = store.query(f"SELECT COUNT(*) n FROM {src}", sargs)[0]["n"]
    used, note = res, ""
    if res == "raw" and n_cycles > EXCEL_MAX_ROWS:
        used, note = "1m", f"{n_cycles:,} raw readings exceed Excel's row limit, so 1-minute averages are exported. "
    if used == "1m" and (end - start) / 60 > EXCEL_MAX_ROWS:
        used, note = "15m", note + "Range too long for 1-minute rows, 15-minute averages are used. "
    if used == "15m" and (end - start) / 900 > EXCEL_MAX_ROWS:
        used = "1h"

    tot = store.query(f"SELECT SUM(delta_wh) wh, AVG(apower) avg, MAX(apower) peak, MIN(apower) minp, "
                      f"AVG(voltage) v, MIN(ts) first, MAX(ts) last FROM {src}", sargs)[0]
    kwh = (tot["wh"] or 0) / 1000
    peak_ts = None
    if tot["peak"] is not None:
        peak_ts = store.query(f"SELECT ts FROM {src} WHERE apower=? LIMIT 1", sargs + (tot["peak"],))[0]["ts"]

    xw = XlsxWriter(path)
    what = "All plugs combined" if combined else f"{label(scope)} ({scope})"
    dev = next((p.info for p in plugs if p.id == scope), {}) if not combined else {}
    rows = [
        [("Shelly Plug PM Gen3 energy export", "b"), None, None],
        ["Dashboard", what, None],
    ]
    if dev:
        rows.append(["Device", f"{dev.get('model') or ''} {dev.get('id') or ''}".strip(), None])
    rows += [
        ["Generated", (excel_time(time.time()), "dt"), None],
        ["Period from", (excel_time(start), "dt"), None],
        ["Period to", (excel_time(end), "dt"), None],
        ["First reading in period", (excel_time(tot["first"]), "dt") if tot["first"] else "none", None],
        ["Last reading in period", (excel_time(tot["last"]), "dt") if tot["last"] else "none", None],
        [None, None, None],
        [("Energy", "b"), None, None],
        ["Energy consumed (kWh)", (kwh, "n3"), None],
        ["Cost (€)", (kwh * cfg.price, "n2"), None],
        ["CO₂ estimate (kg)", (kwh * cfg.co2, "n3"), None],
        ["Price used (€/kWh)", (cfg.price, "n3"), None],
        ["CO₂ factor used (kg/kWh)", (cfg.co2, "n3"), None],
    ]
    if combined:
        per = {r["plug"]: r["wh"] or 0 for r in store.query(
            "SELECT plug, SUM(delta_wh) wh FROM readings WHERE ts>=? AND ts<? GROUP BY plug", (start, end))}
        total_wh = sum(per.values()) or 1
        rows += [[None, None, None], [("Per plug", "b"), ("kWh", "b"), ("Share", "b")]]
        for i in ids:
            rows.append([label(i), (per.get(i, 0) / 1000, "n3"),
                         f"{100 * per.get(i, 0) / total_wh:.1f} %"])
    rows += [
        [None, None, None],
        [("Power" + (" (all plugs added up)" if combined else ""), "b"), None, None],
        ["Average power (W)", (tot["avg"], "n1"), None],
        ["Peak power (W)", (tot["peak"], "n1"), None],
        ["Peak at", (excel_time(peak_ts), "dt") if peak_ts else None, None],
        ["Minimum power (W)", (tot["minp"], "n1"), None],
        ["Average voltage (V)", (tot["v"], "n1"), None],
        [None, None, None],
        [("Export", "b"), None, None],
        ["Poll cycles in period", (n_cycles, "n"), None],
        ["Readings sheet resolution", {"raw": "every reading", "1m": "1-minute averages",
                                       "15m": "15-minute averages", "1h": "hourly averages"}[used], None],
        ["Note", note.strip() or "Energy figures come from each plug's own energy counter (aenergy.total).", None],
    ]
    xw.add_sheet("Summary", ["Item", "Value", ""], rows, ["s", "s", "s"], [30, 40, 12], autofilter=False)

    # per-plug energy columns for the combined workbook
    pivot_wh = ", ".join(f"SUM(CASE WHEN plug=? THEN delta_wh END) w{n}" for n in range(len(ids)))
    pivot_w = ", ".join(f"SUM(CASE WHEN plug=? THEN apower END) p{n}" for n in range(len(ids)))

    def grouped(fmt):
        """dict key -> row with totals (from per-cycle sums) and per-plug Wh."""
        out = {}
        for r in store.iterate(
                f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') k, SUM(delta_wh) wh, AVG(apower) a, "
                f"MAX(apower) p, MIN(apower) m, AVG(voltage) v, COUNT(*) n FROM {src} GROUP BY k ORDER BY k", sargs):
            out[r["k"]] = dict(r)
        if combined and ids:
            for r in store.iterate(
                    f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') k, {pivot_wh} "
                    f"FROM readings WHERE ts>=? AND ts<? GROUP BY k", tuple(ids) + (start, end)):
                if r["k"] in out:
                    out[r["k"]]["per"] = [r[f"w{n}"] or 0 for n in range(len(ids))]
        return out

    plug_cols = [f"{label(i)} (kWh)" for i in ids] if combined else []
    day = grouped("%Y-%m-%d")

    def day_rows():
        for k, r in day.items():
            e = (r["wh"] or 0) / 1000
            per = [w / 1000 for w in r.get("per", [0] * len(ids))] if combined else []
            yield [excel_date(k), e] + per + [e * cfg.price, e * cfg.co2, r["a"], r["p"], r["m"], r["v"], r["n"]]
    xw.add_sheet("Daily", ["Date", "Energy (kWh)"] + plug_cols + ["Cost (€)", "CO₂ (kg)", "Avg power (W)",
                 "Peak power (W)", "Min power (W)", "Avg voltage (V)", "Readings"], day_rows(),
                 ["date", "n3"] + ["n3"] * len(plug_cols) + ["n2", "n3", "n1", "n1", "n1", "n1", "n"],
                 [12, 13] + [max(14, len(c) + 2) for c in plug_cols] + [10, 10, 14, 15, 14, 15, 10])

    hour = grouped("%Y-%m-%d %H")
    hplug_cols = [f"{label(i)} (Wh)" for i in ids] if combined else []

    def hour_rows():
        for k, r in hour.items():
            per = r.get("per", [0] * len(ids)) if combined else []
            yield [excel_date(k), r["wh"] or 0] + per + [(r["wh"] or 0) / 1000 * cfg.price, r["a"], r["p"], r["m"], r["n"]]
    xw.add_sheet("Hourly", ["Hour", "Energy (Wh)"] + hplug_cols + ["Cost (€)", "Avg power (W)",
                 "Peak power (W)", "Min power (W)", "Readings"], hour_rows(),
                 ["dtm", "n1"] + ["n1"] * len(hplug_cols) + ["n3", "n1", "n1", "n1", "n"],
                 [17, 12] + [max(12, len(c) + 2) for c in hplug_cols] + [10, 14, 15, 14, 10])

    if combined:
        pw_cols = [f"{label(i)} (W)" for i in ids]
        cycle_sql = (f"SELECT ts, SUM(apower) tot, {pivot_w}, SUM(delta_wh) wh, COUNT(*) np "
                     f"FROM readings WHERE ts>=? AND ts<? GROUP BY ts")
        cycle_args = tuple(ids) + (start, end)
        if used == "raw":
            def raw_rows():
                for r in store.iterate(cycle_sql + " ORDER BY ts", cycle_args):
                    yield [excel_time(r[0]), r[1]] + list(r[2:2 + len(ids)]) + [r[-2], r[-1]]
            n_rows = xw.add_sheet("Readings", ["Time", "Total power (W)"] + pw_cols +
                                  ["Energy since previous (Wh)", "Plugs reporting"], raw_rows(),
                                  ["dt", "n1"] + ["n1"] * len(ids) + ["n3", "n"],
                                  [20, 15] + [max(12, len(c) + 2) for c in pw_cols] + [22, 15])
        else:
            b = RESOLUTIONS[used]
            avg_cols = ", ".join(f"AVG(p{n})" for n in range(len(ids)))

            def agg_rows():
                for r in store.iterate(
                        f"SELECT CAST(ts/? AS INT)*? t, AVG(tot), MIN(tot), MAX(tot), {avg_cols}, SUM(wh), COUNT(*) "
                        f"FROM ({cycle_sql}) GROUP BY CAST(ts/? AS INT) ORDER BY t", (b, b) + cycle_args + (b,)):
                    yield [excel_time(r[0])] + list(r[1:])
            n_rows = xw.add_sheet("Readings", ["Interval start", "Avg total (W)", "Min total (W)", "Max total (W)"] +
                                  [f"Avg {c}" for c in pw_cols] + ["Energy (Wh)", "Poll cycles"], agg_rows(),
                                  ["dt", "n1", "n1", "n1"] + ["n1"] * len(ids) + ["n3", "n"],
                                  [20, 14, 14, 14] + [max(14, len(c) + 6) for c in pw_cols] + [12, 12])
    elif used == "raw":
        def raw_rows():
            for r in store.iterate(
                    "SELECT ts, apower, aprtpower, voltage, current, pf, freq, energy_wh, delta_wh, "
                    "ret_energy_wh, errors FROM readings WHERE plug=? AND ts>=? AND ts<? ORDER BY ts",
                    (scope, start, end)):
                yield [excel_time(r[0])] + list(r[1:])
        n_rows = xw.add_sheet(
            "Readings", ["Time", "Power (W)", "Apparent power (VA)", "Voltage (V)", "Current (A)", "Power factor",
                         "Frequency (Hz)", "Energy counter (Wh)", "Energy since previous (Wh)",
                         "Returned energy counter (Wh)", "Errors"], raw_rows(),
            ["dt", "n1", "n1", "n1", "n3", "n2", "n1", "n3", "n3", "n3", "s"],
            [20, 11, 18, 11, 11, 12, 14, 18, 22, 25, 20])
    else:
        b = RESOLUTIONS[used]

        def agg_rows():
            for r in store.iterate(
                    "SELECT CAST(ts/? AS INT)*? t, AVG(apower), MIN(apower), MAX(apower), AVG(voltage), "
                    "AVG(current), AVG(pf), SUM(delta_wh), COUNT(*) FROM readings WHERE plug=? AND ts>=? AND ts<? "
                    "GROUP BY CAST(ts/? AS INT) ORDER BY t", (b, b, scope, start, end, b)):
                yield [excel_time(r[0])] + list(r[1:])
        n_rows = xw.add_sheet(
            "Readings", ["Interval start", "Avg power (W)", "Min power (W)", "Max power (W)", "Avg voltage (V)",
                         "Avg current (A)", "Avg power factor", "Energy (Wh)", "Readings"], agg_rows(),
            ["dt", "n1", "n1", "n1", "n1", "n3", "n2", "n3", "n"], [20, 14, 14, 14, 15, 15, 16, 12, 10])
    xw.close()
    return used, n_rows


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #


def local_midnight(ts=None):
    lt = time.localtime(ts or time.time())
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def combined_live(plugs, interval):
    on = [p for p in plugs if p.public(interval)["online"] and p.latest]
    if not on:
        return None
    g = lambda k: [p.latest.get(k) for p in on if p.latest.get(k) is not None]
    P, S = sum(g("apower")), sum(g("aprtpower"))
    e = [((p.latest.get("aenergy") or {}).get("total")) for p in on]
    return {"apower": round(P, 1), "aprtpower": round(S, 1) if S else None,
            "pf": round(P / S, 2) if S else None,
            "voltage": round(sum(g("voltage")) / len(g("voltage")), 1) if g("voltage") else None,
            "current": round(sum(g("current")), 3), "freq": round(sum(g("freq")) / len(g("freq")), 2) if g("freq") else None,
            "aenergy": {"total": sum(x for x in e if x is not None)}, "online": len(on), "of": len(plugs)}


def make_handler(poller, store, cfg, plugs):
    by_id = {p.id: p for p in plugs}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body, ctype="application/json", code=200, extra=None):
            if isinstance(body, (dict, list)):
                body = json.dumps(body)
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            scope = q.get("scope", "all")
            if scope != "all" and scope not in by_id:
                return self.send({"error": f"unknown plug '{scope}'"}, code=404)
            try:
                if u.path == "/" or (u.path.startswith("/plug/") and u.path[6:].strip("/") in by_id):
                    return self.send(DASHBOARD_HTML, "text/html; charset=utf-8")
                route = {
                    "/api/config": self.config, "/api/live": self.live, "/api/power": self.power,
                    "/api/energy": self.energy, "/api/summary": self.summary, "/api/range": self.data_range,
                    "/api/insights": self.insights,
                    "/api/export.csv": self.export_csv, "/api/export.xlsx": self.export_xlsx,
                }.get(u.path)
                if route:
                    route(q, scope)
                else:
                    self.send({"error": "not found"}, code=404)
            except Exception as e:
                self.send({"error": f"{type(e).__name__}: {e}"}, code=500)

        def config(self, q, scope):
            self.send({"plugs": [{"id": p.id, "name": p.name} for p in plugs], "price": cfg.price,
                       "gauge_max": cfg.gauge_max,
                       "co2": cfg.co2, "interval": cfg.interval, "demo": cfg.demo})

        def live(self, q, scope):
            ps = [p.public(cfg.interval) for p in plugs]
            if scope == "all":
                comb = combined_live(plugs, cfg.interval)
                ts = max((p["ts"] for p in ps if p["online"]), default=0)
                self.send({"scope": "all", "online": comb is not None, "status": comb, "ts": ts, "plugs": ps,
                           "error": "; ".join(f"{p['name']}: {p['error']}" for p in ps if p["error"]) or None})
            else:
                me = by_id[scope].public(cfg.interval)
                self.send({"scope": scope, "online": me["online"], "status": me["status"], "ts": me["ts"],
                           "device": me["device"], "error": me["error"], "plugs": ps})

        def power(self, q, scope):
            minutes = min(int(q.get("minutes", 60)), 60 * 24 * 31)
            since = time.time() - minutes * 60
            bucket = max(cfg.interval, minutes * 60 / 400)   # ~400 points max
            src, a = store.src(scope, since)
            pts = store.query(
                f"SELECT CAST(ts/? AS INT)*? AS t, AVG(apower) AS avg, MAX(apower) AS max, MIN(apower) AS min "
                f"FROM {src} GROUP BY CAST(ts/? AS INT) ORDER BY t", (bucket, bucket) + a + (bucket,))
            out = {"bucket": bucket, "points": pts}
            if scope == "all":
                series = {p.id: [] for p in plugs}
                for r in store.iterate(
                        "SELECT plug, CAST(ts/? AS INT)*? AS t, AVG(apower) AS avg FROM readings WHERE ts>=? "
                        "GROUP BY plug, CAST(ts/? AS INT) ORDER BY t", (bucket, bucket, since, bucket)):
                    if r["plug"] in series:
                        series[r["plug"]].append({"t": r["t"], "avg": r["avg"]})
                out["series"] = series
            self.send(out)

        def energy(self, q, scope):
            if q.get("bucket", "hour") == "hour":
                since, fmt = local_midnight(), "%H"
            else:
                since, fmt = local_midnight() - (int(q.get("days", 14)) - 1) * 86400, "%Y-%m-%d"
            src, a = store.src(scope, since)
            rows = store.query(f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') AS k, SUM(delta_wh) AS wh, "
                               f"MAX(apower) AS peak FROM {src} GROUP BY k ORDER BY k", a)
            if scope == "all":
                per = {}
                for r in store.iterate(f"SELECT strftime('{fmt}', ts, 'unixepoch', 'localtime') AS k, plug, "
                                       "SUM(delta_wh) AS wh FROM readings WHERE ts>=? GROUP BY k, plug", (since,)):
                    per.setdefault(r["k"], {})[r["plug"]] = r["wh"] or 0
                for r in rows:
                    r["by_plug"] = per.get(r["k"], {})
            self.send({"rows": rows})

        def summary(self, q, scope):
            m = local_midnight()
            src, a = store.src(scope, m)
            day = store.query(f"SELECT SUM(delta_wh) wh, MAX(apower) peak, AVG(apower) avg FROM {src}", a)[0]
            src_y, a_y = store.src(scope, m - 86400, m)
            yday = store.query(f"SELECT SUM(delta_wh) wh FROM {src_y}", a_y)[0]
            src_w, a_w = store.src(scope, m - 6 * 86400)
            week = store.query(f"SELECT SUM(delta_wh) wh FROM {src_w}", a_w)[0]
            # base load: 5th percentile of power over the last 24 h
            src_d, a_d = store.src(scope, time.time() - 86400)
            n = store.query(f"SELECT COUNT(*) n FROM {src_d} WHERE apower IS NOT NULL", a_d)[0]["n"]
            base = None
            if n:
                base = store.query(f"SELECT apower FROM {src_d} WHERE apower IS NOT NULL ORDER BY apower "
                                   f"LIMIT 1 OFFSET ?", a_d + (int(n * 0.05),))[0]["apower"]
            out = {"today": day, "yesterday_wh": yday["wh"], "week_wh": week["wh"], "baseload_w": base,
                   "lifetime": store.lifetime(scope, cfg.interval)}
            if scope == "all":
                out["today_by_plug"] = {r["plug"]: r["wh"] or 0 for r in store.query(
                    "SELECT plug, SUM(delta_wh) wh FROM readings WHERE ts>=? GROUP BY plug", (m,))}
            self.send(out)

        def insights(self, q, scope):
            """Everything the extra visuals need, in one request (refreshed about once a minute)."""
            now, m = time.time(), local_midnight()
            day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t))
            today, yday = day(now), day(m - 3600)

            # 1. energy per 15-minute slot for today and the 7 days before -> daily profiles
            src, a = store.src(scope, m - 7 * 86400)
            slots, cover = {}, {}
            for r in store.iterate(
                    f"SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') d, "
                    f"CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) * 4 + "
                    f"CAST(strftime('%M', ts, 'unixepoch', 'localtime') AS INT) / 15 s, "
                    f"SUM(delta_wh) wh FROM {src} GROUP BY d, s", a):
                slots.setdefault(r["d"], [0.0] * 96)[r["s"]] = r["wh"] or 0
                cover[r["d"]] = cover.get(r["d"], 0) + 1
            cum = lambda v: [round(x / 1000, 5) for x in itertools.accumulate(v)]
            full = [d for d in slots if d != today and cover[d] >= 88]          # days with >= 22 h of data
            usual = None
            if full:
                usual = cum([sum(slots[d][i] for d in full) / len(full) for i in range(96)])
            now_slot = int((now - m) // 900)
            profile = {"today": cum(slots.get(today, [0.0] * 96))[:now_slot + 1],
                       "yesterday": cum(slots[yday]) if yday in slots and cover[yday] >= 88 else None,
                       "usual": usual, "usual_days": len(full), "now_slot": now_slot,
                       "now_frac": ((now - m) % 900) / 900}
            daily_kwh = [sum(slots[d]) / 1000 for d in full]

            # 2. heatmap: Wh per hour for the last 14 days (None = no data in that hour)
            hsrc, ha = store.src(scope, m - 13 * 86400)
            heat = {}
            for r in store.iterate(
                    f"SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') d, "
                    f"CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) h, SUM(delta_wh) wh "
                    f"FROM {hsrc} GROUP BY d, h", ha):
                heat.setdefault(r["d"], [None] * 24)[r["h"]] = round(r["wh"] or 0, 2)
            days14 = [day(m - i * 86400 + 43200) for i in range(13, -1, -1)]

            # 3. power distribution over the last 24 h (share of time per power band)
            dsrc, da = store.src(scope, now - 86400)
            vals = sorted(r[0] for r in store.iterate(f"SELECT apower FROM {dsrc} WHERE apower IS NOT NULL", da))
            dist, base = None, None
            if vals:
                base = vals[int(len(vals) * 0.05)]
                top = vals[min(len(vals) - 1, int(len(vals) * 0.995))]
                p = 10 ** math.floor(math.log10(max(top, 1)))
                step = next(s * p for s in (0.05, 0.1, 0.2, 0.25, 0.5, 1, 2) if top / (s * p) <= 24)
                n = int(math.ceil(max(top, step) / step))
                counts = [0] * n
                for v in vals:
                    counts[min(n - 1, int(max(v, 0) // step))] += 1
                rng = store.query(f"SELECT MIN(ts) a, MAX(ts) b FROM {dsrc}", da)[0]
                span_h = min(24.0, ((rng["b"] or 0) - (rng["a"] or 0)) / 3600)
                dist = {"step": step, "bins": [{"from": i * step, "share": c / len(vals),
                                                "hours": c / len(vals) * span_h} for i, c in enumerate(counts)]}

            # 4. voltage over the last 24 h, 5-minute buckets
            volt = store.query(
                f"SELECT CAST(ts/300 AS INT)*300 t, AVG(voltage) avg, MIN(voltage) min, MAX(voltage) max "
                f"FROM {dsrc} WHERE voltage IS NOT NULL GROUP BY CAST(ts/300 AS INT) ORDER BY t", da)

            # 5. gauge scale, today's split into standby and active, projections
            psrc, pa = store.src(scope, m - 6 * 86400)
            peak7 = store.query(f"SELECT MAX(apower) p FROM {psrc}", pa)[0]["p"]
            n7 = store.query(f"SELECT COUNT(*) n FROM {psrc} WHERE apower IS NOT NULL", pa)[0]["n"]
            p99 = store.query(f"SELECT apower FROM {psrc} WHERE apower IS NOT NULL ORDER BY apower LIMIT 1 OFFSET ?",
                              pa + (int(n7 * 0.99),))[0]["apower"] if n7 else None
            tsrc, ta = store.src(scope, m)
            t = store.query(f"SELECT SUM(delta_wh) wh, MIN(ts) a, MAX(ts) b FROM {tsrc}", ta)[0]
            today_wh = t["wh"] or 0
            hours_today = ((t["b"] or m) - (t["a"] or m)) / 3600
            standby_wh = min(today_wh, (base or 0) * hours_today)
            avg_day = sum(daily_kwh) / len(daily_kwh) if daily_kwh else (
                today_wh / 1000 / hours_today * 24 if hours_today > 1 else None)
            self.send({
                "profile": profile,
                "heatmap": {"days": days14, "values": [heat.get(d, [None] * 24) for d in days14]},
                "distribution": dist, "voltage": volt,
                "gauge": {"peak7": peak7, "p99": p99, "base": base,
                          "avg_today": today_wh / hours_today if hours_today > 0.05 else None},
                "split": {"standby_wh": standby_wh, "active_wh": today_wh - standby_wh, "base_w": base},
                "projection": {"kwh_per_day": avg_day, "days_used": len(daily_kwh)},
            })

        def data_range(self, q, scope):
            if scope == "all":
                r = store.query("SELECT MIN(ts) a, MAX(ts) b FROM readings")[0]
            else:
                r = store.query("SELECT MIN(ts) a, MAX(ts) b FROM readings WHERE plug=?", (scope,))[0]
            day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t)) if t else None
            self.send({"first": day(r["a"]), "last": day(r["b"])})

        def export_csv(self, q, scope):
            hours = float(q.get("hours", 24))
            since = time.time() - hours * 3600
            where, args = ("ts>=?", (since,)) if scope == "all" else ("plug=? AND ts>=?", (scope, since))
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["time_local", "ts", "plug", "plug_name", "apower_w", "voltage_v", "current_a", "pf",
                        "freq_hz", "aprtpower_va", "energy_total_wh", "delta_wh"])
            for r in store.iterate(f"SELECT * FROM readings WHERE {where} ORDER BY ts, plug", args):
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"])), round(r["ts"], 3),
                            r["plug"], by_id[r["plug"]].name if r["plug"] in by_id else "", r["apower"], r["voltage"],
                            r["current"], r["pf"], r["freq"], r["aprtpower"], r["energy_wh"],
                            round(r["delta_wh"] or 0, 5)])
            name = "all-plugs" if scope == "all" else slug(by_id[scope].name)
            self.send(buf.getvalue(), "text/csv",
                      extra={"Content-Disposition": f"attachment; filename=shelly_{name}.csv"})

        def export_xlsx(self, q, scope):
            # ?scope=all|p1&from=YYYY-MM-DD&to=YYYY-MM-DD (inclusive, local days) &res=raw|1m|15m|1h
            first = store.query("SELECT MIN(ts) a FROM readings")[0]["a"] or time.time()
            start = parse_day(q["from"]) if q.get("from") else local_midnight(first)
            end = parse_day(q["to"], end=True) if q.get("to") else time.time() + 1
            res = q.get("res", "raw")
            if res not in RESOLUTIONS:
                return self.send({"error": "res must be raw, 1m, 15m or 1h"}, code=400)
            fd, path = tempfile.mkstemp(suffix=".xlsx")
            os.close(fd)
            try:
                build_excel(store, path, start, end, res, cfg, plugs, scope)
                name = "shelly_{}_{}_to_{}.xlsx".format(
                    "all-plugs" if scope == "all" else slug(by_id[scope].name),
                    time.strftime("%Y-%m-%d", time.localtime(start)),
                    time.strftime("%Y-%m-%d", time.localtime(end - 1)))
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header("Content-Disposition", f"attachment; filename={name}")
                self.send_header("Content-Length", str(os.path.getsize(path)))
                self.end_headers()
                with open(path, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            finally:
                os.remove(path)

    return H


# --------------------------------------------------------------------------- #
# Dashboard page (one page; the URL decides: / = combined, /plug/<id> = one plug)
# --------------------------------------------------------------------------- #

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Energy dashboard</title>
<style>
:root{color-scheme:light;--bg:#f6f6f4;--surface:#ffffff;--text:#191919;--muted:#666;--grid:#e6e6e2;
--line:#d8d8d3;--s1:#257de0;--s1soft:rgba(37,125,224,.14);--good:#008a17;--bad:#ec4647;
--c1:#257de0;--c2:#f47230;--c3:#00b894;--c4:#f2a600;--c5:#ee7fac;--c6:#008a17}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#111;--surface:#191919;--text:#efefef;
--muted:#9c9c9c;--grid:#2a2a2a;--line:#333;--s1:#338ced;--s1soft:rgba(51,140,237,.18);--good:#0aac23;--bad:#eb6263;
--c1:#338ced;--c2:#e76624;--c3:#00a888;--c4:#d28e05;--c5:#e24d8b;--c6:#0aac23}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1200px;margin:0 auto;padding:16px 20px 20px}
nav{display:flex;gap:4px;flex-wrap:wrap;border-bottom:1px solid var(--line);margin-bottom:16px}
nav a{display:inline-flex;align-items:center;gap:7px;padding:8px 14px;color:var(--muted);text-decoration:none;
font-size:13px;font-weight:600;border-bottom:2px solid transparent;margin-bottom:-1px}
nav a.on{color:var(--text);border-bottom-color:var(--text)}nav a:hover{color:var(--text)}
.sw{width:10px;height:10px;border-radius:3px;display:inline-block;flex:none}
.nd{width:7px;height:7px;border-radius:50%;background:var(--muted)}
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:12px;justify-content:space-between;margin-bottom:16px}
h1{font-size:20px;margin:0}h2{font-size:14px;margin:0 0 10px;font-weight:600}
.muted{color:var(--muted)}.pill{display:inline-flex;align-items:center;gap:6px;font-size:12px;
padding:3px 10px;border-radius:99px;border:1px solid var(--line)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted)}
.grid{display:grid;gap:12px}.tiles{grid-template-columns:repeat(6,1fr)}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.hero{grid-column:span 2;grid-row:span 2;display:flex;flex-direction:column;justify-content:center}
.v{font-size:26px;font-weight:600;font-variant-numeric:tabular-nums}
.hero .v{font-size:44px}.u{font-size:14px;color:var(--muted);font-weight:400;margin-left:3px}
.l{font-size:12px;color:var(--muted);margin-bottom:4px}.sub{font-size:12px;color:var(--muted);margin-top:2px}
.split{margin-top:10px;display:flex;flex-direction:column;gap:5px}
.split div{display:flex;align-items:center;gap:8px;font-size:13px;font-variant-numeric:tabular-nums}
.split b{margin-left:auto;font-weight:600}
.charts{grid-template-columns:1fr 1fr;margin-top:12px}.wide{grid-column:1/-1}
.row{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--text);margin:4px 0 6px}
.legend span{display:inline-flex;align-items:center;gap:6px}.legend i{width:14px;height:2px;display:inline-block}
.seg{display:inline-flex}.seg button{background:none;border:1px solid var(--line);color:var(--text);padding:4px 10px;cursor:pointer;font:inherit;font-size:12px}
.seg button:first-child{border-radius:6px 0 0 6px}.seg button:last-child{border-radius:0 6px 6px 0}
.seg button+button{border-left:none}.seg button.on{background:var(--text);color:var(--surface)}
.chart{position:relative;height:240px}svg{display:block;width:100%;height:100%}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--line);
border-radius:6px;padding:6px 8px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.12);display:none;white-space:nowrap}
.tip .sw{width:8px;height:8px;margin-right:4px}
a.btn{color:var(--text);font-size:12px;border:1px solid var(--line);border-radius:6px;padding:4px 10px;text-decoration:none}
table{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}
td,th{padding:4px 6px;border-bottom:1px solid var(--grid);text-align:right}td:first-child,th:first-child{text-align:left}
.err{color:var(--bad);font-size:12px}
.lower{grid-template-columns:repeat(6,1fr);margin-top:12px}.life{grid-column:span 4}.exp{grid-column:span 2}
.life .v{font-size:36px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px 16px;margin-top:12px;
padding-top:12px;border-top:1px solid var(--grid)}.stats .sv{font-size:16px;font-weight:600;font-variant-numeric:tabular-nums}
.form{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:4px}.form label{font-size:12px;color:var(--muted);display:flex;flex-direction:column;gap:3px}
.form input,.form select{font:inherit;font-size:13px;padding:5px 6px;border:1px solid var(--line);border-radius:6px;background:var(--surface);color:var(--text)}
.presets{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0}.presets button{font:inherit;font-size:12px;background:none;color:var(--text);
border:1px solid var(--line);border-radius:99px;padding:2px 10px;cursor:pointer}
a.primary{display:block;text-align:center;background:var(--s1);color:#fff;border:none;padding:8px 10px;border-radius:6px;font-size:13px;font-weight:600;text-decoration:none}
a.primary.busy{opacity:.6;pointer-events:none}
.gauge{position:relative;width:100%;max-width:300px;margin:4px auto 0}#gkey i{width:3px;height:10px;border-radius:1px}.gauge svg{height:auto}
.gval{position:absolute;left:0;right:0;bottom:6px;text-align:center}
.gval .num{font-size:40px;font-weight:600;font-variant-numeric:tabular-nums;line-height:1.05}
.gval .lvl{font-size:12px;color:var(--muted);margin-top:2px}
.meter{margin-top:8px}.mtrack{position:relative;height:8px;border-radius:4px;background:var(--grid)}
.mband{position:absolute;top:0;bottom:0;background:var(--line);border-radius:4px}
.mfill{position:absolute;left:0;top:0;bottom:0;background:var(--s1);border-radius:4px}
.mmark{position:absolute;top:-4px;width:3px;height:16px;margin-left:-1.5px;background:var(--text);border-radius:2px;border:1px solid var(--surface)}
.mtick{position:absolute;top:-2px;width:1px;height:12px;background:var(--muted)}
.mscale{display:flex;justify-content:space-between;font-size:10px;color:var(--muted);margin-top:3px;font-variant-numeric:tabular-nums}
.stack{display:flex;height:22px;border-radius:5px;overflow:hidden;gap:2px;margin:6px 0 8px;background:var(--surface)}
.stack div{height:100%}.skey{display:flex;flex-direction:column;gap:4px;font-size:13px}
.skey div{display:flex;align-items:center;gap:8px}.skey b{margin-left:auto;font-variant-numeric:tabular-nums;font-weight:600}
table.proj{margin-top:6px;font-size:13px}table.proj td,table.proj th{padding:6px}table.proj th{color:var(--muted);font-weight:500}
.pillv{font-size:12px;padding:3px 10px;border-radius:99px;border:1px solid var(--line);font-variant-numeric:tabular-nums}
.heat{position:relative;height:300px}.hleg{display:flex;align-items:center;gap:6px;font-size:11px;color:var(--muted)}
.hleg i{display:inline-block;width:110px;height:8px;border-radius:4px;background:linear-gradient(90deg,var(--s1soft),var(--s1))}
.h2s{font-weight:400;color:var(--muted)}
@media (max-width:980px){.tiles{grid-template-columns:repeat(3,1fr)}.hero{grid-column:1/-1;grid-row:auto}
.life,.exp{grid-column:1/-1}.stats{grid-template-columns:repeat(2,1fr)}}
@media (max-width:760px){.charts{grid-template-columns:1fr}.tiles{grid-template-columns:repeat(2,1fr)}}
</style></head><body><main>
<nav id="nav"></nav>
<header>
  <div><h1 id="title">Energy dashboard</h1>
  <div class="muted" id="dev">&nbsp;</div></div>
  <div class="row"><span class="pill"><span class="dot" id="dot"></span><span id="state">connecting…</span></span>
  <a class="btn" id="csv" href="#">CSV 24 h</a><a class="btn" id="xall" href="#">Excel (all data)</a></div>
</header>
<div class="err" id="err"></div>

<section class="grid tiles">
  <div class="card hero"><div class="l" id="plabel">Power now</div>
    <div class="gauge"><svg id="gsvg" viewBox="0 0 240 142"></svg>
      <div class="gval"><div class="num" id="p">–</div><div class="lvl" id="plevel">&nbsp;</div></div></div>
    <div class="legend" id="gkey" style="justify-content:center;margin:2px 0 4px"></div>
    <div class="sub" id="psub" style="text-align:center">&nbsp;</div><div class="split" id="psplit"></div></div>
  <div class="card"><div class="l" id="vlabel">Voltage</div><div class="v" id="vv">–<span class="u">V</span></div>
    <div class="meter" id="vmeter"></div></div>
  <div class="card"><div class="l">Current</div><div class="v" id="ii">–<span class="u">A</span></div></div>
  <div class="card"><div class="l">Power factor</div><div class="v" id="pf">–</div>
    <div class="meter" id="pfmeter"></div><div class="sub" id="freq">&nbsp;</div></div>
  <div class="card"><div class="l">Energy today</div><div class="v" id="et">–<span class="u">kWh</span></div>
    <div class="sub" id="etsub">&nbsp;</div></div>
  <div class="card"><div class="l">Cost today</div><div class="v" id="ct">–<span class="u">€</span></div>
    <div class="sub" id="ctsub">&nbsp;</div></div>
  <div class="card"><div class="l">CO₂ today (est.)</div><div class="v" id="co">–<span class="u">kg</span></div>
    <div class="sub" id="cosub">&nbsp;</div></div>
  <div class="card"><div class="l">Peak today</div><div class="v" id="pk">–<span class="u">W</span></div>
    <div class="sub" id="pksub">&nbsp;</div></div>
  <div class="card"><div class="l">Last 7 days</div><div class="v" id="wk">–<span class="u">kWh</span></div>
    <div class="sub" id="wksub">&nbsp;</div></div>
</section>

<section class="grid lower">
  <div class="card life"><div class="l">Since logging started <span id="lsince"></span></div>
    <div class="row" style="align-items:baseline;justify-content:flex-start;gap:18px">
      <div class="v" id="lkwh">–<span class="u">kWh</span></div>
      <div class="sub" id="lsub" style="font-size:13px"></div></div>
    <div class="stats">
      <div><div class="l">Cost</div><div class="sv" id="lcost">–</div></div>
      <div><div class="l">CO₂ (est.)</div><div class="sv" id="lco2">–</div></div>
      <div><div class="l">Running for</div><div class="sv" id="lrun">–</div></div>
      <div><div class="l">Data coverage</div><div class="sv" id="lcov">–</div></div>
      <div><div class="l">Average power</div><div class="sv" id="lavg">–</div></div>
      <div><div class="l">Highest peak</div><div class="sv" id="lpeak">–</div></div>
      <div><div class="l" id="lplugl">Plug's own counter</div><div class="sv" id="lplug">–</div></div>
      <div><div class="l">Readings stored</div><div class="sv" id="lrows">–</div></div>
    </div></div>
  <div class="card exp"><h2>Export to Excel</h2>
    <div class="sub" id="xscope" style="margin-top:-6px"></div>
    <div class="presets"><button data-d="0">Today</button><button data-d="6">7 days</button>
      <button data-d="29">30 days</button><button data-d="all">All</button></div>
    <div class="form">
      <label>From<input type="date" id="xfrom"></label><label>To<input type="date" id="xto"></label>
      <label style="grid-column:1/-1">Readings sheet<select id="xres">
        <option value="raw">Every reading</option><option value="1m">1-minute averages</option>
        <option value="15m">15-minute averages</option><option value="1h">Hourly averages</option></select></label>
    </div>
    <div style="margin-top:12px"><a class="primary" id="xgo" href="#">Download .xlsx</a></div>
    <div class="sub" style="margin-top:8px">Sheets: Summary, Daily, Hourly, Readings. Excel holds about 1 million rows,
      so very long raw exports switch to 1-minute averages automatically.</div>
  </div>
</section>
<section class="grid charts">
  <div class="card wide"><div class="row"><h2>Active power</h2>
    <div class="seg" id="range"><button data-m="15">15 min</button><button data-m="60" class="on">1 h</button>
    <button data-m="360">6 h</button><button data-m="1440">24 h</button><button data-m="10080">7 d</button></div></div>
    <div class="legend" id="plegend"></div>
    <div class="chart" id="pc"><svg></svg><div class="tip"></div></div></div>
  <div class="card"><div class="row"><h2>Today vs. usual <span class="h2s">(energy so far, kWh)</span></h2>
    <span class="pillv" id="vsusual">…</span></div>
    <div class="legend"><span><i style="background:var(--c1);height:3px"></i>Today</span>
      <span><i style="background:var(--c2)"></i>Usual day <span class="muted" id="usualn"></span></span>
      <span><i style="border-top:2px dashed var(--muted);height:0"></i>Yesterday</span></div>
    <div class="chart" id="cc"><svg></svg><div class="tip"></div></div></div>
  <div class="card"><h2>Where today’s energy went</h2>
    <div class="stack" id="stack"></div><div class="skey" id="skey"></div>
    <div class="sub" id="stacksub" style="margin-top:6px"></div>
    <h2 style="margin-top:18px;margin-bottom:2px">At this rate <span class="h2s" id="projbasis"></span></h2>
    <table class="proj"><tr><th></th><th>kWh</th><th>Cost</th><th>CO₂</th></tr>
      <tr><td>Per day</td><td id="pjd1"></td><td id="pjd2"></td><td id="pjd3"></td></tr>
      <tr><td>Per month</td><td id="pjm1"></td><td id="pjm2"></td><td id="pjm3"></td></tr>
      <tr><td>Per year</td><td id="pjy1"></td><td id="pjy2"></td><td id="pjy3"></td></tr></table></div>
  <div class="card"><h2>Energy per hour, today <span class="muted" style="font-weight:400">(Wh)</span></h2>
    <div class="legend elegend"></div>
    <div class="chart" id="hc"><svg></svg><div class="tip"></div></div></div>
  <div class="card"><div class="row"><h2>Energy per day, last 14 days <span class="muted" style="font-weight:400">(kWh)</span></h2>
    <a class="btn" href="#" id="tt">Table</a></div>
    <div class="legend elegend"></div>
    <div class="chart" id="dc"><svg></svg><div class="tip"></div></div>
    <div id="dt" style="display:none;max-height:240px;overflow:auto"></div></div>
  <div class="card wide"><div class="row"><h2>When energy is used <span class="h2s">(Wh per hour, last 14 days)</span></h2>
    <div class="hleg"><span>less</span><i></i><span>more</span><span class="hleg-empty"
      style="margin-left:10px;display:inline-flex;align-items:center;gap:4px"><span style="width:10px;height:10px;border:1px solid var(--line);border-radius:2px;display:inline-block"></span>no data</span></div></div>
    <div class="heat" id="hm"><svg></svg><div class="tip"></div></div></div>
  <div class="card"><h2>How the power is spread <span class="h2s">(hours per power level, last 24 h)</span></h2>
    <div class="chart" id="dh"><svg></svg><div class="tip"></div></div>
    <div class="sub" id="dhsub"></div></div>
  <div class="card"><h2>Voltage <span class="h2s">(last 24 h · dashed line = 230 V nominal)</span></h2>
    <div class="chart" id="vc"><svg></svg><div class="tip"></div></div>
    <div class="sub" id="vcsub"></div></div>
</section>
<p class="muted" style="font-size:12px;margin-top:16px" id="foot"></p>
</main>
<script>
const $=id=>document.getElementById(id);
const fmt=(x,d=1)=>x==null||isNaN(x)?'–':Number(x).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d});
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const NS='http://www.w3.org/2000/svg';
let SCOPE=location.pathname.startsWith('/plug/')?decodeURIComponent(location.pathname.split('/')[2]):'all';
let ALL=SCOPE==='all';
let CFG={price:0.3,co2:0.38,interval:2,plugs:[]},range=60,PLUGS=[],COLOR={},NAME={};
const sc=u=>u+(u.includes('?')?'&':'?')+'scope='+encodeURIComponent(SCOPE);
const sw=id=>`<span class="sw" style="background:${COLOR[id]}"></span>`;
function el(tag,attrs,parent){const e=document.createElementNS(NS,tag);for(const k in attrs)e.setAttribute(k,attrs[k]);parent&&parent.appendChild(e);return e}
function niceMax(v){if(!(v>0))return 1;const p=Math.pow(10,Math.floor(Math.log10(v)));for(const m of[1,2,2.5,5,10])if(m*p>=v)return m*p;return 10*p}
const tk=v=>v>=1000?fmt(v/1000,v%1000?1:0)+'k':fmt(v,Math.abs(v*10-Math.round(v*10))>1e-9?2:Math.abs(v-Math.round(v))>1e-9?1:0);
function setVal(id,v,unit){$(id).innerHTML=v+(unit?'<span class="u">'+unit+'</span>':'')}

function frame(box,maxY,yfmt){
  const svg=box.querySelector('svg');svg.innerHTML='';
  const W=box.clientWidth,H=box.clientHeight,m={l:46,r:10,t:8,b:24};
  svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
  const top=niceMax(maxY),ys=v=>m.t+(H-m.t-m.b)*(1-v/top);
  for(let i=0;i<=4;i++){const v=top*i/4,y=ys(v);
    el('line',{x1:m.l,x2:W-m.r,y1:y,y2:y,stroke:'var(--grid)','stroke-width':1},svg);
    const t=el('text',{x:m.l-6,y:y+4,'text-anchor':'end','font-size':11,fill:'var(--muted)'},svg);t.textContent=yfmt(v)}
  return{svg,W,H,m,ys}
}
function tip(box,html,x,y){const t=box.querySelector('.tip');if(!html){t.style.display='none';return}
  t.innerHTML=html;t.style.display='block';const w=t.offsetWidth;
  t.style.left=Math.min(Math.max(0,x+12),box.clientWidth-w)+'px';t.style.top=Math.max(0,y-40)+'px'}
function segments(pts){const segs=[];let cur=[];const gap=(pts.length>1?(pts[1].t-pts[0].t):10)*3+1;
  pts.forEach((p,i)=>{if(i&&p.t-pts[i-1].t>gap){segs.push(cur);cur=[]}cur.push(p)});segs.push(cur);return segs.filter(s=>s.length)}

/* power chart: single plug = line + min/max band; combined = total line + one line per plug */
function lineChart(box,pts,minutes,series){
  const multi=!!series;
  const maxY=Math.max(10,...pts.map(p=>(minutes>60&&!multi?p.max:p.avg)||0));
  const{svg,W,H,m,ys}=frame(box,maxY*1.05,tk);
  const now=Date.now()/1000,t0=now-minutes*60;const xs=t=>m.l+(W-m.l-m.r)*(t-t0)/(now-t0);
  const n=W<560?2:5;for(let i=0;i<=n;i++){const t=t0+(now-t0)*i/n;const d=new Date(t*1000);
    const lab=minutes>1440?d.toLocaleDateString(undefined,{weekday:'short',day:'numeric'}):d.toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'});
    const tx=el('text',{x:xs(t),y:H-6,'text-anchor':i==0?'start':i==n?'end':'middle','font-size':11,fill:'var(--muted)'},svg);tx.textContent=lab}
  if(!pts.length){const t=el('text',{x:W/2,y:H/2,'text-anchor':'middle',fill:'var(--muted)','font-size':12},svg);t.textContent='No data in this range yet';return}
  const line=(s,color,w)=>el('path',{d:'M'+s.map(p=>xs(p.t)+','+ys(p.avg)).join('L'),fill:'none',stroke:color,'stroke-width':w,'stroke-linejoin':'round'},svg);
  const maps={};
  if(multi){PLUGS.forEach(p=>{const s=series[p.id]||[];maps[p.id]=new Map(s.map(x=>[x.t,x.avg]));segments(s).forEach(g=>line(g,COLOR[p.id],1.5))})}
  segments(pts).forEach(s=>{
    if(!multi&&minutes>60){const d='M'+s.map(p=>xs(p.t)+','+ys(p.max)).join('L')+'L'+s.slice().reverse().map(p=>xs(p.t)+','+ys(p.min)).join('L')+'Z';
      el('path',{d,fill:'var(--s1soft)',stroke:'none'},svg)}
    line(s,multi?'var(--text)':'var(--s1)',2)});
  const cross=el('line',{y1:m.t,y2:H-m.b,stroke:'var(--muted)','stroke-width':1,'stroke-dasharray':'3 3',visibility:'hidden'},svg);
  const dot=el('circle',{r:4,fill:multi?'var(--text)':'var(--s1)',stroke:'var(--surface)','stroke-width':2,visibility:'hidden'},svg);
  const hit=el('rect',{x:m.l,y:m.t,width:W-m.l-m.r,height:H-m.t-m.b,fill:'transparent'},svg);
  hit.addEventListener('mousemove',e=>{const r=svg.getBoundingClientRect();const x=(e.clientX-r.left)*W/r.width;
    const t=t0+(x-m.l)/(W-m.l-m.r)*(now-t0);let b=pts[0];for(const p of pts)if(Math.abs(p.t-t)<Math.abs(b.t-t))b=p;
    cross.setAttribute('x1',xs(b.t));cross.setAttribute('x2',xs(b.t));cross.setAttribute('visibility','visible');
    dot.setAttribute('cx',xs(b.t));dot.setAttribute('cy',ys(b.avg));dot.setAttribute('visibility','visible');
    const d=new Date(b.t*1000);
    let body=multi?`<b>Total ${fmt(b.avg,1)} W</b>`+PLUGS.map(p=>{const v=maps[p.id].get(b.t);return `<br>${sw(p.id)}${esc(p.name)} ${v==null?'–':fmt(v,1)} W`}).join('')
      :`<b>${fmt(b.avg,1)} W</b>`+(minutes>60?`<br><span class="muted">min ${fmt(b.min,0)} · max ${fmt(b.max,0)} W</span>`:'');
    tip(box,body+`<br><span class="muted">${d.toLocaleString(undefined,{weekday:'short',hour:'2-digit',minute:'2-digit',second:minutes<=60?'2-digit':undefined})}</span>`,xs(b.t)*r.width/W,ys(b.avg)*r.height/H)});
  hit.addEventListener('mouseleave',()=>{cross.setAttribute('visibility','hidden');dot.setAttribute('visibility','hidden');tip(box)});
}

/* bars: single plug = one bar; combined = stacked per plug with a 2px gap between segments */
function barChart(box,items,yfmt,tipfmt,labelEvery,fromRight){
  const maxY=Math.max(...items.map(i=>i.v||0),0.001);
  const{svg,W,H,m,ys}=frame(box,maxY*1.05,yfmt);
  const n=items.length,slot=(W-m.l-m.r)/n,bw=Math.max(2,Math.min(28,slot-2));
  const rbar=(x,y0,y1,color,round,op)=>{const h=y0-y1;if(h<=0.5)return;const r=round?Math.min(4,bw/2,h):0;
    el('path',{d:`M${x},${y0}V${y1+r}Q${x},${y1} ${x+r},${y1}H${x+bw-r}Q${x+bw},${y1} ${x+bw},${y1+r}V${y0}Z`,fill:color,opacity:op},svg)};
  items.forEach((it,i)=>{const x=m.l+slot*i+(slot-bw)/2,op=it.dim?0.45:1;
    if(it.parts){let acc=0;const vis=it.parts.filter(p=>p.v>0);
      vis.forEach((p,k)=>{const y0=ys(acc)-(k?1:0),y1=ys(acc+p.v)+(k<vis.length-1?1:0);acc+=p.v;rbar(x,y0,y1,COLOR[p.id],k==vis.length-1,op)})}
    else rbar(x,ys(0),ys(it.v||0),'var(--s1)',true,op);
    if((fromRight?(n-1-i):i)%labelEvery==0){const t=el('text',{x:x+bw/2,y:H-6,'text-anchor':'middle','font-size':11,fill:'var(--muted)'},svg);t.textContent=it.lab}
    const hit=el('rect',{x:m.l+slot*i,y:m.t,width:slot,height:H-m.t-m.b,fill:'transparent'},svg);
    hit.addEventListener('mousemove',e=>{const r=svg.getBoundingClientRect();tip(box,tipfmt(it),(x+bw/2)*r.width/W,ys(it.v||0)*r.height/H)});
    hit.addEventListener('mouseleave',()=>tip(box))});
}
const partsTip=(it,unit,d,conv=1)=>it.parts?it.parts.map(p=>`<br>${sw(p.id)}${esc(NAME[p.id])} ${fmt(p.v,d)} ${unit}`).join(''):'';

/* ---------- extra visuals ---------- */
let INS=null,LASTP=null;
const hm=t=>{const d=new Date(t*1000);return d.toLocaleTimeString(undefined,{hour:'2-digit',minute:'2-digit'})};
const slotTime=x=>{const m=Math.round(x*15);return String(Math.floor(m/60)%24).padStart(2,'0')+':'+String(m%60).padStart(2,'0')};

/* power gauge: 0..scale on a half circle, markers for base load and today's average */
function drawGauge(p){
  const svg=$('gsvg');if(!svg)return;svg.innerHTML='';
  const g=(INS&&INS.gauge)||{},cx=120,cy=124,r=96,w=16;
  const fixed=CFG.gauge_max>0,top=fixed?CFG.gauge_max:niceMax(Math.max(10,(g.p99||g.peak7||0)*1.15,(p||0)*1.05));
  const pt=(f,rr)=>[cx-rr*Math.cos(Math.PI*f),cy-rr*Math.sin(Math.PI*f)];
  const arc=(f0,f1,rr)=>{const a=pt(f0,rr),b=pt(f1,rr);return `M${a[0]},${a[1]} A${rr},${rr} 0 0 1 ${b[0]},${b[1]}`};
  el('path',{d:arc(0,1,r),fill:'none',stroke:'var(--grid)','stroke-width':w,'stroke-linecap':'round'},svg);
  const f=Math.max(0,Math.min(1,(p||0)/top));
  if(f>0.002)el('path',{d:arc(0,f,r),fill:'none',stroke:'var(--s1)','stroke-width':w,'stroke-linecap':'round'},svg);
  const lab=(f,txt,anchor)=>{const q=pt(f,r+w/2+9);const t=el('text',{x:q[0],y:q[1]+3,'text-anchor':anchor,'font-size':10,fill:'var(--muted)'},svg);t.textContent=txt};
  const endl=(x,txt)=>{const t=el('text',{x,y:cy+16,'text-anchor':'middle','font-size':10,fill:'var(--muted)'},svg);t.textContent=txt};
  endl(cx-r,'0');endl(cx+r,tk(top)+' W');lab(0.5,tk(top/2),'middle');
  const mark=(v,color)=>{if(v==null||!(v>=0))return;const ff=Math.min(1,v/top),a=pt(ff,r-w/2-3),b=pt(ff,r+w/2+3);
    el('line',{x1:a[0],y1:a[1],x2:b[0],y2:b[1],stroke:color,'stroke-width':3,'stroke-linecap':'round'},svg)};
  mark(g.base,'var(--muted)');mark(g.avg_today,'var(--text)');
  $('gkey').innerHTML=(g.base!=null?`<span><i style="background:var(--muted)"></i>base load ${fmt(g.base,0)} W</span>`:'')+(g.avg_today!=null?`<span><i style="background:var(--text)"></i>today’s average ${fmt(g.avg_today,0)} W</span>`:'');
  let lvl='';if(p!=null&&g.base!=null){lvl=p<=g.base*1.25+3?'Standby level':p>=(g.p99||Infinity)?'High load':'Active'}
  $('plevel').textContent=p>top?'Above the '+tk(top)+' W scale':lvl+(lvl?' · ':'')+'scale 0–'+tk(top)+' W';
}

/* small horizontal meter: track, optional allowed band, fill or marker */
function meter(id,v,min,max,o={}){
  const e=$(id);if(!e)return;if(v==null||isNaN(v)){e.innerHTML='';return}
  const pc=x=>Math.max(0,Math.min(100,(x-min)/(max-min)*100));
  e.innerHTML=`<div class="mtrack">${o.band?`<div class="mband" style="left:${pc(o.band[0])}%;width:${pc(o.band[1])-pc(o.band[0])}%"></div>`:''}`+
    `${o.fill?`<div class="mfill" style="width:${pc(v)}%"></div>`:''}${o.tick!=null?`<div class="mtick" style="left:${pc(o.tick)}%"></div>`:''}`+
    `${o.fill?'':`<div class="mmark" style="left:${pc(v)}%"></div>`}</div>`+
    `<div class="mscale"><span>${o.l||min}</span><span>${o.c||''}</span><span>${o.r||max}</span></div>`;
}

/* today vs usual: cumulative kWh over the day */
function profileChart(box,P){
  const series=[];const xy=(arr,last)=>{if(!arr)return null;const o=[{x:0,y:0}];arr.forEach((v,i)=>o.push({x:i===arr.length-1&&last!=null?last:i+1,y:v}));return o};
  const today=xy(P.today,P.now_slot+P.now_frac),usual=xy(P.usual),yest=xy(P.yesterday);
  const maxY=Math.max(0.01,...[today,usual,yest].filter(Boolean).flat().map(p=>p.y));
  const{svg,W,H,m,ys}=frame(box,maxY*1.08,v=>fmt(v,v<1?2:1));const xs=x=>m.l+(W-m.l-m.r)*x/96;
  [0,6,12,18,24].forEach((h,i)=>{const t=el('text',{x:xs(h*4),y:H-6,'text-anchor':i==0?'start':i==4?'end':'middle','font-size':11,fill:'var(--muted)'},svg);t.textContent=String(h).padStart(2,'0')+':00'});
  const line=(s,c,w,dash)=>s&&el('path',{d:'M'+s.map(p=>xs(p.x)+','+ys(p.y)).join('L'),fill:'none',stroke:c,'stroke-width':w,'stroke-dasharray':dash||'','stroke-linejoin':'round'},svg);
  line(yest,'var(--muted)',1.5,'4 4');line(usual,'var(--c2)',2);line(today,'var(--c1)',2.5);
  if(today){const e=today[today.length-1];el('circle',{cx:xs(e.x),cy:ys(e.y),r:4.5,fill:'var(--c1)',stroke:'var(--surface)','stroke-width':2},svg);
    const t=el('text',{x:xs(e.x)+(e.x>80?-8:8),y:ys(e.y)-8,'text-anchor':e.x>80?'end':'start','font-size':11,fill:'var(--text)','font-weight':600},svg);t.textContent=fmt(e.y,2)+' kWh'}
  const at=(s,x)=>{if(!s)return null;for(let i=1;i<s.length;i++)if(s[i].x>=x){const a=s[i-1],b=s[i];return a.y+(b.y-a.y)*((x-a.x)/((b.x-a.x)||1))}return null};
  const cross=el('line',{y1:m.t,y2:H-m.b,stroke:'var(--muted)','stroke-dasharray':'3 3',visibility:'hidden'},svg);
  const hit=el('rect',{x:m.l,y:m.t,width:W-m.l-m.r,height:H-m.t-m.b,fill:'transparent'},svg);
  hit.addEventListener('mousemove',e=>{const r=svg.getBoundingClientRect();const x=Math.max(0,Math.min(96,((e.clientX-r.left)*W/r.width-m.l)/(W-m.l-m.r)*96));
    cross.setAttribute('x1',xs(x));cross.setAttribute('x2',xs(x));cross.setAttribute('visibility','visible');
    const tv=today&&x<=today[today.length-1].x?at(today,x):null,uv=at(usual,x),yv=at(yest,x);
    tip(box,`<b>by ${slotTime(x)}</b>`+(tv!=null?`<br><span class="sw" style="background:var(--c1)"></span>Today ${fmt(tv,3)} kWh`:'')+
      (uv!=null?`<br><span class="sw" style="background:var(--c2)"></span>Usual ${fmt(uv,3)} kWh`:'')+(yv!=null?`<br><span class="sw" style="background:var(--muted)"></span>Yesterday ${fmt(yv,3)} kWh`:''),xs(x)*r.width/W,ys(Math.max(tv||0,uv||0,yv||0))*r.height/H)});
  hit.addEventListener('mouseleave',()=>{cross.setAttribute('visibility','hidden');tip(box)});
  const x=P.now_slot+P.now_frac,uv=at(usual,x),tv=today?today[today.length-1].y:null;
  $('usualn').textContent=P.usual_days?`(average of ${P.usual_days} full day${P.usual_days>1?'s':''})`:'';
  $('vsusual').textContent=uv>0.001&&tv!=null?`${tv>=uv?'+':'−'}${fmt(Math.abs(tv/uv-1)*100,0)} % vs. usual at ${slotTime(x)}`:'usual day: needs 1 full day of data';
}

/* standby vs active split + projections */
function splitView(S,PJ){
  const sb=S.standby_wh||0,ac=Math.max(0,S.active_wh||0),tot=sb+ac||1;
  $('stack').innerHTML=`<div style="width:${100*sb/tot}%;background:var(--s1);opacity:.4" title="Standby"></div><div style="width:${100*ac/tot}%;background:var(--s1)" title="Active"></div>`;
  $('skey').innerHTML=`<div><span class="sw" style="background:var(--s1);opacity:.4"></span>Standby (always on)<b>${fmt(sb,0)} Wh · ${fmt(100*sb/tot,0)} %</b></div>`+
    `<div><span class="sw" style="background:var(--s1)"></span>Active use<b>${fmt(ac,0)} Wh · ${fmt(100*ac/tot,0)} %</b></div>`;
  $('stacksub').textContent=S.base_w!=null?`Standby = the base load of about ${fmt(S.base_w,1)} W that runs all the time (${fmt(S.base_w*8.76,0)} kWh and ${fmt(S.base_w*8.76*CFG.price,0)} € per year).`:'';
  const d=PJ.kwh_per_day;
  $('projbasis').textContent=d==null?'':PJ.days_used?`(average of the last ${PJ.days_used} full day${PJ.days_used>1?'s':''})`:'(based on today so far)';
  [['d',1],['m',30],['y',365]].forEach(([k,n])=>{const kwh=d==null?null:d*n;
    $('pj'+k+'1').textContent=kwh==null?'–':fmt(kwh,kwh<10?2:0);$('pj'+k+'2').textContent=kwh==null?'–':fmt(kwh*CFG.price,2)+' €';
    $('pj'+k+'3').textContent=kwh==null?'–':fmt(kwh*CFG.co2,kwh*CFG.co2<10?2:0)+' kg'});
}

/* heatmap: days x hours, one hue, darker = more energy */
function heatmap(box,H){
  const svg=box.querySelector('svg');svg.innerHTML='';const W=box.clientWidth,Ht=box.clientHeight;svg.setAttribute('viewBox',`0 0 ${W} ${Ht}`);
  const m={l:78,r:6,t:18,b:4},rows=H.days.length,cw=(W-m.l-m.r)/24,ch=(Ht-m.t-m.b)/rows,g=2;
  const all=H.values.flat().filter(v=>v!=null).sort((a,b)=>a-b);const hi=all.length?all[Math.floor(all.length*0.97)]||all[all.length-1]:1;
  for(let h=0;h<24;h+=3){const t=el('text',{x:m.l+h*cw+cw/2,y:12,'text-anchor':'middle','font-size':10,fill:'var(--muted)'},svg);t.textContent=String(h).padStart(2,'0')}
  const todayKey=ymd(new Date());
  H.days.forEach((d,i)=>{const dt=new Date(d+'T12:00:00');
    const t=el('text',{x:m.l-8,y:m.t+i*ch+ch/2+4,'text-anchor':'end','font-size':10.5,fill:d===todayKey?'var(--text)':'var(--muted)','font-weight':d===todayKey?600:400},svg);
    t.textContent=d===todayKey?'Today':dt.toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'numeric'});
    H.values[i].forEach((v,h)=>{const x=m.l+h*cw+g/2,y=m.t+i*ch+g/2,w=cw-g,hh=ch-g;
      const c=el('rect',{x,y,width:w,height:hh,rx:2,fill:v==null?'none':'var(--s1)','fill-opacity':v==null?0:0.07+0.93*Math.min(1,v/(hi||1)),stroke:v==null?'var(--line)':'none'},svg);
      c.addEventListener('mousemove',()=>{const r=svg.getBoundingClientRect();
        tip(box,`<b>${dt.toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short'})}, ${String(h).padStart(2,'0')}:00–${String(h).padStart(2,'0')}:59</b><br>`+
          (v==null?'no data':`${fmt(v,1)} Wh · average ${fmt(v,0)} W · ${fmt(v/1000*CFG.price*100,1)} ct`),(x+w)*r.width/W,y*r.height/Ht)});
      c.addEventListener('mouseleave',()=>tip(box))})});
}

/* voltage: 5-minute average line, min/max band, allowed range shaded */
function voltageChart(box,V){
  const svg=box.querySelector('svg');svg.innerHTML='';const W=box.clientWidth,H=box.clientHeight,m={l:46,r:10,t:8,b:24};svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
  if(!V.length){const t=el('text',{x:W/2,y:H/2,'text-anchor':'middle','font-size':12,fill:'var(--muted)'},svg);t.textContent='No data yet';return}
  const lo=Math.floor(Math.min(225,...V.map(p=>p.min))-2),hi=Math.ceil(Math.max(235,...V.map(p=>p.max))+2);
  const ys=v=>m.t+(H-m.t-m.b)*(1-(v-lo)/(hi-lo)),now=Date.now()/1000,t0=now-86400,xs=t=>m.l+(W-m.l-m.r)*(t-t0)/(now-t0);
  const bt=ys(Math.min(253,hi)),bb=ys(Math.max(207,lo));if(lo<207||hi>253)el('rect',{x:m.l,y:bt,width:W-m.l-m.r,height:Math.max(0,bb-bt),fill:'var(--grid)',opacity:.6},svg);
  const step=(hi-lo)>24?10:5,ticks=[];for(let v=Math.ceil(lo/step)*step;v<=hi;v+=step)ticks.push(v);
  ticks.forEach(v=>{const t=el('text',{x:m.l-6,y:ys(v)+4,'text-anchor':'end','font-size':11,fill:'var(--muted)'},svg);t.textContent=v});
  [207,230,253].filter(v=>v>=lo&&v<=hi).forEach(v=>{el('line',{x1:m.l,x2:W-m.r,y1:ys(v),y2:ys(v),stroke:'var(--line)','stroke-dasharray':v==230?'4 3':''},svg)});
  const nl=W<560?2:4;for(let i=0;i<=nl;i++){const t=t0+86400*i/nl;const x=el('text',{x:xs(t),y:H-6,'text-anchor':i==0?'start':i==nl?'end':'middle','font-size':11,fill:'var(--muted)'},svg);x.textContent=hm(t)}
  const pts=V.map(p=>({t:p.t+150,avg:p.avg,max:p.max,min:p.min}));
  segments(pts).forEach(s=>{el('path',{d:'M'+s.map(p=>xs(p.t)+','+ys(p.max)).join('L')+'L'+s.slice().reverse().map(p=>xs(p.t)+','+ys(p.min)).join('L')+'Z',fill:'var(--s1soft)'},svg);
    el('path',{d:'M'+s.map(p=>xs(p.t)+','+ys(p.avg)).join('L'),fill:'none',stroke:'var(--s1)','stroke-width':2,'stroke-linejoin':'round'},svg)});
  const hit=el('rect',{x:m.l,y:m.t,width:W-m.l-m.r,height:H-m.t-m.b,fill:'transparent'},svg);
  hit.addEventListener('mousemove',e=>{const r=svg.getBoundingClientRect();const t=t0+((e.clientX-r.left)*W/r.width-m.l)/(W-m.l-m.r)*86400;
    let b=pts[0];for(const p of pts)if(Math.abs(p.t-t)<Math.abs(b.t-t))b=p;
    tip(box,`<b>${fmt(b.avg,1)} V</b><br><span class="muted">min ${fmt(b.min,1)} · max ${fmt(b.max,1)} V<br>${hm(b.t-150)}–${hm(b.t+150)}</span>`,xs(b.t)*r.width/W,ys(b.avg)*r.height/H)});
  hit.addEventListener('mouseleave',()=>tip(box));
  const mn=Math.min(...V.map(p=>p.min)),mx=Math.max(...V.map(p=>p.max)),out=mn<207||mx>253;
  $('vcsub').textContent=`Lowest ${fmt(mn,1)} V, highest ${fmt(mx,1)} V. `+(out?'Outside the allowed range of 207–253 V at times.':'Always within the allowed range of 207–253 V (230 V ±10 %).');
}

async function insights(){
  INS=await j(sc('/api/insights'));
  drawGauge(LASTP);profileChart($('cc'),INS.profile);splitView(INS.split,INS.projection);heatmap($('hm'),INS.heatmap);voltageChart($('vc'),INS.voltage);
  const D=INS.distribution;
  if(D){const n=D.bins.length,items=D.bins.map(b=>({lab:tk(b.from),v:b.hours,b}));
    barChart($('dh'),items,v=>v===0?'0':fmt(v,v<1?1:0)+'h',it=>`<b>${tk(it.b.from)}–${tk(it.b.from+D.step)} W</b><br>${fmt(it.b.hours,1)} h · ${fmt(it.b.share*100,0)} % of the time`,Math.max(1,Math.ceil(n/(($('dh').clientWidth<500)?5:8))));
    const top=D.bins.reduce((a,b)=>b.share>a.share?b:a);
    $('dhsub').textContent=`Most of the time (${fmt(top.share*100,0)} %) the power is between ${tk(top.from)} and ${tk(top.from+D.step)} W.`}
}

async function j(u){const r=await fetch(u);if(!r.ok)throw new Error(u+' '+r.status);return r.json()}

async function setup(){
  CFG=await j('/api/config');PLUGS=CFG.plugs;
  const SINGLE=PLUGS.length===1;   // one plug: no combined view, no tabs
  if(SINGLE&&ALL){SCOPE=PLUGS[0].id;ALL=false}
  PLUGS.forEach((p,i)=>{COLOR[p.id]=`var(--c${i%6+1})`;NAME[p.id]=p.name});
  if(!ALL&&!NAME[SCOPE]){location.href='/';return}
  // ?rotate=30 cycles Combined -> plug 1 -> plug 2 ... every 30 s (for a wall monitor)
  const rot=+new URLSearchParams(location.search).get('rotate');
  if(rot>=5&&!SINGLE){const order=['/',...PLUGS.map(p=>'/plug/'+encodeURIComponent(p.id))],cur=ALL?'/':'/plug/'+encodeURIComponent(SCOPE);
    const nxt=order[(order.indexOf(cur)+1)%order.length];setTimeout(()=>location.href=nxt+'?rotate='+rot,rot*1000);
    document.querySelectorAll('nav a').forEach(a=>a.href+='?rotate='+rot)}
  $('nav').innerHTML=`<a href="/" class="${ALL?'on':''}"><span class="nd" data-nd="all"></span>Combined</a>`+
    PLUGS.map(p=>`<a href="/plug/${encodeURIComponent(p.id)}" class="${SCOPE===p.id?'on':''}"><span class="nd" data-nd="${esc(p.id)}"></span>${esc(p.name)}</a>`).join('');
  if(SINGLE)$('nav').style.display='none';
  const t=ALL?'Combined consumption':NAME[SCOPE];$('title').textContent=t;document.title=t+' · Energy';
  $('dev').textContent=ALL?PLUGS.map(p=>p.name).join(' + '):'Shelly Plug PM Gen3';
  $('xscope').textContent='Exports: '+(ALL?'all plugs combined, with a column per plug':NAME[SCOPE]);
  $('csv').href=sc('/api/export.csv?hours=24');$('xall').href=sc('/api/export.xlsx');
  if(ALL){
    $('plabel').textContent='Total power now';$('vlabel').textContent='Voltage (average)';$('lplugl').textContent="Plugs' own counters";
    $('plegend').innerHTML='<span><i style="background:var(--text);height:2px"></i>Total</span>'+PLUGS.map(p=>`<span><i style="background:${COLOR[p.id]}"></i>${esc(p.name)}</span>`).join('');
    document.querySelectorAll('.elegend').forEach(e=>e.innerHTML=PLUGS.map(p=>`<span>${sw(p.id)}${esc(p.name)}</span>`).join(''));
  }else{$('plegend').style.display='none';document.querySelectorAll('.elegend').forEach(e=>e.style.display='none')}
}

async function live(){
  try{const d=await j(sc('/api/live'));
    d.plugs.forEach(p=>{const e=document.querySelector(`[data-nd="${CSS.escape(p.id)}"]`);if(e)e.style.background=p.online?'var(--good)':'var(--bad)'});
    const nAll=document.querySelector('[data-nd="all"]'),on=d.plugs.filter(p=>p.online).length;
    if(nAll)nAll.style.background=on==d.plugs.length?'var(--good)':on?'var(--c4)':'var(--bad)';
    $('dot').style.background=d.online?(ALL&&on<d.plugs.length?'var(--c4)':'var(--good)'):'var(--bad)';
    $('state').textContent=!d.online?(ALL?'all plugs offline':'plug offline'):ALL&&on<d.plugs.length?`${on} of ${d.plugs.length} plugs online`:CFG.demo?'demo data':'live';
    $('err').textContent=d.error?d.error:'';
    if(!ALL&&d.device&&d.device.model){const me=d.plugs.find(p=>p.id===SCOPE)||{};
      $('dev').textContent=[d.device.model,'fw '+(d.device.ver||'?'),me.address].filter(Boolean).join(' · ')}
    const s=d.status;if(!s)return;
    LASTP=s.apower;setVal('p',fmt(s.apower,s.apower>=1000?0:1),'W');drawGauge(s.apower);
    $('psub').textContent=(s.aprtpower!=null?'Apparent '+fmt(s.aprtpower,0)+' VA · ':'')+'updated '+new Date(d.ts*1000).toLocaleTimeString();
    if(ALL)$('psplit').innerHTML=d.plugs.map(p=>`<div>${sw(p.id)}${esc(p.name)}<b>${p.online&&p.status?fmt(p.status.apower,1)+' W':'offline'}</b></div>`).join('');
    if(s.aenergy&&s.aenergy.total!=null)$('lplug').textContent=fmt(s.aenergy.total/1000,s.aenergy.total<10000?3:1)+' kWh';
    $('lplug').title='Lifetime counter stored in the plug itself, including use before this logger started';
    setVal('vv',fmt(s.voltage,1),'V');setVal('ii',fmt(s.current,3),'A');
    meter('vmeter',s.voltage,200,260,{band:[207,253],tick:230,l:'200',c:'230',r:'260 V'});
    setVal('pf',s.pf!=null?fmt(s.pf,2):'–');meter('pfmeter',s.pf,0,1,{fill:true,l:'0',r:'1'});$('freq').textContent=s.freq!=null?fmt(s.freq,1)+' Hz':'';
    if(s.errors&&s.errors.length)$('err').textContent='Plug reports: '+s.errors.join(', ');
  }catch(e){$('dot').style.background='var(--bad)';$('state').textContent='logger not reachable'}
}

async function summary(){
  const s=await j(sc('/api/summary'));const kwh=(s.today.wh||0)/1000;
  setVal('et',fmt(kwh,3),'kWh');
  let sub='Yesterday '+fmt((s.yesterday_wh||0)/1000,3)+' kWh';
  if(ALL&&s.today_by_plug){const tot=Object.values(s.today_by_plug).reduce((a,b)=>a+b,0)||1;
    sub=PLUGS.map(p=>`${esc(p.name)} ${fmt(100*(s.today_by_plug[p.id]||0)/tot,0)} %`).join(' · ')+'<br>'+sub}
  $('etsub').innerHTML=sub;
  setVal('ct',fmt(kwh*CFG.price,2),'€');$('ctsub').textContent='at '+fmt(CFG.price,2)+' €/kWh';
  setVal('co',fmt(kwh*CFG.co2,3),'kg');$('cosub').textContent='at '+fmt(CFG.co2*1000,0)+' g/kWh';
  setVal('pk',fmt(s.today.peak,0),'W');$('pksub').textContent='Base load ≈ '+fmt(s.baseload_w,1)+' W ('+fmt((s.baseload_w||0)*8.76,0)+' kWh/yr)';
  const wk=(s.week_wh||0)/1000;setVal('wk',fmt(wk,2),'kWh');$('wksub').textContent=fmt(wk*CFG.price,2)+' € · '+fmt(wk*CFG.co2,2)+' kg CO₂';
  const L=s.lifetime||{};
  $('foot').textContent=`Polling ${PLUGS.length} plug${PLUGS.length>1?'s':''} every ${CFG.interval}s · database keeps every reading`;
  if(!L.first)return;
  const lk=(L.wh||0)/1000,span=(L.last_ts-L.first);
  setVal('lkwh',fmt(lk,lk<10?3:2),'kWh');
  $('lsince').textContent='· '+new Date(L.first*1000).toLocaleString(undefined,{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'});
  $('lsub').textContent=span>3600?'≈ '+fmt(lk/(span/86400),3)+' kWh per day on average':'';
  $('lcost').textContent=fmt(lk*CFG.price,2)+' €';$('lco2').textContent=fmt(lk*CFG.co2,lk*CFG.co2<10?3:1)+' kg';
  $('lrun').textContent=dur(span);
  $('lcov').textContent=L.covered_s!=null&&span>0?fmt(Math.min(100,100*L.covered_s/span),1)+' %':'–';
  $('lcov').title='Share of the time since the first reading that the logger actually recorded data';
  $('lavg').textContent=fmt(L.avg,1)+' W';
  $('lpeak').textContent=fmt(L.peak,0)+' W';
  if(L.peak_ts)$('lpeak').title='at '+new Date(L.peak_ts*1000).toLocaleString();
  $('lrows').textContent=(L.n||0).toLocaleString();
}
function dur(s){if(!(s>0))return'–';const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);
  return d?`${d} d ${h} h`:h?`${h} h ${m} min`:`${m} min`}
function ymd(d){return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')}
function xlink(){const p=new URLSearchParams();if($('xfrom').value)p.set('from',$('xfrom').value);
  if($('xto').value)p.set('to',$('xto').value);p.set('res',$('xres').value);$('xgo').href=sc('/api/export.xlsx?'+p)}
async function initExport(){
  try{const r=await j(sc('/api/range'));if(r.first){$('xfrom').min=$('xto').min=r.first;$('xfrom').value=r.first}
    $('xto').value=ymd(new Date());$('xfrom').max=$('xto').max=ymd(new Date())}catch(e){}
  ['xfrom','xto','xres'].forEach(id=>$(id).addEventListener('change',xlink));
  document.querySelector('.presets').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
    const t=new Date();$('xto').value=ymd(t);
    if(b.dataset.d==='all')$('xfrom').value=$('xfrom').min||ymd(t);
    else{const f=new Date();f.setDate(f.getDate()-(+b.dataset.d));$('xfrom').value=ymd(f)}xlink()});
  $('xgo').addEventListener('click',()=>{$('xgo').classList.add('busy');$('xgo').textContent='Preparing file…';
    setTimeout(()=>{$('xgo').classList.remove('busy');$('xgo').textContent='Download .xlsx'},4000)});
  xlink()}

async function power(){const d=await j(sc('/api/power?minutes='+range));
  const shift=p=>({t:p.t+d.bucket/2,avg:p.avg,max:p.max,min:p.min});
  let series=null;if(d.series){series={};for(const k in d.series)series[k]=d.series[k].map(shift)}
  lineChart($('pc'),d.points.map(shift),range,series)}

const parts=(r,div)=>ALL?PLUGS.map(p=>({id:p.id,v:((r.by_plug||{})[p.id]||0)/div})):undefined;
async function energy(){
  const h=await j(sc('/api/energy?bucket=hour'));const map={};h.rows.forEach(r=>map[r.k]=r);
  const nowH=new Date().getHours();
  const items=[...Array(24)].map((_,i)=>{const k=String(i).padStart(2,'0'),r=map[k]||{};
    return{lab:k,v:r.wh||0,peak:r.peak,dim:i==nowH,parts:parts(r,1)}});
  barChart($('hc'),items,tk,it=>`<b>${it.lab}:00–${it.lab}:59 · ${fmt(it.v,1)} Wh</b>${partsTip(it,'Wh',1)}${it.peak!=null?'<br><span class="muted">peak '+fmt(it.peak,0)+' W</span>':''}${it.dim?'<br><span class="muted">hour in progress</span>':''}`,$('hc').clientWidth<500?4:3);
  const d=await j(sc('/api/energy?bucket=day&days=14'));const dm={};d.rows.forEach(r=>dm[r.k]=r);
  const days=[...Array(14)].map((_,i)=>{const dt=new Date();dt.setHours(12);dt.setDate(dt.getDate()-13+i);
    const k=ymd(dt),r=dm[k]||{};return{k,lab:dt.toLocaleDateString(undefined,{day:'numeric',month:'numeric'}),
      full:dt.toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short'}),v:(r.wh||0)/1000,peak:r.peak,dim:i==13,parts:parts(r,1000)}});
  barChart($('dc'),days,tk,it=>`<b>${it.full} · ${fmt(it.v,3)} kWh</b>${partsTip(it,'kWh',3)}<br>${fmt(it.v*CFG.price,2)} €${it.peak!=null?'<br><span class="muted">peak '+fmt(it.peak,0)+' W</span>':''}`,$('dc').clientWidth<500?3:2,true);
  const pc=ALL?PLUGS.map(p=>`<th>${esc(p.name)}</th>`).join(''):'';
  $('dt').innerHTML=`<table><tr><th>Day</th><th>kWh</th>${pc}<th>€</th><th>kg CO₂</th><th>Peak W</th></tr>`+
    days.slice().reverse().map(x=>`<tr><td>${x.full}</td><td>${fmt(x.v,3)}</td>${ALL?x.parts.map(p=>`<td>${fmt(p.v,3)}</td>`).join(''):''}<td>${fmt(x.v*CFG.price,2)}</td><td>${fmt(x.v*CFG.co2,3)}</td><td>${fmt(x.peak,0)}</td></tr>`).join('')+'</table>';
}

$('range').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
  range=+b.dataset.m;[...$('range').children].forEach(x=>x.classList.toggle('on',x===b));power()});
$('tt').addEventListener('click',e=>{e.preventDefault();const t=$('dt').style.display=='none';
  $('dt').style.display=t?'block':'none';$('dc').style.display=t?'none':'block';$('tt').textContent=t?'Chart':'Table'});
addEventListener('resize',()=>{power();energy();if(INS){drawGauge(LASTP);profileChart($('cc'),INS.profile);heatmap($('hm'),INS.heatmap);voltageChart($('vc'),INS.voltage);insights().catch(()=>{})}});

(async function loop(){
  try{await setup()}catch(e){$('state').textContent='logger not reachable';return}
  initExport();await live();try{await summary();await power();await energy();await insights()}catch(e){console.error(e)}
  setInterval(()=>insights().catch(()=>{}),60000);
  let n=0;setInterval(live,2000);setInterval(()=>{power().catch(()=>{});if(++n%3==0){summary().catch(()=>{});energy().catch(()=>{})}},5000)})();
</script></body></html>
"""


# --------------------------------------------------------------------------- #
# Settings and start-up
# --------------------------------------------------------------------------- #

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env_file(path):
    """Read KEY=VALUE lines (shelly.env) into os.environ. Real environment variables win."""
    if not os.path.isfile(path):
        return False
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return True


def env(name, default=None, cast=str):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    if cast is bool:
        return v.lower() in ("1", "true", "yes", "on")
    return cast(v)


def plug_specs(cfg):
    """Returns [(id, name, address, password)] from --plug, SHELLY_PLUG_<n> or the old SHELLY_IP."""
    specs = []
    if cfg.plug:                                   # --plug "Name,IP" (repeatable)
        for n, s in enumerate(cfg.plug, 1):
            name, _, addr = s.rpartition(",") if "," in s else (f"Plug {n}", "", s)
            specs.append((f"p{n}", name.strip() or f"Plug {n}", addr.strip(), cfg.password))
        return specs
    nums = sorted(int(k[12:]) for k in os.environ
                  if k.startswith("SHELLY_PLUG_") and k[12:].isdigit() and os.environ[k].strip())
    for n in nums:                                 # SHELLY_PLUG_1=Name,IP
        s = os.environ[f"SHELLY_PLUG_{n}"]
        name, _, addr = s.rpartition(",") if "," in s else (f"Plug {n}", "", s)
        specs.append((f"p{n}", name.strip() or f"Plug {n}", addr.strip(),
                      env(f"SHELLY_PLUG_{n}_PASSWORD", cfg.password)))
    if not specs and cfg.ip:                       # single-plug settings from the first version
        specs.append(("p1", env("SHELLY_NAME", "Plug 1"), cfg.ip, cfg.password))
    return specs


def main():
    env_loaded = load_env_file(os.path.join(HERE, "shelly.env"))
    ap = argparse.ArgumentParser(
        description="Shelly Plug PM Gen3 consumption dashboards. Every option can also be set "
                    "in shelly.env next to this script (see shelly.env.example).")
    ap.add_argument("--plug", action="append", metavar='"NAME,IP"',
                    help='a plug to poll, repeat for more plugs [SHELLY_PLUG_1, SHELLY_PLUG_2, ...]')
    ap.add_argument("--ip", default=env("SHELLY_IP"), help="single plug address (older setting) [SHELLY_IP]")
    ap.add_argument("--user", default=env("SHELLY_USER", "admin"), help="auth user, always admin on Gen2+ [SHELLY_USER]")
    ap.add_argument("--password", default=env("SHELLY_PASSWORD"),
                    help="password for all plugs, if auth is enabled [SHELLY_PASSWORD, or SHELLY_PLUG_<n>_PASSWORD]")
    ap.add_argument("--interval", type=float, default=env("SHELLY_INTERVAL", 2.0, float),
                    help="seconds between readings, default 2 [SHELLY_INTERVAL]")
    ap.add_argument("--port", type=int, default=env("SHELLY_PORT", 8080, int), help="dashboard port, default 8080 [SHELLY_PORT]")
    ap.add_argument("--host", default=env("SHELLY_HOST", "0.0.0.0"),
                    help="bind address, default all interfaces [SHELLY_HOST]")
    ap.add_argument("--db", default=env("SHELLY_DB"),
                    help="SQLite file, default data/shelly_energy.db next to the script [SHELLY_DB]")
    ap.add_argument("--price", type=float, default=env("SHELLY_PRICE", 0.30, float), help="electricity price in €/kWh [SHELLY_PRICE]")
    ap.add_argument("--co2", type=float, default=env("SHELLY_CO2", 0.38, float), help="kg CO2 per kWh [SHELLY_CO2]")
    ap.add_argument("--gauge-max", dest="gauge_max", type=float, default=env("SHELLY_GAUGE_MAX", 300.0, float),
                    help="top of the Power now meter in W, 0 = automatic [SHELLY_GAUGE_MAX]")
    ap.add_argument("--demo", action="store_true", default=env("SHELLY_DEMO", False, bool),
                    help="simulate the configured plugs (two if none are set) [SHELLY_DEMO]")
    ap.add_argument("--export", metavar="FILE.xlsx",
                    help="write an Excel export from the database and exit (no polling)")
    ap.add_argument("--scope", default="all", help="export: 'all' (combined) or a plug id like p1")
    ap.add_argument("--from", dest="date_from", metavar="YYYY-MM-DD", help="export start day (default: first reading)")
    ap.add_argument("--to", dest="date_to", metavar="YYYY-MM-DD", help="export end day, inclusive (default: now)")
    ap.add_argument("--res", default="raw", choices=list(RESOLUTIONS),
                    help="export resolution of the Readings sheet (default raw)")
    cfg = ap.parse_args()

    # database path: relative paths are taken relative to this script, so it does not
    # matter which folder the program is started from (systemd, Task Scheduler, ...)
    if not cfg.db:
        cfg.db = os.path.join("data", "shelly_energy.db")
    if cfg.demo:   # never mix simulated readings into the real history
        cfg.db = os.path.join(os.path.dirname(cfg.db) or "data", "shelly_demo.db")
    if not os.path.isabs(cfg.db):
        cfg.db = os.path.join(HERE, cfg.db)
    os.makedirs(os.path.dirname(cfg.db), exist_ok=True)

    if cfg.demo:   # simulate the plugs from the settings, or two if none are set
        specs = plug_specs(cfg) or [("p1", "Extension board", "", None), ("p2", "Robot cell", "", None)]
        plugs = [Plug(pid, name, DemoClient(i % 2), "demo") for i, (pid, name, _a, _p) in enumerate(specs)]
    else:
        timeout = max(1.5, min(4.0, cfg.interval * 0.9))
        plugs = [Plug(pid, name, ShellyClient(addr, cfg.user, pw, timeout), addr)
                 for pid, name, addr, pw in plug_specs(cfg)]
    ids = [p.id for p in plugs]
    if len(set(ids)) != len(ids):
        ap.error(f"duplicate plug ids: {ids}")

    if cfg.export:
        store = Store(cfg.db, ids[0] if ids else "p1")
        if cfg.scope != "all" and cfg.scope not in ids:
            ap.error(f"--scope must be 'all' or one of {ids}")
        first = store.query("SELECT MIN(ts) a FROM readings")[0]["a"] or time.time()
        start = parse_day(cfg.date_from) if cfg.date_from else local_midnight(first)
        end = parse_day(cfg.date_to, end=True) if cfg.date_to else time.time() + 1
        t0 = time.time()
        used, n = build_excel(store, cfg.export, start, end, cfg.res, cfg, plugs, cfg.scope)
        print(f"Wrote {cfg.export}: {n:,} rows at '{used}' resolution in {time.time() - t0:.1f}s")
        return

    if not plugs:
        ap.error("no plugs configured: set SHELLY_PLUG_1=Name,IP in shelly.env, pass --plug, or use --demo")

    store = Store(cfg.db, ids[0])
    poller = Poller(plugs, store, cfg.interval)
    poller.start()
    # warm the "since logging started" totals in the background (first run reads the whole table)
    threading.Thread(target=lambda: [store.lifetime(s, cfg.interval) for s in ["all"] + ids], daemon=True).start()

    srv = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(poller, store, cfg, plugs))
    log(f"Settings from {'shelly.env + ' if env_loaded else ''}command line, database {cfg.db}")
    for p in plugs:
        log(f"  {p.id}: {p.name} at {p.address}   -> http://localhost:{cfg.port}/plug/{p.id}")
    log(f"Polling every {cfg.interval}s. {'Combined dashboard' if len(plugs) > 1 else 'Dashboard'}: "
        f"http://localhost:{cfg.port}/  (stop with Ctrl+C)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
