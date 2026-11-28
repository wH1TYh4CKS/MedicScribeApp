# Architecture: tablet to server WebSocket flow

This file describes the live path between the Android tablet app and the
FastAPI server, in text form. Every statement below comes from the sources
named in brackets.

## Components

1. Tablet app: `AudioCapture` records 16 kHz mono 16-bit PCM in 20 ms frames
   (320 samples, 640 bytes). `WsClient` (OkHttp) sends them over one WebSocket
   and pings every 20 s.
   [app/tablet/src/main/kotlin/com/medicscribe/audio/AudioCapture.kt,
   net/WsClient.kt]
2. Server: FastAPI app. The route `/ws/scribe` accepts the socket and hands it
   to one `WSSession` per connection.
   [server/src/medicscribe_server/ws/router.py, ws/session.py]
3. Shared contract: the tablet defines its messages in `Protocol.kt`
   (kotlinx.serialization, discriminator field `type`). The server defines the
   same messages in `ws/protocol.py` (pydantic, discriminated union on `type`).

## Messages

Tablet to server:

1. Text frame `start`: `session_id`, `template` (default `soap_v1`),
   `languages` (default `en, zh, ms, ta`).
2. Binary frames: raw PCM audio, any chunk size.
3. Text frame `stop`: no fields.

Server to tablet (all text frames, JSON):

1. `ack`: `session_id`.
2. `transcript_final`: `text`, `speaker`, `lang`, `t`.
3. `audio_deleted`: `session_id`.
4. `note_progress`: `stage`, `pct`.
5. `note_done`: `note` (JSON object), `raw_transcript`.
6. `error`: `code`, `message`.

`transcript_partial` exists in both `Protocol.kt` and `protocol.py`, but the
current session code never sends it (see Transcription below).

## Session flow

```
Tablet                                   Server (WSSession)
  |---- connect /ws/scribe ------------->|  accept, check caps (BUSY / IP_LIMIT)
  |---- {"type":"start", ...} ---------->|  phase INIT -> RECORDING, open WAV
  |<--- {"type":"ack"} ------------------|
  |---- binary PCM frames -------------->|  append to <audio_dir>/<session_id>.wav
  |---- binary PCM frames -------------->|  (repeat for the whole consult)
  |---- {"type":"stop"} ---------------->|  close WAV, phase -> STOPPED at the end
  |<--- {"type":"transcript_final"} -----|  one per ASR segment
  |<--- {"type":"audio_deleted"} --------|  WAV deleted, then confirmed
  |<--- {"type":"note_progress"} --------|  stage "generating", pct 50
  |<--- {"type":"note_done"} ------------|  note + raw_transcript
  |<--- close ---------------------------|  socket closed, session state wiped
```

## Phases

`WSSession` has three phases: `init`, `recording`, `stopped`.

1. `start` is accepted only in `init`. A second `start` returns
   `ALREADY_STARTED` and leaves the recording running.
2. PCM frames are kept only in `recording`. In other phases they are dropped
   and logged.
3. If a frame splits a 16-bit sample, the odd byte is carried to the next
   frame so the WAV stays aligned.
4. `stop` runs the Stop pipeline below, then sets `stopped`. The receive loop
   exits and the connection closes.

## Transcription (batch at Stop)

The server does not transcribe while audio streams in. At `stop` it closes the
WAV, reads the whole file back, and runs the ASR engine once over the full
consult. The engine's own voice-activity filter splits it into segments, and
each segment is sent as a `transcript_final`. Calls to the ASR engine are
serialised by a process-wide lock shared across sessions.
[ws/session.py `_on_stop`, `_transcribe_and_send`]

## Note generation

After the audio is deleted, the transcript lines are joined and passed to the
note generator in a worker thread, under a second shared lock. The tablet sees
`note_progress` then `note_done`. If no speech was recognised the server sends
`error` with code `NO_SPEECH` instead.
[ws/session.py `_maybe_generate_note`]

## Error codes sent by the server

| Code | When |
| --- | --- |
| `BUSY` | Global session cap reached (`max_concurrent_sessions`, default 8). Socket closes. |
| `IP_LIMIT` | Per-IP cap reached (`max_sessions_per_ip`, default 2). Socket closes. |
| `INVALID_MESSAGE` | Text frame failed validation, or `session_id` would leave the audio directory. |
| `ALREADY_STARTED` | `start` received outside the `init` phase. |
| `LIMIT_EXCEEDED` | Audio reached `max_recording_seconds` (default 1800). Session stops, no note. |
| `ASR_FAILED` | Transcription raised. WAV deleted, `audio_deleted` sent first. |
| `NO_SPEECH` | ASR ran but returned no text. |
| `NOTE_FAILED` | Note generation raised. |

Limits are read from `server/src/medicscribe_server/config.py` and can be
overridden with `MEDICSCRIBE_`-prefixed environment variables.

## Audio retention

1. The WAV is deleted right after transcription, before the note is generated.
   `audio_deleted` is the server's confirmation of that deletion.
2. On any exit path (disconnect, error, cap), `_finalize` closes and deletes
   the WAV and clears the in-memory transcript. The note is never stored on
   the session.
3. A reaper deletes `*.wav` files older than `recording_ttl_seconds` (default
   3600) at startup and every `reaper_interval_seconds` (default 1800), so a
   crash cannot leave audio behind.
   [store/reaper.py, main.py]

See [PRIVACY_PDPA.md](PRIVACY_PDPA.md) for the privacy design.
