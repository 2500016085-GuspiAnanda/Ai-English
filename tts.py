"""Suara tutor dari server: balasan dibacakan dengan emosi sesuai mood giliran dan gaya mentor.

Suara browser (Web Speech API) hanya bisa mengatur kecepatan dan tinggi nada secara rata, jadi terdengar datar.
Ada dua mesin, dipilih otomatis:

1. "lokal"  (LOCAL_TTS_URL diisi): server Chatterbox di laptop sendiri (suara_lokal.py). Gratis tanpa kuota,
   suara tiruan dari satu rekaman contoh, bahasa Melayu (paling dekat ke Indonesia), tempo pelan.
   Butuh GPU + venv Python 3.11 terpisah, jadi hanya untuk menjalankan aplikasi di laptop, bukan di Render.
2. "gemini" (GEMINI_API_KEY diisi): Gemini TTS "berakting" mengikuti catatan sutradara. Paket gratis 10 suara/hari.
   Pengaturan dari uji dengar 2026-11-15: model gemini-3.8-flash-tts, suara Bodi (galak) / Fola (lembut),
   naskah "## Director's notes:" + "## Transcript:", API v1beta (v1 menolak speech_config dengan error 400).

Keluaran keduanya sama: potongan audio PCM 16-bit mono 24 kHz (little-endian), dialirkan begitu tersedia.
"""

import json
import os
import urllib.error
import urllib.request
import warnings

from dotenv import load_dotenv

with warnings.catch_warnings():   # google-genai memicu SyntaxWarning di Python 3.14; tidak berbahaya
    warnings.simplefilter("ignore", SyntaxWarning)
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types

load_dotenv()

MODEL = os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts")
SAMPLE_RATE = 24000
VOICES = {"galak": "Bodi", "lembut": "Fola"}

_DASAR = ("Kamu tutor bahasa Inggris dari Indonesia untuk mahasiswa. Bicara dengan logat Indonesia yang natural. "
          "Kata atau kalimat bahasa Inggris diucapkan dengan pelafalan Inggris yang jelas dan sedikit lebih pelan "
          "supaya mudah ditiru. ")

# Catatan sutradara per (gaya mentor, mood giliran). Mood berasal dari tool yang dipanggil agen (tools.py).
NOTES = {
    ("galak", "marah"): "Kamu galak tapi peduli pada muridnya. Nada kesal dan tegas seperti dosen yang menegur, "
                        "tempo agak cepat, beri tekanan pada kata yang menunjukkan kesalahan.",
    ("lembut", "koreksi"): "Kamu sabar dan hangat. Suara tersenyum dan menenangkan, tempo santai; "
                           "koreksi disampaikan dengan lembut tanpa menghakimi.",
    ("galak", "senang"): "Kamu galak, tapi kali ini puas karena muridnya menjawab benar. Nada lega dan sedikit "
                         "bangga, tetap lugas.",
    ("lembut", "senang"): "Kamu sabar dan hangat, dan senang sekali muridnya menjawab benar. Nada ceria, bangga, "
                          "dan menyemangati.",
    ("galak", "netral"): "Kamu tegas dan lugas, tidak bertele-tele, tetapi tidak sedang kesal.",
    ("lembut", "netral"): "Kamu ramah, sabar, dan hangat.",
}
# Suara nonverbal di awal transkrip (tag Gemini TTS)
TAGS = {"marah": "<sigh> ", "senang": "<chuckles> "}

_client = None


class QuotaExceeded(Exception):
    """Kuota Gemini habis (HTTP 429). Paket gratis: hanya 10 permintaan suara per hari per model."""


class Unavailable(Exception):
    """Server suara lokal tidak bisa dihubungi atau belum selesai memuat model."""


def local_url() -> str:
    return os.environ.get("LOCAL_TTS_URL", "").rstrip("/")


def engine() -> str | None:
    """Mesin yang dipakai: "lokal" diutamakan bila dikonfigurasi, lalu "gemini", atau None (suara browser)."""
    if local_url():
        return "lokal"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini"
    return None


def available() -> bool:
    return engine() is not None


def local_ready(timeout: float = 1.0) -> bool:
    """Cek cepat: server lokal jalan DAN model sudah dimuat (memuat model butuh ±10 detik setelah dinyalakan)."""
    try:
        with urllib.request.urlopen(local_url() + "/health", timeout=timeout) as r:
            return bool(json.load(r).get("siap"))
    except (OSError, ValueError):
        return False


def _stream_local(text: str, mood: str, persona: str):
    req = urllib.request.Request(local_url() + "/tts", method="POST",
                                 data=json.dumps({"text": text, "mood": mood, "persona": persona}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        # timeout per baca: satu kalimat panjang bisa butuh beberapa detik di GPU laptop
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 503:
            raise Unavailable("model suara lokal belum selesai dimuat") from e
        raise
    except OSError as e:   # server belum dinyalakan (connection refused) atau timeout
        raise Unavailable(f"server suara lokal tidak bisa dihubungi di {local_url()}") from e
    with resp:
        while chunk := resp.read(8192):
            yield chunk


def _get_client():
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"],
                               http_options=types.HttpOptions(api_version="v1beta"))
    return _client


def script(text: str, mood: str = "netral", persona: str = "galak") -> str:
    """Naskah untuk Gemini: catatan sutradara terpisah dari teks yang diucapkan."""
    persona = persona if persona in VOICES else "galak"
    notes = NOTES.get((persona, mood)) or NOTES[(persona, "netral")]
    return f"## Director's notes:\n{_DASAR}{notes}\n\n## Transcript:\n{TAGS.get(mood, '')}{text}\n"


def stream_speech(text: str, mood: str = "netral", persona: str = "galak"):
    """Generator potongan audio PCM dari mesin yang aktif. Error layanan dilempar apa adanya (ditangani view)."""
    if engine() == "lokal":
        yield from _stream_local(text, mood, persona)
        return
    yield from _stream_gemini(text, mood, persona)


def _stream_gemini(text: str, mood: str, persona: str):
    config = types.GenerateContentConfig(
        temperature=1,
        response_modalities=["audio"],
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICES.get(persona, VOICES["galak"])))),
    )
    try:
        for chunk in _get_client().models.generate_content_stream(model=MODEL, contents=script(text, mood, persona),
                                                                  config=config):
            if chunk.parts and chunk.parts[0].inline_data and chunk.parts[0].inline_data.data:
                yield chunk.parts[0].inline_data.data
    except genai_errors.ClientError as e:
        if e.code == 429:
            raise QuotaExceeded(str(e)) from e
        raise
