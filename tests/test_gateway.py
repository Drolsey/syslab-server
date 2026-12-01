"""Tests for the inference plane, with vLLM replaced.

What is under test is the gateway around the model server: does an unknown
token get in, does an alias reach the real model name, does the caller ever
see that real name, and does this plane stay incapable of resolving a tenant.
The model server itself is not under test -- llm.raw_request is replaced.
"""

from __future__ import annotations

import base64
import io
import json
import urllib.error
import urllib.parse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import config, gateway, llm, main

GATEWAY_TOKEN = "a-gateway-token-long-enough"
REAL_MODEL = "Qwen/Qwen3-14B-AWQ"
ALIAS = "syslab-default"


@pytest.fixture(autouse=True)
def gateway_config(monkeypatch):
    monkeypatch.setattr(config, "GATEWAY_TOKENS", {GATEWAY_TOKEN})
    monkeypatch.setattr(gateway, "GATEWAY_TOKENS", {GATEWAY_TOKEN})
    monkeypatch.setattr(gateway, "MODEL_ALIASES", {ALIAS: REAL_MODEL})
    monkeypatch.setattr(gateway, "GATEWAY_RATE_LIMIT_PER_MINUTE", 60)
    # The context window is asked of the live model server, which no test may
    # reach. None is the honest default here and it is also the safe one: an
    # unknown window means the gateway clamps nothing, so every test below
    # sees the payload it actually sent. The tests that are ABOUT clamping
    # set a window of their own.
    monkeypatch.setattr(llm, "model_window", lambda model: None)
    # Sys.Lab accounts off unless a test turns them on, whatever .env says.
    monkeypatch.setattr(gateway, "COGNITO_ISSUER", "")
    gateway._requests.clear()
    yield


@pytest.fixture
def client():
    signed_in = TestClient(main.app)
    signed_in.headers.update({"Authorization": f"Bearer {GATEWAY_TOKEN}"})
    return signed_in


@pytest.fixture
def stranger():
    return TestClient(main.app)


class FakeResponse:
    """Stands in for the urlopen response llm.raw_request returns."""

    def __init__(self, body: str = "", lines: list[str] | None = None):
        self._body = body.encode("utf-8")
        self._lines = [line.encode("utf-8") for line in (lines or [])]

    def read(self):
        return self._body

    def __iter__(self):
        return iter(self._lines)


def completion(model: str = REAL_MODEL) -> str:
    return json.dumps(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "model": model,
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        }
    )


def capture_payload(monkeypatch, response: FakeResponse) -> dict:
    """Replace the upstream call and record the payload it was handed."""
    seen: dict = {}

    def fake_raw_request(payload, timeout=None):
        seen.update(payload)
        return response

    monkeypatch.setattr(llm, "raw_request", fake_raw_request)
    return seen


ASK = {"model": ALIAS, "messages": [{"role": "user", "content": "hi"}]}


# --- the door -------------------------------------------------------------

def test_no_token_is_refused(stranger):
    assert stranger.post("/v1/chat/completions", json=ASK).status_code == 401


def test_a_wrong_token_is_refused(stranger):
    stranger.headers.update({"Authorization": "Bearer not-the-right-token"})
    assert stranger.post("/v1/chat/completions", json=ASK).status_code == 401


def test_models_needs_a_token_too(stranger):
    assert stranger.get("/v1/models").status_code == 401


def test_with_no_tokens_configured_the_plane_refuses_everyone(monkeypatch, client):
    monkeypatch.setattr(gateway, "GATEWAY_TOKENS", set())
    response = client.post("/v1/chat/completions", json=ASK)
    assert response.status_code == 503


# --- Sys.Lab accounts (Cognito access tokens) -----------------------------
#
# Keys are made here; nothing reaches AWS. _fetch_jwks is the one seam.

ISSUER = "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_TESTPOOL"
MINUTES_CLIENT = "minutes-desktop-client"
GROUP = "meeting-minutes"
LOGIN = "https://auth.example.com"
SECRET = "minutes-client-secret"


def _rsa_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _rsa_key()
OTHER_KEY = _rsa_key()


@pytest.fixture
def cognito(monkeypatch):
    """Accounts on, with one signing key published as kid "k1". Returns the
    list of JWKS fetches, so a test can count them."""
    from jwt.algorithms import RSAAlgorithm

    jwk = RSAAlgorithm.to_jwk(SIGNING_KEY.public_key(), as_dict=True) | {"kid": "k1", "alg": "RS256", "use": "sig"}
    fetches = []

    def fetch(issuer):
        fetches.append(issuer)
        return {"keys": [jwk]}

    monkeypatch.setattr(gateway, "COGNITO_ISSUER", ISSUER)
    monkeypatch.setattr(gateway, "COGNITO_MINUTES_CLIENT_ID", MINUTES_CLIENT)
    monkeypatch.setattr(gateway, "COGNITO_MINUTES_GROUP", GROUP)
    monkeypatch.setattr(gateway, "COGNITO_DOMAIN", LOGIN)
    monkeypatch.setattr(gateway, "COGNITO_MINUTES_CLIENT_SECRET", SECRET)
    monkeypatch.setattr(gateway, "_fetch_jwks", fetch)
    monkeypatch.setattr(gateway, "_jwks", {"at": 0.0, "keys": {}})
    return fetches


def access_token(key=SIGNING_KEY, kid="k1", alg="RS256", **overrides) -> str:
    import time as clock

    import jwt

    now = int(clock.time())
    claims = {
        "iss": ISSUER, "sub": "user-1", "client_id": MINUTES_CLIENT, "token_use": "access",
        "cognito:groups": [GROUP], "iat": now, "exp": now + 3600, "scope": "openid email profile",
    } | overrides
    claims = {k: v for k, v in claims.items() if v is not None}  # None drops a claim
    return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


def ask_with(stranger, token):
    stranger.headers.update({"Authorization": f"Bearer {token}"})
    return stranger.post("/v1/chat/completions", json=ASK)


def test_a_sys_lab_member_gets_in(cognito, stranger, monkeypatch):
    capture_payload(monkeypatch, FakeResponse(completion()))
    assert ask_with(stranger, access_token()).status_code == 200


def test_static_tokens_still_work_with_accounts_on(cognito, client, monkeypatch):
    capture_payload(monkeypatch, FakeResponse(completion()))
    assert client.post("/v1/chat/completions", json=ASK).status_code == 200


def test_accounts_alone_are_enough_to_open_the_plane(cognito, stranger, monkeypatch):
    monkeypatch.setattr(gateway, "GATEWAY_TOKENS", set())
    capture_payload(monkeypatch, FakeResponse(completion()))
    assert ask_with(stranger, access_token()).status_code == 200


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: access_token(key=OTHER_KEY), id="signed-by-someone-else"),
        pytest.param(lambda: access_token(kid="unknown"), id="unknown-kid"),
        pytest.param(lambda: access_token(iss="https://cognito-idp.eu-west-1.amazonaws.com/other"), id="other-pool"),
        pytest.param(lambda: access_token(client_id="another-sys-lab-product"), id="other-app-client"),
        pytest.param(lambda: access_token(token_use="id"), id="id-token"),
        pytest.param(lambda: access_token(exp=1), id="expired"),
        pytest.param(lambda: access_token(exp=None), id="no-expiry"),
        pytest.param(lambda: access_token(key="a-shared-secret-long-enough-for-hmac", alg="HS256"), id="hs256"),
        pytest.param(lambda: "not.a.jwt", id="three-dots-of-garbage"),
    ],
)
def test_a_token_that_is_not_a_minutes_access_token_is_refused(cognito, stranger, token):
    assert ask_with(stranger, token()).status_code == 401


@pytest.mark.parametrize("groups", [[], ["dashboard-users"], None, "meeting-minutes"])
def test_a_signed_in_user_outside_the_group_is_told_so(cognito, stranger, groups):
    response = ask_with(stranger, access_token(**{"cognito:groups": groups}))
    assert response.status_code == 403  # not 401: signing in again would not help


@pytest.mark.parametrize("groups", [[], None])
def test_with_no_group_set_any_signed_in_user_is_let_in(cognito, stranger, monkeypatch, groups):
    monkeypatch.setattr(gateway, "COGNITO_MINUTES_GROUP", "")
    capture_payload(monkeypatch, FakeResponse(completion()))
    assert ask_with(stranger, access_token(**{"cognito:groups": groups})).status_code == 200


def test_made_up_kids_do_not_turn_every_request_into_a_fetch(cognito, stranger):
    for n in range(5):
        ask_with(stranger, access_token(kid=f"made-up-{n}"))
    assert len(cognito) == 1


def test_an_unreachable_login_service_is_a_503_not_a_bad_token(cognito, stranger, monkeypatch):
    def down(issuer):
        raise OSError("connection refused")

    monkeypatch.setattr(gateway, "_fetch_jwks", down)
    assert ask_with(stranger, access_token()).status_code == 503
    assert ask_with(stranger, access_token()).status_code == 503  # and still, inside the back-off


def test_one_user_shares_one_rate_limit_across_access_tokens(cognito, stranger, monkeypatch):
    monkeypatch.setattr(gateway, "GATEWAY_RATE_LIMIT_PER_MINUTE", 2)
    capture_payload(monkeypatch, FakeResponse(completion()))
    assert ask_with(stranger, access_token(jti="a")).status_code == 200
    assert ask_with(stranger, access_token(jti="b")).status_code == 200
    assert ask_with(stranger, access_token(jti="c")).status_code == 429
    assert ask_with(stranger, access_token(sub="user-2")).status_code == 200


# --- the Meeting Minutes app's live config ---------------------------------
# Public on purpose (a copy that is not signed in needs the client ID to sign
# in), and built from settings only.

@pytest.fixture
def minutes(monkeypatch):
    """Every MINUTES_* setting off, whatever .env says. Returns a setter."""
    for name, off in [("MINUTES_NOTICE_TEXT", ""), ("MINUTES_NOTICE_LEVEL", "warn"),
                      ("MINUTES_DEFAULT_GATEWAY_URL", ""), ("MINUTES_FEATURES", {})]:
        monkeypatch.setattr(gateway, name, off)
    return lambda name, value: monkeypatch.setattr(gateway, name, value)


def test_the_minutes_config_needs_no_token_and_is_empty_when_nothing_is_set(minutes, stranger):
    response = stranger.get("/v1/minutes/config")
    assert response.status_code == 200
    assert response.json() == {"values": {}}


def test_each_minutes_setting_reaches_its_key(minutes, cognito, stranger):
    minutes("MINUTES_NOTICE_TEXT", "The gateway is down for maintenance tonight.")
    minutes("MINUTES_NOTICE_LEVEL", "bad")
    minutes("MINUTES_DEFAULT_GATEWAY_URL", "https://ai.example.com/v1")
    minutes("MINUTES_FEATURES", {"record": False})
    response = stranger.get("/v1/minutes/config")
    assert response.json() == {"values": {
        "cognito_client_id": MINUTES_CLIENT,
        "notice": {"text": "The gateway is down for maintenance tonight.", "level": "bad"},
        "default_gateway_url": "https://ai.example.com/v1",
        "features": {"record": False},
    }}
    assert GATEWAY_TOKEN not in response.text


def test_the_client_id_is_offered_only_while_accounts_are_fully_on(minutes, stranger, monkeypatch):
    # Client ID set, issuer not (the autouse fixture clears it): this gateway would
    # refuse the tokens, so the app must not be told to show a sign-in.
    monkeypatch.setattr(gateway, "COGNITO_MINUTES_CLIENT_ID", MINUTES_CLIENT)
    assert "cognito_client_id" not in stranger.get("/v1/minutes/config").json()["values"]


@pytest.mark.parametrize("raw, expected", [
    ("", {}),
    ('{"record": true, "live": false}', {"record": True, "live": False}),
    ("not json", {}),
    ("[true]", {}),
    ('{"record": 1}', {}),
])
def test_malformed_minutes_features_are_left_out(raw, expected):
    assert config._minutes_features(raw) == expected


def test_a_bad_minutes_level_becomes_warn_and_a_plain_http_default_is_left_out():
    assert config._minutes_level("bad") == "bad"
    assert config._minutes_level("loud") == "warn"
    assert config._minutes_level("") == "warn"
    assert config._minutes_url("https://ai.example.com/v1") == "https://ai.example.com/v1"
    assert config._minutes_url("http://ai.example.com/v1") == ""


# --- aliases --------------------------------------------------------------

def test_models_advertises_the_alias_not_the_real_name(client):
    body = client.get("/v1/models").json()
    names = [m["id"] for m in body["data"]]
    assert names == [ALIAS]
    assert REAL_MODEL not in names


def test_the_alias_is_swapped_for_the_real_model_upstream(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json=ASK)
    assert seen["model"] == REAL_MODEL


def test_the_caller_is_told_the_alias_it_asked_for(client, monkeypatch):
    capture_payload(monkeypatch, FakeResponse(completion()))
    body = client.post("/v1/chat/completions", json=ASK).json()
    # The whole point of aliasing: swapping the served model must not change
    # anything the website has configured, so it must never see the real name.
    assert body["model"] == ALIAS


def test_an_unknown_model_is_a_404(client, monkeypatch):
    capture_payload(monkeypatch, FakeResponse(completion()))
    response = client.post(
        "/v1/chat/completions", json={**ASK, "model": "some-model-nobody-configured"}
    )
    assert response.status_code == 404


# --- pass-through ---------------------------------------------------------

def test_tools_and_extra_fields_reach_the_model_server(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {}}}]
    client.post(
        "/v1/chat/completions",
        json={**ASK, "tools": tools, "tool_choice": "auto", "temperature": 0.2, "max_tokens": 50},
    )
    assert seen["tools"] == tools
    assert seen["tool_choice"] == "auto"
    assert seen["temperature"] == 0.2
    assert seen["max_tokens"] == 50


def test_thinking_is_off_unless_the_caller_asks_for_it(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json=ASK)
    assert seen["chat_template_kwargs"] == {"enable_thinking": False}


def test_a_caller_can_turn_thinking_back_on(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post(
        "/v1/chat/completions",
        json={**ASK, "chat_template_kwargs": {"enable_thinking": True}},
    )
    assert seen["chat_template_kwargs"] == {"enable_thinking": True}


def test_sampling_defaults_are_gemmas_in_either_mode(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json=ASK)
    assert (seen["temperature"], seen["top_p"], seen["top_k"]) == (1.0, 0.95, 64)

    client.post("/v1/chat/completions", json={**ASK, "chat_template_kwargs": {"enable_thinking": True}})
    assert (seen["temperature"], seen["top_p"], seen["top_k"]) == (1.0, 0.95, 64)


def test_caller_sampling_wins_over_the_defaults(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json={**ASK, "temperature": 0.2, "top_k": 5})
    assert (seen["temperature"], seen["top_k"], seen["top_p"]) == (0.2, 5, 0.95)
    assert "presence_penalty" not in seen


def test_the_usage_block_survives_the_round_trip(client, monkeypatch):
    capture_payload(monkeypatch, FakeResponse(completion()))
    body = client.post("/v1/chat/completions", json=ASK).json()
    assert body["usage"]["total_tokens"] == 6


def test_a_model_server_that_is_down_is_a_503(client, monkeypatch):
    def refuse(payload, timeout=None):
        raise llm.LlmError("Cannot reach the model server.")

    monkeypatch.setattr(llm, "raw_request", refuse)
    assert client.post("/v1/chat/completions", json=ASK).status_code == 503


# --- streaming ------------------------------------------------------------

def chunk(model: str = REAL_MODEL, content: str = "hi") -> str:
    return "data: " + json.dumps(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": {"content": content}}],
        }
    )


def test_a_streamed_response_relabels_every_chunk(client, monkeypatch):
    capture_payload(
        monkeypatch,
        FakeResponse(lines=[chunk(content="he"), chunk(content="llo"), "data: [DONE]"]),
    )
    response = client.post("/v1/chat/completions", json={**ASK, "stream": True})
    assert response.status_code == 200

    chunks = [
        json.loads(line[len("data:"):].strip())
        for line in response.text.splitlines()
        if line.startswith("data:") and "[DONE]" not in line
    ]
    assert chunks, "no chunks came back"
    assert all(c["model"] == ALIAS for c in chunks)
    assert "".join(c["choices"][0]["delta"]["content"] for c in chunks) == "hello"


def test_a_streamed_response_terminates_with_done(client, monkeypatch):
    capture_payload(monkeypatch, FakeResponse(lines=[chunk(), "data: [DONE]"]))
    response = client.post("/v1/chat/completions", json={**ASK, "stream": True})
    # An OpenAI client reads until this sentinel; without it, it waits forever.
    assert response.text.rstrip().endswith("data: [DONE]")


def test_streaming_asks_for_usage(client, monkeypatch):
    seen = capture_payload(monkeypatch, FakeResponse(lines=["data: [DONE]"]))
    client.post("/v1/chat/completions", json={**ASK, "stream": True})
    assert seen["stream_options"] == {"include_usage": True}


# --- the output budget ----------------------------------------------------
#
# The website sends max_tokens: 32000 (lib/agent/index.ts) against a window of
# 8192, and vLLM rejects that outright before generating anything. Confirmed
# against the live server, not inferred: "max_tokens=32000 cannot be greater
# than max_model_len=max_total_tokens=8192". Without the clamp, every message
# from the website is an HTTP 400.

def window(monkeypatch, tokens: int | None):
    monkeypatch.setattr(llm, "model_window", lambda model: tokens)


def test_an_impossible_max_tokens_is_brought_down_to_what_fits(client, monkeypatch):
    window(monkeypatch, 8192)
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json={**ASK, "max_tokens": 32000})
    assert seen["max_tokens"] < 8192
    assert seen["max_tokens"] > 0


def test_a_max_tokens_that_already_fits_is_left_alone(client, monkeypatch):
    """The clamp is a ceiling, not a policy. A caller asking for less than the
    room available must get exactly what it asked for."""
    window(monkeypatch, 8192)
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json={**ASK, "max_tokens": 100})
    assert seen["max_tokens"] == 100


def test_a_caller_that_names_no_ceiling_is_still_given_none(client, monkeypatch):
    """vLLM's own default is already "whatever is left", which is the right
    answer. Filling the field in would be this plane inventing a limit."""
    window(monkeypatch, 8192)
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json=ASK)
    assert "max_tokens" not in seen


def test_a_long_conversation_leaves_less_room_than_a_short_one(client, monkeypatch):
    """Why a fixed number would be wrong: the prompt and the answer share one
    budget, so what fits depends on the conversation so far."""
    window(monkeypatch, 8192)

    short = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json={**ASK, "max_tokens": 32000})
    after_short = short["max_tokens"]

    long_history = [{"role": "user", "content": "x" * 6000}]
    verbose = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post(
        "/v1/chat/completions",
        json={"model": ALIAS, "messages": long_history, "max_tokens": 32000},
    )
    assert verbose["max_tokens"] < after_short


def test_the_newer_field_name_is_clamped_too(client, monkeypatch):
    window(monkeypatch, 8192)
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json={**ASK, "max_completion_tokens": 32000})
    assert seen["max_completion_tokens"] < 8192


def test_an_unknown_window_clamps_nothing(client, monkeypatch):
    """The model server is down or does not publish max_model_len. Guessing a
    window here would truncate answers on a server that would have finished
    them; passing through lets vLLM give its own precise error instead."""
    window(monkeypatch, None)
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json={**ASK, "max_tokens": 32000})
    assert seen["max_tokens"] == 32000


def test_a_prompt_too_big_for_the_window_is_not_papered_over(client, monkeypatch):
    """A prompt that does not fit is a real failure the caller must see. The
    clamp has nothing useful to say about it -- a max_tokens of zero or a
    negative number would turn a clear error from vLLM into an empty answer."""
    window(monkeypatch, 512)
    seen = capture_payload(monkeypatch, FakeResponse(completion()))
    client.post(
        "/v1/chat/completions",
        json={"model": ALIAS, "messages": [{"role": "user", "content": "x" * 9000}],
              "max_tokens": 32000},
    )
    assert seen["max_tokens"] == 32000


# --- rate limiting --------------------------------------------------------

def test_a_token_over_its_limit_is_refused(client, monkeypatch):
    monkeypatch.setattr(gateway, "GATEWAY_RATE_LIMIT_PER_MINUTE", 2)
    capture_payload(monkeypatch, FakeResponse(completion()))
    assert client.post("/v1/chat/completions", json=ASK).status_code == 200
    assert client.post("/v1/chat/completions", json=ASK).status_code == 200
    assert client.post("/v1/chat/completions", json=ASK).status_code == 429


# --- the boundary ---------------------------------------------------------

def test_the_inference_plane_sets_no_tenant(client, monkeypatch):
    """The plane's whole safety argument: no tenant is ever resolved here, so
    there is no tenant storage to open. scripts/check_gateway_isolation.py
    asserts the same thing against the source; this asserts it at runtime."""
    from app import context

    capture_payload(monkeypatch, FakeResponse(completion()))
    client.post("/v1/chat/completions", json=ASK)
    with pytest.raises(context.NoTenantError):
        context.current_tenant()


# --- The app's sign-in broker (/v1/minutes/oauth2/*) ----------------------


@pytest.fixture
def login(monkeypatch):
    """Cognito's token endpoint, faked at the one seam. Returns the calls it got."""
    calls = []

    def post(url, body, headers):
        calls.append({"url": url, "form": dict(urllib.parse.parse_qsl(body.decode())), "headers": headers})
        return 200, b'{"access_token": "a"}', "application/json"

    monkeypatch.setattr(gateway, "_cognito_post", post)
    return calls


def test_the_code_exchange_gets_the_secret_and_only_known_fields(cognito, login, stranger):
    response = stranger.post("/v1/minutes/oauth2/token", data={
        "grant_type": "authorization_code", "code": "c", "redirect_uri": "http://localhost:53682/callback",
        "code_verifier": "v", "client_id": "another-client", "scope": "aws.cognito.signin.user.admin"})
    assert response.status_code == 200 and response.json() == {"access_token": "a"}
    assert response.headers["cache-control"] == "no-store"
    [call] = login
    assert call["url"] == f"{LOGIN}/oauth2/token"
    assert call["form"] == {"grant_type": "authorization_code", "code": "c", "code_verifier": "v",
                            "redirect_uri": "http://localhost:53682/callback", "client_id": MINUTES_CLIENT}
    assert call["headers"]["Authorization"] == "Basic " + base64.b64encode(f"{MINUTES_CLIENT}:{SECRET}".encode()).decode()


def test_refresh_and_revoke_go_through_too(cognito, login, stranger):
    stranger.post("/v1/minutes/oauth2/token", data={"grant_type": "refresh_token", "refresh_token": "r"})
    stranger.post("/v1/minutes/oauth2/revoke", data={"token": "r"})
    assert [c["url"] for c in login] == [f"{LOGIN}/oauth2/token", f"{LOGIN}/oauth2/revoke"]
    assert login[1]["form"] == {"token": "r", "client_id": MINUTES_CLIENT}


@pytest.mark.parametrize("grant", ["client_credentials", "password", None])
def test_other_grants_never_reach_cognito(cognito, login, stranger, grant):
    response = stranger.post("/v1/minutes/oauth2/token", data={"grant_type": grant} if grant else {})
    assert response.status_code == 400 and not login


def test_cognitos_refusal_reaches_the_app_as_is(cognito, stranger, monkeypatch):
    monkeypatch.setattr(gateway, "_cognito_post", lambda *a: (400, b'{"error":"invalid_grant"}', "application/json"))
    response = stranger.post("/v1/minutes/oauth2/token", data={"grant_type": "refresh_token", "refresh_token": "old"})
    assert response.status_code == 400 and response.json() == {"error": "invalid_grant"}


def test_a_public_client_sends_no_secret(cognito, login, stranger, monkeypatch):
    monkeypatch.setattr(gateway, "COGNITO_MINUTES_CLIENT_SECRET", "")
    stranger.post("/v1/minutes/oauth2/token", data={"grant_type": "refresh_token", "refresh_token": "r"})
    assert "Authorization" not in login[0]["headers"]


def test_the_broker_is_off_until_accounts_are_on(login, stranger):
    assert stranger.post("/v1/minutes/oauth2/token", data={"grant_type": "refresh_token"}).status_code == 404
    assert not login


def test_only_token_and_revoke_are_brokered(cognito, login, stranger):
    assert stranger.post("/v1/minutes/oauth2/userInfo", data={}).status_code == 404
    assert not login


def test_an_unreachable_login_is_a_502(monkeypatch):
    def down(*a, **k):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(gateway.urllib.request, "urlopen", down)
    with pytest.raises(HTTPException) as refused:
        gateway._cognito_post(f"{LOGIN}/oauth2/token", b"", {})
    assert refused.value.status_code == 502


# --- Speech for the phone app (/v1/minutes/transcribe) ---------------------


def _wav(seconds: float) -> bytes:
    import wave
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(b"\0\0" * int(seconds * 16000))
    return out.getvalue()


class FakeWhisper:
    """faster-whisper's model, faked: the decode is real, the model is not."""

    def __init__(self, *runs):
        self.runs, self.calls = list(runs), []

    def transcribe(self, audio, **options):
        self.calls.append(options)
        texts = self.runs.pop(0)
        return iter(type("S", (), {"start": i, "end": i + 0.5, "text": f" {t}"}) for i, t in enumerate(texts)), None


@pytest.fixture
def whisper(monkeypatch):
    def use(*runs):
        fake = FakeWhisper(*runs)
        monkeypatch.setattr(gateway, "_whisper", lambda: fake)
        return fake
    return use


def _upload(client, data: bytes, **form):
    return client.post("/v1/minutes/transcribe", files={"file": ("call.m4a", data)}, data=form)


def test_a_recording_becomes_timed_lines_with_the_vocabulary_in_every_window(client, whisper):
    fake = whisper(["Hello Amro.", "Next item."])
    response = _upload(client, _wav(1), prompt=" Amro, syslab\nVICC;; ")
    assert response.status_code == 200
    assert response.json() == {"segments": [{"start_ms": 0, "end_ms": 500, "text": "Hello Amro."},
                                            {"start_ms": 1000, "end_ms": 1500, "text": "Next item."}]}
    assert fake.calls == [{"language": "en", "hotwords": "Amro, syslab, VICC.", "condition_on_previous_text": True}]


def test_transcription_needs_a_token(stranger, whisper):
    fake = whisper([])
    assert _upload(stranger, _wav(1)).status_code == 401 and not fake.calls


def test_a_looping_transcript_is_transcribed_again_without_its_own_lines(client, whisper):
    fake = whisper(["Let us move on now."] * 5, ["Fine."])
    assert _upload(client, _wav(1)).json()["segments"][0]["text"] == "Fine."
    assert [c["condition_on_previous_text"] for c in fake.calls] == [True, False]
    assert fake.calls[0]["hotwords"] is None


def test_short_answers_repeating_are_not_a_loop():
    assert not gateway._looping([{"text": "Yeah."}] * 8)
    assert gateway._looping([{"text": "a b c"}] * 5) and not gateway._looping([{"text": "a b c"}] * 4)


def test_a_file_that_is_not_audio_is_a_415_and_frees_the_slot(client, whisper):
    whisper(["Fine."])
    response = _upload(client, b"not audio at all")
    assert response.status_code == 415 and response.json()["detail"]
    assert _upload(client, _wav(1)).status_code == 200


def test_a_recording_over_the_limit_is_a_413(client, whisper, monkeypatch):
    fake = whisper()
    monkeypatch.setattr(gateway, "MAX_RECORDING_SECONDS", 1)
    assert _upload(client, _wav(2)).status_code == 413 and not fake.calls


def test_a_second_recording_while_one_runs_is_a_503(client, whisper):
    fake = whisper()
    with gateway._transcribing:
        response = _upload(client, _wav(1))
    assert response.status_code == 503 and "Try again" in response.json()["detail"] and not fake.calls


def test_a_long_transcription_keeps_the_connection_alive_with_json_whitespace(client, monkeypatch):
    import time
    monkeypatch.setattr(gateway, "KEEPALIVE_SECONDS", 0.01)
    monkeypatch.setattr(gateway, "_transcribe", lambda *a, **k: time.sleep(0.1) or [])
    response = _upload(client, _wav(1))
    assert response.text.startswith(" ") and response.json() == {"segments": []}
    assert "no-transform" in response.headers["cache-control"]
