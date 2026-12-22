"""QSL-etiketten op een Dymo LabelWriter, formaat 99012 / S0722400 (89 x 36 mm), via Windows GDI."""
import ctypes
import struct
from collections import namedtuple
from ctypes import wintypes as wt

PRINTER_MATCH = "dymo"
FORM_MATCH = "99012"
LABEL_W_MM, LABEL_H_MM = 89, 36
MAX_QSOS_PER_LABEL = 3
MIN_FONT_PT = 6
FONT_NAME = "Lucida Console"
QSL_ROUTE = "Via Buro"
# Vaste Engelse maandnamen, onafhankelijk van de Windows-taal
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

# Eén tekst op het etiket; maten in mm vanaf de linkerbovenhoek
TextItem = namedtuple("TextItem", "x y width text size_pt bold align", defaults=(False, "left"))
LineItem = namedtuple("LineItem", "x y width height")


# --- Indeling (zonder Windows-afhankelijkheden) ---
def format_date(value):
    return f"{value[:4]}-{value[4:6]}-{value[6:]}" if len(value) == 8 else value


def format_time(value):
    return f"{value[:2]}:{value[2:4]}" if len(value) >= 4 else value


def format_label_date(value):
    """20261129 wordt 29-nov-26."""
    if len(value) == 8 and value.isdigit() and 1 <= int(value[4:6]) <= 12:
        return f"{value[6:]}-{MONTHS[int(value[4:6]) - 1]}-{value[2:4]}"
    return value


def format_freq(value):
    """Frequentie in MHz met 3 tot 5 decimalen, zonder overbodige nullen."""
    try:
        whole, decimals = f"{float(value):.5f}".split(".")
    except ValueError:
        return value
    return f"{whole}.{decimals.rstrip('0').ljust(3, '0')}"


def group_qsos(qsos):
    """Verdeel QSO's over etiketten: per roepnaam samen, met hooguit MAX_QSOS_PER_LABEL per etiket."""
    by_call = {}
    for qso in qsos:
        by_call.setdefault(qso["call"], []).append(qso)
    labels = []
    for call_qsos in by_call.values():
        for start in range(0, len(call_qsos), MAX_QSOS_PER_LABEL):
            labels.append(call_qsos[start:start + MAX_QSOS_PER_LABEL])
    return labels


def build_label(qsos, station):
    """Geef de onderdelen van één etiket. De Engelse teksten zijn voor internationale QSL-kaarten."""
    left, width = 7, LABEL_W_MM - 5 - 7
    callsign = station.get("callsign") or "PA7RW"
    items = [
        TextItem(left, 3.8, 18, "To Radio:", 9),
        TextItem(left + 18.5, 2.2, 34, qsos[0]["call"], 15, True),
        TextItem(left + 55, 3.3, width - 55, QSL_ROUTE, 11),
        TextItem(left, 8.7, width, f"{callsign} confirms the following QSO(s):", 8.5),
        LineItem(left, 16.3, width, 0.3),
        TextItem(left, 30.4, 30, "Pse QSL", 8.5),
        TextItem(left + 32, 30.4, width - 32, "Tnx fer QSO. 73", 8.5, False, "right"),
    ]
    columns = [
        (0, 13, "Mode", "center", lambda q: q["mode"]),
        (15, 20, "Date", "left", lambda q: format_label_date(q["qso_date"])),
        (37, 11, "UTC", "center", lambda q: format_time(q["time_on"])),
        (49, 17, "Freq", "right", lambda q: format_freq(q["freq"])),
        (67, width - 67, "RST", "center", lambda q: q["rst_sent"]),
    ]
    for x, col_width, title, align, get_value in columns:
        items.append(TextItem(left + x, 12.7, col_width, title, 8.5, False, align))
        for row, qso in enumerate(qsos):
            items.append(TextItem(left + x, 17.4 + row * 3.9, col_width, get_value(qso), 9, False, align))
    return [item for item in items if isinstance(item, LineItem) or item.text]


# --- Windows GDI ---
_gdi = ctypes.WinDLL("gdi32", use_last_error=True)
_spool = ctypes.WinDLL("winspool.drv", use_last_error=True)


class _DocInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_int), ("name", wt.LPCWSTR), ("output", wt.LPCWSTR),
                ("datatype", wt.LPCWSTR), ("type", wt.DWORD)]


class _PrinterInfo4(ctypes.Structure):
    _fields_ = [("name", wt.LPWSTR), ("server", wt.LPWSTR), ("attributes", wt.DWORD)]


def _declare(lib, name, restype, *argtypes):
    func = getattr(lib, name)
    func.restype, func.argtypes = restype, argtypes
    return func


_ptr = ctypes.c_void_p
_int = ctypes.c_int
_CreateDC = _declare(_gdi, "CreateDCW", wt.HDC, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, _ptr)
_CreateCompatibleDC = _declare(_gdi, "CreateCompatibleDC", wt.HDC, wt.HDC)
_DeleteDC = _declare(_gdi, "DeleteDC", wt.BOOL, wt.HDC)
_GetDeviceCaps = _declare(_gdi, "GetDeviceCaps", _int, wt.HDC, _int)
_CreateDIBSection = _declare(_gdi, "CreateDIBSection", wt.HBITMAP, wt.HDC, _ptr, wt.UINT, ctypes.POINTER(_ptr), wt.HANDLE, wt.DWORD)
_SelectObject = _declare(_gdi, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_DeleteObject = _declare(_gdi, "DeleteObject", wt.BOOL, wt.HGDIOBJ)
_CreateFont = _declare(_gdi, "CreateFontW", wt.HFONT, *[_int] * 5, *[wt.DWORD] * 8, wt.LPCWSTR)
_GetStockObject = _declare(_gdi, "GetStockObject", wt.HGDIOBJ, _int)
_PatBlt = _declare(_gdi, "PatBlt", wt.BOOL, wt.HDC, _int, _int, _int, _int, wt.DWORD)
_SetBkMode = _declare(_gdi, "SetBkMode", _int, wt.HDC, _int)
_TextOut = _declare(_gdi, "TextOutW", wt.BOOL, wt.HDC, _int, _int, wt.LPCWSTR, _int)
_GetTextExtent = _declare(_gdi, "GetTextExtentPoint32W", wt.BOOL, wt.HDC, wt.LPCWSTR, _int, ctypes.POINTER(wt.SIZE))
_GdiFlush = _declare(_gdi, "GdiFlush", wt.BOOL)
_StartDoc = _declare(_gdi, "StartDocW", _int, wt.HDC, ctypes.POINTER(_DocInfo))
_StartPage = _declare(_gdi, "StartPage", _int, wt.HDC)
_EndPage = _declare(_gdi, "EndPage", _int, wt.HDC)
_EndDoc = _declare(_gdi, "EndDoc", _int, wt.HDC)
_AbortDoc = _declare(_gdi, "AbortDoc", _int, wt.HDC)
_EnumPrinters = _declare(_spool, "EnumPrintersW", wt.BOOL, wt.DWORD, wt.LPWSTR, wt.DWORD, _ptr, wt.DWORD, wt.LPDWORD, wt.LPDWORD)
_DeviceCapabilities = _declare(_spool, "DeviceCapabilitiesW", _int, wt.LPCWSTR, wt.LPCWSTR, wt.WORD, _ptr, _ptr)
_OpenPrinter = _declare(_spool, "OpenPrinterW", wt.BOOL, wt.LPCWSTR, ctypes.POINTER(wt.HANDLE), _ptr)
_ClosePrinter = _declare(_spool, "ClosePrinter", wt.BOOL, wt.HANDLE)
_DocumentProperties = _declare(_spool, "DocumentPropertiesW", ctypes.c_long, wt.HWND, wt.HANDLE, wt.LPCWSTR, _ptr, _ptr, wt.DWORD)


class PrintError(Exception):
    pass


def _check(ok, action):
    if not ok:
        raise PrintError(f"{action} is mislukt (Windows-fout {ctypes.get_last_error()}).")


def find_label_printer():
    """Zoek een Dymo-printer die het 99012-formaat kent. Geeft (printernaam, formaatnummer) terug."""
    flags = 2 | 4  # lokale printers en netwerkverbindingen
    needed, count = wt.DWORD(), wt.DWORD()
    _EnumPrinters(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(count))
    buf = ctypes.create_string_buffer(max(1, needed.value))
    _check(_EnumPrinters(flags, None, 4, buf, needed, ctypes.byref(needed), ctypes.byref(count)), "Printers opvragen")
    names = [p.name for p in ctypes.cast(buf, ctypes.POINTER(_PrinterInfo4))[:count.value]]
    printers = [n for n in names if PRINTER_MATCH in n.lower()]
    if not printers:
        raise PrintError("Geen Dymo-labelprinter gevonden. Is de Dymo-driver geïnstalleerd?")
    for name in printers:
        form_count = _DeviceCapabilities(name, None, 2, None, None)
        if form_count <= 0:
            continue
        ids = (wt.WORD * form_count)()
        titles = (ctypes.c_wchar * 64 * form_count)()
        _DeviceCapabilities(name, None, 2, ids, None)
        _DeviceCapabilities(name, None, 16, titles, None)
        for form_id, title in zip(ids, titles):
            if FORM_MATCH in title.value:
                return name, form_id
    raise PrintError(f"De Dymo-driver kent het etiket {FORM_MATCH} niet.")


def _make_devmode(printer, form_id):
    """Printerinstellingen voor alleen deze opdracht: juist etiket, liggend, één exemplaar."""
    handle = wt.HANDLE()
    _check(_OpenPrinter(printer, ctypes.byref(handle), None), "Printer openen")
    try:
        size = _DocumentProperties(None, handle, printer, None, None, 0)
        _check(size > 0, "Printerinstellingen lezen")
        devmode = ctypes.create_string_buffer(size)
        _check(_DocumentProperties(None, handle, printer, devmode, None, 2) == 1, "Printerinstellingen lezen")
        # DEVMODEW: dmFields op 72, dmOrientation 76, dmPaperSize 78, dmCopies 86
        fields = struct.unpack_from("<I", devmode, 72)[0]
        fields = (fields & ~(0x4 | 0x8 | 0x10000)) | 0x1 | 0x2 | 0x100
        struct.pack_into("<I", devmode, 72, fields)
        struct.pack_into("<hh", devmode, 76, 2, form_id)
        struct.pack_into("<h", devmode, 86, 1)
        _check(_DocumentProperties(None, handle, printer, devmode, devmode, 2 | 8) == 1, "Etiketformaat instellen")
        if struct.unpack_from("<hh", devmode, 76) != (2, form_id):
            raise PrintError(f"De printer accepteert het etiketformaat {FORM_MATCH} niet.")
        return devmode
    finally:
        _ClosePrinter(handle)


def _open_printer_dc(printer, form_id):
    dc = _CreateDC("WINSPOOL", printer, None, _make_devmode(printer, form_id))
    _check(dc, "Printer openen")
    return dc


def _draw_text(dc, item, dpi, offset):
    """Teken één tekst; te brede tekst wordt eerst kleiner gemaakt en daarna afgekapt."""
    max_px = item.width * dpi / 25.4
    text, size_pt = item.text, item.size_pt
    while True:
        font = _CreateFont(-round(size_pt * dpi / 72), 0, 0, 0, 700 if item.bold else 400,
                           0, 0, 0, 1, 0, 0, 3 if dpi >= 200 else 4, 0, FONT_NAME)
        old = _SelectObject(dc, font)
        try:
            extent = wt.SIZE()
            _GetTextExtent(dc, text, _text_len(text), ctypes.byref(extent))
            if extent.cx > max_px and size_pt > MIN_FONT_PT:
                size_pt -= 0.5
                continue
            while extent.cx > max_px and len(text) > 2:
                text = text[:-2].rstrip() + "…"
                _GetTextExtent(dc, text, _text_len(text), ctypes.byref(extent))
            spare = max(0, max_px - extent.cx) * {"left": 0, "center": 0.5, "right": 1}[item.align]
            x = round(item.x * dpi / 25.4 + spare) - offset[0]
            y = round(item.y * dpi / 25.4) - offset[1]
            _check(_TextOut(dc, x, y, text, _text_len(text)), "Tekst tekenen")
            return
        finally:
            _SelectObject(dc, old)
            _DeleteObject(font)


def _draw_line(dc, item, dpi, offset):
    x, y, width, height = (round(value * dpi / 25.4) for value in item)
    old = _SelectObject(dc, _GetStockObject(4))  # BLACK_BRUSH
    _check(_PatBlt(dc, x - offset[0], y - offset[1], width, max(1, height), 0x00F00021), "Lijn tekenen")
    _SelectObject(dc, old)


def _text_len(text):
    return len(text.encode("utf-16-le")) // 2


def draw_label(dc, items, dpi, offset=(0, 0)):
    _SetBkMode(dc, 1)
    for item in items:
        if isinstance(item, LineItem):
            _draw_line(dc, item, dpi, offset)
        else:
            _draw_text(dc, item, dpi, offset)


def render_preview(items, dpi=150):
    """Teken het etiket met dezelfde code als het printen, en geef het als PPM-afbeelding terug."""
    width, height = round(LABEL_W_MM * dpi / 25.4), round(LABEL_H_MM * dpi / 25.4)
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    dc = _CreateCompatibleDC(None)
    _check(dc, "Voorbeeld maken")
    bitmap = None
    try:
        bits = _ptr()
        bitmap = _CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0)
        _check(bitmap, "Voorbeeld maken")
        ctypes.memset(bits, 0xFF, width * height * 4)
        old = _SelectObject(dc, bitmap)
        try:
            draw_label(dc, items, dpi)
            _GdiFlush()
            bgrx = ctypes.string_at(bits, width * height * 4)
        finally:
            _SelectObject(dc, old)
    finally:
        if bitmap:
            _DeleteObject(bitmap)
        _DeleteDC(dc)
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgrx[2::4], bgrx[1::4], bgrx[0::4]
    return b"P6 %d %d 255\n" % (width, height) + bytes(rgb)


def print_labels(labels):
    """Print een lijst etiketten (elk het resultaat van build_label) als één opdracht. Geeft de printernaam terug."""
    printer, form_id = find_label_printer()
    dc = _open_printer_dc(printer, form_id)
    try:
        dpi = _GetDeviceCaps(dc, 88)
        offset = (_GetDeviceCaps(dc, 112), _GetDeviceCaps(dc, 113))
        info = _DocInfo(ctypes.sizeof(_DocInfo), "PA7RWAssist QSL-etiketten", None, None, 0)
        _check(_StartDoc(dc, ctypes.byref(info)) > 0, "Printopdracht starten")
        try:
            for items in labels:
                _check(_StartPage(dc) > 0, "Etiket starten")
                draw_label(dc, items, dpi, offset)
                _check(_EndPage(dc) > 0, "Etiket afronden")
            _check(_EndDoc(dc) > 0, "Printopdracht afronden")
        except Exception:
            _AbortDoc(dc)
            raise
    finally:
        _DeleteDC(dc)
    return printer
