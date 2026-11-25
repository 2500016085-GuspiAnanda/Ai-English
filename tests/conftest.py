"""Fixture bersama untuk semua tes.

Tes database dan API memakai PostgreSQL sungguhan (DATABASE_URL di .env). Semua pengguna
buatan tes diberi awalan "pytest_" dan dihapus otomatis setelah tes selesai.
"""

import json
import re
from types import SimpleNamespace as NS

import pytest

import db  # noqa: F401  (import db menyiapkan Django sebelum model dipakai)
from tutor.models import Pelajar

PREFIX = "pytest_"


AUTO = object()   # token = token milik user_id di request (bila pernah login lewat klien ini)


class JsonClient:
    """Pembungkus django.test.Client agar tes memanggil API seperti sebelumnya: client.post(url, json={...}).

    Request diproses lengkap oleh Django (urls -> view -> database) tanpa menyalakan server sungguhan.
    Token dari /api/login disimpan dan dikirim otomatis seperti browser, sehingga tes alur tetap ringkas.
    Tes keamanan memberi token=None (tanpa token) atau token pelajar lain secara eksplisit.
    """

    def __init__(self):
        from django.test import Client
        self._client = Client(HTTP_HOST="localhost")   # host harus ada di ALLOWED_HOSTS
        self.tokens: dict[int, str] = {}

    def remember(self, user_id: int) -> str:
        """Token untuk pelajar yang dibuat langsung lewat db (tanpa /api/login)."""
        from tutor.views import make_token
        self.tokens[user_id] = make_token(user_id)
        return self.tokens[user_id]

    def _auth(self, token, user_id) -> dict:
        if token is AUTO:
            token = self.tokens.get(user_id)
        return {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}

    def get(self, url, token=AUTO):
        m = re.search(r"/api/users/(\d+)/", url)
        return self._client.get(url, **self._auth(token, int(m.group(1)) if m else None))

    def post(self, url, json=None, token=AUTO):
        user_id = json.get("user_id") if isinstance(json, dict) else None
        r = self._client.post(url, data={} if json is None else json, content_type="application/json",
                              **self._auth(token, user_id))
        if url == "/api/login" and r.status_code == 200:
            self.tokens[r.json()["id"]] = r.json()["token"]
        return r


@pytest.fixture(scope="module")
def client():
    return JsonClient()


@pytest.fixture
def bersihkan():
    """Hapus semua pengguna buatan tes setelah tes selesai (sesi, pesan, kesalahan ikut terhapus: DB_CASCADE)."""
    yield
    Pelajar.objects.filter(username__startswith=PREFIX).delete()


# --- LLM tiruan ---------------------------------------------------------------------------
# Jawaban DeepSeek asli berbeda-beda, lambat, dan berbayar. Di tes, call_llm diganti fungsi
# yang jawabannya sudah diskrip, sehingga yang diuji adalah KODE KITA: loop agen, eksekusi
# tool, penyimpanan ke DB, mood, dan data koreksi.

def llm_text(content: str):
    """Balasan LLM berupa teks biasa (tanpa tool call)."""
    msg = NS(content=content, tool_calls=None)
    return NS(model="fake-llm", usage=NS(prompt_tokens=100, completion_tokens=20), choices=[NS(message=msg)])


def llm_tools(*calls: tuple[str, dict]):
    """Balasan LLM yang meminta satu atau lebih tool: llm_tools(("save_mistake", {...}), ...)."""
    tool_calls = [
        NS(id=f"call_{i}", type="function", function=NS(name=name, arguments=json.dumps(args)))
        for i, (name, args) in enumerate(calls)
    ]
    msg = NS(content="", tool_calls=tool_calls)
    return NS(model="fake-llm", usage=NS(prompt_tokens=100, completion_tokens=20), choices=[NS(message=msg)])


class FakeLLM:
    """Antrean jawaban: tiap panggilan call_llm mengambil satu jawaban dari depan antrean."""

    def __init__(self):
        self.queue: list = []
        self.plan = {"topic_urutan": 1, "skenario": None, "fokus_pola": ["to be"], "alasan": "tes"}
        self.calls: list[list[dict]] = []   # salinan messages tiap panggilan, untuk diperiksa tes

    def __call__(self, messages, tools=None, json_mode=False):
        self.calls.append([dict(m) for m in messages])
        if json_mode:   # planner
            content = self.plan if isinstance(self.plan, str) else json.dumps(self.plan)
            return llm_text(content)
        return self.queue.pop(0) if self.queue else llm_text("Okay. Tell me more.")


@pytest.fixture
def fake_llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr("agent.call_llm", fake)
    monkeypatch.setattr("planner.call_llm", fake)
    return fake
