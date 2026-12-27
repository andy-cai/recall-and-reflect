"""Application configuration.

Everything here is local-only by design. The app never talks to any remote
service except a *local* Ollama instance on this machine.
"""

import os
from pathlib import Path


def load_dotenv(path: Path) -> None:
    """Tiny .env loader (KEY=VALUE lines) so secrets like GEMINI_API_KEY can live
    in a git-ignored file instead of the shell environment. Real environment
    variables always win; this never overrides one."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv(Path(__file__).resolve().parent.parent / ".env")

APP_NAME = "Recall"
APP_VERSION = "0.1.0"

# --- Paths ---
APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent
DATA_DIR = ROOT_DIR / "data"
WEB_DIR = ROOT_DIR / "web"
SEEDS_DIR = ROOT_DIR / "seeds"

DATA_DIR.mkdir(exist_ok=True)

# DB path can be overridden (e.g. for tests) via RR_DB_PATH.
DB_PATH = Path(os.environ["RR_DB_PATH"]) if os.environ.get("RR_DB_PATH") else DATA_DIR / "recall.db"

# --- Server ---
HOST = "127.0.0.1"   # loopback only — not reachable from the network
PORT = int(os.environ.get("RR_PORT", "8765") or 8765)   # run.py moves to the next free port if Windows has this one reserved

# --- Ollama (local only) ---
# The address, not "localhost": Windows tries IPv6 first for that name, and Ollama
# listens on IPv4, so every call would wait out a refused connection.
OLLAMA_BASE_URL = "http://127.0.0.1:11434"

# Preferred local generation/grading model. Falls back to whatever local
# instruct model is installed if this exact tag is missing.
# qwen3.5:9b (~6.6 GB) fits an 8 GB GPU entirely; qwen3.5:4b below that;
# gemma4:26b (MoE) on 16 GB; qwen3.8:27b on 24 GB+. See web/js/models-info.js.
DEFAULT_MODEL = "qwen3.5:9b"
EMBED_MODEL = "nomic-embed-text"

# --- Cloud assist (strictly opt-in) ---
# Used ONLY where you explicitly choose it: "Improve with Gemini" on a card
# (per click) and Reflect's Private/Gemini switch (per session). Off by
# default; requires GEMINI_API_KEY (free tier at https://aistudio.google.com)
# AND the Settings toggle. Reviews, grading and embeddings never touch the
# cloud; People and private topics are refused server-side.
# Google retires Gemini models roughly yearly (gemini-2.5-flash: shutdown
# 2026-10-16), so the live list comes from the API's models endpoint
# (cloud.available_models); these are only the preference order and the
# fallback when that listing can't be fetched. Replacement named by Google's
# deprecations page: gemini-3.5-flash.
CLOUD_DEFAULT_MODEL = "gemini-3.5-flash"
CLOUD_MODELS = ("gemini-3.5-flash", "gemini-3.5-flash-lite")
CLOUD_MODELS_TTL_S = 6 * 3600   # how long a fetched model list is trusted
CLOUD_MODELS_RETRY_S = 300      # page loads retry a failed listing no more often than this
CLOUD_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

# Default style for generated questions/answers — editable in Settings.
DEFAULT_GEN_STYLE = (
    "Root answers in the physics: name the governing equation, the physical "
    "mechanism behind it, and the condition where it breaks down. Prefer "
    "why/how/when-does-it-fail questions over definition recall. Use $...$ "
    "TeX for math."
)

# Models that run in Ollama's CLOUD are blocked: they would send your notes
# off-device, which violates the local-only promise. Any tag matching these
# substrings is refused. Ollama names them both ways ("gpt-oss:120b-cloud" and
# "gemma4:cloud"); /api/tags also marks them with remote_host / remote_model,
# which llm.local_models() checks too, so a future naming scheme can't slip by.
CLOUD_MODEL_MARKERS = ("-cloud", ":cloud", "cloud)")

OLLAMA_TIMEOUT = 180.0         # seconds for a full (non-stream) generation (cold model loads are slow)
OLLAMA_CONNECT_TIMEOUT = 4.0   # seconds to detect "is Ollama up?"
OLLAMA_STATUS_TTL_S = 15.0     # page loads reuse the last "is Ollama up?" answer this long
OLLAMA_STATUS_WAIT_S = 0.3     # …and never wait longer than this for a new one
OLLAMA_KEEP_ALIVE = "30m"      # keep the model warm between interactions

# Context window requested on EVERY call (and the warm-up). Ollama's own default
# is only 4k on GPUs under 24 GB, which a Reflect transcript plus a reasoning
# trace can overflow, silently dropping the system prompt. One fixed value for
# both models on purpose: Ollama reloads a model whenever num_ctx changes, which
# would stall reviews. 8k fits an 8 GB laptop GPU with a 4-9B model; raise it
# with RR_NUM_CTX=16384 on a bigger card. App inputs are capped to fit within it.
OLLAMA_NUM_CTX = max(2048, int(os.environ.get("RR_NUM_CTX", "8192") or 8192))

# --- Spaced repetition defaults (overridable in Settings) ---
DEFAULT_DAILY_TARGET = 20
DEFAULT_DESIRED_RETENTION = 0.90   # FSRS target recall probability
DEFAULT_NEW_PER_DAY = 10           # max brand-new cards introduced per day

# A leech: a card that has lapsed (rated Again from the review state) this
# many times. It is flagged for a rewrite, never auto-suspended; rewriting its
# text resets the count.
LEECH_LAPSES = 4

# --- Exam-date mode (per subject; rules in app/core/exam.py) ---
EXAM_RAMP_DAYS = 21           # retention ramps up linearly over the last N days
EXAM_RETENTION_BOOST = 0.07   # ... from the target to target + boost
EXAM_RETENTION_CAP = 0.95     # ... but never above this
EXAM_CAP_LEAD_DAYS = 1        # no interval runs past this many days before the exam
EXAM_PRIORITY_DAYS = 7        # final stretch: the subject's weak due cards go first
EXAM_PRIORITY_RECALL = 0.85   # "weak" = recall chance below this
EXAM_SHOW_DAYS = 30           # Today shows "Exam in N days" inside this window

# --- Reminders ---
NOTIFY_CHECK_INTERVAL_MIN = 30
NOTIFY_COOLDOWN_MIN = 180
