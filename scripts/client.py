#!/usr/bin/env python3
"""Small stdlib client with a fail-closed Starter guard and resumable jobs."""
import argparse
import hashlib
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

SERVICE = "speechcore"
# Each skill asks for its own key, then the shared one, in the environment or ${CODDY_HOME}/.env.
KEY_VARIABLES = {"search": "NEURALDEEP_SEARCH_API_KEY", "ocr": "NEURALDEEP_OCR_API_KEY",
                 "images": "NEURALDEEP_IMAGES_API_KEY", "speechcore": "NEURALDEEP_SPEECHCORE_API_KEY",
                 "whisper": "NEURALDEEP_TRANSCRIPTIONS_API_KEY", "diarize": "NEURALDEEP_DIARIZATION_API_KEY"}
SHARED_KEY = "NEURALDEEP_API_KEY"
HUB = "https://api.neuraldeep.ru/v1"
SPEECH = "https://speechcore.neuraldeep.ru/api"
PRICES = "https://neuraldeep.ru/api/public/wallet-prices"
QUOTAS = {"search": "/search/quota", "ocr": "/ocr/balance", "images": "/images/quota",
          "diarize": "/audio/diarize/quota", "speechcore": "/usage"}
OPERATIONS = {"search": ("web", "tg", "crawl"), "ocr": ("extract",),
              "images": ("generate", "upscale", "background/remove", "enhance", "avatar"),
              "speechcore": ("upload",), "whisper": ("transcribe",), "diarize": ("diarize",)}
# Speech-to-text models on /v1/audio/transcriptions; each is its own public price ID.
TRANSCRIPTION_MODELS = ("gigaam-v3", "whisper-1", "whisper-podlodka-turbo")
DEFAULT_TRANSCRIPTION_MODEL = "gigaam-v3"
# Services that answer the submission directly, without a provider job to resume.
SYNCHRONOUS = {"search", "whisper", "diarize"}
# Services whose quota cost is minutes of audio, given by --minutes.
MINUTE_SERVICES = {"diarize", "whisper", "speechcore"}
# Provider limits for /v1/audio/diarize: up to 4 hours and 500 MB per file.
MAX_DIARIZE_MINUTES = 240
# Upload size limits the provider documents; the other services document none.
UPLOAD_LIMITS = {"diarize": 500 * 1000 * 1000}
# The diarization answer arrives on the POST itself, so a long file needs a long
# read timeout: a cut-off answer may already be charged and must not be resent.
REQUEST_TIMEOUT = 30


def diarize_timeout(minutes):
    return max(120, 30 * minutes)

# Field holding the provider job ID in each async submission response.
JOB_ID_FIELDS = {"images": "task_uid", "ocr": "id", "speechcore": "task_id"}
# Documented in SKILL.md; tests keep the two in sync.
POLL_INTERVAL = 2
DEFAULT_TIMEOUT = 120
# Explicit terminal failures. Any other unrecognized status keeps polling until the
# deadline: providers report intermediate states outside any fixed list.
FAILED_STATUSES = {"failed", "cancelled", "canceled", "error", "expired", "rejected"}


class Blocked(RuntimeError):
    pass


class WalletApproval(Blocked):
    """A wallet key could pay, but only the user may approve spending money."""

    def __init__(self, message, observed):
        super().__init__(message)
        self.observed = observed


class RequestError(RuntimeError):
    pass


class JobError(RuntimeError):
    pass


class PollTimeout(JobError):
    pass


def parse_dotenv_line(line):
    """One line of a .env file as (key, value), or None; the same rules as Coddy's loader."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("export "):
        line = line[len("export "):].strip()
    index = line.find("=")
    if index <= 0:
        return None
    key = line[:index].strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", key):
        return None
    raw = line[index + 1:]
    if len(raw) >= 2 and raw[0] in "\"'":
        end = raw.rfind(raw[0])
        if end > 0:
            value = raw[1:end]
            if raw[0] == '"':
                for escape, char in (("\\n", "\n"), ("\\r", "\r"), ("\\t", "\t"), ("\\\\", "\\"), ('\\"', '"')):
                    value = value.replace(escape, char)
            return key, value
    if "#" in raw:  # an inline comment after an unquoted value
        raw = raw[:raw.index("#")]
    return key, raw.strip()


def read_dotenv(home):
    """The assignments of home/.env; the first one of a name wins, as in Coddy."""
    try:
        # Coddy reads bytes line by line, so a stray non-UTF-8 byte hides nothing else.
        text = (Path(home) / ".env").read_bytes().decode("utf-8", "replace")
    except OSError:
        return {}
    values = {}
    for line in text.splitlines():
        parsed = parse_dotenv_line(line)
        if parsed:
            values.setdefault(*parsed)
    return values


def usable_keys(value):
    """The comma-separated keys of a value, without empty, null or whitespace ones."""
    if not isinstance(value, str):
        return []
    keys = [part.strip() for part in value.split(",")]
    return [k for k in keys if k and k.lower() != "null" and not any(c.isspace() for c in k)]


def resolve_keys(service=None):
    """(variable, keys) for a service: its own variable, then the shared one.

    Each variable is read from the environment, then from ${CODDY_HOME}/.env,
    the file Coddy loads at startup, so a key added there works at once. The
    first source holding a usable key wins. Keys are never printed or stored.
    """
    own = KEY_VARIABLES[service or SERVICE]
    dotenv = None
    for name in (own, SHARED_KEY):
        keys = usable_keys(os.environ.get(name))
        if not keys:
            if dotenv is None:
                try:
                    home = Path(os.environ.get("CODDY_HOME") or Path.home() / ".coddy").expanduser()
                except (RuntimeError, KeyError):  # no home directory to expand: no .env
                    dotenv = {}
                else:
                    dotenv = read_dotenv(home)
            keys = usable_keys(dotenv.get(name))
        if keys:
            return name, keys
    raise Blocked(f"No NeuralDeep key; ask the user to add {own} (or the shared {SHARED_KEY}) "
                  "to ${CODDY_HOME:-~/.coddy}/.env, never to the chat")


# What the provider documents for each HTTP status (llms-full.txt, "Лимиты и коды
# ошибок" and the SpeechCore upload errors). The helper prints these fixed texts,
# never a provider response body.
ERROR_HINTS = {
    400: "request rejected as invalid or too long",
    401: "key invalid, revoked or not subscribed to this model",
    408: "provider timed out upstream",
    422: "a parameter is outside the allowed values",
    429: "quota or rate limit reached",
    500: "provider internal error",
    502: "provider upstream unavailable",
    503: "service temporarily unavailable",
}


def explain_http_error(code, headers):
    """A sanitized one-line reason: the status, its fixed hint, and well-formed
    Retry-After seconds and X-Window values only."""
    parts = [f"HTTP {code}" + (f" ({ERROR_HINTS[code]})" if code in ERROR_HINTS else "")]
    try:
        retry = str(headers.get("Retry-After") or "").strip()
        window = str(headers.get("X-Window") or "").strip().lower()
    except AttributeError:
        retry = window = ""
    if re.fullmatch(r"\d{1,6}", retry):
        parts.append(f"retry after {int(retry)} s")
    if window in ("session", "week"):
        parts.append(f"window {window}")
    return "; ".join(parts + ["no automatic retry"])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def no_proxy_opener():
    return build_opener(ProxyHandler({}), NoRedirect())


def request(method, url, key, body=None, content_type="application/json", *, timeout=REQUEST_TIMEOUT, raw=False, opener=None):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc not in
            {"api.neuraldeep.ru", "speechcore.neuraldeep.ru", "neuraldeep.ru"}):
        raise Blocked("Unapproved API origin")
    headers = {"Content-Type": content_type}
    if hasattr(body, "read"):
        # A streamed body: its known length keeps urllib from chunked encoding.
        headers["Content-Length"] = str(len(body))
    if url != PRICES:
        headers["Authorization"] = "Bearer " + key
    req = Request(url, data=body, headers=headers, method=method)
    try:
        selected_opener = opener or (no_proxy_opener() if os.environ.get("NEURALDEEP_NO_PROXY") == "1" else build_opener(NoRedirect()))
        with selected_opener.open(req, timeout=timeout) as response:
            data = response.read()
            media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        return (data, media_type) if raw else json.loads(data)
    except HTTPError as error:
        error.close()
        raise RequestError(explain_http_error(error.code, error.headers)) from None
    except (URLError, TimeoutError, OSError, ValueError, HTTPException):
        raise RequestError("Transport or response error; no automatic retry") from None
    finally:
        if hasattr(body, "close"):
            body.close()


def price_id(service, operation, model=None):
    prefix = "image" if service == "images" else service
    if service == "whisper":
        return model or DEFAULT_TRANSCRIPTION_MODEL
    if service == "speechcore":
        return "speechcore"
    if service == "diarize":
        return "audio:diarize"
    return prefix + ":" + operation.replace("/", "_")


def guard(service, operation, limits, prices, quota, units, model=None):
    try:
        if operation not in OPERATIONS[service]:
            raise Blocked("Unsupported operation")
        if service == "whisper":
            model = model or DEFAULT_TRANSCRIPTION_MODEL
            if model not in TRANSCRIPTION_MODELS:
                raise Blocked("Unsupported transcription model")
        # Fixed texts name the failing condition; a wallet key never reaches this guard.
        if limits["key"]["billing_mode"] != "subscription":
            raise Blocked("Key billing mode is neither subscription nor wallet")
        if limits["key"]["status"] != "ok":
            raise Blocked("Requires an ok key")
        if limits["tier"] != "starter":
            raise Blocked("Requires the Starter tier for subscription billing")
        rows = [p for p in prices["prices"] if p["model"] == price_id(service, operation, model)]
        if len(rows) != 1 or rows[0].get("premium") is not False:
            raise Blocked("Operation is not explicitly non-premium in public prices")
        if type(units) is not int or units <= 0:
            raise Blocked("Positive integer quota cost required")
        if service == "diarize" and units > MAX_DIARIZE_MINUTES:
            raise Blocked("Audio longer than 4 hours is not accepted")
        if service == "whisper":
            raise Blocked(f"{model} remaining-quota endpoint unverified; subscription transcription disabled, "
                          "a wallet key can pay with the user's approval")
        if service == "speechcore":
            if any(type(quota.get(field)) is not int or quota[field] < 0
                   for field in ("used_today", "daily_limit", "remaining")):
                raise Blocked("Insufficient or invalid SpeechCore usage schema")
            if quota["remaining"] != quota["daily_limit"] - quota["used_today"]:
                raise Blocked("Insufficient or invalid SpeechCore usage schema")
            if quota["remaining"] < units:
                raise Blocked("Insufficient SpeechCore transcription quota")
            return
        if quota["tier"] != "starter":
            raise Blocked("Service quota tier differs from Starter")
        if service == "search":
            bucket = quota["crawl" if operation == "crawl" else "search"]
            if bucket["mode"] != "tier":
                raise Blocked("Search quota is not a subscription tier bucket")
            remaining = [bucket[w]["remaining"] for w in ("day", "month")]
        elif service == "images":
            remaining = [quota["img"][w]["remaining"] for w in ("day", "month")]
        elif service == "diarize":
            # This bucket reports used and limit minutes, not a remaining count.
            if quota["unit"] != "minute":
                raise Blocked("Diarization quota is not counted in minutes")
            windows = [quota[w] for w in ("day", "month")]
            if any(type(b[f]) is not int or b[f] < 0 for b in windows for f in ("used", "limit")):
                raise Blocked("Insufficient or invalid service quota")
            remaining = [b["limit"] - b["used"] for b in windows]
        else:
            remaining = [quota[w]["remaining"] for w in ("daily_pages", "monthly_pages")]
        if any(type(n) is not int or n < units for n in remaining):
            raise Blocked("Insufficient or invalid service quota")
    except (KeyError, TypeError, AttributeError):
        raise Blocked("Unrecognized limits, prices, or service quota schema") from None


def wallet_quote(service, operation, limits, prices, units, model=None):
    """What a wallet key would pay: units times the public price, checked against
    the wallet balance and the key's own spending cap. Raises Blocked otherwise.

    In wallet mode the subscription does not apply (llms-full.txt, "Цены и
    тарификация"), so no service quota is read. The estimate uses the same units
    as the subscription quota (minutes, pages counted twice for pro, operations).
    """
    try:
        if operation not in OPERATIONS[service]:
            raise Blocked("Unsupported operation")
        if service == "whisper":
            model = model or DEFAULT_TRANSCRIPTION_MODEL
            if model not in TRANSCRIPTION_MODELS:
                raise Blocked("Unsupported transcription model")
        if limits["key"]["status"] != "ok":
            raise Blocked("Requires an ok key")
        target = price_id(service, operation, model)
        rows = [p for p in prices["prices"] if p["model"] == target]
        if len(rows) != 1:
            raise Blocked("Operation has no single public price row")
        rate = rows[0].get({"unit": "unit_rub", "minute": "rub_per_min"}.get(rows[0].get("billing"), ""))
        if type(rate) not in (int, float) or not finite(rate) or rate < 0:
            raise Blocked("Operation has no usable public price for the wallet")
        if type(units) is not int or units <= 0:
            raise Blocked("Positive integer quota cost required")
        if service == "diarize" and units > MAX_DIARIZE_MINUTES:
            raise Blocked("Audio longer than 4 hours is not accepted")
        tokens = rows[0].get("out_rub_1m")
        balance = limits["wallet"]["balance_rub"]
        cap = limits["key"]["cap"]
        if not finite(balance):
            raise TypeError()
        estimate = math.ceil(round(units * rate * 100, 6)) / 100  # whole kopecks, rounded up
        if estimate > balance:
            raise Blocked(f"Wallet balance {balance:.2f} RUB is below the estimated {estimate:.2f} RUB")
        if cap is not None:
            if not isinstance(cap, dict) or type(cap.get("cap_blocked")) is not bool:
                raise TypeError()
            spend_cap, spent = cap["spend_cap_rub"], cap["spent_rub"]
            if not finite(spend_cap) or not finite(spent):
                raise TypeError()
            if cap["cap_blocked"] or (spend_cap > 0 and spent + estimate > spend_cap):
                raise Blocked("The key's spending cap does not cover the estimated cost")
    except (KeyError, TypeError, AttributeError):
        raise Blocked("Unrecognized limits, prices, or wallet schema") from None
    observed = {"observed_at": now(), "billing": "wallet", "price_id": target, "units": units,
                "rate_rub": rate, "estimate_rub": estimate, "balance_rub": balance}
    if type(tokens) in (int, float) and finite(tokens) and tokens > 0:
        # The row also prices output tokens; the provider does not say what it counts.
        observed["token_rate_rub_1m"] = tokens
    return observed


def wallet_warning(observed):
    """The text the agent shows the user before any money is spent."""
    key = observed.get("key", {})
    return (f"Key {key.get('index')} of {key.get('variable')} pays from the wallet, not a subscription: "
            f"about {observed['estimate_rub']:.2f} RUB ({observed['units']} x {observed['rate_rub']:g} RUB "
            f"for {observed['price_id']}), wallet balance {observed['balance_rub']:.2f} RUB. "
            + (f"The price row also bills output tokens at {observed['token_rate_rub_1m']:g} RUB per million, "
               "which the estimate leaves out. " if observed.get("token_rate_rub_1m") else "") +
            f"Ask the user whether to pay; only after a clear yes, run again with "
            f"--wallet-limit {observed['estimate_rub']:.2f}")


def preflight(service, operation, key, units, model=None):
    limits = request("GET", HUB + "/limits", key)
    mode = limits.get("key", {}).get("billing_mode") if isinstance(limits, dict) and isinstance(limits.get("key"), dict) else None
    if service == "speechcore" and mode == "subscription":
        quota = request("GET", SPEECH + "/usage", key)
        guard(service, operation, limits, {"prices": [{"model": "speechcore", "premium": False}]}, quota, 1, model=model)
        return {"observed_at": now(), "billing": "subscription", "endpoint": SPEECH + "/usage",
                "units_required": 1, "buckets": {k: quota[k] for k in ("used_today", "daily_limit", "remaining")},
                "usage": {k: quota[k] for k in ("used_today", "daily_limit", "remaining")}}
    prices = request("GET", PRICES, key)
    if mode == "wallet":
        return wallet_quote(service, operation, limits, prices, units, model=model)
    quota_units = 1 if service == "speechcore" else units
    quota_url = SPEECH + QUOTAS[service] if service == "speechcore" else HUB + QUOTAS[service]
    quota = request("GET", quota_url, key) if service in QUOTAS else {}
    guard(service, operation, limits, prices, quota, quota_units, model=model)
    # Persist only relevant quota fields, never the account-wide limits response.
    fields = {"search": ("search", "crawl"), "ocr": ("daily_pages", "monthly_pages"), "images": ("img",),
              "diarize": ("unit", "day", "month"), "speechcore": ("used_today", "daily_limit", "remaining")}
    observed = {"observed_at": now(), "billing": "subscription", "endpoint": quota_url,
                "units_required": quota_units, "buckets": {k: quota[k] for k in fields[service]}}
    if service == "speechcore":
        observed["usage"] = {k: quota[k] for k in fields[service]}
    return observed


def choose_key(variable, keys, operation, units, model=None, wallet_limit=None):
    """The first subscription key whose free preflight passes, else a wallet key
    the user approved, with its observation.

    A wallet key spends money, so it is used only when no subscription key fits
    and only up to `wallet_limit` roubles, the amount the user approved; without
    one it raises WalletApproval with the estimate. The observation names the
    key by variable and number, never by value, so a resume finds it again.
    """
    reasons, wallet = [], None
    for index, key in enumerate(keys, 1):
        try:
            observed = preflight(SERVICE, operation, key, units, model=model)
        except (Blocked, RequestError) as error:
            reasons.append(str(error))
            continue
        observed["key"] = {"variable": variable, "index": index}
        if observed.get("billing") == "wallet":
            wallet = wallet or (key, observed)
            reasons.append("pays from the wallet")
            continue
        return key, observed
    if wallet is not None:
        key, observed = wallet
        if wallet_limit is None:
            raise WalletApproval(wallet_warning(observed), observed)
        if observed["estimate_rub"] > wallet_limit:
            raise Blocked(f"The estimated {observed['estimate_rub']:.2f} RUB exceeds the approved "
                          f"{wallet_limit:.2f} RUB; ask the user again before paying more")
        observed["approved_limit_rub"] = wallet_limit
        return key, observed
    if len(reasons) == 1:
        raise Blocked(reasons[0])
    raise Blocked("; ".join(f"key {i}: {reason}" for i, reason in enumerate(reasons, 1)))


def resume_key(state, variable, keys):
    """The key that submitted a job, by the number its state recorded."""
    observed = state.get("quota_observed")
    record = observed.get("key") if isinstance(observed, dict) else None
    if record is None:
        return keys[0]  # a job attached with --job-id, or an older state
    index = record.get("index") if isinstance(record, dict) else None
    name = record.get("variable") if isinstance(record, dict) else None
    if name == variable and type(index) is int and 1 <= index <= len(keys):
        return keys[index - 1]
    shown = name if isinstance(name, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", name) else "an unknown variable"
    number = index if type(index) is int else "?"
    raise Blocked(f"The job was submitted with key {number} of {shown}, which is not configured now; "
                  "restore it to resume, never submit again")


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def atomic_write(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".nd-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def same_file(path, other):
    """True for the same file under another name: a symlink, a hard link or a case alias."""
    if Path(path).resolve() == Path(other).resolve():
        return True
    try:
        return os.path.samefile(path, other)
    except OSError:
        return False


def replace_denied(path):
    """True when rename(2) may not replace path: another user's file in a sticky directory."""
    try:
        target, parent = os.lstat(path), os.stat(path.parent)
    except OSError:
        return False  # nothing to replace yet
    uid = os.geteuid()
    return bool(parent.st_mode & stat.S_ISVTX) and uid != 0 and uid not in (target.st_uid, parent.st_uid)


def save_state(path, state):
    atomic_write(path, json.dumps(state, indent=2).encode())


def state_template(task_id, service):
    return {"task_id": task_id, "service": service, "provider_job_id": None,
            "status": "blocked", "artifacts": [], "quota_observed": None,
            "timeouts": {}, "errors": [], "updated_at": now()}


def new_state(path, task_id, service):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Blocked("State file already exists; keep it for reconciliation and choose a new private state path") from None
    os.close(fd)
    state = state_template(task_id, service)
    save_state(path, state)
    return state


def save_artifact(path, data, endpoint):
    atomic_write(path, data)
    return {"reference": str(path), "sha256": hashlib.sha256(data).hexdigest(),
            "provenance": {"endpoint": endpoint, "retrieved_at": now(), "trust": "untrusted_data"}}


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def check_segments(segments, label):
    """Raise ValueError unless every segment has a string `label` and 0 <= start <= end."""
    if not isinstance(segments, list):
        raise ValueError()
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get(label), str):
            raise ValueError()
        start, end = segment.get("start"), segment.get("end")
        if not finite(start) or not finite(end) or not 0 <= start <= end:
            raise ValueError()


def validate_diarization(value):
    """Raise ValueError unless value has the documented /v1/audio/diarize JSON shape."""
    if not isinstance(value, dict) or value.get("success") is False or value.get("error"):
        raise ValueError()
    if not finite(value.get("duration")) or value["duration"] < 0:
        raise ValueError()
    for field in ("num_speakers", "minutes_charged"):
        if type(value.get(field)) is not int or value[field] < 0:
            raise ValueError()
    check_segments(value.get("segments"), "speaker")
    return value


def validate_transcription(value):
    """Raise ValueError unless value is a transcription answer: text, and timed segments if any."""
    if not isinstance(value, dict) or value.get("success") is False or value.get("error"):
        raise ValueError()
    if not isinstance(value.get("text"), str):
        raise ValueError()
    if "segments" in value:
        check_segments(value["segments"], "text")
    return value


def validate_result(service, response):
    if not isinstance(response, tuple) or len(response) != 2:
        raise RequestError("Missing typed result response; resume the same provider job")
    data, media_type = response
    if not isinstance(data, bytes) or not data:
        raise RequestError("Empty or invalid result body; resume the same provider job")
    if service == "images":
        if media_type != "image/png" or len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RequestError("Result is not a PNG image; resume the same provider job")
        return data
    if media_type != "application/json":
        raise RequestError("Result is not JSON; resume the same provider job")
    try:
        value = json.loads(data)
        if not isinstance(value, dict) or value.get("success") is False or value.get("error"):
            raise ValueError()
        if service == "ocr":
            if not isinstance(value.get("content"), str):
                raise ValueError()
        elif service == "speechcore":
            if not finite(value.get("duration")) or value["duration"] < 0:
                raise ValueError()
            check_segments(value.get("segments"), "text")
        else:
            raise ValueError()
    except (ValueError, TypeError):
        raise RequestError("Invalid result schema; resume the same provider job") from None
    return data


def label_segments(diarization, transcript):
    """Label each timed transcript segment with the speaker it overlaps most.

    Both inputs are ordered by time. Ties go to the speaker who spoke first in
    the recording; a
    segment that overlaps no speaker keeps `speaker: None`; empty text is skipped.
    Returns the speakers in order of first appearance and the labeled segments.
    """
    try:
        validate_diarization(diarization)
    except (ValueError, TypeError):
        raise Blocked("Diarization input does not match the /v1/audio/diarize JSON shape") from None
    try:
        if not isinstance(transcript, dict):
            raise ValueError()
        check_segments(transcript.get("segments"), "text")
    except (ValueError, TypeError):
        raise Blocked("Transcript is not a JSON object with timed text segments") from None
    timed = sorted(diarization["segments"], key=lambda s: (s["start"], s["end"]))
    speakers = list(dict.fromkeys(s["speaker"] for s in timed))
    labeled = []
    for segment in sorted(transcript["segments"], key=lambda s: (s["start"], s["end"])):
        text = segment["text"].strip()
        if not text:
            continue
        start, end = segment["start"], segment["end"]
        overlap = dict.fromkeys(speakers, 0.0)
        for turn in timed:
            overlap[turn["speaker"]] += max(0.0, min(end, turn["end"]) - max(start, turn["start"]))
        # Microsecond rounding keeps equal overlaps equal despite float error.
        overlap = {k: round(v, 6) for k, v in overlap.items()}
        best = max(speakers, key=lambda s: overlap[s], default=None)
        speaker = best if best is not None and overlap[best] > 0 else None
        labeled.append({"speaker": speaker, "start": start, "end": end, "text": text})
    return speakers, labeled


def merge_transcript(diarization, transcript):
    """Join consecutive labeled segments of one speaker into turns."""
    speakers, labeled = label_segments(diarization, transcript)
    turns = []
    for item in labeled:
        # Unassigned segments stay apart: two unknown voices need not be one.
        if item["speaker"] is not None and turns and turns[-1]["speaker"] == item["speaker"]:
            turns[-1]["end"] = max(turns[-1]["end"], item["end"])
            turns[-1]["text"] += " " + item["text"]
        else:
            turns.append(dict(item))
    unassigned = sum(item["speaker"] is None for item in labeled)
    return {"speakers": speakers, "turns": turns, "unassigned_segments": unassigned}


def clock(ms, separator):
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}{separator}{ms % 1000:03d}"


def cues(items, separator):
    """Yield (timing, speaker, text) per item; a cue lasts at least 1 ms and fits on one line."""
    for turn in items:
        start = round(turn["start"] * 1000)
        end = max(round(turn["end"] * 1000), start + 1)
        speaker = " ".join((turn["speaker"] or "").split()) or None
        yield f"{clock(start, separator)} --> {clock(end, separator)}", speaker, " ".join(turn["text"].split())


def to_webvtt(items):
    def escape(text):
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    blocks = [f"{timing}\n" + (f"<v {escape(speaker)}>" if speaker is not None else "") + escape(text)
              for timing, speaker, text in cues(items, ".")]
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n"


def to_srt(items):
    blocks = [f"{n}\n{timing}\n" + (f"{speaker}: " if speaker is not None else "") + text
              for n, (timing, speaker, text) in enumerate(cues(items, ","), 1)]
    return "\n\n".join(blocks) + "\n"


def to_rttm(diarization, file_id):
    def token(value):
        return re.sub(r"\s+", "_", value.strip()) or "_"
    # Only the file name may carry surrogate escapes (bytes that are not UTF-8): show
    # them as U+FFFD. Speaker labels keep theirs, so a broken label fails to encode
    # and blocks, as in the other formats, instead of merging with another speaker.
    name = token(file_id.encode("utf-8", "surrogateescape").decode("utf-8", "replace"))
    return "".join(f"SPEAKER {name} 1 {s['start']:.3f} {s['end'] - s['start']:.3f} <NA> <NA> "
                   f"{token(s['speaker'])} <NA> <NA>\n" for s in diarization["segments"])


MERGE_FORMATS = ("json", "vtt", "srt", "rttm")


def merge_files(args):
    fmt = getattr(args, "format", "json")
    names = ("diarization",) if fmt == "rttm" else ("diarization", "transcript")
    sources = [Path(getattr(args, name)) for name in names]
    if any(same_file(args.output, p) for p in sources):
        raise Blocked("Output must differ from the inputs")
    raw = []
    for name, path in zip(names, sources):
        try:
            raw.append(path.read_bytes())
        except OSError:
            raise Blocked(f"Cannot read the {name} file") from None
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in zip(names, raw)}
    values = []
    for name, data in zip(names, raw):
        try:
            # Strict UTF-8, with an optional byte order mark.
            values.append(json.loads(data.decode("utf-8-sig")))
        except (ValueError, RecursionError):
            raise Blocked(f"{name.capitalize()} file is not valid UTF-8 JSON") from None
    if fmt == "rttm":
        try:
            validate_diarization(values[0])
        except (ValueError, TypeError):
            raise Blocked("Diarization input does not match the /v1/audio/diarize JSON shape") from None
        text = to_rttm(values[0], sources[0].stem)
    elif fmt in ("vtt", "srt"):
        # Subtitles keep each transcript segment's own timing.
        _, labeled = label_segments(*values)
        try:
            text = to_webvtt(labeled) if fmt == "vtt" else to_srt(labeled)
        except OverflowError:
            raise Blocked("Timestamps are too large to write as subtitles") from None
    else:
        merged = merge_transcript(*values)
        text = json.dumps(dict(merged, sources=hashes), ensure_ascii=False, indent=2)
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate escape such as "\ud83d"
        raise Blocked("Input text is not valid Unicode") from None
    try:
        artifact = save_artifact(args.output, data, "local:merge")
    except OSError:
        raise Blocked("Cannot write the merge output") from None
    artifact["provenance"]["sources"] = hashes
    return {"status": "completed", "artifacts": [artifact]}


def poll(get, status_url, result_url, success, *, timeout=DEFAULT_TIMEOUT, interval=POLL_INTERVAL):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Name the last status only when it is a plain word; never echo provider text.
            seen = "" if last is None else f"; last status {last!r}" if re.fullmatch(r"[a-z_]{1,32}", last) else "; last status unrecognized"
            raise PollTimeout(f"Polling deadline reached{seen}; resume the same provider job")
        response = get(status_url, timeout=min(30, remaining))
        status = response.get("status") if isinstance(response, dict) else None
        if not isinstance(status, str):
            raise RequestError("Status response has no status; resume the same provider job")
        if time.monotonic() >= deadline:
            raise PollTimeout("Polling deadline reached; result not fetched")
        if status == success:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PollTimeout("Polling deadline reached; result not fetched")
            return get(result_url, timeout=min(30, remaining), raw=True)
        if status in FAILED_STATUSES:
            raise JobError(f"Provider job ended with status {status!r}")
        last = status
        time.sleep(min(interval, max(0, deadline - time.monotonic())))


def speechcore_extra_urls(job_id, args):
    if getattr(args, "markdown", False):
        return (SPEECH + "/transcriptions/" + quote(job_id) + "/status",
                SPEECH + "/transcriptions/" + quote(job_id) + "/markdown", "completed")
    if getattr(args, "speakers", False):
        return (SPEECH + "/transcriptions/" + quote(job_id) + "/status",
                SPEECH + "/transcriptions/" + quote(job_id) + "/speakers?min_seconds=" + str(getattr(args, "min_seconds", 10)), "completed")
    return None


def validate_speechcore_extra(data, args):
    if not isinstance(data, tuple) or len(data) != 2 or not isinstance(data[0], bytes) or not data[0]:
        raise RequestError("Empty or invalid SpeechCore result; resume the same provider job")
    body, media_type = data
    if args.markdown:
        if media_type not in ("text/plain", "text/markdown"):
            raise RequestError("SpeechCore markdown result has an invalid media type; resume the same provider job")
        return data
    if media_type != "application/json":
        raise RequestError("SpeechCore speakers result is not JSON; resume the same provider job")
    try:
        value = json.loads(body)
        if not isinstance(value, dict) or type(value.get("speakers_count")) is not int \
                or type(value.get("active_speakers_count")) is not int \
                or not isinstance(value.get("speakers"), list):
            raise ValueError()
    except (ValueError, TypeError):
        raise RequestError("Invalid SpeechCore speakers schema; resume the same provider job") from None
    return body, media_type


def job_urls(service, job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise JobError("Missing or invalid provider job ID; reconcile before submitting again")
    if service == "images":
        url = HUB + "/images/tasks/" + quote(job_id)
        return url, url + "/result", "finished"
    if service == "ocr":
        url = HUB + "/ocr/jobs/" + quote(job_id)
        return url, url + "/result?format=markdown", "completed"
    if service == "speechcore":
        url = SPEECH + "/transcriptions/" + quote(job_id)
        return url + "/status", url, "completed"
    raise JobError(f"Synchronous {service} has no resumable job endpoint")


class UploadBody:
    """A multipart body read block by block, the way http.client sends a file.

    http.client reads it 8 KB at a time, so no copy of the file is held in
    memory and the socket timeout bounds each block rather than the whole
    upload. The file is opened before any request and exactly `size` bytes of
    it are sent, the size the caller checked; a file that shrinks meanwhile
    raises. The provider documents no resumable upload, so a broken upload is
    never continued or resent.
    """

    def __init__(self, head, file, size, tail):
        self.head, self.file, self.size, self.tail = head, file, size, tail
        self.stage, self.left = 0, size

    def __len__(self):
        return len(self.head) + self.size + len(self.tail)

    def read(self, n=-1):
        n = 8192 if n is None or n < 0 else n  # http.client's block size
        if self.stage == 0:
            self.stage = 1
            return self.head
        if self.stage == 1:
            if self.left:
                if self.file is None:
                    raise OSError("Upload body was closed")
                data = self.file.read(min(n, self.left))
                if not data:
                    self.close()
                    raise OSError("Input file shrank during the upload")
                self.left -= len(data)
                return data
            self.close()
            self.stage = 2
        if self.stage == 2:
            self.stage = 3
            return self.tail
        return b""

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None


def multipart(path, field, fields):
    boundary = uuid.uuid4().hex
    # Local names may contain quotes or line breaks; never copy them into headers.
    suffix = Path(path).suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", Path(path).suffix) else ""
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="upload{suffix}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    # Open before any request: an unreadable or irregular input must block, not
    # fail mid-upload. O_NONBLOCK keeps a FIFO from waiting for a writer.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        raise Blocked("Input file cannot be read") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):  # Linux opens a directory read-only, too
        os.close(fd)
        raise Blocked("Input file is not a regular file")
    # O_NONBLOCK only guards the open; reads must block, as some FUSE or
    # network file systems honour the flag on regular files.
    os.set_blocking(fd, True)
    file = os.fdopen(fd, "rb")
    body = UploadBody(b"".join(parts), file, info.st_size, f"\r\n--{boundary}--\r\n".encode())
    return body, "multipart/form-data; boundary=" + boundary


def speechcore_options(args):
    if SERVICE != "speechcore":
        return {}
    options = {}
    if getattr(args, "diarize", False):
        options["diarize"] = "true"
    if getattr(args, "diarize_speakers_num", None) is not None:
        options["diarize_speakers_num"] = str(args.diarize_speakers_num)
    if getattr(args, "diarize_max_speakers", None) is not None:
        options["diarize_max_speakers"] = str(args.diarize_max_speakers)
    if getattr(args, "language", None):
        options["language"] = args.language
    if getattr(args, "hotwords", None):
        options["hotwords"] = args.hotwords
    if getattr(args, "initial_prompt", None):
        options["initial_prompt"] = args.initial_prompt
    return options


def submission(args):
    payload = json.loads(Path(args.payload).read_text(encoding="utf-8")) if args.payload else {}
    if not isinstance(payload, dict):
        raise Blocked("Payload must be a JSON object")
    url = {"diarize": HUB + "/audio/diarize", "whisper": HUB + "/audio/transcriptions",
           "speechcore": SPEECH + "/upload"}.get(SERVICE, HUB + "/" + SERVICE + "/" + args.operation)
    if SERVICE == "speechcore":
        options = speechcore_options(args)
        if options:
            url += "?" + urlencode(options)
    if SERVICE == "search":
        if args.operation == "tg":
            return "GET", url + "?" + urlencode(payload), None, "application/json"
        return "POST", url, json.dumps(payload).encode(), "application/json"
    if SERVICE == "images" and args.operation == "generate":
        return "POST", url, json.dumps(payload).encode(), "application/json"
    if not args.file:
        raise Blocked("A local --file is required")
    fields = {"model_profile": args.profile} if SERVICE == "ocr" else {}
    if SERVICE == "whisper":
        fields = {"model": getattr(args, "model", None) or DEFAULT_TRANSCRIPTION_MODEL}
    if payload:
        raise Blocked("Extra multipart fields are not supported by this minimal helper")
    body, content_type = multipart(args.file, "image" if SERVICE == "images" else "file", fields)
    # The size checked here is the size streamed: the body never sends more.
    limit = UPLOAD_LIMITS.get(SERVICE)
    if limit is not None and body.size > limit:
        body.close()
        raise Blocked(f"Input file is larger than the documented {limit // 1000000} MB limit")
    return "POST", url, body, content_type


def execute(args):
    if args.command == "merge":
        return merge_files(args)
    variable, keys = resolve_keys()
    units = 1
    if SERVICE == "ocr":
        units = args.pages * (2 if args.profile == "pro" else 1)
    elif SERVICE in MINUTE_SERVICES:
        units = getattr(args, "minutes", 0)
    if args.command == "check":
        try:
            _, observed = choose_key(variable, keys, args.operation, units, model=getattr(args, "model", None),
                                     wallet_limit=getattr(args, "wallet_limit", None))
        except WalletApproval as approval:
            return {"status": "wallet_approval_required", "quota_observed": approval.observed, "errors": [str(approval)]}
        return {"status": "ready", "quota_observed": observed}
    if Path(args.state).resolve() == Path(args.output).resolve():
        raise Blocked("State and artifact paths must differ")
    if args.command == "run":
        # A paid answer must have somewhere to go and must not replace its own input.
        output = Path(args.output)
        if args.file and same_file(output, args.file):
            raise Blocked("Artifact path must differ from the input file")
        # os.path.isdir() is False on any OSError; Path.is_dir() raises EACCES before 3.13.
        if os.path.isdir(output):
            raise Blocked("Artifact path is a directory")
        # A FIFO, a socket or a device (also behind a symlink) would be replaced by
        # the answer; a dangling symlink is replaced like a missing file.
        try:
            existing = os.lstat(output)
        except OSError:
            existing = None
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            try:
                existing = os.stat(output)
            except OSError:
                existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise Blocked("Artifact path is not a regular file")
        # atomic_write() replaces the path as given, in its own (unresolved) parent.
        parent = output.absolute().parent
        # mkstemp needs write and search permission, the directory fsync read permission.
        if not os.path.isdir(parent) or not os.access(parent, os.R_OK | os.W_OK | os.X_OK):
            raise Blocked("Artifact directory is missing or not writable")
        try:
            os.lstat(output)
        except FileNotFoundError:
            # vfat, exFAT and SMB refuse some names only when they are created.
            try:
                os.close(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                os.unlink(output)
            except OSError:
                raise Blocked("Artifact path is not usable") from None
        except OSError:  # for example a name longer than the file system allows
            raise Blocked("Artifact path is not usable") from None
        if replace_denied(output.absolute()):
            raise Blocked("Artifact path belongs to another user in a sticky directory")
    if args.command == "resume":
        if SERVICE in SYNCHRONOUS:
            raise Blocked(f"Synchronous {SERVICE} has no resumable job endpoint")
        if args.job_id:
            job_urls(SERVICE, args.job_id)
            state = new_state(args.state, args.task_id, SERVICE)
            state["provider_job_id"] = args.job_id
            state["status"] = "submitted"
            save_state(args.state, state)
        else:
            state = json.loads(Path(args.state).read_text(encoding="utf-8"))
        # A hand-edited or corrupted state must block, not crash or poll.
        if (not isinstance(state, dict) or not isinstance(state.get("status"), str)
                or not isinstance(state.get("errors"), list)):
            raise Blocked("State is not resumable; reconcile without submitting again")
        if state["service"] != SERVICE or state["status"] not in {"submitted", "timed_out", "poll_error"}:
            raise Blocked("State is not resumable; reconcile without submitting again")
        key = resume_key(state, variable, keys)
    else:
        state = new_state(args.state, args.task_id, SERVICE)
    # A synchronous audio answer arrives on the POST itself, so it waits longer.
    post_timeout = diarize_timeout(units) if SERVICE in ("diarize", "whisper") and type(units) is int else REQUEST_TIMEOUT
    state["timeouts"] = {"request_seconds": post_timeout, "poll_seconds": args.timeout}
    body = None
    try:
        # A case alias of the state file only matches once the state exists.
        if same_file(args.output, args.state):
            raise Blocked("State and artifact paths must differ")
        if getattr(args, "file", None) and same_file(args.file, args.state):
            raise Blocked("Input file must differ from the state file")
        if args.command == "run":
            method, url, body, content_type = submission(args)
            key, state["quota_observed"] = choose_key(variable, keys, args.operation, units, model=getattr(args, "model", None),
                                                      wallet_limit=getattr(args, "wallet_limit", None))
            # An interruption from here until an ID is persisted requires reconciliation.
            state["status"] = "reconciliation_required"
            save_state(args.state, state)
            response = request(method, url, key, body, content_type, timeout=post_timeout)
            if SERVICE == "search":
                if not isinstance(response, dict) or response.get("success") is False or response.get("error"):
                    raise JobError("Search returned an error response")
                expected = "pages" if args.operation == "crawl" else "results"
                if not isinstance(response.get(expected), list):
                    raise JobError("Unrecognized search response")
                data = json.dumps(response, ensure_ascii=False, indent=2).encode()
                result_url = url.split("?")[0]
            elif SERVICE == "diarize":
                try:
                    validate_diarization(response)
                except (ValueError, TypeError):
                    raise JobError("Unrecognized diarization response") from None
                # ASCII escapes keep even a lone surrogate in a paid answer writable.
                data = json.dumps(response, indent=2).encode()
                result_url = url
            elif SERVICE == "whisper":
                try:
                    validate_transcription(response)
                except (ValueError, TypeError):
                    raise JobError("Unrecognized transcription response") from None
                data = json.dumps(response, indent=2).encode()
                result_url = url
            else:
                state["provider_job_id"] = response.get(JOB_ID_FIELDS[SERVICE])
                job_urls(SERVICE, state["provider_job_id"])
                state["status"] = "submitted"
                save_state(args.state, state)
        if SERVICE not in SYNCHRONOUS:
            extra_urls = speechcore_extra_urls(state["provider_job_id"], args) if SERVICE == "speechcore" else None
            status_url, result_url, success = extra_urls or job_urls(SERVICE, state["provider_job_id"])
            data = poll(lambda url, **kw: request("GET", url, key, **kw),
                        status_url, result_url, success, timeout=args.timeout)
            data = validate_speechcore_extra(data, args) if extra_urls else validate_result(SERVICE, data)
        state["artifacts"] = [save_artifact(args.output, data, result_url)]
        state["status"] = "completed"
    except WalletApproval as approval:
        # Nothing was sent; the user decides about the wallet, then a new run with --wallet-limit.
        state["status"] = "wallet_approval_required"
        state["quota_observed"] = approval.observed
        state["errors"].append(str(approval))
    except Blocked as error:
        state["status"] = "blocked"
        state["errors"].append(str(error))
    except PollTimeout as error:
        state["status"] = "timed_out"
        state["errors"].append(str(error))
    except (RequestError, JobError, OSError, ValueError, AttributeError) as error:
        if state["status"] not in {"reconciliation_required", "blocked"}:
            state["status"] = "failed" if isinstance(error, JobError) else "poll_error"
        state["errors"].append(str(error) if isinstance(error, (RequestError, JobError)) else "Local I/O or response schema error")
    finally:
        if hasattr(body, "close"):  # an upload opened but never sent
            body.close()
    state["updated_at"] = now()
    save_state(args.state, state)
    return state


def history(limit, key):
    if SERVICE != "speechcore":
        raise Blocked("history applies only to SpeechCore")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise Blocked("History limit must be an integer from 1 to 100")
    response = request("GET", f"{SPEECH}/transcriptions?limit={limit}", key)
    if not isinstance(response, list):
        raise Blocked("Unrecognized SpeechCore history schema")
    result = []
    for item in response:
        if not isinstance(item, dict) or not isinstance(item.get("task_id"), str):
            raise Blocked("Unrecognized SpeechCore history schema")
        result.append({key: item[key] for key in item if key in {"task_id", "status", "created_at", "updated_at", "duration"}})
    return {"status": "history", "transcriptions": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "run", "resume", "merge", "history"))
    parser.add_argument("operation", nargs="?", choices=OPERATIONS[SERVICE], default=OPERATIONS[SERVICE][0])
    parser.add_argument("--payload", help="JSON request file (search or image generation)")
    parser.add_argument("--file", help="Input file for OCR, image processing or diarization")
    parser.add_argument("--pages", type=int, default=0, help="Verified OCR input page count; required before upload")
    parser.add_argument("--profile", choices=("fast", "pro"), default="fast")
    parser.add_argument("--model", choices=TRANSCRIPTION_MODELS, help="Transcription model (default gigaam-v3)")
    parser.add_argument("--diarize", action="store_true", help="Enable SpeechCore speaker diarization")
    parser.add_argument("--diarize-speakers-num", type=int, help="Known SpeechCore speaker count (1-20)")
    parser.add_argument("--diarize-max-speakers", type=int, help="SpeechCore upper speaker limit (1-20)")
    parser.add_argument("--language", help="SpeechCore language code")
    parser.add_argument("--hotwords", help="SpeechCore terminology, up to 500 characters")
    parser.add_argument("--initial-prompt", help="SpeechCore context prompt, up to 2000 characters")
    parser.add_argument("--markdown", action="store_true", help="Fetch the completed SpeechCore markdown result")
    parser.add_argument("--speakers", action="store_true", help="Fetch completed SpeechCore speaker statistics")
    parser.add_argument("--min-seconds", type=int, default=10, help="Minimum active speaker duration for --speakers")
    parser.add_argument("--minutes", type=int, default=0, help="Verified audio duration in whole minutes, rounded up; required for audio services")
    parser.add_argument("--diarization", help="merge: diarization JSON from /v1/audio/diarize")
    parser.add_argument("--transcript", help="merge: transcript JSON with timed text segments")
    parser.add_argument("--format", choices=MERGE_FORMATS, help="merge output: json (default), vtt, srt, or rttm from the diarization alone")
    parser.add_argument("--state", default="job-state.json", help="Private durable state; must not exist for a new submission")
    parser.add_argument("--output", default="result.bin")
    parser.add_argument("--task-id", default="standalone")
    parser.add_argument("--job-id", help="Attach an existing provider job for read-only resume")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Polling deadline in seconds")
    parser.add_argument("--wallet-limit", type=float, help="Roubles the user approved for paying this run from the wallet")
    parser.add_argument("--limit", type=int, default=20, help="Number of SpeechCore history entries (1-100)")
    parser.add_argument("--no-proxy", action="store_true", help="Ignore HTTP(S) and SOCKS proxy environment variables")
    args = parser.parse_args()
    if args.no_proxy:
        os.environ["NEURALDEEP_NO_PROXY"] = "1"
    if args.wallet_limit is not None and (not math.isfinite(args.wallet_limit) or args.wallet_limit <= 0):
        parser.error("--wallet-limit must be a finite positive number of roubles")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    speechcore_args = (args.diarize, args.diarize_speakers_num, args.diarize_max_speakers,
                       args.language, args.hotwords, args.initial_prompt, args.markdown,
                       args.speakers)
    if any(value not in (False, None, "") for value in speechcore_args) and SERVICE != "speechcore":
        parser.error("SpeechCore options apply only to SpeechCore")
    for value, name in ((args.diarize_speakers_num, "--diarize-speakers-num"),
                        (args.diarize_max_speakers, "--diarize-max-speakers")):
        if value is not None and not 1 <= value <= 20:
            parser.error(f"{name} must be from 1 to 20")
    if args.diarize_speakers_num is not None and args.diarize_max_speakers is not None:
        parser.error("choose --diarize-speakers-num or --diarize-max-speakers")
    if args.hotwords and len(args.hotwords) > 500:
        parser.error("--hotwords must be at most 500 characters")
    if args.initial_prompt and len(args.initial_prompt) > 2000:
        parser.error("--initial-prompt must be at most 2000 characters")
    if args.min_seconds < 0:
        parser.error("--min-seconds must not be negative")
    if args.markdown and args.speakers:
        parser.error("choose --markdown or --speakers")
    if (args.markdown or args.speakers) and args.command not in ("resume", "history"):
        parser.error("--markdown and --speakers apply to resume or history")
    if args.model and SERVICE != "whisper":
        parser.error("--model applies only to transcription")
    if args.minutes and SERVICE not in MINUTE_SERVICES:
        parser.error("--minutes applies only to minute-billed services")
    if args.command == "merge" and SERVICE != "diarize":
        parser.error("merge applies only to diarization")
    if args.command != "merge" and (args.diarization or args.transcript or args.format):
        parser.error("--diarization, --transcript and --format apply only to merge")
    args.format = args.format or "json"
    if args.command == "merge" and not args.diarization:
        parser.error("merge needs --diarization")
    if args.command == "merge" and bool(args.transcript) == (args.format == "rttm"):
        parser.error("merge needs --transcript, except --format rttm, which takes none")
    try:
        if args.command == "history":
            variable, keys = resolve_keys()
            result = history(args.limit, keys[0])
        else:
            result = execute(args)
    except (Blocked, RequestError, JobError) as error:
        result = {"status": "blocked", "errors": [str(error)]}
    except (OSError, ValueError, KeyError):
        result = {"status": "blocked", "errors": ["Cannot proceed; check credentials, quota and private state. Do not resubmit an uncertain job."]}
    result = {**state_template(args.task_id, SERVICE), **result}
    print(json.dumps(result, indent=2))
    return 0 if result["status"] in {"completed", "ready", "history"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
