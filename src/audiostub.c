/* Stand-in for com.humanware.service.audioserver, and the speech log for the UI tests.
 *
 * It reports an active audio output (a device with its speaker on) and empty playback queues,
 * answers the other state queries with false so braille rendering proceeds, and logs every
 * phrase the UI asks it to speak to stderr as
 *     [TTS] member: "text"
 * Firmware 2.6 speaks with playTTS (isbiis: text is the first string) and playBatchTTS /
 * playBatchTTSWithMixedSpelling (an array of strings). 3.1 speaks with playMixed (iayb): the
 * byte array is a sequence of records, each a type byte then fields, where a string is a
 * little-endian u32 length and that many UTF-8 bytes:
 *     0 TTS     string text, u32 voice, i32 flags
 *     1 audio   string file, string fallback text, u32 flags
 *     2 stream  string url, string alternative text, u32 voice
 * A phrase sent with the interrupt flag clear (the boolean argument: queued after what is being
 * said) is logged with the member "queued" instead. Text can carry engine tags such as \pau=300\,
 * which are removed. playFile (issbi) logs its
 * fallback text, after a line [SOUND] file; playBeep (i) logs [SOUND] beep N. Each of these "plays" for 400 ms: then the queueDoneEvent(i priority) signal
 * follows, as the real server sends when a priority's queue has drained (what waits for speech to
 * finish, such as DiffPrompt's completed-callback thread, needs it, and starts waiting only after
 * asking to speak). Set AUDIOSTUB_TRACE to also log
 * every call. All other methods: empty reply.
 *
 * It also stands in for Cellshock's nls-audio worker: nls-speech's adapter, preloaded into an
 * app, sends what the UI says as datagrams to /run/nls-audio/capture.sock
 * (NLS_AUDIO_CAPTURE_SOCKET), and the worker voices them with a synthesizer over ALSA. A
 * datagram (adapter 0.6-4) is "NLA1", a 4-byte kind (8 a row, 7 deleted text, 01 02 a phrase),
 * the sender's 4-byte process ID, then the text. Each is logged like the D-Bus speech, as
 *     [TTS] captureK: "text"
 * with K the datagram's kind (its first byte),
 * and anything else as [CAPTURE] payload, with bytes outside printable ASCII written as \xNN. */
#include <dbus/dbus.h>
#include <pthread.h>
#include <stdint.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
/* queueDoneEvent signals to send once their speech has "played" (main loop only). */
static struct { double due; dbus_int32_t priority; } done_queue[64];
static int done_count;
static double now_ms(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1e3 + t.tv_nsec / 1e6; }
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
static const char *TRUE_ANSWERS[] = {"hasActiveOutput", "queueIsEmpty", 0};
static const char *FALSE_ANSWERS[] = {"isStreaming", "isRecording", "isHeadsetUsed", "isUsingBluetoothAudio", 0};
static int listed(const char **list, const char *m) {
    for (int i = 0; list[i]; i++) if (!strcmp(m, list[i])) return 1;
    return 0;
}
/* One line per phrase: tags dropped, line breaks folded into spaces. */
static void say(const char *member, const char *text, size_t length) {
    char out[2048]; size_t n = 0; int tag = 0;
    for (size_t i = 0; i < length && n + 1 < sizeof out; i++) {
        char c = text[i];
        if (c == '\\') { tag = !tag; continue; }
        if (tag) continue;
        out[n++] = (c == '\n' || c == '\r') ? ' ' : c;
    }
    out[n] = 0;
    if (n) { fprintf(stderr, "[TTS] %s: \"%s\"\n", member, out); fflush(stderr); }
}
static int take_u32(const unsigned char *p, size_t size, size_t *at, uint32_t *v) {
    if (*at + 4 > size) return 0;
    *v = p[*at] | p[*at + 1] << 8 | p[*at + 2] << 16 | (uint32_t)p[*at + 3] << 24;
    *at += 4; return 1;
}
static int take_str(const unsigned char *p, size_t size, size_t *at, const char **s, uint32_t *len) {
    if (!take_u32(p, size, at, len) || *at + *len > size) return 0;
    *s = (const char *)p + *at; *at += *len; return 1;
}
static const char *mixed_member = "playMixed";
static void mixed(const unsigned char *p, size_t size) {
    size_t at = 0;
    while (at < size) {
        unsigned type = p[at++]; const char *a, *b; uint32_t la, lb, x;
        if (type == 0) {
            if (!take_str(p, size, &at, &a, &la) || !take_u32(p, size, &at, &x) || !take_u32(p, size, &at, &x)) break;
            say(mixed_member, a, la);
        } else if (type == 1 || type == 2) {
            if (!take_str(p, size, &at, &a, &la) || !take_str(p, size, &at, &b, &lb) || !take_u32(p, size, &at, &x)) break;
            say(mixed_member, b, lb);
        } else {
            fprintf(stderr, "[audiostub] playMixed: unknown record type %u\n", type); break;
        }
    }
}
static void speech(DBusMessage *m, const char *member) {
    DBusMessageIter it; const char *label = member;
    if (!dbus_message_iter_init(m, &it)) return;
    do if (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_BOOLEAN) {
        dbus_bool_t interrupt = TRUE; dbus_message_iter_get_basic(&it, &interrupt);
        if (!interrupt && strcmp(member, "playFile")) label = "queued";
        break;
    } while (dbus_message_iter_next(&it));
    if (!dbus_message_iter_init(m, &it)) return;
    int strings = 0;
    do {
        int t = dbus_message_iter_get_arg_type(&it);
        if (t == DBUS_TYPE_STRING) {
            const char *s; dbus_message_iter_get_basic(&it, &s);
            /* playFile: the first string is the file (logged as [SOUND] file), the second its
             * fallback text. */
            if (strings == 0 && !strcmp(member, "playFile")) { fprintf(stderr, "[SOUND] %s\n", s); fflush(stderr); }
            if (++strings == (strcmp(member, "playFile") ? 1 : 2)) { say(label, s, strlen(s)); return; }
        } else if (t == DBUS_TYPE_ARRAY) {
            DBusMessageIter items; dbus_message_iter_recurse(&it, &items);
            int inner = dbus_message_iter_get_arg_type(&items);
            if (inner == DBUS_TYPE_BYTE && !strcmp(member, "playMixed")) {
                const unsigned char *bytes; int n;
                dbus_message_iter_get_fixed_array(&items, &bytes, &n);
                mixed_member = label; mixed(bytes, (size_t)n); return;
            }
            if (inner == DBUS_TYPE_STRING) {
                do { const char *s; dbus_message_iter_get_basic(&items, &s); say(label, s, strlen(s)); }
                while (dbus_message_iter_next(&items));
                return;
            }
        }
    } while (dbus_message_iter_next(&it));
}
/* [CALL] member prio=P flush=F: the first int32 and the first boolean argument, if any. */
static void call_line(DBusMessage *m, const char *member) {
    char prio[16] = "-", flush[8] = "-"; DBusMessageIter it;
    if (dbus_message_iter_init(m, &it)) do {
        int t = dbus_message_iter_get_arg_type(&it);
        if (t == DBUS_TYPE_INT32 && prio[0] == '-') {
            dbus_int32_t v; dbus_message_iter_get_basic(&it, &v); snprintf(prio, sizeof prio, "%d", (int)v);
        } else if (t == DBUS_TYPE_BOOLEAN && flush[0] == '-') {
            dbus_bool_t v; dbus_message_iter_get_basic(&it, &v); snprintf(flush, sizeof flush, "%d", v ? 1 : 0);
        }
    } while (dbus_message_iter_next(&it));
    flockfile(stderr); fprintf(stderr, "[CALL] %s prio=%s flush=%s\n", member, prio, flush); fflush(stderr); funlockfile(stderr);
}
static DBusHandlerResult handler(DBusConnection *c, DBusMessage *m, void *u) {
    (void)u;
    if (dbus_message_get_type(m) != DBUS_MESSAGE_TYPE_METHOD_CALL) return DBUS_HANDLER_RESULT_NOT_YET_HANDLED;
    const char *member = dbus_message_get_member(m);
    if (getenv("AUDIOSTUB_TRACE")) {
        fprintf(stderr, "[call] %s.%s(%s) from %s\n", dbus_message_get_interface(m) ? dbus_message_get_interface(m) : "",
                member ? member : "", dbus_message_get_signature(m), dbus_message_get_sender(m));
        fflush(stderr);
    }
    if (member && !strcmp(member, "playBeep")) {        /* a tone: [SOUND] beep N */
        dbus_int32_t tone = -1; DBusMessageIter it;
        if (dbus_message_iter_init(m, &it) && dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_INT32)
            dbus_message_iter_get_basic(&it, &tone);
        fprintf(stderr, "[SOUND] beep %d\n", (int)tone); fflush(stderr);
    }
    if (member && strcmp(member, "hasActiveOutput") && strcmp(member, "isStreaming") &&
        strcmp(member, "isRecording") && strcmp(member, "isHeadsetUsed") &&
        strcmp(member, "isUsingBluetoothAudio") && strcmp(member, "Introspect")) call_line(m, member);
    DBusMessage *reply = dbus_message_new_method_return(m);
    if (member && (listed(TRUE_ANSWERS, member) || listed(FALSE_ANSWERS, member))) {
        dbus_bool_t v = listed(TRUE_ANSWERS, member);
        dbus_message_append_args(reply, DBUS_TYPE_BOOLEAN, &v, DBUS_TYPE_INVALID);
    } else if (member && (!strcmp(member, "createTtsBufferConnection") || !strcmp(member, "createPcmBufferConnection") ||
                          !strcmp(member, "createConnection"))) {
        /* The client deserializes a string (the connection's name): answer with the first
         * string it sent, so that an app that sets up read-aloud at start-up (3.1's book reader)
         * starts. No audio is ever read from the connection. */
        const char *name = "stub"; DBusMessageIter it;
        if (dbus_message_iter_init(m, &it)) do if (dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_STRING) {
            dbus_message_iter_get_basic(&it, &name); break;
        } while (dbus_message_iter_next(&it));
        dbus_message_append_args(reply, DBUS_TYPE_STRING, &name, DBUS_TYPE_INVALID);
    } else if (member && (!strcmp(member, "playTTS") || !strcmp(member, "playBatchTTS") ||
                          !strcmp(member, "playBatchTTSWithMixedSpelling") || !strcmp(member, "playMixed") ||
                          !strcmp(member, "playFile") || !strcmp(member, "streamFile"))) {
        speech(m, member);
    }
    if (!dbus_message_get_no_reply(m)) dbus_connection_send(c, reply, 0);
    dbus_message_unref(reply);
    if (member && (!strcmp(member, "playTTS") || !strcmp(member, "playBatchTTS") ||
                   !strcmp(member, "playBatchTTSWithMixedSpelling") || !strcmp(member, "playMixed") ||
                   !strcmp(member, "playFile") || !strcmp(member, "streamFile"))) {
        dbus_int32_t priority = 0;
        DBusMessageIter it;
        if (dbus_message_iter_init(m, &it) && dbus_message_iter_get_arg_type(&it) == DBUS_TYPE_INT32)
            dbus_message_iter_get_basic(&it, &priority);
        if (done_count < 64) { done_queue[done_count].due = now_ms() + 400; done_queue[done_count++].priority = priority; }
    }
    return DBUS_HANDLER_RESULT_HANDLED;
}
static void *capture(void *unused) {
    (void)unused;
    const char *path = getenv("NLS_AUDIO_CAPTURE_SOCKET");
    if (!path || !*path) path = "/run/nls-audio/capture.sock";
    mkdir("/run/nls-audio", 0755);
    int fd = socket(AF_UNIX, SOCK_DGRAM, 0);
    struct sockaddr_un address; memset(&address, 0, sizeof address);
    address.sun_family = AF_UNIX;
    strncpy(address.sun_path, path, sizeof address.sun_path - 1);
    unlink(path);
    if (fd < 0 || bind(fd, (struct sockaddr *)&address, sizeof address) < 0) {
        fprintf(stderr, "[audiostub] capture socket %s unavailable\n", path); fflush(stderr); return 0;
    }
    chmod(path, 0666);
    for (;;) {
        unsigned char packet[8192];
        ssize_t n = recv(fd, packet, sizeof packet, 0);
        if (n < 0) continue;
        if (n >= 12 && !memcmp(packet, "NLA1", 4)) {
            char member[16]; snprintf(member, sizeof member, "capture%u", packet[4]);
            flockfile(stderr); fprintf(stderr, "[CALL] capture kind=%u flags=%u\n", packet[4], packet[5]); say(member, (const char *)packet + 12, (size_t)n - 12); funlockfile(stderr);
            continue;
        }
        char out[4 * sizeof packet + 1]; size_t k = 0;
        for (ssize_t i = 0; i < n; i++) {
            unsigned char c = packet[i];
            if (c >= 0x20 && c < 0x7f && c != '\\') out[k++] = (char)c;
            else k += (size_t)sprintf(out + k, "\\x%02x", c);
        }
        out[k] = 0;
        flockfile(stderr); fprintf(stderr, "[CAPTURE] %s\n", out); fflush(stderr); funlockfile(stderr);
    }
    return 0;
}
int main(void) {
    pthread_t listener;
    pthread_create(&listener, 0, capture, 0);
    DBusError e; dbus_error_init(&e);
    DBusConnection *c = dbus_bus_get(DBUS_BUS_SYSTEM, &e);
    if (!c) { fprintf(stderr, "connect fail: %s\n", e.message); return 1; }
    dbus_bus_request_name(c, "com.humanware.service.audioserver",
                          DBUS_NAME_FLAG_REPLACE_EXISTING | DBUS_NAME_FLAG_DO_NOT_QUEUE, &e);
    DBusObjectPathVTable vt; memset(&vt, 0, sizeof vt); vt.message_function = handler;
    dbus_connection_register_object_path(c, "/audio_server", &vt, 0);
    dbus_connection_register_fallback(c, "/", &vt, 0);
    fprintf(stderr, "[audiostub] ready\n"); fflush(stderr);
    while (dbus_connection_read_write_dispatch(c, 50)) {
        double now = now_ms();
        for (int i = 0; i < done_count;) {
            if (done_queue[i].due > now) { i++; continue; }
            DBusMessage *done = dbus_message_new_signal("/audio_server", "libaudioclient.audioServer.service", "queueDoneEvent");
            dbus_message_append_args(done, DBUS_TYPE_INT32, &done_queue[i].priority, DBUS_TYPE_INVALID);
            dbus_connection_send(c, done, 0);
            dbus_message_unref(done);
            done_queue[i] = done_queue[--done_count];
        }
    }
    return 0;
}
