"""Koppeling met VarAC: een eigen instellingenbestand per radio en alleen nieuwe QSO's uit het VarAC-log."""
import ctypes
import os
import re
from ctypes import wintypes
from datetime import datetime, timezone

from time_sync_1_00 import find_process

VARAC_DIR = r"C:\VarAC"
LOG_NAME = "VarAC_qso_log.adi"

PROFILE_NAMES = {
    "IC-7300mk2": "VarAC_IC7300.ini",
    "IC-7300": "VarAC_IC7300_oud.ini",
    "IC-9700": "VarAC_IC9700.ini",
    "IC-705": "VarAC_IC705.ini",
}


def get_profile_settings(model_name):
    """De instellingen die afwijken van VarAC.ini. 127.0.0.1 in plaats van localhost voorkomt vertraging."""
    settings = {
        "RIG_CONTROL": {"RigPTTControlType": "FLRIG", "RigFreqControlType": "FLRIG", "UsbMode": "USB-D"},
        "RIG_FLRIG_CONFIG": {"FlrigHost": "127.0.0.1", "FlrigPort": "12345"},
        "VARAHF_CONFIG": {"VaraModemType": "VaraHF", "VarahfMainPath": r"C:\VARA\VARA.exe"},
        "MY_INFO": {"MyRIG": model_name.replace("mk2", "MK2")},
        "QSO_LOGGING": {"AdifSubMode": "VARA HF"},
    }
    if model_name == "IC-9700":
        settings["RIG_CONTROL"].update(UsbMode="FM-D", LastFrequency="430.600.000")
        settings["VARAHF_CONFIG"].update(VaraModemType="VaraFM", VarahfMainPath=r"C:\VARA FM\VARAFM.exe")
        settings["QSO_LOGGING"]["AdifSubMode"] = "VARA FM 1200"
    return settings


def apply_settings(text, settings):
    """Vervang of voeg waarden toe in ini-tekst; al het andere blijft letterlijk hetzelfde."""
    for section, values in settings.items():
        header = re.search(rf"^\[{re.escape(section)}\][ \t]*\r?\n", text, re.MULTILINE | re.IGNORECASE)
        if not header:
            text = text.rstrip("\r\n") + f"\r\n[{section}]\r\n"
            start = len(text)
        else:
            start = header.end()
        for key, value in values.items():
            next_section = re.search(r"^\[", text[start:], re.MULTILINE)
            end = start + next_section.start() if next_section else len(text)
            line = re.compile(rf"^{re.escape(key)}[ \t]*=[^\r\n]*", re.MULTILINE | re.IGNORECASE)
            body, count = line.subn(lambda _: f"{key}={value}", text[start:end])
            text = text[:start] + ("" if count else f"{key}={value}\r\n") + body + text[end:]
    return text


def ensure_profile(model_name, varac_dir=VARAC_DIR):
    """Maak het instellingenbestand voor deze radio als het nog niet bestaat. Geeft True als het nieuw is."""
    path = os.path.join(varac_dir, PROFILE_NAMES[model_name])
    if os.path.exists(path):
        return False
    # latin-1 geeft elke byte onveranderd terug, ongeacht de codering die VarAC gebruikt
    with open(os.path.join(varac_dir, "VarAC.ini"), encoding="latin-1", newline="") as f:
        text = apply_settings(f.read(), get_profile_settings(model_name))
    with open(path, "x", encoding="latin-1", newline="") as f:
        f.write(text)
    return True


def get_command_line(pid):
    """Geeft de opdrachtregel van een draaiend programma, of een lege tekst als die niet te lezen is."""
    kernel32, ntdll = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)
    ]
    process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return ""
    try:
        buffer = ctypes.create_string_buffer(65536 + 32)
        size = wintypes.ULONG()
        # 60 = ProcessCommandLineInformation: een UNICODE_STRING met de tekst erachter
        if ntdll.NtQueryInformationProcess(process, 60, buffer, len(buffer), ctypes.byref(size)) != 0:
            return ""
        length = ctypes.c_ushort.from_buffer(buffer).value
        address = ctypes.c_void_p.from_buffer(buffer, ctypes.sizeof(ctypes.c_void_p)).value
        return ctypes.string_at(address, length).decode("utf-16-le", errors="replace") if address else ""
    finally:
        kernel32.CloseHandle(process)


def is_profile_running():
    """True als VarAC draait via PA7RWAssist, met het instellingenbestand van een van de radio's."""
    pid = find_process("VarAC.exe")
    if pid is None:
        return False
    command = get_command_line(pid).lower()
    return any(name.lower() in command for name in PROFILE_NAMES.values())


def utc_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def is_new_qso(record, since):
    """True als de QSO op of na het tijdstip since (JJJJMMDDUUMMSS) is begonnen."""
    return record.get("qso_date", "") + record.get("time_on", "").ljust(6, "0") >= since
