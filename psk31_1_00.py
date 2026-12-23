"""PSK31 (BPSK31): tekst omzetten naar geluid en geluid naar tekst. Zonder scherm en zonder radio."""
import numpy as np

BAUD = 31.25
RX_RATE = 8000
TX_RATE = 48000
RX_SYMBOL = int(RX_RATE / BAUD)      # 256 samples
TX_SYMBOL = int(TX_RATE / BAUD)      # 1536 samples
STEP = 16                            # de ontvanger rekent met 16 punten per symbool
POINTS = RX_SYMBOL // STEP
PREAMBLE_BITS = 40                   # fasewisselingen waarop het tegenstation kan inregelen
POSTAMBLE_BITS = 32                  # gewone draaggolf als teken dat de uitzending klaar is

# Varicode voor ASCII 0 t/m 127 (ITU-R M.2034). Geen enkele code bevat '00': dat scheidt de tekens.
VARICODE = (
    "1010101011 1011011011 1011101101 1101110111 1011101011 1101011111 1011101111 1011111101 1011111111 11101111 11101 "
    "1101101111 1011011101 11111 1101110101 1110101011 1011110111 1011110101 1110101101 1110101111 1101011011 1101101011 "
    "1101101101 1101010111 1101111011 1101111101 1110110111 1101010101 1101011101 1110111011 1011111011 1101111111 1 "
    "111111111 101011111 111110101 111011011 1011010101 1010111011 101111111 11111011 11110111 101101111 111011111 1110101 "
    "110101 1010111 110101111 10110111 10111101 11101101 11111111 101110111 101011011 101101011 110101101 110101011 "
    "110110111 11110101 110111101 111101101 1010101 111010111 1010101111 1010111101 1111101 11101011 10101101 10110101 "
    "1110111 11011011 11111101 101010101 1111111 111111101 101111101 11010111 10111011 11011101 10101011 11010101 111011101 "
    "10101111 1101111 1101101 101010111 110110101 101011101 101110101 101111011 1010101101 111110111 111101111 111111011 "
    "1010111111 101101101 1011011111 1011 1011111 101111 101101 11 111101 1011011 101011 1101 111101011 10111111 11011 "
    "111011 1111 111 111111 110111111 10101 10111 101 110111 1111011 1101011 11011111 1011101 111010101 1010110111 "
    "110111011 1010110101 1011010111 1110110101"
).split()
DECODE = {code: chr(number) for number, code in enumerate(VARICODE)}


def text_to_bits(text):
    """Tekens buiten ASCII vallen weg."""
    return [int(bit) for char in text if ord(char) < 128 for bit in VARICODE[ord(char)] + "00"]


class Modulator:
    """Maakt per bit één blok geluid. Een 0 is een fasewisseling, een 1 niet; overgangen verlopen vloeiend."""

    def __init__(self, freq_hz):
        self.freq_hz = freq_hz
        self.phase = 0.0
        self.level = 0.0  # -1, 0 of 1
        self.sign = 1.0
        self.fade = 0.5 - 0.5 * np.cos(np.pi * (np.arange(TX_SYMBOL) + 1) / TX_SYMBOL)

    def next_symbol(self, bit):
        """bit is 0, 1, of None om vloeiend naar stilte te gaan. Geeft samples tussen -1 en 1."""
        if bit == 0:
            self.sign = -self.sign
        target = 0.0 if bit is None else self.sign
        envelope = self.level + (target - self.level) * self.fade
        self.level = target
        step = 2 * np.pi * self.freq_hz / TX_RATE
        angles = self.phase + step * np.arange(TX_SYMBOL)
        self.phase = (self.phase + step * TX_SYMBOL) % (2 * np.pi)
        return (envelope * np.sin(angles)).astype(np.float32)


def make_filter():
    """Ontvangstfilter dat ruis zo goed mogelijk onderdrukt zonder dat buurbits elkaar beïnvloeden."""
    length = 4 * RX_SYMBOL
    times = (np.arange(length) - length / 2) / RX_SYMBOL
    offsets = np.arange(-2, 3)
    pulses = np.array([
        np.where(np.abs(times - k) < 1, 0.5 + 0.5 * np.cos(np.pi * (times - k)), 0.0) for k in offsets
    ])
    return np.linalg.solve(pulses @ pulses.T, (offsets == 0).astype(float)) @ pulses


class Demodulator:
    """Leest één signaal. process() krijgt opeenvolgende blokken op RX_RATE en geeft de gelezen tekst terug."""

    FILTER = make_filter()
    HISTORY = 2 * RX_RATE

    def __init__(self, freq_hz):
        self.use_afc = True
        self.squelch = 0.4
        self.history = np.zeros(self.HISTORY)
        self.tune(freq_hz)

    def tune(self, freq_hz):
        self.freq_hz = float(freq_hz)
        self.phase = 0.0
        self.mixed = np.zeros(len(self.FILTER) - STEP, dtype=complex)
        self.points = np.zeros(0, dtype=complex)
        self.position = POINTS
        self.energy = np.zeros(POINTS)
        self.point_count = 0
        self.previous = 0j
        self.quality = 0.0
        self.code = ""

    def find_offset(self, freq_hz, search_hz=25):
        """Zoek in de laatste twee seconden het midden van het signaal bij freq_hz.

        Kwadrateren haalt de fasewisselingen weg; er blijft dan één piek over op tweemaal de afwijking.
        """
        times = np.arange(len(self.history)) / RX_RATE
        mixed = self.history * np.exp(-2j * np.pi * freq_hz * times)
        smooth = np.hanning(RX_RATE // 50)
        narrow = np.convolve(mixed, smooth / smooth.sum(), mode="same")[::RX_RATE // 1000]
        size = 8192
        spectrum = np.abs(np.fft.fft(narrow ** 2 * np.hanning(len(narrow)), size))
        freqs = np.fft.fftfreq(size, 1 / 1000)
        spectrum[np.abs(freqs) > 2 * search_hz] = 0
        return freq_hz + freqs[int(np.argmax(spectrum))] / 2

    def process(self, samples):
        samples = np.asarray(samples, dtype=float)
        self.history = np.concatenate([self.history, samples])[-self.HISTORY:]
        step = 2 * np.pi * self.freq_hz / RX_RATE
        self.mixed = np.concatenate([
            self.mixed, samples * np.exp(-1j * (self.phase + step * np.arange(len(samples))))
        ])
        self.phase = (self.phase + step * len(samples)) % (2 * np.pi)
        count = (len(self.mixed) - len(self.FILTER)) // STEP + 1
        if count > 0:
            windows = np.lib.stride_tricks.sliding_window_view(self.mixed, len(self.FILTER))[:count * STEP:STEP]
            self.points = np.concatenate([self.points, windows @ self.FILTER])
            self.mixed = self.mixed[count * STEP:]
        text = ""
        while self.position + POINTS // 2 < len(self.points):
            text += self.read_symbol()
        return text

    def read_symbol(self):
        """Lees het bit op self.position en schuif precies één symbool op, bijgestuurd naar het midden ervan."""
        start = self.position - POINTS // 2
        around = np.abs(self.points[start:start + POINTS]) ** 2
        order = (self.point_count + start + np.arange(POINTS)) % POINTS
        self.energy *= 1 - 1 / 24
        self.energy[order] += around
        value = self.points[self.position]
        change = value * np.conj(self.previous)
        self.previous = value

        best = int(np.argmax(self.energy))
        shift = (best - (self.point_count + self.position) + POINTS // 2) % POINTS - POINTS // 2
        # Zonder signaal meteen goed zetten; tijdens het lezen alleen kleine stapjes
        limit = 1 if self.quality > self.squelch else POINTS // 4
        self.position += POINTS + max(-limit, min(limit, shift))
        drop = self.position - POINTS
        if drop > 0:
            self.points = self.points[drop:]
            self.point_count += drop
            self.position -= drop

        size = abs(change)
        if size < 1e-12:
            self.quality *= 1 - 1 / 32
            return ""
        doubled = (change / size) ** 2  # zonder de fasewisseling zelf; de rest is ruis en afwijking
        self.quality += (doubled.real - self.quality) / 32
        if self.use_afc and self.quality > self.squelch / 2:
            self.freq_hz += np.angle(doubled) / 2 / (2 * np.pi) * BAUD * 0.04
        return self.add_bit("1" if change.real > 0 else "0")

    def add_bit(self, bit):
        self.code = (self.code + bit)[-14:]
        if not self.code.endswith("00"):
            return ""
        code, self.code = self.code[:-2].lstrip("0"), ""
        return DECODE.get(code, "") if self.quality > self.squelch else ""
