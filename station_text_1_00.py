"""Vult de eigen stationsgegevens in CW- en RTTY-macro's in: {MYCALL}, {NAME} en {QTH}."""
import unicodedata

HELP = "Gebruik {CALL} voor het tegenstation, {NR} voor het contestnummer, en {MYCALL}, {NAME} en {QTH} voor jezelf."
# In versies tot en met 3.09 stonden deze gegevens vast in de standaardmacro's
OLD_TEXTS = (("NAME ROB QTH HEERHUGOWAARD", "NAME {NAME} QTH {QTH}"), ("PA7RW", "{MYCALL}"))


def plain(text):
    """Hoofdletters zonder accenten, want CW en RTTY kennen geen accenten."""
    return unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().upper().strip()


def update_macros(macros):
    """Vervang vaste stationsgegevens in bewaarde macro's door invulvelden."""
    updated = []
    for label, text in macros:
        for old, new in OLD_TEXTS:
            text = text.replace(old, new)
        updated.append([label, text])
    return updated


def fill_station(text, station):
    for field, key in (("{MYCALL}", "callsign"), ("{NAME}", "operator"), ("{QTH}", "qth")):
        text = text.replace(field, plain(station.get(key, "")))
    return text
