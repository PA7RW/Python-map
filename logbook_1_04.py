"""Lokaal logbook (SQLite) met download vanaf QRZ.com en QSL-etiketten. Verzenden naar QRZ.com: qrz_upload_1_02.py."""
import ctypes
import html
import http.client
import json
import os
import re
import sqlite3
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timedelta
from tkinter import messagebox, simpledialog, ttk

import label_print_1_00 as label_print
from logbooks_1_00 import STATION_KEYS, find_by_callsign
from setup_wizard_1_00 import STATION_FIELDS, is_valid_callsign

QRZ_API_URL = "https://logbook.qrz.com/api"
USER_AGENT = "PA7RWAssist/3.05"
PAGE_SIZE = 250
MAX_ROWS_SHOWN = 5000
CONFIRM_LABELS_ABOVE = 10
# Zelfde station, band en mode binnen deze tijd is dezelfde QSO; QRZ.com bewaart tijden op de minuut
SAME_QSO_WINDOW = timedelta(minutes=10)
UNCHECKED, CHECKED = "☐", "☑"

COLUMNS = [
    ("qso_date", "Datum", 85), ("time_on", "UTC", 50), ("call", "Call", 90), ("band", "Band", 50),
    ("freq", "MHz", 75), ("mode", "Mode", 60), ("rst_sent", "RST TX", 55), ("rst_rcvd", "RST RX", 55),
    ("name", "Naam", 130), ("country", "Land", 120), ("gridsquare", "Locator", 70), ("confirmed", "Bevestigd", 70),
]

# Eigen markering gaat voor; zonder eigen markering geldt wat QRZ.com meldt
SENT_SQL = (
    "CASE WHEN qsl_card != '' THEN qsl_card "
    "ELSE upper(coalesce(json_extract(adif_json, '$.qsl_sent'), '')) END = 'Y'"
)
# qrz_error is leeg (nog verzenden), ALREADY_ON_QRZ, of de reden waarom QRZ.com de QSO weigerde
ALREADY_ON_QRZ = "DUPLICATE"
QRZ_STATUS_SQL = (
    f"CASE WHEN qrz_logid IS NOT NULL OR qrz_error = '{ALREADY_ON_QRZ}' THEN 'Ja' "
    "WHEN qrz_error = '' THEN 'Wacht' ELSE 'Fout' END"
)
# Download en verzenden mogen niet door elkaar lopen
QRZ_LOCK = threading.Lock()
# Bij het opstarten openen meerdere threads het logbook; slechts één mag de tabel maken of uitbreiden
SCHEMA_LOCK = threading.Lock()
QSL_VIA_SQL = "coalesce(json_extract(adif_json, '$.qsl_via'), '')"


def get_base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


# --- API-sleutel: versleuteld met Windows DPAPI, alleen leesbaar voor deze Windows-gebruiker ---
class _DataBlob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(func_name, data):
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    if not getattr(crypt32, func_name)(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.data, blob_out.size)
    finally:
        kernel32.LocalFree(blob_out.data)


def save_api_key(path, key):
    encrypted = _dpapi("CryptProtectData", key.encode("utf-8"))
    with open(path, "wb") as f:
        f.write(encrypted)


def load_api_key(path):
    try:
        with open(path, "rb") as f:
            return _dpapi("CryptUnprotectData", f.read()).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


# --- ADIF ---
TAG_RE = re.compile(r"<(?:(eor|eoh)|([a-z0-9_]+):(\d+)(?::[^<>]*)?)>", re.IGNORECASE)


def parse_adif(text):
    """Zet ADIF-tekst om naar een lijst dicts met veldnamen in kleine letters."""
    records, record, pos = [], {}, 0
    while match := TAG_RE.search(text, pos):
        pos = match.end()
        marker = (match.group(1) or "").lower()
        if marker:
            if marker == "eor" and record:
                records.append(record)
            record = {}
            continue
        value, pos = _read_value(text, pos, int(match.group(3)))
        record[match.group(2).lower()] = value.strip()
    return records


def _read_value(text, pos, length):
    # De lengte kan in tekens of in UTF-8-bytes zijn opgegeven; kies wat aansluit op het volgende veld
    by_bytes = text[pos:pos + length].encode("utf-8")[:length].decode("utf-8", errors="ignore")
    for size in (length, len(by_bytes)):
        if re.compile(r"\s*(?:<|$)").match(text, min(pos + size, len(text))):
            return text[pos:pos + size], pos + size
    following = TAG_RE.search(text, pos)
    end = following.start() if following else len(text)
    return text[pos:end], end


# --- QRZ.com Logbook API ---
class QRZError(Exception):
    pass


class QRZRejected(Exception):
    """QRZ.com weigert deze ene QSO; opnieuw proberen heeft zonder wijziging geen zin."""


class SyncCancelled(Exception):
    pass


def parse_response(body):
    """Splits een QRZ-antwoord (NAAM=waarde&NAAM=waarde) zonder de ADIF-inhoud te breken."""
    fields = {}
    for part in re.split(r"&(?=(?:RESULT|REASON|LOGIDS|LOGID|COUNT|ADIF|DATA|EXTENDED)=)", body.strip()):
        # QRZ.com wisselt de volgorde en stuurt ook andere velden mee, zoals RESULT=OK&DXCC_COUNT=152.
        # Alleen in ADIF, DATA en REASON kan '&NAAM=' bij de tekst zelf horen.
        is_text = re.match(r"\s*(?:ADIF|DATA|REASON)=", part)
        for item in [part] if is_text else re.split(r"&(?=[A-Z_]+=)", part):
            name, _, value = item.partition("=")
            fields[name.strip().upper()] = html.unescape(value).strip()
    return fields


class QRZClient:
    def __init__(self, api_key, cancel_event, url=QRZ_API_URL):
        self.api_key = api_key
        self.cancel_event = cancel_event
        self.url = url

    def request(self, action, option=None, adif=None):
        params = {"KEY": self.api_key, "ACTION": action}
        if option:
            params["OPTION"] = option
        if adif:
            params["ADIF"] = adif
        req = urllib.request.Request(
            self.url, data=urllib.parse.urlencode(params).encode("ascii"), headers={"User-Agent": USER_AGENT}
        )
        for attempt in range(3):
            if self.cancel_event.is_set():
                raise SyncCancelled
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read()
                break
            except urllib.error.HTTPError as e:
                raise QRZError(self.describe_http_error(e)) from e
            except (OSError, http.client.HTTPException) as e:
                if attempt == 2:
                    raise QRZError(f"QRZ.com is niet bereikbaar: {e}") from e
                self.cancel_event.wait(2)
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            body = raw.decode("latin-1")
        return body, parse_response(body)

    def describe_http_error(self, error):
        try:
            reason = parse_response(error.read().decode("utf-8", errors="replace")).get("REASON", "")
        except (OSError, http.client.HTTPException):
            reason = ""
        if error.code in (401, 403):
            msg = (
                f"QRZ.com weigert de toegang (HTTP {error.code}).\n\nControleer de API-sleutel via "
                "'QRZ API-sleutel...' en of je QRZ-abonnement toegang tot de Logbook API geeft."
            )
        else:
            msg = f"QRZ.com weigerde het verzoek (HTTP {error.code})."
        if reason:
            msg += f"\n\nMelding van QRZ: {reason.replace(self.api_key, '***')[:300]}"
        return msg

    def check(self, fields):
        if fields.get("RESULT") != "OK":
            reason = fields.get("REASON") or fields.get("RESULT") or "onbekend antwoord"
            raise QRZError(f"QRZ.com meldt: {reason.replace(self.api_key, '***')[:300]}")

    def insert(self, adif):
        """Voeg één QSO toe. Geeft het logid, of None als de QSO al op QRZ.com staat."""
        _, fields = self.request("INSERT", adif=adif)
        reason = fields.get("REASON", "")
        if fields.get("RESULT") == "FAIL" and reason:
            if "duplicate" in reason.lower():
                return None
            # Problemen met sleutel of abonnement gelden voor alle QSO's en horen niet bij deze ene
            if not re.search(r"api key|access key|subscri|privilege", reason, re.IGNORECASE):
                raise QRZRejected(reason.replace(self.api_key, "***")[:300])
        self.check(fields)
        logid = fields.get("LOGID", "")
        return int(logid) if logid.isdigit() else None

    def get_total(self):
        body, fields = self.request("STATUS")
        self.check(fields)
        match = re.search(r"(?:^|[&=])COUNT=(\d+)", body)
        return int(match.group(1)) if match else None

    def fetch_all(self, on_progress):
        """Haal alle QSO's op. Geeft (records per logid, totaal volgens QRZ of None) terug."""
        total = self.get_total()
        found, after = {}, 0
        on_progress(0, total)
        while total is None or len(found) < total:
            _, fields = self.request("FETCH", f"MAX:{PAGE_SIZE},AFTERLOGID:{after}")
            if fields.get("COUNT") == "0":
                break
            self.check(fields)
            page = {}
            for record in parse_adif(fields.get("ADIF", "")):
                logid = record.get("app_qrzlog_logid", "")
                if not logid.isdigit():
                    raise QRZError("Onverwacht antwoord van QRZ.com: een QSO zonder logid.")
                page[int(logid)] = record
            if fields.get("COUNT", "").isdigit() and not page:
                raise QRZError("Onverwacht antwoord van QRZ.com: de QSO's zijn niet leesbaar.")
            # Zonder hogere logids is er niets nieuws meer; zo kan de lus nooit eindeloos doorgaan
            if not page or max(page) <= after:
                break
            found.update(page)
            after = max(page)
            on_progress(len(found), total)
        return found, total


# --- Dubbele QSO's herkennen ---
def qso_key(call, band, mode):
    return call.upper(), band.lower(), mode.upper()


def qso_time(qso_date, time_on):
    """Begintijd als datetime, of None als datum of tijd onbruikbaar is."""
    try:
        return datetime.strptime(qso_date + time_on.ljust(6, "0")[:6], "%Y%m%d%H%M%S")
    except ValueError:
        return None


class QSOIndex:
    """Zoekt QSO's op station, band, mode en tijd."""

    def __init__(self, rows=()):
        self.entries = {}
        for qso_id, call, band, mode, qso_date, time_on in rows:
            self.add(qso_id, call, band, mode, qso_date, time_on)

    def add(self, qso_id, call, band, mode, qso_date, time_on):
        when = qso_time(qso_date, time_on)
        if when:
            self.entries.setdefault(qso_key(call, band, mode), []).append((when, qso_id))

    def find(self, call, band, mode, qso_date, time_on, remove=False):
        """Geeft het id van de dichtstbijzijnde overeenkomende QSO, of None."""
        when = qso_time(qso_date, time_on)
        entries = self.entries.get(qso_key(call, band, mode), [])
        matches = [entry for entry in entries if when and abs(entry[0] - when) <= SAME_QSO_WINDOW]
        if not matches:
            return None
        best = min(matches, key=lambda entry: abs(entry[0] - when))
        if remove:
            entries.remove(best)
        return best[1]


# --- Database ---
class LogbookDB:
    """Elk gebruik opent een eigen verbinding, zodat ook een achtergrondthread veilig kan schrijven."""

    def __init__(self, path):
        self.path = path
        with SCHEMA_LOCK, closing(self.connect()) as con, con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS qso (id INTEGER PRIMARY KEY, qrz_logid INTEGER UNIQUE, "
                + ", ".join(f'"{name}" TEXT NOT NULL DEFAULT \'\'' for name, _, _ in COLUMNS)
                + ", adif_json TEXT NOT NULL)"
            )
            self.add_local_columns(con)

    def add_local_columns(self, con):
        """Breid een logbook van een oudere versie uit, na het maken van een reservekopie."""
        existing = {row[1] for row in con.execute("PRAGMA table_info(qso)")}
        # Deze kolommen worden nooit door een QRZ-download overschreven
        new = {
            "qsl_card": "TEXT NOT NULL DEFAULT ''",
            "deleted": "INTEGER NOT NULL DEFAULT 0",
            "qrz_error": "TEXT NOT NULL DEFAULT ''",
        }
        missing = [name for name in new if name not in existing]
        if missing and con.execute("SELECT 1 FROM qso LIMIT 1").fetchone():
            backup_path = self.path + ".backup-3.05"
            if not os.path.exists(backup_path):
                with closing(sqlite3.connect(backup_path)) as backup:
                    con.backup(backup)
        for name in missing:
            con.execute(f"ALTER TABLE qso ADD COLUMN {name} {new[name]}")

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def to_dict(record):
        row = {name: record.get(name, "") for name, _, _ in COLUMNS}
        row["mode"] = record.get("submode") or record.get("mode", "")
        row["call"] = row["call"].upper()
        row["band"] = row["band"].lower()
        confirmed = record.get("app_qrzlog_status", "").upper() == "C" or any(
            record.get(field, "").upper() == "Y" for field in ("qsl_rcvd", "lotw_qsl_rcvd", "eqsl_qsl_rcvd")
        )
        row["confirmed"] = "Ja" if confirmed else ""
        return row

    def store_qrz(self, found, remove_missing):
        """Voeg toe of werk bij in één transactie. Eigen QSO's zonder QRZ-logid blijven altijd staan."""
        names = [name for name, _, _ in COLUMNS] + ["adif_json"]
        sql = (
            "INSERT INTO qso (qrz_logid, " + ", ".join(f'"{n}"' for n in names) + ") VALUES ("
            + ", ".join("?" * (len(names) + 1)) + ") ON CONFLICT(qrz_logid) DO UPDATE SET "
            + ", ".join(f'"{n}"=excluded."{n}"' for n in names)
        )
        with closing(self.connect()) as con, con:
            old = {r[0] for r in con.execute("SELECT qrz_logid FROM qso WHERE qrz_logid IS NOT NULL")}
            self.link_local_qsos(con, {logid: rec for logid, rec in found.items() if logid not in old})
            con.executemany(sql, (
                [logid, *self.to_dict(rec).values(), json.dumps(rec, ensure_ascii=False)] for logid, rec in found.items()
            ))
            missing = old - found.keys() if remove_missing else set()
            con.executemany("DELETE FROM qso WHERE qrz_logid=?", ((logid,) for logid in missing))
        return len(found.keys() - old), len(missing)

    INDEX_SQL = 'SELECT id, "call", band, "mode", qso_date, time_on FROM qso'

    def link_local_qsos(self, con, new_records):
        """Koppel eigen QSO's aan hun QRZ-logid, zodat ze niet dubbel komen en hun markeringen houden."""
        index = QSOIndex(con.execute(self.INDEX_SQL + " WHERE qrz_logid IS NULL"))
        for logid, record in new_records.items():
            row = self.to_dict(record)
            qso_id = index.find(row["call"], row["band"], row["mode"], row["qso_date"], row["time_on"], remove=True)
            if qso_id is not None:
                con.execute("UPDATE qso SET qrz_logid = ? WHERE id = ?", (logid, qso_id))

    def add_local(self, records, count_deleted=True):
        """Voeg QSO's toe die nog niet in het logbook staan. Geeft de toegevoegde roepnamen terug.

        Met count_deleted=False mag een verwijderde QSO opnieuw worden gelogd, bijvoorbeeld na een correctie.
        """
        added = []
        with closing(self.connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            # Voor het WSJT-log tellen verwijderde QSO's mee, anders zou het ze steeds terugzetten
            index = QSOIndex(con.execute(self.INDEX_SQL + ("" if count_deleted else " WHERE deleted = 0")))
            for record in records:
                row = self.to_dict(record)
                fields = (row["call"], row["band"], row["mode"], row["qso_date"], row["time_on"])
                if not row["call"] or not qso_time(row["qso_date"], row["time_on"]) or index.find(*fields) is not None:
                    continue
                cursor = con.execute(
                    "INSERT INTO qso (" + ", ".join(f'"{name}"' for name in row) + ", adif_json) VALUES ("
                    + ", ".join("?" * (len(row) + 1)) + ")",
                    [*row.values(), json.dumps(record, ensure_ascii=False)]
                )
                index.add(cursor.lastrowid, *fields)
                added.append(row["call"])
        return added

    def filter_missing(self, records):
        """Geeft alleen de QSO's die niet in dit logbook staan; verwijderde tellen mee als aanwezig."""
        with closing(self.connect()) as con:
            index = QSOIndex(con.execute(self.INDEX_SQL))
        rows = ((record, self.to_dict(record)) for record in records)
        return [
            record for record, row in rows
            if index.find(row["call"], row["band"], row["mode"], row["qso_date"], row["time_on"]) is None
        ]

    def search(self, text):
        """Geeft (rijen met id voorop en verzonden, QRZ-status en QSL Via achteraan, nieuwste eerst; aantal gevonden; aantal totaal) terug."""
        where, args = " WHERE deleted = 0", []
        if text:
            fields = ("call", "name", "country", "band", "mode", "gridsquare", "qso_date")
            # instr in plaats van LIKE: dan hebben % en _ geen speciale betekenis
            sources = [f'"{f}"' for f in fields] + [QSL_VIA_SQL]
            where += " AND (" + " OR ".join(f"instr(lower({source}), ?) > 0" for source in sources) + ")"
            args = [text.lower()] * len(sources)
        cols = ", ".join(f'"{name}"' for name, _, _ in COLUMNS)
        with closing(self.connect()) as con:
            total = con.execute("SELECT count(*) FROM qso WHERE deleted = 0").fetchone()[0]
            count = con.execute("SELECT count(*) FROM qso" + where, args).fetchone()[0]
            rows = con.execute(
                f"SELECT id, {cols}, {SENT_SQL}, {QRZ_STATUS_SQL}, {QSL_VIA_SQL} FROM qso{where} ORDER BY qso_date DESC, time_on DESC, id DESC LIMIT {MAX_ROWS_SHOWN}",
                args
            ).fetchall()
        return rows, count, total

    def get_qsos(self, ids):
        """Geeft de gevraagde QSO's als dicts terug, oudste eerst; niet meer bestaande ids vallen weg."""
        ids, qsos = list(ids), []
        with closing(self.connect()) as con:
            con.row_factory = sqlite3.Row
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                marks = ",".join("?" * len(part))
                qsos += [dict(r) for r in con.execute(f"SELECT * FROM qso WHERE deleted = 0 AND id IN ({marks})", part)]
        return sorted(qsos, key=lambda q: (q["qso_date"], q["time_on"], q["id"]))

    def mark_sent(self, ids, sent):
        with closing(self.connect()) as con, con:
            con.executemany("UPDATE qso SET qsl_card = ? WHERE id = ?", (("Y" if sent else "N", i) for i in ids))

    def delete_qsos(self, ids):
        """Verberg QSO's. De rij blijft bestaan, anders zet een volgende QRZ-download hem weer terug."""
        with closing(self.connect()) as con, con:
            con.executemany("UPDATE qso SET deleted = 1 WHERE id = ?", ((i,) for i in ids))

    # --- Verzenden naar QRZ.com ---
    PENDING_SQL = "qrz_logid IS NULL AND qrz_error = '' AND deleted = 0"

    def get_pending_ids(self):
        with closing(self.connect()) as con:
            return [r[0] for r in con.execute(
                f"SELECT id FROM qso WHERE {self.PENDING_SQL} ORDER BY qso_date, time_on, id"
            )]

    def get_pending_record(self, qso_id):
        """Geeft de ADIF-velden, of None als de QSO intussen verwijderd of al gekoppeld is."""
        with closing(self.connect()) as con:
            row = con.execute(f"SELECT adif_json FROM qso WHERE id = ? AND {self.PENDING_SQL}", (qso_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def set_uploaded(self, qso_id, logid):
        with closing(self.connect()) as con, con:
            known = con.execute("SELECT 1 FROM qso WHERE qrz_logid = ?", (logid,)).fetchone()
            if logid is None or known:
                # Het logid volgt bij de volgende download
                con.execute("UPDATE qso SET qrz_error = ? WHERE id = ?", (ALREADY_ON_QRZ, qso_id))
            else:
                con.execute("UPDATE qso SET qrz_logid = ? WHERE id = ?", (logid, qso_id))

    def set_upload_error(self, qso_id, reason):
        with closing(self.connect()) as con, con:
            con.execute("UPDATE qso SET qrz_error = ? WHERE id = ?", (reason, qso_id))

    def get_upload_error(self, qso_id):
        with closing(self.connect()) as con:
            row = con.execute("SELECT qrz_error FROM qso WHERE id = ?", (qso_id,)).fetchone()
        return row[0] if row else ""


def get_key_path(book_id=""):
    return os.path.join(get_base_dir(), f"qrz_key_{book_id}.dat" if book_id else "qrz_key.dat")


def open_logbook_db(book_id=""):
    return LogbookDB(os.path.join(get_base_dir(), f"logbook_{book_id}.db" if book_id else "logbook.db"))


# --- Venster ---
class LogbookWindow:
    def __init__(self, app):
        self.app = app
        # Dit logbook is te zien; welk logbook nieuwe QSO's krijgt, staat in app.active_book
        self.book = app.active_book
        self.db = open_logbook_db(self.book["id"])
        self.key_path = get_key_path(self.book["id"])
        self.cancel_event = threading.Event()
        self.is_syncing = False
        self.search_job = None
        self.checked_ids = set()  # blijft bewaard bij zoeken, ook voor rijen die niet zichtbaar zijn
        self.is_printing = False

        self.win = tk.Toplevel(app.root)
        self.win.title("Logbook - PA7RWAssist")
        self.win.geometry("1280x560")
        self.win.minsize(700, 300)
        self.win.protocol("WM_DELETE_WINDOW", self.on_close)
        self.create_widgets()
        self.show_book_state()
        self.refresh()

    # --- Kiezen tussen logbooks ---
    def create_book_row(self):
        row = ttk.Frame(self.win, padding=(8, 8, 8, 0))
        row.pack(fill="x")
        ttk.Label(row, text="Logbook:").pack(side="left")
        self.book_combo = ttk.Combobox(row, width=16, state="readonly", font=("Arial", 10, "bold"))
        self.book_combo.pack(side="left", padx=6)
        self.book_combo.bind("<<ComboboxSelected>>", self.on_book_selected)
        ttk.Button(row, text="Nieuw logbook...", command=self.add_book).pack(side="left")
        self.lbl_book = ttk.Label(row, font=("Arial", 9, "bold"))
        self.lbl_book.pack(side="left", padx=(16, 8))
        self.btn_use_book = ttk.Button(row, command=self.use_book)

    def show_book_state(self):
        """Laat zien of dit het actieve logbook is; ook aan te roepen na een wijziging in Station Setup."""
        callsign, active = self.book["station"]["callsign"], self.app.active_book
        self.book_combo.config(values=[book["station"]["callsign"] for book in self.app.logbooks])
        self.book_combo.set(callsign)
        self.win.title(f"Logbook {callsign} - PA7RWAssist")
        if self.book is active:
            self.lbl_book.config(text="In gebruik: nieuwe QSO's komen in dit logbook", foreground="green")
            self.btn_use_book.pack_forget()
        else:
            self.lbl_book.config(
                text=f"Alleen bekijken: nieuwe QSO's gaan naar {active['station']['callsign']}", foreground="#c2410c"
            )
            self.btn_use_book.config(text=f"{callsign} gebruiken")
            self.btn_use_book.pack(side="left")

    def is_busy(self):
        if self.is_syncing or self.is_printing:
            messagebox.showinfo("Logbook", "Wacht tot het ophalen of printen klaar is.", parent=self.win)
            return True
        return False

    def on_book_selected(self, _=None):
        book = self.app.logbooks[self.book_combo.current()]
        if book is not self.book and not self.is_busy():
            self.show_book(book)
        self.book_combo.set(self.book["station"]["callsign"])
        self.book_combo.selection_clear()

    def show_book(self, book):
        try:
            db = open_logbook_db(book["id"])
        except (OSError, sqlite3.Error) as e:
            messagebox.showerror("Logbook", f"Dit logbook kan niet worden geopend:\n{e}", parent=self.win)
            return
        self.book, self.db, self.key_path = book, db, get_key_path(book["id"])
        self.checked_ids.clear()
        self.auto_upload_var.set(self.app.is_qrz_upload_enabled(book))
        self.lbl_status.config(text="")
        self.show_book_state()
        self.refresh()

    def use_book(self):
        self.app.activate_logbook(self.book, self.win)
        self.show_book_state()

    def add_book(self):
        if self.is_busy():
            return
        dlg = tk.Toplevel(self.win)
        dlg.title("Nieuw logbook")
        dlg.resizable(False, False)
        dlg.transient(self.win)
        dlg.grab_set()
        frame = ttk.Frame(dlg, padding=14)
        frame.pack()
        ttk.Label(
            frame, wraplength=400, justify="left",
            text="Voor een tweede call, bijvoorbeeld F/PA7RW in Frankrijk. Dit logbook krijgt eigen stationsgegevens "
            "en een eigen QRZ-sleutel. Maak op QRZ.com dus ook een logbook voor deze call."
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        station = self.app.active_book["station"]
        variables = {key: tk.StringVar(value=station[key] if key == "operator" else "") for key in STATION_KEYS}
        for row, (key, label) in enumerate(STATION_FIELDS, start=1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=4)
            entry = ttk.Entry(frame, textvariable=variables[key], width=28)
            entry.grid(row=row, column=1, sticky="w", padx=(10, 0))
            if key == "callsign":
                entry.focus_set()

        def save():
            values = {key: " ".join(variable.get().split()) for key, variable in variables.items()}
            values["callsign"], values["grid"] = values["callsign"].upper(), values["grid"].upper()
            if not is_valid_callsign(values["callsign"]):
                messagebox.showwarning("Nieuw logbook", "Vul geldige roepletters in, bijvoorbeeld F/PA1ABC.", parent=dlg)
            elif find_by_callsign(self.app.logbooks, values["callsign"]):
                messagebox.showwarning("Nieuw logbook", f"Er is al een logbook voor {values['callsign']}.", parent=dlg)
            else:
                dlg.destroy()
                self.show_book(self.app.add_logbook(values))
        buttons = ttk.Frame(frame)
        buttons.grid(row=8, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Annuleren", command=dlg.destroy).pack(side="left", padx=4)
        ttk.Button(buttons, text="Toevoegen", command=save).pack(side="left")

    def create_widgets(self):
        self.create_book_row()
        top = ttk.Frame(self.win, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Zoeken:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", self.on_search)
        ttk.Entry(top, textvariable=self.search_var, width=24).pack(side="left", padx=6)
        self.btn_sync = ttk.Button(top, text="Ophalen van QRZ.com", command=self.toggle_sync)
        self.btn_sync.pack(side="right")
        ttk.Button(top, text="QRZ API-sleutel...", command=self.ask_api_key).pack(side="right", padx=6)
        self.btn_print = ttk.Button(top, text="Print labels", command=self.open_print_preview, state="disabled")
        self.btn_print.pack(side="left", padx=(12, 4))
        self.btn_uncheck = ttk.Button(top, text="Vinkjes wissen", command=self.clear_checks, state="disabled")
        self.btn_uncheck.pack(side="left")
        self.btn_delete = ttk.Button(top, text="Verwijder QSO", command=self.delete_selected, state="disabled")
        self.btn_delete.pack(side="left", padx=4)

        # Onderbalk vóór de tabel plaatsen, zodat die zichtbaar blijft in een klein venster
        bottom = ttk.Frame(self.win, padding=(8, 4))
        bottom.pack(side="bottom", fill="x")
        self.lbl_count = ttk.Label(bottom)
        self.lbl_count.pack(side="left")
        self.auto_upload_var = tk.BooleanVar(value=self.app.is_qrz_upload_enabled(self.book))
        ttk.Checkbutton(
            bottom, text="Nieuwe QSO's automatisch naar QRZ.com sturen", variable=self.auto_upload_var,
            command=lambda: self.set_auto_upload(self.auto_upload_var.get())
        ).pack(side="left", padx=20)
        self.lbl_status = ttk.Label(bottom)
        self.lbl_status.pack(side="right")

        table = ttk.Frame(self.win)
        table.pack(fill="both", expand=True, padx=8)
        self.tree = ttk.Treeview(table, columns=["check"] + [c[0] for c in COLUMNS] + ["sent", "qrz", "qsl_via"], show="headings")
        self.tree.heading("check", text=UNCHECKED, command=self.toggle_all_shown)
        self.tree.column("check", width=32, minwidth=32, stretch=False, anchor="center")
        for name, title, width in COLUMNS:
            self.tree.heading(name, text=title, anchor="w")
            self.tree.column(name, width=width, minwidth=40)
        self.tree.heading("sent", text="Verz.", anchor="w")
        self.tree.column("sent", width=45, minwidth=40)
        self.tree.heading("qrz", text="QRZ", anchor="w")
        self.tree.column("qrz", width=50, minwidth=40)
        self.tree.heading("qsl_via", text="QSL Via", anchor="w")
        self.tree.column("qsl_via", width=200, minwidth=40)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Button-1>", self.on_tree_click)
        self.tree.bind("<space>", self.on_tree_space)
        self.tree.bind("<Double-1>", self.on_tree_double_click)
        self.tree.bind("<Delete>", self.delete_selected)
        self.tree.bind("<<TreeviewSelect>>", self.update_delete_button)

    def set_auto_upload(self, enabled):
        waiting = len(self.db.get_pending_ids()) if enabled else 0
        if waiting and not messagebox.askyesno(
            "QRZ.com", f"{waiting} QSO's in dit logbook staan nog niet op QRZ.com.\n\nDie worden dan ook verzonden. Doorgaan?",
            parent=self.win
        ):
            self.auto_upload_var.set(False)
            return
        self.app.set_qrz_upload(self.book, enabled)

    def on_search(self, *_):
        if self.search_job:
            self.win.after_cancel(self.search_job)
        self.search_job = self.win.after(250, self.refresh)

    def refresh(self):
        self.search_job = None
        rows, count, total = self.db.search(self.search_var.get().strip())
        self.tree.delete(*self.tree.get_children())
        for qso_id, date, time_on, *rest, sent, qrz_status, qsl_via in rows:
            mark = CHECKED if qso_id in self.checked_ids else UNCHECKED
            values = (mark, label_print.format_date(date), label_print.format_time(time_on), *rest, "Ja" if sent else "", qrz_status, " ".join(qsl_via.split()))
            self.tree.insert("", "end", iid=str(qso_id), values=values)
        self.update_check_controls()
        self.update_delete_button()
        text = f"{count} van {total} QSO's" if count != total else f"{total} QSO's"
        if count > len(rows):
            text += f" (nieuwste {len(rows)} getoond)"
        self.lbl_count.config(text=text)

    # --- Aanvinken ---
    def set_checked(self, row_ids, checked):
        for row_id in row_ids:
            if checked:
                self.checked_ids.add(int(row_id))
            else:
                self.checked_ids.discard(int(row_id))
            self.tree.set(row_id, "check", CHECKED if checked else UNCHECKED)
        self.update_check_controls()

    def on_tree_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell" or self.tree.identify_column(event.x) != "#1":
            return None
        row_id = self.tree.identify_row(event.y)
        self.set_checked([row_id], int(row_id) not in self.checked_ids)
        return "break"

    def on_tree_space(self, _=None):
        rows = self.tree.selection()
        self.set_checked(rows, not all(int(r) in self.checked_ids for r in rows))
        return "break"

    def all_shown_checked(self):
        rows = self.tree.get_children()
        return bool(rows) and all(int(r) in self.checked_ids for r in rows)

    def toggle_all_shown(self):
        self.set_checked(self.tree.get_children(), not self.all_shown_checked())

    def clear_checks(self):
        self.checked_ids.clear()
        self.set_checked(self.tree.get_children(), False)

    def update_check_controls(self):
        count = len(self.checked_ids)
        self.btn_print.config(
            text=f"Print labels ({count} QSO's)" if count else "Print labels",
            state="normal" if count and not self.is_printing else "disabled"
        )
        self.btn_uncheck.config(state="normal" if count else "disabled")
        self.tree.heading("check", text=CHECKED if self.all_shown_checked() else UNCHECKED)

    # --- QSL-kaart verzonden ---
    def set_sent(self, ids, sent):
        try:
            self.db.mark_sent(ids, sent)
        except sqlite3.Error as e:
            messagebox.showerror("Logbook", f"Opslaan is mislukt:\n{e}", parent=self.win)
            return
        for qso_id in ids:
            if self.tree.exists(str(qso_id)):
                self.tree.set(str(qso_id), "sent", "Ja" if sent else "")

    def on_tree_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        column = self.tree.column(self.tree.identify_column(event.x), "id")
        row_id = self.tree.identify_row(event.y)
        if column == "qrz" and self.tree.set(row_id, "qrz") == "Fout":
            self.ask_upload_retry(int(row_id))
            return "break"
        if column != "sent":
            return None
        self.set_sent([int(row_id)], not self.tree.set(row_id, "sent"))
        return "break"

    def ask_upload_retry(self, qso_id):
        if messagebox.askyesno(
            "Niet geaccepteerd door QRZ.com",
            f"QRZ.com meldt:\n{self.db.get_upload_error(qso_id)}\n\nOpnieuw proberen?", parent=self.win
        ):
            self.db.set_upload_error(qso_id, "")
            self.refresh()
            self.app.qrz_uploader.wake()

    # --- Verwijderen ---
    def update_delete_button(self, _=None):
        count = len(self.tree.selection())
        self.btn_delete.config(
            text=f"Verwijder {count} QSO's" if count > 1 else "Verwijder QSO",
            state="normal" if count else "disabled"
        )

    def delete_selected(self, _=None):
        rows = self.tree.selection()
        if not rows:
            return
        lines = [" ".join(str(self.tree.set(r, c)) for c in ("qso_date", "time_on", "call", "band", "mode")) for r in rows[:10]]
        if len(rows) > 10:
            lines.append(f"... en nog {len(rows) - 10}")
        what = "deze QSO" if len(rows) == 1 else f"deze {len(rows)} QSO's"
        if not messagebox.askyesno(
            "QSO verwijderen",
            f"Wil je {what} uit dit logbook verwijderen?\n\n" + "\n".join(lines)
            + "\n\nOp QRZ.com verandert er niets.",
            icon="warning", default="no", parent=self.win
        ):
            return
        ids = [int(r) for r in rows]
        try:
            self.db.delete_qsos(ids)
        except sqlite3.Error as e:
            messagebox.showerror("Logbook", f"Verwijderen is mislukt:\n{e}", parent=self.win)
            return
        self.checked_ids.difference_update(ids)
        position = self.tree.yview()[0]
        self.refresh()
        self.tree.yview_moveto(position)
        self.lbl_status.config(text=f"{len(ids)} QSO('s) verwijderd")

    # --- Etiketten ---
    def open_print_preview(self):
        qsos = self.db.get_qsos(self.checked_ids)
        if not qsos:
            return
        station = self.book["station"]
        labels = [label_print.build_label(group, station) for group in label_print.group_qsos(qsos)]
        try:
            printer, _ = label_print.find_label_printer()
            qso_ids = [q["id"] for q in qsos]
            LabelPreview(self.win, labels, printer, lambda to_print: self.start_print(to_print, qso_ids))
        except label_print.PrintError as e:
            messagebox.showerror("Labels printen", str(e), parent=self.win)

    def start_print(self, labels, qso_ids):
        if self.is_printing:
            return
        self.is_printing = True
        self.update_check_controls()
        self.lbl_status.config(text=f"{len(labels)} label(s) naar de printer sturen...")
        threading.Thread(target=self.print_worker, args=(labels, qso_ids), daemon=True).start()

    def print_worker(self, labels, qso_ids):
        try:
            printer = label_print.print_labels(labels)
            self.app.post_ui(self.finish_print, f"{len(labels)} label(s) verstuurd naar {printer}", None, qso_ids)
        except Exception as e:
            self.app.post_ui(self.finish_print, "Printen mislukt", str(e), qso_ids)

    def finish_print(self, status, err_msg, qso_ids):
        self.is_printing = False
        if not self.win.winfo_exists():
            return
        self.update_check_controls()
        self.lbl_status.config(text=status)
        if err_msg:
            messagebox.showerror("Labels printen", err_msg, parent=self.win)
        elif messagebox.askyesno(
            "QSL-kaarten verzonden?",
            f"Zijn de labels goed geprint, en wil je {len(qso_ids)} QSO('s) markeren als verzonden?",
            parent=self.win
        ) and self.win.winfo_exists():
            self.set_sent(qso_ids, True)

    def show_external_change(self, status):
        """Ververs na een wijziging van buitenaf, met behoud van selectie en schuifpositie."""
        selected, position = self.tree.selection(), self.tree.yview()[0]
        self.refresh()
        self.tree.selection_set([row_id for row_id in selected if self.tree.exists(row_id)])
        self.tree.yview_moveto(position)
        if not self.is_syncing:
            self.lbl_status.config(text=status)

    def ask_api_key(self):
        key = simpledialog.askstring(
            "QRZ API-sleutel",
            f"Plak de API-sleutel van je QRZ-logbook voor {self.book['station']['callsign']}.\n("
            "QRZ.com > My Logbook > Settings > API Access Key)",
            show="*", parent=self.win
        )
        key = (key or "").strip()
        if not key:
            return ""
        if not re.fullmatch(r"[0-9A-Za-z-]+", key):
            messagebox.showwarning("Ongeldige sleutel", "De sleutel mag alleen letters, cijfers en streepjes bevatten.", parent=self.win)
            return ""
        for book in self.app.logbooks:
            if book is not self.book and load_api_key(get_key_path(book["id"])) == key:
                messagebox.showwarning(
                    "Verkeerde sleutel",
                    f"Deze sleutel hoort al bij het logbook van {book['station']['callsign']}.\n\n"
                    "Elk logbook op QRZ.com heeft een eigen sleutel.", parent=self.win
                )
                return ""
        try:
            save_api_key(self.key_path, key)
        except OSError as e:
            messagebox.showerror("Sleutel niet opgeslagen", str(e), parent=self.win)
            return ""
        self.lbl_status.config(text="API-sleutel versleuteld opgeslagen")
        self.app.qrz_uploader.wake()
        return key

    def toggle_sync(self):
        if self.is_syncing:
            self.cancel_event.set()
            self.btn_sync.config(state="disabled")
            self.lbl_status.config(text="Annuleren...")
            return
        key = load_api_key(self.key_path) or self.ask_api_key()
        if not key:
            return
        self.is_syncing = True
        self.cancel_event = threading.Event()
        self.btn_sync.config(text="Annuleren")
        self.lbl_status.config(text="Verbinden met QRZ.com...")
        threading.Thread(target=self.sync_worker, args=(key, self.cancel_event), daemon=True).start()

    def sync_worker(self, key, cancel_event):
        """Draait in de achtergrond; het scherm wordt alleen via app.post_ui bijgewerkt."""
        try:
            with QRZ_LOCK:
                found, total = QRZClient(key, cancel_event).fetch_all(
                    lambda done, all_: self.app.post_ui(self.show_progress, done, all_)
                )
                if cancel_event.is_set():
                    raise SyncCancelled
                # Alleen opruimen als zeker is dat het hele logbook binnen is
                complete = bool(found) and total is not None and len(found) >= total
                added, removed = self.db.store_qrz(found, remove_missing=complete)
            self.app.post_ui(self.finish_sync, len(found), total, added, removed)
        except SyncCancelled:
            self.app.post_ui(self.end_sync, "Geannuleerd, logbook niet gewijzigd")
        except Exception as e:
            self.app.post_ui(self.fail_sync, str(e))

    def show_progress(self, done, total):
        if self.win.winfo_exists() and not self.cancel_event.is_set():
            self.lbl_status.config(text=f"Ophalen: {done} van {'?' if total is None else total} QSO's...")

    def end_sync(self, status):
        self.is_syncing = False
        if self.win.winfo_exists():
            self.btn_sync.config(text="Ophalen van QRZ.com", state="normal")
            self.lbl_status.config(text=status)

    def fail_sync(self, err_msg):
        self.end_sync("Ophalen mislukt, logbook niet gewijzigd")
        if self.win.winfo_exists():
            messagebox.showerror("QRZ.com", err_msg, parent=self.win)

    def finish_sync(self, received, total, added, removed):
        self.end_sync(f"Klaar: {received} opgehaald, {added} nieuw, {removed} verwijderd")
        if not self.win.winfo_exists():
            return
        # QSO's die bij het ophalen verwijderd zijn, mogen niet aangevinkt blijven
        self.checked_ids = {q["id"] for q in self.db.get_qsos(self.checked_ids)}
        self.refresh()
        if total is not None and received < total:
            messagebox.showwarning(
                "Logbook niet compleet",
                f"QRZ.com meldt {total} QSO's, maar er zijn er {received} ontvangen.\n"
                "De ontvangen QSO's zijn opgeslagen en er is niets verwijderd.",
                parent=self.win
            )

    def on_close(self):
        self.cancel_event.set()
        self.win.destroy()


class LabelPreview:
    """Toont de etiketten vóór het printen; er wordt pas geprint na een klik op de printknop."""

    def __init__(self, parent, labels, printer, on_print):
        self.labels = labels
        self.on_print = on_print
        self.index = 0
        self.image = tk.PhotoImage(data=label_print.render_preview(labels[0]))

        self.win = tk.Toplevel(parent)
        self.win.title("Labels printen - voorbeeld")
        self.win.resizable(False, False)
        self.win.transient(parent)
        frame = ttk.Frame(self.win, padding=12)
        frame.pack()
        ttk.Label(frame, text=f"Printer: {printer}\nEtiket: Dymo 99012 / S0722400 (89 x 36 mm)").pack(anchor="w")
        self.lbl_image = tk.Label(frame, image=self.image, relief="solid", borderwidth=1)
        self.lbl_image.pack(pady=10)

        row = ttk.Frame(frame)
        row.pack(fill="x")
        self.btn_prev = ttk.Button(row, text="< Vorige", command=lambda: self.show(self.index - 1))
        self.btn_prev.pack(side="left")
        self.lbl_index = ttk.Label(row, width=18, anchor="center")
        self.lbl_index.pack(side="left")
        self.btn_next = ttk.Button(row, text="Volgende >", command=lambda: self.show(self.index + 1))
        self.btn_next.pack(side="left")
        ttk.Button(row, text=f"Print {len(labels)} label(s)", command=self.confirm_print).pack(side="right")
        ttk.Button(row, text="Annuleren", command=self.win.destroy).pack(side="right", padx=6)
        self.show(0)
        self.win.grab_set()

    def show(self, index):
        self.index = index
        self.image = tk.PhotoImage(data=label_print.render_preview(self.labels[index]))
        self.lbl_image.config(image=self.image)
        self.lbl_index.config(text=f"Label {index + 1} van {len(self.labels)}")
        self.btn_prev.config(state="normal" if index > 0 else "disabled")
        self.btn_next.config(state="normal" if index < len(self.labels) - 1 else "disabled")

    def confirm_print(self):
        count = len(self.labels)
        if count > CONFIRM_LABELS_ABOVE and not messagebox.askyesno(
            "Labels printen", f"Weet je zeker dat je {count} labels wilt printen?", parent=self.win
        ):
            return
        self.win.destroy()
        self.on_print(self.labels)
