# Plan — phases, each ending at a gate Frank clears

Rules of the road: `../CLAUDE.md`. Open decisions: `BRINGUP.md`.

## Phase 0 — scaffold (DONE 2026-09-02)

Research, decoder choice (`adr/0001-decoder-op25.md`), system facts
(`SYSTEM.md`), talkgroup data (`../config/`), unit files, mode switch.
Nothing on the box.

## Phase 1 — OP25 on the box            (APPROVED 2026-09-02; build running via `bin/op25-build.sh`)

1. `ssh apogee-gs`; `sudo apt install gnuradio gr-osmosdr` (packaged,
   3.10.12 / 0.2.6 — measured available).
2. `git clone -b gr310 https://github.com/boatbod/op25 ~/op25 && cd op25
   && ./install.sh`. Note the build time (expect tens of minutes on 4 cores).
3. Confirm `rx.py --help` runs and lists `-2` (Phase II) and the trunk
   options. Record the exact OP25 commit hash in `BRINGUP.md`.

Nothing in this phase touches `aprs-igate`, which keeps the dongle.

## Phase 2 — first decode

1. `sdr-mode scanner` (stops the I-Gate, frees the dongle — I-Gate is down
   for the duration; say so before doing it).
2. Run `rx.py` by hand with `config/mcfrs-trunk.tsv`, gain from the
   I-Gate's measured setting as a starting point, web terminal on the
   port named in the unit file. Verify: control channel lock, NAC reads
   `8E2` (`SYSTEM.md`), talkgroup grants appear, a clear call produces
   audio (UDP sink for now).
3. `sdr-mode igate` to hand the dongle back. Write results, dated, into
   `BRINGUP.md`. If lock fails, the antenna decision (BRINGUP #2) comes
   first, before any software rabbit hole.

## Phase 3 — audio delivery (DECIDED: Icecast + 3.5 mm via USB adapter)

Design and parts: `AUDIO.md`. Pieces written: `bin/mcfrs-audio`,
`systemd/mcfrs-audio.service`, `config/audio.env.example`. Verify: stream
plays on a phone for 10 minutes without underruns; once the USB adapter
arrives, the AUX path plays the same audio.

## Phase 4 — service + mode switch

`bin/install-on-box.sh` installs both units, `bin/sdr-mode` and
`bin/mcfrs-audio` to `/usr/local/bin`, config to `/etc/mcfrs-scanner`,
and sets up Icecast. The reciprocal `Conflicts=mcfrs-scanner.service` in
`aprs-igate.service` is a commit in the `aprs-igate` repo (cross-repo). Verify: switching both ways five times leaves exactly one
`rtl_*`/`rx.py` process; a reboot comes up in the default
mode (`BRINGUP.md`, decision 3), whichever was selected before it.

## Phase 5 — tune what we hear

Whitelist pruning (start with dispatch + ops + incidents; add stations by
taste), talkgroup priority, encrypted-call muting confirmed (a 7D call
must produce silence, logged not heard).

Done 2026-12-11, results in `BRINGUP.md`:
- **Talkgroup priority:** the recorded talkgroups outrank the ones followed
  only for listening (`../config/mcfrs.tsv`, its header). Loaded on the box;
  a live preemption not yet seen.
- **A switch for 7A1:** `bin/7a1-mode` (README, "Following 7A1 or not"). It
  restarts the scanner, because OP25's http terminal cannot be used to
  change what is followed on this build.

Open: how much traffic on the recorded talkgroups the one receiver still
misses, and whether the whitelist should be pruned further for that.

## Phase 6 — the listening page (DONE 2026-09-03)

`bin/mcfrs-ui` + `systemd/mcfrs-ui.service`, always on: current talkgroup
(fleetmap names), the radio keying up now, everyone heard on the call,
recent conversations, the player. `UI.md`. Radio-ID aliases are learned
from the air into `/etc/mcfrs-scanner/radio-ids.tsv`.

## Phase 7 — dispatch to data (IN PROGRESS: steps 1–2 done)

Feeds `mcfrs-incidents` now that Everbridge is unavailable (its ADR 0001).
Each step ends at a gate Frank clears.

1. **Over-the-air data survey** (COMPLETED 2026-11-17: no CAD text on the
   air). Three Motorola DATCH channels plus a standard SNDCP channel were
   captured and analysed. DATCH does not track dispatches and shows no text
   above chance; SNDCP is mostly LRRP location. ADR 0002, "DATCH capture
   results"; runbook and run log `DATCH-CAPTURE.md`.
2. **Per-call audio tap** (this repo's only part of transcription): save
   each whitelisted dispatch call as an audio file plus metadata
   (talkgroup, time) for `mcfrs-dispatch-transcribe` to pick up.
   Design and build sequence: `adr/0004-per-call-audio-tap.md` (PROPOSED
   2026-11-30). Build steps 1 (`op25-pcm-pace --tee`) and 2
   (`bin/mcfrs-calltap`, built by worktree stream `calltap-core`, CLOSED
   after integration) and 3 (unit, install, port) landed 2026-12-01;
   step 4 verified it on the box (COMPLETED 2026-12-02, ADR 0004 "Step 4
   results"). Follow-ups, each small:
   - Done 2026-12-02 (stream `calltap-followups`): every dropped segment
     is logged with its reason and length (no radio IDs), short checked
     first.
   - Done 2026-12-02 (same stream): expired day folders are deleted by an
     hourly timer too, so the 7 days hold while the scanner is off.
   - Done 2026-12-02: `bin/mcfrs-ui` `Tracker`'s `grpaddr` fallback works
     in OP25's reply order (`trunk_update` comes before `change_freq`,
     whose null talkgroup used to overwrite it).
3. Transcription, matching and the engine bake-off live in
   `mcfrs-dispatch-transcribe` (its ADRs 0001–0002); its `docs/RESUME.md`
   holds that plan.

## Later, only with a trigger

- Second dongle + 800 MHz antenna → no mode switching, all three jobs
  concurrent. Trigger: Frank misses APRS packets while scanning, or
  wants both during a launch weekend.
- Call recording / browsing (trunk-recorder + rdio-scanner). Trigger:
  "what did I miss last night" comes up more than twice.
- A start/stop button on the listening page (needs a privileged hook for
  `sdr-mode`). Trigger: Frank wants to switch from the phone.
- Rocket-box integration (an LED or OLED line for "scanner mode").
  Trigger: someone starts the scanner and forgets the I-Gate is down.
