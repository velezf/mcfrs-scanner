# CLAUDE.md — working memory for mcfrs-scanner

P25 Phase II scanner for Montgomery County (MD) Fire/Rescue, running on the
same Pi 5 (`apogee-gs`) as the rocket ground station and the APRS I-Gate.

**To resume work, read `docs/PLAN.md` (phases + next gate) and
`docs/BRINGUP.md` (open decisions, verification bar) first.**

## Working agreement

Gates, TDD and commit format: `~/.claude/CLAUDE.md`. Cross-project conventions
(cite, don't restate; hollow checks; the Pi is exclusive to the main thread):
`~/code/CLAUDE.md`. Authorities for literal values in this repo: `docs/SYSTEM.md`
(radio system identifiers, talkgroups — the prose copy), `config/*.tsv` (the
copies the decoder loads), `systemd/*.service` (paths, ports, unit relationships).

## Box facts (measured 2026-09-02 over ssh, `ssh apogee-gs`)

- Raspberry Pi 5 Model B, 4 cores, 8 GB, Debian 13 (trixie) aarch64,
  Python 3.13, ~24 GB free on the card.
- ONE RTL-SDR (Blog V4, `0bda:2838`), packaged `rtl-sdr` 2.0.2 already
  detects it. `gnuradio` 3.10.12 and `gr-osmosdr` 0.2.6 are available from
  apt (not yet installed).
- Running services: `apogee-ingest`, `apogee-panel` (rocket), `aprs-igate`
  (owns the dongle whenever it runs). Audio hardware: HDMI only.
- **Ports on the box**: the box-wide table is `~/code/CLAUDE.md` "Shared hardware:
  the Pis" (moved there 2026-11-18). Ours are stated once: Icecast in
  `config/audio.env.example`, the OP25 web terminal in
  `systemd/mcfrs-scanner.service`, the listening page in `systemd/mcfrs-ui.service`,
  the per-call recorder's tee port (`CALLTAP_PORT`) in `config/audio.env.example`.
- Operator account `rocketman` (in `audio`, `plugdev`, `sudo`).
- Antenna on the dongle: the roof Arrow J-pole (2 m / 70 cm), back on since
  2026-11-17 (Frank). It is not resonant at 853 MHz but locks the control
  channel (2026-09-02 and 2026-11-17, `docs/BRINGUP.md`). A small antenna used
  briefly on 2026-11-17 heard nothing at 853 MHz
  (`docs/adr/0002-over-the-air-dispatch-data.md`, Evidence).

## What must never happen

- Never start the scanner while `aprs-igate` holds the dongle, or vice
  versa. The systemd `Conflicts=` pair is the guard; `bin/sdr-mode` is the
  only sanctioned switch. Do not `systemctl start` either unit by hand.
- Never touch `apogee-ingest` / `apogee-panel` / the LoRa radio from this
  repo. They are a different failure domain and a different repo.
- Never send a trunking command (`reload`, `skip`, `lockout`, `hold`,
  `whitelist`) to OP25's http terminal. On this build it stops OP25 following
  calls while the unit stays `active` (`docs/BRINGUP.md`, 2026-12-11: 43
  minutes of recording lost). Change the whitelist or tags file and restart;
  `bin/7a1-mode` is the sanctioned way for 7A1. After any change to the
  scanner, confirm new files are arriving in the recorder's spool.
- Never attempt to decode encrypted talkgroups. OP25 is run with encrypted
  audio muted; the tags file marks them `[ENC]` so nobody wonders.
