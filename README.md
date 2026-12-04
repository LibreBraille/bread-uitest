# bread-uitest

UI tests for the Bread SDK's **bread-app-runtime** on real NLS eReader / Braille Reader
firmware, without a device. The firmware's own services and UI libraries run under
**qemu user-mode emulation** in a chroot of a decrypted root filesystem. Tests send
keys the way the firmware's input service does, and read the braille display back as
text.

This is not a full-system simulator: there is no emulated board, kernel or boot. Only
the userland pieces the UI needs run, on the host kernel. That makes it quick to set
up, but anything that depends on hardware or on the firmware's kernel is out of scope.

Tested with firmware 3.1.0 and 3.0.1 (NLS eReader) and 2.6.0 (Braille Reader) on an aarch64
Linux host. x86_64 hosts should work (the toolchain script handles both), but haven't
been tried yet.

## Requirements

- Linux on aarch64 or x86_64, with sudo
- `qemu-user-static` (provides `qemu-arm-static`), `util-linux`, `python3`, `curl`, `xz`
- The host's D-Bus development headers (`libdbus-1-dev` on Debian/Ubuntu, `dbus` on Arch)
- `gdb` with ARM support, only for debugging firmware services
- A checkout of [**bread-sdk**](https://github.com/LibreBraille/bread-sdk) (the runtime under
  test) and one of [**Leaven**](https://github.com/LibreBraille/leaven), formerly Cellshock
  (its activation coordinator, `bread-boot`)
- The decrypted root filesystem image (`rootfs.ext2`) of each firmware to test, made
  with your own tools. Nothing from the firmware is distributed here.
- Optional: SSH root access to a device, to copy its EEPROM (see below)

## Setup

```sh
cp local.conf.example local.conf               # set LEAVEN, BREAD_SDK (and EEPROM, if any)
scripts/fetch-toolchain.sh                     # Arm GCC 10.3, checksum-verified
scripts/register-binfmt.sh                     # run ARM binaries with qemu-arm-static
scripts/dump-eeprom.sh root@DEVICE             # optional: work/eeprom.bin
scripts/fetch-nls-speech.sh root@DEVICE        # optional: nls-speech's adapter, for its scenario
scripts/setup-chroot.sh 3.1.0 /path/to/3.1.0/rootfs.ext2
scripts/setup-chroot.sh 3.0.1 /path/to/3.0.1/rootfs.ext2
scripts/setup-chroot.sh 2.6.0 /path/to/2.6.0/rootfs.ext2
```

`setup-chroot.sh` extracts the image to `work/chroot/VERSION`. It then installs
`qemu-arm-static` and Leaven's `bread-boot` with a test activation latch, and builds
and stages the binaries below. Finally it starts the services once, so they create
their user profile, and selects computer braille so the display decodes to plain text.
It leaves nothing mounted.

After changing the runtime or anything in `src/`, run `./build.sh`.

## Running tests

```sh
./uitest.py                          # every scenario, every configured firmware
./uitest.py --fw 2.6.0 --scenario live
./uitest.py --probe next --rows      # press one key; show the display before and after
./uitest.py --list
./uitest.py --serial                 # the firmwares one after the other
UITEST_STEP_TIMES=1 ./uitest.py --fw 2.6.0 --scenario keys   # each step's start time too
```

Output is one PASS/FAIL line per step; the exit status is non-zero on any failure. The
firmwares run at the same time, each in its own run of `uitest.py` (their chroots, buses and
services are separate), and their results print one firmware after the other. Within a
firmware, scenarios that run as the same device model run together, since a model change
restarts the services. Each firmware ends with a TIME line: its total and its slowest
scenarios. The whole suite takes about 9 minutes.

| Scenario | Covers |
|---|---|
| `toggle` | toggle row: activation flips state, label follows, activation reported |
| `rows` | navigation between action rows and a toggle; activating each |
| `live` | updates to a visible screen: relabel focused / other row, app-set toggle, toggle added at runtime, full row rebuild |
| `text` | text field: edit, type, commit (value reported), cancel restores, app-set value, set while editing (runtime 0.3-7), numbers-only rejection |
| `choice` | choice row: the firmware's selection list, choosing (index reported), closing unchanged, app-set selection, cursor moves, a row rebuild while its list is open |
| `menu` | the context-menu key on a list (the focused row reported, an action row or a widget, or none on an empty list), answered with an askChoice menu; not on dialogs, nor while editing a field |
| `focus` | row focus events (moves, first-letter navigation, a container becoming current) and rows inserted or removed around the cursor, which stays on its row |
| `status` | status rows: shown and spoken, nothing on Enter, announced updates spoken every time on a focused row, quiet ones silent |
| `status-diff` | 3.1.0 and 3.0.1 only: `DiffPrompt` status rows speak and show only the words from the first change |
| `document` | the firmware's document reader over the whole text: paragraph moves (also the thumb keys), top and bottom of file and cursor top and bottom, Exit to the parent, text set only while hidden |
| `document-speech` | a document as a model with text-to-speech: the paragraph spoken when shown and after each paragraph move (once), word moves, the editor's translated end-of-text message |
| `value` | the firmware's value dialog: opens editing (typing replaces the value), Enter or the confirm row answers 1, Exit or the cancel row 0 and puts the confirmed value back, numbers only |
| `form` | the firmware's form: the app's widgets then its confirm and cancel rows, opening on its first field, commits moving on, answers (once), widgets only |
| `form-live` | a form worked live: each commit, flip and choice reported as made, focus reported, values and status rows set while it shows, a widget appended, keys it takes, the menu key (runtime 0.3-7); no action rows or relabelling; a fresh form taking its place on the same field |
| `form-reshape` | a form changed in place (runtime 0.3-7): a line set while it is edited, widgets removed and moved with the cursor kept, the cursor on its confirm and cancel rows, the field being edited removed |
| `progress` | a progress row (the firmware's LoadingPrompt) in a list: its percentage and step update, it does not take Enter |
| `editor` | the firmware's full-screen multi-line editor: opens editing, Enter inserts a line break, Exit reads the text and closes to the parent, text survives hide/show |
| `text-arrows` | a device without a braille keyboard (keyboard type 3): text fields are the firmware's arrow-key input, so braille typing leaves them unchanged |
| `wait` | the firmware's wait screen: its message with the waiting animation, spoken when shown, on Enter and when replaced; closed by the app (nothing reported) or by Exit; the percentage and current-step flags; a toast reaching the notification centre |
| `translate` | firmware message ids looked up for braille and for speech (`br_tts`'s spoken wording), other text and unknown ids unchanged |
| `sdk-text` | every `BREAD_TEXT_*` id in the Bread SDK translates (one command for all of them) |
| `containers` | containers as the firmware has them: one with a parent closed to it by the firmware on Exit (after Exit cancels an edit) and shown again, an askChoice dialog over it, destroy rules, `EXIT` from containers without a parent (the root too) |
| `dialogs` | the firmware's dialogs without blocking: messages (dismissed by a key, timed out, shown again, with an error beep), askChoice (answered, cancelled), questions (confirmed, cancelled with Exit and with the cancel row), the firmware's message ids translated in an app's labels |
| `sdk` | the Bread SDK (`app.h`) with a widget root: its screen stack over firmware containers (pushed lists and dialogs popped when the firmware closes or answers them, manual back, pop), events, a clean close |
| `sdk-wait` | the SDK's wait screen (progress, step, message, popped by the app, closed by Exit) and a toast that flushes the app's earlier ones, as a model with text-to-speech |
| `sdk-installlog` | the install/log pattern (a progress row pinned above a live log): a live update — advancing the progress, appending a line, dropping the oldest — never moves the reader's cursor or interrupts, the progress reads on demand, and destroying the screen stops the animation cleanly, as a model with text-to-speech |
| `sdk-longlist` | a 3000-row list (past the runtime's old 512-row limit): accepted, an insert into it, first-letter navigation deep into it; a list past the 16384-row ceiling refused |
| `sdk-fields` | inline text fields and an action row built as the package manager builds a text-field page: edited in place (Enter keeps the text and moves on, Exit drops the edit), the committed value read by the app |
| `sdk-surface` | a surface screen pushed over a widget root: the app draws it, takes its keys (commands, typed text), adds dots with the frame's overlay; Exit closes it, or is the app's with `BRT_CAN_BACK` |
| `sdk-surface-root` | a surface root as Braille Shell's: drawn, takes keys, keeps Exit, drawn again after a message over it, and a surface pushed over it |
| `sdk-speak` | `bread_app_speak` from any screen and a surface's frame speech, as a model with text-to-speech |
| `speech` | what every widget, screen and dialog says, and `brt_speak`, as a model with text-to-speech |
| `nls-speech` | what an NLS eReader with Openbread's `nls-speech` says, with the real adapter preloaded; 3.1.0 and 3.0.1 only, and only after `scripts/fetch-nls-speech.sh` |
| `firmware-settings` | the firmware's own Settings app (see Firmware apps) as a model with text-to-speech: each row said as it is reached, the Speech page; 3.1.0 only |
| `firmware-nls-speech` | the firmware's Settings app on the NLS eReader with nls-speech's adapter: its rows said; 3.1.0 and 3.0.1 only, and only after `scripts/fetch-nls-speech.sh` |
| `silence` | a stock NLS eReader (no `nls-speech`): the UI and `brt_speak` stay silent; 3.1.0 and 3.0.1 only |
| `lifecycle` | Home and then app close with a question over a message over a list whose choice row's firmware list is open |
| `poll-wait` | the harness waiting until something happens (runtime 0.3-7, `brt_poll_fds`): idle it hardly wakes; a key, a message's timeout and a question answered each wake it; stress between waits |
| `stress` | 30 s of continuous relabels and rebuilds (actions, toggle, text field, choice) with messages and questions pushed over them, under constant key injection |

### Writing scenarios

Scenarios are lists of steps in `uitest.py`. A scenario with `firmware_app='SystemSettings'`
(and optionally `setup`, a shell command run in its namespace first) starts that firmware app
instead of a test app, and its keys go to it (see Firmware apps); the steps that read the
display and the speech work the same.

| Step | Meaning |
|---|---|
| `('display', text)` | the display shows `text` (or one of a list) within 10 s |
| `('stable', text)` | the display stays exactly `text` for 3 s |
| `('press', key)` | send a key (table below) |
| `('cmd', line)` | send a live-update command to the test app; it must succeed |
| `('state', 0/1)` or `('state', (id, 0/1))` | a toggle (default id 10) reached that state |
| `('activated', id)` | `brt_poll` reported that row |
| `('type', text)` | type text in computer braille |
| `('text', (id, value))` | a text field committed `value` (logged when its row is reported) |
| `('choice', (id, index))` | a choice reported option `index` |
| `('reject', line)` | a live-update command that must fail |
| `('noreport', seconds)` | no row reported for that long |
| `('sleep', seconds)` | wait |
| `('display_late', (text, seconds))` | `display` with a longer timeout |
| `('event', 'KIND S ...')` | a runtime event: `activated S ROW`, `back S`, `closed S REASON`, `answered S ROW VALUE` |
| `('exited', None)` | the test app closed the runtime and exited without a fault |
| `('top', screen)` | the SDK test app's screen stack has this screen on top |
| `('notified', text)` | the notification centre showed a notification with this text (a toast) |
| `('logged', text)` | the test app logged a line containing TEXT since the last action |
| `('noevent', seconds)` | no runtime event for this long |
| `('translated', (speech, id, text))` | `translate SPEECH ID` gives TEXT |
| `('translates', id)` | `translate 0 ID` gives a translation (not the id itself) |
| scenario `firmwares={...}` | run only on these firmware versions (others report SKIPPED) |
| `('pause', None)` | send the app baker's `onPause`, as when focus moves to the menu (there is no menu app here, so a close that goes Home first waits for it) |
| `('said', text)` / `('said', [texts])` | spoken since the last action: a phrase containing `text` (a list: one per item, in order) |
| `('said_exactly', [texts])` | exactly these phrases, and nothing more |
| `('silent', seconds)` | nothing spoken for that long |
| `('gap', (text, note))` | a known gap: `text` should be spoken but isn't yet. It passes either way, and the detail says whether the gap is still there |
| `('stress', seconds)` | continuous updates under key injection; the app must survive |

The test app (`src/harness.cpp`, on the runtime's `brt_*` API) starts with rows 1 "First
action" and 2 "Second action" plus toggle 10 "Test toggle" (or only the toggle). It reads
commands from `/tmp/bread-harness.cmd` in the chroot, on its own thread as the runtime
requires. Widget commands act on the container chosen with `use` (the root, 0, by default):

```
use ID                          the container later widget commands act on
insert INDEX ID TEXT            brt_insert_row
status ID FLAGS TEXT            brt_add_status (FLAGS 1: diff, 3.1.0)
setstatus ID ANNOUNCE TEXT      brt_set_status
remove INDEX                    brt_remove_row
label ROW TEXT                  brt_set_label
rows ID=TEXT;ID=TEXT...         brt_set_rows
toggle ID INITIAL LABEL|ON|OFF  brt_add_toggle
set ID STATE                    brt_set_toggle
cursor INDEX                    brt_set_cursor
text ID FLAGS LABEL|INITIAL     brt_add_text (FLAGS 1 silent, 2 numbers only)
settext ID VALUE                brt_set_text
choice ID INITIAL LABEL|OPT|... brt_add_choice
setchoice ID INDEX              brt_set_choice
container ID PARENT NAME        brt_create_container (PARENT: an id, or - for none)
message ID PARENT TIMEOUT FEEDBACK TEXT        brt_create_message
question ID PARENT FEEDBACK QUESTION|YES|NO    brt_create_question
askchoice ID PARENT INITIAL NAME|ID=LABEL;...  brt_create_ask_choice
document ID PARENT NAME|TEXT    brt_create_document (\\n in TEXT: a line break)
setdocument ID TEXT             brt_set_document
wait ID PARENT FLAGS TEXT       brt_create_wait (FLAGS 1: percentage, 2: current step)
setwait ID TEXT                 brt_set_wait
progress ID DONE TOTAL          brt_set_progress
step ID TEXT                    brt_set_step
close ID                        brt_close_container
value ID PARENT FLAGS LABEL|INITIAL|CONFIRM|CANCEL   brt_create_value
valuetext ID                    brt_value_text (logs "value ID: 'TEXT'")
form ID PARENT TITLE|CONFIRM|CANCEL                 brt_create_form (then use ID to add widgets)
editor ID PARENT LABEL|INITIAL                      brt_create_editor (\n in INITIAL: a line break)
editortext ID                                       brt_editor_text (logs "editor ID: 'TEXT'")
progressrow ID FLAGS LABEL                           brt_add_progress (FLAGS 1 percent, 2 step)
updateprogress ID DONE TOTAL [STEP]                 brt_update_progress
toast FEEDBACK FLAGS TEXT       brt_toast
translate SPEECH ID             brt_translate (logs "translated ID: 'TEXT'")
show ID                         brt_show_container
destroy ID                      brt_destroy_container
speak TEXT                      brt_speak
home                            brt_home
quit                            brt_close and exit
stress SECONDS                  relabel every poll, rebuild rows (and widgets) every 10th,
                                show messages and questions (creating and destroying them)
```

The test app polls with `brt_poll_event` and logs every event. When a text field or
choice is reported, it also logs the committed value or selected index. It destroys
dialogs numbered 100 and up (the stress dialogs) once they close.

Scenarios marked `app='sdk'` run `bread-sdk-harness` instead (`src/sdk-harness.c`), on the
Bread SDK (`app.h`) with a widget root and the root rows 1 and 2 (with `surface_root=True`, a
surface root drawing `root` instead). Its commands use the SDK's screens:

```
rows SCREEN ID=TEXT;...                    bread_app_rows
insert SCREEN INDEX ID TEXT                bread_app_insert_row
remove SCREEN INDEX                        bread_app_remove_row
text SCREEN ID FLAGS LABEL|INITIAL         bread_app_add_text
textvalue SCREEN ID                        bread_app_text_value (logged)
manyrows SCREEN COUNT LAST                 bread_app_rows with COUNT rows, all "Apple" but the last
push SCREEN FLAGS                          bread_app_push (FLAGS 1: manual back)
message SCREEN TIMEOUT FEEDBACK TEXT       bread_app_message
ask SCREEN FEEDBACK QUESTION|YES|NO        bread_app_ask
askchoice SCREEN INITIAL ID=LABEL;...      bread_app_ask_choice
pop SCREEN                                 bread_app_pop
status SCREEN ID FLAGS TEXT                bread_app_add_status
setstatus SCREEN ID ANNOUNCE TEXT          bread_app_set_status
document SCREEN TEXT                       bread_app_document
wait SCREEN FLAGS TEXT                     bread_app_wait
setwait / step SCREEN TEXT                 bread_app_set_wait / bread_app_step
progress SCREEN DONE TOTAL                 bread_app_progress
toast FEEDBACK FLAGS TEXT                  bread_app_toast
value SCREEN FLAGS LABEL|INITIAL|CONFIRM|CANCEL  bread_app_value (an answer logs its text)
form SCREEN TITLE|CONFIRM|CANCEL           bread_app_form
editor SCREEN LABEL|INITIAL                bread_app_editor (its text logged when closed)
progressrow SCREEN ID FLAGS LABEL          bread_app_add_progress
updateprogress SCREEN ID DONE TOTAL        bread_app_update_progress
translate SPEECH ID                        bread_app_translate
surface SCREEN FLAGS                       bread_app_push_surface (FLAGS: BrtSurfaceFlags)
frame TEXT                                 the text drawn on the top surface (computer braille),
                                           presented again after every poll
dots CELL MASK / nodots                    set a cell of the frame's dot overlay / clear it
speak TEXT                                 bread_app_speak
state                                      bread_app_state (logged)
quit                                       close and exit
```

It logs events in the same lines (`back` for the SDK's back event), `*** top S ***`
whenever the top of its stack changes, and a surface's keys as `input command N`,
`input text CHAR` or `input route CELL`.

Text fields display as `Label ⣏value ⣹`. Dots 1-2-3-4-7-8 and 1-4-5-6-7-8 are the
firmware's field delimiters. A lone dot 8 (`⢀`) is the editing cursor, and dots 7-8 under
letters mark selected text. Entering edit mode selects the whole value, so typing
replaces it.

## How it works

- **Services** (`chroot/services.sh`): the system D-Bus, `baker` (app registration and
  focus), `BrailleTranslator`, `PowerManagerService` and `notificationCenter`
  (`com.humanware.app.notification`, which shows toasts over the current app; its own
  display and speech are not captured, so tests read its log). 2.6's power manager crashes
  here, and its notification centre then waits 30 s for it at start-up, dropping what arrives
  meanwhile: the script waits that out, and `uitest.py` waits for the script to finish
  (`/tmp/services-ready`). Braille Reader 2.6's notification centre also did not get past
  its start-up here as the NLS eReader (a model 2.6 does not support), which is one reason
  2.6 always runs as the Chameleon (see EEPROM). Also `audiostub`, a stand-in for
  `com.humanware.service.audioserver`: the UI's refresh path asks it `hasActiveOutput`
  and `isStreaming` and gives up drawing if nobody answers. It is also the speech log
  (below). NLS eReader 3.0.1 has no audio server (nor a D-Bus policy for one) and its UI never
  calls it, so there `audiostub` cannot take the name and nothing waits for it. The script also copies the English message catalogs to `/tmp/localization`, where
  the UI's gettext domain `br` is bound (on the device a boot service does this), so the
  toolkit's own messages are translated rather than said as ids such as `Mess_EndOfFile`.
- **Braille output**: the firmware writes raw cells (one byte per cell, bit n = dot n+1)
  to `/dev/brailledisplay`. There it is a FIFO, which a reader appends to the capture file
  in the order frames arrive, and `braille_decode.py` turns cells back into text using the
  firmware's own liblouis computer-braille table; the last 20 bytes are the current display.
  (A plain file bound there would not do once an SDK surface also draws: each writer opens it
  without `O_APPEND` and writes at its own offset, so the newest frame need not be last.)
- **Keys**: under qemu-user, 32-bit ARM programs can't read the host's evdev devices (the
  event struct differs in size), so `baker` never sees a keyboard. Keys are injected
  directly as the D-Bus calls `baker` would make (`src/injectseq.c`). `uitest.py` keeps one
  `injectseq --serve` running in the chroot and sends it each key sequence through a FIFO
  (`/tmp/inject.fifo`; it acknowledges in `/tmp/inject.ack`), rather than starting sudo, a
  namespace and a qemu process per press. Logs are read directly (the firmware's and the
  test apps' are world-readable), and the test apps make their command file writable.

### Keys

`onKeyEvent(y type, y state, y modifier, u code, y keyboardSource)` on
`/key_event` (`hwcommon.key_event`), braille keyboard source 1, state 1/0 = down/up.
Raw keys are `type 0` with the evdev code: dots 1–8 = 497–504, Space = 505. A Space chord
then arrives as `type 2`, state 255, code `0xF800 | dot bits` (dot n = bit n−1). Keymap
"DotsN" names count Space as dot 9, so Enter is Dots89.

| Name | Chord | Firmware command |
|---|---|---|
| `enter` | Space+dot8 | Enter / Confirm (activates) |
| `next` | Space+dot4 | NextLine |
| `prev` | Space+dot1 | PrevLine |
| `exit` | Space+dots1-5 (Space+E) | Exit: cancels an edit, closes a choice list; nothing on the app's own list |
| `thumb-next`, `thumb-prev` | the Next / Previous thumb keys (raw 611 / 610, from the device capture) | NextLine / PrevLine; a document's paragraph moves |
| `menu-key` | the device's context-menu key: Space+H as the NLS eReader (where Space+M is the main menu), Space+M as other models | ContextualMenu in the toolkit's BaseBookshelf context |

Typed characters (`('type', text)`) are sent the way the device sends them: the dot keys
down and up, then `type 1`, state 1, with the Unicode braille pattern `0x2800 | dots` as
the code.

`space+dotsNNN` builds any other Space chord.

### Speech

`audiostub` reports an active audio output and empty playback queues, signals each speech
request done 400 ms later (`queueDoneEvent`, as the real server does once it has played), and logs every
phrase the UI sends it to `/tmp/audiostub.log` as `[TTS] member: "text"`:

- 2.6.0 speaks with `playTTS`, `playBatchTTS` and `playBatchTTSWithMixedSpelling`.
- 3.1.0 speaks with `playMixed`. Its byte array is a series of records (text, audio file
  with fallback text, stream), and the stand-in logs the text of each.
- `playFile` sounds are logged with their fallback text.
- Engine tags such as `\pau=300\` are removed.
- Before a call's `[TTS]` lines, and for the other audio calls (`stopQueue`, `queueIsEmpty`,
  `switchVoice`, ...), a `[CALL] member prio=P flush=F` line gives its priority and interrupt
  flag; a capture datagram gets `[CALL] capture kind=K flags=F`.
- `createTtsBufferConnection`, `createPcmBufferConnection` and `createConnection` are answered
  with the name they were given (no shared memory is created; see Firmware apps).

**The device model decides whether stock firmware speaks.** On both firmwares
`Capabilities::hasTTSAvailable()` is "model is not 5". The NLS eReader (model 5) is the one
model the firmware treats as having no text-to-speech. On a stock eReader, `Displayer`
never enables speech and the UI stays silent; that is what the `silence` scenario checks.
Openbread's `nls-speech` package adds speech to the eReader. `bread-app-run` preloads its
adapter into Bread apps. The adapter hooks the firmware's speech points (`Prompt`,
`MultipleValuePrompt`, `EditPrompt` keystrokes, `Displayer`), and sends what the UI says as
datagrams to `/run/nls-audio/capture.sock`. The nls-audio worker then voices it with eSpeak
or another synthesizer over ALSA.

`audiostub` stands in for that worker too. It listens on the socket and logs each
datagram's text as `[TTS] capture: "text"`. A datagram is `NLA1`, a 4-byte kind, the
sender's 4-byte process ID, and the text.

The `nls-speech` scenario runs as the eReader (model 5) with the real adapter preloaded.
The adapter is an Openbread binary, so it isn't distributed here:
`scripts/fetch-nls-speech.sh root@DEVICE` copies it from an eReader that has the package
into `work/nls-speech/`, checked against the package's checksums. Without it, the scenario
is skipped.

Adapter 0.6-4 says the same as the firmware path except that toggles and text fields say
only their label. Those steps are `gap` steps until nls-speech is fixed.

Scenarios marked `speaks=True` run as an APH Chameleon 20 (model 1, also 20 cells), a
model with stock speech. On 2.6.0 every scenario does: Braille Reader 2.6 never runs on an
NLS eReader, so only 3.1.0 and 3.0.1 run the others as the configured EEPROM's model. 3.0.1 has
no text-to-speech at all, so they skip there (`nls-speech` still runs: its adapter speaks). They use `work/eeprom-model1.bin`, a copy of the configured EEPROM
with only byte 7 changed, kept under the ignored `work/` like the original. The services
restart whenever the model, or the `audiostub` build, changes. Speech scenarios need a configured EEPROM; without
one they are skipped. A scenario can also set `keyboard=N`, the EEPROM's keyboard type (byte 6:
1 braille, 3 arrow keys, 4 multitap), to run as a device without a braille keyboard; its copy is
`work/eeprom-modelM-keyboardN.bin`.

### Isolation

Every program in a chroot runs through `bread-ns.sh`, in private mount and network
namespaces with read-only `/proc` and `/sys` and a private `/dev`. The firmware services
run as root and expect to control power, LEDs and the like, so they must not see the
host's writable `/sys` or `/proc`, or its input devices. Nothing they do persists or
reaches the host. Don't bind-mount host `/dev`, `/proc` or `/sys` into a chroot by hand.
If an old chroot has such mounts, make them private (`mount --make-rprivate`) before
unmounting: a shared `/dev/pts` underneath would otherwise propagate the unmount to the
host.

### EEPROM

The power service and the device-model lookup read the EEPROM
(`/sys/bus/nvmem/devices/0-00500/nvmem`; 128 bytes, magic `0xBEADCAFE`).
`scripts/dump-eeprom.sh` copies one from a device into `work/eeprom.bin`. It contains the
device's serial number: keep it out of git (it is under `work/`). The model is byte 7: an
NLS eReader's image (model 5, "NLS eReader Humanware") works on both 3.1.0 and 2.6.0.

The model also decides whether the UI speaks (see Speech below).

- **Real image**: everything works and the power service stays up (on 3.1.0).
- **None**: still works; the firmware falls back to its default model, and the power
  service crashes, which the UI doesn't need.
- **Never a zeroed one**: it parses as "Unknown Model", which has no braille display, so
  nothing is ever drawn.

## Firmware apps

The firmware's own apps (`SystemSettings`, `appmenu`, `filemanager`, `bookreader`, ...) run
here too, for comparing what the firmware says with what a speech package says. A **walk**
(`WALKS` in `uitest.py`) names an app and a list of steps (key names, `('type', text)`,
`('sleep', s)`), and optionally a `setup` shell command run first in the app's namespace (each
namespace has its own empty `/mnt/user`, so files the app should see are made there):

```sh
./uitest.py --fw 3.1.0 --record settings-speech --model 1       # the firmware's own speech
./uitest.py --fw 3.1.0,3.0.1 --record filemanager-edit --nls-speech   # with nls-speech's adapter
```

`--record` prints and writes a transcript to `work/out/walk-WALK-FW-VARIANT.txt`. For the start
and each step it gives the display once the UI has settled, then every audio call in order:

```
3 space+dots1345: display 'new folder ⣏⢀⣹'
  call playMixed prio=3 flush=1
  say  playMixed 'new folder'
```

`call` lines carry the call's priority and interrupt flag (`flush=0` is queued after what is
being said), or, for nls-speech, the capture datagram's kind and flags. Without `--model`, a
walk runs as the configured EEPROM's model (2.6.0: the Chameleon). Model 1 speaks with the
firmware's own text-to-speech; model 5 is the NLS eReader, which is silent unless
`--nls-speech` preloads the adapter (from `scripts/fetch-nls-speech.sh`).

`--nls-stack DIR` runs the whole speech stack from packages instead: DIR holds the
`nls-audio` and `nls-speech` `.ipk` files. Both adapters are preloaded into the services and
the app as nls-audio's S62apps wrapper does, the packages' keymap additions are applied to the
chroot's keymaps (stock copies kept as `.stock`), and the real nls-audio worker runs on
`/run/nls-worker/capture.sock`, with nls-speech's `normalize` as its synthesizer. Its phrases
appear as `say  worker '...'` lines, and a phrase cut off by another as `say  cut '...'`. To try another build
of the adapter, set `UITEST_STACK_ADAPTER` to its path.

```sh
./uitest.py --fw 3.1.0 --model 5 --record bookreader-aloud --nls-stack DIR
```

The book walks delete the test book's saved position first, so each run starts at the top.

How an app is run (`Sim.start_firmware_app`):

- It starts in the foreground, without `DAEMONIZE_APPS` (an app takes it as set whatever its
  value): `bread-ns.sh` keeps the braille capture's reader only while its command runs, and an
  app that forked away from it dies writing to the display. With `--nls-speech` it gets the
  adapter in `LD_PRELOAD` and the capture variables, as nls-audio's S62apps wrapper sets them.
- Once it registers with baker (`Registered app NAME from :1.N` in baker's log), baker gives it
  the focus (`requestFocusChange` on `/activity_mngr`, with its app id), so that it draws and
  speaks as on the device. Keys go straight to its bus name (`to=:1.N`).
- Registering the main menu makes baker start the terminal, the book reader and NFB NewsLine in
  the background; the main menu's id is the one whose focus change reaches it. The firmware's
  terminal takes `com.humanware.app.terminal`, the test apps' name, so after a walk every
  firmware app in the chroot is stopped. baker restarts an app that leaves without closing, so
  they are killed until they stay gone.

What runs:

| App | 3.1.0 | 3.0.1 | 2.6.0 |
|---|---|---|---|
| `SystemSettings`, `appmenu`, `filemanager` | yes | yes | yes |
| `bookreader` as a speaking model | no | (no speech) | no |
| `bookreader` as the NLS eReader | yes | yes | n/a |

A speaking firmware's book reader sets up read-aloud when it starts: it asks the audio server
for a TTS buffer connection and maps the shared memory the server creates for it (a Boost
interprocess segment). `audiostub` answers with a name but creates no segment, so the book
reader crashes in `TextPlaybackManager::initialize`. As the NLS eReader (no text-to-speech) it
does not, so its document speech with nls-speech can be recorded; the `document-speech`
scenario has the firmware's own speech for a document.

## Firmware message ids

The firmware translates any label that is one of its message ids (`Mess_Confirm` is "ok"
in English), for apps too. `scripts/message-ids.py` reads the catalogs from a chroot or,
read-only over SSH, from a device:

```sh
scripts/message-ids.py list --fw 2.6.0                  # every id, braille text, spoken text
scripts/message-ids.py list --device root@HOST --lang en
scripts/message-ids.py check Mess_Confirm Mess_Done     # in which firmwares, and the English
scripts/message-ids.py sdk                              # the BREAD_TEXT_* block for app.h
```

The ids differ between firmware versions (3.1.0 has about 2070, 2.6.0 about 1960), and most
belong to the firmware's own apps. The Bread SDK carries only a few dozen general ones
(`SDK_IDS` in the script), each checked to be in both firmwares with the same English;
the `sdk-text` scenario checks that each one translates.

## Debugging a firmware service

```sh
./bread-ns.sh --host-net --eeprom work/eeprom.bin --capture work/out/debug.bin \
    work/chroot/2.6.0 --shell '/debug-services.sh PowerManagerService 1234' &
scripts/gdb-attach.sh work/chroot/2.6.0 1234
```

The named service runs in the foreground under qemu's gdbstub, and the attach script
stops at its first SIGSEGV. The firmware's own crash handler prints a "backtrace" whose
first frame is the handler itself, so catch the signal in gdb instead.

## Known firmware and emulation quirks

- `dbus-daemon --fork` dies under qemu-user; `services.sh` runs it with `--nofork` under
  `setsid`.
- 2.6.0 `PowerManagerService` segfaults whenever a D-Bus client disconnects. Its
  client-cleanup handler (`onNameOwnerChanged`) dereferences an optional member (`+0x164`)
  without the null check every other use of it has. That's a firmware bug, and it doesn't
  matter here.
- The firmware logger and the test app share stderr and can interleave mid-line, so
  `uitest.py` tracks log positions by character offset.
- `build.sh` stages binaries by copy-then-rename: overwriting a running binary in place
  corrupts its mapped code.

## Layout

| Path | What |
|---|---|
| `uitest.py` | test driver |
| `bread-ns.sh` | isolated runner for anything inside a chroot |
| `build.sh` | builds `src/` and stages it into the chroots |
| `braille_decode.py` | braille cells to text |
| `src/harness.cpp` | test app on the runtime |
| `src/sdk-harness.c` | test app on the Bread SDK (`app.h`) |
| `src/audiostub.c`, `src/injectseq.c`, `src/injectsweep.c` | audio stand-in, key injection, key-code sweeps |
| `src/include/dbus/dbus-arch-deps.h` | 32-bit ARM D-Bus type definitions |
| `chroot/` | scripts that run inside the chroot |
| `scripts/` | setup, toolchain, binfmt, EEPROM, gdb helpers, firmware message ids |
| `work/` | gitignored: toolchain, chroots, EEPROM, outputs |

## License

MIT, like Leaven and the Bread SDK. See [LICENSE](LICENSE).
