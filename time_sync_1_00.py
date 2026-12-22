"""Klokcontrole via internet (NTP) en het starten van JTSync met de rechten om de Windows-klok gelijk te zetten."""
import csv
import ctypes
import os
import secrets
import socket
import struct
import subprocess
import threading
import time
from ctypes import wintypes

NTP_SERVERS = [("time.cloudflare.com", 123), ("time.google.com", 123), ("pool.ntp.org", 123)]
NTP_EPOCH_OFFSET = 2_208_988_800  # seconden tussen 1900 (NTP) en 1970 (Python)
NTP_SAMPLES = 3
NTP_TIMEOUT_S = 2

WARN_OFFSET_S = 0.5
BAD_OFFSET_S = 1.0
CHECK_INTERVAL_S = 300
RECHECK_INTERVAL_S = 30  # bij een afwijkende klok of zonder internet

JTSYNC_EXE = r"C:\Program Files (x86)\DXShell\JTSync\JTSync.exe"
TASK_NAME = "PA7RWAssist JTSync"


class TimeSyncError(Exception):
    pass


# --- Klokafwijking meten ---
def measure_once(address):
    """Geeft (reistijd, afwijking) in seconden; een positieve afwijking betekent dat de pc achterloopt."""
    token = secrets.token_bytes(8)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(NTP_TIMEOUT_S)
        sock.connect(address)
        sent, started = time.time(), time.perf_counter()
        sock.send(b"\x23" + bytes(39) + token)
        reply = sock.recv(512)
        elapsed = time.perf_counter() - started
    # Het antwoord moet ons kenmerk bevatten en van een server komen die zelf gelijkloopt
    if len(reply) < 48 or reply[24:32] != token or reply[0] & 7 != 4 or reply[0] >> 6 == 3 or not 1 <= reply[1] <= 15:
        raise OSError("ongeldig antwoord van de tijdserver")
    received, transmitted = (
        seconds - NTP_EPOCH_OFFSET + fraction / 2**32
        for seconds, fraction in struct.iter_unpack("!II", reply[32:48])
    )
    delay = elapsed - (transmitted - received)
    return delay, ((received - sent) + (transmitted - (sent + elapsed))) / 2


def measure_offset():
    """Geeft de klokafwijking in seconden, of None als geen enkele tijdserver bereikbaar is."""
    for address in NTP_SERVERS:
        samples = []
        for _ in range(NTP_SAMPLES):
            try:
                samples.append(measure_once(address))
            except OSError:
                break
        if samples:
            return min(samples)[1]  # de snelste meting is de nauwkeurigste
    return None


class ClockMonitor:
    """Meet de klok in een achtergrondthread; on_result(afwijking of None) mag Tkinter niet rechtstreeks gebruiken."""

    def __init__(self, on_result):
        self.on_result = on_result
        self.stop_event = threading.Event()

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.stop_event.set()

    def run(self):
        while not self.stop_event.is_set():
            offset = measure_offset()
            if self.stop_event.is_set():
                return
            self.on_result(offset)
            is_ok = offset is not None and abs(offset) < WARN_OFFSET_S
            self.stop_event.wait(CHECK_INTERVAL_S if is_ok else RECHECK_INTERVAL_S)


# --- Processen ---
def run_hidden(args):
    return subprocess.run(
        args, capture_output=True, text=True, errors="replace", timeout=15, creationflags=subprocess.CREATE_NO_WINDOW
    )


def find_process(*exe_names):
    """Geeft het procesnummer van het eerste draaiende programma met een van deze namen, of None."""
    wanted = {name.lower() for name in exe_names}
    for row in csv.reader(run_hidden(["tasklist", "/NH", "/FO", "CSV"]).stdout.splitlines()):
        if len(row) > 1 and row[0].lower() in wanted:
            return int(row[1])
    return None


def is_elevated(pid):
    """True als het proces administratorrechten heeft."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
    ]
    process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return True  # een gewoon programma van deze gebruiker is altijd te openen
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            return True
        elevated, size = wintypes.DWORD(), wintypes.DWORD()
        advapi32.GetTokenInformation(token, 20, ctypes.byref(elevated), 4, ctypes.byref(size))  # TokenElevation
        return bool(elevated.value)
    finally:
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(process)


def close_program(pid):
    """Vraag de vensters van een programma om te sluiten, net als met het kruisje."""
    user32 = ctypes.WinDLL("user32")
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]

    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        return True

    user32.EnumWindows(callback_type(visit), 0)


# --- JTSync ---
class JTSync:
    """Start JTSync via een Windows-taak die eenmalig met toestemming van de gebruiker is gemaakt.

    Alle functies kunnen even duren en horen dus in een achtergrondthread.
    """
    MISSING, STOPPED, LIMITED, READY = "missing", "stopped", "limited", "ready"

    def __init__(self, exe_path=JTSYNC_EXE, task_name=TASK_NAME):
        self.exe_path = exe_path
        self.exe_name = os.path.basename(exe_path)
        self.task_name = task_name

    def get_state(self):
        """LIMITED betekent: draait wel, maar zonder de rechten om de klok te verzetten."""
        pid = find_process(self.exe_name)
        if pid is not None:
            return self.READY if is_elevated(pid) else self.LIMITED
        return self.STOPPED if os.path.exists(self.exe_path) else self.MISSING

    def has_task(self):
        return run_hidden(["schtasks", "/Query", "/TN", self.task_name]).returncode == 0

    def build_task_script(self, user_sid, run_level="Highest"):
        """PowerShell-opdracht die de taak maakt. De gebruiker mag hem starten, maar niet wijzigen."""
        def quote(text):
            return "'" + text.replace("'", "''") + "'"
        name = quote(self.task_name)
        return "; ".join([
            "$ErrorActionPreference = 'Stop'",
            f"$action = New-ScheduledTaskAction -Execute {quote(self.exe_path)}",
            f"$principal = New-ScheduledTaskPrincipal -UserId {quote(user_sid)} -LogonType Interactive -RunLevel {run_level}",
            "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries"
            " -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew",
            f"$null = Register-ScheduledTask -TaskName {name} -Action $action -Principal $principal -Settings $settings"
            " -Description 'Start JTSync voor PA7RWAssist' -Force",
            "$service = New-Object -ComObject Schedule.Service",
            "$service.Connect()",
            f"$task = $service.GetFolder('\\').GetTask({name})",
            f"$task.SetSecurityDescriptor($task.GetSecurityDescriptor(7) + {quote(f'(A;;GRGX;;;{user_sid})')}, 0)",
        ])

    def create_task(self):
        """Maak de taak. Windows vraagt de gebruiker hierbij om toestemming."""
        rows = list(csv.reader(run_hidden(["whoami", "/user", "/NH", "/FO", "CSV"]).stdout.splitlines()))
        if not rows or not rows[0][-1].startswith("S-1-"):
            raise TimeSyncError("De Windows-gebruiker is niet te bepalen.")
        run_as_admin(f'-NoProfile -NonInteractive -WindowStyle Hidden -Command "{self.build_task_script(rows[0][-1])}"')
        if not self.has_task():
            raise TimeSyncError("De Windows-taak voor JTSync kon niet worden gemaakt.")

    def start(self):
        """Start JTSync met de juiste rechten; een exemplaar zonder rechten wordt eerst gesloten."""
        pid = find_process(self.exe_name)
        if pid is not None and not is_elevated(pid):
            close_program(pid)
            if not self.wait_for(lambda: find_process(self.exe_name) is None):
                raise TimeSyncError("JTSync wil niet sluiten. Sluit het zelf en probeer het opnieuw.")
        result = run_hidden(["schtasks", "/Run", "/TN", self.task_name])
        if result.returncode != 0:
            raise TimeSyncError(f"De Windows-taak voor JTSync start niet:\n{(result.stderr or result.stdout).strip()}")
        if not self.wait_for(lambda: self.get_state() == self.READY):
            raise TimeSyncError("JTSync is niet met de juiste rechten gestart.")

    @staticmethod
    def wait_for(condition, timeout_s=8):
        deadline = time.monotonic() + timeout_s
        while not condition():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.3)
        return True


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


def run_as_admin(parameters):
    """Voer PowerShell uit met administratorrechten en wacht tot het klaar is."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    info = _ShellExecuteInfo(
        cbSize=ctypes.sizeof(_ShellExecuteInfo), fMask=0x40, lpVerb="runas",  # SEE_MASK_NOCLOSEPROCESS
        lpFile=os.path.join(system_root, r"System32\WindowsPowerShell\v1.0\powershell.exe"), lpParameters=parameters
    )
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        if ctypes.get_last_error() == 1223:  # ERROR_CANCELLED
            raise TimeSyncError("De toestemming is niet gegeven.")
        raise TimeSyncError(str(ctypes.WinError(ctypes.get_last_error())))
    kernel32.WaitForSingleObject(info.hProcess, 60_000)
    kernel32.CloseHandle(info.hProcess)
