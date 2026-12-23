"""Meerdere logbooks, elk met eigen roepletters, een eigen bestand en een eigen QRZ-sleutel.

Elk logbook is een dict in de instellingen. Het eerste heeft een leeg id en gebruikt de bestaande bestanden.
"""
import re

STATION_KEYS = ("callsign", "operator", "qth", "grid", "cq_zone", "itu_zone")


def make_book(book_id, station, auto_upload, log_since=""):
    return {
        "id": book_id, "station": {key: station.get(key, "") for key in STATION_KEYS},
        "qrz_auto_upload": bool(auto_upload), "log_since": log_since,
    }


def init_logbooks(config):
    """Vul de lijst aan en zet de stationsgegevens van het actieve logbook gelijk met die van het programma."""
    settings = config["settings"]
    saved = settings.get("logbooks")
    books = [book for book in saved if isinstance(book, dict) and "id" in book] if isinstance(saved, list) else []
    books = [{**make_book(book["id"], {}, False), **book} for book in books]
    if not any(book["id"] == "" for book in books):
        books.insert(0, make_book("", config["station"], settings.get("qrz_auto_upload", True)))
    settings["logbooks"] = books
    active = find_book(books, settings.get("active_logbook", "")) or books[0]
    settings["active_logbook"] = active["id"]
    active["station"] = {key: config["station"].get(key, "") for key in STATION_KEYS}


def find_book(books, book_id):
    return next((book for book in books if book["id"] == book_id), None)


def find_by_callsign(books, callsign):
    callsign = callsign.strip().upper()
    return next((book for book in books if callsign and book["station"]["callsign"].upper() == callsign), None)


def make_id(callsign, books):
    """'F/PA7RW' wordt 'F-PA7RW', zodat het in een bestandsnaam past."""
    base = book_id = re.sub(r"[^A-Z0-9]", "-", callsign.upper())
    number = 2
    while find_book(books, book_id):
        book_id = f"{base}-{number}"
        number += 1
    return book_id


class ImportRouter:
    """Zet QSO's uit WSJT, JS8Call en VarAC in het logbook van de roepletters waarmee ze zijn gemaakt.

    Staan die er niet bij, of horen ze bij geen enkel logbook, dan is het actieve logbook de bestemming.
    """

    def __init__(self, get_books, get_active_id, open_db, is_new):
        self.get_books = get_books
        self.get_active_id = get_active_id
        self.open_db = open_db
        self.is_new = is_new

    def add_local(self, records):
        books = list(self.get_books())
        active = find_book(books, self.get_active_id()) or books[0]
        groups, unknown = {}, []
        for record in records:
            book = find_by_callsign(books, record.get("station_callsign", ""))
            if book is None:
                unknown.append(record)
            elif self.is_new(record, book["log_since"]):
                groups.setdefault(book["id"], []).append(record)
        # De logs worden steeds helemaal gelezen: wat al in een ander logbook staat, hoort niet ook hier
        for book in books:
            if unknown and book is not active:
                unknown = self.open_db(book["id"]).filter_missing(unknown)
        unknown = [record for record in unknown if self.is_new(record, active["log_since"])]
        if unknown:
            groups.setdefault(active["id"], []).extend(unknown)
        added = []
        for book_id, group in groups.items():
            added += self.open_db(book_id).add_local(group)
        return added
