"""Zoekt op GitHub naar een nieuwere versie van PA7RWAssist.exe en zet die op de plaats van de huidige."""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

LATEST_URL = "https://api.github.com/repos/PA7RW/Python-map/releases/latest"
RELEASES_PAGE = "https://github.com/PA7RW/Python-map/releases/latest"
EXE_NAME = "PA7RWAssist.exe"
SELF_TEST_ARG = "--self-test"
HEADERS = {"User-Agent": "PA7RWAssist"}


class UpdateError(Exception):
    """Fout met een tekst die direct aan de gebruiker getoond kan worden."""


def is_exe():
    return bool(getattr(sys, "frozen", False))


def parse_version(text):
    """'v3.10' wordt (3, 10), zodat 3.10 nieuwer is dan 3.9."""
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip())
    if not match:
        raise UpdateError(f"Onbekend versienummer: {text}")
    return tuple(int(part) for part in match.group(1).split("."))


def find_update(current_version):
    """Geeft {version, url, size, sha256} van een nieuwere versie, of None. Kan even duren."""
    try:
        with urllib.request.urlopen(urllib.request.Request(LATEST_URL, headers=HEADERS), timeout=15) as response:
            release = json.load(response)
        version = release["tag_name"].lstrip("v")
        if parse_version(version) <= parse_version(current_version):
            return None
        asset = next((item for item in release["assets"] if item["name"] == EXE_NAME), None)
        if asset is None:
            return None  # de nieuwe versie wordt nog klaargezet
        kind, _, digest = (asset.get("digest") or "").partition(":")
        if kind != "sha256" or not digest:
            raise UpdateError("Bij de nieuwe versie ontbreekt de controlecode.")
        return {"version": version, "url": asset["browser_download_url"], "size": asset["size"], "sha256": digest}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise UpdateError(f"GitHub is niet bereikbaar of geeft een onbekend antwoord:\n{e}") from e


def download_update(update, on_progress, is_cancelled, exe_path=None):
    """Download en controleer de nieuwe versie naast de huidige. Geeft het pad, of None na annuleren."""
    new_path = (exe_path or sys.executable) + ".new"
    checksum, received = hashlib.sha256(), 0
    try:
        request = urllib.request.Request(update["url"], headers=HEADERS)
        with urllib.request.urlopen(request, timeout=30) as response, open(new_path, "wb") as f:
            while chunk := response.read(262144):
                if is_cancelled():
                    break
                f.write(chunk)
                checksum.update(chunk)
                received += len(chunk)
                on_progress(min(100, round(received * 100 / update["size"])))
        if is_cancelled():
            os.remove(new_path)
            return None
        if received != update["size"] or checksum.hexdigest() != update["sha256"]:
            os.remove(new_path)
            raise UpdateError("De download is beschadigd. Probeer het later opnieuw.")
        # Start de nieuwe versie eerst op proef: als dat niet lukt, blijft de huidige gewoon staan
        result = subprocess.run([new_path, SELF_TEST_ARG], timeout=120, env=clean_environment())
        if result.returncode != 0:
            os.remove(new_path)
            raise UpdateError("De nieuwe versie start niet op deze computer. De huidige versie blijft staan.")
        return new_path
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError(f"De nieuwe versie kan niet worden opgehaald of getest:\n{e}") from e


def install_update(new_path, exe_path=None):
    """Wissel de bestanden om. Windows staat toe een draaiende exe te hernoemen, maar niet te overschrijven."""
    exe_path = exe_path or sys.executable
    old_path = exe_path + ".old"
    try:
        os.replace(exe_path, old_path)
        try:
            os.replace(new_path, exe_path)
        except OSError:
            os.replace(old_path, exe_path)
            raise
    except OSError as e:
        raise UpdateError(f"Het programma kan niet worden vervangen:\n{e}") from e


def clean_environment():
    """Een PyInstaller-exe moet zich als nieuw programma starten, en niet als deel van dit programma."""
    return {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}


def start_program():
    subprocess.Popen([sys.executable], cwd=os.path.dirname(sys.executable), env=clean_environment())


def remove_old_version():
    """Ruim na een update de vorige versie op; die kan nog heel even in gebruik zijn."""
    def worker():
        for name in (sys.executable + ".old", sys.executable + ".new"):
            for _ in range(20):
                try:
                    os.remove(name)
                    break
                except FileNotFoundError:
                    break
                except OSError:
                    time.sleep(0.5)
    if is_exe():
        threading.Thread(target=worker, daemon=True).start()
