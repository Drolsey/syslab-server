"""Step 3.2: the inference plane. Auth, model aliases, rate limits -- no tenant.

Section 2 of the architecture plan draws the boundary this file lives inside:
"syslab-server never learns what a conversation is." This module must never
import app.context, app.tenancy, or call app.config.data_dir(), index_path()
or db.settings() -- scripts/check_gateway_isolation.py asserts that by
reading this file's source, the way scripts/check_isolation.py already
asserts the equivalent for tenant storage. A leaked GATEWAY_TOKEN should only
ever mean "someone used the GPU", never "someone read a customer's files".

Auth is deliberately its own token set (GATEWAY_TOKENS), separate from
APP_TOKEN and the tenant token system in app/tenancy.py: this plane has no
tenant to authenticate INTO. The service-token-linked-to-a-tenant model in
Section 8 of the plan is Step 4's retrieval plane, not this one.

Mostly pass-through on purpose: vLLM already speaks the OpenAI shape (Step
3.0/3.1), so there is little to translate. What this file adds that vLLM
does not have on its own: a token that is not vLLM's single static key,
per-token rate limits, and model aliasing so the website pins a name that
never has to change when the served model does (Section 13).
"""

from __future__ import annotations

import base64
import concurrent.futures
import functools
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterator

import av
import jwt
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from faster_whisper import WhisperModel, decode_audio
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict

from app import llm
from app.config import (COGNITO_DOMAIN, COGNITO_ISSUER,
                        COGNITO_MINUTES_CLIENT_ID,
                        COGNITO_MINUTES_CLIENT_SECRET,
                        COGNITO_MINUTES_GROUP, GATEWAY_RATE_LIMIT_PER_MINUTE,
                        GATEWAY_TOKENS, MINUTES_DEFAULT_GATEWAY_URL,
                        MINUTES_FEATURES, MINUTES_NOTICE_LEVEL,
                        MINUTES_NOTICE_TEXT, MODEL_ALIASES, tokens_equal)

router = APIRouter()

_requests: dict[str, list[float]] = defaultdict(list)
RATE_WINDOW_SECONDS = 60

# The Cognito pool's signing keys by kid. Re-read at most once a minute, and
# only for a kid not seen yet, so a caller sending made-up kids cannot turn
# every request into a fetch from AWS.
_jwks: dict[str, Any] = {"at": 0.0, "keys": {}}
JWKS_REFRESH_SECONDS = 60


def _cognito_configured() -> bool:
    return bool(COGNITO_ISSUER and COGNITO_MINUTES_CLIENT_ID)


def _fetch_jwks(issuer: str) -> dict:
    with urllib.request.urlopen(f"{issuer}/.well-known/jwks.json", timeout=5) as response:
        return json.loads(response.read())


def _signing_key(kid: str):
    if kid not in _jwks["keys"] and time.time() - _jwks["at"] > JWKS_REFRESH_SECONDS:
        _jwks["at"] = time.time()
        try:
            found = jwt.PyJWKSet.from_dict(_fetch_jwks(COGNITO_ISSUER))
        except Exception as e:  # network, bad JSON, no usable key: say so, not "bad token"
            raise HTTPException(503, "Could not read the Sys.Lab login's signing keys.") from e
        _jwks["keys"] = {k.key_id: k for k in found.keys}
    if not _jwks["keys"]:  # the last read failed and none ever worked: still the login's fault
        raise HTTPException(503, "Could not read the Sys.Lab login's signing keys.")
    return _jwks["keys"].get(kid)


def _cognito_user(candidate: str) -> str:
    """A Sys.Lab ACCESS token for the Meeting Minutes client, from a member of
    its group. Returns the user's sub. 401 means "sign in again", 403 means
    "signed in, but no access" -- the desktop app tells the user which."""
    try:
        kid = jwt.get_unverified_header(candidate).get("kid")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid or missing bearer token.")
    key = _signing_key(kid) if isinstance(kid, str) else None
    if key is None:
        raise HTTPException(401, "Invalid or missing bearer token.")
    try:
        claims = jwt.decode(
            candidate,
            key,
            algorithms=["RS256"],  # pinned: never trust the token's own alg
            issuer=COGNITO_ISSUER,
            leeway=60,
            # Cognito access tokens carry client_id, not aud; checked below.
            options={"require": ["exp", "iss", "sub"], "verify_aud": False},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid or missing bearer token.")
    if claims.get("token_use") != "access" or claims.get("client_id") != COGNITO_MINUTES_CLIENT_ID:
        raise HTTPException(401, "Invalid or missing bearer token.")
    groups = claims.get("cognito:groups")
    if COGNITO_MINUTES_GROUP and (not isinstance(groups, list) or COGNITO_MINUTES_GROUP not in groups):
        raise HTTPException(403, "This Sys.Lab account has no Meeting Minutes access.")
    return claims["sub"]


class ChatCompletionRequest(BaseModel):
    """Only the two fields this plane needs to read are named; everything
    else an OpenAI client sends (tools, tool_choice, temperature, max_tokens,
    stream_options, ...) passes through untouched via `extra="allow"`."""

    model_config = ConfigDict(extra="allow")
    model: str
    messages: list[dict[str, Any]]
    stream: bool = False


def _enforce_rate_limit(token: str) -> None:
    now = time.time()
    recent = [t for t in _requests[token] if now - t < RATE_WINDOW_SECONDS]
    if len(recent) >= GATEWAY_RATE_LIMIT_PER_MINUTE:
        raise HTTPException(
            429,
            f"Rate limit exceeded: {GATEWAY_RATE_LIMIT_PER_MINUTE} requests "
            f"per {RATE_WINDOW_SECONDS}s per token.",
        )
    recent.append(now)
    _requests[token] = recent


def require_gateway_token(request: Request) -> str:
    """Applied to every route in this router. Returns the rate-limit key: the
    static token, or "cognito:<sub>" for a Sys.Lab user, so one person shares
    one bucket however many access tokens they refresh through.

    Deliberately does not call context.set_tenant or anything like it: there
    is no tenant here, by design, and there must never be one. A Sys.Lab
    user's sub is a person, not a tenant, and is used for the limit only.
    """
    if not GATEWAY_TOKENS and not _cognito_configured():
        raise HTTPException(
            503,
            "The inference plane has no tokens configured. Set GATEWAY_TOKENS in .env.",
        )
    header = request.headers.get("authorization", "")
    candidate = header[7:].strip() if header.lower().startswith("bearer ") else ""
    # Constant-time against every configured token, not ==, so a wrong guess
    # takes the same time as a right one and no early return leaks which token
    # index it was compared against. Through config.tokens_equal rather than
    # hmac.compare_digest directly: compare_digest RAISES on a str holding
    # non-ASCII, so one accented letter in a bearer token used to reach a 500
    # from a caller who had not authenticated. Found in Step 4.0.
    if not candidate:
        raise HTTPException(401, "Invalid or missing bearer token.")
    if any(tokens_equal(candidate, t) for t in GATEWAY_TOKENS):
        key = candidate
    elif _cognito_configured() and candidate.count(".") == 2:
        key = f"cognito:{_cognito_user(candidate)}"
    else:
        raise HTTPException(401, "Invalid or missing bearer token.")
    _enforce_rate_limit(key)
    return key


def _clamp_output_budget(payload: dict[str, Any], real_model: str) -> None:
    """Cap max_tokens at what is actually left of the model's window.

    max_tokens is a RESERVATION, made before generation starts, out of a
    budget the prompt shares. An OpenAI client sets it from what the hosted
    models allow and has no way to know what this machine serves -- the
    website sends 32000 against a window of 8192, and vLLM rejects that
    outright: "max_tokens=32000 cannot be greater than max_model_len=8192".
    Every request, before a token is generated.

    Clamping here rather than asking the website to change is the same
    argument as the model alias next to it. The caller pins `syslab-default`
    precisely so it does not have to know what is behind it; a context window
    it must track is that knowledge coming back in through another door, and
    it would have to change again the day --max-model-len does.

    Two cases are deliberately left alone:

    - No window known (the server is down, or does not publish it). Passing
      the request through unchanged lets vLLM give its own precise error
      rather than this guessing at a limit and truncating answers a working
      server would have finished.
    - The prompt alone does not fit. That is a real failure and the caller
      needs to see it, not a silently empty answer. vLLM says so exactly.

    A clamped request is not a degraded one in the way a truncated PROMPT
    would be: nothing the caller sent is dropped. Only the ceiling on the
    reply comes down, and it comes down to the largest value that can work.
    """
    window = llm.model_window(real_model)
    if window is None:
        return
    # llm.estimate_prompt_tokens, not a local copy: app/agent.py trims history
    # against the same estimate this clamps against, and two of them would drift
    # into disagreeing about how full one window is.
    room = window - llm.estimate_prompt_tokens(
        payload.get("messages"), payload.get("tools")
    )
    if room <= 0:
        return
    # max_completion_tokens is the newer OpenAI spelling of the same field.
    # Both are honoured because a client may send either, and a clamp that
    # only knew one name would leave the other to fail exactly as before.
    for field in ("max_tokens", "max_completion_tokens"):
        requested = payload.get(field)
        if isinstance(requested, int) and requested > room:
            payload[field] = room


def _resolve_model(alias: str) -> str:
    real = MODEL_ALIASES.get(alias)
    if real is None:
        raise HTTPException(
            404,
            {
                "error": {
                    "message": f"The model `{alias}` does not exist.",
                    "type": "NotFoundError",
                    "param": "model",
                    "code": 404,
                }
            },
        )
    return real


@router.get("/v1/models", dependencies=[Depends(require_gateway_token)])
def list_models() -> dict:
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": alias, "object": "model", "created": now, "owned_by": "syslab"}
            for alias in MODEL_ALIASES
        ],
    }


@router.get("/v1/minutes/config")
def minutes_config() -> dict:
    """The Meeting Minutes desktop app's live config, read at start-up and hourly.

    No token, on purpose: a copy that is not signed in yet needs the client ID
    in order to sign in, and every value here is public (an installer could
    carry it). No rate limit either: answering costs no more than refusing
    would. Settings only -- no tenant, no storage -- so the isolation this file
    keeps is untouched. The client ID is offered only while accounts are fully
    configured, so the app never shows a sign-in this gateway would refuse.
    """
    values: dict[str, Any] = {}
    if _cognito_configured() and COGNITO_DOMAIN:
        values["cognito_client_id"] = COGNITO_MINUTES_CLIENT_ID
    if MINUTES_NOTICE_TEXT:
        values["notice"] = {"text": MINUTES_NOTICE_TEXT, "level": MINUTES_NOTICE_LEVEL}
    if MINUTES_DEFAULT_GATEWAY_URL:
        values["default_gateway_url"] = MINUTES_DEFAULT_GATEWAY_URL
    if MINUTES_FEATURES:
        values["features"] = MINUTES_FEATURES
    return {"values": values}


# What the app may send to each Cognito endpoint. Anything else is dropped, and
# client_id is always this gateway's own, so the broker can only ever act for
# the Meeting Minutes client.
_BROKER_FIELDS = {
    "token": {"grant_type", "code", "redirect_uri", "code_verifier", "refresh_token"},
    "revoke": {"token"},
}
_BROKER_GRANTS = {"authorization_code", "refresh_token"}


def _cognito_post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes, str]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, response.read(), response.headers.get("Content-Type", "application/json")
    except urllib.error.HTTPError as refused:  # Cognito's own answer, e.g. invalid_grant: pass it on
        return refused.code, refused.read(), refused.headers.get("Content-Type", "application/json")
    except (urllib.error.URLError, TimeoutError):
        raise HTTPException(502, "The Sys.Lab login could not be reached.")


@router.post("/v1/minutes/oauth2/{endpoint}")
async def minutes_oauth(endpoint: str, request: Request) -> Response:
    """The Meeting Minutes app's code exchange, refresh and revoke, with the
    client secret added here so it never ships in the installer.

    No gateway token, like Cognito's own endpoint: the caller proves itself with
    the PKCE verifier or the refresh token, which Cognito checks. The answer is
    Cognito's, status and body, never logged: it carries the user's tokens.
    shortcut: no rate limit of our own (Cognito throttles its token endpoint);
    add one keyed on the client address if this endpoint is ever abused.
    """
    if endpoint not in _BROKER_FIELDS or not (_cognito_configured() and COGNITO_DOMAIN):
        raise HTTPException(404, "Not found.")
    form = await request.form()
    fields = {name: str(value) for name, value in form.items() if name in _BROKER_FIELDS[endpoint]}
    if endpoint == "token" and fields.get("grant_type") not in _BROKER_GRANTS:
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    fields["client_id"] = COGNITO_MINUTES_CLIENT_ID
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if COGNITO_MINUTES_CLIENT_SECRET:
        pair = f"{COGNITO_MINUTES_CLIENT_ID}:{COGNITO_MINUTES_CLIENT_SECRET}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
    status, body, content_type = await run_in_threadpool(
        _cognito_post, f"{COGNITO_DOMAIN}/oauth2/{endpoint}", urllib.parse.urlencode(fields).encode(), headers)
    return Response(body, status_code=status, media_type=content_type, headers={"Cache-Control": "no-store"})


def _relabel_stream(response, alias: str) -> Iterator[str]:
    """Re-emit vLLM's SSE stream, except the model field: the caller asked for
    an alias and must see that alias in every chunk, not the real model name
    behind it. Section 13's "changing the model edits one file on one machine
    and changes nothing" only holds if the caller never sees the real name.
    """
    for chunk in _iter_sse(response):
        chunk["model"] = alias
        yield f"data: {json.dumps(chunk)}\n\n"
    yield "data: [DONE]\n\n"


def _iter_sse(response) -> Iterator[dict]:
    for raw_line in response:
        line = raw_line.decode("utf-8").strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if data == "[DONE]":
            return
        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            continue


@router.post("/v1/chat/completions", dependencies=[Depends(require_gateway_token)])
def chat_completions(body: ChatCompletionRequest):
    alias = body.model
    real_model = _resolve_model(alias)

    payload = body.model_dump()
    payload["model"] = real_model
    # Same default as app/llm.py's agent-facing chat(): Qwen3 thinks by
    # default and will burn a token budget on it (Step 3.0, Finding 2). A
    # caller that wants thinking on can still set chat_template_kwargs
    # itself; this only supplies the default when they did not.
    payload.setdefault("chat_template_kwargs", {"enable_thinking": False})
    llm.apply_sampling_defaults(payload)
    _clamp_output_budget(payload, real_model)
    if payload.get("stream"):
        payload.setdefault("stream_options", {"include_usage": True})

    try:
        response = llm.raw_request(payload)
    except llm.LlmError as exc:
        raise HTTPException(503, str(exc)) from exc

    if not payload.get("stream"):
        raw_body = response.read().decode("utf-8")
        try:
            result = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise HTTPException(502, "The model server returned something that is not JSON.") from exc
        result["model"] = alias
        return JSONResponse(result)

    return StreamingResponse(_relabel_stream(response, alias), media_type="text/event-stream")


# Speech for the Meeting Minutes phone app, which cannot run whisper itself.
# docs/plans/step-06-speech.md has why it is faster-whisper on the CPU.
WHISPER_MODEL = "Systran/faster-whisper-base.en"
WHISPER_REVISION = "3d3d5dee26484f91867d81cb899cfcf72b96be6c"
# Not ~/.cache/huggingface: on syslab that is the vLLM containers' bind mount, written by root.
WHISPER_CACHE = Path.home() / ".cache" / "faster-whisper"
WHISPER_THREADS = 8
MAX_RECORDING_SECONDS = 2 * 60 * 60
KEEPALIVE_SECONDS = 15
_transcribing = threading.Lock()
_speech = concurrent.futures.ThreadPoolExecutor(max_workers=1)


@functools.cache
def _whisper() -> WhisperModel:
    return WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                        cpu_threads=WHISPER_THREADS, revision=WHISPER_REVISION,
                        download_root=str(WHISPER_CACHE))


def _vocabulary_prompt(vocabulary: str) -> str | None:
    """The app's Vocabulary setting as one line, as the desktop app sends it to whisper.cpp."""
    terms = [t.strip() for t in re.split(r"[,\n;]", vocabulary) if t.strip()]
    return f"{', '.join(terms)}." if terms else None


def _transcribe(audio, vocabulary: str | None, carry_text: bool) -> list[dict]:
    # hotwords, not initial_prompt: it goes into every 30 s window, like whisper.cpp's --carry-initial-prompt.
    segments, _ = _whisper().transcribe(audio, language="en", hotwords=vocabulary,
                                        condition_on_previous_text=carry_text)
    return [{"start_ms": round(s.start * 1000), "end_ms": round(s.end * 1000), "text": s.text.strip()}
            for s in segments]


def _looping(rows: list[dict]) -> bool:
    """whisper's known failure: the same line of three or more words, five or more times in a row."""
    return any(len(rows[i]["text"].split()) >= 3 and all(r["text"] == rows[i]["text"] for r in rows[i:i + 5])
               for i in range(len(rows) - 4))


def _transcribe_once(audio, vocabulary: str | None) -> list[dict]:
    try:
        rows = _transcribe(audio, vocabulary, carry_text=True)
        if _looping(rows):
            # The desktop retries with another thread count; here the usual cure for a loop is used instead:
            # not feeding whisper its own last lines.
            rows = _transcribe(audio, vocabulary, carry_text=False)
        return rows
    finally:
        _transcribing.release()


def _answer_when_done(work: concurrent.futures.Future) -> Iterator[bytes]:
    """Spaces until the transcript is ready, then the JSON. Cloudflare drops a request
    whose origin sends nothing for 100 s (error 524), and an hour of audio takes longer;
    leading whitespace is valid JSON, so the answer is still a plain JSON body."""
    while True:
        try:
            rows = work.result(timeout=KEEPALIVE_SECONDS)
            break
        except TimeoutError:
            yield b" "
    yield json.dumps({"segments": rows}).encode()


@router.post("/v1/minutes/transcribe", dependencies=[Depends(require_gateway_token)])
def minutes_transcribe(file: UploadFile, prompt: str = Form("")):
    """One recording from the phone app to timed lines. One at a time: a second
    caller gets 503 rather than slowing both. The upload is a temporary file that
    is gone once closed, after decoding, whatever the outcome; no transcript text is logged."""
    if not _transcribing.acquire(blocking=False):
        file.file.close()
        raise HTTPException(503, "Another recording is being transcribed. Try again in a few minutes.")
    try:
        try:
            with av.open(file.file, "r") as container:  # the stated length first, before decoding hours of audio
                stated = (container.duration or 0) / av.time_base
            file.file.seek(0)
            audio = decode_audio(file.file) if stated <= MAX_RECORDING_SECONDS else None
        except (av.error.FFmpegError, IndexError):  # nothing PyAV can read, or no audio stream in it
            raise HTTPException(415, "This file could not be read as audio.")
        # decoded length too (16 kHz), for files that do not state theirs
        if audio is None or len(audio) > MAX_RECORDING_SECONDS * 16000:
            raise HTTPException(413, "Recordings over 2 hours cannot be transcribed.")
        work = _speech.submit(_transcribe_once, audio, _vocabulary_prompt(prompt))  # releases the lock when done
    except BaseException:
        _transcribing.release()
        raise
    finally:
        file.file.close()
    # no-transform: Cloudflare does not compress it, so the spaces are not held back in a buffer
    return StreamingResponse(_answer_when_done(work), media_type="application/json",
                             headers={"Cache-Control": "no-store, no-transform"})
