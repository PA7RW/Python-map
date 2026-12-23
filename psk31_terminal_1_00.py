"""PSK31-venster: klik een signaal aan in de waterval om het te lezen, en zend met tekst of macro's terug."""
import json
import os
import queue
import threading
import time
import tkinter as tk
import unicodedata
from collections import deque
from tkinter import messagebox, ttk

import numpy as np
import sounddevice as sd

import psk31_1_00 as psk31
from alc_meter_1_00 import AlcMeter
from flrig_server_1_02 import RigError
from qso_entry_1_02 import PSK_MODES, QSOEntryPanel
from rtty_terminal_1_03 import RTTYTerminalWindow, get_base_dir
from station_text_1_00 import update_macros
from waterfall_1_03 import build_colormap

# Er bestaat geen officiële lijst; dit zijn de gebruikelijke frequenties (USB, zoals op de radio)
PSK_FREQS = (
    ("160m", 1838000), ("80m", 3580000), ("40m", 7040000), ("30m", 10142000), ("20m", 14070000), ("17m", 18100000),
    ("15m", 21080000), ("12m", 24920000), ("10m", 28120000), ("6m", 50290000), ("2m", 144138000), ("70cm", 432088000),
)
DEFAULT_LEVEL = 20          # zacht beginnen: te hard zenden stoort andere stations
TUNE_LIMIT_S = 30
TX_LIMIT_S = 300
BLOCK = 512
FFT_SIZE = 4096
LINE_SAMPLES = 1024         # ongeveer 8 regels per seconde in de waterval
FREQ_LOW, FREQ_HIGH = 300, 2700
WF_WIDTH, WF_HEIGHT = 720, 90
SCALE_HEIGHT = 14
MACRO_FILE = "psk31_macros.json"
DEFAULT_MACROS = [
    ["F1 CQ", "\nCQ CQ CQ de {MYCALL} {MYCALL} {MYCALL} pse k\n"],
    ["F2 Rapport", "\n{CALL} de {MYCALL} ur RST 599 599 {NR} hw? {CALL} de {MYCALL} k\n"],
    ["F3 TU", "\n{CALL} tnx 73 de {MYCALL} QRZ?\n"],
    ["F4 MyCall", "de {MYCALL} {MYCALL} "],
    ["F5 HisCall", "{CALL} "],
    ["F6 QTH/Naam", "\n{CALL} de {MYCALL} name {NAME} {NAME} qth {QTH} {QTH} hw? {CALL} de {MYCALL} k\n"],
    ["F7 AGN?", "\nagn? agn? k\n"],
    ["F8 73 SK", "\n{CALL} de {MYCALL} tnx fer PSK31 QSO 73 73 sk\n"],
    ["F9 leeg", ""], ["F10 leeg", ""], ["F11 leeg", ""], ["F12 leeg", ""],
]


def to_ascii(text):
    """PSK31 kent alleen gewone tekens: 'é' wordt 'e'."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


class PSK31TerminalWindow(RTTYTerminalWindow):
    """Macro's, callveld en geluidskeuze werken hetzelfde als in het RTTY-venster en komen daar vandaan."""

    def __init__(self, app):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("PA7RWAssist PSK31")
        self.win.protocol("WM_DELETE_WINDOW", self.on_close)
        self.is_decoding = False
        self.is_transmitting = False
        self.is_tuning = False
        self.stop_tx_flag = False
        self.tx_queue = queue.Queue()
        self.demodulator = psk31.Demodulator(1500)
        self.tune_request = None
        self.wf_lines = deque(maxlen=20)
        self.last_was_cr = False

        self.contest_mode_var = tk.BooleanVar(value=False)
        self.serial_nr_var = tk.IntVar(value=1)
        self.dx_call_var = tk.StringVar()
        self.squelch_var = tk.DoubleVar(value=self.demodulator.squelch)
        self.afc_var = tk.BooleanVar(value=True)
        self.lock_tx_var = tk.BooleanVar(value=False)
        self.locked_tx_hz = 1500.0
        self.level_var = tk.IntVar()

        self.create_widgets()
        self.load_radio_choices()
        self.bind_function_keys()
        self.refresh_job = self.win.after(120, self.refresh)

    # --- Scherm ---
    def create_widgets(self):
        self.create_receive_frame()
        self.create_text_frame()
        self.create_send_frame()
        self.qso_panel = QSOEntryPanel(self.win, self.app, PSK_MODES, "599", call_var=self.dx_call_var)
        self.qso_panel.frame.pack(fill="x", padx=10, pady=(3, 8))

    def create_receive_frame(self):
        frame = ttk.LabelFrame(self.win, text=" Ontvangen: klik op een signaal in de waterval ", padding=6)
        frame.pack(fill="x", padx=10, pady=(6, 3))
        row = ttk.Frame(frame)
        row.pack(fill="x")
        self.btn_decode = tk.Button(
            row, text="Start PSK31", bg="#28a745", fg="white", width=12, font=("Arial", 9, "bold"), command=self.toggle_decoder
        )
        self.btn_decode.pack(side="left", padx=(0, 8))
        ttk.Label(row, text="Audio RX:").pack(side="left")
        self.rx_audio_combo = ttk.Combobox(row, width=28, state="readonly")
        self.rx_audio_combo.pack(side="left", padx=(4, 8))
        ttk.Label(row, text="Audio TX:").pack(side="left")
        self.tx_audio_combo = ttk.Combobox(row, width=28, state="readonly")
        self.tx_audio_combo.pack(side="left", padx=4)

        self.freq_row = ttk.Frame(frame)
        self.freq_row.pack(fill="x", pady=4)

        self.colormap = build_colormap("Klassiek")
        self.ppm_header = f"P6 {WF_WIDTH} {WF_HEIGHT} 255 ".encode()
        self.wf_rgb = np.full((WF_HEIGHT, WF_WIDTH, 3), self.colormap[0], dtype=np.uint8)
        self.wf_photo = tk.PhotoImage(width=WF_WIDTH, height=WF_HEIGHT)
        self.wf_canvas = tk.Canvas(
            frame, width=WF_WIDTH, height=WF_HEIGHT + SCALE_HEIGHT, bg="#101820", highlightthickness=0, cursor="crosshair"
        )
        self.wf_canvas.pack()
        self.wf_canvas.create_image(0, SCALE_HEIGHT, image=self.wf_photo, anchor="nw")
        for hz in range(500, FREQ_HIGH, 500):
            x = self.hz_to_x(hz)
            self.wf_canvas.create_line(x, SCALE_HEIGHT - 3, x, SCALE_HEIGHT, fill="#d1d5db")
            self.wf_canvas.create_text(x, 5, text=f"{hz} Hz", fill="#d1d5db", font=("Arial", 7))
        self.rx_marker = self.wf_canvas.create_rectangle(0, 0, 0, 0, outline="#00ff66", width=1)
        self.tx_marker = self.wf_canvas.create_line(0, 0, 0, 0, fill="#ff4444", width=2)
        self.wf_canvas.bind("<Button-1>", lambda event: self.tune_to(self.x_to_hz(event.x)))
        self.wf_canvas.bind("<MouseWheel>", lambda event: self.nudge(1 if event.delta > 0 else -1))

        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(4, 0))
        self.lbl_tuned = ttk.Label(row, width=34, font=("Arial", 9, "bold"))
        self.lbl_tuned.pack(side="left")
        ttk.Checkbutton(row, text="Signaal vasthouden (AFC)", variable=self.afc_var).pack(side="left", padx=6)
        ttk.Checkbutton(row, text="Zendtoon vastzetten", variable=self.lock_tx_var, command=self.on_lock_tx).pack(side="left", padx=6)

    def create_text_frame(self):
        frame = ttk.LabelFrame(self.win, text=" Tekst: klik op een call om hem over te nemen ", padding=6)
        frame.pack(fill="both", expand=True, padx=10, pady=3)
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(0, 4))
        ttk.Label(row, text="Squelch:").pack(side="left")
        ttk.Scale(row, from_=0.0, to=0.9, variable=self.squelch_var, length=130).pack(side="left", padx=5)
        ttk.Label(row, text="Kwaliteit:").pack(side="left", padx=(12, 2))
        self.quality_bar = ttk.Progressbar(row, length=130, maximum=100)
        self.quality_bar.pack(side="left", padx=4)
        ttk.Button(row, text="Wis tekst", command=lambda: self.txt_rx.delete("1.0", tk.END)).pack(side="right")
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True)
        self.txt_rx = tk.Text(
            body, height=9, width=60, bg="#101820", fg="#00ff66", font=("Consolas", 12, "bold"), wrap="word", cursor="hand2"
        )
        scrollbar = ttk.Scrollbar(body, command=self.txt_rx.yview)
        self.txt_rx.config(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.txt_rx.pack(side="left", fill="both", expand=True)
        self.txt_rx.tag_configure("rx_text", foreground="#00ff66")
        self.txt_rx.tag_configure("tx_text", foreground="#ff6b6b")
        self.txt_rx.tag_configure("picked_call", background="#005a9e", foreground="white")
        self.txt_rx.bind("<ButtonRelease-1>", self.on_rx_click)

    def create_send_frame(self):
        frame = ttk.LabelFrame(self.win, text=" Zenden ", padding=6)
        frame.pack(fill="x", padx=10, pady=3)
        row = ttk.Frame(frame)
        row.pack(fill="x")
        ttk.Label(row, text="Zendniveau:", font=("Arial", 9, "bold")).pack(side="left", padx=2)
        scale = ttk.Scale(row, from_=1, to=100, variable=self.level_var, length=150, command=self.on_level_move)
        scale.pack(side="left", padx=4)
        scale.bind("<ButtonRelease-1>", self.save_level)
        self.lbl_level = ttk.Label(row, width=5, font=("Arial", 9, "bold"))
        self.lbl_level.pack(side="left")
        self.btn_tune = tk.Button(row, text="Afregelen", width=14, command=self.toggle_tune)
        self.btn_tune.pack(side="left", padx=4)
        self.lbl_tx_status = ttk.Label(row, font=("Arial", 9, "bold"))
        self.lbl_tx_status.pack(side="left", padx=6)
        self.alc_meter = AlcMeter(frame, self.app)
        self.alc_meter.frame.pack(fill="x", pady=(5, 2))

        row = ttk.Frame(frame)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="Tegenstation:", font=("Arial", 9, "bold")).pack(side="left")
        ttk.Entry(row, width=12, font=("Consolas", 11, "bold"), textvariable=self.dx_call_var).pack(side="left", padx=4)
        self.dx_call_var.trace_add("write", lambda *_: self.update_f1_button())
        ttk.Button(row, text="Wis", width=5, command=self.clear_callsign).pack(side="left")
        ttk.Checkbutton(
            row, text="Contest, volgnr:", variable=self.contest_mode_var, command=self.toggle_contest_state
        ).pack(side="left", padx=(10, 2))
        self.nr_spin = ttk.Spinbox(row, from_=1, to=9999, width=5, textvariable=self.serial_nr_var, state="disabled")
        self.nr_spin.pack(side="left")
        tk.Button(
            row, text="STOP TX!", bg="#dc3545", fg="white", font=("Arial", 9, "bold"), command=self.stop_tx
        ).pack(side="right")
        ttk.Button(row, text="Macro's bewerken", command=self.edit_macros_dialog).pack(side="right", padx=6)

        self.macro_frame = ttk.Frame(frame)
        self.macro_frame.pack(fill="x")
        self.macros = self.load_macros()
        self.macro_buttons = []
        self.rebuild_macro_buttons()

        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(4, 0))
        self.tx_entry = ttk.Entry(row, font=("Consolas", 11))
        self.tx_entry.pack(side="left", fill="x", expand=True, padx=(2, 5))
        self.tx_entry.bind("<Return>", lambda _: self.send_from_entry())
        ttk.Button(row, text="Zend (Enter)", command=self.send_from_entry).pack(side="right")

    def load_radio_choices(self):
        """Alles wat per radio verschilt: geluidskaarten, zendniveau en frequenties."""
        self.refresh_audio_devices()
        level = self.app.get_psk_level(DEFAULT_LEVEL)
        self.level_var.set(level)
        self.on_level_move(level)
        for button in self.freq_row.winfo_children():
            button.destroy()
        for name, freq_hz in PSK_FREQS:
            if self.app.is_freq_supported(freq_hz):
                ttk.Button(
                    self.freq_row, text=name, width=5, command=lambda f=freq_hz: self.app.tune_psk31(f)
                ).pack(side="left", padx=1, expand=True, fill="x")

    def on_radio_changed(self):
        self.load_radio_choices()

    @staticmethod
    def hz_to_x(hz):
        return (hz - FREQ_LOW) * WF_WIDTH / (FREQ_HIGH - FREQ_LOW)

    @staticmethod
    def x_to_hz(x):
        return FREQ_LOW + x * (FREQ_HIGH - FREQ_LOW) / WF_WIDTH

    def refresh(self):
        """Werk waterval, meters en meldingen bij; de achtergrondthreads raken het scherm zelf niet aan."""
        self.refresh_job = self.win.after(120, self.refresh)
        demodulator = self.demodulator
        demodulator.squelch = self.squelch_var.get()
        demodulator.use_afc = self.afc_var.get()
        if self.wf_lines:
            lines = [self.wf_lines.popleft() for _ in range(len(self.wf_lines))]
            fresh = self.colormap[np.array(lines[::-1])]
            self.wf_rgb = np.concatenate([fresh, self.wf_rgb])[:WF_HEIGHT]
            self.wf_photo.configure(data=self.ppm_header + self.wf_rgb.tobytes())
        bottom = SCALE_HEIGHT + WF_HEIGHT
        rx_hz, tx_hz = demodulator.freq_hz, self.get_tx_hz()
        self.wf_canvas.coords(self.rx_marker, self.hz_to_x(rx_hz - 20), SCALE_HEIGHT, self.hz_to_x(rx_hz + 20), bottom - 1)
        self.wf_canvas.coords(self.tx_marker, self.hz_to_x(tx_hz), bottom - 10, self.hz_to_x(tx_hz), bottom)
        self.lbl_tuned.config(text=f"Ontvangst {rx_hz:.0f} Hz | Zenden {tx_hz:.0f} Hz")
        self.quality_bar["value"] = max(0, demodulator.quality) * 100 if self.is_decoding else 0
        self.show_tx_status()

    def show_tx_status(self):
        if self.is_transmitting:
            peak = self.app.alc.peak
            if self.app.alc.value is not None and peak > self.app.alc_limit:
                text, color = f"ALC {peak} is te hoog: schuif het zendniveau omlaag", "#dc2626"
            elif self.is_tuning:
                text, color = f"ZENDEN, hooguit {TUNE_LIMIT_S} s: houd de ALC laag met het zendniveau", "#dc2626"
            else:
                text, color = "ZENDEN...", "#dc2626"
        elif not self.app.is_connected:
            text, color = "Radio niet verbonden: alleen ontvangen", "gray"
        elif self.app.current_mode not in PSK_MODES:
            text, color = f"Radio staat op {self.app.current_mode or '?'}: klik op een band voor USB-D", "#c2410c"
        else:
            text, color = "Gereed", "green"
        if self.lbl_tx_status.cget("text") != text:
            self.lbl_tx_status.config(text=text, foreground=color)

    # --- Afstemmen ---
    def tune_to(self, hz):
        """Zoek het signaal bij deze toon en lees het; een vastgezette zendtoon blijft staan."""
        self.tune_request = (hz, True)
        if not self.is_decoding:
            self.demodulator.tune(hz)

    def nudge(self, step_hz):
        hz = max(FREQ_LOW, min(FREQ_HIGH, self.demodulator.freq_hz + step_hz))
        self.tune_request = (hz, False)
        if not self.is_decoding:
            self.demodulator.tune(hz)

    def on_lock_tx(self):
        self.locked_tx_hz = self.demodulator.freq_hz

    def get_tx_hz(self):
        return self.locked_tx_hz if self.lock_tx_var.get() else self.demodulator.freq_hz

    # --- Ontvangen ---
    def toggle_decoder(self):
        if self.is_decoding:
            self.is_decoding = False
            self.show_decoder_state()
            return
        if not self.rx_audio_combo.get():
            messagebox.showerror("PSK31", "Geen geluidsingang van de radio gevonden.", parent=self.win)
            return
        self.is_decoding = True
        self.show_decoder_state()
        self.tune_request = None
        device = int(self.rx_audio_combo.get().split(":")[0])
        threading.Thread(target=self.decode_worker, args=(device,), name="audio-in", daemon=True).start()

    def show_decoder_state(self):
        if self.is_decoding:
            self.btn_decode.config(text="Stop PSK31", bg="#dc3545")
        else:
            self.btn_decode.config(text="Start PSK31", bg="#28a745")

    def decode_worker(self, device):
        demodulator = self.demodulator
        recent = np.zeros(FFT_SIZE)
        window = np.hanning(FFT_SIZE)
        freqs = np.fft.rfftfreq(FFT_SIZE, 1 / psk31.RX_RATE)
        columns = np.array([self.x_to_hz(x) for x in range(WF_WIDTH)])
        waiting = 0
        try:
            with sd.InputStream(device=device, channels=1, samplerate=psk31.RX_RATE, blocksize=BLOCK) as stream:
                while self.is_decoding:
                    samples = stream.read(BLOCK)[0][:, 0].astype(float)
                    if self.is_transmitting:
                        continue
                    request, self.tune_request = self.tune_request, None
                    if request:
                        hz, search = request
                        demodulator.tune(demodulator.find_offset(hz) if search else hz)
                    text = demodulator.process(samples)
                    if text:
                        self.app.post_ui(self.append_rx_text, text)
                    recent = np.concatenate([recent[BLOCK:], samples])
                    waiting += BLOCK
                    if waiting >= LINE_SAMPLES:
                        waiting = 0
                        level = 20 * np.log10(np.abs(np.fft.rfft(recent * window)) + 1e-6)
                        line = np.interp(columns, freqs, level)
                        floor = np.median(line)
                        self.wf_lines.append(np.clip((line - floor + 5) * 255 / 45, 0, 255).astype(np.uint8))
        except Exception as e:
            if self.is_decoding:
                self.app.post_ui(self.handle_decode_error, str(e))

    def handle_decode_error(self, err_msg):
        if self.win.winfo_exists():
            self.is_decoding = False
            self.show_decoder_state()
            messagebox.showerror("PSK31", f"Het geluid van de radio kan niet worden gelezen:\n{err_msg}", parent=self.win)

    def append_rx_text(self, text):
        if not self.win.winfo_exists():
            return
        at_end = self.txt_rx.yview()[1] >= 0.99
        for char in text:
            if char == "\b":
                if self.txt_rx.get("end-2c") != "\n":
                    self.txt_rx.delete("end-2c")
            elif char == "\r" or (char == "\n" and not self.last_was_cr):
                self.txt_rx.insert(tk.END, "\n", "rx_text")
            elif char.isprintable():
                self.txt_rx.insert(tk.END, char, "rx_text")
            self.last_was_cr = char == "\r"
        if at_end:
            self.txt_rx.see(tk.END)

    def append_tx_text(self, text):
        """Eigen tekst komt altijd op een nieuwe regel."""
        text = " ".join(text.split())
        if text:
            prefix = "\n" if self.txt_rx.get("end-2c") not in ("", "\n") else ""
            self.txt_rx.insert(tk.END, f"{prefix}{text}\n", "tx_text")
            self.txt_rx.see(tk.END)

    # --- Macro's ---
    def load_macros(self):
        macros = []
        try:
            with open(os.path.join(get_base_dir(), MACRO_FILE), encoding="utf-8") as f:
                macros = update_macros([(str(label), str(text)) for label, text in json.load(f)[:12]])
        except (OSError, ValueError, TypeError):
            pass
        return macros + [list(macro) for macro in DEFAULT_MACROS[len(macros):]]

    def save_macros(self):
        with open(os.path.join(get_base_dir(), MACRO_FILE), "w", encoding="utf-8") as f:
            json.dump(self.macros, f, indent=2, ensure_ascii=False)

    def edit_macros_dialog(self):
        super().edit_macros_dialog()
        self.macro_dlg.title("PSK31-macro's bewerken (F1 - F12)")

    def send_rtty_text(self, text):
        """De macro's uit het RTTY-venster komen hier binnen."""
        self.send_text(text)

    # --- Zenden ---
    def on_level_move(self, value):
        # De zendthread leest dit gewone getal, want Tkinter mag daar niet worden gebruikt
        self.tx_level = float(value) / 100
        self.lbl_level.config(text=f"{round(float(value))}%")

    def save_level(self, _=None):
        self.app.set_psk_level(round(self.level_var.get()))

    def can_transmit(self):
        app = self.app
        if not app.is_connected:
            reason = f"Maak eerst verbinding met de {app.radio_model} in het hoofdscherm."
        elif app.swr_tripped:
            app.show_swr_locked_warning()
            return False
        elif app.current_mode not in PSK_MODES:
            reason = f"De radio staat op {app.current_mode or 'een onbekende modus'}. Zet hem eerst op USB-D, bijvoorbeeld met een bandknop."
        elif app.manual_tx_active or app.is_tx_active:
            reason = "De radio is al aan het zenden."
        elif app.is_own_digital_running():
            reason = "WSJT-X, WSJT-Z, JS8Call of VarAC gebruikt de radio nog. Sluit dat programma eerst."
        elif not self.tx_audio_combo.get():
            reason = "Geen geluidsuitgang naar de radio gevonden."
        else:
            return True
        messagebox.showwarning("PSK31", reason, parent=self.win)
        return False

    def send_text(self, text):
        """Zend tekst; tijdens het zenden komt nieuwe tekst er achteraan."""
        if self.is_tuning or not (self.is_transmitting or self.can_transmit()):
            return False
        self.append_tx_text(text)
        self.tx_queue.put(to_ascii(text))
        if not self.is_transmitting:
            self.start_tx()
        return True

    def send_from_entry(self):
        text = self.tx_entry.get().strip()
        if text and self.send_text(text + " "):
            self.tx_entry.delete(0, tk.END)

    def toggle_tune(self):
        if self.is_tuning:
            self.is_tuning = False  # de zendthread rondt netjes af
        elif not self.is_transmitting and self.can_transmit():
            self.is_tuning = True
            self.btn_tune.config(text="Stop afregelen", bg="#dc3545", fg="white")
            self.start_tx()

    def start_tx(self):
        self.is_transmitting = True
        self.stop_tx_flag = False
        device = int(self.tx_audio_combo.get().split(":")[0])
        threading.Thread(target=self.tx_worker, args=(device, self.get_tx_hz()), daemon=True).start()

    def get_tx_bits(self):
        yield from [0] * psk31.PREAMBLE_BITS
        started = time.monotonic()
        while self.is_tuning and time.monotonic() - started < TUNE_LIMIT_S:
            yield 0
        while True:
            try:
                text = self.tx_queue.get_nowait()
            except queue.Empty:
                break
            yield from psk31.text_to_bits(text)
        yield from [1] * psk31.POSTAMBLE_BITS
        yield None

    def tx_worker(self, device, freq_hz):
        app, error = self.app, ""
        modulator = psk31.Modulator(freq_hz)
        try:
            # Eerst het geluid openen: lukt dat niet, dan gaat de zender ook niet aan
            with sd.OutputStream(device=device, channels=1, samplerate=psk31.TX_RATE, dtype="float32") as stream:
                app.rig_set_ptt(True)
                started = time.monotonic()
                for bit in self.get_tx_bits():
                    if time.monotonic() - started > TX_LIMIT_S:
                        error = f"Het zenden is na {TX_LIMIT_S // 60} minuten gestopt."
                        break
                    if self.stop_tx_flag or app.swr_tripped or not app.is_connected:
                        stream.abort()
                        break
                    stream.write((self.tx_level * modulator.next_symbol(bit)).reshape(-1, 1))
        except RigError as e:
            error = str(e)
        except Exception as e:
            error = f"Het geluid kan niet naar de radio worden gestuurd:\n{e}"
        finally:
            if app.is_connected:
                try:
                    app.rig_set_ptt(False)
                except RigError:
                    error = "LET OP: de radio bevestigt niet dat het zenden is gestopt. Controleer de radio zelf."
            app.post_ui(self.finish_tx, error)

    def finish_tx(self, error):
        was_stopped = bool(error) or self.stop_tx_flag or self.app.swr_tripped or not self.app.is_connected
        self.is_transmitting = self.is_tuning = False
        if was_stopped:
            self.clear_tx_queue()
        if not self.win.winfo_exists():
            return
        self.btn_tune.config(text="Afregelen", bg="SystemButtonFace", fg="black")
        if error:
            messagebox.showwarning("PSK31", error, parent=self.win)
        elif not self.tx_queue.empty():
            self.start_tx()  # tekst die net na het laatste teken nog is ingetypt

    def clear_tx_queue(self):
        while True:
            try:
                self.tx_queue.get_nowait()
            except queue.Empty:
                return

    def stop_tx(self):
        """Stop direct, ook als de zendthread nog bezig is met geluid."""
        self.clear_tx_queue()
        self.stop_tx_flag = True
        if self.is_transmitting and self.app.is_connected:
            self.app.send_cmd(b'\x1C\x00', b'\x00')

    def on_close(self):
        self.is_decoding = False
        self.stop_tx()
        self.win.after_cancel(self.refresh_job)
        self.win.destroy()
