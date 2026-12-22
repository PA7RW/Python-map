"""Lokaal logbook (SQLite) met download vanaf QRZ.com. Er wordt niets naar QRZ.com geschreven."""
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
from tkinter import messagebox, simpledialog, ttk

QRZ_API_URL = "https://logbook.qrz.com/api"
USER_AGENT = "PA7RWAssist/3.03"
PAGE_SIZE = 250
MAX_ROWS_SHOWN = 5000

COLUMNS = [
    ("qso_date", "Datum", 85), ("time_on", "UTC", 50), ("call", "Call", 90), ("band", "Band", 50),
    ("freq", "MHz", 75), ("mode", "Mode", 60), ("rst_sent", "RST TX", 55), ("rst_rcvd", "RST RX", 55),
    ("name", "Naam", 130), ("country", "Land", 120), ("gridsquare", "Locator", 70), ("confirmed", "Bevestigd", 70),
]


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


class SyncCancelled(Exception):
    pass


def parse_response(body):
    """Splits een QRZ-antwoord (NAAM=waarde&NAAM=waarde) zonder de ADIF-inhoud te breken."""
    fields = {}
    for part in re.split(r"&(?=(?:RESULT|REASON|LOGIDS|LOGID|COUNT|ADIF|DATA|EXTENDED)=)", body.strip()):
        name, _, value = part.partition("=")
        fields[name.strip().upper()] = html.unescape(value).strip()
    return fields


class QRZClient:
    def __init__(self, api_key, cancel_event, url=QRZ_API_URL):
        self.api_key = api_key
        self.cancel_event = cancel_event
        self.url = url

    def request(self, action, option=None):
        params = {"KEY": self.api_key, "ACTION": action}
        if option:
            params["OPTION"] = option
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


# --- Database ---
class LogbookDB:
    """Elk gebruik opent een eigen verbinding, zodat ook een achtergrondthread veilig kan schrijven."""

    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as con, con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS qso (id INTEGER PRIMARY KEY, qrz_logid INTEGER UNIQUE, "
                + ", ".join(f'"{name}" TEXT NOT NULL DEFAULT \'\'' for name, _, _ in COLUMNS)
                + ", adif_json TEXT NOT NULL)"
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def to_row(record):
        row = {name: record.get(name, "") for name, _, _ in COLUMNS}
        row["mode"] = record.get("submode") or record.get("mode", "")
        row["call"] = row["call"].upper()
        row["band"] = row["band"].lower()
        confirmed = record.get("app_qrzlog_status", "").upper() == "C" or any(
            record.get(field, "").upper() == "Y" for field in ("qsl_rcvd", "lotw_qsl_rcvd", "eqsl_qsl_rcvd")
        )
        row["confirmed"] = "Ja" if confirmed else ""
        return list(row.values())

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
            con.executemany(sql, (
                [logid, *self.to_row(rec), json.dumps(rec, ensure_ascii=False)] for logid, rec in found.items()
            ))
            missing = old - found.keys() if remove_missing else set()
            con.executemany("DELETE FROM qso WHERE qrz_logid=?", ((logid,) for logid in missing))
        return len(found.keys() - old), len(missing)

    def search(self, text):
        """Geeft (rijen nieuwste eerst, aantal gevonden, aantal totaal) terug."""
        where, args = "", []
        if text:
            fields = ("call", "name", "country", "band", "mode", "gridsquare", "qso_date")
            # instr in plaats van LIKE: dan hebben % en _ geen speciale betekenis
            where = " WHERE " + " OR ".join(f'instr(lower("{f}"), ?) > 0' for f in fields)
            args = [text.lower()] * len(fields)
        cols = ", ".join(f'"{name}"' for name, _, _ in COLUMNS)
        with closing(self.connect()) as con:
            total = con.execute("SELECT count(*) FROM qso").fetchone()[0]
            count = con.execute("SELECT count(*) FROM qso" + where, args).fetchone()[0]
            rows = con.execute(
                f"SELECT {cols} FROM qso{where} ORDER BY qso_date DESC, time_on DESC, id DESC LIMIT {MAX_ROWS_SHOWN}",
                args
            ).fetchall()
        return rows, count, total


# --- Venster ---
class LogbookWindow:
    def __init__(self, app):
        self.app = app
        self.db = LogbookDB(os.path.join(get_base_dir(), "logbook.db"))
        self.key_path = os.path.join(get_base_dir(), "qrz_key.dat")
        self.cancel_event = threading.Event()
        self.is_syncing = False
        self.search_job = None

        self.win = tk.Toplevel(app.root)
        self.win.title("Logbook - PA7RWAssist")
        self.win.geometry("1000x560")
        self.win.minsize(700, 300)
        self.win.protocol("WM_DELETE_WINDOW", self.on_close)
        self.create_widgets()
        self.refresh()

    def create_widgets(self):
        top = ttk.Frame(self.win, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Zoeken:").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", self.on_search)
        ttk.Entry(top, textvariable=self.search_var, width=24).pack(side="left", padx=6)
        self.btn_sync = ttk.Button(top, text="Ophalen van QRZ.com", command=self.toggle_sync)
        self.btn_sync.pack(side="right")
        ttk.Button(top, text="QRZ API-sleutel...", command=self.ask_api_key).pack(side="right", padx=6)

        # Onderbalk vóór de tabel plaatsen, zodat die zichtbaar blijft in een klein venster
        bottom = ttk.Frame(self.win, padding=(8, 4))
        bottom.pack(side="bottom", fill="x")
        self.lbl_count = ttk.Label(bottom)
        self.lbl_count.pack(side="left")
        self.lbl_status = ttk.Label(bottom)
        self.lbl_status.pack(side="right")

        table = ttk.Frame(self.win)
        table.pack(fill="both", expand=True, padx=8)
        self.tree = ttk.Treeview(table, columns=[c[0] for c in COLUMNS], show="headings")
        for name, title, width in COLUMNS:
            self.tree.heading(name, text=title, anchor="w")
            self.tree.column(name, width=width, minwidth=40)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)

    def on_search(self, *_):
        if self.search_job:
            self.win.after_cancel(self.search_job)
        self.search_job = self.win.after(250, self.refresh)

    def refresh(self):
        self.search_job = None
        rows, count, total = self.db.search(self.search_var.get().strip())
        self.tree.delete(*self.tree.get_children())
        for row in rows:
            date, time_on = row[0], row[1]
            if len(date) == 8:
                date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
            if len(time_on) >= 4:
                time_on = f"{time_on[:2]}:{time_on[2:4]}"
            self.tree.insert("", "end", values=(date, time_on, *row[2:]))
        text = f"{count} van {total} QSO's" if count != total else f"{total} QSO's"
        if count > len(rows):
            text += f" (nieuwste {len(rows)} getoond)"
        self.lbl_count.config(text=text)

    def ask_api_key(self):
        key = simpledialog.askstring(
            "QRZ API-sleutel",
            "Plak de API-sleutel van je QRZ-logbook.\n(QRZ.com > My Logbook > Settings > API Access Key)",
            show="*", parent=self.win
        )
        key = (key or "").strip()
        if not key:
            return ""
        if not re.fullmatch(r"[0-9A-Za-z-]+", key):
            messagebox.showwarning("Ongeldige sleutel", "De sleutel mag alleen letters, cijfers en streepjes bevatten.", parent=self.win)
            return ""
        try:
            save_api_key(self.key_path, key)
        except OSError as e:
            messagebox.showerror("Sleutel niet opgeslagen", str(e), parent=self.win)
            return ""
        self.lbl_status.config(text="API-sleutel versleuteld opgeslagen")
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
