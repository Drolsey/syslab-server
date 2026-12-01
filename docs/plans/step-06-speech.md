# Step 6: Speech to text, for the Meeting Minutes phone app

Status: **DEPLOYED AND WORKING THROUGH THE TUNNEL, 1 December 2026.** Text to speech is
not part of this and has no plan yet.

The Meeting Minutes phone app runs in Expo Go, which cannot run whisper on the phone, so on
1 December Amro decided its transcription runs here. The desktop app keeps transcribing on
the PC with whisper.cpp; nothing about it changes.

## What was built

`POST /v1/minutes/transcribe` in `app/gateway.py`, behind the same `require_gateway_token`
as `/v1/chat/completions` (API keys or Sys.Lab access tokens, same rate limit).

- Request: `multipart/form-data`, `file` (the recording as picked on the phone: m4a, mp3,
  wav, mp4, ...) and optional `prompt` (the app's Vocabulary setting).
- 200: `{"segments": [{"start_ms", "end_ms", "text"}, ...]}`, after keep-alive spaces (Risks).
- 413 over 2 hours (the length the file states, checked before decoding, and the decoded
  length), 415 when PyAV cannot read it or it has no audio stream, 503 when a transcription
  is already running. One at a time: a second one would only halve the speed of both.
- The upload is the temporary file Starlette spools it to, closed (and so deleted) when the
  request answers or fails. No transcript text is logged.

## Engine: faster-whisper `base.en`, int8, on the CPU

**faster-whisper** because `docs/licences.md` already made it the default: MIT, nothing to
credit, no gated weights. Model `Systran/faster-whisper-base.en`, revision pinned in
`app/gateway.py`; it is the same OpenAI `base.en` weights the desktop runs through
whisper.cpp b5454, converted for CTranslate2. `base.en` rather than a larger model because
that is what the desktop ships, and `benchmarks/RESULTS.md` in minutes-of-meeting-ai found
`large-v3-turbo` no better on TS3012b at 6-7 times the CPU time.

**CPU, not the GPU.** The card has no room. `docker-compose.yml` records 31.2 of 31.8 GiB in
use at peak under load (Gemma 4 31B with vision, FP8 KV cache, plus `vllm-embed`), and its
own comment calls the KV cap "the ceiling -- do not raise it". `docs/models.md` already said
speech on the CPU was "the expected answer rather than the fallback". The 9950X has 16 cores
that vLLM barely uses; `base.en` on 8 of them is fast enough (below). Loaded on first use and
kept: about 150 MB of RAM.

**Matching the desktop's settings.** English only; beam search 5 with temperature fallback
(faster-whisper's defaults, the same as whisper-cli's). The Vocabulary goes in as
`hotwords`, which faster-whisper puts into every 30-second window, the equivalent of the
desktop's `--prompt ... --carry-initial-prompt`, formatted the same way (`Amro, syslab.`).

**The repetition-loop guard.** Same test as the desktop's `live.rs`: one line of 3+ words
5 times in a row means whisper got stuck, and the recording is transcribed again. The desktop
retries with another thread count because whisper.cpp's arithmetic changes with it; here the
model's threads are fixed at load, so the retry turns off `condition_on_previous_text` (not
feeding whisper its own last lines), which is the usual cure for this loop.

**av pinned to 15.1.0.** faster-whisper 1.2.1 calls `av.open(..., metadata_errors=...)`,
which av 19 removed: every decode failed. Lift the pin with the next faster-whisper.

## Measured

On the dev PC (16 logical CPUs, Windows), not on syslab; through the endpoint (TestClient,
real model), AMI recordings re-encoded as 44.1 kHz mono 64 kbps AAC `.m4a`, as a phone saves
them. WER is rough mixed-audio WER against the AMI reference transcript, same reference for
both engines.

| Input | Engine | Wall time | Rough WER |
|---|---|---:|---:|
| IB4005, first 2:00 | this endpoint | 8.7 s | — |
| IB4005 (33:39) | this endpoint (faster-whisper `base.en`, 8 threads) | 143 s | 25.11% |
| IB4005 (33:39), WAV | desktop settings (whisper.cpp b5454, `-t 8`) | 113 s | 25.22% |
| IB4005 + IS1004d cut at **60:00** (30 MB) | this endpoint | **251 s (14x real time)** | — |

Same accuracy as the desktop, and slower on this PC by about a quarter. The full test suite
ran alongside the IB4005 runs, so those two times are a little high; the 60-minute run had
the machine to itself. syslab's 9950X should be faster: whisper.cpp `base.en` took 53 s on
IB4005 there (`benchmarks/RESULTS.md`), against 113 s here. A 2-hour recording is therefore
roughly 4-8 minutes, which is why the answer keeps the connection alive (below).

**On syslab, 1 December, through `https://ai.systemslab.app` (Cloudflare tunnel), 8 threads:**
IB4005 (33:39, 16 MB m4a) in **74 s** end to end, upload included: about 27x real time, twice
this PC. A 2-hour recording is therefore about 4.5 minutes. The 2-minute clip's text matched
the dev PC's; segment times came back on whole seconds there (4000, 10000, ...) where the PC
gave 3880, 9240, ... -- same model and revision, so presumably CTranslate2's int8 kernels on
Zen 5; harmless for the app, which only orders and stamps by them.

## Deploying

1. `git pull`, then `.venv/bin/pip install -r requirements.txt` (adds faster-whisper,
   ctranslate2, av, onnxruntime; CPU wheels, no CUDA).
2. Fetch the model once (into `~/.cache/faster-whisper`, not the root-owned vLLM cache) so the first phone upload does not wait for it:
   `.venv/bin/python -c "from app import gateway; gateway._whisper()"`.
3. `sudo systemctl restart syslab-server@syslab`.
4. Check: `curl -H "Authorization: Bearer $KEY" -F file=@short.m4a https://ai.systemslab.app/v1/minutes/transcribe`.

## Risks and what is not done

- **Cloudflare's 100 MB request limit** (free and Pro plans) sits in front of the tunnel. A
  2-hour phone recording at 64 kbps AAC is about 58 MB and passes; a 2-hour WAV is about
  1.3 GB and is refused by Cloudflare with its own 413 page, not this endpoint's JSON.
- No queue: a second upload while one runs gets 503 after it has uploaded. Fine for one
  tester; a queue (`app/jobs.py`'s `Lane`) is the upgrade when there are several.
- The request is held open for the whole transcription (about 4 minutes for an hour here).
  Cloudflare cuts a request whose origin sends nothing for 100 s (error 524), so once the
  checks pass the answer is a 200 that sends one space every 15 s, then the JSON (leading
  whitespace is valid JSON; the app's `JSON.parse` takes it). `Cache-Control: no-transform`
  stops Cloudflare compressing, and so buffering, those spaces. Seen working through the
  tunnel on 1 December (3 spaces before the JSON on the 74 s run), but that run ended
  before 100 s. **Proven past the limit the same day** with the 60-minute file: HTTP 200 after
  107 s, 5 keep-alive spaces, 1,199 segments ending at 60.0 min. First byte at 40 s (upload
  and decode happen before the status is sent); a 2-hour upload on a slow phone link could
  push that part toward 100 s, which is the one place left where a 524 could come from. The cost: a failure
  during transcription can no longer change the status, so the app sees a cut-off body
  ("could not read") rather than a `detail`.
