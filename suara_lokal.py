"""Server suara lokal: Chatterbox Multilingual (bahasa Melayu) dengan suara tiruan dari satu rekaman contoh.

Kenapa terpisah dari Django: Chatterbox butuh Python 3.11 + PyTorch (GPU), sedangkan aplikasi memakai Python 3.14.
Jadi program ini dijalankan dengan Python milik venv Chatterbox, dan Django (tts.py) memanggilnya lewat HTTP:

    "D:\\install tts\\chatterbox\\.venv\\Scripts\\python.exe" suara_lokal.py      (atau jalankan_suara.cmd)

Kenapa bahasa Melayu: Pocket TTS/Chatterbox belum punya bahasa Indonesia; cara baca Melayu paling dekat
(uji dengar disetujui pengguna 2026-11-22, tempo "pelan" = cfg_weight 0.3).

API (hanya untuk 127.0.0.1):
    GET  /health  -> {"ok": true, "siap": bool}
    POST /tts     {"text", "mood", "persona"} -> PCM 16-bit mono 24 kHz, dialirkan per kalimat

Pengaturan dari .env proyek (atau environment):
    CHATTERBOX_VOICE   rekaman contoh (.wav/.mp3), wajib
    CHATTERBOX_LANG    kode bahasa Chatterbox (bawaan: ms)
    TTS_LOKAL_PORT     port (bawaan: 8765)
    HF_HOME, PKUSEG_HOME  folder cache model (taruh di drive D agar C tidak penuh)
"""

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SAMPLE_RATE = 24000
GAP_SECONDS = 0.25   # jeda antarkalimat: tutor terdengar lebih pelan dan jelas

# (gaya mentor, mood giliran) -> pengaturan Chatterbox. Mood berasal dari tools.SessionContext.mood():
# galak+salah = "marah", lembut+salah = "koreksi", benar = "senang", selain itu "netral".
# Semua kombinasi diisi (termasuk yang jarang muncul) agar tidak ada ekspresi tanpa suara.
#   exaggeration: tingkat emosi (0.25 datar ... 2 ekstrem; 0.5 normal)
#   cfg_weight:   makin kecil makin pelan; 0.3 = tempo "pelan" pilihan pengguna
STYLES = {
    ("galak", "netral"): {"exaggeration": 0.55, "cfg_weight": 0.3},
    ("galak", "marah"): {"exaggeration": 0.9, "cfg_weight": 0.3},
    ("galak", "koreksi"): {"exaggeration": 0.7, "cfg_weight": 0.3},
    ("galak", "senang"): {"exaggeration": 0.7, "cfg_weight": 0.3},
    ("lembut", "netral"): {"exaggeration": 0.4, "cfg_weight": 0.3},
    ("lembut", "marah"): {"exaggeration": 0.5, "cfg_weight": 0.3},
    ("lembut", "koreksi"): {"exaggeration": 0.35, "cfg_weight": 0.3},
    ("lembut", "senang"): {"exaggeration": 0.6, "cfg_weight": 0.3},
}
MAX_CHARS = 250   # kalimat lebih panjang dipecah di koma: Chatterbox menurun kualitasnya untuk teks panjang


def style(mood: str, persona: str) -> dict:
    persona = persona if persona in ("galak", "lembut") else "galak"
    return STYLES.get((persona, mood)) or STYLES[(persona, "netral")]


def split_sentences(text: str) -> list[str]:
    """Pecah per kalimat (dan setelah titik dua) agar suara pertama cepat keluar; buang emoji & markdown."""
    text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", text)
    text = re.sub(r"[*_`#>]", "", text)
    parts = []
    for s in re.split(r"(?<=[.!?:])\s+|\n+", text):
        s = s.strip()
        if not re.search(r"[A-Za-z0-9]", s):
            continue
        while len(s) > MAX_CHARS:
            cut = s.rfind(",", 0, MAX_CHARS)
            cut = cut if cut > 40 else s.rfind(" ", 0, MAX_CHARS)
            if cut <= 0:
                cut = MAX_CHARS
            parts.append(s[: cut + 1].strip())
            s = s[cut + 1:].strip()
        if s:
            parts.append(s)
    return parts


def to_pcm16(samples) -> bytes:
    """Float [-1, 1] (tensor/array 1D atau [1, n]) -> PCM 16-bit little-endian."""
    import numpy as np
    a = np.asarray(samples, dtype=np.float32).reshape(-1)
    return (np.clip(a, -1.0, 1.0) * 32767).astype("<i2").tobytes()


def load_env_file(path: Path) -> None:
    """Pembaca .env sederhana (venv Chatterbox tidak punya python-dotenv). Nilai yang sudah ada tidak ditimpa."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class Engine:
    """Model dimuat sekali; GPU hanya satu, jadi pembuatan suara diantrekan dengan lock."""

    def __init__(self, voice: str, lang: str):
        import torch
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS

        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.lang = lang
        t = time.time()
        self.model = ChatterboxMultilingualTTS.from_pretrained(device=self.device)
        self.model.prepare_conditionals(voice, exaggeration=0.5)   # rekaman contoh diproses sekali saja
        self.lock = threading.Lock()
        print(f"[suara] model siap di {self.device} ({time.time() - t:.1f}s), bahasa {lang}", flush=True)

    def sentence(self, text: str, mood: str, persona: str) -> bytes:
        with self.lock:
            wav = self.model.generate(text, language_id=self.lang, **style(mood, persona))
        return to_pcm16(wav.squeeze(0).cpu().numpy())


ENGINE: Engine | None = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # log bawaan terlalu ramai
        pass

    def _json(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": True, "siap": ENGINE is not None})
        else:
            self._json(404, {"detail": "tidak ada"})

    def do_POST(self):
        if self.path != "/tts":
            self._json(404, {"detail": "tidak ada"})
            return
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            sentences = split_sentences(str(data.get("text", "")))
        except (ValueError, TypeError):
            self._json(422, {"detail": "body harus JSON {text, mood, persona}"})
            return
        if ENGINE is None:
            self._json(503, {"detail": "model suara belum selesai dimuat"})
            return
        if not sentences:
            self._json(422, {"detail": "teks kosong"})
            return
        mood, persona = str(data.get("mood", "netral")), str(data.get("persona", "galak"))

        # Streaming dengan chunked transfer: tiap kalimat dikirim begitu selesai dibuat.
        self.send_response(200)
        self.send_header("Content-Type", f"audio/L16; rate={SAMPLE_RATE}; channels=1")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        gap = b"\x00\x00" * int(SAMPLE_RATE * GAP_SECONDS)
        t = time.time()
        try:
            for i, s in enumerate(sentences):
                pcm = ENGINE.sentence(s, mood, persona) + (gap if i < len(sentences) - 1 else b"")
                self.wfile.write(f"{len(pcm):X}\r\n".encode() + pcm + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            print(f"[suara] {persona}/{mood}: {len(sentences)} kalimat, {time.time() - t:.1f}s", flush=True)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            print("[suara] dibatalkan oleh aplikasi (pengguna menyela)", flush=True)


def main() -> None:
    global ENGINE
    load_env_file(ROOT / ".env")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    voice = os.environ.get("CHATTERBOX_VOICE", "")
    if not voice or not Path(voice).exists():
        sys.exit(f"CHATTERBOX_VOICE belum diisi atau file tidak ada: {voice!r} (isi di .env)")
    port = int(os.environ.get("TTS_LOKAL_PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[suara] mendengarkan di http://127.0.0.1:{port} (memuat model...)", flush=True)
    engine = Engine(voice, os.environ.get("CHATTERBOX_LANG", "ms"))
    engine.sentence("Halo.", "netral", "lembut")   # pemanasan: panggilan pertama GPU selalu lambat
    ENGINE = engine
    print("[suara] siap. Tekan Ctrl+C untuk berhenti.", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
