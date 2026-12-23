import tkinter as tk
from tkinter import filedialog, ttk, messagebox
import numpy as np
import sounddevice as sd
import serial
import serial.tools.list_ports
import time
import threading
import queue
from collections import deque
import ctypes
import glob
import json
import os
import subprocess
import sys
import webbrowser
from cw_decoder_1_09 import CWTerminalWindow
from rtty_terminal_1_03 import RTTYTerminalWindow
from psk31_terminal_1_00 import PSK31TerminalWindow
from alc_meter_1_00 import DEFAULT_LIMIT, AlcMeter, AlcState, raw_to_pct
from waterfall_1_03 import WaterfallPanel
from logbook_1_04 import LogbookWindow, open_logbook_db
from wsjt_log_1_03 import WsjtLogWatcher, find_log_files
from time_sync_1_00 import BAD_OFFSET_S, WARN_OFFSET_S, ClockMonitor, JTSync, TimeSyncError, find_process
from qrz_upload_1_02 import QrzUploader
from qso_entry_1_02 import QSOEntryPanel, VOICE_MODES
import dashboard_1_00 as dashboard
import logbooks_1_00 as logbooks
import updater_1_00 as updater
import varac_1_01 as varac
from flrig_server_1_02 import FlrigServer, RigError
from radio_models_1_01 import (
    MEMORY_KEYS, RADIO_MODELS, clamp_freq, default_memory, init_memory, is_supported, pick_audio
)
from setup_wizard_1_00 import SetupWizard, create_desktop_shortcut, is_valid_callsign, needs_setup

APP_VERSION = "3.13"
CONTROLLER_ADDRESS = 0xE0


ICON_NAME = "pa7rwassist.ico"


def set_window_icon(root):
    """Gebruik het eigen plaatje voor alle vensters; zonder plaatje werkt het programma gewoon door."""
    folder = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    try:
        root.iconbitmap(default=os.path.join(folder, ICON_NAME))
        if not updater.is_exe():
            # Anders toont de taakbalk het plaatje van Python
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PA7RWAssist")
    except (tk.TclError, OSError):
        pass


def get_base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


DEFAULT_CONFIG = {
    "settings": {
        "auto_connect": True,
        "auto_scope": True,
        "default_wf_source": "Radio RF Scope (CI-V)",
        "audio_out_device": "",
        "monitor_volume": 70,
        "monitor_mute_tx": True,
        "monitor_auto_start": False,
        "qrz_auto_upload": True,
        "jtsync_mode": "auto",
        "log_import": True,
        "wsjt_log_since": "",
        "varac_log_since": "",
        "update_check": True,
        "update_skipped": "",
        "dashboard_enabled": False,
        "dashboard_host": dashboard.DEFAULT_HOST,
        "dashboard_port": "",
    },
    "station": {
        "callsign": "",
        "operator": "",
        "qth": "",
        "grid": "",
        "cq_zone": "",
        "itu_zone": "",
        "rig": "",
    },
}

# Alle vier gebruiken FLRig als radio; beide WSJT-programma's heten wsjtx.exe en delen hun instellingen
DIGITAL_PROGRAMS = {
    "WSJT-X": r"C:\WSJT\wsjtx\bin\wsjtx.exe",
    "WSJT-Z": r"C:\WSJT\wsjtz\bin\wsjtx.exe",
    "JS8Call": r"C:\Program Files\JS8Call Plus\JS8Call-Plus.exe",
    "VarAC": os.path.join(varac.VARAC_DIR, "VarAC.exe"),
}
# VarAC heeft geen precieze klok nodig
CLOCK_PROGRAMS = ("WSJT-X", "WSJT-Z", "JS8Call")
# Slechts één hiervan mag tegelijk draaien, omdat ze dezelfde radio en geluidskaart gebruiken
DIGITAL_EXE_NAMES = ["wsjtx.exe", "JS8Call-Plus.exe", "JS8Call-improved.exe", "JS8Call.exe"]

JTSYNC_MODES = {"auto": "Automatisch", "ask": "Eerst vragen", "off": "Uit"}


def find_digital_logs():
    """Logbestanden van WSJT-X, WSJT-Z, JS8Call en VarAC."""
    base = os.environ.get("LOCALAPPDATA", "")
    js8_logs = glob.glob(os.path.join(glob.escape(base), "JS8Call*", "js8call_log.adi")) if base else []
    return find_log_files() + js8_logs + glob.glob(os.path.join(varac.VARAC_DIR, varac.LOG_NAME))


MODES = {
    "LSB":   b'\x00\x01',
    "USB":   b'\x01\x01',
    "AM":    b'\x02\x01',
    "CW":    b'\x03\x01',
    "RTTY":  b'\x04\x01',
    "FM":    b'\x05\x01',
    "LSB-D": b'\x00\x01',
    "USB-D": b'\x01\x01',
    "FM-D":  b'\x05\x01',
    "CW-R":   b'\x07\x01',
    "RTTY-R": b'\x08\x01',
}

REVERSE_MODES = {
    0x00: "LSB",
    0x01: "USB",
    0x02: "AM",
    0x03: "CW",
    0x04: "RTTY",
    0x05: "FM",
    0x06: "WFM",
    0x07: "CW-R",
    0x08: "RTTY-R",
    0x17: "DV",
    0x22: "DD",
}


class RadioControlApp:
    def __init__(self, root):
        self.root = root
        set_window_icon(root)
        self.config_path = os.path.join(get_base_dir(), "pa7rw_config.json")
        self.config_data = self.load_config()
        self.is_cancelled = False
        if not self.config_data["settings"].get("setup_done") and not self.run_setup():
            self.is_cancelled = True
            self.root.destroy()
            return
        init_memory(self.config_data["settings"])
        logbooks.init_logbooks(self.config_data)
        self.load_radio_settings()
        self.load_program_paths()
        self.update_busy = False
        self.last_worked_call = ""

        self.ser = None
        self.ser_lock = threading.Lock()
        self.cmd_lock = threading.Lock()
        self.civ_resp_queue = queue.Queue(maxsize=64)

        # Achtergrondthreads mogen Tkinter niet aanraken: zij zetten hun werk in deze wachtrijen,
        # en de hoofdthread voert het uit in process_ui_queue().
        self.ui_queue = queue.SimpleQueue()
        self.scope_frames = deque(maxlen=512)
        # Per verbinding een eigen stop-event, zodat threads van een oude verbinding altijd eindigen
        self.conn_stop = threading.Event()
        self.tx_started = threading.Event()
        # Volgorde bij gebruik van beide locks: altijd eerst swr_lock, dan pas cmd_lock
        self.swr_lock = threading.RLock()

        self.flrig_server = FlrigServer(self)
        self.digital_process = None
        self.digital_name = ""
        self.jtsync = JTSync()
        self.jtsync_busy = False
        self.jtsync_declined = False  # tot de volgende start van dit programma niet opnieuw vragen
        self.bad_clock_count = 0

        self.is_connected = False
        self.manual_tx_active = False
        self.tx_led_state = None
        self.is_tx_active = False
        self.monitor_running = False
        self.monitor_thread = None
        self.monitor_stop_event = None
        self.monitor_volume = int(self.config_data["settings"].get("monitor_volume", 70))
        self.monitor_mute_tx = bool(self.config_data["settings"].get("monitor_mute_tx", True))
        self.swr_tripped = False
        self.tripped_swr_val = 0.0
        self.current_swr_val = 1.00
        self.alc = AlcState()
        self.has_measured_swr = False
        self.saved_rf_power_bcd = b'\x01\x28'
        self.user_dragging_slider = False
        self.current_freq_hz = self.get_start_freq()
        self.radio_answered = False
        self.current_mode = ""  # leeg zolang de radio nog niet is uitgelezen
        self.vfo_step = 100
        self.vfo_angle = 0.0

        self.create_menu()
        self.create_widgets()
        self.apply_config_to_ui()
        self.update_window_title()
        # Bovenaan het scherm, zodat ook de onderkant van de waterval zichtbaar is
        self.root.geometry("+40+0")
        self.fit_window()
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self.on_app_close)
        self.root.after(20, self.process_ui_queue)
        # Bij de eerste start vastleggen, zodat oudere VarAC-QSO's niet alsnog in het logbook en op QRZ.com komen
        if not self.config_data["settings"].get("varac_log_since"):
            self.config_data["settings"]["varac_log_since"] = varac.utc_stamp()
            try:
                self.save_config()
            except OSError:
                pass
        self.wsjt_log_watcher = WsjtLogWatcher(
            self.get_import_router,
            on_added=lambda calls: self.post_ui(self.show_wsjt_qsos, calls),
            on_error=lambda text: self.post_ui(self.show_wsjt_log_error, text),
            find_files=self.find_import_logs,
            accept=self.accept_log_record
        )
        self.wsjt_log_watcher.start()
        self.qrz_uploader = QrzUploader(
            get_books=lambda: self.logbooks,
            on_change=lambda text: self.post_ui(self.refresh_logbook, text),
            on_error=lambda text: self.post_ui(self.show_qrz_upload_error, text)
        )
        self.qrz_uploader.start()
        self.clock_monitor = ClockMonitor(lambda offset: self.post_ui(self.show_clock_offset, offset))
        self.clock_monitor.start()
        # Verbind automatisch met de radio bij opstarten na 200 ms indien ingeschakeld
        if self.config_data["settings"].get("auto_connect", True) and self.com_port:
            self.root.after(200, self.auto_connect)
        if self.config_data["settings"].get("monitor_auto_start", False):
            self.root.after(400, self.start_audio_monitor)
        self.send_dashboard_status()
        updater.remove_old_version()
        if updater.is_exe() and self.config_data["settings"].get("update_check", True):
            self.root.after(5000, self.check_for_update)

    def fit_window(self):
        self.root.update_idletasks()
        self.root.geometry(f"{max(545, self.root.winfo_reqwidth())}x{self.root.winfo_reqheight()}")

    # --- Gekozen radio ---
    def load_radio_settings(self):
        s = self.config_data["settings"]
        self.radio_model = s["radio_model"]
        self.com_port = str(s["com_port"])
        self.baudrate = str(s["baudrate"])
        self.radio_address = self.parse_civ_hex(s["civ_address"], int(RADIO_MODELS[self.radio_model].civ_address, 16))
        self.max_swr = float(s["max_swr"])
        self.has_tuner = bool(s["has_tuner"])

    def get_radio_setting(self, key):
        return self.config_data["settings"].get(key, "")

    def is_freq_supported(self, freq_hz):
        return is_supported(self.radio_model, freq_hz)

    def clamp_freq(self, freq_hz):
        return clamp_freq(self.radio_model, freq_hz)

    def get_start_freq(self):
        bands = dict(RADIO_MODELS[self.radio_model].bands)
        return bands.get("40m") or next(iter(bands.values()))

    def is_sending(self):
        windows = [getattr(self, name, None) for name in ("rtty_win", "psk_win")]
        return self.is_tx_active or self.manual_tx_active or any(w is not None and w.is_transmitting for w in windows)

    def get_switch_blocker(self):
        """Geeft de reden waarom de verbinding nu niet mag wijzigen, of een lege tekst."""
        if self.is_sending():
            return f"De {self.radio_model} is aan het zenden. Stop eerst met zenden."
        if self.swr_tripped and self.is_connected:
            return (
                f"De SWR-beveiliging van de {self.radio_model} is actief. Klik eerst op 'Reset SWR Beveiliging', "
                "anders blijft het zendvermogen van deze radio op 0% staan."
            )
        if self.is_digital_running():
            return "WSJT-X, WSJT-Z, JS8Call of VarAC gebruikt de radio nog. Sluit dat programma eerst."
        return ""

    def get_decoder_windows(self):
        windows = [getattr(self, name, None) for name in ("cw_win", "rtty_win", "psk_win")]
        return [window for window in windows if window is not None and window.win.winfo_exists()]

    def apply_radio_change(self, old_model, is_new_connection, reconnect):
        """Zet scherm en geluid om naar de nieuwe instellingen. Een oude verbinding is dan al verbroken."""
        restart = []
        if self.monitor_running:
            self.stop_audio_monitor()
            restart.append(self.start_audio_monitor)
        for window in self.get_decoder_windows():
            if window.is_decoding:
                window.toggle_decoder()
                restart.append(window.toggle_decoder)
        if self.wf_panel.is_running and self.wf_panel.source_var.get() != "Radio RF Scope (CI-V)":
            self.wf_panel.stop_waterfall()
            restart.append(self.restart_audio_waterfall)
        self.apply_config_to_ui()

        if self.radio_model != old_model:
            self.swr_tripped = False
            self.tripped_swr_val = 0.0
            self.has_measured_swr = False
            self.current_swr_val = 1.0
            self.saved_rf_power_bcd = b'\x01\x28'
            self.btn_reset_swr.config(state="disabled")
            self.current_freq_hz = self.get_start_freq()
            self.freq_entry.delete(0, tk.END)
            self.freq_entry.insert(0, str(self.current_freq_hz))
            self.build_band_buttons()
            self.fit_window()
        if is_new_connection:
            self.wf_panel.on_radio_changed()
        self.finish_radio_change(restart, reconnect, time.monotonic() + 2.0)

    def finish_radio_change(self, restart, reconnect, deadline):
        """Wacht zonder het scherm te blokkeren tot het geluid is gestopt, en start daarna alles weer."""
        is_audio_open = any(thread.name == "audio-in" for thread in threading.enumerate())
        if is_audio_open and time.monotonic() < deadline:
            self.root.after(50, self.finish_radio_change, restart, reconnect, deadline)
            return
        if not is_audio_open:
            # Opnieuw naar geluidskaarten zoeken, zodat een later aangesloten radio ook meedoet
            try:
                sd._terminate()
                sd._initialize()
            except Exception:
                pass
        if reconnect:
            self.auto_connect()
        self.wf_panel.refresh_audio_devices()
        for window in self.get_decoder_windows():
            window.on_radio_changed()
        for start in restart:
            start()

    def restart_audio_waterfall(self):
        if self.wf_panel.source_var.get() != "Radio RF Scope (CI-V)":
            self.wf_panel.start_waterfall()

    def check_radio_answer(self, stop_event):
        """Waarschuw één keer als de poort wel opengaat, maar de radio niet antwoordt."""
        if stop_event is not self.conn_stop or stop_event.is_set() or self.radio_answered:
            return
        messagebox.showwarning(
            "Radio antwoordt niet",
            f"{self.com_port} is open, maar de {self.radio_model} antwoordt niet.\n\n"
            "Controleer in File > Settings en in het menu van de radio:\n"
            f"- of {self.com_port} de CI-V-poort van deze radio is\n"
            f"- of het CI-V-adres klopt (nu {self.radio_address:02X}, "
            f"standaard {RADIO_MODELS[self.radio_model].civ_address})\n"
            f"- of de baudrate gelijk is (nu {self.baudrate})\n"
            "- of de radio aan staat"
        )

    # --- Doorgeefluik van achtergrondthreads naar de hoofdthread ---
    def post_ui(self, func, *args):
        self.ui_queue.put((func, args))

    def process_ui_queue(self):
        # Eerst opnieuw inplannen: een open meldingsvenster mag de verwerking niet stilzetten
        self.root.after(20, self.process_ui_queue)
        for _ in range(len(self.scope_frames)):
            try:
                frame = self.scope_frames.popleft()
            except IndexError:
                break
            self.wf_panel.handle_civ_scope_frame(frame)
        for _ in range(self.ui_queue.qsize()):
            try:
                func, args = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            func(*args)

    def parse_civ_hex(self, hex_str, fallback):
        try:
            val = int(str(hex_str).strip().replace("0x", "").replace("0X", ""), 16)
            if 0x01 <= val <= 0xDF:
                return val
        except ValueError:
            pass
        return fallback

    def load_config(self):
        cfg = {
            "settings": dict(DEFAULT_CONFIG["settings"]),
            "station": dict(DEFAULT_CONFIG["station"]),
        }
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    if isinstance(loaded.get("settings"), dict):
                        cfg["settings"].update(loaded["settings"])
                    if isinstance(loaded.get("station"), dict):
                        cfg["station"].update(loaded["station"])
            except Exception:
                pass
        # Wie een oudere versie al heeft ingesteld, hoeft de wizard niet te doorlopen
        if cfg["station"].get("callsign") and not needs_setup(cfg["station"]):
            cfg["settings"]["setup_done"] = True
        return cfg

    def run_setup(self):
        """Doorloop de wizard. Geeft False als de gebruiker stopt; er is dan niets geopend of bewaard."""
        self.root.withdraw()
        answers = SetupWizard(self.root, get_base_dir(), updater.is_exe()).run()
        if answers is None:
            return False
        model, now = answers["radio_model"], varac.utc_stamp()
        memory = {**default_memory(model), **answers["memory"]}
        takes_all = answers["log_import"] == "all"
        settings = {
            **DEFAULT_CONFIG["settings"], **memory,
            "setup_done": True,
            "radio_model": model,
            "radios": {model: dict(memory)},
            "auto_connect": answers["auto_connect"],
            "update_check": answers["update_check"],
            "jtsync_mode": "ask",
            "qrz_auto_upload": False,
            "log_import": answers["log_import"] != "off",
            "wsjt_log_since": "" if takes_all else now,
            "varac_log_since": "0" if takes_all else now,
        }
        self.config_data = {"settings": settings, "station": {**answers["station"], "rig": f"Icom {model}"}}
        try:
            self.save_config()
        except OSError as e:
            messagebox.showerror(
                "Instellingen niet opgeslagen",
                f"In deze map kan het programma niets bewaren:\n{get_base_dir()}\n\n{e}\n\n"
                "Zet het programma in een eigen map en start het opnieuw."
            )
            return False
        if not takes_all:
            self.offer_empty_logbook()
        if answers["shortcut"]:
            self.make_shortcut()
        self.root.deiconify()
        return True

    @staticmethod
    def offer_empty_logbook():
        """Versies tot en met 3.09 namen ongevraagd alle WSJT- en JS8Call-QSO's over; bied aan die weg te zetten."""
        path = os.path.join(get_base_dir(), "logbook.db")
        if not os.path.exists(path):
            return
        try:
            count = open_logbook_db().search("")[1]
            if count and messagebox.askyesno(
                "Logbook",
                f"In het logbook staan al {count} QSO's. Een oudere versie nam die mogelijk zelf over uit WSJT of JS8Call.\n\n"
                "Beginnen met een leeg logbook? Het huidige logbook blijft bewaard als reservekopie."
            ):
                os.rename(path, os.path.join(get_base_dir(), f"logbook_oud_{varac.utc_stamp()}.db"))
        except Exception as e:
            messagebox.showwarning("Logbook", f"Het bestaande logbook is niet aangepast:\n{e}")

    @staticmethod
    def make_shortcut():
        try:
            create_desktop_shortcut(sys.executable)
        except (OSError, subprocess.SubprocessError) as e:
            messagebox.showwarning("Snelkoppeling", f"De snelkoppeling kan niet worden gemaakt:\n{e}")
            return False
        return True

    def add_shortcut_from_menu(self):
        if self.make_shortcut():
            messagebox.showinfo("Snelkoppeling", "De snelkoppeling staat op het bureaublad.")

    def save_config(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.config_data, f, indent=2)

    def update_window_title(self):
        call = self.config_data["station"].get("callsign", "").strip()
        conn_txt = f"{self.com_port}: Verbonden" if getattr(self, "is_connected", False) else f"{self.com_port}: Niet verbonden"
        self.root.title(f"PA7RWAssist {APP_VERSION} - {call} (Icom {self.radio_model}) | {conn_txt}")

    def create_menu(self):
        self.menubar = tk.Menu(self.root)
        self.file_menu = tk.Menu(self.menubar, tearoff=0)
        self.file_menu.add_command(label="Verbinden", command=self.toggle_connection)
        self.file_menu.add_separator()
        self.file_menu.add_command(label="CW Decoder", command=self.open_cw_terminal)
        self.file_menu.add_command(label="RTTY Decoder", command=self.open_rtty_terminal)
        self.file_menu.add_command(label="PSK31", command=self.open_psk31_terminal)
        self.file_menu.add_separator()
        self.file_menu.add_command(label="Settings", command=self.open_settings_dialog)
        self.file_menu.add_command(label="Logbook", command=self.open_logbook)
        self.file_menu.add_command(label="Station Setup", command=self.open_station_setup_dialog)
        self.file_menu.add_separator()
        if updater.is_exe():
            self.file_menu.add_command(label="Snelkoppeling op bureaublad maken", command=self.add_shortcut_from_menu)
        self.file_menu.add_command(label="Zoeken naar updates", command=lambda: self.check_for_update(is_manual=True))
        self.file_menu.add_command(label="Exit", command=self.on_app_close)
        self.menubar.add_cascade(label="File", menu=self.file_menu)
        self.root.config(menu=self.menubar)

    def apply_config_to_ui(self):
        s = self.config_data["settings"]
        self.load_radio_settings()
        self.show_tuner_buttons()
        self.monitor_mute_tx = bool(s.get("monitor_mute_tx", True))
        if hasattr(self, "mon_vol_var"):
            vol = max(0, min(100, int(s.get("monitor_volume", 70))))
            self.monitor_volume = vol
            self.mon_vol_var.set(vol)
            self.lbl_mon_vol.config(text=f"{vol}%")
        if hasattr(self, "tuner_frame"):
            self.tuner_frame.config(text=f" Transmit (Afstemmen) & Autotuner & SWR (Max {self.max_swr:.1f}) ")
        if hasattr(self, "wf_panel"):
            src = s.get("default_wf_source", "Radio RF Scope (CI-V)")
            if src in ("Radio RF Scope (CI-V)", "Audio RX (USB)") and self.wf_panel.source_var.get() != src:
                self.wf_panel.source_var.set(src)
                self.wf_panel.on_source_change()
        self.update_window_title()

    def list_audio_devices(self):
        try:
            devices = sd.query_devices()
        except Exception:
            return [], []
        in_devs, out_devs = [], []
        for idx, dev in enumerate(devices):
            if dev.get("hostapi") != 0:
                continue
            naam = dev["name"]
            naam_laag = naam.lower()
            if any(ign in naam_laag for ign in ["geluidstoewijzing", "primair", "primary", "display audio", "hd audio driver"]):
                continue
            label = f"{idx}: {naam}"
            if dev["max_input_channels"] > 0:
                in_devs.append(label)
            if dev["max_output_channels"] > 0:
                out_devs.append(label)
        return in_devs, out_devs

    def open_settings_dialog(self):
        if hasattr(self, "settings_dlg") and self.settings_dlg.winfo_exists():
            self.settings_dlg.lift()
            return

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Settings - PA7RWAssist {APP_VERSION}")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()
        self.settings_dlg = dlg

        s = self.config_data["settings"]
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        auto_audio = "Auto (USB Audio)"
        in_devs, out_devs = self.list_audio_devices()

        # --- Per radio onthouden ---
        radio_frm = ttk.LabelFrame(frm, text=" Radio (wordt per radio onthouden) ", padding=8)
        radio_frm.pack(fill="x")
        model_var = tk.StringVar(value=self.radio_model)
        fields = {key: tk.StringVar() for key in MEMORY_KEYS if key != "has_tuner"}
        fields["has_tuner"] = tk.BooleanVar()
        # Wijzigingen per radio, bewaard zolang dit venster open is
        drafts = {name: dict(memory) for name, memory in s["radios"].items()}
        shown_model = self.radio_model

        def add_row(parent, row, label, widget):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
            widget.grid(row=row, column=1, sticky="w", padx=8)

        def show_draft():
            draft = drafts[shown_model]
            for key, var in fields.items():
                var.set(draft[key])
            fields["audio_in_device"].set(draft["audio_in_device"] or auto_audio)
            fields["radio_audio_out"].set(draft["radio_audio_out"] or auto_audio)

        def keep_draft():
            draft = {key: var.get() for key, var in fields.items()}
            for key in ("audio_in_device", "radio_audio_out"):
                draft[key] = "" if draft[key] == auto_audio else draft[key]
            # Uit de keuzelijst komt 'COM5 - omschrijving'
            for key in ("com_port", "fsk_port"):
                draft[key] = (draft[key].split() or [""])[0].upper()
            draft["civ_address"] = draft["civ_address"].strip().upper().replace("0X", "")
            drafts[shown_model] = draft

        def on_model_selected(_=None):
            nonlocal shown_model
            keep_draft()
            shown_model = model_var.get()
            show_draft()

        def restore_defaults():
            drafts[shown_model] = default_memory(shown_model)
            show_draft()

        def make_port_box(key):
            box = ttk.Combobox(radio_frm, textvariable=fields[key], width=34)

            def fill_ports():
                try:
                    ports = sorted(serial.tools.list_ports.comports(), key=lambda p: (len(p.device), p.device))
                except Exception:
                    ports = []
                box["values"] = [f"{port.device} - {port.description}" for port in ports]
            box.config(postcommand=fill_ports)
            box.bind("<<ComboboxSelected>>", lambda _: fields[key].set((fields[key].get().split() or [""])[0]))
            return box

        model_row = ttk.Frame(radio_frm)
        model_box = ttk.Combobox(model_row, textvariable=model_var, values=list(RADIO_MODELS), width=14, state="readonly")
        model_box.pack(side="left")
        model_box.bind("<<ComboboxSelected>>", on_model_selected)
        ttk.Button(model_row, text="Standaardwaarden", command=restore_defaults).pack(side="left", padx=(8, 0))
        add_row(radio_frm, 0, "Radio:", model_row)
        add_row(radio_frm, 1, "COM-poort (CI-V):", make_port_box("com_port"))
        add_row(radio_frm, 2, "Baudrate:", ttk.Combobox(
            radio_frm, textvariable=fields["baudrate"],
            values=["4800", "9600", "19200", "38400", "57600", "115200"], width=14, state="readonly"
        ))
        add_row(radio_frm, 3, "CI-V-adres (hex):", ttk.Entry(radio_frm, textvariable=fields["civ_address"], width=17))
        add_row(radio_frm, 4, "Max SWR Beveiliging:", ttk.Entry(radio_frm, textvariable=fields["max_swr"], width=17))
        add_row(radio_frm, 5, "Geluid van de radio (RX):", ttk.Combobox(
            radio_frm, textvariable=fields["audio_in_device"], values=[auto_audio] + in_devs, width=34, state="readonly"
        ))
        add_row(radio_frm, 6, "Geluid naar de radio (TX):", ttk.Combobox(
            radio_frm, textvariable=fields["radio_audio_out"], values=[auto_audio] + out_devs, width=34, state="readonly"
        ))
        add_row(radio_frm, 7, "RTTY FSK-poort (leeg = via geluid):", make_port_box("fsk_port"))
        ttk.Checkbutton(
            radio_frm, text="Antennetuner aanwezig (IC-705: externe AH-705)", variable=fields["has_tuner"]
        ).grid(row=8, column=0, columnspan=2, sticky="w", pady=(4, 0))
        show_draft()

        # --- Voor alle radio's ---
        general_frm = ttk.LabelFrame(frm, text=" Algemeen ", padding=8)
        general_frm.pack(fill="x", pady=(10, 0))

        wf_src_var = tk.StringVar(value=s.get("default_wf_source", "Radio RF Scope (CI-V)"))
        add_row(general_frm, 0, "Standaard Waterfall Bron:", ttk.Combobox(
            general_frm, textvariable=wf_src_var, values=["Radio RF Scope (CI-V)", "Audio RX (USB)"], width=34, state="readonly"
        ))
        default_out = "Standaard Windows Speaker"
        audio_out_var = tk.StringVar(value=s.get("audio_out_device", "") or default_out)
        add_row(general_frm, 1, "Speaker Uitgang (Monitor):", ttk.Combobox(
            general_frm, textvariable=audio_out_var, values=[default_out] + out_devs, width=34, state="readonly"
        ))
        jtsync_var = tk.StringVar(value=JTSYNC_MODES[self.get_jtsync_mode()])
        add_row(general_frm, 2, "JTSync bij WSJT en JS8Call:", ttk.Combobox(
            general_frm, textvariable=jtsync_var, values=list(JTSYNC_MODES.values()), width=14, state="readonly"
        ))
        checks = {}
        for row, (key, label, default) in enumerate((
            ("auto_connect", "Automatisch verbinden bij opstarten", True),
            ("auto_scope", "RF Scope automatisch activeren bij verbinden", True),
            ("monitor_mute_tx", "Audio Monitor automatisch dempen tijdens TX", True),
            ("monitor_auto_start", "Audio Monitor automatisch starten bij opstarten", False),
            ("update_check", "Bij opstarten zoeken naar een nieuwe versie", True),
            ("log_import", "Nieuwe QSO's overnemen uit WSJT, JS8Call en VarAC", True),
        ), start=3):
            checks[key] = tk.BooleanVar(value=bool(s.get(key, default)))
            ttk.Checkbutton(general_frm, text=label, variable=checks[key]).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=2
            )

        # --- Ham4Life Dashboard ---
        dash_frm = ttk.LabelFrame(frm, text=" Ham4Life Dashboard (via de Web Dashboard Feeder) ", padding=8)
        dash_frm.pack(fill="x", pady=(10, 0))
        dash_var = tk.BooleanVar(value=bool(s.get("dashboard_enabled", False)))
        dash_host_var = tk.StringVar(value=s.get("dashboard_host") or dashboard.DEFAULT_HOST)
        dash_port_var = tk.StringVar(value=str(s.get("dashboard_port") or dashboard.find_feeder_port()))
        ttk.Checkbutton(dash_frm, text="Status versturen", variable=dash_var).pack(side="left")
        ttk.Label(dash_frm, text="IP:").pack(side="left", padx=(12, 4))
        ttk.Entry(dash_frm, textvariable=dash_host_var, width=15).pack(side="left")
        ttk.Label(dash_frm, text="UDP-poort:").pack(side="left", padx=(12, 4))
        ttk.Entry(dash_frm, textvariable=dash_port_var, width=7).pack(side="left")

        btn_row = ttk.Frame(frm)
        btn_row.pack(anchor="e", pady=(12, 0))

        def find_draft_error(name, draft):
            try:
                draft["max_swr"] = round(float(str(draft["max_swr"]).replace(",", ".")), 2)
                if not 1.2 <= draft["max_swr"] <= 10.0:
                    raise ValueError
            except ValueError:
                return "Voer een geldige Max SWR in tussen 1.2 en 10.0."
            if self.parse_civ_hex(draft["civ_address"], None) is None:
                return f"Voer een geldig CI-V hex-adres in (standaard {RADIO_MODELS[name].civ_address})."
            if name == shown_model and not draft["com_port"] and (name != self.radio_model or self.com_port):
                return "Kies de COM-poort van deze radio."
            return ""

        def save_settings():
            nonlocal shown_model
            keep_draft()
            for name in [shown_model] + [name for name in RADIO_MODELS if name != shown_model]:
                error = find_draft_error(name, drafts[name])
                if error:
                    if name != shown_model:
                        shown_model = name
                        model_var.set(name)
                        show_draft()
                    messagebox.showwarning(f"Instellingen {name}", error, parent=dlg)
                    return

            try:
                dash_host, dash_port = dashboard.parse_target(dash_host_var.get(), dash_port_var.get())
            except ValueError:
                messagebox.showwarning(
                    "Ham4Life Dashboard", "Vul een geldig IP-adres (bijv. 127.0.0.1) en een poort van 1 tot 65535 in.", parent=dlg
                )
                return

            old_model = self.radio_model
            new = drafts[shown_model]
            old = {key: s[key] for key in MEMORY_KEYS}
            is_new_connection = shown_model != old_model or any(
                str(new[key]) != str(old[key]) for key in ("com_port", "baudrate", "civ_address")
            )
            if is_new_connection:
                reason = self.get_switch_blocker()
                if reason:
                    messagebox.showwarning("Nu niet mogelijk", reason, parent=dlg)
                    return
            was_connected = self.is_connected
            if is_new_connection and was_connected:
                self.toggle_connection()  # afscheid nemen met het oude adres

            old_out = s.get("audio_out_device", "")
            new_out = "" if audio_out_var.get() == default_out else audio_out_var.get()
            s.update(new)
            s.update({
                "radio_model": shown_model,
                "radios": drafts,
                "default_wf_source": wf_src_var.get(),
                "audio_out_device": new_out,
                "dashboard_enabled": bool(dash_var.get()),
                "dashboard_host": dash_host,
                "dashboard_port": dash_port,
                "monitor_volume": int(self.monitor_volume),
                "jtsync_mode": next(key for key, label in JTSYNC_MODES.items() if label == jtsync_var.get()),
            })
            if checks["log_import"].get() and not s.get("log_import", True):
                # Pas vanaf nu, anders komen alle QSO's van de tussentijd alsnog mee
                s["wsjt_log_since"] = s["varac_log_since"] = varac.utc_stamp()
            s.update({key: bool(var.get()) for key, var in checks.items()})
            if shown_model != old_model:
                self.config_data["station"]["rig"] = f"Icom {shown_model}"
            self.jtsync_declined = False
            dlg.destroy()
            try:
                self.save_config()
            except OSError as e:
                messagebox.showerror("Instellingen niet opgeslagen", str(e))
            if is_new_connection or new_out != old_out or any(
                new[key] != old[key] for key in ("audio_in_device", "radio_audio_out", "fsk_port")
            ):
                self.apply_radio_change(
                    old_model, is_new_connection, is_new_connection and self.config_data["settings"]["com_port"] != "" and (was_connected or s["auto_connect"])
                )
            else:
                self.apply_config_to_ui()

        ttk.Button(btn_row, text="Annuleren", command=dlg.destroy).pack(side="left", padx=4)
        ttk.Button(btn_row, text="Opslaan", command=save_settings).pack(side="left", padx=4)

    def open_station_setup_dialog(self):
        if hasattr(self, "station_dlg") and self.station_dlg.winfo_exists():
            self.station_dlg.lift()
            return

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Station Setup - PA7RWAssist {APP_VERSION}")
        dlg.geometry("420x320")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()
        self.station_dlg = dlg

        st = self.config_data["station"]
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)

        fields = [
            ("Roepletters (Callsign):", "callsign", st.get("callsign", "")),
            ("Naam Operator:", "operator", st.get("operator", "")),
            ("QTH (Plaats):", "qth", st.get("qth", "")),
            ("Grid Locator:", "grid", st.get("grid", "")),
            ("CQ Zone:", "cq_zone", st.get("cq_zone", "")),
            ("ITU Zone:", "itu_zone", st.get("itu_zone", "")),
            ("Transceiver / Rig:", "rig", st.get("rig", "") or f"Icom {self.radio_model}"),
        ]
        vars_map = {}
        for row_idx, (label, key, default_val) in enumerate(fields):
            ttk.Label(frm, text=label).grid(row=row_idx, column=0, sticky="w", pady=4)
            v = tk.StringVar(value=default_val)
            ttk.Entry(frm, textvariable=v, width=26).grid(row=row_idx, column=1, sticky="ew", padx=8)
            vars_map[key] = v
        frm.columnconfigure(1, weight=1)

        btn_row = ttk.Frame(frm)
        btn_row.grid(row=len(fields), column=0, columnspan=2, pady=(16, 0), sticky="e")

        def save_station():
            callsign = vars_map["callsign"].get().strip().upper()
            if not is_valid_callsign(callsign):
                messagebox.showwarning("Station Setup", "Vul geldige roepletters in.", parent=dlg)
                return
            if logbooks.find_by_callsign(self.logbooks, callsign) not in (None, self.active_book):
                messagebox.showwarning(
                    "Station Setup",
                    f"{callsign} heeft al een eigen logbook. Kies dat in File > Logbook als je die call wilt gebruiken.", parent=dlg
                )
                return
            self.config_data["station"] = {
                "callsign": callsign,
                "operator": vars_map["operator"].get().strip(),
                "qth": vars_map["qth"].get().strip(),
                "grid": vars_map["grid"].get().strip().upper(),
                "cq_zone": vars_map["cq_zone"].get().strip(),
                "itu_zone": vars_map["itu_zone"].get().strip(),
                "rig": vars_map["rig"].get().strip() or f"Icom {self.radio_model}",
            }
            self.active_book["station"] = {key: self.config_data["station"][key] for key in logbooks.STATION_KEYS}
            self.save_config()
            self.update_window_title()
            self.update_logbook_labels()
            dlg.destroy()

        ttk.Button(btn_row, text="Annuleren", command=dlg.destroy).pack(side="left", padx=4)
        ttk.Button(btn_row, text="Opslaan", command=save_station).pack(side="left", padx=4)

    def auto_connect(self):
        if not self.is_connected:
            self.toggle_connection()

    def create_widgets(self):
        main_panel = ttk.Frame(self.root)
        main_panel.pack(fill="both", expand=True, padx=8, pady=3)

        # --- Frequentie Paneel ---
        freq_frame = ttk.LabelFrame(main_panel, text=" Frequentie (Hz) ", padding=4)
        freq_frame.pack(fill="x", pady=2)

        freq_top_row = ttk.Frame(freq_frame)
        freq_top_row.pack(fill="x", pady=1)

        self.lbl_current_freq = ttk.Label(freq_top_row, text="00.000.000 Hz", font=("Arial", 14, "bold"))
        self.lbl_current_freq.pack(side="left", padx=4)

        tx_led_frame = ttk.Frame(freq_top_row)
        tx_led_frame.pack(side="left", padx=(10, 4))

        self.tx_led_canvas = tk.Canvas(tx_led_frame, width=22, height=22, highlightthickness=0)
        self.tx_led_canvas.pack(side="left")

        self.lbl_tx_led = ttk.Label(tx_led_frame, text="RX", font=("Arial", 9, "bold"), foreground="gray")
        self.lbl_tx_led.pack(side="left", padx=(3, 0))
        self.set_tx_indicator("offline")

        btn_set_freq = ttk.Button(freq_top_row, text="Instellen", command=self.set_frequency)
        btn_set_freq.pack(side="right", padx=4)

        self.freq_entry = ttk.Entry(freq_top_row, width=12)
        self.freq_entry.pack(side="right", padx=4)
        self.freq_entry.insert(0, str(self.current_freq_hz))

        # --- Live S-Meter (RX) ---
        smeter_frame = ttk.Frame(freq_frame)
        smeter_frame.pack(fill="x", pady=(2, 0))

        self.lbl_smeter = ttk.Label(smeter_frame, text="S-Meter: S0", font=("Arial", 9, "bold"), width=18)
        self.lbl_smeter.pack(side="left", padx=4)

        self.smeter_bar = ttk.Progressbar(smeter_frame, orient="horizontal", mode="determinate", maximum=241, value=0)
        self.smeter_bar.pack(side="right", fill="x", expand=True, padx=4)

        # --- VFO Draaiknop & Stapgrootte ---
        vfo_frame = ttk.Frame(freq_frame)
        vfo_frame.pack(fill="x", pady=(3, 1))

        self.vfo_canvas = tk.Canvas(vfo_frame, width=60, height=60, highlightthickness=0)
        self.vfo_canvas.pack(side="left", padx=6)
        self.draw_vfo_knob()

        self.vfo_canvas.bind("<MouseWheel>", self.on_vfo_wheel)
        self.vfo_canvas.bind("<B1-Motion>", self.on_vfo_drag)
        self.lbl_current_freq.bind("<MouseWheel>", self.on_vfo_wheel)
        step_box = ttk.Frame(vfo_frame)
        step_box.pack(side="left", fill="both", expand=True, padx=4)

        step_top = ttk.Frame(step_box)
        step_top.pack(fill="x", pady=(0, 2))
        self.lbl_vfo_step = ttk.Label(step_top, text="VFO Stap: 100 Hz (Scroll of sleep knop)", font=("Arial", 9, "bold"))
        self.lbl_vfo_step.pack(side="left")
        self.lbl_clock = ttk.Label(step_top, text="Klok: meten...", font=("Arial", 9, "bold"), foreground="gray")
        self.lbl_clock.pack(side="right", padx=2)

        step_btn_row = ttk.Frame(step_box)
        step_btn_row.pack(fill="x")
        for s_label, s_val in [("10 Hz", 10), ("100 Hz", 100), ("1 kHz", 1000), ("5 kHz", 5000)]:
            ttk.Button(
                step_btn_row,
                text=s_label,
                width=6,
                command=lambda v=s_val, lbl=s_label: self.set_vfo_step(v, lbl)
            ).pack(side="left", expand=True, fill="x", padx=2)

        # --- Modus Paneel (1 rij van 8 modi plus PSK31, WSJT-X, WSJT-Z, JS8Call en VarAC; decoders staan in File) ---
        # De huidige modus staat in de rand van het kader; dat spaart een regel hoogte
        self.lbl_current_mode = ttk.Label(main_panel, text="Huidige modus: ONBEKEND", font=("Arial", 9, "italic"))
        mode_frame = ttk.LabelFrame(main_panel, labelwidget=self.lbl_current_mode, padding=4)
        mode_frame.pack(fill="x", pady=2)
        self.lbl_current_mode.lift()

        btn_buttons_frame = ttk.Frame(mode_frame)
        btn_buttons_frame.pack(fill="x", pady=1)

        modes_list = ["LSB", "USB", "CW", "RTTY", "LSB-D", "USB-D", "AM", "FM"]
        for kolom, m in enumerate(modes_list):
            btn = ttk.Button(btn_buttons_frame, text=m, width=6, command=lambda mode=m: self.set_mode(mode))
            btn.grid(row=0, column=kolom, padx=1, pady=1, sticky="ew")
            btn_buttons_frame.columnconfigure(kolom, weight=1)
        ttk.Button(btn_buttons_frame, text="PSK31", width=6, command=self.start_psk31).grid(
            row=0, column=len(modes_list), padx=1, pady=1, sticky="ew"
        )
        btn_buttons_frame.columnconfigure(len(modes_list), weight=1)
        for kolom, naam in enumerate(DIGITAL_PROGRAMS, start=len(modes_list) + 1):
            btn = ttk.Button(btn_buttons_frame, text=naam, width=7, command=lambda n=naam: self.start_digital_program(n))
            btn.grid(row=0, column=kolom, padx=1, pady=1, sticky="ew")
            btn_buttons_frame.columnconfigure(kolom, weight=1)

        # --- Snelle Band-knoppen Paneel (1 rij, afhankelijk van de radio) ---
        band_frame = ttk.LabelFrame(main_panel, text=" Snelle Bandkeuze ", padding=4)
        band_frame.pack(fill="x", pady=2)

        self.band_frame = band_frame
        self.band_btn_frame = None
        self.build_band_buttons()

        # --- RF Power & Audio Monitor naast elkaar ---
        pwr_mon_row = ttk.Frame(main_panel)
        pwr_mon_row.pack(fill="x", pady=2)

        pwr_frame = ttk.LabelFrame(pwr_mon_row, text=" RF Zendvermogen ", padding=4)
        pwr_frame.pack(side="left", fill="both", expand=True, padx=(0, 3))

        pwr_row = ttk.Frame(pwr_frame)
        pwr_row.pack(fill="x")

        self.pwr_var = tk.IntVar(value=50)
        self.pwr_slider = ttk.Scale(
            pwr_row,
            from_=0,
            to=100,
            orient="horizontal",
            variable=self.pwr_var,
            command=self.on_slider_move
        )
        self.pwr_slider.pack(side="left", fill="x", expand=True, padx=4)
        self.pwr_slider.bind("<ButtonPress-1>", lambda e: setattr(self, "user_dragging_slider", True))
        self.pwr_slider.bind("<ButtonRelease-1>", self.on_slider_release)

        self.lbl_pwr_val = ttk.Label(pwr_row, text="50%", font=("Arial", 10, "bold"), width=5)
        self.lbl_pwr_val.pack(side="right", padx=2)

        mon_frame = ttk.LabelFrame(pwr_mon_row, text=" Audio Monitor (RX -> Speaker) ", padding=4)
        mon_frame.pack(side="left", fill="both", expand=True, padx=(3, 0))

        mon_row = ttk.Frame(mon_frame)
        mon_row.pack(fill="x")

        self.btn_monitor = tk.Button(
            mon_row,
            text="Monitor: UIT",
            font=("Arial", 8, "bold"),
            bg="SystemButtonFace",
            fg="black",
            width=11,
            command=self.toggle_audio_monitor
        )
        self.btn_monitor.pack(side="left", padx=(2, 4))

        self.mon_vol_var = tk.IntVar(value=self.monitor_volume)
        self.mon_slider = ttk.Scale(
            mon_row,
            from_=0,
            to=100,
            orient="horizontal",
            variable=self.mon_vol_var,
            command=self.on_monitor_volume_change
        )
        self.mon_slider.pack(side="left", fill="x", expand=True, padx=2)
        self.mon_slider.bind("<ButtonRelease-1>", self.on_monitor_volume_release)

        self.lbl_mon_vol = ttk.Label(mon_row, text=f"{self.monitor_volume}%", font=("Arial", 9, "bold"), width=5)
        self.lbl_mon_vol.pack(side="right", padx=2)

        # --- Transmit (Afstemmen) & Autotuner & SWR Paneel ---
        self.tuner_frame = ttk.LabelFrame(main_panel, text=f" Transmit (Afstemmen) & Autotuner & SWR (Max {self.max_swr:.1f}) ", padding=4)
        self.tuner_frame.pack(fill="x", pady=2)
        tuner_frame = self.tuner_frame

        self.btn_transmit = tk.Button(
            tuner_frame,
            text="TRANSMIT: UIT (Klik om te zenden)",
            font=("Arial", 9, "bold"),
            bg="SystemButtonFace",
            fg="black",
            height=1,
            command=self.toggle_transmit
        )
        self.btn_transmit.pack(fill="x", pady=1)

        tuner_btn_row = ttk.Frame(tuner_frame)
        tuner_btn_row.pack(fill="x", pady=1)

        self.btn_tuner_on = tk.Button(tuner_btn_row, text="Tuner AAN", command=self.tuner_on, relief="raised")
        self.btn_tuner_on.pack(side="left", expand=True, fill="x", padx=2)

        self.btn_tuner_off = tk.Button(tuner_btn_row, text="Tuner UIT", command=self.tuner_off, relief="raised")
        self.btn_tuner_off.pack(side="left", expand=True, fill="x", padx=2)

        self.btn_tune = ttk.Button(tuner_btn_row, text="TUNE starten", command=self.start_tune)
        self.btn_tune.pack(side="left", expand=True, fill="x", padx=2)

        swr_info_row = ttk.Frame(tuner_frame)
        swr_info_row.pack(fill="x", pady=1)

        self.lbl_tuner_status = ttk.Label(swr_info_row, text="Tuner: Onbekend | RF Power: --%", font=("Arial", 9, "bold"))
        self.lbl_tuner_status.pack(side="left", padx=2)

        self.lbl_swr = ttk.Label(swr_info_row, text="SWR: 1.00 (RX)", font=("Arial", 10, "bold"), foreground="green")
        self.lbl_swr.pack(side="right", padx=2)

        # ALC en de resetknop delen een regel, zodat het venster niet hoger wordt
        alc_row = ttk.Frame(tuner_frame)
        alc_row.pack(fill="x", pady=1)
        self.btn_reset_swr = ttk.Button(
            alc_row,
            text="Reset SWR Beveiliging",
            command=self.reset_swr_trip,
            state="disabled"
        )
        self.btn_reset_swr.pack(side="right", padx=2)
        self.alc_meter = AlcMeter(alc_row, self)
        self.alc_meter.frame.pack(side="left", fill="x", expand=True)

        # --- QSO loggen (spraak; CW, RTTY en PSK31 hebben dit paneel in hun eigen venster) ---
        self.qso_panel = QSOEntryPanel(main_panel, self, VOICE_MODES, "59")
        self.qso_panel.frame.pack(fill="x", pady=2)

        # --- Ingebouwde Waterfall onderin het hoofdscherm ---
        wf_container = ttk.Frame(main_panel)
        wf_container.pack(fill="x", pady=(2, 0))
        self.wf_panel = WaterfallPanel(wf_container, self)

    def build_band_buttons(self):
        if self.band_btn_frame is not None:
            self.band_btn_frame.destroy()
        self.band_btn_frame = ttk.Frame(self.band_frame)
        self.band_btn_frame.pack(fill="x")
        for kolom, (naam, freq) in enumerate(RADIO_MODELS[self.radio_model].bands):
            btn = ttk.Button(self.band_btn_frame, text=naam, width=4, command=lambda f=freq: self.select_band(f))
            btn.grid(row=0, column=kolom, padx=1, pady=1, sticky="ew")
            self.band_btn_frame.columnconfigure(kolom, weight=1)

    def show_tuner_buttons(self):
        state = "normal" if self.has_tuner else "disabled"
        for button in (self.btn_tuner_on, self.btn_tuner_off, self.btn_tune):
            button.config(state=state)

    # --- TX/RX Lampje (Rood = Zenden, Groen = Gereed/RX, Grijs = Offline) ---
    def set_tx_indicator(self, state):
        if state is True:
            state = "tx"
        elif state is False:
            state = "rx" if self.is_connected else "offline"

        if state == self.tx_led_state:
            return
        self.tx_led_state = state
        self.is_tx_active = (state == "tx")

        if not hasattr(self, "tx_led_canvas") or not self.tx_led_canvas.winfo_exists():
            return

        self.tx_led_canvas.delete("all")
        if state == "tx":
            fill_col, outline_col, shine_col = "#ef4444", "#991b1b", "#fca5a5"
            lbl_txt, lbl_col = "TX (Zenden)", "#dc2626"
        elif state == "rx":
            fill_col, outline_col, shine_col = "#22c55e", "#15803d", "#bbf7d0"
            lbl_txt, lbl_col = "RX (Gereed)", "#16a34a"
        else:
            fill_col, outline_col, shine_col = "#9ca3af", "#4b5563", "#e5e7eb"
            lbl_txt, lbl_col = "Offline", "gray"

        self.tx_led_canvas.create_oval(2, 2, 20, 20, fill=fill_col, outline=outline_col, width=2)
        self.tx_led_canvas.create_oval(5, 5, 10, 10, fill=shine_col, outline="")
        self.lbl_tx_led.config(text=lbl_txt, foreground=lbl_col)

    def schedule_tx_indicator(self, state):
        self.post_ui(self.set_tx_indicator, state)

    # --- Audio Monitor (RX -> Speaker) ---
    def on_monitor_volume_change(self, val):
        vol = int(round(float(val)))
        self.monitor_volume = max(0, min(100, vol))
        if hasattr(self, "lbl_mon_vol"):
            self.lbl_mon_vol.config(text=f"{self.monitor_volume}%")

    def on_monitor_volume_release(self, _=None):
        self.config_data["settings"]["monitor_volume"] = int(self.monitor_volume)
        try:
            self.save_config()
        except Exception:
            pass

    def resolve_monitor_devices(self):
        s = self.config_data["settings"]
        in_sel = s.get("audio_in_device", "")
        out_sel = s.get("audio_out_device", "")
        in_devs, out_devs = self.list_audio_devices()

        def match_device(sel, dev_list):
            if not sel:
                return None
            # 1. Exacte match ("ID: Naam")
            if sel in dev_list and ":" in sel:
                return int(sel.split(":", 1)[0])
            # 2. Match op apparaatnaam (voor als Windows ID's hernummert)
            if ":" in sel:
                sel_name = sel.split(":", 1)[1].strip()
                for dev in dev_list:
                    if ":" in dev and dev.split(":", 1)[1].strip() == sel_name:
                        return int(dev.split(":", 1)[0])
                # 3. Terugval op opgeslagen ID als naam niet meer bestaat
                try:
                    return int(sel.split(":", 1)[0])
                except ValueError:
                    return None
            return None

        radio_in = pick_audio(in_devs, in_sel) or (in_devs[0] if in_devs else None)
        in_id = int(radio_in.split(":", 1)[0]) if radio_in else None

        out_id = match_device(out_sel, out_devs)
        return in_id, out_id

    def toggle_audio_monitor(self):
        if not self.monitor_running:
            self.start_audio_monitor()
        else:
            self.stop_audio_monitor()

    def start_audio_monitor(self):
        if self.monitor_running:
            return
        # Zorg dat een eventueel nog uitlopende vorige stream eerst volledig gesloten is
        if self.monitor_thread is not None and self.monitor_thread.is_alive():
            self.stop_audio_monitor()

        in_id, out_id = self.resolve_monitor_devices()
        if in_id is None:
            messagebox.showerror("Audiofout", "Geen USB audio-ingang gevonden voor de Audio Monitor.")
            return

        stop_event = threading.Event()
        self.monitor_stop_event = stop_event
        self.monitor_running = True
        if hasattr(self, "btn_monitor"):
            self.btn_monitor.config(
                text="Monitor: AAN",
                bg="#16a34a",
                fg="white",
                activebackground="#15803d"
            )
        t = threading.Thread(
            target=self.audio_monitor_worker,
            args=(in_id, out_id, stop_event),
            name="audio-in",
            daemon=True
        )
        self.monitor_thread = t
        t.start()

    def stop_audio_monitor(self):
        self.monitor_running = False
        if self.monitor_stop_event is not None:
            self.monitor_stop_event.set()
        if (
            self.monitor_thread is not None
            and self.monitor_thread.is_alive()
            and self.monitor_thread is not threading.current_thread()
        ):
            self.monitor_thread.join(timeout=1.0)
        self.monitor_thread = None
        if hasattr(self, "btn_monitor") and self.btn_monitor.winfo_exists():
            self.btn_monitor.config(text="Monitor: UIT", bg="SystemButtonFace", fg="black")

    def audio_monitor_worker(self, in_id, out_id, stop_event):
        try:
            in_info = sd.query_devices(in_id, "input")
            out_info = sd.query_devices(out_id, "output")
            in_sr = int(round(in_info.get("default_samplerate") or 44100))
            out_sr = int(round(out_info.get("default_samplerate") or 44100))
            out_ch = min(2, max(1, int(out_info.get("max_output_channels", 2))))
            in_block = max(256, int(round(in_sr * 0.025)))
            out_block = in_block if in_sr == out_sr else max(256, int(round(in_block * (out_sr / float(in_sr)))))

            with (
                sd.InputStream(device=in_id, channels=1, samplerate=in_sr, blocksize=in_block, dtype="float32") as in_stream,
                sd.OutputStream(device=out_id, channels=out_ch, samplerate=out_sr, blocksize=out_block, dtype="float32") as out_stream,
            ):
                while not stop_event.is_set() and self.monitor_running:
                    data, _ = in_stream.read(in_block)
                    if stop_event.is_set() or not self.monitor_running:
                        break
                    mono = data[:, 0]

                    if self.monitor_mute_tx and self.is_tx_active:
                        gain = 0.0
                    else:
                        gain = (self.monitor_volume / 100.0) ** 1.5

                    mono = (mono * gain).astype(np.float32)

                    if in_sr != out_sr:
                        out_len = out_block
                        xp = np.linspace(0.0, 1.0, len(mono), endpoint=False)
                        x = np.linspace(0.0, 1.0, out_len, endpoint=False)
                        mono = np.interp(x, xp, mono).astype(np.float32)

                    out_buf = np.ascontiguousarray(
                        np.column_stack((mono, mono)) if out_ch == 2 else mono[:, None],
                        dtype=np.float32
                    )
                    out_stream.write(out_buf)
        except Exception as e:
            if not stop_event.is_set():
                self.monitor_running = False
                self.post_ui(self._handle_monitor_error, str(e))

    def _handle_monitor_error(self, err_msg):
        self.stop_audio_monitor()
        messagebox.showerror("Audio Monitor Fout", f"Kan audio niet doorsturen naar speaker:\n{err_msg}")

    # --- Transmit Aan/Uit-schakelaar (Afstemmen) ---
    def toggle_transmit(self):
        if not self.is_connected:
            messagebox.showwarning("Niet verbonden", f"Maak eerst verbinding met de {self.radio_model}.")
            return
        if self.swr_tripped and not self.manual_tx_active:
            self.show_swr_locked_warning()
            return
        if not self.manual_tx_active:
            self.manual_tx_active = True
            self.send_cmd(b'\x1C\x00', b'\x01')
            self.set_tx_indicator("tx")
            self.btn_transmit.config(
                text="TRANSMIT: ACTIEF (Klik voor RX)",
                bg="#dc3545",
                fg="white",
                activebackground="#c82333"
            )
        else:
            self.manual_tx_active = False
            self.send_cmd(b'\x1C\x00', b'\x00')
            self.set_tx_indicator("rx")
            self.show_transmit_off()

    def show_transmit_off(self):
        self.btn_transmit.config(text="TRANSMIT: UIT (Klik om te zenden)", bg="SystemButtonFace", fg="black")

    def show_swr_locked_warning(self):
        messagebox.showwarning(
            "SWR-beveiliging actief",
            "Het vermogen staat op 0% omdat de SWR te hoog was.\n\n"
            "Kies een bruikbare band of controleer de antenne, "
            "en klik daarna op 'Reset SWR Beveiliging'."
        )

    # --- RF Power Schuifregelaar functies ---
    def on_slider_move(self, val):
        pct = int(round(float(val)))
        self.lbl_pwr_val.config(text=f"{pct}%")

    def on_slider_release(self, event):
        self.user_dragging_slider = False
        if self.swr_tripped:
            self.show_swr_locked_warning()
            self.pwr_var.set(0)
            self.lbl_pwr_val.config(text="0%")
            return
        pct = int(round(self.pwr_var.get()))
        self.set_rf_power_pct(pct)

    def set_rf_power_pct(self, pct):
        pct = max(0, min(100, pct))
        raw_val = round((pct / 100.0) * 255)
        bcd_str = f"{raw_val:04d}"
        bcd_bytes = bytes([int(bcd_str[0:2], 16), int(bcd_str[2:4], 16)])
        if raw_val > 0:
            self.saved_rf_power_bcd = bcd_bytes
        self.send_cmd(b'\x14\x0A', bcd_bytes)

    def toggle_connection(self):
        if not self.is_connected:
            port = self.com_port.strip()
            if not port:
                messagebox.showwarning("Geen COM-poort", f"Kies in File > Settings eerst de COM-poort van de {self.radio_model}.")
                return
            baud = int(self.baudrate)
            try:
                self.ser = serial.Serial(
                    port=port,
                    baudrate=baud,
                    timeout=0.05,
                    write_timeout=0.5,
                    rtscts=False,
                    dsrdtr=False
                )
                self.ser.dtr = False
                self.ser.rts = False
                self.conn_stop = threading.Event()
                self.scope_frames.clear()
                self.is_connected = True
                self.radio_answered = False
                self.root.after(3500, self.check_radio_answer, self.conn_stop)
                self.set_tx_indicator("rx")
                self.file_menu.entryconfig(0, label="Ontkoppelen")
                self.update_window_title()
                threading.Thread(target=self.serial_reader_loop, args=(self.conn_stop,), daemon=True).start()
                threading.Thread(target=self.update_loop, args=(self.conn_stop,), daemon=True).start()
                if self.config_data["settings"].get("auto_scope", True):
                    self.wf_panel.on_radio_connected()
            except Exception as e:
                messagebox.showerror(
                    "Fout",
                    f"Kan geen verbinding maken met {port}:\n{str(e)}\n\n"
                    "Tip: controleer of geen ander programma of tweede venster van PA7RWAssist deze poort al gebruikt."
                )
        else:
            self.wf_panel.on_radio_disconnected()
            self.stop_wsjt_tx()
            self.stop_decoder_tx()
            if self.manual_tx_active:
                self.send_cmd(b'\x1C\x00', b'\x00')
                self.manual_tx_active = False
            self.send_cmd(b'\x27\x11', b'\x00')
            self.close_connection()

    def close_connection(self):
        """Sluit de poort en zet het scherm op 'niet verbonden' (alleen vanuit de hoofdthread)."""
        self.conn_stop.set()
        self.is_connected = False
        self.current_mode = ""
        self.manual_tx_active = False
        self.set_tx_indicator("offline")
        time.sleep(0.08)
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.file_menu.entryconfig(0, label="Verbinden")
        self.update_window_title()
        self.show_transmit_off()
        self.lbl_current_freq.config(text="00.000.000 Hz")
        self.lbl_current_mode.config(text="Huidige modus: ONBEKEND")
        self.lbl_smeter.config(text="S-Meter: S0")
        self.smeter_bar["value"] = 0
        self.lbl_tuner_status.config(text="Tuner: Niet verbonden | RF Power: --%")
        self.lbl_swr.config(text="SWR: Niet verbonden", foreground="gray")
        self.alc.reset()
        self.redraw_alc()
        self.btn_tuner_on.config(bg="SystemButtonFace", fg="black")
        self.btn_tuner_off.config(bg="SystemButtonFace", fg="black")

    def handle_connection_lost(self, stop_event, err_msg):
        """De seriële poort viel onverwacht weg, bijvoorbeeld door een losse USB-kabel."""
        if stop_event is not self.conn_stop or stop_event.is_set():
            return
        was_tx = self.is_tx_active or self.manual_tx_active
        self.wf_panel.on_radio_disconnected()
        self.close_connection()
        msg = f"De verbinding met de radio op {self.com_port} is weggevallen."
        if was_tx:
            msg += "\n\nLET OP: de radio was aan het zenden! Controleer de radio en stop het zenden daar zelf."
        msg += f"\n\nControleer de USB-kabel en kies daarna File > Verbinden.\n\n({err_msg})"
        messagebox.showerror("Verbinding verbroken", msg)

    def serial_reader_loop(self, stop_event):
        """Centrale CI-V lezer: routeert 27 00 scope-pakketten naar de waterfall en andere antwoorden naar send_cmd."""
        buf = bytearray()
        ser = self.ser
        while not stop_event.is_set():
            try:
                waiting = ser.in_waiting
                chunk = ser.read(waiting if waiting > 0 else 1)
            except Exception as e:
                if not stop_event.is_set():
                    self.post_ui(self.handle_connection_lost, stop_event, str(e))
                break
            if not chunk:
                continue

            buf.extend(chunk)
            while True:
                end_idx = buf.find(b'\xFD')
                if end_idx == -1:
                    break
                raw = bytes(buf[:end_idx + 1])
                del buf[:end_idx + 1]

                start_idx = raw.rfind(b'\xFE\xFE')
                if start_idx == -1:
                    continue
                frame = raw[start_idx:]
                if len(frame) < 6:
                    continue

                # Negeer echo van onze eigen uitgaande commando's
                if frame[3] == CONTROLLER_ADDRESS:
                    continue

                if frame[4] == 0x27 and len(frame) >= 7 and frame[5] == 0x00:
                    self.scope_frames.append(frame)
                else:
                    try:
                        self.civ_resp_queue.put_nowait(frame)
                    except queue.Full:
                        try:
                            self.civ_resp_queue.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            self.civ_resp_queue.put_nowait(frame)
                        except queue.Full:
                            pass

    def send_cmd(self, cmd, data=b''):
        if not self.is_connected or not self.ser or not self.ser.is_open:
            return None
        if self.swr_tripped and self.is_tx_command(cmd, data):
            return None
        stop_event = self.conn_stop
        frame = b'\xFE\xFE' + bytes([self.radio_address, CONTROLLER_ADDRESS]) + cmd + data + b'\xFD'
        with self.cmd_lock:
            while not self.civ_resp_queue.empty():
                try:
                    self.civ_resp_queue.get_nowait()
                except queue.Empty:
                    break
            try:
                with self.ser_lock:
                    self.ser.write(frame)
                if self.is_tx_command(cmd, data):
                    self.tx_started.set()
                if cmd == b'\x1C\x00' and data in (b'\x00', b'\x01'):
                    self.schedule_tx_indicator("tx" if data == b'\x01' else "rx")
            except serial.SerialTimeoutException:
                return None
            except Exception as e:
                self.post_ui(self.handle_connection_lost, stop_event, str(e))
                return None

            deadline = time.monotonic() + 0.25
            collected = b''
            while time.monotonic() < deadline:
                rem = max(0.005, deadline - time.monotonic())
                try:
                    resp = self.civ_resp_queue.get(timeout=min(0.05, rem))
                    collected += resp
                    if len(resp) >= 6 and (resp[4] == cmd[0] or resp[4] in (0xFB, 0xFA)):
                        return collected
                except queue.Empty:
                    if collected:
                        return collected
            return collected or None

    @staticmethod
    def is_tx_command(cmd, data):
        """True voor commando's die de zender starten: PTT aan, tunen en CW-tekst (behalve CW-stop)."""
        return (
            (cmd == b'\x1C\x00' and data == b'\x01')
            or (cmd == b'\x1C\x01' and data == b'\x02')
            or (cmd == b'\x17' and data != b'\xFF')
        )

    def tuner_on(self):
        self.send_cmd(b'\x1C\x01', b'\x01')

    def tuner_off(self):
        self.send_cmd(b'\x1C\x01', b'\x00')

    def start_tune(self):
        if self.swr_tripped:
            self.show_swr_locked_warning()
            return
        self.send_cmd(b'\x1C\x01', b'\x02')

    def trigger_swr_protection(self, swr_val):
        """Zet het vermogen op 0 en stop met zenden. Draait in de achtergrondthread, dus zonder Tkinter."""
        with self.swr_lock:
            self.tripped_swr_val = max(self.tripped_swr_val, swr_val) if self.swr_tripped else swr_val
            self.swr_tripped = True
            self.manual_tx_active = False
            self.send_cmd(b'\x14\x0A', b'\x00\x00')
            self.send_cmd(b'\x17', b'\xFF')
            self.send_cmd(b'\x1C\x00', b'\x00')
        self.post_ui(self.show_swr_trip)

    def show_swr_trip(self):
        if not self.swr_tripped or not self.is_connected:
            return
        self.show_transmit_off()
        self.pwr_var.set(0)
        self.lbl_pwr_val.config(text="0%")
        self.btn_reset_swr.config(state="normal")
        self.lbl_swr.config(
            text=f"ALARM SWR: {self.tripped_swr_val:.2f} (> {self.max_swr:.1f}) -> 0%!",
            foreground="red"
        )

    def reset_swr_trip(self):
        if not self.is_connected:
            messagebox.showwarning("Niet verbonden", "Maak eerst verbinding met de radio om het vermogen te herstellen.")
            return
        with self.swr_lock:
            self.swr_tripped = False
            self.tripped_swr_val = 0.0
            self.has_measured_swr = False
            self.current_swr_val = 1.0
            self.send_cmd(b'\x14\x0A', self.saved_rf_power_bcd)
        self.btn_reset_swr.config(state="disabled")
        self.lbl_swr.config(text="SWR: nog niet gemeten (Gereset)", foreground="green")

    def raw_to_smeter(self, raw_val):
        if raw_val <= 120:
            s_punt = round((raw_val / 120.0) * 9)
            return f"S{s_punt}"
        else:
            db_over = round(((raw_val - 120) / 121.0) * 60)
            return f"S9+{db_over}dB"

    def raw_to_swr(self, raw_val):
        if raw_val <= 48:
            return 1.0 + (raw_val / 48.0) * 0.5
        elif raw_val <= 80:
            return 1.5 + ((raw_val - 48) / 32.0) * 0.5
        elif raw_val <= 120:
            return 2.0 + ((raw_val - 80) / 40.0) * 1.0
        else:
            return 3.0 + ((raw_val - 120) / 30.0) * 1.0

    def select_band(self, freq_hz):
        self.freq_entry.delete(0, tk.END)
        self.freq_entry.insert(0, str(freq_hz))
        if not self.set_frequency():
            return
        huidige_modus = self.lbl_current_mode.cget("text")
        if "LSB" in huidige_modus or "USB" in huidige_modus:
            is_data = "-D" in huidige_modus
            is_60m = 5_000_000 <= freq_hz < 5_500_000
            # Digitale modi (zoals FT8) en de 60m-band gebruiken USB, ook onder 10 MHz
            if is_data:
                nieuwe_modus = "USB-D"
            elif freq_hz < 10_000_000 and not is_60m:
                nieuwe_modus = "LSB"
            else:
                nieuwe_modus = "USB"
            time.sleep(0.06)
            self.set_mode(nieuwe_modus)

    def draw_vfo_knob(self):
        import math
        self.vfo_canvas.delete("all")
        self.vfo_canvas.create_oval(3, 3, 57, 57, fill="#2b2b2b", outline="#555555", width=2)
        self.vfo_canvas.create_oval(8, 8, 52, 52, fill="#3c3f41", outline="#1e1e1e", width=1)
        cx, cy, r = 30, 30, 14
        rad = math.radians(self.vfo_angle)
        dx = cx + r * math.cos(rad)
        dy = cy + r * math.sin(rad)
        self.vfo_canvas.create_oval(dx - 4, dy - 4, dx + 4, dy + 4, fill="#d9d9d9", outline="#111111", width=1)

    def set_vfo_step(self, step_hz, label):
        self.vfo_step = step_hz
        self.lbl_vfo_step.config(text=f"VFO Stap: {label} (Scroll of sleep knop)")

    def step_vfo(self, direction):
        self.current_freq_hz = self.clamp_freq(self.current_freq_hz + direction * self.vfo_step)
        self.vfo_angle = (self.vfo_angle + direction * 18) % 360
        self.draw_vfo_knob()
        self.lbl_current_freq.config(text=f"{self.current_freq_hz / 1_000_000:.6f} MHz")
        self.freq_entry.delete(0, tk.END)
        self.freq_entry.insert(0, str(self.current_freq_hz))
        self.set_frequency()

    def on_vfo_wheel(self, event):
        direction = 1 if event.delta > 0 else -1
        self.step_vfo(direction)

    def on_vfo_drag(self, event):
        import math
        new_angle = math.degrees(math.atan2(event.y - 30, event.x - 30))
        diff = (new_angle - self.vfo_angle + 180) % 360 - 180
        if abs(diff) >= 12:
            direction = 1 if diff > 0 else -1
            self.vfo_angle = new_angle
            self.step_vfo(direction)

    def set_frequency(self):
        try:
            freq_hz = int(self.freq_entry.get())
        except ValueError:
            messagebox.showwarning("Invoerfout", "Voer een geldige frequentie in Hz in (bijv. 7074000).")
            return False
        if not self.is_freq_supported(freq_hz):
            ranges = " of ".join(f"{low / 1e6:g} - {high / 1e6:g}" for low, high in RADIO_MODELS[self.radio_model].ranges)
            messagebox.showwarning("Invoerfout", f"De {self.radio_model} werkt alleen op {ranges} MHz.")
            return False
        self.current_freq_hz = freq_hz
        self.send_freq(freq_hz)
        return True

    def send_freq(self, freq_hz):
        """Zet de frequentie op de radio, zonder Tkinter. Geeft True als de radio hem accepteert."""
        data = bytes.fromhex(f"{freq_hz:010d}")[::-1]
        response = self.send_cmd(b'\x05', data)
        if self.is_ack(response):
            return True
        was_refused = bool(response) and response.endswith(b'\xFA\xFD')
        if self.radio_model != "IC-9700" or not was_refused or self.is_tx_active:
            return False
        # De IC-9700 weigert een band die al op SUB staat: wissel dan MAIN en SUB om
        self.send_cmd(b'\x07', b'\xB0')
        if self.is_ack(self.send_cmd(b'\x05', data)):
            return True
        self.send_cmd(b'\x07', b'\xB0')
        return False

    def open_cw_terminal(self):
        if hasattr(self, "cw_win") and self.cw_win.win.winfo_exists():
            self.cw_win.win.lift()
        else:
            self.cw_win = CWTerminalWindow(self)
            self.update_logbook_labels()

    def open_rtty_terminal(self):
        if hasattr(self, "rtty_win") and self.rtty_win.win.winfo_exists():
            self.rtty_win.win.lift()
        else:
            self.rtty_win = RTTYTerminalWindow(self)
            self.update_logbook_labels()

    def open_psk31_terminal(self):
        if hasattr(self, "psk_win") and self.psk_win.win.winfo_exists():
            self.psk_win.win.lift()
        else:
            self.psk_win = PSK31TerminalWindow(self)
            self.update_logbook_labels()

    def start_psk31(self):
        """Zet de radio op USB-D en begin meteen met ontvangen."""
        self.set_mode("USB-D")
        self.open_psk31_terminal()
        if not self.psk_win.is_decoding:
            self.psk_win.toggle_decoder()

    def tune_psk31(self, freq_hz):
        self.freq_entry.delete(0, tk.END)
        self.freq_entry.insert(0, str(freq_hz))
        if self.set_frequency():
            time.sleep(0.06)
            self.set_mode("USB-D")

    def get_psk_level(self, default):
        levels = self.config_data["settings"].get("psk_tx_levels")
        level = levels.get(self.radio_model) if isinstance(levels, dict) else None
        return level if isinstance(level, int) and 1 <= level <= 100 else default

    def set_psk_level(self, level):
        """Het zendniveau hoort bij de geluidskaart van de radio en wordt dus per radio bewaard."""
        settings = self.config_data["settings"]
        if not isinstance(settings.get("psk_tx_levels"), dict):
            settings["psk_tx_levels"] = {}
        settings["psk_tx_levels"][self.radio_model] = level
        self.try_save_config(self.root)

    # --- ALC ---
    @property
    def alc_limit(self):
        limit = self.config_data["settings"].get("alc_limit")
        return limit if isinstance(limit, int) and 0 <= limit <= 100 else DEFAULT_LIMIT

    def set_alc_limit(self, limit):
        self.config_data["settings"]["alc_limit"] = limit
        self.try_save_config(self.root)
        for meter in self.get_alc_meters():
            meter.limit_var.set(str(limit))
        self.redraw_alc()

    def get_alc_meters(self):
        is_psk_open = hasattr(self, "psk_win") and self.psk_win.win.winfo_exists()
        return [self.alc_meter] + ([self.psk_win.alc_meter] if is_psk_open else [])

    def redraw_alc(self):
        for meter in self.get_alc_meters():
            meter.redraw()

    def show_tx_alc(self, stop_event, raw_alc):
        if not stop_event.is_set():
            self.alc.update(raw_to_pct(raw_alc))
            self.redraw_alc()

    def open_logbook(self):
        if hasattr(self, "logbook_win") and self.logbook_win.win.winfo_exists():
            self.logbook_win.win.lift()
            return
        try:
            self.logbook_win = LogbookWindow(self)
        except Exception as e:
            messagebox.showerror("Logbook", f"Kan het logbook niet openen:\n{e}")

    def set_mode(self, mode_name):
        if mode_name in MODES:
            self.send_mode(mode_name)
            if mode_name in ["RTTY", "RTTY-R"]:
                self.open_rtty_terminal()
            elif mode_name in ["CW", "CW-R"]:
                self.open_cw_terminal()

    def send_mode(self, mode_name):
        """Zet de modus op de radio, zonder Tkinter. Geeft True als de radio beide opdrachten accepteert."""
        res_mode = self.send_cmd(b'\x06', MODES[mode_name])
        time.sleep(0.06)
        data_mode = b'\x01\x01' if mode_name.endswith("-D") else b'\x00\x00'
        res_data = self.send_cmd(b'\x1A\x06', data_mode)
        return self.is_ack(res_mode) and self.is_ack(res_data)

    @staticmethod
    def is_ack(response):
        return bool(response) and response.endswith(b'\xFB\xFD')

    # --- Updates ---
    def check_for_update(self, is_manual=False):
        if self.update_busy:
            return
        self.update_busy = True

        def worker():
            try:
                update, error = updater.find_update(APP_VERSION), ""
            except updater.UpdateError as e:
                update, error = None, str(e)
            self.post_ui(self.handle_update_result, update, error, is_manual)
        threading.Thread(target=worker, daemon=True).start()

    def handle_update_result(self, update, error, is_manual):
        self.update_busy = False
        s = self.config_data["settings"]
        if update is None:
            if is_manual and error:
                messagebox.showwarning("Updates", error)
            elif is_manual:
                messagebox.showinfo("Updates", f"Je hebt de nieuwste versie ({APP_VERSION}).")
            return
        version = update["version"]
        if not is_manual and s.get("update_skipped") == version:
            return
        if not updater.is_exe():
            if messagebox.askyesno("Updates", f"Versie {version} is beschikbaar. De downloadpagina openen?"):
                webbrowser.open(updater.RELEASES_PAGE)
            return
        if not messagebox.askyesno(
            "Updates",
            f"Versie {version} is beschikbaar. Je gebruikt nu versie {APP_VERSION}.\n\n"
            "Nu bijwerken? Het programma start daarna opnieuw. Je instellingen en logbook blijven bewaard."
        ):
            s["update_skipped"] = version
            try:
                self.save_config()
            except OSError:
                pass
            return
        self.download_update(update)

    def download_update(self, update):
        self.update_busy = True
        cancelled = threading.Event()
        dlg = tk.Toplevel(self.root)
        dlg.title("Updates")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        label = ttk.Label(dlg, text=f"Versie {update['version']} downloaden...", width=44)
        label.pack(padx=14, pady=(14, 6))
        bar = ttk.Progressbar(dlg, maximum=100, length=300)
        bar.pack(padx=14)
        button = ttk.Button(dlg, text="Annuleren", command=cancelled.set)
        button.pack(pady=12)
        dlg.protocol("WM_DELETE_WINDOW", cancelled.set)

        def show_progress(percent):
            bar["value"] = percent
            if percent == 100:
                label.config(text="Nieuwe versie controleren...")
                button.config(state="disabled")

        def finish(new_path, error):
            self.update_busy = False
            dlg.destroy()
            if error:
                messagebox.showerror("Updates", error)
            elif new_path:
                self.install_update(new_path)

        def worker():
            new_path, error, shown = None, "", -1

            def on_progress(percent):
                nonlocal shown
                if percent != shown:
                    shown = percent
                    self.post_ui(show_progress, percent)
            try:
                new_path = updater.download_update(update, on_progress, cancelled.is_set)
            except updater.UpdateError as e:
                error = str(e)
            self.post_ui(finish, new_path, error)
        threading.Thread(target=worker, daemon=True).start()

    def install_update(self, new_path):
        reason = self.get_switch_blocker()
        while reason:
            if not messagebox.askretrycancel("Updates", f"De nieuwe versie staat klaar.\n\n{reason}"):
                return
            reason = self.get_switch_blocker()
        try:
            updater.install_update(new_path)
        except updater.UpdateError as e:
            messagebox.showerror("Updates", str(e))
            return
        self.on_app_close()
        updater.start_program()

    # --- Plaats van de andere programma's; die kan per computer verschillen ---
    def load_program_paths(self):
        saved = self.config_data["settings"].get("program_paths")
        self.program_paths = {**DIGITAL_PROGRAMS, **(saved if isinstance(saved, dict) else {})}
        varac.VARAC_DIR = os.path.dirname(self.program_paths["VarAC"])

    def locate_program(self, name):
        """Geeft het pad van het programma. Staat het niet op de bekende plaats, dan wijst de gebruiker het aan."""
        path = self.program_paths[name]
        if os.path.exists(path):
            return path
        if not messagebox.askokcancel(
            name, f"{name} is niet gevonden:\n{path}\n\nIs het wel geïnstalleerd? Klik dan op OK en wijs het programma aan."
        ):
            return None
        path = filedialog.askopenfilename(parent=self.root, title=f"Wijs {name} aan", filetypes=[("Programma", "*.exe")])
        if not path:
            return None
        settings = self.config_data["settings"]
        settings["program_paths"] = {**settings.get("program_paths", {}), name: os.path.normpath(path)}
        self.load_program_paths()
        try:
            self.save_config()
        except OSError as e:
            messagebox.showerror("Instelling niet opgeslagen", str(e))
        return self.program_paths[name]

    # --- WSJT-X, WSJT-Z, JS8Call en VarAC ---
    def start_digital_program(self, name):
        if not self.is_connected:
            messagebox.showwarning("Niet verbonden", f"Maak eerst verbinding met de radio en start daarna {name}.")
            return
        try:
            self.flrig_server.start()
        except OSError:
            messagebox.showerror(
                name,
                "De radiokoppeling kan niet starten, omdat een ander programma die al gebruikt.\n\n"
                "Sluit FLRig (en een eventueel tweede venster van PA7RWAssist) en probeer het opnieuw."
            )
            return
        if self.is_digital_running():
            messagebox.showinfo(
                name,
                "WSJT-X, WSJT-Z, JS8Call of VarAC is al actief. Ze kunnen niet tegelijk draaien, omdat ze dezelfde radio gebruiken.\n\n"
                f"Sluit het andere programma eerst als je {name} wilt starten."
            )
            return
        exe_path = self.locate_program(name)
        if not exe_path:
            return
        command, work_dir = [exe_path], os.path.dirname(os.path.dirname(exe_path))
        if name == "VarAC":
            if find_process("VarAC.exe") is not None:
                messagebox.showinfo(name, "VarAC draait al met andere instellingen. Sluit het eerst en klik dan opnieuw op VarAC.")
                return
            try:
                varac.ensure_profile(self.radio_model, varac.VARAC_DIR)
            except OSError as e:
                messagebox.showerror(name, f"Het instellingenbestand voor de {self.radio_model} kan niet worden gemaakt:\n{e}")
                return
            command, work_dir = [exe_path, varac.PROFILE_NAMES[self.radio_model]], varac.VARAC_DIR
        try:
            self.digital_process = subprocess.Popen(command, cwd=work_dir)
        except OSError as e:
            messagebox.showerror(name, f"Kan {exe_path} niet starten:\n{e}")
            return
        self.digital_name = name
        if name in CLOCK_PROGRAMS:
            self.check_jtsync()

    # --- Klok en JTSync ---
    def get_jtsync_mode(self):
        mode = self.config_data["settings"].get("jtsync_mode", "auto")
        return mode if mode in JTSYNC_MODES else "auto"

    def show_clock_offset(self, offset):
        """Toon de klokafwijking; bij een blijvend grote afwijking volgt één waarschuwing."""
        if offset is None:
            self.lbl_clock.config(text="Klok: niet te meten", foreground="gray")
            return
        size = abs(offset)
        text = f"{size:.2f}".replace(".", ",") + (" s achter" if offset > 0 else " s voor")
        color = "green" if size < WARN_OFFSET_S else "orange" if size < BAD_OFFSET_S else "red"
        self.lbl_clock.config(text=f"Klok: {text}", foreground=color)
        self.bad_clock_count = self.bad_clock_count + 1 if size >= BAD_OFFSET_S else 0
        # Pas bij de tweede slechte meting, zodat JTSync eerst de kans krijgt
        is_active = self.digital_process is not None and self.digital_process.poll() is None
        if self.bad_clock_count == 2 and is_active and self.digital_name in CLOCK_PROGRAMS:
            messagebox.showwarning(
                "Klok loopt niet gelijk",
                f"De klok van deze computer loopt {text}. WSJT en JS8Call werken dan slecht of helemaal niet.\n\n"
                "Controleer of JTSync draait, of zet de klok gelijk in de Windows-instellingen."
            )

    def run_jtsync_task(self, work, on_done):
        """Voer work() uit in de achtergrond; on_done(resultaat) of een foutmelding volgt in de hoofdthread."""
        def worker():
            try:
                result = work()
            except (TimeSyncError, OSError, subprocess.SubprocessError) as e:
                self.post_ui(self.finish_jtsync, str(e))
            else:
                self.post_ui(on_done, result)
        threading.Thread(target=worker, daemon=True).start()

    def finish_jtsync(self, err_msg=None):
        self.jtsync_busy = False
        if err_msg:
            self.jtsync_declined = True
            messagebox.showwarning("JTSync", f"{err_msg}\n\nDe klok wordt nu niet automatisch gelijkgezet.")

    def check_jtsync(self):
        """Zorg dat JTSync draait met de rechten om de klok te verzetten."""
        if self.get_jtsync_mode() == "off" or self.jtsync_busy or self.jtsync_declined:
            return
        self.jtsync_busy = True
        self.run_jtsync_task(lambda: (self.jtsync.get_state(), self.jtsync.has_task()), self.handle_jtsync_state)

    def handle_jtsync_state(self, result):
        state, has_task = result
        if state == JTSync.READY:
            self.finish_jtsync()
            return
        if state == JTSync.MISSING:
            self.finish_jtsync(f"JTSync is niet gevonden:\n{self.jtsync.exe_path}")
            return
        questions = []
        if state == JTSync.LIMITED:
            questions.append("JTSync draait al, maar zonder de rechten om de klok te verzetten. Het moet daarom opnieuw starten.")
        if not has_task:
            questions.append("JTSync heeft eenmalig toestemming nodig om de klok te mogen verzetten. Klik in het venster van Windows op 'Ja'.")
        if questions or self.get_jtsync_mode() == "ask":
            if not messagebox.askyesno("JTSync", "\n\n".join(questions + ["JTSync nu starten?"])):
                self.jtsync_declined = True
                self.finish_jtsync()
                return

        def start():
            if not has_task:
                self.jtsync.create_task()
            self.jtsync.start()
        self.run_jtsync_task(start, lambda _: self.finish_jtsync())

    def show_wsjt_qsos(self, calls):
        names = calls[0] if len(calls) == 1 else f"{len(calls)} QSO's"
        # Meer tegelijk is het inlezen van een ouder log, en dus geen verbinding van nu
        if len(calls) == 1:
            self.last_worked_call = calls[0]
        self.refresh_logbook(f"Automatisch toegevoegd: {names}")
        self.qrz_uploader.wake()

    # --- Logbooks ---
    @property
    def logbooks(self):
        return self.config_data["settings"]["logbooks"]

    @property
    def active_book(self):
        """Het logbook waarin nieuwe QSO's komen; de roepletters ervan gebruikt het hele programma."""
        return logbooks.find_book(self.logbooks, self.config_data["settings"]["active_logbook"])

    def get_import_router(self):
        return logbooks.ImportRouter(
            lambda: self.logbooks, lambda: self.config_data["settings"]["active_logbook"], open_logbook_db, varac.is_new_qso
        )

    def try_save_config(self, parent):
        try:
            self.save_config()
        except OSError as e:
            messagebox.showerror("Instelling niet opgeslagen", str(e), parent=parent)

    def add_logbook(self, station):
        book = logbooks.make_book(
            logbooks.make_id(station["callsign"], self.logbooks), station,
            self.active_book["qrz_auto_upload"], varac.utc_stamp()
        )
        self.logbooks.append(book)
        self.try_save_config(self.logbook_win.win)
        return book

    def activate_logbook(self, book, parent):
        """Gebruik vanaf nu de roepletters van dit logbook voor macro's, nieuwe QSO's en het dashboard."""
        if self.is_sending():
            messagebox.showwarning("Logbook", "De radio is aan het zenden. Stop eerst met zenden.", parent=parent)
            return
        self.config_data["settings"]["active_logbook"] = book["id"]
        self.config_data["station"] = {**self.config_data["station"], **book["station"]}
        self.last_worked_call = ""
        self.try_save_config(parent)
        self.update_window_title()
        self.update_logbook_labels()
        callsign = book["station"]["callsign"]
        messagebox.showinfo(
            "Logbook",
            f"Je werkt nu als {callsign}. Macro's, nieuwe QSO's en het dashboard gebruiken deze call.\n\n"
            f"Let op: zet in WSJT-X, WSJT-Z, JS8Call en VarAC zelf ook {callsign} en je locator. "
            "Hun QSO's komen in het logbook van de call die daar is ingesteld.", parent=parent
        )

    def update_logbook_labels(self):
        callsign = self.config_data["station"].get("callsign", "")
        for window in self.get_decoder_windows():
            window.win.title(f"{callsign} - {window.win.title().rpartition(' - ')[2]}")
        if hasattr(self, "logbook_win") and self.logbook_win.win.winfo_exists():
            self.logbook_win.show_book_state()

    # --- Ham4Life Dashboard ---
    def send_dashboard_status(self):
        """Meld elke 2 seconden de radiostatus; zonder verbinding niets, zodat het dashboard 'off air' toont."""
        self.root.after(dashboard.SEND_INTERVAL_MS, self.send_dashboard_status)
        s = self.config_data["settings"]
        if not s.get("dashboard_enabled") or not self.is_connected or not self.current_mode:
            return
        is_active = self.is_own_digital_running()
        mode = dashboard.get_mode(self.current_mode, self.current_freq_hz, self.digital_name if is_active else "")
        if mode == "DATA" and not is_active and hasattr(self, "psk_win") and self.psk_win.is_decoding:
            mode = "PSK31"
        message = dashboard.build_message(
            self.current_freq_hz, mode, self.config_data["station"], self.radio_model, self.last_worked_call
        )
        try:
            dashboard.send_message(message, s["dashboard_host"], s["dashboard_port"])
        except (OSError, ValueError):
            pass  # bijvoorbeeld geen netwerk; over 2 seconden volgt een nieuwe poging

    def get_radio_state(self):
        """Geeft (frequentie in Hz, modus); de modus is leeg als de radio niet is uitgelezen."""
        return self.current_freq_hz, self.current_mode

    def log_qso(self, record):
        """Zet een met de hand ingevoerde QSO in het logbook. Geeft False als hij er al in staat."""
        added = open_logbook_db(self.active_book["id"]).add_local([record], count_deleted=False)
        if added:
            self.last_worked_call = added[0]
            self.refresh_logbook(f"Gelogd: {added[0]}")
            self.qrz_uploader.wake()
        return bool(added)

    def accept_log_record(self, path, record):
        """Neem alleen QSO's vanaf het gekozen tijdstip over; draait in een achtergrondthread."""
        settings = self.config_data["settings"]
        key = "varac_log_since" if os.path.basename(path) == varac.LOG_NAME else "wsjt_log_since"
        return varac.is_new_qso(record, settings.get(key, ""))

    def find_import_logs(self):
        return find_digital_logs() if self.config_data["settings"].get("log_import", True) else []

    def refresh_logbook(self, status):
        if hasattr(self, "logbook_win") and self.logbook_win.win.winfo_exists():
            self.logbook_win.show_external_change(status)

    @staticmethod
    def is_qrz_upload_enabled(book):
        return bool(book["qrz_auto_upload"])

    def set_qrz_upload(self, book, enabled):
        book["qrz_auto_upload"] = bool(enabled)
        self.try_save_config(self.root)
        self.qrz_uploader.wake()

    def show_qrz_upload_error(self, text):
        self.refresh_logbook("Verzenden naar QRZ.com uitgesteld")
        messagebox.showwarning(
            "QRZ.com",
            f"Nieuwe QSO's kunnen nu niet naar QRZ.com:\n\n{text}\n\n"
            "Ze staan veilig in het logbook. Het programma probeert het elke 5 minuten opnieuw."
        )

    def show_wsjt_log_error(self, text):
        messagebox.showwarning("Automatisch loggen", f"Dit log kan niet in het logbook worden overgenomen:\n{text}")

    def is_own_digital_running(self):
        return self.digital_process is not None and self.digital_process.poll() is None

    def is_digital_running(self):
        if self.is_own_digital_running():
            return True
        # Ook een programma dat buiten PA7RWAssist om is gestart meetellen
        try:
            if find_process(*DIGITAL_EXE_NAMES) is not None:
                return True
            # VarAC met andere instellingen gebruikt een andere radio en telt dus niet mee
            return varac.is_profile_running()
        except (OSError, subprocess.SubprocessError):
            return False

    # Radiobesturing voor FlrigServer. Draait in achtergrondthreads, dus zonder Tkinter.
    @property
    def rig_modes(self):
        # FM-D alleen voor radio's met 2 m en hoger; de lijst van de IC-7300's blijft zoals hij getest is
        return tuple(name for name in MODES if name != "FM-D" or self.is_freq_supported(145_000_000))

    def rig_query(self, cmd, count):
        for _ in range(2):
            if not self.is_connected:
                raise RigError("De radio is niet verbonden met PA7RWAssist")
            data = self.query_bytes(cmd, count)
            if data:
                return data
        raise RigError("De radio antwoordt niet")

    def rig_get_freq(self):
        try:
            return int(self.rig_query(b'\x03', 5)[::-1].hex())
        except ValueError:
            raise RigError("Onleesbare frequentie van de radio") from None

    def rig_set_freq(self, freq_hz):
        if not self.send_freq(freq_hz):
            raise RigError("De radio accepteert de frequentie niet")

    def rig_get_mode(self):
        mode_name = REVERSE_MODES.get(self.rig_query(b'\x04', 1)[0], "USB")
        if mode_name not in MODES:
            return "FM"  # WFM, DV en DD zijn onbekend bij de andere programma's
        if f"{mode_name}-D" in self.rig_modes and self.rig_query(b'\x1A\x06', 1) == b'\x01':
            mode_name += "-D"
        return mode_name

    def rig_set_mode(self, mode_name):
        if not self.send_mode(mode_name):
            raise RigError("De radio accepteert de modus niet")

    def rig_get_ptt(self):
        return self.rig_query(b'\x1C\x00', 1) == b'\x01'

    def rig_set_ptt(self, enabled):
        if enabled:
            # Met swr_lock kan een SWR-alarm niet tussen de controle en het zenden vallen
            with self.swr_lock:
                if self.swr_tripped:
                    raise RigError("SWR-beveiliging actief: reset die eerst in PA7RWAssist")
                accepted = self.is_ack(self.send_cmd(b'\x1C\x00', b'\x01'))
        else:
            accepted = any(self.is_ack(self.send_cmd(b'\x1C\x00', b'\x00')) for _ in range(3))
        if not accepted:
            raise RigError("De radio bevestigt het zendcommando niet")

    def rig_tune(self):
        if not self.has_tuner:
            return
        with self.swr_lock:
            if self.swr_tripped:
                raise RigError("SWR-beveiliging actief: reset die eerst in PA7RWAssist")
            if not self.is_ack(self.send_cmd(b'\x1C\x01', b'\x02')):
                raise RigError("De radio start de tuner niet")

    def stop_decoder_tx(self):
        """Zet de zender uit als het RTTY- of PSK31-venster zendt; daarna kan de verbinding dicht."""
        for name in ("rtty_win", "psk_win"):
            window = getattr(self, name, None)
            if window is not None and window.is_transmitting:
                window.stop_tx_flag = True
                self.send_cmd(b'\x1C\x00', b'\x00')

    def stop_wsjt_tx(self):
        """Zet de zender uit als WSJT aan het zenden is, vóór het verbreken van de verbinding."""
        if self.flrig_server.tx_owner is not None:
            self.send_cmd(b'\x1C\x00', b'\x00')

    def on_app_close(self):
        self.stop_audio_monitor()
        if self.is_connected:
            try:
                self.send_cmd(b'\x27\x11', b'\x00')
                if self.manual_tx_active:
                    self.send_cmd(b'\x1C\x00', b'\x00')
                self.stop_wsjt_tx()
                self.stop_decoder_tx()
            except Exception:
                pass
        self.flrig_server.stop()
        self.wsjt_log_watcher.stop()
        self.qrz_uploader.stop()
        self.clock_monitor.stop()
        self.conn_stop.set()
        self.is_connected = False
        self.wf_panel.on_close()
        if hasattr(self, "cw_win") and self.cw_win.win.winfo_exists():
            try:
                self.cw_win.on_close()
            except Exception:
                pass
        if hasattr(self, "rtty_win") and self.rtty_win.win.winfo_exists():
            try:
                self.rtty_win.on_close()
            except Exception:
                pass
        if hasattr(self, "psk_win") and self.psk_win.win.winfo_exists():
            self.psk_win.on_close()
        if hasattr(self, "logbook_win") and self.logbook_win.win.winfo_exists():
            self.logbook_win.on_close()
        time.sleep(0.08)
        if self.ser and self.ser.is_open:
            try:
                self.ser.close()
            except Exception:
                pass
        self.root.destroy()

    def query_bytes(self, cmd, count):
        """Vraag een waarde op en geef de databytes na het commando terug, of None zonder geldig antwoord."""
        res = self.send_cmd(cmd)
        if not res:
            return None
        header = b'\xFE\xFE' + bytes([CONTROLLER_ADDRESS, self.radio_address]) + cmd
        idx = res.find(header)
        start = idx + len(header)
        if idx == -1 or len(res) < start + count + 1:
            return None
        return res[start:start + count]

    def query_bcd(self, cmd):
        data = self.query_bytes(cmd, 2)
        try:
            return int(data.hex()) if data else None
        except ValueError:
            return None

    def query_status(self, stop_event):
        """Lees de radio uit (achtergrondthread). Het scherm wordt via post_ui bijgewerkt."""
        ptt = self.query_bytes(b'\x1C\x00', 1)
        is_tx = self.manual_tx_active or ptt == b'\x01'

        raw_swr = self.query_bcd(b'\x15\x12')
        if raw_swr is not None and (is_tx or raw_swr > 0):
            is_tx = True
            swr_val = self.raw_to_swr(raw_swr)
            self.current_swr_val = swr_val
            self.has_measured_swr = True
            if swr_val > self.max_swr:
                self.trigger_swr_protection(swr_val)
                return True
            self.post_ui(self.show_tx_swr, stop_event, swr_val)

        if is_tx:
            raw_alc = self.query_bcd(b'\x15\x13')
            if raw_alc is not None:
                self.post_ui(self.show_tx_alc, stop_event, raw_alc)
            if ptt is not None:
                self.post_ui(self.mark_radio_answered, stop_event)
            self.post_ui(self.show_polled_tx_state, stop_event, "tx")
            return True

        status = {}
        with self.swr_lock:
            pwr = self.query_bytes(b'\x14\x0A', 2)
            try:
                raw_pwr = int(pwr.hex()) if pwr else None
            except ValueError:
                raw_pwr = None
            if raw_pwr:
                if self.swr_tripped:
                    # Vermogen hoort op 0 te blijven tot de gebruiker zelf reset
                    self.send_cmd(b'\x14\x0A', b'\x00\x00')
                    raw_pwr = 0
                else:
                    self.saved_rf_power_bcd = pwr
        status["power"] = raw_pwr
        status["tuner"] = self.query_bytes(b'\x1C\x01', 1) if self.has_tuner else None
        status["freq"] = self.query_bytes(b'\x03', 5)
        status["mode"] = self.query_bytes(b'\x04', 1)
        status["data_mode"] = self.query_bytes(b'\x1A\x06', 1)
        status["smeter"] = self.query_bcd(b'\x15\x02')
        self.post_ui(self.show_rx_status, stop_event, status)
        return False

    def mark_radio_answered(self, stop_event):
        if not stop_event.is_set():
            self.radio_answered = True

    def show_polled_tx_state(self, stop_event, state):
        if not stop_event.is_set():
            self.set_tx_indicator(state)

    def show_tx_swr(self, stop_event, swr_val):
        if stop_event.is_set() or self.swr_tripped:
            return
        kleur = "orange" if swr_val > 2.0 else "green"
        self.lbl_swr.config(text=f"SWR: {swr_val:.2f} (TX)", foreground=kleur)

    def show_rx_status(self, stop_event, status):
        if stop_event.is_set():
            return
        if status["freq"]:
            self.radio_answered = True
        if not self.manual_tx_active:
            self.set_tx_indicator("rx")
        self.alc.stop()

        pwr_pct = "--"
        if status["power"] is not None:
            pwr_pct = round((status["power"] / 255) * 100)
            if not self.user_dragging_slider:
                self.pwr_var.set(pwr_pct)
                self.lbl_pwr_val.config(text=f"{pwr_pct}%")

        tuner = status["tuner"]
        tuner_txt = {0x00: "UIT", 0x01: "AAN", 0x02: "BEZIG MET TUNEN..."}.get(tuner[0] if tuner else None, "Onbekend")
        if not self.has_tuner:
            tuner_txt = "geen"
        self.lbl_tuner_status.config(text=f"Tuner: {tuner_txt} | RF Power: {pwr_pct}%")
        self.btn_tuner_on.config(bg="SystemButtonFace", fg="black")
        self.btn_tuner_off.config(bg="SystemButtonFace", fg="black")
        if tuner_txt in ["AAN", "BEZIG MET TUNEN..."]:
            self.btn_tuner_on.config(bg="#28a745", fg="white", activebackground="#218838")
        elif tuner_txt == "UIT":
            self.btn_tuner_off.config(bg="#dc3545", fg="white", activebackground="#c82333")

        if self.swr_tripped:
            self.show_swr_trip()
        elif self.has_measured_swr:
            kleur = "orange" if self.current_swr_val > 2.0 else "green"
            self.lbl_swr.config(text=f"SWR: {self.current_swr_val:.2f} (RX)", foreground=kleur)
        else:
            self.lbl_swr.config(text="SWR: nog niet gemeten", foreground="green")

        if status["freq"]:
            try:
                self.current_freq_hz = int(status["freq"][::-1].hex())
                self.lbl_current_freq.config(text=f"{self.current_freq_hz / 1_000_000:.6f} MHz")
            except ValueError:
                pass

        if status["mode"]:
            mode_byte = status["mode"][0]
            mode_name = REVERSE_MODES.get(mode_byte, f"Onbekend ({hex(mode_byte)})")
            if status["data_mode"] == b'\x01' and mode_name in ["LSB", "USB", "AM", "FM"]:
                mode_name += "-D"
            self.current_mode = mode_name
            self.lbl_current_mode.config(text=f"Huidige modus: {mode_name}")

        if status["smeter"] is not None:
            self.lbl_smeter.config(text=f"S-Meter: {self.raw_to_smeter(status['smeter'])}")
            self.smeter_bar["value"] = min(241, status["smeter"])
        self.redraw_alc()

    def update_loop(self, stop_event):
        while not stop_event.is_set():
            is_tx = self.query_status(stop_event)
            # Tijdens RX rustig uitlezen, maar direct doorgaan zodra het programma zelf gaat zenden
            deadline = time.monotonic() + (0.1 if is_tx else 1.0)
            while time.monotonic() < deadline and not stop_event.wait(0.05):
                if self.tx_started.is_set():
                    self.tx_started.clear()
                    break


if __name__ == "__main__":
    if updater.SELF_TEST_ARG in sys.argv:
        # Alle onderdelen zijn nu geladen; controleer nog of het scherm en het geluid werken
        tk.Tk().destroy()
        sd.query_devices()
        sys.exit(0)
    if updater.is_exe():
        # Anders zoeken WSJT, JS8Call en VarAC hun DLL's in de map van dit programma
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    root = tk.Tk()
    app = RadioControlApp(root)
    if not app.is_cancelled:
        root.mainloop()
