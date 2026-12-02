#!/usr/bin/env python3
"""Braille-display UI tests for bread-app-runtime widgets on NLS eReader /
Braille Reader firmware, running under qemu user-mode emulation.

Each run: bring up the firmware services (if not already up), start the test
harness (bread-harness) as the focused app, then drive it with injected
hwcommon.key_event onKeyEvent calls and assert on (a) the decoded braille
display and (b) the harness's toggle-state / activated-row log lines.

Every program in a chroot runs through bread-ns.sh (private mount and network
namespace, read-only /proc and /sys, private /dev). Configuration: local.conf.

  uitest.py                       # all scenarios, every configured firmware (in parallel)
  uitest.py --serial              # the firmwares one after the other
  uitest.py --fw 2.6.0 --scenario toggle
  uitest.py --probe space+dot4    # press one key, print display before/after
  uitest.py --list
"""
import argparse, importlib.util, os, re, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = HERE / 'work'
OUT = WORK / 'out'

def load_config():
    """local.conf: the same KEY=VALUE file scripts/lib.sh reads."""
    conf = {}
    path = HERE / 'local.conf'
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            conf[key.strip()] = value.strip().strip('"')
    return conf

CONF = load_config()
FIRMWARES = CONF.get('FIRMWARES', '3.1.0 3.0.1 2.6.0').split()
FW = {v: Path(CONF.get(f"CHROOT_{v.replace('.', '_')}", WORK / 'chroot' / v)).resolve() for v in FIRMWARES}
EEPROM = CONF.get('EEPROM', '')                     # optional; see README
APP = 'com.humanware.app.terminal'
CMD_FILE = '/tmp/bread-harness.cmd'                 # inside the chroot
CELLS = 20
HARNESS_LOG = '/tmp/uitest-harness.log'
# Where a scenario's own app binary (program=...) is staged in the chroot, and the runtime it links.
PROGRAM = '/usr/bin/bread-app-program'
RUNTIME_LIBRARY = '/opt/lib/bread-app-runtime/libbread-app.so'
INJECT_FIFO = '/tmp/inject.fifo'                    # inside the chroot: injectseq --serve
INJECT_ACK = '/tmp/inject.ack'
NOTIFICATION_LOG = '/tmp/notificationCenter.log'      # inside the chroot (services.sh)
# The firmware's own apps (in /usr/bin) that a walk may start, or baker may start in the background.
FIRMWARE_APPS = ('appmenu', 'SystemSettings', 'terminal', 'bookreader', 'filemanager', 'nfbNewsLine', 'clock',
                 'calculator', 'Keypad', 'nlsbard', 'daisy_online', 'bookshare', 'eole', 'WifiManager',
                 'BluetoothManager', 'downloadManager', 'UpdateMngr')
SPEECH_LOG = '/tmp/audiostub.log'                    # inside the chroot: audiostub's [TTS] lines             # inside the chroot

# ---- key encoding (captured from a real 3.1.0 device with dbus-monitor) -----
# onKeyEvent(y type, y state, y modifier, u code, y keyboardSource); braille
# keyboard source = 1. Raw keys: type 0, evdev code (dot n = 496+n, Space = 505).
# Space chords: after the raw events, type 2 / state 255 / code 0xF800|dot-bits.
DOT = {n: 496 + n for n in range(1, 9)}
SPACE = 505
SRC = 1

def dot_bits(dots):
    return sum(1 << (d - 1) for d in dots)

def space_chord(*dots):
    seq = [f'0:1:{SPACE}'] + [f'0:1:{DOT[d]}' for d in dots]
    seq += [f'0:0:{DOT[d]}' for d in reversed(dots)]
    seq += [f'2:255:{0xF800 | dot_bits(dots)}', f'0:0:{SPACE}']
    return seq

def char_chord(bits):
    """A typed braille character: the dot keys down and up, then type 1 / state 1 with the
    Unicode braille pattern (0x2800 | dots). Captured from a 3.1.0 device."""
    dots = [d for d in range(1, 9) if bits >> (d - 1) & 1]
    return ([f'0:1:{DOT[d]}' for d in dots] + [f'0:0:{DOT[d]}' for d in reversed(dots)]
            + [f'1:1:{0x2800 | bits}'])

KEYS = {
    # Verified in the sim: activates a focused toggle (computer braille Enter).
    'enter': space_chord(8),
    # From keymaps (NextLine=Dots49, PrevLine=Dots19) and seen in the device capture.
    'next': space_chord(4),
    'prev': space_chord(1),
    # Exit=Dots159 (Space+E) in keymap_ui_toolbox.xml: cancels an edit, closes a choice list.
    'exit': space_chord(1, 5),
    # Thumb keys, from the device capture: raw evdev code down and up, then a chord with the
    # key's bit (Previous bit 20, Next bit 23).
    'thumb-next': ['0:1:611', '0:0:611', f'2:255:{0x800000}'],
    'thumb-prev': ['0:1:610', '0:0:610', f'2:255:{0x100000}'],
    # The side volume keys (gpio_keys): raw evdev KEY_VOLUMEUP / KEY_VOLUMEDOWN down and up, then
    # the key event with that code (type 2), which BaseApp maps to SetVolumeUp/Down. Not captured
    # from a device: on the reader the apps read the key device themselves.
    'volume-up': ['0:1:115', '0:0:115', '2:255:115'],
    'volume-down': ['0:1:114', '0:0:114', '2:255:114'],
}
def key_seq(name):
    if name in KEYS:
        return KEYS[name]
    m = re.fullmatch(r'space\+dots?([1-8]+)', name)
    if m:
        return space_chord(*[int(c) for c in m.group(1)])
    raise SystemExit(f'unknown key {name!r}; known: {", ".join(KEYS)} or space+dotsNNN')

# ---- helpers ------------------------------------------------------------------
def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)

def read(path):
    """A file in a chroot, as text ('' if missing). The services and test apps run as root but
    leave their logs readable, so no sudo (which costs a process per poll)."""
    try:
        return Path(path).read_text(errors='replace')
    except FileNotFoundError:
        return ''

# The device model is EEPROM byte 7. The firmware treats every braille model but the NLS eReader
# (5) as having text-to-speech: Capabilities::hasTTSAvailable() is "model != 5", and without it
# the UI never speaks. Speech scenarios therefore run as an APH Chameleon 20 (1), another 20-cell
# braille model, using a copy of the configured EEPROM with only that byte changed.
SPEAKING_MODEL = 1
# Braille Reader 2.6 never runs on an NLS eReader (and its notification centre does not start up
# as one), so on 2.6 every scenario runs as the Chameleon; only 3.1 runs as the configured EEPROM.
FIRMWARE_MODEL = {'2.6.0': SPEAKING_MODEL}

def scenario_model(fw, sc):
    return SPEAKING_MODEL if sc.get('speaks') else FIRMWARE_MODEL.get(fw)

# Cellshock's nls-speech package adds speech to the NLS eReader: bread-app-run preloads its
# adapter into Bread apps, and the adapter sends what the UI says to the nls-audio worker's
# socket, which audiostub stands in for. The adapter is an Openbread binary, fetched from a
# device by scripts/fetch-nls-speech.sh into work/nls-speech/ (never committed).
NLS_SPEECH_FIRMWARES = {'3.1.0', '3.0.1'}           # its Bread-Targets: eReader 3.0.1 and 3.1.0

def nls_speech_adapter():
    found = sorted((HERE / 'work' / 'nls-speech').glob('adapter-*.so'))
    return found[-1] if found else None

# The whole speech stack from packages (--nls-stack DIR: nls-audio and nls-speech .ipk files):
# both adapters preloaded as nls-audio's S62apps wrapper does, and the real worker, with
# nls-speech's normalize as its synthesizer and a player that logs each phrase to the speech
# log as "[TTS] worker" when it starts and "[TTS] cut" if it is cut off. A phrase "plays" for
# 30 ms a character (at most 3 s), so interruptions show. The worker has its own socket.
STACK_SOCKET = '/run/nls-worker/capture.sock'
STACK_PRELOAD = '/opt/lib/nls-speech/adapter-0.6-4.so:/opt/lib/nls-audio/adapter-0.6-4.so'
STACK_SAY = '#!/bin/sh\n[ "$1" = say ] || exit 0\nexec /opt/lib/nls-speech/normalize\n'
STACK_PLAY = r"""#!/bin/sh
# A sound file (the worker's volume blip and boundary beep) is an argument; speech comes on stdin.
for last; do :; done
case "$last" in *.wav) echo "[SOUND] worker ${last##*/}" >> /tmp/audiostub.log; exit 0;; esac
text=$(cat | tr '\n"' '  ')
trap 'echo "[TTS] cut: \"$text\"" >> /tmp/audiostub.log; exit 0' TERM
echo "[TTS] worker: \"$text\"" >> /tmp/audiostub.log
sleep "$(awk -v n=${#text} 'BEGIN { t = n * 0.03; print (t > 3 ? 3 : t) }')" & wait
"""

def install_stack(sim, packages):
    """Unpack the packages' files into the chroot and start the worker (see STACK_SOCKET)."""
    import tarfile, tempfile, io
    for ipk in sorted(Path(packages).glob('*.ipk')):
        with tempfile.TemporaryDirectory() as tmp:
            # opkg's format: a gzipped tar (or an ar archive) holding data.tar.gz.
            if run(['tar', '-xzf', str(Path(ipk).resolve()), '-C', tmp]).returncode:
                run(['ar', 'x', str(Path(ipk).resolve())], cwd=tmp)
            done = run(['sudo', 'tar', '-xzf', str(Path(tmp) / 'data.tar.gz'), '-C', str(sim.root)])
            if done.returncode:
                raise SystemExit(f'{ipk}: {done.stderr}')
    if os.environ.get('UITEST_STACK_ADAPTER'):      # debugging: another build of nls-speech's adapter
        run(['sudo', 'install', '-m', '755', os.environ['UITEST_STACK_ADAPTER'],
             f'{sim.root}/opt/lib/nls-speech/adapter-0.6-4.so'])
    for name, body in (('say', STACK_SAY), ('play', STACK_PLAY)):
        path = Path(tempfile.mkstemp()[1]); path.write_text(body)
        run(['sudo', 'install', '-D', '-m', '755', str(path), f'{sim.root}/opt/lib/uitest/{name}']); path.unlink()
    sim.preload = STACK_PRELOAD
    sim.stack_preload = STACK_PRELOAD
    sim.ensure_services()           # restarts kill every process in the chroot: the worker after
    sim.ns(f'pkill -f "[n]ls-audio/worker --speak" ; rm -f {STACK_SOCKET}; mkdir -p /run/nls-worker /opt/etc && '
           'NLS_AUDIO_ROOT= /opt/lib/nls-audio/control import enabled 1 >/dev/null 2>&1; '
           'NLS_AUDIO_SYNTHESIZER=/opt/lib/uitest/say NLS_AUDIO_APLAY=/opt/lib/uitest/play '
           'NLS_AUDIO_INPUT=/nonexistent NLS_AUDIO_JACK_DEVICE=/nonexistent '
           # As nls-audio's service: on 3.1 the firmware's audio server owns the volume.
           f'NLS_AUDIO_FIRMWARE_VOLUME={1 if sim.fw == "3.1.0" else 0} '
           f'exec /opt/lib/nls-audio/worker --speak {STACK_SOCKET} > /tmp/nls-worker.log 2>&1')
    end = time.time() + 30
    while time.time() < end and not (sim.root / STACK_SOCKET.lstrip('/')).exists():
        time.sleep(0.2)
    sim.capture_socket = STACK_SOCKET

def stack_keymaps(sim, on):
    """Add the stack's keys (nls-audio's keymap.awk with /opt/lib/nls-audio/keys/*.keys, as its
    boot step does on the reader) to the chroot's eReader keymaps, or put the stock ones back."""
    keymaps = sim.root / 'etc/keymapping'
    for stock in keymaps.glob('*.xml.stock'):
        run(['sudo', 'cp', str(stock), str(stock.with_suffix(''))])
        if not on:
            run(['sudo', 'rm', '-f', str(stock)])
    if not on:
        return
    lib = sim.root / 'opt/lib/nls-audio'
    keys = [line.split('\t') for f in sorted((lib / 'keys').glob('*.keys'))
            for line in f.read_text().splitlines() if line and not line.startswith('#')]
    for name in sorted({k[1] for k in keys if len(k) == 5 and k[0] == sim.fw}):
        live = keymaps / f'keymap_{name}.xml'
        additions = ''.join('\t'.join(k[2:]) + '\n' for k in keys if len(k) == 5 and k[0] == sim.fw and k[1] == name)
        with tempfile.NamedTemporaryFile('w', delete=False) as f:
            f.write(additions)
        patched = run(['awk', '-v', f'additions={f.name}', '-f', str(lib / 'keymap.awk'), str(live)])
        os.unlink(f.name)
        if patched.returncode:
            raise SystemExit(f'keymap_{name}.xml: {patched.stderr}')
        run(['sudo', 'cp', '-n', str(live), str(live) + '.stock'])
        run(['sudo', 'sh', '-c', 'cat > "$1"', '-', str(live)], input=patched.stdout)

def eeprom_for(model, keyboard=None):
    """The configured EEPROM, or a copy of it with the model byte (7) or the keyboard type byte
    (6: 1 braille, 3 arrow keys, 4 multitap) changed (under work/)."""
    if not EEPROM or (model is None and keyboard is None):
        return EEPROM
    data = bytearray(Path(EEPROM).read_bytes())
    want = bytearray(data)
    if model is not None: want[7] = model
    if keyboard is not None: want[6] = keyboard
    if want == data:
        return EEPROM
    data = want
    out = HERE / 'work' / (f'eeprom-model{data[7]}.bin' if keyboard is None else f'eeprom-model{data[7]}-keyboard{keyboard}.bin')
    if not out.exists() or out.read_bytes() != data:
        tmp = out.with_suffix(f'.{os.getpid()}')   # the firmwares' runs may write it at once
        tmp.write_bytes(bytes(data)); os.replace(tmp, out)
    return str(out)

def ns_argv(fw, capture=None, mode=None, eeprom=None):
    argv = [str(HERE / 'bread-ns.sh')]
    eeprom = EEPROM if eeprom is None else eeprom
    if eeprom and capture is not None:              # services and apps read the EEPROM
        argv += ['--eeprom', eeprom]
    if capture is not None:
        argv += ['--capture', str(capture)]
    return argv + [str(FW[fw])] + ([mode] if mode else [])

def chroot(fw, *argv):
    """Run a firmware program to completion (D-Bus tools, injectseq)."""
    return run(ns_argv(fw, mode='--') + list(argv))

def bus_names(fw):
    r = chroot(fw, '/usr/bin/dbus-send', '--system', '--print-reply',
               '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus',
               'org.freedesktop.DBus.ListNames')
    return set(re.findall(r'"([^"]+)"', r.stdout))

def harness_pids(fw):
    """The test app's processes: bread-harness (runtime) or bread-sdk-harness (Bread SDK)."""
    return sorted(set(sudo_pids(fw, '/usr/bin/bread-harness')) | set(sudo_pids(fw, '/usr/bin/bread-sdk-harness'))
                  | set(sudo_pids(fw, PROGRAM)))

def sudo_pids(fw, match=None):
    # /proc/PID/root of root-owned processes needs privileges; ask via sudo.
    r = run(['sudo', 'python3', '-c', f'''
import os
from pathlib import Path
for p in Path("/proc").iterdir():
    if not p.name.isdigit(): continue
    try:
        if os.readlink(p/"root") != {str(FW[fw])!r}: continue
        c = (p/"cmdline").read_bytes().replace(b"\\0", b" ").decode(errors="replace")
    except OSError: continue
    if {match!r} is None or {match!r} in c: print(p.name)
'''])
    return [int(x) for x in r.stdout.split()]

def switches(fw, match):
    """Voluntary context switches of the chroot's processes whose command line contains MATCH,
    summed over their threads: how often they have slept and woken."""
    r = run(['sudo', 'python3', '-c', f'''
import os
from pathlib import Path
total = 0
for p in Path("/proc").iterdir():
    if not p.name.isdigit(): continue
    try:
        if os.readlink(p/"root") != {str(FW[fw])!r}: continue
        if {match!r} not in (p/"cmdline").read_bytes().replace(b"\\0", b" ").decode(errors="replace"): continue
        for t in (p/"task").iterdir():
            for line in (t/"status").read_text().splitlines():
                if line.startswith("voluntary_ctxt_switches:"): total += int(line.split()[1])
    except OSError: continue
print(total)
'''])
    return int(r.stdout.strip() or 0)

def decoder(fw):
    os.environ['BRAILLE_TABLES'] = str(FW[fw] / 'usr/share/liblouis/tables')
    spec = importlib.util.spec_from_file_location(f'bd_{fw}', HERE / 'braille_decode.py')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod

class Sim:
    def __init__(self, fw):
        self.fw = fw
        self.root = FW[fw]
        if not (self.root / 'usr/bin/qemu-arm-static').exists():
            raise SystemExit(f'{fw}: no chroot at {self.root} (see scripts/setup-chroot.sh)')
        OUT.mkdir(parents=True, exist_ok=True)
        self.cap = OUT / f'capture-{fw}.bin'
        self.bd = decoder(fw)
        # NLS eReader 3.0.1 has no audio server (nor a D-Bus policy for one): its UI is silent and
        # never calls it, and the speech scenarios, which need text-to-speech, skip there.
        self.audio = (self.root / 'etc/dbus-1/system.d/audioserver.conf').exists()
        self.log = self.root / HARNESS_LOG.lstrip('/')
        self.mark = 0
        self.eeprom = EEPROM
        self.preload = ''          # LD_PRELOAD for the test app (e.g. nls-speech's adapter)
        self.app = 'runtime'       # which test app: 'runtime' (bread-harness) or 'sdk'
        self.surface_root = False  # sdk: the root is a surface (BREAD_SURFACE_ROOT), not a widget list
        self.wait = False          # the harness waits until something happens (BREAD_POLL_WAIT)
        self.ready = 'polling for' # the test app's log line once it is in its loop
        self.key_dest = None       # a firmware app's unique bus name: keys go to it, not the test app
        self.firmware_app = None   # the firmware app running (start_firmware_app), its binary

    # -- environment --
    def ns(self, command):
        """Start a shell command in the chroot, detached (services, the harness)."""
        if not self.cap.exists():
            self.cap.write_bytes(b''); self.cap.chmod(0o666)
        return subprocess.Popen(ns_argv(self.fw, self.cap, '--shell', self.eeprom) + [command],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)

    def use_model(self, model, keyboard=None):
        """Run the services and the test app as device MODEL (None: the configured EEPROM's) with
        KEYBOARD (None: its own)."""
        self.eeprom = eeprom_for(model, keyboard)
        self.ensure_services()

    def ensure_services(self, timeout=240):
        need = {'com.humanware.service.baker', 'com.humanware.service.brailletranslator'}
        if self.audio: need.add('com.humanware.service.audioserver')
        # Which EEPROM image the running services read, and which audiostub build they run: a
        # change to either restarts them.
        marker = self.root / 'tmp/uitest-services'
        stub = self.root / 'usr/bin/audiostub'
        stack = getattr(self, 'stack_preload', '')
        wanted = f'{self.eeprom or "-"} {stub.stat().st_mtime_ns if stub.exists() else 0} {stack or "-"}'
        stack_keymaps(self, bool(stack))
        started = read(marker).strip()
        if need <= bus_names(self.fw) and started == wanted:
            self.ensure_injector()
            return
        for pid in sudo_pids(self.fw):              # services.sh replaces a stale bus socket
            run(['sudo', 'kill', '-9', str(pid)])
        ready = self.root / 'tmp/services-ready'    # services.sh is done (it waits for some)
        run(['sudo', 'rm', '-f', str(ready)])
        # With the speech stack, the services get the adapters as from nls-audio's S62apps wrapper.
        self.ns((f'LD_PRELOAD={stack} NLS_AUDIO_CAPTURE_SOCKET={STACK_SOCKET} '
                 'AUDIOSTUB_CAPTURE_SOCKET=/run/nls-audio/capture.sock ' if stack else '') + '/services.sh')
        end = time.time() + timeout
        while time.time() < end:
            if ready.exists() and need <= bus_names(self.fw):
                run(['sudo', 'sh', '-c', 'echo "$1" > "$2"', '-', wanted, str(marker)])
                self.ensure_injector()
                return
            time.sleep(0.5)
        raise RuntimeError(f'{self.fw}: services did not come up')

    def ensure_injector(self):
        """Keep injectseq --serve running in the chroot: key presses go to it through a FIFO
        rather than each starting sudo, a namespace and a qemu process. Restarting the services
        kills it (they share the chroot's processes); it is started again here."""
        fifo = self.root / INJECT_FIFO.lstrip('/')
        if getattr(self, 'injector_ok', False) and fifo.exists() and sudo_pids(self.fw, '/usr/bin/injectseq'):
            return
        for pid in sudo_pids(self.fw, '/usr/bin/injectseq'):
            run(['sudo', 'kill', '-9', str(pid)])
        run(['sudo', 'rm', '-f', str(fifo), str(self.root / INJECT_ACK.lstrip('/'))])
        self.ns(f'exec /usr/bin/injectseq --serve {INJECT_FIFO} {INJECT_ACK}')
        end = time.time() + 20
        while time.time() < end and not fifo.exists():
            time.sleep(0.1)
        self.injector_ok = fifo.exists()
        self.inject_id = 0

    def inject(self, seq):
        """Send a key sequence and wait until it has been sent (as one-shot injectseq did)."""
        if getattr(self, 'injector_ok', False):
            self.inject_id += 1
            try:
                fd = os.open(self.root / INJECT_FIFO.lstrip('/'), os.O_WRONLY | os.O_NONBLOCK)
                try:
                    os.write(fd, f'{self.inject_id} {SRC} {" ".join(seq)}\n'.encode())
                finally:
                    os.close(fd)
                ack = self.root / INJECT_ACK.lstrip('/')
                end = time.time() + 10 + 0.05 * len(seq)
                while time.time() < end:
                    if f'done {self.inject_id}\n' in read(ack):
                        return
                    time.sleep(0.02)
            except OSError:
                pass
            self.injector_ok = False       # fall back below; the next scenario restarts it
        r = chroot(self.fw, '/usr/bin/injectseq', str(SRC), *seq)
        if r.returncode:
            raise RuntimeError(f'injectseq failed: {r.stderr.strip()}')

    def start_harness(self, toggle_only, seconds=600, timeout=180):
        self.stop_harness()
        self.cap.write_bytes(b''); self.cap.chmod(0o666)
        run(['sudo', 'rm', '-f', str(self.log)])
        env = ('BREAD_TOGGLE_ONLY=1 ' if toggle_only else '') + ('BREAD_SURFACE_ROOT=1 ' if self.surface_root else '')
        env += 'BREAD_POLL_WAIT=1 ' if self.wait else ''
        env += f'BREAD_POLL_SECONDS={seconds}'
        if self.preload:            # as bread-app-run starts Bread apps
            env += f' LD_PRELOAD={self.preload} NLS_AUDIO_CAPTURE_PROMPTS=1'
        program = {'sdk': f'/usr/bin/bread-sdk-harness {APP} 1 {APP}',
                   'program': f'{PROGRAM} {APP} 1 {APP}'}.get(self.app, f'/usr/bin/bread-harness /usr/lib {APP} 1')
        self.ns(f'{env} exec {program} > {HARNESS_LOG} 2>&1')
        end = time.time() + timeout
        while time.time() < end:
            text = self.log_text()
            if self.ready in text:
                break
            if 'FAILED' in text or 'ERR=' in text:
                raise RuntimeError(f'{self.fw}: harness failed:\n{text}')
            time.sleep(0.25)
        else:
            raise RuntimeError(f'{self.fw}: harness never reached its poll loop')
        r = chroot(self.fw, '/usr/bin/dbus-send', '--system', '--print-reply', f'--dest={APP}',
                   '/appFocusManagement', 'hwcommon.appFocusManagement.onResume', 'string:')
        if r.returncode:
            raise RuntimeError(f'{self.fw}: onResume failed: {r.stderr.strip()}')

    def stop_harness(self):
        for pid in harness_pids(self.fw):
            run(['sudo', 'kill', '-9', str(pid)])
        if self.firmware_app:
            self.stop_firmware_app()

    # -- the firmware's own apps --
    def baker(self, method, *args):
        """Call baker's activity manager (hwcommon.activityMngr) and return dbus-send's output."""
        return chroot(self.fw, '/usr/bin/dbus-send', '--system', '--print-reply',
                      '--dest=com.humanware.service.baker', '/activity_mngr',
                      f'hwcommon.activityMngr.{method}', *args).stdout

    def registered_apps(self):
        """The app ids registered with baker (an app registers once its UI is up); one shell in
        the chroot asks for each id."""
        script = ('for i in $(seq 0 47); do dbus-send --system --print-reply '
                  '--dest=com.humanware.service.baker /activity_mngr hwcommon.activityMngr.isRegistered '
                  'int32:$i 2>/dev/null | grep -q true && echo $i; done')
        r = chroot(self.fw, '/bin/sh', '-c', script)
        return {int(x) for x in r.stdout.split()}

    def start_firmware_app(self, binary, setup='', timeout=240):
        """Start one of the firmware's apps (BINARY in /usr/bin) as S62apps would, wait until it
        registers with baker, and give it the focus through baker (requestFocusChange), so that
        it draws and speaks as on the device. Keys then go to its bus name. SETUP is a shell
        command run first in the app's namespace (e.g. files for it in /mnt/user, which each
        namespace has its own of). The NLS speech adapter (self.preload) is preloaded the way
        nls-audio's S62apps wrapper does."""
        self.stop_harness()
        self.stop_firmware_app()
        self.cap.write_bytes(b''); self.cap.chmod(0o666)
        baker_log = self.root / 'tmp/baker.log'
        mark = len(read(baker_log))
        before = self.registered_apps()
        # In the foreground: without DAEMONIZE_APPS (which S62apps sets, and which an app takes as set
        # whatever its value). bread-ns.sh keeps the braille capture's reader only while its command
        # runs, and an app that forked away from it dies writing to the display with no reader.
        env = 'unset DAEMONIZE_APPS;'
        if self.preload:
            env += (f' LD_PRELOAD={self.preload} NLS_AUDIO_CAPTURE_PROMPTS=1'
                    f' NLS_AUDIO_CAPTURE_SOCKET={getattr(self, "capture_socket", "/run/nls-audio/capture.sock")}')
        self.ns(f'{setup + "; " if setup else ""}{env} exec /usr/bin/{binary} > /tmp/fwapp-{binary}.log 2>&1')
        self.firmware_app = binary
        end = time.time() + timeout; unique = None
        while time.time() < end and not unique:
            m = re.findall(r'Registered app (.+?) from (:\d+\.\d+)', read(baker_log)[mark:])
            unique = m[0][1] if m else None
            if not unique: time.sleep(0.5)
        if not unique:
            raise RuntimeError(f'{self.fw}: {binary} did not register with baker')
        # Its id: the new registration, or, when registering it made baker start others in the
        # background (the main menu starts the terminal and the book reader), the one whose focus
        # change baker sends to this app (its log: "onResume (:1.N)").
        new = sorted(self.registered_apps() - before)
        self.app_id = None
        for candidate in new:
            mark = len(read(baker_log))
            self.baker('requestFocusChange', f'int32:{candidate}')
            if len(new) == 1 or f'onResume ({unique})' in read(baker_log)[mark:]:
                self.app_id = candidate
                break
        if self.app_id is None:
            raise RuntimeError(f'{self.fw}: {binary}: none of the new app ids {new} is it')
        self.key_dest = unique
        self.set_mark()
        if len(new) > 1:                # the others had the focus meanwhile: give it back
            self.baker('requestFocusChange', f'int32:{self.app_id}')
        end = time.time() + 90          # keys sent before it has drawn would be lost
        while time.time() < end and self.display() is None:
            time.sleep(0.25)
        return self.app_id, unique

    def stop_firmware_app(self):
        """Stop the firmware apps in the chroot: the one started and those baker started with it
        (the main menu starts the terminal, whose bus name the test apps use, and the book
        reader). baker restarts an app that leaves without closing (restartCrashedApp), so they
        are killed until they stay gone."""
        for _ in range(6):
            pids = [pid for name in FIRMWARE_APPS for pid in sudo_pids(self.fw, f'/usr/bin/{name}')]
            if not pids:
                time.sleep(2)
                if not any(sudo_pids(self.fw, f'/usr/bin/{name}') for name in FIRMWARE_APPS):
                    break
                continue
            for pid in pids:
                run(['sudo', 'kill', '-9', str(pid)])
            time.sleep(1)
        self.firmware_app = None; self.key_dest = None

    def calls(self):
        """The audio server calls since the last mark, in order: ('call', member, prio, flush),
        ('say', member, text), ('sound', what) -- audiostub's [CALL], [TTS] and [SOUND] lines."""
        text = self.speech_text()[getattr(self, 'speech_mark', 0):]
        out = []
        for line in text.splitlines():
            m = re.match(r'^\[CALL\] (\S+) (.*)$', line)
            if m:
                out.append(('call', m.group(1), m.group(2))); continue
            m = re.match(r'^\[TTS\] (\w+): "(.*)"$', line)
            if m:
                out.append(('say', m.group(1), ' '.join(m.group(2).split()))); continue
            m = re.match(r'^\[SOUND\] (.*)$', line)
            if m:
                out.append(('sound', m.group(1)))
        return out

    # -- observation --
    def log_text(self):
        return read(self.log)

    def display(self):
        data = self.cap.read_bytes()
        if len(data) < CELLS:
            return None
        frame = data[(len(data) // CELLS - 1) * CELLS:][:CELLS]
        return self.bd.decode(frame).rstrip()

    def events(self):
        """(toggle transitions [(id, from, to)], activated row ids) since the last mark."""
        text = self.log_text()[self.mark:]
        states = [tuple(map(int, t)) for t in re.findall(r'toggle (\d+) state (\d) -> (\d)', text)]
        rows = [int(x) for x in re.findall(r'activated row (\d+)', text)]
        return states, rows

    def set_mark(self):
        # A character offset, not a line count: the firmware logs to the same stderr and can
        # leave a partial line that the harness's next report is appended to.
        self.mark = len(self.log_text())
        self.speech_mark = len(self.speech_text())
        self.notify_mark = len(read(self.root / NOTIFICATION_LOG.lstrip('/')))
        self.app_log_mark = len(self.app_log())

    def app_log(self):
        """The firmware's own log for the test app (log4cplus, /tmp/APP.log)."""
        return read(self.root / 'tmp' / f'{APP}.log')

    def speech_text(self):
        return read(f'{self.root}{SPEECH_LOG}')

    def spoken(self):
        """Phrases the UI sent to the audio server since the last mark, in order."""
        text = self.speech_text()[getattr(self, 'speech_mark', 0):]
        # Runs of spaces vary between firmwares ("Test toggle:  Off" on 3.1).
        return [' '.join(p.split()) for p in re.findall(r'^\[TTS\] \w+: "(.*)"$', text, re.M)]

    def said_exactly(self, want, settle=2.5, timeout=8):
        """Exactly these phrases were spoken since the last mark (and nothing more for SETTLE s)."""
        end = time.time() + timeout
        while time.time() < end and self.spoken() != want:
            time.sleep(0.1)
        time.sleep(settle)
        said = self.spoken()
        return said == want, said

    def wait_queued(self, want, timeout=8):
        """A phrase containing WANT was spoken since the last mark queued after other speech (the
        audio server's interrupt flag clear; audiostub logs it as "queued")."""
        end = time.time() + timeout; seen = []
        while time.time() < end:
            text = self.speech_text()[getattr(self, 'speech_mark', 0):]
            seen = re.findall(r'^\[TTS\] (\w+): "(.*)"$', text, re.M)
            if any(m == 'queued' and want in t for m, t in seen):
                return True, seen
            time.sleep(0.1)
        return False, seen

    def silent(self, seconds):
        time.sleep(seconds)
        said = self.spoken()
        return not said, said

    def wait_said(self, want, timeout=8):
        """Some phrase spoken since the last mark contains WANT (or every item of a list, in order)."""
        wants = want if isinstance(want, list) else [want]
        end = time.time() + timeout
        said = []
        while time.time() < end:
            said = self.spoken()
            i = 0
            for phrase in said:
                if i < len(wants) and wants[i] in phrase:
                    i += 1
            if i == len(wants):
                return True, said
            time.sleep(0.1)
        return False, said

    # -- action --
    def press(self, name):
        self.set_mark()
        if name == 'menu-key':        # the context-menu key: Space+H on the NLS eReader, else Space+M
            name = 'space+dots125' if self.model() == 5 else 'space+dots134'
        if name.startswith('centre:'):  # to the notification centre (its system dialogs), as baker
            self.inject(['to=com.humanware.app.notification'] + key_seq(name[7:]))   # would send it
        else:
            self.inject(self.to_app() + key_seq(name))

    def model(self):
        """The device model the services and test app run as (EEPROM byte 7), or None."""
        return Path(self.eeprom).read_bytes()[7] if self.eeprom else None

    def type_text(self, text):
        """Type text in computer braille (the chroot's input grade), one injection for all of it."""
        cells = {c: m for m, c in self.bd.m2c.items()}
        seq = []
        for ch in text:
            if ch == ' ':
                seq += space_chord()
            elif ch in cells:
                seq += char_chord(cells[ch])
            else:
                raise ValueError(f'no computer-braille cell for {ch!r}')
        self.set_mark()
        self.inject(self.to_app() + seq)

    def to_app(self):
        """The injector's destination prefix: a firmware app's bus name (else the test app's)."""
        return [f'to={self.key_dest}'] if self.key_dest else []

    def command(self, line, timeout=20):
        """Append a live-update command for the harness; wait for its 'cmd ... rc=' ack."""
        self.set_mark()
        try:                        # the test apps make it writable for the runner
            with open(f'{self.root}{CMD_FILE}', 'a') as f:
                f.write(line + '\n')
        except PermissionError:
            run(['sudo', 'sh', '-c', f'cat >> {self.root}{CMD_FILE}'], input=line + '\n')
        end = time.time() + timeout
        while time.time() < end:
            for l in self.log_text()[self.mark:].splitlines():
                m = re.search(r'\] cmd (.*) rc=(-?\d+)(?: ERR=(.*))?$', l)
                if m and m.group(1) == line:
                    rc = int(m.group(2))
                    return rc >= 0, f'rc={rc}' + (f' {m.group(3)}' if m.group(3) else '')
            time.sleep(0.1)
        return False, 'no ack from harness'

    def wait_display(self, want, timeout=10):
        wants = want if isinstance(want, (list, tuple)) else [want]
        end = time.time() + timeout; got = None
        while time.time() < end:
            got = self.display()
            if got in wants:
                return True, got
            time.sleep(0.1)
        return False, got

    def display_stable(self, want, seconds=3):
        end = time.time() + seconds
        while time.time() < end:
            got = self.display()
            if got != want:
                return False, got
            time.sleep(0.1)
        return True, want

    def wait_events(self, state=None, row=None, timeout=8):
        tid, val = state if isinstance(state, tuple) else (10, state)
        end = time.time() + timeout
        while time.time() < end:
            states, rows = self.events()
            mine = [s for s in states if s[0] == tid]
            ok = (state is None or (mine and mine[-1][2] == val)) and (row is None or row in rows)
            if ok:
                return True, (states, rows)
            time.sleep(0.1)
        return False, self.events()

    def wait_value(self, kind, ident, want, timeout=8):
        """A text field's committed value / a choice's index, as the harness logged it after
        the row's activation (the latest report since the last mark)."""
        pattern = rf'text {ident} = \[(.*?)\] \*\*\*' if kind == 'text' else rf'choice {ident} = (\d+) '
        end = time.time() + timeout
        seen = []
        while time.time() < end:
            seen = re.findall(pattern, self.log_text()[self.mark:])
            if seen and seen[-1] == str(want):
                return True, seen
            time.sleep(0.1)
        return False, seen

    def notified(self, want, timeout=60):
        """The notification centre showed a notification with text WANT since the last mark (its
        own display and speech are not captured: its log is). Long timeout: on 2.6 it first waits
        30 s for com.humanware.service.powermanager, which does not run here, and queues what
        arrives meanwhile."""
        log = self.root / NOTIFICATION_LOG.lstrip('/')
        end = time.time() + timeout; seen = []
        while time.time() < end:
            text = read(log)[getattr(self, 'notify_mark', 0):]
            seen = re.findall(r'refreshNotification \S+ \[[^]]*\]: (.*)$', text, re.M)
            if want in seen:
                return True, seen
            time.sleep(0.1)
        return False, seen

    def sounds(self):
        """Sound files and tones played through the audio server since the last mark (audiostub's
        [SOUND] lines: a file's name, or "beep N")."""
        text = self.speech_text()[getattr(self, 'speech_mark', 0):]
        return [p.split('/')[-1] for p in re.findall(r'^\[SOUND\] (.*)$', text, re.M)]

    def beeped(self, want, timeout=30):
        """WANT (a sound file's name, or "beep N") played since the last mark, as the notification
        centre plays a dialog's FEEDBACK or brt_feedback's. Long timeout: the centre is a separate
        process, slow on 2.6 while both firmwares run."""
        end = time.time() + timeout
        while time.time() < end and want not in self.sounds():
            time.sleep(0.1)
        return want in self.sounds(), self.sounds()

    def no_event(self, seconds):
        time.sleep(seconds)
        seen = re.findall(r'event (\w+ container \d+ row \d+ value -?\d+)', self.log_text()[self.mark:])
        return not seen, seen

    def wait_event(self, want, timeout=8):
        """A runtime event the harness logged since the last mark: 'activated C R' (row R in
        container C), or 'exit C' / 'closed C V' / 'answered C R V'."""
        end = time.time() + timeout
        seen = []
        while time.time() < end:
            text = self.log_text()[self.mark:]
            seen = [f'activated {c} {r}' for r, c in re.findall(r'activated row (\d+) on container (\d+)', text)]
            for kind, c, row, value in re.findall(r'event (\w+) container (\d+) row (\d+) value (-?\d+)', text):
                seen.append({'exit': f'exit {c}', 'back': f'back {c}',
                             'closed': f'closed {c} {value}'}.get(kind, f'{kind} {c} {row} {value}'))
            if want in seen:
                return True, seen
            time.sleep(0.1)
        return False, seen

    def pause(self):
        """What baker sends the app when focus moves to the menu (onPause). The simulator has
        no menu app, so a close that went Home first (bread_app_close) waits for this."""
        r = chroot(self.fw, '/usr/bin/dbus-send', '--system', '--print-reply', f'--dest={APP}',
                   '/appFocusManagement', 'hwcommon.appFocusManagement.onPause', 'int32:0')
        return not r.returncode, r.stderr.strip() or 'paused'

    def wait_top(self, want, timeout=8):
        """The SDK test app's screen stack has WANT on top (its latest 'top' report)."""
        end = time.time() + timeout
        top = None
        while time.time() < end:
            tops = re.findall(r'\*\*\* top (\d+) \*\*\*', self.log_text())
            top = int(tops[-1]) if tops else 0
            if top == want:
                return True, top
            time.sleep(0.1)
        return False, top

    def wait_exit(self, timeout=30):
        """The harness left its loop and closed the runtime cleanly."""
        end = time.time() + timeout
        while time.time() < end:
            log = self.log_text()
            bad = [w for w in ('Segmentation', 'Aborted', 'terminate called', 'signal 11') if w in log]
            if bad:
                return False, f'faults {bad}'
            # The C harnesses log DONE; a scenario's own program has simply exited.
            if ('[harness] DONE' in log or self.app == 'program') and not harness_pids(self.fw):
                return True, 'closed cleanly'
            time.sleep(0.1)
        return False, 'still running'

    def stress(self, seconds):
        """Harness relabels/rebuilds continuously while we inject keys as fast as we can."""
        ok, detail = self.command(f'stress {seconds}')
        if not ok:
            return False, detail
        # Enter opens choice lists and edit mode on the rebuilt rows; Exit closes/cancels them
        # (on the app's own list it does nothing). It ends on Exit so the list is current.
        keys = ['next', 'next', 'prev', 'enter', 'next', 'enter', 'prev', 'exit', 'prev', 'enter', 'exit']
        end = time.time() + seconds; n = 0
        while time.time() < end:
            self.press(keys[n % len(keys)]); n += 1
        for _ in range(4):             # close any question still open (Exit on the root: nothing)
            self.press('exit')
        deadline = time.time() + 60
        while time.time() < deadline and 'stress done' not in self.log_text():
            time.sleep(0.25)
        log = self.log_text()
        bad = [w for w in ('Segmentation', 'Aborted', 'terminate called', 'signal 11', 'poll err') if w in log]
        done = re.search(r'stress done after (\d+) updates', log)
        alive = APP in bus_names(self.fw)
        ok = bool(done) and alive and not bad
        return ok, f'{n} keys, {done.group(1) if done else "?"} updates, alive={alive}, faults={bad}'

# ---- scenarios ----------------------------------------------------------------
# Steps: ('display', text | [texts])  display shows (one of) this, within 10 s
#        ('stable', text)             display stays exactly this for 3 s
#        ('press', key)               inject a key
#        ('type', text)               type text in computer braille
#        ('cmd', line)                live-update command to the harness (must ack rc>=0)
#        ('state', 0|1 | (id, 0|1))   toggle reached this state (id defaults to 10)
#        ('activated', row_id)        brt_poll reported this row
#        ('text', (id, value))        a text field committed this value (logged on its activation)
#        ('choice', (id, index))      a choice reported this selection (logged on its activation)
#        ('stress', seconds)          harness updates continuously under key injection
#        ('reject', line)             live-update command that must fail (rc=-1)
#        ('noreport', seconds)        no activation reported since the last action, for this long
#        ('sleep', seconds)           wait
#        ('event', 'KIND C ...')      runtime event since the last action: 'activated C ROW',
#                                     'exit C', 'closed C REASON', 'answered C ROW VALUE'
#        ('exited', None)             the test app closed the runtime and exited without a fault
#        ('top', screen)              the SDK test app's screen stack has this screen on top
#        ('notified', text)           the notification centre showed TEXT (a toast)
#        ('logged', text)             the test app logged a line containing TEXT since the last action
#        ('translated', (speech, id, text))  brt_translate / bread_app_translate gives TEXT
#        ('translates', [id, ...])    each translates (not to itself); one command (SDK app)
#        ('noevent', seconds)         no runtime event for this long
#        ('nokey', seconds)           no key event (brt_set_keys) for this long
#        ('pause', None)              baker's onPause, as when focus moves to the menu
#        ('kept', seconds)            the firmware didn't take a key on to the main menu (its "No
#                                     Container handled this, escaping to main menu", which an
#                                     unhandled Exit leaves the app with) since the last action
# Scenarios with app='sdk' run bread-sdk-harness (the Bread SDK, app.h, with a widget root);
# its events use the same lines, with 'back' for BREAD_EVENT_BACK.
#        ('said', text | [texts])     spoken since the last action: a phrase containing text (a list:
#                                     phrases containing each, in that order)
#        ('said_exactly', [texts])    exactly these phrases were spoken since the last action
#        ('look', seconds)            after SECONDS, what the display shows and what was spoken since
#                                     the last action, in the step's detail; never fails
#        ('queued', text)             spoken since the last action after other speech, not interrupting it
#        ('beeped', file)             the sound FILE (its name) or "beep N" played (a feedback sound)
#        ('nosound', seconds)         no sound played since the last action, for this long
#        ('idle', (seconds, most))    over SECONDS, the app's threads woke at most MOST times a second
#                                     (voluntary context switches)
#        ('wakeups', (seconds, most)) over SECONDS idle, the harness's poll loop turned at most MOST
#                                     times a second (scenarios with wait=True: BREAD_POLL_WAIT)
#        ('feedback', file)           as beeped, but none on the NLS eReader (model 5), whose firmware
#                                     plays no feedback sounds
#        ('silent', seconds)          nothing spoken since the last action, for this long
#        ('gap', (text, note))        a known gap: TEXT should be spoken but is not yet. Passes either
#                                     way; the detail says whether the gap is still there
# Scenarios with speaks=True run as a device model with text-to-speech (see SPEAKING_MODEL);
# the others run as the configured EEPROM's model.
#        ('display_late', (text, s))  like display, with a longer timeout
#
# Edit fields show as "Label ⣏value ⣹": dots 1-2-3-4-7-8 and 1-4-5-6-7-8 are the firmware's field
# delimiters, a lone dot 8 (⢀) is the editing cursor, and dots 7-8 under a letter mark selected
# text (entering edit mode selects the whole value, so typing replaces it).
def sdk_text_ids():
    """The ids of the Bread SDK's BREAD_TEXT_* macros (scripts/message-ids.py generates them)."""
    spec = importlib.util.spec_from_file_location('message_ids', HERE / 'scripts' / 'message-ids.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return [key for _, group in module.SDK_IDS for _, key in group]

def animated(text):
    """A wait screen's row: TEXT with the firmware's waiting animation (0 to 3 dots)."""
    return [text + '.' * n for n in range(4)]

SCENARIOS = {
    'toggle': dict(toggle_only=True, steps=[
        ('display', 'Test toggle: Off'),
        ('press', 'enter'), ('state', 1), ('activated', 10), ('display', 'Test toggle: On'),
        ('press', 'enter'), ('state', 0), ('activated', 10), ('display', 'Test toggle: Off'),
    ]),
    'rows': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('press', 'next'), ('display', 'Second action'),
        ('press', 'next'), ('display', 'Test toggle: Off'),
        ('press', 'enter'), ('state', 1), ('display', 'Test toggle: On'),
        ('press', 'prev'), ('display', 'Second action'),
        ('press', 'enter'), ('activated', 2),
        ('press', 'prev'), ('display', 'First action'),
        ('press', 'enter'), ('activated', 1),
    ]),
    'live': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'label 0 Changed first'), ('display', 'Changed first'),       # focused row redraws
        ('cmd', 'label 1 Changed second'), ('stable', 'Changed first'),      # other row: no redraw
        ('press', 'next'), ('display', 'Changed second'),
        ('press', 'next'), ('display', 'Test toggle: Off'),
        ('cmd', 'set 10 1'), ('state', 1), ('display', 'Test toggle: On'),   # app-set state
        ('cmd', 'toggle 11 0 Live toggle|Yes|No'),
        ('press', 'next'), ('display', 'Live toggle: No'),
        ('press', 'enter'), ('state', (11, 1)), ('activated', 11), ('display', 'Live toggle: Yes'),
        ('cmd', 'rows 1=Alpha;2=Beta;3=Gamma'), ('display', 'Gamma'),        # cursor 3 clamps to 2
        ('press', 'prev'), ('display', 'Beta'),
        ('press', 'enter'), ('activated', 2),
    ]),
    'text': dict(toggle_only=True, steps=[
        ('display', 'Test toggle: Off'),
        ('cmd', 'text 20 0 Name|Bob'),
        ('press', 'next'), ('display', 'Name ⣏Bob ⣹'),
        ('press', 'enter'), ('display', 'Name ⣏⣃⢕⢃ ⣹'),                    # editing, all selected
        ('type', 'al'), ('display', 'Name ⣏al⢀⣹'),
        ('press', 'enter'), ('activated', 20), ('text', (20, 'al')),
        ('display', 'Test toggle: Off'),                     # commit moves on (firmware moveNext)
        ('press', 'prev'), ('display', 'Name ⣏al ⣹'),
        ('press', 'enter'), ('type', 'zz'), ('display', 'Name ⣏zz⢀⣹'),
        ('press', 'exit'), ('display', 'Name ⣏al ⣹'), ('noreport', 2),  # cancel restores
        ('cmd', 'settext 20 Carol'), ('display', 'Name ⣏Carol ⣹'),     # app-set value
        ('press', 'enter'), ('display', 'Name ⣏⣉⢁⢗⢕⢇ ⣹'),
        # Set while it is edited (runtime 0.3-7): what is being edited, while nothing is typed;
        # after typing, the committed value only, which Exit puts back.
        ('cmd', 'settext 20 Dave'), ('display', 'Name ⣏⣙⢁⢧⢑ ⣹'),
        ('press', 'exit'), ('display', 'Name ⣏Dave ⣹'),
        ('press', 'enter'), ('type', 'zz'), ('display', 'Name ⣏zz⢀⣹'),
        ('cmd', 'settext 20 Carol'), ('stable', 'Name ⣏zz⢀⣹'),
        ('press', 'exit'), ('display', 'Name ⣏Carol ⣹'),
        ('cmd', 'text 21 2 PIN|12'),                         # numbers only
        ('press', 'next'), ('display', 'PIN ⣏12 ⣹'),
        ('press', 'enter'), ('type', '4a'), ('display', 'PIN ⣏4a⢀⣹'),
        # The firmware refuses the commit with a message. 3.1 drops out of edit mode while it
        # shows (the runtime then restores the committed value); 2.6 stays in edit mode.
        ('press', 'enter'), ('display_late', (['PIN ⣏12 ⣹', 'PIN ⣏⢲⢁ ⣹'], 20)),
        ('press', 'exit'), ('display', 'PIN ⣏12 ⣹'), ('noreport', 1),
        ('press', 'enter'), ('type', '42'), ('press', 'enter'),
        ('activated', 21), ('text', (21, '42')),
    ]),
    'choice': dict(toggle_only=True, steps=[
        ('display', 'Test toggle: Off'),
        ('cmd', 'choice 30 1 Speed|Slow|Medium|Fast'),
        ('press', 'next'), ('display', 'Speed: Medium'),
        ('press', 'enter'), ('display', 'Medium'),          # the firmware's list, on the current one
        ('press', 'next'), ('display', 'Fast'),
        ('press', 'enter'), ('activated', 30), ('choice', (30, 2)), ('display', 'Speed: Fast'),
        ('press', 'enter'), ('display', 'Fast'),
        ('press', 'exit'), ('display', 'Speed: Fast'), ('noreport', 2),   # closed unchanged
        ('cmd', 'setchoice 30 0'), ('display', 'Speed: Slow'),
        ('cmd', 'cursor 0'), ('display', 'Test toggle: Off'),
        ('cmd', 'cursor 1'), ('display', 'Speed: Slow'),
        # Rebuild while the list is open, then choose after the 10 s grace: the list points at
        # the removed row, which must stay alive until the app's own list is current again.
        ('press', 'enter'), ('display', 'Slow'),
        ('cmd', 'rows 1=Alpha;2=Beta'), ('sleep', 12),
        ('press', 'next'), ('display', 'Medium'),
        ('press', 'enter'), ('display', 'Beta'),
        ('press', 'prev'), ('display', 'Alpha'),
        ('press', 'enter'), ('activated', 1),
    ]),
    # Row focus (Prompt::onFocus): reported with the row's id and index on moves, first-letter
    # navigation and a container becoming current. Rows inserted or removed around the cursor
    # leave it on its row; removing the focused row shows the one the cursor lands on.
    'focus': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('press', 'next'), ('display', 'Second action'), ('event', 'focused 0 2 1'),
        ('press', 'next'), ('event', 'focused 0 10 2'),
        ('press', 'prev'), ('event', 'focused 0 2 1'),
        ('type', 'f'), ('display', 'First action'), ('event', 'focused 0 1 0'),   # first letter
        ('cmd', 'container 5 0 Settings'), ('cmd', 'use 5'), ('cmd', 'rows 51=Alpha;52=Beta'),
        ('cmd', 'show 5'), ('display', 'Alpha'), ('event', 'focused 5 51 0'),
        ('press', 'exit'), ('display', 'First action'), ('event', 'focused 0 1 0'),
        ('cmd', 'use 0'), ('cmd', 'insert 1 3 Inserted'), ('stable', 'First action'),
        ('press', 'next'), ('display', 'Inserted'), ('event', 'focused 0 3 1'),
        ('press', 'next'), ('display', 'Second action'), ('event', 'focused 0 2 2'),
        ('cmd', 'remove 1'), ('stable', 'Second action'), ('noreport', 0),   # above: stays put
        ('press', 'next'), ('display', 'Test toggle: Off'), ('event', 'focused 0 10 2'),
        ('press', 'prev'), ('display', 'Second action'),
        ('cmd', 'remove 1'), ('display', 'First action'), ('event', 'focused 0 1 0'),  # the focused row
        ('press', 'next'), ('display', 'Test toggle: Off'),
        ('cmd', 'insert 0 4 Top'), ('stable', 'Test toggle: Off'),     # above the cursor: stays put
        ('press', 'prev'), ('display', 'First action'), ('event', 'focused 0 1 1'),
        ('reject', 'label 2 x'),                                       # the toggle: not an action row
        ('cmd', 'label 0 Top row'), ('press', 'prev'), ('display', 'Top row'),
        ('press', 'enter'), ('event', 'activated 0 4'),
    ]),
    # Status rows (a plain Prompt): shown and spoken, nothing on Enter; an announced update speaks
    # a focused row every time (the firmware's 5 s limit is reset), a quiet one redraws silently.
    'status': dict(toggle_only=False, speaks=True, steps=[
        ('display', 'First action'),
        ('cmd', 'status 40 0 Downloading 10%'),
        ('press', 'next'), ('display', 'Second action'), ('press', 'next'), ('display', 'Test toggle: Off'),
        ('press', 'next'), ('display', 'Downloading 10%'), ('said', 'Downloading 10%'),
        ('event', 'focused 0 40 3'),
        ('press', 'enter'), ('noreport', 1), ('stable', 'Downloading 10%'),      # not activated
        ('cmd', 'setstatus 40 1 Downloading 45%'), ('display', 'Downloading 45%'), ('said', 'Downloading 45%'),
        ('cmd', 'setstatus 40 1 Downloading 46%'), ('said', 'Downloading 46%'),   # within 5 s
        ('cmd', 'setstatus 40 0 Downloading 50%'), ('display', 'Downloading 50%'), ('silent', 2),
        ('press', 'prev'), ('display', 'Test toggle: Off'),
        ('cmd', 'setstatus 40 1 Done'), ('silent', 2),                           # not focused
        ('press', 'next'), ('display', 'Done'), ('said', 'Done'),
        ('reject', 'status 40 0 Again'), ('reject', 'setstatus 99 1 x'),
    ]),
    # DiffPrompt (3.1 only): once the row's speech has played after it was shown, updates speak
    # and show only the words from the first change on; focusing the row again speaks it whole.
    'status-diff': dict(toggle_only=False, speaks=True, firmwares={'3.1.0', '3.0.1'}, steps=[
        ('display', 'First action'),
        ('cmd', 'status 41 1 Copying 1 of 9'),
        ('press', 'next'), ('display', 'Second action'), ('press', 'next'), ('display', 'Test toggle: Off'),
        ('press', 'next'), ('display', 'Copying 1 of 9'), ('said', 'Copying 1 of 9'), ('sleep', 1),
        ('cmd', 'setstatus 41 1 Copying 2 of 9'), ('said_exactly', ['2 of 9']), ('display', '2 of 9'),
        ('cmd', 'setstatus 41 1 Copying 3 of 9'), ('said_exactly', ['3 of 9']), ('display', '3 of 9'),
        ('cmd', 'setstatus 41 1 Copying 3 of 10'), ('said_exactly', ['10']),
        ('press', 'prev'), ('display', 'Test toggle: Off'),
        ('press', 'next'), ('said', 'Copying 3 of 10'),
    ]),
    # The firmware's document reader: one paragraph (line) at a time, the paragraph keys and the
    # thumb keys moving between them, read-only; Exit closes it to its parent; text is set before
    # it shows. A leading cell with dots 7-8 is the cursor on the paragraph's first letter.
    'document': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'document 50 0 Help|First paragraph line one.\\nSecond paragraph here.\\n\\nThird paragraph at the end.'),
        ('cmd', 'show 50'), ('display', '⣋irst paragraph line'),
        ('press', 'next'), ('display', '⣎econd paragraph'),
        ('press', 'next'), ('display', '⣞hird paragraph at'),             # the blank line is skipped
        ('press', 'next'), ('display', 'at the end.⢀'),                   # the last: to its end
        ('press', 'next'), ('stable', 'at the end.⢀'),
        ('press', 'thumb-prev'), ('display', '⣎econd paragraph'),         # the firmware's editor
        ('press', 'thumb-next'), ('display', '⣞hird paragraph at'),
        ('press', 'prev'), ('press', 'prev'), ('display', '⣋irst paragraph line'),
        ('press', 'space+dots46'), ('display', 'at the end.⢀'),           # bottom of file
        ('press', 'space+dots13'), ('display', '⣋irst paragraph line'),   # top of file
        ('press', 'space+dots456'), ('display', 'at the end.⢀'),          # cursor to the bottom
        ('press', 'space+dots123'), ('display', '⣋irst paragraph line'),  # and the top
        ('reject', 'setdocument 50 Replaced'),                           # it is showing
        ('press', 'exit'), ('event', 'closed 50 0'), ('display', 'First action'),
        ('cmd', 'setdocument 50 New first.\\nNew second.'), ('cmd', 'show 50'), ('display', '⣝ew first.'),
        ('press', 'next'), ('display', '⣝ew second.'),
        ('press', 'exit'), ('event', 'closed 50 0'), ('cmd', 'destroy 50'),
        ('reject', 'document 51 - Orphan|text'),                         # needs a parent
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # Documents with speech, on the APH Chameleon 20 (whose editor speaks its own paragraph moves):
    # the paragraph at the cursor when shown and after each paragraph move, once; word moves
    # (bound on this keymap) say the word; the editor's end-of-text message is translated.
    'document-speech': dict(toggle_only=False, speaks=True, steps=[
        ('display', 'First action'),
        ('cmd', 'document 50 0 Help|First paragraph line one.\\nSecond paragraph here.'),
        ('cmd', 'show 50'), ('said_exactly', ['First paragraph line one.']),
        ('press', 'space+dots5'), ('said_exactly', ['paragraph']),
        ('press', 'next'), ('said_exactly', ['Second paragraph here.']),
        ('press', 'prev'), ('said_exactly', ['First paragraph line one.']),
        ('press', 'space+dots456'), ('display', 'paragraph here.⢀'),
        ('press', 'space+dots456'), ('said', 'bottom'),                  # Mess_EndOfFile
        ('press', 'exit'), ('event', 'closed 50 0'), ('said', 'First action'),
        ('cmd', 'show 50'), ('said_exactly', ['First paragraph line one.']),   # closing reset it
        ('display', '⣋irst paragraph line'),
        ('press', 'exit'), ('event', 'closed 50 0'), ('cmd', 'destroy 50'),
    ]),
    # The firmware's wait screen: its message with the waiting animation, spoken when shown, on
    # Enter and when replaced; closed by the app (nothing reported) or by Exit (CLOSED); the
    # percentage and current-step flags; toasts through the notification centre.
    'wait': dict(toggle_only=False, speaks=True, steps=[
        ('display', 'First action'),
        ('cmd', 'wait 60 0 0 Downloading book'), ('cmd', 'show 60'),
        ('display', animated('Downloading book')), ('said', 'Downloading book'),
        ('press', 'enter'), ('said', 'Downloading book'),
        ('cmd', 'setwait 60 Unpacking'), ('display', animated('Unpacking')), ('said', 'Unpacking'),
        ('cmd', 'close 60'), ('display', 'First action'), ('noevent', 2),
        ('cmd', 'show 60'), ('display', animated('Unpacking')),
        ('press', 'exit'), ('event', 'closed 60 0'), ('display', 'First action'), ('cmd', 'destroy 60'),
        ('cmd', 'wait 61 0 1 Copying'), ('cmd', 'show 61'), ('display', animated('1% Copying')),   # none done yet
        ('cmd', 'progress 61 3 10'), ('display', animated('30% Copying')), ('said', '30% Copying'),
        ('cmd', 'close 61'), ('cmd', 'destroy 61'),
        ('cmd', 'wait 62 0 3 Saving'), ('cmd', 'step 62 Disc 2'), ('cmd', 'progress 62 1 4'),
        ('cmd', 'show 62'), ('display', animated('Disc 2 25% Saving')),          # the step first
        ('reject', 'progress 62 5 4'), ('reject', 'progress 62 0 0'), ('reject', 'setwait 0 x'),
        ('reject', 'wait 63 0 4 Unknown flag'), ('reject', 'wait 63 - 0 No parent'),
        ('reject', 'close 0'),                                                  # nothing to return to
        ('press', 'exit'), ('event', 'closed 62 0'), ('cmd', 'destroy 62'),
        ('cmd', 'toast 19 0 Download complete'), ('notified', 'Download complete'),
        ('reject', 'toast 19 4 Unknown flag'),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # Firmware message ids looked up as the firmware resolves labels: braille from "br", speech
    # preferring "br_tts" (spoken wording); other text and unknown ids come back unchanged.
    'translate': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('translated', (0, 'Mess_Confirm', 'ok')), ('translated', (1, 'Mess_Confirm', 'ok')),
        ('translated', (0, 'Mess_USBInsertionFailed', 'usb insertion failed')),
        ('translated', (1, 'Mess_USBInsertionFailed', 'U S B insertion failed')),
        ('translated', (0, 'Plain words', 'Plain words')),
        ('translated', (0, 'Mess_NoSuchMessage', 'Mess_NoSuchMessage')),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # Every BREAD_TEXT_* id in the Bread SDK translates on both firmwares.
    'sdk-text': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'), ('translates', sdk_text_ids()),
    ]),
    # The context-menu key ('menu-key': Space+M, or Space+H on the NLS eReader) on a list: MENU with the focused row, for the app to answer
    # with a menu of its own (here an askChoice dialog); not on dialogs, nor while editing.
    'menu': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('press', 'next'), ('display', 'Second action'),
        ('press', 'menu-key'), ('event', 'menu 0 2 1'), ('stable', 'Second action'),
        ('cmd', 'askchoice 9 0 0 Menu|11=Copy;12=Rename;13=Delete'), ('cmd', 'show 9'), ('display', 'Copy'),
        ('press', 'menu-key'), ('noevent', 1.5),                         # a dialog: not reported
        ('press', 'next'), ('display', 'Rename'), ('press', 'enter'),
        ('event', 'answered 9 12 1'), ('display', 'Second action'), ('cmd', 'destroy 9'),
        ('cmd', 'text 20 0 Name|Bob'), ('press', 'next'), ('press', 'next'), ('display', 'Name ⣏Bob ⣹'),
        ('press', 'menu-key'), ('event', 'menu 0 20 3'),                # a widget row
        ('cmd', 'container 5 0 Empty'), ('cmd', 'show 5'), ('sleep', 1),
        ('press', 'menu-key'), ('event', 'menu 5 0 -1'),                # no rows
        ('press', 'exit'), ('event', 'closed 5 0'), ('display', 'Name ⣏Bob ⣹'),
        ('press', 'enter'), ('press', 'menu-key'), ('noevent', 1.5),      # editing the field
    ]),
    # Keys an app takes (brt_set_keys): codes as the firmware gives them (Space+R 0xf817, Space+Enter+T
    # 0xf89e, Space with Backspace and Enter 0xf8c0, Next thumb key 0x800000), before the firmware,
    # even one it binds (Enter+T shows the time); keys left out keep the firmware's meaning. With
    # BRT_KEYS_UNHANDLED, also what nothing in the firmware handles (a typed r, Enter+R), but not its
    # own commands (Enter+T) or Exit. Not while a text field is being edited.
    'keys': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('press', 'space+dots1235'), ('feedback', 'BeepInvalidKey.wav'), ('nokey', 1),   # unbound
        ('cmd', 'keys 0 0 0xf817 0xf89e 0xf8c0 0x800000'),
        ('press', 'next'), ('display', 'Second action'),
        ('press', 'space+dots1235'), ('event', 'key 0 2 63511'), ('nosound', 1),
        ('press', 'space+dots23458'), ('event', 'key 0 2 63646'), ('stable', 'Second action'),
        ('press', 'space+dots78'), ('event', 'key 0 2 63680'),
        ('press', 'thumb-next'), ('event', 'key 0 2 8388608'), ('stable', 'Second action'),
        ('press', 'enter'), ('event', 'activated 0 2'),                  # not taken: the firmware's
        ('cmd', 'keycommand 0xf89e PlatformBaseApp'), ('logged', 'keycommand 0xf89e PlatformBaseApp = 1 ShowTime'),
        ('cmd', 'keycommand 0xf817 Container'), ('logged', 'keycommand 0xf817 Container = 0'),
        ('cmd', 'keys 0 1'),                                             # unhandled keys only
        ('press', 'space+dots1235'), ('event', 'key 0 2 63511'),
        ('press', 'space+dots12358'), ('event', 'key 0 2 63639'),
        ('type', 'r'), ('event', 'key 0 2 10263'),                       # a typed r
        ('press', 'prev'), ('display', 'First action'), ('nokey', 1),     # the list's own key
        ('cmd', 'text 20 0 Name|Bob'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('display', 'Name ⣏Bob ⣹'),
        ('press', 'enter'), ('type', 'r'), ('nokey', 1.5),                # typing into the field
        ('press', 'enter'),
        ('cmd', 'container 5 0 Sub'), ('cmd', 'use 5'), ('cmd', 'rows 51=Alpha'), ('cmd', 'keys 5 1'),
        ('cmd', 'show 5'),
        ('display', 'Alpha'), ('press', 'space+dots1235'), ('event', 'key 5 51 63511'),
        ('press', 'exit'), ('event', 'closed 5 0'),                       # Exit stays the firmware's
    ]),
    # The firmware's value dialog: it opens editing its field (typing replaces the value); Enter
    # or the confirm row answers 1, Exit or the cancel row 0 and puts the confirmed value back;
    # numbers-only refuses letters.
    'value': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'value 9 0 0 Name|Bob|OK|Cancel'), ('cmd', 'show 9'), ('display', 'Name ⣏⣃⢕⢃ ⣹'),
        ('type', 'al'), ('display', 'Name ⣏al⢀⣹'), ('press', 'enter'),
        ('event', 'answered 9 0 1'), ('display', 'First action'),
        ('cmd', 'valuetext 9'), ('logged', "value 9: 'al'"),
        ('cmd', 'show 9'), ('display', 'Name ⣏al⢀⣹'), ('type', 'x'), ('press', 'exit'),
        ('event', 'answered 9 0 0'), ('display', 'First action'),
        ('cmd', 'valuetext 9'), ('logged', "value 9: 'al'"),
        ('cmd', 'show 9'), ('display', 'Name ⣏⢁l ⣹'),                  # put back
        ('press', 'next'), ('display', 'OK'), ('press', 'next'), ('display', 'Cancel'),
        ('press', 'enter'), ('event', 'answered 9 0 0'), ('display', 'First action'),
        ('cmd', 'show 9'), ('press', 'next'), ('display', 'OK'), ('press', 'enter'), ('event', 'answered 9 0 1'),
        ('cmd', 'destroy 9'),
        ('cmd', 'value 10 0 2 PIN||OK|Cancel'), ('cmd', 'show 10'),
        ('type', 'ab'), ('press', 'enter'), ('display', 'digits only'),      # numbers only
        ('press', 'exit'), ('press', 'exit'), ('event', 'answered 10 0 0'), ('cmd', 'destroy 10'),
        ('reject', 'value 11 - 0 X|y|OK|Cancel'), ('reject', 'value 11 0 12 X|y|OK|Cancel'),
        ('reject', 'value 11 0 0 X|y|OK|'), ('reject', 'valuetext 0'),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # The firmware's form: the app's widgets, then its confirm and cancel rows; it opens editing
    # its first field, commits move on; confirm answers 1, cancel or Exit 0 (without undoing what
    # was committed); widgets only (which, from runtime 0.3-7, can be removed: form-reshape).
    'form': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'form 8 0 Settings|Save|Cancel'), ('cmd', 'use 8'),
        ('cmd', 'text 60 0 Name|Bob'), ('cmd', 'toggle 61 0 Wifi|On|Off'), ('cmd', 'show 8'),
        ('display', 'Name ⣏⣃⢕⢃ ⣹'), ('type', 'al'), ('press', 'enter'),
        ('text', (60, 'al')), ('display', 'Wifi: Off'),
        ('press', 'enter'), ('state', (61, 1)), ('display', 'Wifi: On'),
        ('press', 'next'), ('display', 'Save'), ('press', 'next'), ('display', 'Cancel'),
        ('press', 'enter'), ('event', 'answered 8 0 0'), ('display', 'First action'),
        ('cmd', 'show 8'), ('press', 'next'), ('display', 'Wifi: On'),     # kept
        ('press', 'next'), ('display', 'Save'), ('press', 'enter'),
        ('event', 'answered 8 0 1'), ('cmd', 'use 8'), ('noevent', 1.5),  # once
        ('cmd', 'show 8'), ('press', 'exit'), ('event', 'answered 8 0 0'),
        ('reject', 'rows 1=Row'), ('reject', 'insert 99 5 Row'),
        ('cmd', 'use 0'), ('cmd', 'destroy 8'),
        ('reject', 'form 9 - Orphan|Save|Cancel'),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # A form worked live: each commit, flip and choice reported as it happens, focus reported,
    # values and status rows changed from the app while it shows, and a widget added while it
    # shows. The menu key is reported on a form (runtime 0.3-7), with no row on its confirm and
    # cancel rows; keys it takes (brt_set_keys) are too.
    'form-live': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'form 8 0 Settings|Save|Cancel'), ('cmd', 'use 8'),
        ('cmd', 'text 60 0 Name|bob'), ('cmd', 'toggle 61 0 Wifi|On|Off'),
        ('cmd', 'choice 62 0 Mode|Fast|Slow'), ('cmd', 'status 63 0 Ready'), ('cmd', 'show 8'),
        ('display', 'Name ⣏⢃⢕⢃ ⣹'), ('type', 'al'), ('press', 'enter'),
        ('activated', 60), ('text', (60, 'al')), ('display', 'Wifi: Off'), ('event', 'focused 8 61 1'),
        ('press', 'enter'), ('activated', 61), ('state', (61, 1)), ('display', 'Wifi: On'),
        ('press', 'next'), ('display', 'Mode: Fast'), ('event', 'focused 8 62 2'),
        ('press', 'enter'), ('display', 'Fast'), ('press', 'next'), ('press', 'enter'),
        ('activated', 62), ('choice', (62, 1)), ('display', 'Mode: Slow'),
        ('press', 'menu-key'), ('event', 'menu 8 62 2'),                   # runtime 0.3-7
        ('press', 'next'), ('display', 'Ready'), ('press', 'next'), ('display', 'Save'),
        ('press', 'menu-key'), ('event', 'menu 8 0 -1'),                   # its own rows: none
        ('press', 'prev'), ('display', 'Ready'), ('press', 'prev'), ('display', 'Mode: Slow'),
        ('cmd', 'keys 8 0 0xf817'), ('press', 'space+dots1235'), ('event', 'key 8 62 63511'),
        ('cmd', 'setchoice 62 0'), ('display', 'Mode: Fast'),
        ('press', 'next'), ('display', 'Ready'), ('event', 'focused 8 63 3'),
        ('cmd', 'setstatus 63 0 Name taken'), ('display', 'Name taken'),
        ('cmd', 'settext 60 carol'), ('cmd', 'set 61 0'),
        ('cmd', 'text 64 0 Extra|x'),
        ('press', 'next'), ('display', 'Extra ⣏x ⣹'),
        ('press', 'next'), ('display', 'Save'),
        ('press', 'prev'), ('press', 'prev'), ('press', 'prev'), ('press', 'prev'), ('display', 'Wifi: Off'),
        ('press', 'prev'), ('display', 'Name ⣏carol ⣹'),
        ('reject', 'label 1 Other'), ('reject', 'insert 99 5 Row'),   # widgets and action rows (0.4-5), within it
        ('cmd', 'cursor 2'), ('display', 'Mode: Fast'),
        # Controls that change shape: a fresh form takes the old one's place, shown before its
        # widgets are added (so it does not open editing), with the cursor where it was.
        ('cmd', 'form 9 0 Settings|Save|Cancel'), ('cmd', 'show 9'), ('cmd', 'use 9'),
        ('cmd', 'text 70 0 Name|carol'), ('cmd', 'status 73 0 Name taken'),
        ('cmd', 'choice 72 0 Mode|Fast|Slow'), ('cmd', 'cursor 1'),
        ('display', 'Name taken'), ('cmd', 'destroy 8'),
        ('press', 'next'), ('display', 'Mode: Fast'), ('event', 'focused 9 72 2'),
        ('press', 'prev'), ('press', 'prev'), ('display', 'Name ⣏carol ⣹'),
        ('press', 'exit'), ('event', 'answered 9 0 0'), ('display', 'First action'),
        ('cmd', 'use 0'), ('cmd', 'destroy 9'),
    ]),
    # A form changed in place while it shows (runtime 0.3-7): a line set while it is edited, widgets
    # removed and moved with the cursor kept on its field, the cursor put on the confirm and cancel
    # rows and kept there as widgets come and go, and the field being edited removed.
    'form-reshape': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'form 8 0 Settings|Save|Cancel'), ('cmd', 'use 8'),
        ('cmd', 'text 60 0 Name|bob'), ('cmd', 'toggle 61 0 Wifi|On|Off'),
        ('cmd', 'choice 62 0 Mode|Fast|Slow'), ('cmd', 'status 63 0 Ready'), ('cmd', 'show 8'),
        ('display', 'Name ⣏⢃⢕⢃ ⣹'),
        ('cmd', 'settext 60 carol'), ('display', 'Name ⣏⢉⢁⢗⢕⢇ ⣹'),        # selected whole
        ('press', 'enter'), ('activated', 60), ('text', (60, 'carol')), ('display', 'Wifi: Off'),
        ('press', 'next'), ('display', 'Mode: Fast'),
        ('cmd', 'remove 1'), ('stable', 'Mode: Fast'),        # Name, Mode, Ready
        ('press', 'prev'), ('display', 'Name ⣏carol ⣹'),
        ('cmd', 'move 0 2'), ('stable', 'Name ⣏carol ⣹'),                                   # Mode, Ready, Name
        ('press', 'prev'), ('display', 'Ready'), ('press', 'prev'), ('display', 'Mode: Fast'),
        ('cmd', 'cursor 3'), ('display', 'Save'), ('cmd', 'cursor 4'), ('display', 'Cancel'),
        ('reject', 'cursor 5'), ('reject', 'move 0 3'),
        ('cmd', 'text 64 0 Extra|x'), ('cmd', 'move 3 0'),                  # Extra, Mode, Ready, Name
        ('cmd', 'cursor 0'), ('display', 'Extra ⣏x ⣹'), ('press', 'next'), ('display', 'Mode: Fast'),
        ('press', 'next'), ('press', 'next'), ('display', 'Name ⣏carol ⣹'),
        ('press', 'enter'), ('type', 'zz'), ('display', 'Name ⣏zz⢀⣹'),
        ('cmd', 'remove 3'), ('display', 'Ready'),
        ('press', 'next'), ('display', 'Save'),
        # On the confirm and cancel rows, the cursor stays there as widgets are removed and added.
        ('cmd', 'remove 0'), ('stable', 'Save'), ('press', 'prev'), ('display', 'Ready'),   # Mode, Ready
        ('press', 'next'), ('display', 'Save'),
        ('cmd', 'toggle 65 0 Sound|On|Off'), ('stable', 'Save'), ('press', 'prev'), ('display', 'Sound: Off'),
        ('press', 'next'), ('press', 'next'), ('display', 'Cancel'),
        ('cmd', 'remove 0'), ('stable', 'Cancel'), ('press', 'prev'), ('display', 'Save'),  # Ready, Sound
        ('press', 'prev'), ('display', 'Sound: Off'), ('press', 'next'),
        ('press', 'exit'), ('event', 'answered 8 0 0'), ('display', 'First action'),
        ('cmd', 'use 0'), ('cmd', 'destroy 8'),
    ]),
    # Action rows in a form (runtime 0.4-5): Enter reports the row and the form stays open, its
    # fields as the user left them, so an app can open something over it (an editor for notes) and
    # come back. The row is relabelled in place, and the form answers with the values kept.
    'form-action': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'form 9 0 Task|Save|Cancel'), ('cmd', 'use 9'),
        ('cmd', 'text 70 0 Name|bob'), ('cmd', 'toggle 71 0 Done|On|Off'),
        ('reject', 'insert 3 72 Notes'), ('cmd', 'insert 2 72 Notes'), ('cmd', 'show 9'),
        ('display', 'Name ⣏⢃⢕⢃ ⣹'), ('type', 'ann'), ('press', 'enter'), ('activated', 70),
        ('text', (70, 'ann')), ('display', 'Done: Off'),
        ('press', 'enter'), ('state', (71, 1)), ('display', 'Done: On'),
        ('press', 'next'), ('display', 'Notes'), ('press', 'enter'), ('activated', 72),
        ('stable', 'Notes'), ('noevent', 1),
        ('cmd', 'label 2 Notes: 2 lines'), ('display', 'Notes: 2 lines'),
        ('press', 'prev'), ('display', 'Done: On'), ('press', 'prev'), ('display', 'Name ⣏ann ⣹'),
        ('cmd', 'insert 0 73 Due'), ('stable', 'Name ⣏ann ⣹'), ('press', 'prev'), ('display', 'Due'),
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'Save'),
        ('press', 'enter'), ('event', 'answered 9 0 1'), ('display', 'First action'),
        ('cmd', 'use 0'), ('cmd', 'destroy 9'),
    ]),
    # A device without a braille keyboard (EEPROM keyboard type 3, arrow keys): text fields are the
    # firmware's ArrowInputEditPrompt, so braille typing does not change them.
    'text-arrows': dict(toggle_only=False, speaks=True, keyboard=3, steps=[
        ('display', 'First action'),
        ('cmd', 'text 60 0 URL|abc'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('display', 'URL ⣏abc ⣹'), ('press', 'enter'), ('type', 'x'), ('stable', 'URL ⣏⢁⢃⢉ ⣹'),
        ('press', 'enter'), ('text', (60, 'abc')),
    ]),
    # The firmware's full-screen multi-line editor: it opens editing (typing goes straight in,
    # Enter inserts a line break); Exit reads the text and closes to the parent (CLOSED). The text
    # survives hide/show, and editing resumes on return.
    'editor': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'editor 5 0 Notes|hi'), ('cmd', 'show 5'), ('display', 'Notes ⣏⢓i ⣹'),
        ('type', 'ab'), ('display', 'Notes ⣏ab⢓i ⣹'),
        ('press', 'enter'), ('type', 'cd'),                             # a line break, then cd
        ('press', 'exit'), ('event', 'closed 5 0'), ('display', 'First action'),
        ('cmd', 'editortext 5'), ('logged', "editor 5: 'ab\\ncdhi'"),
        ('cmd', 'show 5'), ('display', 'cd⢓i ⣹'),                       # kept, still editing
        ('type', 'x'), ('display', 'cdx⢓i ⣹'),
        ('press', 'exit'), ('event', 'closed 5 0'), ('cmd', 'editortext 5'), ('logged', "editor 5: 'ab\\ncdxhi'"),
        ('cmd', 'destroy 5'), ('reject', 'editortext 5'),
        ('reject', 'editor 6 - Orphan|x'),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # A progress row (the firmware's LoadingPrompt) in a list: its percentage and step update, it
    # does not take Enter.
    'progress': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'progressrow 40 3 Copying'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('display', animated('1% Copying')),
        ('cmd', 'updateprogress 40 3 10'), ('display', animated('30% Copying')),
        ('cmd', 'updateprogress 40 1 4 Disc 2'), ('display', animated('Disc 2 25% Copying')),   # step + percentage
        ('press', 'enter'), ('noreport', 1), ('display', animated('Disc 2 25% Copying')),        # not activated
        ('reject', 'updateprogress 99 1 2'), ('reject', 'updateprogress 40 5 4'),
        ('reject', 'progressrow 40 0 Dup'),
        ('press', 'prev'), ('press', 'prev'), ('press', 'prev'), ('display', 'First action'),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # The install/log pattern the package-manager port is built on: a progress row pinned at the top
    # of a list, with log lines appended below as a long task runs. The user reads the log at their
    # own pace, so a live update must never move their cursor or interrupt them. Proves that, while
    # the cursor sits on a middle log line, advancing the progress row, appending a new line, and
    # dropping the oldest line (to bound the log) each leave the cursor put and stay silent -- and
    # that the progress is still readable on demand by moving up to it.
    'sdk-installlog': dict(toggle_only=False, app='sdk', speaks=True, steps=[
        ('display', 'First action'),
        ('cmd', 'push 50 0'),                                   # the install screen
        ('cmd', 'progressrow 50 1 1 installing'),               # progress row on top (id 1, flags 1: percent)
        ('cmd', 'insert 50 1 10 fetching'),                     # log lines below it
        ('cmd', 'insert 50 2 11 unpacking'),
        ('cmd', 'insert 50 3 12 configuring'),
        ('press', 'next'), ('press', 'next'), ('display', 'unpacking'),     # down to a middle log line
        # --- live updates while the user sits on 'unpacking' ---
        ('cmd', 'updateprogress 50 1 30 100'),                  # progress advances (row not focused)
        ('display', 'unpacking'), ('silent', 0.6),              # cursor held, nothing spoken
        ('cmd', 'insert 50 4 13 running triggers'),             # a new log line appended below
        ('display', 'unpacking'), ('silent', 0.6),
        ('cmd', 'updateprogress 50 1 70 100'), ('cmd', 'insert 50 5 14 updating index'),
        ('display', 'unpacking'), ('silent', 0.6),
        ('cmd', 'remove 50 1'),                                 # drop the oldest log line (bounding)
        ('display', 'unpacking'), ('silent', 0.6),              # focus kept on the same item, silent
        # --- progress readable on demand: move up to the top row ---
        ('press', 'prev'), ('display', animated('70% installing')), ('said', '70%'),
        ('cmd', 'pop 50'), ('display', 'First action'), ('top', 0),         # done: close the install screen
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),   # it went Home first
    ]),
    # Containers as the firmware has them: a container with a parent is closed to it by the
    # firmware on Exit (but Exit cancels an edit first) and can be shown again; one without a
    # parent (the root too) leaves Exit to the app; destroy rules; events carry the container.
    'containers': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'container 5 0 Settings'), ('cmd', 'use 5'),
        ('cmd', 'rows 51=Alpha;52=Beta'), ('cmd', 'text 60 0 Name|Bob'), ('cmd', 'show 5'),
        ('display', 'Alpha'),
        ('press', 'next'), ('display', 'Beta'), ('press', 'enter'), ('event', 'activated 5 52'),
        ('press', 'next'), ('display', 'Name ⣏Bob ⣹'),
        ('press', 'enter'), ('type', 'al'), ('press', 'exit'),          # cancels the edit only
        ('display', 'Name ⣏Bob ⣹'), ('noreport', 1),
        ('press', 'enter'), ('type', 'al'), ('press', 'enter'),
        ('event', 'activated 5 60'), ('text', (60, 'al')),
        ('cmd', 'askchoice 9 5 0 Sort by|1=Name;2=Date'), ('cmd', 'show 9'),
        ('display', 'Name'), ('press', 'next'), ('press', 'enter'),
        ('event', 'answered 9 2 1'), ('display', ['Alpha', 'Beta', 'Name ⣏al ⣹']),   # back in 5
        ('press', 'exit'), ('event', 'closed 5 0'), ('display', 'First action'),   # to its parent
        ('cmd', 'show 5'), ('display', ['Alpha', 'Beta', 'Name ⣏al ⣹']),            # not destroyed
        ('reject', 'destroy 5'),                                        # it has a child (9)
        ('cmd', 'destroy 9'), ('cmd', 'show 0'), ('display', 'First action'),
        ('cmd', 'destroy 5'), ('reject', 'rows 1=Gone'),                # 5 is gone
        ('cmd', 'use 0'), ('cmd', 'label 0 Root again'), ('display', 'Root again'),
        ('cmd', 'container 6 - Manual'), ('cmd', 'use 6'), ('cmd', 'rows 1=Stay'), ('cmd', 'show 6'),
        ('display', 'Stay'),
        ('press', 'exit'), ('event', 'exit 6'), ('stable', 'Stay'),    # no parent: the app decides
        ('cmd', 'show 0'), ('display', 'Root again'), ('cmd', 'destroy 6'),
        ('press', 'exit'), ('event', 'exit 0'),                        # nor has the root
        ('reject', 'destroy 0'),
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # The firmware's dialogs without blocking: shown over a parent, answered or dismissed back to
    # it, then destroyed by the app.
    'dialogs': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'message 7 0 0 0 Saved settings'), ('cmd', 'show 7'), ('display', 'Saved settings'),
        ('press', 'enter'), ('event', 'closed 7 0'), ('display', 'First action'), ('cmd', 'destroy 7'),
        ('cmd', 'message 8 0 2000 6 Download failed'), ('cmd', 'show 8'),    # error beep
        ('display', 'Download failed'), ('event', 'closed 8 1'), ('display', 'First action'),
        ('cmd', 'show 8'), ('display', 'Download failed'),             # again: its timeout restarts
        ('event', 'closed 8 1'), ('display', 'First action'), ('cmd', 'destroy 8'),
        ('cmd', 'askchoice 9 0 1 Sort by|1=Name;2=Date;3=Size'), ('cmd', 'show 9'), ('display', 'Date'),
        ('press', 'next'), ('display', 'Size'), ('press', 'enter'),
        ('event', 'answered 9 3 2'), ('display', 'First action'), ('cmd', 'destroy 9'),
        ('cmd', 'askchoice 10 0 0 Again|1=One;2=Two'), ('cmd', 'show 10'), ('display', 'One'),
        ('press', 'exit'), ('event', 'closed 10 0'), ('display', 'First action'), ('cmd', 'destroy 10'),
        ('cmd', 'question 20 0 0 Delete this book?|Delete|Keep'), ('cmd', 'show 20'),
        ('display', 'Delete this book?'),
        ('press', 'next'), ('display', 'Delete'), ('press', 'enter'),
        ('event', 'answered 20 0 1'), ('display', 'First action'), ('cmd', 'destroy 20'),
        ('cmd', 'question 21 0 0 Overwrite?|Yes|No'), ('cmd', 'show 21'), ('display', 'Overwrite?'),
        ('press', 'exit'), ('event', 'answered 21 0 0'), ('display', 'First action'), ('cmd', 'destroy 21'),
        ('cmd', 'question 22 0 0 Leave?|Yes|No'), ('cmd', 'show 22'),
        ('press', 'next'), ('press', 'next'), ('display', 'No'), ('press', 'enter'),
        ('event', 'answered 22 0 0'), ('display', 'First action'),
        ('cmd', 'question 24 0 0 Mess_ConfirmDeletionQuestion|Mess_Confirm|Mess_Cancel'),
        ('cmd', 'show 24'), ('display', 'confirm deletion?'),           # the firmware's message ids,
        ('press', 'next'), ('display', 'ok'), ('press', 'next'), ('display', 'cancel'),   # translated
        ('press', 'exit'), ('event', 'answered 24 0 0'), ('cmd', 'destroy 24'),
        ('reject', 'message 23 - 0 0 Orphan'),                         # a dialog needs a parent
        ('press', 'enter'), ('event', 'activated 0 1'),
    ]),
    # Leaving with dialogs open: Home with a question showing over a message over a list whose
    # choice row's firmware list is open, then closing the app.
    'lifecycle': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('cmd', 'container 5 0 Settings'), ('cmd', 'use 5'), ('cmd', 'choice 30 0 Speed|Slow|Fast'),
        ('cmd', 'show 5'), ('display', 'Speed: Slow'),
        ('press', 'enter'), ('display', 'Slow'),                       # its firmware list is open
        ('cmd', 'message 7 5 0 0 Busy'), ('cmd', 'show 7'), ('display', 'Busy'),
        ('cmd', 'question 20 7 0 Quit?|Yes|No'), ('cmd', 'show 20'), ('display', 'Quit?'),
        ('cmd', 'home'), ('sleep', 2),
        ('cmd', 'quit'), ('exited', None),
    ]),
    # What the widgets say, as a braille model with text-to-speech (APH Chameleon 20).
    'speech': dict(toggle_only=False, speaks=True, steps=[
        ('display', 'First action'),
        ('press', 'next'), ('said', 'Second action'),
        ('press', 'next'), ('said', 'Test toggle: Off'),
        ('press', 'enter'), ('said', 'Test toggle: On'),
        ('cmd', 'text 20 0 Name|Bob'),
        ('press', 'next'), ('said', ['Name', 'Bob']),
        ('press', 'enter'), ('type', 'al'), ('said', 'Bob'),      # typing over the selection says it
        ('press', 'enter'), ('event', 'activated 0 20'), ('said', 'First action'),   # commit moves on
        ('cmd', 'choice 30 1 Speed|Slow|Medium|Fast'),
        ('press', 'prev'), ('said', 'Speed: Medium'),
        ('press', 'enter'), ('said', 'Medium'),                    # the firmware's list
        ('press', 'next'), ('said', 'Fast'),
        ('press', 'enter'), ('event', 'activated 0 30'), ('said', 'Speed: Fast'),
        ('cmd', 'label 0 Renamed'), ('silent', 2),                 # an unfocused row: nothing
        ('cmd', 'message 7 0 0 0 Saved settings'), ('cmd', 'show 7'), ('said', 'Saved settings'),
        ('press', 'enter'), ('said', 'Speed: Fast'),
        ('cmd', 'question 21 0 0 Delete this book?|Delete|Keep'), ('cmd', 'show 21'),
        ('said', 'Delete this book?'),
        ('press', 'next'), ('said', 'Delete'),
        ('press', 'exit'), ('said', 'Speed: Fast'),
        ('cmd', 'askchoice 9 0 1 Sort by|1=Name;2=Date'), ('cmd', 'show 9'), ('said', 'Date'),
        ('press', 'enter'), ('event', 'answered 9 2 1'), ('said', 'Speed: Fast'),
        ('cmd', 'container 5 0 Settings'), ('cmd', 'use 5'), ('cmd', 'rows 51=Alpha;52=Beta'),
        ('cmd', 'show 5'), ('said_exactly', ['Alpha']),           # once, not twice
        ('press', 'exit'), ('said', 'Speed: Fast'),
        ('cmd', 'speak Hello from the app'), ('said', 'Hello from the app'),   # brt_speak
        ('cmd', 'say First phrase'), ('said', 'First phrase'),           # brt_say interrupts
        ('cmd', 'sayafter Second phrase'), ('queued', 'Second phrase'),    # brt_say_after does not
        ('cmd', 'feedback 6'), ('beeped', 'BeepError.wav'),             # brt_feedback: the error tone
    ]),
    # The NLS eReader with Cellshock's nls-speech: the real adapter preloaded into the test app,
    # as bread-app-run does. Same wording as the firmware path except gaps in the adapter (to be
    # fixed in nls-speech): toggles and text fields say only their label.
    # The firmware's own Settings app (firmware_app: started instead of a test app, keys go to
    # it), as a model with text-to-speech: each row is said as it is reached.
    'firmware-settings': dict(toggle_only=False, speaks=True, firmware_app='SystemSettings',
                              firmwares={'3.1.0'}, steps=[
        ('display', 'user settings'), ('said_exactly', ['user settings']),
        ('press', 'next'), ('display', 'language profile'), ('said_exactly', ['language profile']),
        ('press', 'next'), ('press', 'enter'), ('display', 'speech: on'), ('said', 'speech: on'),
        ('press', 'exit'), ('display', 'speech settings'), ('said', 'speech settings'),
    ]),
    # The same app on the NLS eReader with nls-speech's adapter: the eReader's own menu, said.
    'firmware-nls-speech': dict(toggle_only=False, nls_speech=True, firmware_app='SystemSettings', steps=[
        ('display', 'user settings'), ('said_exactly', ['user settings']),
        ('press', 'next'), ('display', 'braille profile'), ('said_exactly', ['braille profile']),
        ('press', 'prev'), ('press', 'enter'), ('display', 'airplane mode: off'), ('said', 'airplane mode'),
    ]),
    'nls-speech': dict(toggle_only=False, nls_speech=True, steps=[
        ('display', 'First action'),
        ('press', 'next'), ('said', 'Second action'),
        ('press', 'next'), ('said', 'Test toggle'),
        ('gap', ('Test toggle: Off', 'a toggle does not say its state')),
        ('press', 'enter'), ('display', 'Test toggle: On'),
        ('gap', ('Test toggle: On', 'flipping a toggle is silent')),
        ('cmd', 'text 20 0 Name|Bob'),
        ('press', 'next'), ('said', 'Name'),
        ('gap', ('Bob', 'a text field does not say its value')),
        ('press', 'enter'), ('type', 'al'), ('said', 'Bob'),      # typing over the selection says it
        ('press', 'enter'), ('event', 'activated 0 20'), ('said', 'First action'),   # commit moves on
        ('cmd', 'choice 30 1 Speed|Slow|Medium|Fast'),
        ('press', 'prev'), ('said', 'Speed: Medium'),
        ('press', 'enter'), ('said', 'Medium'),                    # the firmware's list
        ('press', 'next'), ('said', 'Fast'),
        ('press', 'enter'), ('event', 'activated 0 30'), ('said', 'Speed: Fast'),
        ('cmd', 'label 0 Renamed'), ('silent', 2),                 # an unfocused row: nothing
        ('cmd', 'message 7 0 0 0 Saved settings'), ('cmd', 'show 7'), ('said', 'Saved settings'),
        ('press', 'enter'), ('said', 'Speed: Fast'),
        ('cmd', 'question 21 0 0 Delete this book?|Delete|Keep'), ('cmd', 'show 21'),
        ('said', 'Delete this book?'),
        ('press', 'next'), ('said', 'Delete'),
        ('press', 'exit'), ('said', 'Speed: Fast'),
        ('cmd', 'askchoice 9 0 1 Sort by|1=Name;2=Date'), ('cmd', 'show 9'), ('said', 'Date'),
        ('press', 'enter'), ('event', 'answered 9 2 1'), ('said', 'Speed: Fast'),
        ('cmd', 'container 5 0 Settings'), ('cmd', 'use 5'), ('cmd', 'rows 51=Alpha;52=Beta'),
        ('cmd', 'show 5'), ('said_exactly', ['Alpha']),           # once, not twice
        ('press', 'exit'), ('said', 'Speed: Fast'),
        ('cmd', 'speak Hello from the app'), ('said', 'Hello from the app'),   # brt_speak
        ('cmd', 'sayafter Second phrase'), ('said', 'Second phrase'),     # brt_say_after
        ('cmd', 'feedback 6'), ('nosound', 2),         # the eReader's firmware plays no feedback sounds
        ('cmd', 'document 50 0 Help|First paragraph line one.\\nSecond paragraph here.'),
        ('cmd', 'show 50'), ('said', 'First paragraph line one.'),      # nls-speech adds its name
        ('press', 'next'), ('said_exactly', ['Second paragraph here.']),   # the runtime speaks it
        ('press', 'exit'), ('event', 'closed 50 0'), ('said', 'Speed: Fast'),
    ]),
    # A stock NLS eReader (model 5) has no text-to-speech: the firmware keeps the UI silent, and
    # so does brt_speak. Cellshock's nls-speech package adds speech (the nls-speech scenario).
    'silence': dict(toggle_only=False, firmwares={'3.1.0', '3.0.1'}, steps=[
        ('display', 'First action'),
        ('press', 'next'), ('display', 'Second action'), ('silent', 2),
        ('cmd', 'message 7 0 0 0 Saved settings'), ('cmd', 'show 7'), ('display', 'Saved settings'),
        ('silent', 2), ('press', 'enter'),
        ('cmd', 'question 21 0 0 Delete?|Delete|Keep'), ('cmd', 'show 21'), ('display', 'Delete?'),
        ('silent', 2), ('press', 'exit'),
        ('cmd', 'speak Hello from the app'), ('silent', 2),
    ]),
    # The Bread SDK's screen stack (app.h) over a widget root: pushed screens and dialogs are
    # closed by the firmware or answered, and the SDK pops and destroys them; manual back; pop.
    # bread_app_can_back: a root list that handles Exit itself (reports BACK, stays open) instead of
    # letting the app close -- so an app that renders its own pages on the root can go up a level.
    # bread_app_keys: a key the root list takes arrives as BREAD_EVENT_KEY with the focused row.
    'sdk-keys': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'), ('cmd', 'keys 0 0 0xf817 0xf89e'),
        ('press', 'space+dots1235'), ('event', 'key 0 1 63511'),
        ('press', 'space+dots23458'), ('event', 'key 0 1 63646'), ('stable', 'First action'),
        ('cmd', 'keys 0 0'), ('press', 'space+dots1235'), ('nokey', 1.5),
    ]),
    # The notification centre's system dialogs (brt_system_dialog): each is shown (its log; the sim's
    # centre gets no focus from baker, so it is not drawn or answered here) and closed by the app.
    # 3.1 sends labels, 2.6 plain text. A question takes two answers or none, a title with its text.
    'system': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        # FLUSH (1) first: earlier scenarios' toasts never go away in the sim (no focus), and the
        # dialogs here would wait behind them, with the 2.6 centre answering no one meanwhile.
        ('cmd', 'system 1 0 1 1 Settings saved'), ('notified', 'Settings saved'), ('cmd', 'systemclose'),
        ('cmd', 'system 2 0 1 0 Delete the book?|delete|keep'), ('notified', 'Delete the book?'),
        ('cmd', 'systemclose'),
        ('cmd', 'system 2 0 1 0 Leave?|||Details|The download stops'), ('notified', 'Leave?'), ('cmd', 'systemclose'),
        ('cmd', 'system 2 6 0 1 Battery low. Shut down?'), ('notified', 'Battery low. Shut down?'),
        ('cmd', 'systemclose'),
        ('reject', 'system 2 0 1 0 Which?|only one'), ('reject', 'system 1 0 1 0 Hello|a|b'),
        ('reject', 'system 2 0 1 8 Bad flag'), ('reject', 'system 2 0 2 0 Fatal?'), ('reject', 'system 3 0 1 0 No such kind'), ('reject', 'systemclose 999'),
        ('stable', 'First action'),
    ]),
    'sdk-canback': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'),
        ('cmd', 'canback 0 1'),                                          # root now keeps its own Exit
        ('press', 'exit'), ('event', 'back 0'), ('kept', 1),             # Exit still reports back...
        ('cmd', 'rows 0 1=Stayed'), ('display', 'Stayed'),             # ...but the app stayed open and responsive
        ('cmd', 'canback 0 0'),                                          # root leaves the app again
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    # A list far past the runtime's old 512-row limit (the package manager's "other packages" lists
    # every Entware package): it is accepted, an insert into it works, and first-letter navigation
    # reaches rows deep in it. A runaway list past the safety ceiling (16384) is still refused.
    'sdk-longlist': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'),
        ('cmd', 'manyrows 0 3000 Zebra'), ('display', 'Apple'),
        ('cmd', 'insert 0 1500 4000 Mango'),
        ('type', 'm'), ('display', 'Mango'), ('event', 'focused 0 4000 1500'),
        ('type', 'z'), ('display', 'Zebra'), ('event', 'focused 0 3000 3000'),   # the last row
        ('reject', 'manyrows 0 16385 Over'), ('stable', 'Zebra'),               # refused, list kept
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    # Inline text fields mixed with an action row, built as the package manager builds a text-field
    # page: clear the list, then the fields and the action in page order. A field shows its value,
    # is edited in place (Enter edits; Enter keeps the text and moves to the next row), Exit while
# editing drops the edit, and the app
    # reads the committed value when the action is activated (fields edits are not reported).
    'sdk-fields': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'),
        ('cmd', 'canback 0 1'),                                          # a sub-page, as the PM sets it
        ('cmd', 'rows 0'), ('cmd', 'text 0 4097 0 name|feed'), ('cmd', 'text 0 4098 0 address|'),
        ('cmd', 'insert 0 2 3 Save'),
        ('display', 'name ⣏feed ⣹'),
        ('press', 'next'), ('display', 'address ⣏ ⣹'),
        ('press', 'enter'), ('type', 'al'), ('press', 'enter'), ('display', 'Save'),   # kept, moved on
        ('press', 'prev'), ('display', 'address ⣏al ⣹'),
        ('press', 'next'), ('press', 'enter'), ('event', 'activated 0 3'),
        ('cmd', 'textvalue 0 4098'), ('logged', "text 0/4098: 'al'"),
        ('press', 'prev'), ('press', 'enter'), ('type', 'q'), ('press', 'exit'),   # edit dropped
        ('display', 'address ⣏al ⣹'),
        ('cmd', 'textvalue 0 4098'), ('logged', "text 0/4098: 'al'"),
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    # A surface pushed over a widget root: the app draws it (bread_app_present, here in computer
    # braille) and gets its keys from bread_app_poll (command 2 is NEXT, text 107 the typed letter
    # k), and its dot overlay adds dots to cells after the text. Exit closes it to the list (CLOSED);
    # with BRT_CAN_BACK (1) Exit is the app's BACK input (command 6).
    'sdk-surface': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'),
        ('cmd', 'frame hello'), ('stable', 'First action'),             # the root list: not a surface
        ('cmd', 'surface 5 0'), ('top', 5), ('display', 'hello'),
        ('press', 'next'), ('logged', 'input command 2'),
        ('type', 'k'), ('logged', 'input text 107'),
        ('cmd', 'dots 7 255'), ('display', 'hello  ⣿'),
        ('cmd', 'dots 0 192'), ('display', '⣓ello  ⣿'),                 # dots 7-8 under the h
        ('cmd', 'nodots'), ('display', 'hello'),
        ('press', 'exit'), ('event', 'closed 5 0'), ('top', 0), ('display', 'First action'),
        ('cmd', 'surface 6 1'), ('top', 6), ('display', 'hello'),
        ('press', 'exit'), ('logged', 'input command 6'), ('stable', 'hello'), ('top', 6),
        ('cmd', 'pop 6'), ('top', 0), ('display', 'First action'),
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    # A surface root, as Braille Shell's (BRT_CAN_BACK): it draws and takes keys, Exit is the app's,
    # it is drawn again when a native dialog over it closes, and a surface pushed over it works too.
    'sdk-surface-root': dict(toggle_only=False, app='sdk', surface_root=True, steps=[
        ('display', 'root'),
        ('press', 'next'), ('logged', 'input command 2'),
        ('type', 'k'), ('logged', 'input text 107'),
        ('press', 'exit'), ('logged', 'input command 6'), ('stable', 'root'),
        ('cmd', 'message 7 0 0 Saved'), ('display', 'Saved'), ('press', 'enter'), ('event', 'closed 7 0'),
        ('display', 'root'),
        ('cmd', 'frame child'), ('cmd', 'surface 5 0'), ('top', 5), ('display', 'child'),
        ('press', 'exit'), ('event', 'closed 5 0'), ('top', 0),
        ('cmd', 'frame root again'), ('display', 'root again'),
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    # bread-app's demo (Rust, github.com/LibreBraille/bread-app, examples/demo.rs): set BREAD_APP_DEMO
    # in local.conf to its build for the reader. A counter row relabelled by a timer, a question
    # (Exit answers no), a surface with a marker drawn by the dot overlay and moved by Next, Exit as
    # the app's Back, speech from a widget screen, and close (the firmware's text, then Home).
    'rust-demo': dict(toggle_only=False, program=('BREAD_APP_DEMO', 'demo: ready'), steps=[
        ('display', ['count: 2', 'count: 3', 'count: 4']),
        ('press', 'next'), ('display', 'ask'), ('press', 'enter'), ('display', 'keep counting?'),
        ('press', 'exit'), ('logged', 'demo: counting false'), ('display', 'ask'),
        ('press', 'next'), ('display', 'draw'), ('press', 'enter'), ('display', '⣿'),
        ('press', 'next'), ('display', ' ⣿'),
        ('press', 'exit'), ('logged', 'demo: left the canvas'), ('display', 'draw'),
        ('press', 'next'), ('display', 'speak'), ('press', 'enter'), ('logged', 'demo: spoke true'),
        ('press', 'next'), ('display', 'close'), ('press', 'enter'), ('logged', 'demo: activated 5'),
        ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    # bread-ui's live form (LiveForm), in the tasks example's profile: each change applied as it
    # is made; a refused name put back with the refusal on the form, changed in place, the reader
    # staying on its field.
    'rust-live-form': dict(toggle_only=False, speaks=True, program=('BREAD_UI_TASKS', 'tasks: ready'), steps=[
        ('display', 'add task'),
        ('press', 'menu-key'), ('sleep', 1), ('display', 'add task'),   # the menu's, like the row it opened on
        ('press', 'next'), ('display', 'clear done'), ('press', 'next'), ('display', 'sort'),
        ('press', 'next'), ('display', 'settings'), ('press', 'next'), ('display', 'sync'),
        ('press', 'next'), ('display', 'about'), ('press', 'next'), ('display', 'export'),
        ('press', 'next'), ('display', 'import'), ('press', 'next'), ('display', 'remind'),
        ('press', 'next'), ('display', 'remind later'), ('press', 'next'), ('display', 'profile'),
        ('press', 'enter'), ('display', 'owner ⣏⢀⣹'),            # opens editing its line
        ('type', 'nobody'), ('press', 'enter'), ('logged', 'profile Line'),
        # Refused: the name put back and the refusal line put above the fields, the reader on the
        # field it moved on to; the refusal said after it.
        ('display', 'sort by name: off'), ('look', 2), ('said', 'nobody is not a name'),
        ('press', 'enter'), ('logged', 'profile Check'), ('display', 'sort by name: on'),
        ('press', 'prev'), ('display', 'owner ⣏ ⣹'), ('press', 'prev'), ('display', 'nobody is not a name'),
        ('press', 'next'), ('press', 'enter'), ('type', 'ann'), ('press', 'enter'), ('logged', 'profile Line'),
        # Taken: the refusal line goes, the reader again on the next field.
        ('display', 'sort by name: on'), ('look', 2),
        ('press', 'prev'), ('display', 'owner ⣏ann ⣹'),
        ('press', 'next'), ('press', 'next'), ('display', 'about'), ('press', 'next'), ('display', 'done'), ('press', 'enter'),
        ('logged', 'profile done ann true'), ('display', 'add task'),
    ]),
    # A live form's field actions on the menu key. The menu goes over the form, and the form
    # follows what it did. Then its action row.
    'rust-live-form-menu': dict(toggle_only=False, program=('BREAD_UI_TASKS', 'tasks: ready'), steps=[
        ('display', 'add task'),
        ('press', 'menu-key'), ('sleep', 1), ('display', 'add task'),
        ('press', 'next'), ('display', 'clear done'), ('press', 'next'), ('display', 'sort'),
        ('press', 'next'), ('display', 'settings'), ('press', 'next'), ('display', 'sync'),
        ('press', 'next'), ('display', 'about'), ('press', 'next'), ('display', 'export'),
        ('press', 'next'), ('display', 'import'), ('press', 'next'), ('display', 'remind'),
        ('press', 'next'), ('display', 'remind later'), ('press', 'next'), ('display', 'profile'),
        ('press', 'enter'), ('display', 'owner ⣏⢀⣹'), ('type', 'ann'), ('press', 'enter'),
        ('logged', 'profile Line'), ('display', 'sort by name: off'),
        ('press', 'prev'), ('display', 'owner ⣏ann ⣹'),
        ('press', 'menu-key'), ('display', 'clear owner'), ('press', 'enter'),
        ('logged', 'profile owner cleared'), ('display', 'owner ⣏⢀⣹'),   # cleared while it is edited
        ('press', 'next'), ('press', 'menu-key'), ('nosound', 1), ('display', 'sort by name: off'),  # no actions
        # An action row (bread-app-runtime 0.4-5): Enter opens the full-screen editor over the
        # form, which stays; Exit there comes back to the form, the row relabelled in place.
        ('press', 'next'), ('display', 'about'), ('press', 'enter'), ('logged', 'profile Pressed'),
        ('display', 'about ⣏⢀⣹'), ('type', 'hi'), ('display', 'about ⣏hi⢀⣹'), ('press', 'exit'),
        ('logged', 'profile about "hi"'), ('display', 'about: hi'),
        ('press', 'prev'), ('display', 'sort by name: off'), ('press', 'next'), ('press', 'next'),
        ('display', 'done'), ('press', 'enter'), ('logged', 'profile done  false'),
    ]),
    # bread-ui's tasks example (Rust, github.com/LibreBraille/bread-ui, examples/tasks.rs): set
    # BREAD_UI_TASKS in local.conf to its build for the reader. Screens in the reader's own widgets:
    # a check box flipped; the menu key's actions (the row's, then the screen's); a rename in a value
    # dialog (the old name selected, so typing replaces it) relabelling the row in place; a delete
    # confirmed in a question; a new task getting the row in hand; a menu with a submenu; a form
    # (Exit leaves its field's edit, then the form); a wait screen fed by a thread; a document; the
    # runtime's file picker saving, opening and overwriting a file; rows loaded on a thread; a
    # folding row with a status row, opened on Enter and folded on keys; a toast; an error tone; hot keys; type-ahead; a
    # system question.
    # (Leaving the foreground needs a home app to go to, which the sim does not run.)
    'rust-tasks': dict(toggle_only=False, program=('BREAD_UI_TASKS', 'tasks: ready'), steps=[
        ('display', 'add task'),                     # loaded on a thread (until then: loading)
        ('idle', (4, 5)),                            # bread-app's Loop sleeps until something happens
        ('press', 'next'), ('display', 'water plants: off'),
        ('press', 'enter'), ('display', 'water plants: on'), ('logged', 'tasks: water plants done true'),
        ('press', 'menu-key'), ('display', 'rename'), ('press', 'enter'), ('display', 'task ⣏⢺⢁⢞⢑⢗⢀⢏⢇⢁⢝⢞⢎ ⣹'),
        ('type', 'milk'), ('press', 'enter'), ('logged', 'tasks: renamed to milk'), ('display', 'milk: on'),
        ('press', 'menu-key'), ('press', 'next'), ('display', 'delete'), ('press', 'enter'),
        ('display', 'delete this task?'), ('press', 'next'), ('display', 'yes'), ('press', 'enter'),
        ('logged', 'tasks: deleted'), ('display', 'summary'), ('press', 'prev'), ('display', 'add task'),
        ('press', 'enter'), ('display', 'task ⣏⢀⣹'), ('type', 'bread'), ('press', 'enter'),
        ('logged', 'tasks: added bread'), ('display', 'bread: off'),
        ('press', 'menu-key'), ('display', 'rename'),
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'sort'),
        ('press', 'enter'), ('display', 'by'), ('press', 'enter'), ('display', 'order added'),
        ('press', 'next'), ('display', 'name'), ('press', 'enter'), ('logged', 'tasks: sorted by name'),
        ('display', 'bread: off'),
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('press', 'next'), ('display', 'settings'), ('press', 'enter'), ('display', 'owner ⣏⢀⣹'),
        ('press', 'exit'), ('display', 'owner ⣏ ⣹'), ('press', 'exit'), ('display', 'bread: off'),
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('press', 'next'), ('press', 'next'), ('display', 'sync'), ('press', 'enter'),
        ('logged', 'tasks: synced'), ('display', 'bread: off'),
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'about'), ('press', 'enter'),
        ('display', '⣞asks is a sample'), ('press', 'exit'), ('display', 'bread: off'),
        # The file picker (the runtime's: the stock editors' own screens). Export opens Save As in
        # the documents folder, editing the name (shown as typed cells); Enter saves, .txt added.
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), 
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'export'),
        ('press', 'enter'), ('display', 'filename ⣏⢞⢁⢎⢅⢎ ⣹'),
        ('press', 'enter'), ('logged', 'tasks: exported /mnt/user/userdata/documents/tasks.txt'), ('display', 'bread: off'),
        # Import opens where export was left, on the name it chose. The browser has the stock menu;
        # Exit goes up a level, to the storage list.
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), 
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'import'),
        ('press', 'enter'), ('display', 'tasks.txt'), ('press', 'next'), ('display', 'go to parent'), ('press', 'prev'),
        ('press', 'menu-key'), ('display', 'info'), ('press', 'exit'), ('display', 'tasks.txt'),
        ('press', 'exit'), ('display', '⣿documents'), ('press', 'exit'), ('display', 'storage'),
        ('press', 'enter'), ('display', '⣿documents'), ('press', 'enter'), ('display', 'tasks.txt'),
        ('press', 'enter'), ('logged', 'tasks: imported 1'), ('display', 'bread: off'),
        # Export again: typing replaces the name, which opens selected, and the name typed is kept
        # when the thumb keys leave the field (bread-app-runtime 0.4-4). Then the existing file asks
        # before overwriting.
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), 
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'export'),
        ('press', 'enter'), ('display', 'filename ⣏⢞⢁⢎⢅⢎ ⣹'), ('type', 'b'),
        ('press', 'thumb-next'), ('display', 'save'), ('press', 'enter'),
        ('logged', 'tasks: exported /mnt/user/userdata/documents/b.txt'), ('display', 'bread: off'),
        ('press', 'menu-key'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), 
        ('press', 'next'), ('press', 'next'), ('press', 'next'), ('press', 'next'), ('display', 'export'),
        ('press', 'enter'), ('press', 'enter'), ('display', 'do you want to'),
        ('press', 'next'), ('display', 'yes'), ('press', 'enter'),
        ('logged', 'tasks: exported /mnt/user/userdata/documents/tasks.txt'), ('display', 'bread: off'),
        # A folding summary row: Enter+O opens it to a status row; the menu key offers hide first.
        # The sync runs on a thread, its progress sent back to the wait screen and a progress row.
        ('type', 's'), ('display', 'summary'), ('press', 'space+dots1358'), ('logged', 'tasks: summary true'),
        ('press', 'next'), ('display', '0 of 2 done'), ('press', 'prev'), ('display', 'summary'),
        ('press', 'menu-key'), ('display', 'hide'), ('press', 'next'), ('press', 'next'), ('press', 'next'),
        ('press', 'next'), ('press', 'next'), ('display', 'sync'), ('press', 'enter'),
        ('logged', 'tasks: synced'), ('display', 'summary'),
        ('press', 'menu-key'), ('press', 'prev'), ('press', 'prev'), ('press', 'prev'), ('display', 'remind'),
        ('press', 'enter'), ('logged', 'tasks: reminded 2'),
        # Clear done with none done: the error tone (none on the NLS eReader) and a word.
        ('press', 'menu-key'), ('display', 'hide'), ('press', 'next'), ('press', 'next'),
        ('display', 'clear done'), ('press', 'enter'), ('logged', 'tasks: nothing to clear'),
        ('feedback', 'BeepError.wav'),
        # Keys: Enter+N adds a task, Enter+R renames and Backspace+D deletes the task in hand; a key
        # the row in hand lacks gets the firmware's invalid-key sound.
        ('press', 'space+dots13458'), ('display', 'task ⣏⢀⣹'), ('type', 'eggs'), ('press', 'enter'),
        ('logged', 'tasks: added eggs'), ('display', 'eggs: off'),
        ('press', 'space+dots12358'), ('sleep', 1.5), ('type', 'ham'), ('press', 'enter'),
        ('logged', 'tasks: renamed to ham'), ('display', 'ham: off'),
        ('press', 'space+dots1457'), ('display', 'delete this task?'), ('press', 'next'),
        ('display', 'yes'), ('press', 'enter'), ('logged', 'tasks: deleted'),
        ('type', 's'), ('display', 'summary'),
        ('press', 'space+dots12358'), ('feedback', 'BeepInvalidKey.wav'), ('stable', 'summary'),
        # Enter on the summary opens its counts; Enter+C folds it. Letters typed quickly find a row.
        ('press', 'enter'), ('display', '⢆ tasks, 0 done'),             # the cursor on the 2
        ('press', 'exit'), ('display', 'summary'),
        ('press', 'space+dots148'), ('logged', 'tasks: summary false'),
        ('type', 'ad'), ('display', 'add task'),
        # A question from the notification centre three seconds later (it would be over whatever
        # app is current then), closed by the app when unanswered. The sim's centre shows it in
        # its log only: it gets no focus from baker here, so it is not drawn nor answered. It flushes
        # the app's toasts still waiting: in the sim they never go away, and on 2.6 one coming back
        # after a question leaves the centre deaf.
        ('press', 'menu-key'), ('press', 'prev'), ('press', 'prev'), ('display', 'remind later'), ('press', 'enter'),
        ('logged', 'tasks: reminder asked'), ('notified', '2 tasks left. Clear the done ones?'),
        ('sleep', 15), ('logged', 'tasks: reminder closed'),
    ]),
    # bread_app_speak from any screen of the app in the foreground, and a surface's frame speech.
    'sdk-speak': dict(toggle_only=False, app='sdk', speaks=True, steps=[
        ('display', 'First action'),
        ('cmd', 'speak one two three'), ('said', 'one two three'),
        ('cmd', 'frame hello world'), ('cmd', 'surface 5 0'), ('display', 'hello world'), ('said', 'hello world'),
        ('cmd', 'speak four five'), ('said', 'four five'),
        ('press', 'exit'), ('event', 'closed 5 0'), ('display', 'First action'),
        ('cmd', 'speakafter six seven'), ('queued', 'six seven'),
        ('cmd', 'feedback 8'), ('beeped', 'BeepInvalidKey.wav'),
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),
    ]),
    'sdk': dict(toggle_only=False, app='sdk', steps=[
        ('display', 'First action'),
        ('press', 'menu-key'), ('event', 'menu 0 1 0'),                  # the context-menu key
        ('press', 'next'), ('display', 'Second action'), ('press', 'enter'), ('event', 'activated 0 2'),
        ('cmd', 'push 5 0'), ('cmd', 'rows 5 51=Alpha;52=Beta'), ('event', 'focused 5 51 0'),
        ('cmd', 'text 5 60 0 Name|Bob'), ('display', 'Alpha'), ('top', 5),
        ('cmd', 'insert 5 1 55 Inserted'), ('press', 'next'), ('display', 'Inserted'),
        ('event', 'focused 5 55 1'), ('cmd', 'remove 5 1'), ('display', 'Alpha'),
        ('press', 'next'), ('press', 'enter'), ('event', 'activated 5 52'),
        ('cmd', 'askchoice 9 1 1=Name;2=Date'), ('display', 'Date'), ('top', 9),
        ('press', 'enter'), ('event', 'answered 9 2 1'), ('top', 5), ('display', ['Alpha', 'Beta']),
        ('cmd', 'ask 20 0 Discard changes?|Discard|Keep'), ('display', 'Discard changes?'), ('top', 20),
        ('press', 'exit'), ('event', 'answered 20 0 0'), ('top', 5),
        ('cmd', 'message 7 0 0 Saved'), ('display', 'Saved'),
        ('press', 'enter'), ('event', 'closed 7 0'), ('top', 5),
        ('press', 'exit'), ('event', 'closed 5 0'), ('top', 0),          # the firmware closed it
        ('display', 'Second action'),
        ('cmd', 'push 5 0'), ('cmd', 'rows 5 1=Reused'), ('display', 'Reused'),   # destroyed: id free
        ('cmd', 'push 6 1'), ('cmd', 'rows 6 1=Manual'), ('display', 'Manual'), ('top', 6),
        ('press', 'exit'), ('event', 'back 6'), ('kept', 1), ('stable', 'Manual'),   # the app decides; the firmware doesn't leave
        ('cmd', 'pop 5'), ('display', 'Second action'), ('top', 0),      # 5 and 6 above it
        ('cmd', 'message 8 1500 0 Note'), ('display', 'Note'), ('event', 'closed 8 1'), ('top', 0),
        ('cmd', 'document 70 One.\\nTwo.'), ('display', '⣕ne.'), ('top', 70),
        ('press', 'next'), ('display', '⣞wo.'),
        ('press', 'exit'), ('event', 'closed 70 0'), ('top', 0),
        ('cmd', 'progressrow 0 42 1 Copying'), ('cmd', 'updateprogress 0 42 1 2 0'),
        ('cmd', 'status 0 40 0 Ready'), ('cmd', 'setstatus 0 40 0 Done'),
        ('press', 'exit'), ('event', 'back 0'),                          # Exit on the root
        ('reject', 'pop 0'),
        ('cmd', 'quit'), ('sleep', 1), ('pause', None), ('exited', None),   # it went Home first
    ]),
    # The SDK's wait screen and toasts, as the APH Chameleon 20: Braille Reader 2.6's notification
    # centre does not start up as the NLS eReader (a model it does not support).
    'sdk-wait': dict(toggle_only=False, app='sdk', speaks=True, steps=[
        ('display', 'First action'),
        ('cmd', 'value 20 0 Name|Bob|OK|Cancel'), ('display', 'Name ⣏⣃⢕⢃ ⣹'), ('top', 20),
        ('type', 'al'), ('press', 'enter'), ('event', 'answered 20 0 1'), ('logged', "value 20: 'al'"),
        ('top', 0),                                                      # read before the next poll
        ('cmd', 'editor 22 Notes|hi'), ('display', 'Notes ⣏⢓i ⣹'), ('top', 22),
        ('type', 'ab'), ('press', 'exit'), ('event', 'closed 22 0'), ('logged', "editor 22: 'ab"),
        ('top', 0),
        ('cmd', 'form 21 Settings|Save|Cancel'), ('cmd', 'text 21 60 0 Name|Bob'), ('top', 21),
        ('display', 'Name ⣏Bob ⣹'),                    # shown before its field was added: not editing
        ('press', 'exit'), ('event', 'answered 21 0 0'), ('top', 0),
        ('cmd', 'wait 80 1 Copying'), ('display', animated('1% Copying')), ('top', 80),
        ('cmd', 'progress 80 1 2'), ('display', animated('50% Copying')), ('said', '50% Copying'),
        ('cmd', 'step 80 Disc 2'), ('cmd', 'setwait 80 Saving'), ('display', animated('50% Saving')),
        ('cmd', 'pop 80'), ('top', 0), ('display', 'First action'), ('noevent', 2),
        ('cmd', 'wait 81 0 Working'), ('display', animated('Working')),
        ('press', 'exit'), ('event', 'closed 81 0'), ('top', 0),             # popped
        ('cmd', 'toast 19 1 Copied'), ('notified', 'Copied'),   # flushes the app's earlier toasts
    ]),
    # The harness waiting until something happens (runtime 0.3-7: brt_poll_fds, then polls with 0)
    # instead of polling every 100 ms: idle it hardly turns; a key, a message's timeout and a
    # question answered on the key thread each wake it; stress still runs between waits.
    'poll-wait': dict(toggle_only=False, wait=True, steps=[
        ('display', 'First action'),
        ('wakeups', (4, 1)), ('idle', (4, 5)),
        ('press', 'next'), ('display', 'Second action'), ('press', 'enter'), ('activated', 2),
        ('cmd', 'message 8 0 1500 0 Done'), ('cmd', 'show 8'), ('display', 'Done'),
        ('event', 'closed 8 1'), ('display', 'Second action'), ('cmd', 'destroy 8'),
        ('cmd', 'question 20 0 0 Delete this book?|Delete|Keep'), ('cmd', 'show 20'),
        ('display', 'Delete this book?'), ('press', 'next'), ('display', 'Delete'), ('press', 'enter'),
        ('event', 'answered 20 0 1'), ('display', 'Second action'), ('cmd', 'destroy 20'),
        ('stress', 10),
        ('cmd', 'rows 1=After;2=Stress'), ('display', ['After', 'Stress']),
        ('wakeups', (4, 2)), ('wakeups', (4, 2)), ('wakeups', (4, 2)), ('wakeups', (4, 1)),
    ]),
    'stress': dict(toggle_only=False, steps=[
        ('display', 'First action'),
        ('stress', 30),
        ('cmd', 'rows 1=After;2=Stress'), ('display', ['After', 'Stress']),  # still responsive
        ('cmd', 'cursor 1'), ('display', 'Stress'),     # stress leaves the cursor anywhere
        ('press', 'prev'), ('display', 'After'),
        ('press', 'enter'), ('activated', 1),
    ]),
}

# ---- firmware app walks (--record) ------------------------------------------------
# A walk starts one of the firmware's own apps and sends it keys; --record writes, for each step,
# the display and every audio call the UI made (audiostub's [CALL] lines: priority and the
# interrupt flag; [TTS]: what was said; [SOUND]) to a transcript, so that what the firmware says
# can be compared with what a speech package says. Steps: a key name (see KEYS), ('type', text),
# ('sleep', s). 'setup' runs in the app's namespace first; 'firmwares' limits a walk.
WALKS = {
    'settings-menus': {'app': 'SystemSettings', 'steps': ['next'] * 9 + ['prev'] * 2},
    'settings-user': {'app': 'SystemSettings', 'steps': ['enter'] + ['next'] * 14},
    'settings-values': {'app': 'SystemSettings', 'steps': ['enter', 'next', 'enter', 'next', 'enter', 'prev', 'next',
                                                         'enter', 'prev', 'exit', 'exit']},
    'main-menu': {'app': 'appmenu', 'steps': ['next'] * 8 + ['prev']},
    'filemanager-edit': {'app': 'filemanager',
                         'setup': 'printf "hello world\\n" > /mnt/user/userdata/documents/notes.txt',
                         'steps': ['next', 'prev', 'space+dots1345', ('type', 'ab cd'), 'space+dots7', 'space+dots7',
                                   ('type', 'x'), 'enter', 'next', 'prev', 'exit']},
    'bookreader-read': {'app': 'bookreader',
                        'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && printf "First paragraph of the test book. It has two sentences.\\n\\nSecond paragraph, which is short.\\n\\nThird and last paragraph.\\n" > /mnt/user/userdata/books/test-book.txt',
                        'steps': ['enter', 'enter', 'next', 'next', 'prev', 'thumb-next', 'thumb-prev', 'space+dots1245', ('sleep', 6),
                                  'space+dots78', 'exit']},
    'bookreader-aloud': {'app': 'bookreader', 'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && printf "First paragraph of the test book. It has two sentences.\\n\\nSecond paragraph, which is short.\\n\\nThird and last paragraph.\\n" > /mnt/user/userdata/books/test-book.txt',
                         'steps': ['enter', 'enter', 'space+dots1248', ('sleep', 8), 'space+dots1248', ('sleep', 2), 'space+dots1248', ('sleep', 2), 'space+dots148', 'exit']},
    # Reading a longer book aloud without interruption, then stopping it (Enter+C).
    'bookreader-continuous': {'app': 'bookreader', 'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && printf "One. First paragraph.\\n\\nTwo. Second paragraph.\\n\\nThree. Third paragraph.\\n\\nFour. Fourth paragraph.\\n\\nFive. Fifth paragraph.\\n\\nSix. Sixth paragraph.\\n" > /mnt/user/userdata/books/test-book.txt',
                              'steps': ['enter', 'enter', ('sleep', 10), 'space+dots1248', ('sleep', 20), 'space+dots148', ('sleep', 2), 'next', 'exit']},
    'bookreader-continuous-stock': {'app': 'bookreader', 'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && printf "One. First paragraph.\\n\\nTwo. Second paragraph.\\n\\nThree. Third paragraph.\\n\\nFour. Fourth paragraph.\\n\\nFive. Fifth paragraph.\\n\\nSix. Sixth paragraph.\\n" > /mnt/user/userdata/books/test-book.txt',
                                    'steps': ['enter', 'enter', ('sleep', 10), 'space+dots1245', ('sleep', 20), 'space+dots78', ('sleep', 2), 'next', 'exit']},
    # A long book (40 paragraphs), read aloud for a while.
    'bookreader-long': {'app': 'bookreader', 'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && i=1; while [ $i -le 40 ]; do printf "Paragraph %d. It is here.\\n\\n" $i; i=$((i+1)); done > /mnt/user/userdata/books/test-book.txt',
                        'steps': ['enter', 'enter', ('sleep', 5), 'space+dots1248', ('sleep', 20), 'space+dots148', ('sleep', 2), 'exit']},
    'bookreader-long-stock': {'app': 'bookreader', 'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && i=1; while [ $i -le 40 ]; do printf "Paragraph %d. It is here.\\n\\n" $i; i=$((i+1)); done > /mnt/user/userdata/books/test-book.txt',
                              'steps': ['enter', 'enter', ('sleep', 5), 'space+dots1245', ('sleep', 20), 'space+dots78', ('sleep', 2), 'exit']},
    # The same with the stock Braille Reader keys (Space+G reads and pauses, Enter+Backspace stops).
    'bookreader-aloud-stock': {'app': 'bookreader', 'setup': 'rm -f /mnt/profile/userprofile/bookprofiles/test-book.txt_*; mkdir -p /mnt/user/userdata/books && printf "First paragraph of the test book. It has two sentences.\\n\\nSecond paragraph, which is short.\\n\\nThird and last paragraph.\\n" > /mnt/user/userdata/books/test-book.txt',
                               'steps': ['enter', 'enter', 'space+dots1245', ('sleep', 8), 'space+dots1245', ('sleep', 2), 'space+dots1245', ('sleep', 2), 'space+dots78', 'exit']},
    'settings-speech': {'app': 'SystemSettings', 'steps': ['next', 'next', 'enter'] + ['next'] * 12 + ['exit']},
    # The volume keys in a firmware app: what it asks the audio server (applyAudioAction).
    'volume-keys': {'app': 'SystemSettings', 'steps': ['volume-up', 'volume-up', 'volume-down', 'next']},
}

def settle(sim, quiet=1.5, most=12):
    """Wait until the display and the speech log have not changed for QUIET s (at most MOST s)."""
    end = time.time() + most; last = None; since = time.time()
    while time.time() < end:
        now = (sim.display(), len(sim.speech_text()))
        if now != last:
            last, since = now, time.time()
        elif time.time() - since >= quiet:
            break
        time.sleep(0.2)

def record(fw, walk, model, nls_speech, out=None, stack=None):
    """Run WALK on FW as device MODEL (None: the configured EEPROM's), with nls-speech's adapter
    preloaded if NLS_SPEECH, and write the transcript (returned as text)."""
    w = WALKS[walk]
    sim = Sim(fw)
    sim.preload = ''
    if nls_speech:
        adapter = nls_speech_adapter()
        if not adapter:
            raise SystemExit('needs the adapter: scripts/fetch-nls-speech.sh root@DEVICE')
        target = f'/opt/lib/nls-speech/{adapter.name}'
        run(['sudo', 'install', '-D', '-m', '755', str(adapter), f'{sim.root}{target}'])
        sim.preload = target
    sim.use_model(model if model is not None else FIRMWARE_MODEL.get(fw))
    if stack:
        install_stack(sim, stack)
    variant = f'model{sim.model()}' + ('-nls-stack' if stack else '-nls-speech' if nls_speech else '')
    lines = [f'# walk {walk} on {fw}, {variant}: {w["app"]}']
    def note(label):
        settle(sim)
        lines.append(f'{label}: display {sim.display()!r}')
        for c in sim.calls():
            lines.append({'call': lambda: f'  call {c[1]} {c[2]}', 'say': lambda: f'  say  {c[1]} {c[2]!r}',
                          'sound': lambda: f'  sound {c[1]}'}[c[0]]())
    sim.set_mark()
    sim.start_firmware_app(w['app'], w.get('setup', ''))
    note('start')
    for n, step in enumerate(w['steps'], 1):
        if isinstance(step, tuple) and step[0] == 'type':
            sim.type_text(step[1]); label = f'{n} type {step[1]!r}'
        elif isinstance(step, tuple) and step[0] == 'sleep':
            sim.set_mark(); time.sleep(step[1]); label = f'{n} sleep {step[1]}'
        else:
            sim.press(step); label = f'{n} {step}'
        note(label)
    sim.stop_firmware_app()
    text = '\n'.join(lines) + '\n'
    out = Path(out) if out else OUT / f'walk-{walk}-{fw}-{variant}.txt'
    out.write_text(text)
    return text

def run_scenario(sim, name):
    sc = SCENARIOS[name]
    if sc.get('speaks') and not EEPROM:
        return [('needs EEPROM (speech needs a device model with TTS)', True, 'SKIPPED')]
    if sc.get('speaks') and not sim.audio:
        return [('this firmware has no audio server, so no text-to-speech', True, 'SKIPPED')]
    if sc.get('firmwares') and sim.fw not in sc['firmwares']:
        return [(f"firmware {', '.join(sorted(sc['firmwares']))} only", True, 'SKIPPED')]
    sim.preload = ''
    sim.app = sc.get('app', 'runtime')
    sim.ready = 'polling for'
    if sc.get('program'):
        # An app built elsewhere (e.g. a Rust example): staged with this cellshock's runtime library.
        variable, sim.ready = sc['program']
        binary = Path(CONF.get(variable, ''))
        # BREAD_SDK_LIBRARY: a bread-sdk build's dist/libbread-app.so, to try a runtime change first.
        library = Path(os.environ.get('BREAD_SDK_LIBRARY') or Path(CONF.get('CELLSHOCK', '')) / 'dist/payload/libbread-app.so')
        if not CONF.get(variable) or not binary.is_file():
            return [(f'set {variable} in local.conf to the built ARM binary', True, 'SKIPPED')]
        if not library.is_file():
            return [('needs the runtime built in CELLSHOCK (make apps)', True, 'SKIPPED')]
        run(['sudo', 'install', '-m', '755', str(binary), f'{sim.root}{PROGRAM}'])
        run(['sudo', 'install', '-D', '-m', '755', str(library), f'{sim.root}{RUNTIME_LIBRARY}'])
        sim.app = 'program'
    sim.surface_root = sc.get('surface_root', False)
    sim.wait = sc.get('wait', False)
    if sc.get('nls_speech'):
        adapter = nls_speech_adapter()
        if sim.fw not in NLS_SPEECH_FIRMWARES:
            return [('nls-speech targets NLS eReader 3.0.1 and 3.1.0 only', True, 'SKIPPED')]
        if not adapter:
            return [('needs the adapter: scripts/fetch-nls-speech.sh root@DEVICE', True, 'SKIPPED')]
        target = f'/opt/lib/nls-speech/{adapter.name}'
        run(['sudo', 'install', '-D', '-m', '755', str(adapter), f'{sim.root}{target}'])
        sim.preload = target
    sim.use_model(scenario_model(sim.fw, sc), sc.get('keyboard'))
    sim_started = time.time()
    if sc.get('firmware_app'):          # one of the firmware's own apps, not a test app
        sim.start_firmware_app(sc['firmware_app'], sc.get('setup', ''))
    else:
        sim.start_harness(sc['toggle_only'])
    results = []
    step_times = os.environ.get('UITEST_STEP_TIMES')
    for kind, arg in sc['steps']:
        if step_times:
            print(f'STEP  [{sim.fw}] {name} {time.time() - sim_started:.1f} s: {kind} {arg!r}'[:160], flush=True)
        if kind == 'press':
            sim.press(arg); ok, detail = True, ''
        elif kind == 'type':
            sim.type_text(arg); ok, detail = True, ''
        elif kind == 'display':
            ok, got = sim.wait_display(arg); detail = f'got {got!r}'
        elif kind == 'look':            # (seconds): what the display shows and what was said after them; never fails
            time.sleep(arg); ok, detail = True, f'display {sim.display()!r} said {sim.spoken()!r}'
        elif kind == 'display_late':     # (text, seconds): for screens that need longer
            ok, got = sim.wait_display(arg[0], arg[1]); detail = f'got {got!r}'
        elif kind == 'stable':
            ok, got = sim.display_stable(arg); detail = f'got {got!r}'
        elif kind == 'cmd':
            ok, detail = sim.command(arg)
        elif kind == 'reject':
            ok, detail = sim.command(arg); ok = not ok and detail.startswith('rc=-1')
        elif kind == 'translated':
            speech, ident, want = arg
            ok, detail = sim.command(f'translate {speech} {ident}')
            got = re.findall(rf"translated {re.escape(ident)}: '(.*)'$", sim.log_text()[sim.mark:], re.M)
            got = got[-1] if got else None
            ok = ok and got == want; detail = f'got {got!r}'
        elif kind == 'translates':     # all of them, in one command
            ok, detail = sim.command(f'translateall 0 {" ".join(arg)}')
            missing = re.findall(r'untranslated:(.*)$', sim.log_text()[sim.mark:], re.M)
            ok = ok and missing == ['']
            detail = f'{len(arg)} ids, untranslated: {missing[-1].split() if missing else "?"}'
        elif kind == 'logged':          # the test app logged a line containing this since the step before
            end = time.time() + 8; ok = False
            while time.time() < end and not ok:
                ok = arg in sim.log_text()[sim.mark:]
                if not ok: time.sleep(0.1)
            detail = 'logged' if ok else 'not logged'
        elif kind == 'notified':
            ok, seen = sim.notified(arg); detail = f'notifications {seen}'
        elif kind == 'nokey':
            ok, seen = sim.no_event(arg); seen = [e for e in seen if e.startswith('key ')]; ok = not seen
            detail = f'key events {seen}'
        elif kind == 'noevent':
            ok, seen = sim.no_event(arg); detail = f'events {seen}'
        elif kind == 'sleep':
            time.sleep(arg); ok, detail = True, ''
        elif kind == 'kept':
            time.sleep(arg); escaped = sim.app_log()[sim.app_log_mark:].count('escaping to main menu')
            ok, detail = not escaped, f'escaped {escaped}'
        elif kind == 'noreport':
            time.sleep(arg); rows = sim.events()[1]; ok, detail = not rows, f'rows {rows}'
        elif kind == 'state':
            ok, ev = sim.wait_events(state=arg); detail = f'toggles {ev[0]}'
        elif kind == 'activated':
            ok, ev = sim.wait_events(row=arg); detail = f'rows {ev[1]}'
        elif kind == 'said_exactly':
            ok, said = sim.said_exactly(arg); detail = f'spoken {said}'
        elif kind == 'gap':
            text, note = arg
            spoken, said = sim.wait_said(text, timeout=3)
            ok = True
            detail = (f'now spoken: {said[-4:]}; update this scenario' if spoken
                      else f'KNOWN GAP, {note}: {text!r} not spoken')
        elif kind == 'silent':
            ok, said = sim.silent(arg); detail = f'spoken {said}'
        elif kind == 'said':
            ok, said = sim.wait_said(arg); detail = f'spoken {said[-6:]}'
        elif kind == 'queued':
            ok, said = sim.wait_queued(arg); detail = f'spoken {said[-6:]}'
        elif kind == 'beeped':
            ok, seen = sim.beeped(arg); detail = f'played {seen}'
        elif kind == 'feedback':
            if sim.model() == 5:
                time.sleep(2); seen = sim.sounds(); ok, detail = not seen, f'NLS eReader, played {seen}'
            else:
                ok, seen = sim.beeped(arg); detail = f'played {seen}'
        elif kind == 'nosound':
            time.sleep(arg); seen = sim.sounds(); ok, detail = not seen, f'played {seen}'
        elif kind == 'event':
            ok, seen = sim.wait_event(arg); detail = f'events {seen}'
        elif kind == 'pause':
            ok, detail = sim.pause()
        elif kind == 'top':
            ok, top = sim.wait_top(arg); detail = f'top {top}'
        elif kind == 'exited':
            ok, detail = sim.wait_exit()
        elif kind in ('text', 'choice'):
            ok, seen = sim.wait_value(kind, *arg); detail = f'reported {seen}'
        elif kind == 'stress':
            ok, detail = sim.stress(arg)
        elif kind == 'idle':             # (seconds, most per second): the app's threads while it is idle
            seconds, most = arg
            match = PROGRAM if sim.app == 'program' else '/usr/bin/bread-'
            before = switches(sim.fw, match); time.sleep(seconds); woke = switches(sim.fw, match) - before
            ok = woke / seconds <= most; detail = f'{woke} wake-ups in {seconds} s'
        elif kind == 'wakeups':          # (seconds, most per second): the harness's loop while idle
            seconds, most = arg
            sim.command('wakeups'); time.sleep(seconds); sim.command('wakeups')
            counts = re.findall(r'^\[harness\] wakeups (\d+) in ([\d.]+) s$', sim.log_text(), re.M)
            n, took = (int(counts[-1][0]), float(counts[-1][1])) if counts else (None, 0)
            ok = n is not None and took > 0 and n / took <= most
            detail = f'{n} in {took:.1f} s' if n is not None else 'not logged'
        else:
            raise ValueError(kind)
        results.append((f'{kind} {arg}', ok, detail))
        if not ok:
            break                      # later steps depend on this one
    sim.stop_harness()
    return results

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--fw', default=','.join(FIRMWARES))
    ap.add_argument('--scenario', default='all')
    ap.add_argument('--probe', metavar='KEY', help='press KEY once and show display before/after')
    ap.add_argument('--rows', action='store_true', help='with --probe: two action rows + toggle')
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--serial', action='store_true', help='run the firmwares one after the other')
    ap.add_argument('--record', metavar='WALK', help='run a firmware app walk (WALKS) and write its transcript')
    ap.add_argument('--model', type=int, help='with --record: the device model (EEPROM byte 7; 1 speaks, 5 is the NLS eReader)')
    ap.add_argument('--nls-speech', action='store_true', help="with --record: preload nls-speech's adapter")
    ap.add_argument('--nls-stack', metavar='DIR', help='with --record: the speech stack from the nls-audio and nls-speech packages in DIR, with the real worker')
    a = ap.parse_args()
    if a.record:
        for fw in a.fw.split(','):
            print(record(fw, a.record, a.model, a.nls_speech, stack=a.nls_stack), flush=True)
        return 0
    if a.list:
        print('scenarios:', ', '.join(SCENARIOS)); print('keys:', ', '.join(KEYS), '+ space+dotsNNN')
        return 0
    fws = a.fw.split(',')
    if a.probe:
        for fw in fws:
            sim = Sim(fw); sim.ensure_services(); sim.start_harness(toggle_only=not a.rows)
            time.sleep(2); before = sim.display()
            sim.press(a.probe); time.sleep(2.5)
            print(f'[{fw}] {a.probe}: {before!r} -> {sim.display()!r}  events={sim.events()}')
            sim.stop_harness()
        return 0
    names = list(SCENARIOS) if a.scenario == 'all' else a.scenario.split(',')
    if len(fws) > 1 and not a.serial:
        return run_parallel(fws, names)
    failed = 0
    for fw in fws:
        start = time.time(); sim = Sim(fw); sim.ensure_services(); took = []
        # Scenarios that run as the same device model together: a model change restarts the
        # services (and, on 2.6, its notification centre's 30 s start-up).
        for name in sorted(names, key=lambda n: (scenario_model(fw, SCENARIOS[n]) or 0, SCENARIOS[n].get('keyboard') or 0)):
            began = time.time()
            for desc, ok, detail in run_scenario(sim, name):
                print(f'{"PASS" if ok else "FAIL"}  [{fw}] {name:7s} {desc[:40]:40s} {detail}', flush=True)
                failed += not ok
            took.append((time.time() - began, name))
        if len(took) > 1:              # where the time went: the slowest scenarios
            slowest = ', '.join(f'{name} {seconds:.0f}' for seconds, name in sorted(took, reverse=True)[:8])
            print(f'TIME  [{fw}] {time.time() - start:.0f} s; slowest (s): {slowest}', flush=True)
    print(f'\n{failed} failure(s)')
    return 1 if failed else 0

def run_parallel(fws, names):
    """Each firmware in its own run of this script, at the same time (their chroots, buses and
    services are separate); their results are printed one firmware after another. Each writes to
    a file, not a pipe: a pipe not yet read fills, and its run stops until the one before ends."""
    runs = []
    for fw in fws:
        out = tempfile.TemporaryFile('w+')
        runs.append((fw, out, subprocess.Popen([sys.executable, __file__, '--fw', fw, '--scenario', ','.join(names)],
                                               stdout=out, stderr=subprocess.STDOUT, text=True)))
    failed = 0
    for fw, out, proc in runs:
        proc.wait(); out.seek(0)
        lines = out.read().rstrip('\n').split('\n')
        m = re.fullmatch(r'(\d+) failure\(s\)', lines[-1]) if lines else None
        if m:
            failed += int(m.group(1)); lines = lines[:-1]
        else:                           # it stopped early (an exception): show why
            failed += 1; print(f'[{fw}] run ended without a summary (exit {proc.returncode})')
        print('\n'.join(l for l in lines if l.strip()), flush=True)
    print(f'\n{failed} failure(s)')
    return 1 if failed else 0

if __name__ == '__main__':
    sys.exit(main())
