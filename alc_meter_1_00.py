"""ALC-balk van 0 tot 100 met een instelbare grens; staat in het hoofdscherm en in het PSK31-venster."""
import time
import tkinter as tk
from tkinter import ttk

RAW_MAX = 120           # Icom: 0000 = minimaal, 0120 = maximaal
PEAK_HOLD_S = 2.0
DEFAULT_LIMIT = 30
HEIGHT = 14


def raw_to_pct(raw):
    return max(0, min(100, round(raw * 100 / RAW_MAX)))


class AlcState:
    """Onthoudt de laatste meting en de hoogste waarde van de afgelopen twee seconden."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.value = None  # None: er wordt niet gezonden
        self.recent = []
        self.peak = None

    def update(self, pct):
        now = time.monotonic()
        if self.value is None:
            self.recent = []
        self.value = pct
        self.recent = [(when, old) for when, old in self.recent if now - when < PEAK_HOLD_S] + [(now, pct)]
        self.peak = max(old for _, old in self.recent)

    def stop(self):
        self.value = None


class AlcMeter:
    def __init__(self, parent, app):
        self.app = app
        self.drawn = None
        self.frame = ttk.Frame(parent)
        ttk.Label(self.frame, text="ALC:", font=("Arial", 9, "bold")).pack(side="left", padx=2)
        self.limit_var = tk.StringVar(value=str(app.alc_limit))
        limit_box = ttk.Spinbox(
            self.frame, from_=0, to=100, increment=5, width=4, textvariable=self.limit_var, command=self.on_limit_change
        )
        limit_box.pack(side="right", padx=2)
        limit_box.bind("<Return>", self.on_limit_change)
        limit_box.bind("<FocusOut>", self.on_limit_change)
        ttk.Label(self.frame, text="Grens:").pack(side="right")
        self.lbl_value = ttk.Label(self.frame, width=15, font=("Arial", 9, "bold"))
        self.lbl_value.pack(side="right", padx=4)
        self.canvas = tk.Canvas(self.frame, height=HEIGHT, width=100, bg="#e5e7eb", highlightthickness=1, highlightbackground="#9ca3af")
        self.canvas.pack(side="left", fill="x", expand=True, padx=4)
        self.canvas.bind("<Configure>", lambda _: self.redraw(force=True))
        self.redraw()

    def on_limit_change(self, _=None):
        try:
            limit = max(0, min(100, int(self.limit_var.get())))
        except ValueError:
            limit = self.app.alc_limit
        self.limit_var.set(str(limit))
        if limit != self.app.alc_limit:
            self.app.set_alc_limit(limit)

    def redraw(self, force=False):
        state, limit = self.app.alc, self.app.alc_limit
        # Bij spraak en CW hoort de ALC wél uit te slaan; de grens telt alleen voor de datamodi
        is_data = self.app.current_mode.endswith("-D")
        look = (state.value, state.peak, limit, is_data)
        if look == self.drawn and not force:
            return
        self.drawn = look
        value, peak = state.value, state.peak
        level = peak if value is not None else 0
        color = "#2563eb" if not is_data else "#16a34a" if level <= limit else "#dc2626"
        width = self.canvas.winfo_width() - 2
        self.canvas.delete("all")
        for tick in range(10, 100, 10):
            self.canvas.create_line(1 + width * tick / 100, HEIGHT - 3, 1 + width * tick / 100, HEIGHT + 1, fill="#9ca3af")
        if value is not None:
            self.canvas.create_rectangle(1, 1, 1 + width * value / 100, HEIGHT + 1, fill=color, width=0)
            self.canvas.create_line(1 + width * peak / 100, 0, 1 + width * peak / 100, HEIGHT + 2, fill=color, width=2)
        if is_data:
            self.canvas.create_line(1 + width * limit / 100, 0, 1 + width * limit / 100, HEIGHT + 2, fill="black", width=2)
        if value is not None:
            self.lbl_value.config(text=f"{value} (piek {peak})", foreground=color)
        else:
            self.lbl_value.config(text="--" if peak is None else f"laatst {peak}", foreground="gray")
