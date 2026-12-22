"""FLRig-vervanger: laat WSJT-X, WSJT-Z, JS8Call en VarAC de radio besturen via PA7RW assistent.

Deze programma's staan ingesteld op FLRig als radio. Deze server beantwoordt dezelfde opdrachten als
FLRig (XML-RPC op 127.0.0.1:12345) en is alleen vanaf deze computer bereikbaar.
"""
import html
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FLRIG_HOST = "127.0.0.1"
FLRIG_PORT = 12345
MIN_FREQ_HZ, MAX_FREQ_HZ = 30_000, 74_800_000

METHOD_RE = re.compile(r"<methodName>\s*([\w.]+)\s*</methodName>")
VALUE_RE = re.compile(r"<value>\s*(?:<\w+>)?([^<]*)")


class RigError(Exception):
    """De opdracht kan niet worden uitgevoerd; WSJT-X toont dit als radiofout."""


class FlrigServer:
    """Vertaalt FLRig-opdrachten naar het radio-object.

    Het radio-object levert: rig_modes, rig_get_freq(), rig_set_freq(hz), rig_get_mode(),
    rig_set_mode(naam), rig_get_ptt(), rig_set_ptt(aan) en rig_tune(). Alle aanroepen komen uit achtergrondthreads.
    """

    def __init__(self, radio, port=FLRIG_PORT):
        self.radio = radio
        self.port = port
        self.httpd = None
        # De verbinding die de zender heeft aangezet, of None
        self.tx_owner = None
        self.tx_lock = threading.Lock()

    @property
    def is_running(self):
        return self.httpd is not None

    def start(self):
        """Start de server; geeft OSError als de poort bezet is, bijvoorbeeld doordat FLRig draait."""
        if self.httpd is None:
            self.httpd = _LocalServer((FLRIG_HOST, self.port), _Handler)
            self.httpd.flrig = self
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        if self.httpd is not None:
            httpd, self.httpd = self.httpd, None
            httpd.shutdown()
            httpd.server_close()

    def set_ptt(self, enabled, connection):
        with self.tx_lock:
            if enabled:
                # Eerst vastleggen: ook na een onduidelijk antwoord moet de zender later uit kunnen
                self.tx_owner = connection
            self.radio.rig_set_ptt(enabled)
            if not enabled:
                self.tx_owner = None

    def connection_closed(self, connection):
        """Zet de zender uit als het programma dat hem aanzette, is weggevallen."""
        with self.tx_lock:
            if self.tx_owner is not connection:
                return
            self.tx_owner = None
            try:
                self.radio.rig_set_ptt(False)
            except RigError:
                pass

    def call(self, method, args, connection):
        radio = self.radio
        name = method.removeprefix("rig.")
        if name == "main.get_version":
            return "2.0.10"
        if name == "get_xcvr":
            return "IC-7300"
        if name == "get_modes":
            return list(radio.rig_modes)
        if name in ("get_vfo", "get_vfoA", "get_vfoB"):
            return str(radio.rig_get_freq())
        if name in ("get_mode", "get_modeA", "get_modeB"):
            return radio.rig_get_mode()
        if name in ("get_bw", "get_bwA", "get_bwB"):
            return ["3000", ""]
        if name == "get_ptt":
            return int(radio.rig_get_ptt())
        if name == "get_AB":
            return "A"
        if name == "get_split":
            return 0
        if name == "get_pwrmeter_scale":
            return "1"
        if name in ("get_smeter", "get_pwrmeter", "get_swrmeter", "get_power", "get_update", "get_notch"):
            return "0"

        if name in ("set_vfo", "set_vfoA", "set_verify_vfo", "set_verify_vfoA", "set_frequency", "main.set_frequency"):
            freq_hz = round(float(args[0]))
            if not MIN_FREQ_HZ <= freq_hz <= MAX_FREQ_HZ:
                raise RigError(f"Frequentie {freq_hz} Hz valt buiten het bereik")
            radio.rig_set_freq(freq_hz)
            return ""
        if name in ("set_mode", "set_modeA", "set_verify_mode", "set_verify_modeA"):
            if args[0] not in radio.rig_modes:
                raise RigError(f"Onbekende modus {args[0]}")
            radio.rig_set_mode(args[0])
            return ""
        if name in ("set_ptt", "set_verify_ptt"):
            self.set_ptt(float(args[0]) != 0, connection)
            return ""
        if name == "tune":
            if float(args[0]) != 0:
                radio.rig_tune()
            return ""
        if name in ("set_bw", "set_bwA", "set_bandwidth", "set_verify_bw", "set_verify_bwA"):
            return ""  # het filter blijft zoals het op de radio staat
        if name in ("set_AB", "set_verify_AB") and args[0] == "A":
            return ""
        if name in ("set_split", "set_verify_split") and float(args[0]) == 0:
            return ""
        raise RigError(f"Niet ondersteund: {method}")


def encode_value(value):
    if isinstance(value, list):
        items = "".join(encode_value(item) for item in value)
        return f"<value><array><data>{items}</data></array></value>"
    if isinstance(value, int):
        return f"<value><i4>{value}</i4></value>"
    return f"<value>{html.escape(value, quote=False)}</value>"


def encode_fault(message):
    return (
        "<fault><value><struct><member><name>faultCode</name><value><i4>-1</i4></value></member>"
        f"<member><name>faultString</name>{encode_value(message)}</member></struct></value></fault>"
    )


class _LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        # Zonder deze optie kan Windows dezelfde poort aan twee programma's tegelijk geven
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        pass  # een verbroken verbinding is normaal en wordt in _Handler.finish afgehandeld


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= 65536:
            self.send_error(400)
            self.close_connection = True
            return
        request = self.rfile.read(length).decode("utf-8", errors="replace")
        match = METHOD_RE.search(request)
        try:
            if not match:
                raise RigError("Onleesbaar verzoek")
            args = [html.unescape(value).strip() for value in VALUE_RE.findall(request)]
            result = self.server.flrig.call(match.group(1), args, self)
            content = f"<params><param>\r\n\t{encode_value(result)}\r\n</param></params>"
        except (RigError, ValueError, IndexError) as e:
            content = encode_fault(str(e))
        body = f'<?xml version="1.0"?>\r\n<methodResponse>{content}</methodResponse>\r\n'.encode("utf-8")
        head = (
            "HTTP/1.1 200 OK\r\nServer: XMLRPC++ 0.8\r\nContent-Type: text/xml\r\n"
            f"Content-length: {len(body)}\r\n\r\n"
        )
        # In één keer versturen: Hamlib kan slecht tegen een antwoord in losse stukken
        self.wfile.write(head.encode("ascii") + body)

    def finish(self):
        try:
            super().finish()
        finally:
            self.server.flrig.connection_closed(self)
