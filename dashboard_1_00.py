"""Stuurt de radiostatus via UDP naar de Web Dashboard Feeder, die hem op dashboard.ham4life.com zet."""
import configparser
import ipaddress
import os
import socket
from xml.sax.saxutils import escape

SEND_INTERVAL_MS = 2000
DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 12060
# De feeder herkent alleen bekende programma's; PA5DJ adviseert voorlopig deze naam
APP_NAME = "MiniBook"
VOICE_AND_CW = {"LSB": "LSB", "USB": "USB", "AM": "AM", "FM": "FM", "CW": "CW", "CW-R": "CW", "RTTY": "RTTY", "RTTY-R": "RTTY"}
FT8_KHZ = (1840, 3573, 5357, 7074, 10136, 14074, 18100, 21074, 24915, 28074, 50313, 70154, 144174, 432174, 1296174)
FT4_KHZ = (3575, 7047.5, 10140, 14080, 18104, 21140, 24919, 28180, 50318, 144170)


def find_feeder_port():
    """De UDP-poort waarop de feeder op deze computer luistert, of de standaardpoort. Leest verder niets uit."""
    config = configparser.ConfigParser(interpolation=None, strict=False)
    path = os.path.join(os.environ.get("APPDATA", ""), "Web Dashboard Feeder", "settings.ini")
    try:
        config.read(path, encoding="utf-8-sig")
        port = config.getint("udp", "port")
    except (configparser.Error, OSError, ValueError):
        return DEFAULT_PORT
    return port if 1 <= port <= 65535 else DEFAULT_PORT


def parse_target(host, port):
    """Geeft (ip, poort), of ValueError. Alleen een IP-adres, zodat zenden nooit op een naamserver wacht."""
    number = int(str(port).strip())
    if not 1 <= number <= 65535:
        raise ValueError("poort")
    return str(ipaddress.IPv4Address(str(host).strip())), number


def get_mode(radio_mode, freq_hz, program):
    """Mode voor het dashboard; program is het digitale programma dat nu draait, of leeg."""
    if program == "JS8Call":
        return "JS8"
    if program == "VarAC":
        return "VARA"
    if program:
        # WSJT zelf meldt ons zijn mode niet; op de vaste frequenties is die wel af te leiden
        for mode, channels in (("FT8", FT8_KHZ), ("FT4", FT4_KHZ)):
            if any(abs(freq_hz - khz * 1000) <= 500 for khz in channels):
                return mode
        return "DATA"
    return "DATA" if radio_mode.endswith("-D") else VOICE_AND_CW.get(radio_mode, radio_mode)


def build_message(freq_hz, mode, station, radio_name, last_call):
    fields = (
        ("App", APP_NAME), ("RadioNr", "1"), ("Freq", str(round(freq_hz / 10))), ("Mode", mode),
        ("mycall", station.get("callsign", "")), ("OpCall", station.get("callsign", "")), ("RadioName", radio_name),
        ("IsRunning", "False"), ("MyLocator", station.get("grid", "")), ("MyLocation", station.get("qth", "")),
        ("Call", last_call), ("ContestName", ""),
    )
    lines = [f"  <{name}>{escape(value)}</{name}>" for name, value in fields]
    return "\r\n".join(['<?xml version="1.0" encoding="utf-8"?>', "<RadioInfo>", *lines, "</RadioInfo>"]).encode("utf-8")


def send_message(message, host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setblocking(False)
        sock.sendto(message, parse_target(host, port))
