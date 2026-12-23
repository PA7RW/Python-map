"""Invoerpaneel om een QSO te loggen; gebruikt in het hoofdscherm (spraak), de CW-, RTTY- en PSK31-vensters."""
import re
import sqlite3
import tkinter as tk
from datetime import datetime, timedelta, timezone
from tkinter import messagebox, ttk

REFRESH_MS = 500

# ADIF-bandnamen met hun grenzen in Hz
BANDS = [
    ("160m", 1_800_000, 2_000_000), ("80m", 3_500_000, 4_000_000), ("60m", 5_060_000, 5_450_000),
    ("40m", 7_000_000, 7_300_000), ("30m", 10_100_000, 10_150_000), ("20m", 14_000_000, 14_350_000),
    ("17m", 18_068_000, 18_168_000), ("15m", 21_000_000, 21_450_000), ("12m", 24_890_000, 24_990_000),
    ("10m", 28_000_000, 29_700_000), ("6m", 50_000_000, 54_000_000), ("4m", 70_000_000, 71_000_000),
    ("2m", 144_000_000, 148_000_000), ("70cm", 420_000_000, 450_000_000), ("23cm", 1_240_000_000, 1_300_000_000),
]

# Per paneel: modus op de radio -> mode in het logbook
VOICE_MODES = {"LSB": "SSB", "USB": "SSB", "AM": "AM", "FM": "FM", "DV": "DIGITALVOICE"}
CW_MODES = {"CW": "CW", "CW-R": "CW"}
# RTTY kan ook met audiotonen (AFSK) in een zijbandmodus
RTTY_MODES = dict.fromkeys(["RTTY", "RTTY-R", "LSB", "USB", "LSB-D", "USB-D"], "RTTY")
# PSK31 gaat via het geluid; zonder datamodus (-D) komt dat bij Icom niet bij de zender
PSK_MODES = dict.fromkeys(["USB-D", "LSB-D"], "PSK31")
# In ADIF is dit een ondersoort: MODE=PSK, SUBMODE=PSK31
PARENT_MODES = {"PSK31": "PSK"}


def find_band(freq_hz):
    return next((name for name, low, high in BANDS if low <= freq_hz <= high), None)


def is_callsign(call):
    return bool(re.fullmatch(r"[A-Z0-9/]{3,}", call) and re.search(r"[A-Z]", call) and re.search(r"\d", call))


def is_same_call_edited(old, new):
    """True als new door bijtypen of weghalen uit old ontstond, False als het een ander station is."""
    shortest = min(len(old), len(new))
    prefix = 0
    while prefix < shortest and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < shortest - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    return prefix + suffix == shortest


def parse_start(text, now):
    """Zet UUMM of UU:MM om naar de laatste keer dat het zo laat was, of None bij een ongeldige tijd."""
    match = re.fullmatch(r"(\d{2}):?(\d{2})", text.strip())
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        return None
    start = now.replace(hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0)
    return start - timedelta(days=1) if start > now else start


class QSOEntryPanel:
    """modes is een van de tabellen hierboven. Met call_var deelt het paneel het callveld van een ander venster."""

    def __init__(self, parent, app, modes, default_rst, call_var=None):
        self.app = app
        self.modes = modes
        self.default_rst = default_rst
        self.call_var = call_var or tk.StringVar()
        self.last_call = ""
        self.auto_start = ""
        self.last_logged = ""

        self.rst_sent_var = tk.StringVar(value=default_rst)
        self.rst_rcvd_var = tk.StringVar(value=default_rst)
        self.start_var = tk.StringVar()
        self.name_var = tk.StringVar()
        self.qth_var = tk.StringVar()
        self.comment_var = tk.StringVar()

        self.frame = ttk.LabelFrame(parent, padding=4)
        row1 = ttk.Frame(self.frame)
        row1.pack(fill="x", pady=1)
        self.call_entry = None
        if call_var is None:
            self.call_entry = self.add_field(row1, "Call:", self.call_var, 11, font=("Consolas", 10, "bold"))
        self.add_field(row1, "RST TX:", self.rst_sent_var, 5)
        self.add_field(row1, "RST RX:", self.rst_rcvd_var, 5)
        self.add_field(row1, "Start UTC:", self.start_var, 6)
        self.btn_log = tk.Button(
            row1, text="Log QSO", font=("Arial", 9, "bold"), width=9, command=self.log, state="disabled"
        )
        self.btn_log.pack(side="right", padx=2)
        if call_var is None:
            ttk.Button(row1, text="Wis", width=5, command=lambda: self.call_var.set("")).pack(side="right", padx=2)

        row2 = ttk.Frame(self.frame)
        row2.pack(fill="x", pady=1)
        self.add_field(row2, "Naam:", self.name_var, 12)
        self.add_field(row2, "QTH:", self.qth_var, 14)
        self.add_field(row2, "Opmerking:", self.comment_var, 10, expand=True)

        self.call_trace = self.call_var.trace_add("write", self.on_call_change)
        self.refresh_job = None
        self.frame.bind("<Destroy>", self.on_destroy)
        self.refresh()

    def add_field(self, row, label, variable, width, expand=False, **options):
        ttk.Label(row, text=label).pack(side="left", padx=(2, 2))
        entry = ttk.Entry(row, textvariable=variable, width=width, **options)
        entry.pack(side="left", padx=(0, 6), fill="x" if expand else "none", expand=expand)
        entry.bind("<Return>", lambda _: self.log())
        return entry

    def on_destroy(self, event):
        if event.widget is self.frame:
            self.frame.after_cancel(self.refresh_job)
            self.call_var.trace_remove("write", self.call_trace)

    def refresh(self):
        """Toon doorlopend waarmee gelogd zou worden."""
        self.refresh_job = self.frame.after(REFRESH_MS, self.refresh)
        freq_hz, radio_mode = self.app.get_radio_state()
        if radio_mode:
            text = f" QSO loggen: {freq_hz / 1_000_000:.4f} MHz {self.modes.get(radio_mode, f'(radio staat op {radio_mode})')} "
        else:
            text = " QSO loggen: radio niet verbonden "
        if self.last_logged:
            text += f"| Laatst gelogd: {self.last_logged} "
        self.frame.config(text=text)

    # --- Invoer ---
    def get_call(self):
        return self.call_var.get().strip().upper()

    def on_call_change(self, *_):
        call = self.get_call()
        if call != self.last_call:
            if self.last_call and (not call or not is_same_call_edited(self.last_call, call)):
                # Gegevens van het vorige station mogen niet bij het volgende terechtkomen
                self.clear_details()
            if call and not self.start_var.get():
                self.auto_start = datetime.now(timezone.utc).strftime("%H:%M")
                self.start_var.set(self.auto_start)
            self.last_call = call
        if is_callsign(call):
            self.btn_log.config(state="normal", bg="#28a745", fg="white")
        else:
            self.btn_log.config(state="disabled", bg="SystemButtonFace")

    def clear_details(self):
        self.rst_sent_var.set(self.default_rst)
        self.rst_rcvd_var.set(self.default_rst)
        for variable in (self.start_var, self.name_var, self.qth_var, self.comment_var):
            variable.set("")

    # --- Loggen ---
    def warn(self, text):
        messagebox.showwarning("QSO loggen", text, parent=self.frame.winfo_toplevel())

    def log(self):
        call = self.get_call()
        if not is_callsign(call):
            return
        record = self.build_record(call)
        if record is None:
            return
        try:
            added = self.app.log_qso(record)
        except (OSError, sqlite3.Error) as e:
            messagebox.showerror(
                "QSO loggen", f"{call} is NIET opgeslagen:\n{e}\n\nDe gegevens blijven staan; probeer het opnieuw.",
                parent=self.frame.winfo_toplevel()
            )
            return
        if not added:
            self.warn(
                f"{call} staat al in het logbook op {record['band']} {record.get('submode', record['mode'])}, minder dan 10 minuten van deze tijd.\n\n"
                "Wil je die QSO verbeteren, verwijder hem dan eerst in het logbook en log hem daarna opnieuw."
            )
            return
        self.last_logged = f"{call} {record['time_on'][:2]}:{record['time_on'][2:]}"
        self.call_var.set("")
        if self.call_entry:
            self.call_entry.focus_set()

    def build_record(self, call):
        """Geeft de ADIF-velden, of None nadat de gebruiker een melding heeft gekregen."""
        freq_hz, radio_mode = self.app.get_radio_state()
        if not radio_mode:
            self.warn("De frequentie en mode komen van de radio. Maak eerst verbinding en probeer het opnieuw.")
            return None
        mode = self.modes.get(radio_mode)
        if not mode:
            self.warn(
                f"De radio staat op {radio_mode}. Hier log je alleen: {', '.join(dict.fromkeys(self.modes.values()))}.\n\n"
                "CW, RTTY en PSK31 log je in hun eigen venster; WSJT-X en WSJT-Z loggen zelf."
            )
            return None
        band = find_band(freq_hz)
        if not band:
            self.warn(f"{freq_hz / 1_000_000:.4f} MHz ligt buiten de amateurbanden.")
            return None
        now = datetime.now(timezone.utc)
        start = parse_start(self.start_var.get(), now)
        if not start:
            self.warn("Vul de starttijd in als uren en minuten in UTC, bijvoorbeeld 14:32.")
            return None

        station = self.app.config_data["station"]
        record = {
            "call": call, "qso_date": start.strftime("%Y%m%d"), "time_on": start.strftime("%H%M"),
            "band": band, "freq": f"{freq_hz / 1_000_000:.6f}", "mode": mode,
            "rst_sent": self.rst_sent_var.get(), "rst_rcvd": self.rst_rcvd_var.get(),
            "name": self.name_var.get(), "qth": self.qth_var.get(), "comment": self.comment_var.get(),
            "station_callsign": station.get("callsign", ""), "my_gridsquare": station.get("grid", ""),
        }
        if mode in PARENT_MODES:
            record.update(mode=PARENT_MODES[mode], submode=mode)
        # Bij een zelf ingevulde starttijd is de eindtijd niet bekend
        if self.start_var.get() == self.auto_start:
            record.update(qso_date_off=now.strftime("%Y%m%d"), time_off=now.strftime("%H%M"))
        return {name: value.strip() for name, value in record.items() if value.strip()}
