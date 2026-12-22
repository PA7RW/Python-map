"""Stuurt QSO's die alleen in ons eigen logbook staan automatisch naar QRZ.com."""
import threading

import logbook_1_02 as logbook

RETRY_INTERVAL_S = 300


def build_adif(record, station_callsign):
    """Maak één ADIF-regel; lege velden vallen weg en lengtes tellen in UTF-8-bytes."""
    fields = {name: str(value).strip() for name, value in record.items()}
    if not fields.get("station_callsign"):
        fields["station_callsign"] = station_callsign
    return "".join(
        f"<{name}:{len(value.encode('utf-8'))}>{value}" for name, value in fields.items() if value
    ) + "<eor>"


class QrzUploader:
    """Verwerkt wachtende QSO's in een achtergrondthread.

    is_enabled() en get_callsign() lezen de instellingen. on_change(tekst) en on_error(tekst) worden vanuit
    de achtergrondthread aangeroepen en mogen Tkinter dus niet rechtstreeks gebruiken.
    """

    def __init__(self, is_enabled, get_callsign, on_change, on_error):
        self.is_enabled = is_enabled
        self.get_callsign = get_callsign
        self.on_change = on_change
        self.on_error = on_error
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.last_error = None

    def start(self):
        self.wake_event.set()
        threading.Thread(target=self.run, daemon=True).start()

    def wake(self):
        """Verwerk nu meteen, bijvoorbeeld na een nieuwe QSO of een nieuwe API-sleutel."""
        self.wake_event.set()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()

    def run(self):
        while True:
            self.wake_event.wait(RETRY_INTERVAL_S)
            self.wake_event.clear()
            if self.stop_event.is_set():
                return
            try:
                self.upload_pending()
                self.last_error = None
            except logbook.SyncCancelled:
                return
            except Exception as e:
                # De QSO's blijven wachten; dezelfde fout wordt maar één keer gemeld
                if str(e) != self.last_error:
                    self.last_error = str(e)
                    self.on_error(str(e))

    def upload_pending(self):
        api_key = logbook.load_api_key(logbook.get_key_path())
        if not api_key or not self.is_enabled():
            return
        db = logbook.open_logbook_db()
        client = logbook.QRZClient(api_key, self.stop_event)
        for qso_id in db.get_pending_ids():
            if self.stop_event.is_set() or not self.is_enabled():
                return
            # Niet tijdens een download: die zou een net verzonden QSO als 'verwijderd op QRZ' zien
            with logbook.QRZ_LOCK:
                record = db.get_pending_record(qso_id)
                if record is None:
                    continue
                call = record.get("call", "").upper()
                try:
                    logid = client.insert(build_adif(record, self.get_callsign()))
                except logbook.QRZRejected as e:
                    db.set_upload_error(qso_id, str(e))
                    message = f"QRZ.com weigerde {call}"
                else:
                    db.set_uploaded(qso_id, logid)
                    message = f"{call} staat op QRZ.com"
            self.on_change(message)
