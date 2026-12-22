"""Eigenschappen van de radio's die PA7RWAssist kan bedienen, en het geheugen met instellingen per radio."""
from dataclasses import dataclass

HF_BANDS = (
    ("160m", 1840000), ("80m", 3573000), ("60m", 5357000), ("40m", 7074000), ("30m", 10136000),
    ("20m", 14074000), ("17m", 18100000), ("15m", 21074000), ("12m", 24915000), ("10m", 28074000),
)


@dataclass(frozen=True)
class RadioModel:
    civ_address: str        # fabrieksinstelling
    ranges: tuple           # frequentiebereiken in Hz: ((laagste, hoogste), ...)
    bands: tuple            # knoppen: ((naam, frequentie in Hz), ...)
    com_port: str = ""      # leeg: nog in te vullen
    baudrate: str = "115200"
    has_tuner: bool = False
    fsk_port: str = ""      # poort voor RTTY via DTR; leeg: RTTY via audio (AFSK)


RADIO_MODELS = {
    "IC-7300mk2": RadioModel("B6", ((30_000, 74_800_000),), HF_BANDS, com_port="COM4", has_tuner=True, fsk_port="COM3"),
    "IC-7300": RadioModel("94", ((30_000, 74_800_000),), HF_BANDS, has_tuner=True),
    "IC-9700": RadioModel(
        "A2", ((144_000_000, 148_000_000), (430_000_000, 450_000_000), (1_240_000_000, 1_300_000_000)),
        (("2m", 144174000), ("70cm", 432174000), ("23cm", 1296174000)), com_port="COM5", baudrate="19200"
    ),
    "IC-705": RadioModel(
        "A4", ((30_000, 199_999_999), (400_000_000, 470_000_000)),
        HF_BANDS + (("6m", 50313000), ("2m", 144174000), ("70cm", 432174000))
    ),
}
DEFAULT_MODEL = "IC-7300mk2"

# Deze instellingen horen bij een radio; de overige gelden voor het hele programma
MEMORY_KEYS = (
    "com_port", "baudrate", "civ_address", "max_swr", "has_tuner", "audio_in_device", "radio_audio_out", "fsk_port"
)


def default_memory(model_name):
    model = RADIO_MODELS[model_name]
    return {
        "com_port": model.com_port, "baudrate": model.baudrate, "civ_address": model.civ_address, "max_swr": 2.8,
        "has_tuner": model.has_tuner, "audio_in_device": "", "radio_audio_out": "", "fsk_port": model.fsk_port,
    }


def init_memory(settings):
    """Vul het geheugen per radio aan. De actieve radio neemt de huidige instellingen over, ook uit oudere versies."""
    if settings.get("radio_model") not in RADIO_MODELS:
        address = str(settings.get("civ_address", "")).upper()
        settings["radio_model"] = next(
            (name for name, model in RADIO_MODELS.items() if model.civ_address == address), DEFAULT_MODEL
        )
    stored = settings.get("radios")
    stored = stored if isinstance(stored, dict) else {}
    radios = {}
    for name in RADIO_MODELS:
        saved = stored.get(name)
        saved = saved if isinstance(saved, dict) else {}
        radios[name] = {key: saved.get(key, value) for key, value in default_memory(name).items()}
    active = radios[settings["radio_model"]]
    active.update({key: settings[key] for key in MEMORY_KEYS if key in settings})
    settings.update(active)
    settings["radios"] = radios


def is_supported(model_name, freq_hz):
    return any(low <= freq_hz <= high for low, high in RADIO_MODELS[model_name].ranges)


def clamp_freq(model_name, freq_hz):
    """Geeft de dichtstbijzijnde frequentie die de radio aankan."""
    candidates = [max(low, min(high, freq_hz)) for low, high in RADIO_MODELS[model_name].ranges]
    return min(candidates, key=lambda candidate: abs(candidate - freq_hz))


def device_name(label):
    """'5: Speakers (USB Audio CODEC)' -> 'Speakers (USB Audio CODEC)'; Windows kan de nummers wijzigen."""
    return label.split(":", 1)[-1].strip()


def pick_audio(labels, preferred=""):
    """Kies de geluidskaart van de radio uit labels als 'nummer: naam'; None als er geen USB-geluidskaart is."""
    if preferred:
        if preferred in labels:
            return preferred
        for label in labels:
            if device_name(label) == device_name(preferred):
                return label
    for text in ("USB AUDIO DEVICE", "USB AUDIO CODEC", "USB"):
        for label in labels:
            if text in label.upper():
                return label
    return None
