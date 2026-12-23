"""Neemt nieuwe QSO's uit de logbestanden van WSJT-X, WSJT-Z en andere programma's over in ons logbook (alleen lezen)."""
import glob
import os
import threading

from logbook_1_04 import parse_adif

CHECK_INTERVAL_S = 3


def find_log_files():
    # Naast de standaardmap ook mappen van extra WSJT-configuraties, zoals 'WSJT-X - ForEW1'
    base = os.environ.get("LOCALAPPDATA", "")
    return glob.glob(os.path.join(glob.escape(base), "WSJT-*", "wsjtx_log.adi")) if base else []


class WsjtLogWatcher:
    """Controleert de logbestanden in een achtergrondthread.

    open_db() geeft een LogbookDB. on_added(roepnamen) en on_error(tekst) worden vanuit de
    achtergrondthread aangeroepen en mogen Tkinter dus niet rechtstreeks gebruiken.
    accept(pad, record) bepaalt welke QSO's meedoen.
    """

    def __init__(self, open_db, on_added, on_error, find_files=find_log_files, accept=lambda path, record: True):
        self.open_db = open_db
        self.on_added = on_added
        self.on_error = on_error
        self.find_files = find_files
        self.accept = accept
        self.stop_event = threading.Event()
        self.seen = {}
        self.error_reported = False

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stop_event.set()

    def run(self):
        while not self.stop_event.is_set():
            for path in self.find_files():
                try:
                    self.check_file(path)
                except Exception as e:
                    # Het bestand blijft 'niet gezien', dus de volgende ronde probeert het opnieuw
                    if not self.error_reported:
                        self.error_reported = True
                        self.on_error(f"{path}\n{e}")
            self.stop_event.wait(CHECK_INTERVAL_S)

    def check_file(self, path):
        info = os.stat(path)
        signature = (info.st_mtime_ns, info.st_size)
        if self.seen.get(path) == signature:
            return
        with open(path, "rb") as f:
            text = f.read().decode("utf-8", errors="replace")
        # parse_adif geeft alleen afgeronde QSO's; een half geschreven regel komt de volgende ronde mee
        records = [record for record in parse_adif(text) if self.accept(path, record)]
        added = self.open_db().add_local(records) if records else []
        self.seen[path] = signature
        if added:
            self.on_added(added)
