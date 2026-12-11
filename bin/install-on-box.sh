#!/bin/sh
# install-on-box.sh — put this repo's pieces where systemd and the shell find them.
# Run ON apogee-gs from a checkout (rsync the repo over, then: sudo ./bin/install-on-box.sh).
# Idempotent. Does NOT enable the scanner at boot: the I-Gate is the default job
# (decided 2026-09-02); the scanner is what you switch to with `sdr-mode scanner`.
set -eu
cd "$(dirname "$0")/.."
export DEBIAN_FRONTEND=noninteractive
apt-get install -y icecast2 ffmpeg

install -d /etc/mcfrs-scanner
# The copy below would quietly turn 7A1 back on: read the box's switch first (bin/7a1-mode).
SEVEN_A1=$(python3 bin/7a1-mode show 2>/dev/null || true)
install -m 0644 config/mcfrs.tsv config/mcfrs-whitelist.tsv config/mcfrs-calltap.tsv /etc/mcfrs-scanner/
[ -f /etc/mcfrs-scanner/mcfrs-trunk.tsv ] || install -m 0644 config/mcfrs-trunk.tsv.example /etc/mcfrs-scanner/mcfrs-trunk.tsv
[ -f /etc/mcfrs-scanner/audio.env ]      || install -m 0640 -o root -g rocketman config/audio.env.example /etc/mcfrs-scanner/audio.env
# An audio.env from before the per-call recorder has no CALLTAP_PORT: add the template's line
# (after a newline, in case the file's last line has none).
grep -q '^CALLTAP_PORT=' /etc/mcfrs-scanner/audio.env || { echo; grep '^CALLTAP_PORT=' config/audio.env.example; } >> /etc/mcfrs-scanner/audio.env
[ -f /etc/mcfrs-scanner/radio-ids.tsv ]  || install -m 0664 -o rocketman -g rocketman config/radio-ids.tsv.example /etc/mcfrs-scanner/radio-ids.tsv
# The trunk.tsv names its tags/whitelist files relative to the OP25 apps dir; point them at /etc.
sed -i 's#\tmcfrs.tsv\t#\t/etc/mcfrs-scanner/mcfrs.tsv\t#; s#\tmcfrs-whitelist.tsv\t#\t/etc/mcfrs-scanner/mcfrs-whitelist.tsv\t#' /etc/mcfrs-scanner/mcfrs-trunk.tsv

install -m 0755 bin/sdr-mode bin/7a1-mode bin/mcfrs-audio bin/op25-pcm-pace bin/mcfrs-ui bin/mcfrs-calltap /usr/local/bin/
# File only: a running scanner already holds the state it was started with.
[ "$SEVEN_A1" != "7A1 is off" ] || python3 bin/7a1-mode off --no-restart
install -m 0644 systemd/mcfrs-scanner.service systemd/mcfrs-audio.service systemd/mcfrs-ui.service \
    systemd/mcfrs-calltap.service systemd/mcfrs-calltap-prune.service systemd/mcfrs-calltap-prune.timer \
    /etc/systemd/system/

# Icecast: source password from audio.env; Debian's unit needs ENABLE=true on older packages.
PW=$(sed -n 's/^ICECAST_PW=//p' /etc/mcfrs-scanner/audio.env)
if [ "$PW" = "change-me" ] || [ -z "$PW" ]; then
    echo "!! set ICECAST_PW in /etc/mcfrs-scanner/audio.env, then re-run" >&2; exit 1
fi
PORT=$(sed -n 's/^ICECAST_PORT=//p' /etc/mcfrs-scanner/audio.env)
sed -i "s#<source-password>.*</source-password>#<source-password>${PW}</source-password>#" /etc/icecast2/icecast.xml
# Icecast's stock listen port (8000) is direwolf's AGW port on this box; move it (audio.env is the authority).
sed -i "s#<port>8000</port>#<port>${PORT:-8100}</port>#" /etc/icecast2/icecast.xml
[ -f /etc/default/icecast2 ] && sed -i 's/^ENABLE=false/ENABLE=true/' /etc/default/icecast2 || true
systemctl enable icecast2
systemctl restart icecast2

systemctl daemon-reload
# The listening page runs in every mode (it reports 'scanner off' itself).
systemctl enable --now mcfrs-ui
systemctl restart mcfrs-ui
# The per-call recorder follows the scanner (WantedBy=), so this does not start it now.
# Its spool is made by the unit's StateDirectory=. `systemctl disable mcfrs-calltap` stops recording.
systemctl enable mcfrs-calltap
# Expired day folders go hourly in every mode, not only while the recorder runs (ADR 0004 decision 4).
systemctl enable --now mcfrs-calltap-prune.timer
echo "installed. switch with: sdr-mode scanner | sdr-mode igate | sdr-mode   page: http://$(hostname):8095/"
