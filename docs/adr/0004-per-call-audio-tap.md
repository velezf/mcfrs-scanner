# ADR 0004 — Per-call audio tap: one WAV and one JSON per dispatch transmission

Status: PROPOSED 2026-11-30. `docs/PLAN.md` phase 7 step 2. This repo owns
the format below (`mcfrs-incidents/docs/adr/0002-system-architecture.md`,
"Roles and owned contracts"); `mcfrs-dispatch-transcribe` reads it.

## Context

`mcfrs-dispatch-transcribe` (its ADRs 0001, 0005) needs each dispatch
transmission as an audio file with its talkgroup, radio ID and time. Today
decoded voice only flows to Icecast (`docs/AUDIO.md`).

Facts read from OP25 on the box (boatbod `gr310` @ `5b58335`, 2026-11-30):

- **Audio:** `rx.py -w -W 127.0.0.1 -u 23456` sends 8 kHz s16le mono PCM
  datagrams to that port, 320 bytes (20 ms) per vocoder frame. Phase II voice
  goes out through `send_audio()`, always on the base port, one slot only:
  the decoder discards the slot it is not following (`lib/p25p2_tdma.cc`,
  `lib/op25_audio.cc`). A frame that fails error correction is sent as
  zeros; a frame that cannot be decrypted sends nothing.
- **Boundaries:** a 2-byte datagram is a flag, `0` = DRAIN ("play queued
  frames"), `1` = DROP ("discard queued frames") (`lib/op25_audio.h`). The
  P25 code only ever sends DRAIN. Phase II sends it on call end,
  `MAC_END_PTT`, `MAC_IDLE` and `MAC_HANGTIME` (`lib/p25p2_tdma.cc`), so one
  transmission can be followed by several DRAINs. There is **no start
  marker**, and **no DRAIN when OP25 retunes** to a higher-priority call, so
  one stretch of audio can span two talkgroups.
- **Metadata is not in the audio stream.** Talkgroup and source radio ID come
  from the OP25 web terminal's `update` reply (`change_freq.tgid`,
  `trunk_update.srcaddr`, `trunk_update.encrypted`), which `bin/mcfrs-ui`
  already polls and folds (`Tracker`). At the end of a transmission OP25
  clears the talkgroup to null and the radio ID to 0 (`apps/trunking.py`,
  `duid15` handling), so the label must be read while audio is flowing.
  The server answers within 0.2 s; it has no call start or end events.
- **Hang time:** after a transmission ends OP25 returns to the control
  channel and favours that talkgroup for 2 s (`TGID_HOLD_TIME`). A dispatch
  exchange arrives as several transmissions with gaps between them.
- Upstream `gr310` is 89 commits past `5b58335` (head `9440190`,
  2026-11-30); none of `op25_audio.*`, `sockaudio.py`, `rx.py`,
  `http_server.py` changed.
- **One reader per port.** `op25-pcm-pace` binds 23456. A second unicast
  reader cannot share it: `SO_REUSEPORT` spreads datagrams between sockets,
  it does not copy them.

## Options for getting a second copy of the audio

| Option | Verdict |
|---|---|
| **`op25-pcm-pace --tee HOST:PORT`**: forward every datagram, flags included, unchanged to a second loopback port, then pace as today | **chosen**: one reader of OP25's port, no change to OP25's flags or the Icecast path, small and testable |
| A separate UDP fan-out process in front of both | another process and unit, and OP25's port changes |
| OP25 sending to a multicast group both join | untested in OP25 |
| Record from `op25-pcm-pace`'s stdout | flags already stripped and silence padded, so boundaries are lost |

Prior art checked 2026-11-30: OP25's own `-L` "logfile workers" write one
WAV per grant, but the main receiver then stops following calls, workers
only reach frequencies inside the dongle's span, and its Phase II branch
calls a decoder method removed in 2023 (reject). `d3mocide/op25-tap`
records per call for Whisper, but takes audio from the `multi_rx`
websocket (not available in `rx.py`), splits only on metadata changes
polled once a second, and ignores DRAIN. Its 0.4 s minimum clip is a
reasonable starting value. (Its 0.5 s pre-roll exists because it cuts on
metadata; cutting on DRAIN does not need it.)

## Decision

1. **Tee.** `op25-pcm-pace` gains `--tee HOST:PORT`. The tee port is a new
   loopback UDP port: measured free with `ss` first and added to the box port
   table (`~/code/CLAUDE.md`), with its value stated once in
   `config/audio.env.example`. Not 23457 or 23458, which OP25 uses for a
   second slot or channel.
2. **Recorder.** New `bin/mcfrs-calltap` (stdlib Python, like the other
   scripts) and `systemd/mcfrs-calltap.service`, `BindsTo=mcfrs-scanner.service`
   like `mcfrs-audio`. It reads the tee port and polls the OP25 terminal with
   the same `update` command as `mcfrs-ui`, every 250 ms or faster (a 1 s
   poll can miss a one-second "copy" entirely).
   - **Segment = one transmission:** audio from the first frame after a
     boundary up to the next DRAIN or DROP, or until no frame has arrived for a
     timeout (a lost DRAIN must not merge two transmissions). A talkgroup or
     frequency change seen on the terminal also cuts the segment, because a
     retune sends no DRAIN. DRAINs with no open segment are ignored.
   - **Label:** the talkgroup and radio ID the terminal reported while the
     segment was open, ignoring the null and 0 that follow the end of a
     transmission. A segment that got no label is dropped and counted in the
     log, not guessed. A segment the terminal marked encrypted is dropped.
   - **Times:** start comes from the first frame's arrival; duration from the
     sample count (Phase II frames arrive in bursts, so arrival times
     understate it); end = start + duration.
   - **Only listed talkgroups are kept:** `config/mcfrs-calltap.tsv`, one
     talkgroup ID per line. The starting list is 7A1, 7A2, 7A3 and 7A4
     (Frank, 2026-11-30: "really the majority of interesting things"):
     county dispatch plus the first ops and incident channels. Their IDs and
     names are in `config/mcfrs.tsv`. Narrower than OP25's whitelist on
     purpose.
   - **Dropped:** segments shorter than a minimum length, or all digital
     silence. Encrypted calls never arrive (`rx.py -n`), and stay out anyway.
3. **Format (this repo is the authority).** A spool directory on the box,
   one folder per UTC day. Per transmission:
   - `<UTC start>_<tgid>_<srcaddr>.wav`: 8 kHz s16le mono exactly as OP25
     sent it, no re-encode.
   - `<same stem>.json`: format version, tgid, tag, srcaddr, start and end
     (UTC, ISO 8601), duration, sample count (`samples`), end reason
     (drain, drop, timeout, retune), and any label disagreement.
     Consumers read these fields, not the filename: two transmissions
     starting in the same second get a `-1`, `-2` suffix on the stem.
   - **The JSON is the ready marker.** The WAV is written under a temporary
     name, fsynced and renamed; only then is the JSON written the same way.
     A reader takes only WAVs whose JSON exists. No marker is written for a
     WAV that failed, and if the JSON cannot be written the WAV is deleted,
     so no WAV is left without its marker.
   - Grouping transmissions into one dispatch (dispatcher plus
     acknowledgements, which hang time splits into separate transmissions) is
     `mcfrs-dispatch-transcribe`'s job, the way trunk-recorder users merge
     same-talkgroup pieces a few seconds apart. Keeping transmissions
     separate keeps a radio ID per voice, which its ADR 0003 wants.
4. **Retention: 7 days** (Frank, 2026-11-30). Older files are deleted on
   the box. The corpus for the bake-off is copied out to
   `mcfrs-dispatch-transcribe`'s gitignored `corpus/`, not kept here.
5. **Privacy.** The spool is owned by `rocketman`, mode 0750, never served
   over HTTP, never committed. Real call audio never enters a repo.

## Size

Estimate: 16 KB/s, so a 20 s transmission is about 320 KB. A few hundred
dispatch transmissions a day (assumed, not counted) is roughly 100 MB a day,
0.7 GB over the 7-day retention, against ~20 GB free on the card. The ops
and incident talkgroups add an unknown amount on busy days. Measure in the
first week.

## Build sequence (each step ends at a gate Frank clears)

1. **Tee**, TDD in `tests/test_pacer.py`: flags and frames forwarded
   unchanged, pacing output unchanged with and without `--tee`.
2. **Recorder core**, TDD with synthetic datagrams and terminal replies:
   frames plus DRAIN make one labelled segment; repeated DRAINs still one;
   a lost DRAIN closes on the timeout; DROP; a talkgroup change with no
   DRAIN cuts the segment (retune); the null talkgroup after END_PTT does
   not relabel it; an unlabelled, encrypted or unlisted segment is dropped;
   short and silent segments dropped; duration from samples. Writer:
   WAV renamed before the JSON, no JSON when the WAV write fails.
3. **Unit and install**: `mcfrs-calltap.service`, `bin/install-on-box.sh`,
   the port-table row.
4. **On the box, with Frank's go-ahead** (takes the dongle via `sdr-mode`):
   run the scanner for an hour, check every WAV has its JSON and plays,
   compare the count with the listening page's history, and watch for OP25
   audio underruns. Measure what step 2 guessed: the 1 s no-frame timeout
   and the 1 s window in which a talkgroup seen just before the audio may
   label it; write time on the SD card; the counts by drop reason; how often
   retune cuts and label disagreements happen.

## Consequences

- Known limits of the recorder as built (step 2, 2026-12-01):
  - On a retune, up to one poll (about 0.25–0.45 s) of the new call's
    audio can land at the end of the previous file, and its radio ID can
    be one poll stale: the terminal reports late.
  - A transmission still in progress when the service stops is lost.
  - No cap on one file's length: a stuck channel grows in memory at about
    57 MB an hour.
  - Files are written on the main loop; a write that stalls longer than
    the timeout could end the next segment early.
  - `grpaddr` is not used for labels: only the talkgroup and radio ID are
    known to be cleared at the end of a transmission.
- No files while another tenant holds the dongle. Consumers already treat
  the feed as intermittent (system map, "Intermittent feed").
- The Icecast path changes only by one forwarded copy of each datagram.
- `docs/AUDIO.md` gains the tee in its pipeline drawing when step 1 lands.
- 7A1, 7A3 and 7A4 carry ops and incident traffic, which
  `mcfrs-dispatch-transcribe` ADR 0001 keeps out of transcription scope
  (conversational, noisy). Their files are recorded and kept 7 days for
  replay; whether transcribe parses them is that repo's decision.

## Trigger to revisit

A second dongle (trunk-recorder records every call to files natively,
ADR 0001), or an OP25 update touches `op25_audio.*`, `sockaudio.py`,
`rx.py`, `http_server.py` or the end-of-transmission handling in
`trunking.py`.
