"""View Django: menerjemahkan HTTP <-> fungsi agen. Pengganti app.py (FastAPI).

View = fungsi yang menerima `request` dan mengembalikan `response`. Alamat URL mana memanggil view
mana diatur di tutor/urls.py. Logika agen sama persis dengan CLI; file ini hanya "penerjemah".

Server tetap STATELESS: state percakapan disimpan di sessions.state (PostgreSQL), bukan di memori,
karena di serverless request berikutnya bisa ditangani instance yang berbeda.
"""

import itertools
import logging
import os
import time
from datetime import timedelta
from functools import wraps
from pathlib import Path

from django.core import signing
from django.http import FileResponse, HttpResponseBase, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from openai import APIError
from pydantic import ValidationError

import db
import tts
from agent import (DEFAULT_PERSONA, MAX_TURNS, STATIC_PROMPT, ChatState, build_dynamic_prompt, finish_chat,
                   send_user_message, start_chat)
from main import MAX_SESSIONS_PER_DAY
from placement import LETTERS, QUESTIONS, grade
from planner import plan_session
from tools import SessionContext

from .schemas import LoginIn, MessageIn, PersonaIn, PlacementIn, TtsIn, UserIn

log = logging.getLogger(__name__)
TTS_SESSION_WINDOW = timedelta(hours=6)
PUBLIC_DIR = Path(__file__).resolve().parent.parent / "public"   # index.html + static/

# Token masuk: bukti bahwa pemanggil adalah pelajar tertentu. Dibuat saat /api/login, ditandatangani dengan
# SECRET_KEY (django.core.signing), jadi tidak bisa dipalsukan dan tidak perlu disimpan di database.
TOKEN_SALT = "tutor.pelajar"
TOKEN_MAX_AGE = timedelta(days=30)

# Batas sesi untuk SELURUH aplikasi per hari (WIB). Batas per pelajar saja tidak cukup karena username baru
# bisa dibuat tanpa batas, padahal setiap sesi memakai saldo API LLM pemilik aplikasi.
MAX_SESSIONS_GLOBAL_PER_DAY = int(os.environ.get("MAX_SESSIONS_GLOBAL_PER_DAY", "60"))


def make_token(user_id: int) -> str:
    return signing.dumps({"uid": user_id}, salt=TOKEN_SALT)


def _token_user_id(request) -> int:
    """user_id dari header 'Authorization: Bearer <token>'; token hilang/rusak/kedaluwarsa -> 401."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        raise ApiError(401, "belum masuk: token tidak ada")
    try:
        return int(signing.loads(header[7:], salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)["uid"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):   # SignatureExpired turunan BadSignature
        raise ApiError(401, "token masuk tidak valid atau kedaluwarsa, silakan masuk lagi")


class ApiError(Exception):
    """Pengganti HTTPException FastAPI: raise ApiError(404, "...") -> {"detail": "..."} berstatus 404."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def api(method: str, schema=None, auth: bool = False):
    """Decorator untuk semua endpoint JSON. Mengerjakan yang dulu otomatis di FastAPI:

    1. tolak metode HTTP yang salah (405);
    2. baca body JSON dan validasi dengan model Pydantic `schema` (gagal -> 422, bentuk sama dengan FastAPI);
    3. auth=True: wajib token masuk (401), dan user_id di body/URL harus milik token itu (403).
       Tanpa ini siapa pun bisa mengaku sebagai pelajar lain cukup dengan mengganti angka user_id;
    4. ubah ApiError dan error layanan LLM jadi JSON berstatus yang sesuai;
    5. ubah nilai kembalian (dict/list) jadi JsonResponse; response yang sudah jadi (mis. audio) diteruskan apa adanya.

    csrf_exempt: perlindungan CSRF Django ditujukan untuk login berbasis cookie. API ini tidak memakai
    cookie (token dikirim di header Authorization, yang tidak ikut otomatis seperti cookie), jadi
    pemeriksaan token CSRF dimatikan di sini.
    """
    def decorator(fn):
        @wraps(fn)
        def view(request, *args, **kwargs):
            if request.method != method:
                return JsonResponse({"detail": "metode tidak diizinkan"}, status=405)
            try:
                if schema is not None:
                    try:
                        kwargs["body"] = schema.model_validate_json(request.body or b"{}")
                    except ValidationError as e:
                        errors = [{"loc": list(err["loc"]), "msg": err["msg"]} for err in e.errors()]
                        return JsonResponse({"detail": errors}, status=422)
                if auth:
                    uid = _token_user_id(request)
                    claimed = [getattr(kwargs.get("body"), "user_id", None), kwargs.get("user_id")]
                    if any(c is not None and c != uid for c in claimed):
                        raise ApiError(403, "token ini bukan milik pengguna tersebut")
                result = fn(request, *args, **kwargs)
                if isinstance(result, HttpResponseBase):
                    return result
                return JsonResponse(result, safe=False)   # safe=False: boleh list
            except ApiError as e:
                return JsonResponse({"detail": e.detail}, status=e.status)
            except APIError:
                return JsonResponse({"detail": "Layanan AI sedang bermasalah, coba lagi sebentar."}, status=502)
        return csrf_exempt(view)
    return decorator


# --- Helper ------------------------------------------------------------------------------

def _user_or_404(user_id: int) -> dict:
    user = db.get_user(user_id)
    if user is None:
        raise ApiError(404, "pengguna tidak ditemukan")
    return user


def _load_chat(session_id: int, user_id: int) -> ChatState:
    row = db.load_chat_state(session_id)
    if row is None or row["state"] is None or row["state"]["closed"]:
        raise ApiError(404, "sesi tidak ditemukan atau sudah berakhir")
    if row["user_id"] != user_id:
        raise ApiError(403, "sesi ini milik pengguna lain")
    return ChatState.from_json(row["state"], row["user_id"], session_id)


def _run(session_id: int, user_id: int, fn, *args) -> tuple[ChatState, str, int]:
    """Muat state dari DB, jalankan satu giliran agen, simpan lagi.

    Kunci sesi di DB mencegah dua pesan diproses bersamaan, termasuk bila keduanya jatuh ke
    instance server yang berbeda. Kembalikan (state, balasan, lama_proses_ms).
    """
    _load_chat(session_id, user_id)                   # 404/403 sebelum mengunci
    if not db.try_lock_session(session_id):
        raise ApiError(409, "pesan sebelumnya masih diproses")
    try:
        state = _load_chat(session_id, user_id)       # muat ulang SETELAH terkunci: pasti versi terbaru
        state.ctx.new_turn()
        t0 = time.perf_counter()
        reply = fn(state, *args)
        server_ms = _ms_since(t0)
        db.save_chat_state(session_id, state.to_json())
        return state, reply, server_ms
    finally:
        db.unlock_session(session_id)


def _ms_since(t0: float) -> int:
    return round((time.perf_counter() - t0) * 1000)


def _chat_response(state: ChatState, reply: str, server_ms: int, user_turn: bool = False) -> dict:
    ctx = state.ctx
    out = {
        "reply": reply, "turn": state.turn, "max_turns": MAX_TURNS, "selesai": state.closed,
        "mood": ctx.mood(user_turn and not state.closed),
        "koreksi": ctx.turn_corrections,  # kalimat asli -> benar, langsung dari tool save_mistake
        # Info kecepatan & jejak agen untuk giliran ini
        "stats": {"server_ms": server_ms, "llm_calls": ctx.turn_llm_calls, "tools": ctx.turn_tools},
    }
    if state.closed:
        out["ringkasan"] = ctx.ringkasan
        out["progres"] = db.get_pattern_progress(ctx.user_id)
    return out


# --- Endpoint ----------------------------------------------------------------------------

@api("GET")
def health(request):
    """Ping ringan: dipakai frontend untuk membangunkan server gratis yang tertidur, dan oleh Render
    untuk memeriksa server sudah siap. Sengaja tidak menyentuh database agar selalu cepat."""
    return {"ok": True}


def home(request):
    """Halaman web (satu halaman HTML + JS). Di Vercel disajikan langsung oleh CDN."""
    return FileResponse(open(PUBLIC_DIR / "index.html", "rb"), content_type="text/html; charset=utf-8")


@api("POST", LoginIn)
def login(request, body: LoginIn):
    user = db.get_or_create_user(body.username.lower())
    used = db.count_sessions_today(user["id"])
    # token: dikirim browser di header Authorization pada setiap panggilan berikutnya (lihat api()).
    return {**user, "token": make_token(user["id"]), "sesi_hari_ini": used, "batas_sesi": MAX_SESSIONS_PER_DAY}


@api("GET")
def placement_questions(request):
    # Kunci jawaban sengaja TIDAK dikirim ke browser; penilaian hanya di server.
    return [{"no": i, "soal": q["soal"], "opsi": dict(zip(LETTERS, q["opsi"]))} for i, q in enumerate(QUESTIONS, 1)]


@api("POST", PlacementIn, auth=True)
def placement(request, body: PlacementIn):
    user = _user_or_404(body.user_id)
    if user["sudah_tes"]:
        raise ApiError(409, "tes penempatan sudah pernah dilakukan")
    score, level = (None, "pemula") if body.answers is None else grade(body.answers)
    db.set_placement(user["id"], level)
    return {"skor": score, "level": level}


@api("POST", PersonaIn, auth=True)
def set_persona(request, body: PersonaIn):
    """Simpan gaya mentor pilihan pengguna; berlaku mulai sesi berikutnya."""
    _user_or_404(body.user_id)
    db.set_persona(body.user_id, body.persona)
    return {"persona": body.persona}


@api("POST", UserIn, auth=True)
def start_session(request, body: UserIn):
    user = _user_or_404(body.user_id)
    if not user["sudah_tes"]:
        raise ApiError(409, "ikuti tes penempatan terlebih dahulu")
    if db.count_sessions_today(user["id"]) >= MAX_SESSIONS_PER_DAY:
        raise ApiError(429, f"batas {MAX_SESSIONS_PER_DAY} sesi per hari sudah tercapai")
    if db.count_all_sessions_today() >= MAX_SESSIONS_GLOBAL_PER_DAY:   # dicek sebelum LLM dipanggil
        raise ApiError(429, "kuota sesi aplikasi hari ini sudah habis, coba lagi besok")

    plan, topic, progress, errors = plan_session(user)
    if user["level"] == "pemula" and topic is None:
        raise ApiError(500, "kurikulum pemula kosong, jalankan seed.sql")
    session_id = db.create_session(user["id"], topic["id"] if topic else None, plan.skenario, plan.fokus_pola)

    persona = user["persona_default"] or DEFAULT_PERSONA
    prompt = STATIC_PROMPT + "\n" + build_dynamic_prompt(
        user, topic, plan.skenario, plan.fokus_pola, progress, errors, web=True, persona=persona)
    ctx = SessionContext(user_id=user["id"], session_id=session_id, persona=persona)
    t0 = time.perf_counter()
    state, reply = start_chat(ctx, prompt)
    server_ms = _ms_since(t0)
    db.save_chat_state(session_id, state.to_json())

    return {
        "session_id": session_id,
        "level": user["level"],
        "topik": topic["judul"] if topic else None,
        "skenario": plan.skenario,
        "fokus_pola": plan.fokus_pola,
        "persona": persona,
        **_chat_response(state, reply, server_ms),
    }


@api("POST", MessageIn, auth=True)
def send_message(request, session_id: int, body: MessageIn):
    state, reply, server_ms = _run(session_id, body.user_id, send_user_message, body.text)
    return _chat_response(state, reply, server_ms, user_turn=True)


@api("POST", UserIn, auth=True)
def end_session(request, session_id: int, body: UserIn):
    state, reply, server_ms = _run(session_id, body.user_id, finish_chat)
    return _chat_response(state, reply, server_ms)


@api("POST", TtsIn, auth=True)
def speech(request, body: TtsIn):
    """Suara tutor dari server (Chatterbox lokal atau Gemini TTS), dialirkan sepotong demi sepotong
    (PCM 16-bit mono 24 kHz).

    Potongan pertama diambil DULU sebelum response dikirim: kalau mesin suara gagal, browser menerima status
    error yang jelas (lalu memakai suara browser sebagai cadangan), bukan audio kosong berstatus 200.

    Pembatasan: suara hanya dilayani untuk sesi milik pelajar ini yang dibuat dalam TTS_SESSION_WINDOW terakhir
    (masih cukup untuk "Putar ulang" sesudah sesi selesai), supaya kuota/GPU tidak dipakai orang lain.
    """
    if not tts.available():
        raise ApiError(503, "suara server belum aktif: isi LOCAL_TTS_URL atau GEMINI_API_KEY")
    sesi = db.get_session_owner(body.session_id)
    if sesi is None:
        raise ApiError(404, "sesi tidak ditemukan")
    if sesi["user_id"] != body.user_id:
        raise ApiError(403, "sesi ini milik pengguna lain")
    if sesi["created_at"] < timezone.now() - TTS_SESSION_WINDOW:
        raise ApiError(403, "sesi sudah terlalu lama; suara server hanya untuk sesi yang baru berjalan")
    chunks = tts.stream_speech(body.text, body.mood, body.persona)
    try:
        first = next(chunks)
    except StopIteration:
        raise ApiError(502, "layanan suara tidak mengembalikan audio")
    except tts.QuotaExceeded:
        raise ApiError(429, "kuota suara Gemini habis; sementara memakai suara browser")
    except tts.Unavailable as e:
        raise ApiError(503, f"{e}; jalankan jalankan_suara.cmd")
    except Exception:
        log.exception("TTS gagal")
        raise ApiError(502, "layanan suara sedang bermasalah")
    response = StreamingHttpResponse(itertools.chain([first], chunks),
                                     content_type=f"audio/L16; rate={tts.SAMPLE_RATE}; channels=1")
    response["Cache-Control"] = "no-store"
    return response


@api("GET")
def speech_info(request):
    """Mesin suara yang aktif, dibaca frontend sekali saat halaman dibuka:
    - "lokal": tanpa kuota -> SEMUA balasan tutor dibacakan suara server, di setiap ekspresi
    - "gemini": kuota 10/hari -> hanya giliran emosional (marah/koreksi/senang)
    - null: suara browser saja (termasuk saat server suara lokal belum dinyalakan)
    """
    engine = tts.engine()
    if engine == "lokal" and not tts.local_ready():
        engine = None
    return {"engine": engine}


@api("GET", auth=True)
def memory(request, user_id: int):
    """Isi panel 'Catatan tutor': memori jangka panjang agen yang tersimpan di database."""
    _user_or_404(user_id)
    return {
        "progres": db.get_pattern_progress(user_id),
        "kesalahan": db.get_error_log(user_id, limit=5),
    }
