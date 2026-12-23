"""Vraagt bij de eerste start alles wat nodig is. Tot 'Voltooien' wordt er niets geopend, overgenomen of bewaard."""
import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import serial
import serial.tools.list_ports

from radio_models_1_01 import RADIO_MODELS, default_memory

BAUDRATES = ("4800", "9600", "19200", "38400", "57600", "115200")
# De vaste gegevens die tot en met versie 3.09 bij iedereen werden ingevuld
OLD_DEFAULT_STATION = {
    "callsign": "PA7RW", "operator": "Rob", "qth": "Heerhugowaard", "grid": "", "cq_zone": "14", "itu_zone": "27"
}
STATION_FIELDS = (
    ("callsign", "Roepletters (verplicht):"), ("operator", "Je naam:"), ("qth", "Woonplaats:"),
    ("grid", "Locator (bijv. JO22):"), ("cq_zone", "CQ-zone:"), ("itu_zone", "ITU-zone:"),
)
LOG_CHOICES = (
    ("new", "Alleen nieuwe QSO's, vanaf nu"),
    ("all", "Ook alle eerdere QSO's uit die logs"),
    ("off", "Niets overnemen"),
)


def is_valid_callsign(text):
    return bool(re.fullmatch(r"(?=.*\d)(?=.*[A-Z])[A-Z0-9/]{3,15}", text))


def parse_civ_address(text):
    """'0x94' wordt '94'; leeg als het geen geldig CI-V-adres is."""
    text = text.strip().upper().removeprefix("0X")
    return text.zfill(2) if re.fullmatch(r"[0-9A-F]{1,2}", text) and 1 <= int(text, 16) <= 0xDF else ""


def needs_setup(station):
    """True als de gegevens van een oudere versie nooit door de gebruiker zijn aangepast."""
    return all(station.get(key, "") == value for key, value in OLD_DEFAULT_STATION.items())


def list_ports():
    try:
        ports = sorted(serial.tools.list_ports.comports(), key=lambda port: (len(port.device), port.device))
    except Exception:
        return []
    return [f"{port.device} - {port.description}" for port in ports]


def test_radio(port, baudrate, address):
    """Lees één keer de frequentie, zonder te zenden. Geeft (gelukt, tekst). Duurt hooguit ongeveer 2 seconden."""
    ser = serial.Serial()
    ser.port, ser.baudrate, ser.timeout, ser.write_timeout = port, int(baudrate), 0.05, 0.5
    ser.dtr = ser.rts = False  # vóór het openen, zodat de radio niet kan gaan zenden
    header = bytes([0xFE, 0xFE, 0xE0, int(address, 16), 0x03])
    try:
        ser.open()
        try:
            buffer = b""
            for _ in range(3):
                ser.write(bytes([0xFE, 0xFE, int(address, 16), 0xE0, 0x03, 0xFD]))
                deadline = time.monotonic() + 0.5
                while time.monotonic() < deadline:
                    buffer += ser.read(64)
                    start = buffer.find(header)
                    data = buffer[start + 5:start + 10]
                    if start != -1 and len(buffer) > start + 10 and buffer[start + 10] == 0xFD:
                        return True, f"De radio antwoordt: {int(data[::-1].hex()) / 1e6:.6f} MHz"
        finally:
            ser.close()
    except (OSError, ValueError) as e:
        return False, f"{port} kan niet worden geopend: {e}"
    return False, "Geen antwoord. Controleer de poort, de baudrate, het CI-V-adres en of de radio aanstaat."


def create_desktop_shortcut(exe_path):
    """Maak een snelkoppeling op het bureaublad; Windows geeft zelf de juiste map, ook bij OneDrive."""
    script = (
        "$ErrorActionPreference = 'Stop';"
        "$folder = [Environment]::GetFolderPath('Desktop');"
        "$link = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $folder 'PA7RWAssist.lnk'));"
        "$link.TargetPath = $env:SHORTCUT_TARGET;"
        "$link.WorkingDirectory = Split-Path $env:SHORTCUT_TARGET;"
        "$link.Save()"
    )
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True,
        errors="replace", timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "SHORTCUT_TARGET": exe_path}
    )
    if result.returncode != 0:
        raise OSError(result.stderr.strip() or "Onbekende fout")


class SetupWizard:
    """run() geeft de antwoorden als dict, of None als de gebruiker stopt."""

    def __init__(self, root, program_dir, can_make_shortcut):
        self.result = None
        self.page = 0
        self.test_results = queue.SimpleQueue()
        self.is_testing = False

        self.win = tk.Toplevel(root)
        self.win.title("PA7RWAssist instellen")
        self.win.resizable(False, False)
        self.win.protocol("WM_DELETE_WINDOW", self.cancel)

        self.lbl_title = ttk.Label(self.win, font=("Arial", 13, "bold"))
        self.lbl_title.pack(anchor="w", padx=18, pady=(16, 6))
        self.body = ttk.Frame(self.win)
        self.body.pack(fill="both", expand=True, padx=18)
        self.body.columnconfigure(0, weight=1)
        self.body.rowconfigure(0, weight=1)
        ttk.Separator(self.win).pack(fill="x", pady=(14, 0))
        buttons = ttk.Frame(self.win)
        buttons.pack(fill="x", padx=18, pady=12)
        self.lbl_step = ttk.Label(buttons, foreground="gray")
        self.lbl_step.pack(side="left")
        self.btn_next = ttk.Button(buttons, command=self.go_next)
        self.btn_next.pack(side="right")
        self.btn_back = ttk.Button(buttons, text="Vorige", command=self.go_back)
        self.btn_back.pack(side="right", padx=6)
        ttk.Button(buttons, text="Annuleren", command=self.cancel).pack(side="right")

        self.pages = [
            ("Welkom bij PA7RWAssist", self.build_station_page(program_dir), self.check_station),
            ("Je radio", self.build_radio_page(), self.check_radio),
            ("Wat mag het programma zelf doen?", self.build_automatic_page(), lambda: ""),
            ("Klaar om te beginnen", self.build_finish_page(can_make_shortcut), lambda: ""),
        ]
        # Alle pagina's liggen op elkaar, zodat het venster steeds even groot blijft
        for _, frame, _ in self.pages:
            frame.grid(row=0, column=0, sticky="nsew")
        self.show_page()
        self.win.update_idletasks()
        x = (self.win.winfo_screenwidth() - self.win.winfo_reqwidth()) // 2
        y = max(0, (self.win.winfo_screenheight() - self.win.winfo_reqheight()) // 3)
        self.win.geometry(f"+{x}+{y}")
        self.win.lift()
        self.win.focus_force()

    def run(self):
        self.win.wait_window()
        return self.result

    # --- Pagina's ---
    @staticmethod
    def add_text(frame, row, text, **options):
        label = ttk.Label(frame, text=text, wraplength=500, justify="left", **options)
        label.grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 10))
        return label

    @staticmethod
    def add_field(frame, row, text, widget):
        ttk.Label(frame, text=text).grid(row=row, column=0, sticky="w", pady=4)
        widget.grid(row=row, column=1, sticky="w", padx=(10, 0))

    def build_station_page(self, program_dir):
        frame = ttk.Frame(self.body)
        self.add_text(
            frame, 0, "In vier korte stappen stel je het programma in. Tot je op 'Voltooien' klikt, wordt er niets "
            "geopend, overgenomen of bewaard.\n\nVul eerst je stationsgegevens in. Die komen in je logbook en in de "
            "CW- en RTTY-macro's."
        )
        self.station_vars = {key: tk.StringVar() for key, _ in STATION_FIELDS}
        for row, (key, label) in enumerate(STATION_FIELDS, start=1):
            entry = ttk.Entry(frame, textvariable=self.station_vars[key], width=30)
            self.add_field(frame, row, label, entry)
            if row == 1:
                entry.focus_set()
        self.add_text(
            frame, 8, f"\nInstellingen en logbook komen in deze map:\n{program_dir}\n"
            "Wil je een andere map? Klik op Annuleren, verplaats het programma en start het opnieuw.", foreground="gray"
        )
        return frame

    def build_radio_page(self):
        frame = ttk.Frame(self.body)
        self.add_text(
            frame, 0, "Kies je radio en de COM-poort waarop hij is aangesloten. Heb je nog geen radio aangesloten? "
            "Laat de COM-poort dan leeg; je kunt hem later kiezen in File > Settings."
        )
        self.model_var, self.port_var = tk.StringVar(value=next(iter(RADIO_MODELS))), tk.StringVar()
        self.baud_var, self.civ_var, self.fsk_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        model_box = ttk.Combobox(frame, textvariable=self.model_var, values=list(RADIO_MODELS), width=16, state="readonly")
        model_box.bind("<<ComboboxSelected>>", self.on_model_selected)
        self.add_field(frame, 1, "Radio:", model_box)
        self.add_field(frame, 2, "COM-poort (CI-V):", self.make_port_box(frame, self.port_var))
        self.add_field(frame, 3, "Baudrate:", ttk.Combobox(
            frame, textvariable=self.baud_var, values=BAUDRATES, width=16, state="readonly"
        ))
        self.add_field(frame, 4, "CI-V-adres (hex):", ttk.Entry(frame, textvariable=self.civ_var, width=19))
        self.add_field(frame, 5, "RTTY FSK-poort (mag leeg):", self.make_port_box(frame, self.fsk_var))
        self.btn_test = ttk.Button(frame, text="Verbinding testen", command=self.start_test)
        self.btn_test.grid(row=6, column=0, sticky="w", pady=(12, 6))
        self.lbl_test = ttk.Label(frame, text="Leest alleen de frequentie; er wordt niet gezonden.", wraplength=330, foreground="gray")
        self.lbl_test.grid(row=6, column=1, sticky="w", padx=(10, 0), pady=(12, 6))
        self.on_model_selected()
        return frame

    @staticmethod
    def make_port_box(frame, variable):
        box = ttk.Combobox(frame, textvariable=variable, width=42)
        box.config(postcommand=lambda: box.config(values=list_ports()))
        return box

    def build_automatic_page(self):
        frame = ttk.Frame(self.body)
        self.connect_var, self.update_var = tk.BooleanVar(value=True), tk.BooleanVar(value=True)
        self.log_var = tk.StringVar(value="new")
        ttk.Checkbutton(
            frame, text="Bij het starten verbinden met de radio (als er een COM-poort is gekozen)", variable=self.connect_var
        ).grid(row=0, column=0, sticky="w", pady=3)
        ttk.Checkbutton(
            frame, text="Bij het starten op GitHub zoeken naar een nieuwe versie", variable=self.update_var
        ).grid(row=1, column=0, sticky="w", pady=3)
        ttk.Label(
            frame, text="QSO's uit WSJT-X, WSJT-Z, JS8Call en VarAC op deze computer:", font=("Arial", 9, "bold")
        ).grid(row=2, column=0, sticky="w", pady=(14, 4))
        for row, (value, label) in enumerate(LOG_CHOICES, start=3):
            ttk.Radiobutton(frame, text=label, value=value, variable=self.log_var).grid(row=row, column=0, sticky="w", pady=2)
        self.add_text(
            frame, 6, "\nHet programma leest die logs alleen en verandert er niets in.\n\n"
            "Naar QRZ.com gaat niets, tot je dat zelf aanzet in File > Logbook.\n\n"
            "Het programma vergelijkt de klok met de tijd op internet. Die afwijking staat in het hoofdscherm.",
            foreground="gray"
        )
        return frame

    def build_finish_page(self, can_make_shortcut):
        frame = ttk.Frame(self.body)
        self.lbl_summary = self.add_text(frame, 0, "")
        self.shortcut_var = tk.BooleanVar(value=can_make_shortcut)
        if can_make_shortcut:
            ttk.Checkbutton(frame, text="Snelkoppeling op het bureaublad maken", variable=self.shortcut_var).grid(
                row=1, column=0, sticky="w", pady=4
            )
        self.add_text(frame, 2, "\nJe kunt alles later wijzigen in File > Settings en File > Station Setup.", foreground="gray")
        return frame

    # --- Bediening ---
    def show_page(self):
        title, frame, _ = self.pages[self.page]
        is_last = self.page == len(self.pages) - 1
        if is_last:
            port = self.get_port(self.port_var)
            self.lbl_summary.config(text="\n".join((
                f"Station: {self.station_vars['callsign'].get().strip().upper()}",
                f"Radio: Icom {self.model_var.get()}" + (f" op {port}" if port else " (nog geen COM-poort)"),
                f"Verbinden bij het starten: {'ja' if self.connect_var.get() and port else 'nee'}",
                f"Zoeken naar updates: {'ja' if self.update_var.get() else 'nee'}",
                f"QSO's uit andere programma's: {dict(LOG_CHOICES)[self.log_var.get()]}",
            )))
        frame.tkraise()
        self.lbl_title.config(text=title)
        self.lbl_step.config(text=f"Stap {self.page + 1} van {len(self.pages)}")
        self.btn_back.config(state="disabled" if self.page == 0 else "normal")
        self.btn_next.config(text="Voltooien" if is_last else "Volgende")

    def go_back(self):
        self.page -= 1
        self.show_page()

    def go_next(self):
        error = self.pages[self.page][2]()
        if error:
            messagebox.showwarning("Nog niet compleet", error, parent=self.win)
        elif self.page < len(self.pages) - 1:
            self.page += 1
            self.show_page()
        elif not self.is_testing:
            self.finish()

    def cancel(self):
        if messagebox.askyesno(
            "Stoppen", "Het instellen stoppen en het programma sluiten?\n\nEr wordt niets bewaard.", parent=self.win
        ):
            self.win.destroy()

    @staticmethod
    def get_port(variable):
        return (variable.get().split() or [""])[0].upper()

    def on_model_selected(self, _=None):
        memory = default_memory(self.model_var.get())
        self.baud_var.set(memory["baudrate"])
        self.civ_var.set(memory["civ_address"])

    def check_station(self):
        if is_valid_callsign(self.station_vars["callsign"].get().strip().upper()):
            return ""
        return "Vul je roepletters in, bijvoorbeeld PA1ABC."

    def check_radio(self):
        address = RADIO_MODELS[self.model_var.get()].civ_address
        return "" if parse_civ_address(self.civ_var.get()) else f"Vul een geldig CI-V-adres in (standaard {address})."

    def start_test(self):
        port, error = self.get_port(self.port_var), self.check_radio()
        if self.is_testing:
            return
        if error or not port:
            self.show_test(False, error or "Kies eerst een COM-poort.")
            return
        self.is_testing = True
        self.btn_test.config(state="disabled")
        self.lbl_test.config(text="Bezig met testen...", foreground="gray")
        args = (port, self.baud_var.get(), parse_civ_address(self.civ_var.get()))
        threading.Thread(target=lambda: self.test_results.put(test_radio(*args)), daemon=True).start()
        self.win.after(100, self.wait_for_test)

    def wait_for_test(self):
        try:
            result = self.test_results.get_nowait()
        except queue.Empty:
            self.win.after(100, self.wait_for_test)
            return
        self.is_testing = False
        self.btn_test.config(state="normal")
        self.show_test(*result)

    def show_test(self, is_ok, text):
        self.lbl_test.config(text=text, foreground="green" if is_ok else "red")

    def finish(self):
        station = {key: " ".join(var.get().split()) for key, var in self.station_vars.items()}
        station["callsign"] = station["callsign"].upper()
        station["grid"] = station["grid"].upper()
        self.result = {
            "station": station,
            "radio_model": self.model_var.get(),
            "memory": {
                "com_port": self.get_port(self.port_var), "baudrate": self.baud_var.get(),
                "civ_address": parse_civ_address(self.civ_var.get()), "fsk_port": self.get_port(self.fsk_var),
            },
            "auto_connect": self.connect_var.get(),
            "update_check": self.update_var.get(),
            "log_import": self.log_var.get(),
            "shortcut": self.shortcut_var.get(),
        }
        self.win.destroy()
