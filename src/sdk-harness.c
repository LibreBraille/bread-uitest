/* Test app for the Bread SDK (app.h) with a widget root. Runs INSIDE a firmware chroot.
 *   argv[1] app name (default com.humanware.app.terminal), argv[2] activity (default 1),
 *   argv[3] service name (default com.humanware.app.terminal)
 * env BREAD_POLL_SECONDS=N  keep polling for N seconds (default 1)
 * env BREAD_CMD_FILE=path   commands, one per line, appended while running
 *                           (default /tmp/bread-harness.cmd):
 *     rows SCREEN ID=TEXT;ID=TEXT...            bread_app_rows
 *     manyrows SCREEN COUNT LAST                 bread_app_rows with COUNT rows: ids 1..COUNT,
 *                                                all "Apple" but the last, labelled LAST
 *     text SCREEN ID FLAGS LABEL|INITIAL         bread_app_add_text
 *     textvalue SCREEN ID                        bread_app_text_value, logged as "text S/ID: 'V'"
 *     surface SCREEN FLAGS                       bread_app_push_surface (FLAGS: BrtSurfaceFlags)
 *     frame TEXT                                 the text drawn (computer braille) on the top
 *                                                surface, presented again on every poll
 *     dots CELL MASK / nodots                    set one cell of the frame's dot overlay / clear it
 *     speak TEXT                                 bread_app_speak
 *     speakafter TEXT                            bread_app_speak_after
 *     feedback TYPE                              bread_app_feedback
 *     keys SCREEN FLAGS [CODE...]                bread_app_keys (codes in C notation: 0xf817)
 *     state                                      bread_app_state, logged as "state focused F root R surface S current C"
 *     insert SCREEN INDEX ID TEXT                bread_app_insert_row
 *     remove SCREEN INDEX                        bread_app_remove_row
 *     push SCREEN FLAGS                          bread_app_push (FLAGS 1: manual back)
 *     message SCREEN TIMEOUT_MS FEEDBACK TEXT    bread_app_message
 *     ask SCREEN FEEDBACK QUESTION|CONFIRM|CANCEL  bread_app_ask
 *     askchoice SCREEN INITIAL ID=LABEL;ID=LABEL...   bread_app_ask_choice
 *     pop SCREEN                                 bread_app_pop
 *     status SCREEN ID FLAGS TEXT                bread_app_add_status
 *     setstatus SCREEN ID ANNOUNCE TEXT          bread_app_set_status
 *     document SCREEN TEXT                       bread_app_document (\n: a line break)
 *     quit                                       leave the poll loop, close, exit
 * Starts with rows 1 "First action" and 2 "Second action" on the root (screen 0); with
 * env BREAD_SURFACE_ROOT=1 the root is a surface instead (BRT_CAN_BACK, as Braille Shell's),
 * drawing the frame "root" until a frame command changes it.
 * Output lines the UI tests parse:
 *     [harness] @T *** brt_poll: activated row R on container S ***
 *     [harness] @T *** event KIND container S row R value V ***   (back, closed, answered, focused)
 *     [harness] @T *** top S ***                                   (the stack's top changed)
 *     [harness] cmd <line> rc=N [ERR=...]
 *     [harness] input command N | input text CHAR | input route CELL   (a surface's keys from bread_app_poll)
 */
#include "app.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/time.h>
/* The frame the harness draws on whichever surface is on top (see the frame/dots commands). */
static char frame_text[256]; static int has_frame; static uint8_t frame_dots[40]; static int has_dots;
static double now_s(void) { struct timeval t; gettimeofday(&t, NULL); return t.tv_sec + t.tv_usec / 1e6; }

/* "ID=TEXT;ID=TEXT" into ROWS (labels point into SPEC, which is modified). */
static size_t parse_rows(char *spec, BrtRow *rows, size_t cap) {
    size_t n = 0;
    for (char *item = strtok(spec, ";"); item && n < cap; item = strtok(NULL, ";")) {
        char *eq = strchr(item, '=');
        if (!eq) continue;
        *eq = 0; rows[n].id = (uint32_t)strtoul(item, NULL, 10); rows[n].label = eq + 1; n++;
    }
    return n;
}
static char *rest(char *line, int words) {   /* the text after WORDS space-separated words */
    char *p = line;
    for (int i = 0; i < words && p; i++) { p = strchr(p, ' '); if (p) p++; }
    return p ? p : line + strlen(line);
}
static int command(BreadApp *app, char *line, int *quit) {
    char op[32] = ""; unsigned a = 0, b = 0, c = 0, d = 0;
    sscanf(line, "%31s", op);
    BrtRow rows[16];
    if (!strcmp(op, "rows") && sscanf(line, "%*s %u", &a) == 1)
        return bread_app_rows(app, a, rows, parse_rows(rest(line, 2), rows, 16));
    if (!strcmp(op, "manyrows") && sscanf(line, "%*s %u %u", &a, &b) == 2 && b) {
        BrtRow *many = calloc(b, sizeof *many);
        if (!many) return -1;
        for (unsigned i = 0; i < b; i++) { many[i].id = i + 1; many[i].label = i + 1 < b ? "Apple" : rest(line, 3); }
        int rc = bread_app_rows(app, a, many, b);
        free(many);
        return rc;
    }
    if (!strcmp(op, "textvalue") && sscanf(line, "%*s %u %u", &a, &b) == 2) {
        char text[256]; int rc = bread_app_text_value(app, a, b, text, sizeof text);
        if (rc >= 0) fprintf(stderr, "[harness] text %u/%u: '%s'\n", a, b, text);
        return rc;
    }
    if (!strcmp(op, "text") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3) {
        char *spec = rest(line, 4), *bar = strchr(spec, '|');
        if (bar) *bar = 0;
        return bread_app_add_text(app, a, b, spec, bar ? bar + 1 : "", c);
    }
    if (!strcmp(op, "push") && sscanf(line, "%*s %u %u", &a, &b) == 2) return bread_app_push(app, a, b);
    if (!strcmp(op, "keys") && sscanf(line, "%*s %u %u", &a, &b) == 2) {
        uint32_t codes[32]; size_t n = 0; const char *p = rest(line, 3);
        while (*p && n < 32) { char *end; unsigned long v = strtoul(p, &end, 0); if (end == p) break; codes[n++] = (uint32_t)v; p = end; while (*p == ' ') p++; }
        return bread_app_keys(app, a, codes, n, b);
    }
    if (!strcmp(op, "canback") && sscanf(line, "%*s %u %u", &a, &b) == 2) return bread_app_can_back(app, a, b);
    if (!strcmp(op, "insert") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3) return bread_app_insert_row(app, a, b, c, rest(line, 4));
    if (!strcmp(op, "remove") && sscanf(line, "%*s %u %u", &a, &b) == 2) return bread_app_remove_row(app, a, b);
    if (!strcmp(op, "message") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3)
        return bread_app_message(app, a, rest(line, 4), b, (int)c);
    if (!strcmp(op, "ask") && sscanf(line, "%*s %u %u", &a, &b) == 2) {
        char *q = rest(line, 3), *yes = strchr(q, '|'), *no = yes ? strchr(yes + 1, '|') : NULL;
        if (!yes || !no) return -1;
        *yes++ = 0; *no++ = 0;
        return bread_app_ask(app, a, q, yes, no, (int)b);
    }
    if (!strcmp(op, "askchoice") && sscanf(line, "%*s %u %u", &a, &b) == 2) {
        size_t n = parse_rows(rest(line, 3), rows, 16);
        return bread_app_ask_choice(app, a, rows, n, b);
    }
    if (!strcmp(op, "pop") && sscanf(line, "%*s %u", &a) == 1) return bread_app_pop(app, a);
    if (!strcmp(op, "status") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3) return bread_app_add_status(app, a, b, rest(line, 4), c);
    if (!strcmp(op, "setstatus") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3) return bread_app_set_status(app, a, b, rest(line, 4), (int)c);
    if (!strcmp(op, "document") && sscanf(line, "%*s %u", &a) == 1) {
        char *text = rest(line, 2), *out = text;   /* "\n": a line break */
        for (char *in = text; *in; in++) { if (in[0] == '\\' && in[1] == 'n') { *out++ = '\n'; in++; } else *out++ = *in; }
        *out = 0;
        return bread_app_document(app, a, text);
    }
    if (!strcmp(op, "wait") && sscanf(line, "%*s %u %u", &a, &b) == 2) return bread_app_wait(app, a, rest(line, 3), b);
    if (!strcmp(op, "progress") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3) return bread_app_progress(app, a, b, c);
    if (!strcmp(op, "step") && sscanf(line, "%*s %u", &a) == 1) return bread_app_step(app, a, rest(line, 2));
    if (!strcmp(op, "setwait") && sscanf(line, "%*s %u", &a) == 1) return bread_app_set_wait(app, a, rest(line, 2));
    if (!strcmp(op, "toast") && sscanf(line, "%*s %u %u", &a, &b) == 2) return bread_app_toast(app, rest(line, 3), (int)a, b);
    if (!strcmp(op, "translateall") && sscanf(line, "%*s %u", &a) == 1) {
        /* Every id (space-separated) must translate to something else; logs the ones that do not. */
        char missing[4096] = "", text[256];
        for (char *id = strtok(rest(line, 2), " "); id; id = strtok(NULL, " ")) {
            int rc = bread_app_translate(app, id, (int)a, text, sizeof text);
            if (rc < 0) return rc;
            if (!*text || !strcmp(text, id)) { strncat(missing, " ", sizeof missing - strlen(missing) - 1); strncat(missing, id, sizeof missing - strlen(missing) - 1); }
        }
        fprintf(stderr, "[harness] untranslated:%s\n", missing);
        return 0;
    }
    if (!strcmp(op, "translate") && sscanf(line, "%*s %u", &a) == 1) {
        char text[256]; const char *id = rest(line, 2);
        int rc = bread_app_translate(app, id, (int)a, text, sizeof text);
        if (rc >= 0) fprintf(stderr, "[harness] translated %s: '%s'\n", id, text);
        return rc;
    }
    if (!strcmp(op, "value") && sscanf(line, "%*s %u %u", &a, &b) == 2) {   /* value SCREEN FLAGS LABEL|INITIAL|CONFIRM|CANCEL */
        char *f[4] = {rest(line, 3)}; for (int i = 1; i < 4; i++) { f[i] = f[i - 1] ? strchr(f[i - 1], '|') : NULL; if (f[i]) *f[i]++ = 0; }
        if (!f[3]) return -1;
        return bread_app_value(app, a, f[0], f[1], f[2], f[3], b);
    }
    if (!strcmp(op, "valuetext") && sscanf(line, "%*s %u", &a) == 1) {
        char text[256]; int rc = bread_app_value_text(app, a, text, sizeof text);
        if (rc >= 0) fprintf(stderr, "[harness] value %u: '%s'\n", a, text);
        return rc;
    }
    if (!strcmp(op, "progressrow") && sscanf(line, "%*s %u %u %u", &a, &b, &c) == 3) return bread_app_add_progress(app, a, b, rest(line, 4), c);
    if (!strcmp(op, "updateprogress") && sscanf(line, "%*s %u %u %u %u", &a, &b, &c, &d) == 4) return bread_app_update_progress(app, a, b, c, d, NULL);
    if (!strcmp(op, "editor") && sscanf(line, "%*s %u", &a) == 1) {           /* editor SCREEN LABEL|INITIAL */
        char *lab = rest(line, 2), *init = strchr(lab, '|'); if (init) *init++ = 0; else init = (char*)"";
        for (char *in = init, *out = init; ; in++) { if (in[0]=='\\'&&in[1]=='n'){*out++='\n';in++;} else {*out++=*in; if(!*in)break;} }
        return bread_app_editor(app, a, lab, init);
    }
    if (!strcmp(op, "editortext") && sscanf(line, "%*s %u", &a) == 1) {
        char text[512]; int rc = bread_app_editor_text(app, a, text, sizeof text);
        if (rc >= 0) { char e[1024], *o=e; for (char *c=text; *c; c++){ if(*c=='\n'){*o++='\\';*o++='n';} else *o++=*c; } *o=0;
            fprintf(stderr, "[harness] editor %u: '%s'\n", a, e); }
        return rc;
    }
    if (!strcmp(op, "form") && sscanf(line, "%*s %u", &a) == 1) {             /* form SCREEN TITLE|CONFIRM|CANCEL */
        char *t = rest(line, 2), *y = strchr(t, '|'), *n = y ? strchr(y + 1, '|') : NULL;
        if (!y || !n) return -1;
        *y++ = 0; *n++ = 0;
        return bread_app_form(app, a, t, y, n);
    }
    if (!strcmp(op, "surface") && sscanf(line, "%*s %u %u", &a, &b) == 2) return bread_app_push_surface(app, a, b);
    if (!strcmp(op, "frame")) { snprintf(frame_text, sizeof frame_text, "%s", rest(line, 1)); has_frame = 1; return 0; }
    if (!strcmp(op, "dots") && sscanf(line, "%*s %u %u", &a, &b) == 2 && a < 40) { frame_dots[a] = (uint8_t)b; has_dots = 1; return 0; }
    if (!strcmp(op, "nodots")) { memset(frame_dots, 0, sizeof frame_dots); has_dots = 0; return 0; }
    if (!strcmp(op, "speak")) return bread_app_speak(app, rest(line, 1));
    if (!strcmp(op, "speakafter")) return bread_app_speak_after(app, rest(line, 1));
    if (!strcmp(op, "feedback") && sscanf(line, "%*s %u", &a) == 1) return bread_app_feedback(app, (int)a);
    if (!strcmp(op, "state")) {
        BrtState s; int rc = bread_app_state(app, &s);
        if (!rc) fprintf(stderr, "[harness] state focused %d root %d surface %d current %u\n",
                         s.focused, s.root_current, s.surface_current, s.current);
        return rc;
    }
    if (!strcmp(op, "quit")) { *quit = 1; return 0; }
    return -2;
}
int main(int argc, char **argv) {
    const char *name = argc > 1 ? argv[1] : "com.humanware.app.terminal";
    int activity = argc > 2 ? atoi(argv[2]) : 1;
    const char *service = argc > 3 ? argv[3] : "com.humanware.app.terminal";
    const char *secs = getenv("BREAD_POLL_SECONDS"), *cmdfile = getenv("BREAD_CMD_FILE");
    if (!cmdfile) cmdfile = "/tmp/bread-harness.cmd";
    int seconds = secs ? atoi(secs) : 1;
    if (bread_app_abi_version() != BREAD_APP_ABI_VERSION) { fprintf(stderr, "[harness] ABI mismatch FAILED\n"); return 3; }
    int surface_root = getenv("BREAD_SURFACE_ROOT") != NULL;
    BreadAppOptions options = {name, service, activity, 20, surface_root ? 0u : BREAD_APP_WIDGETS};
    BreadApp *app = bread_app_open(&options);
    if (!app) { fprintf(stderr, "[harness] bread_app_open FAILED: %s\n", bread_app_error()); return 3; }
    BrtRow initial[] = {{1, "First action"}, {2, "Second action"}};
    if (surface_root) { snprintf(frame_text, sizeof frame_text, "root"); has_frame = 1; }
    else if (bread_app_rows(app, 0, initial, 2) < 0) { fprintf(stderr, "[harness] rows FAILED: %s\n", bread_app_error()); return 3; }
    FILE *cmds = fopen(cmdfile, "w");     /* truncate stale commands; the test runner appends */
    if (cmds) { fclose(cmds); chmod(cmdfile, 0666); cmds = fopen(cmdfile, "r"); }
    char partial[4096] = ""; int quit = 0; uint32_t top = 0;
    fprintf(stderr, "[harness] polling for %d s (inject keys now) ...\n", seconds);
    for (int i = 0; i < seconds * 10 && !quit; ++i) {
        BrtInput input;
        if (surface_root && bread_app_surface(app, 1, BRT_CAN_BACK) < 0)
            fprintf(stderr, "[harness] surface err: %s\n", bread_app_error());
        int ready = bread_app_poll(app, 100, &input);
        if (ready < 0) fprintf(stderr, "[harness] poll err: %s\n", bread_app_error());
        else if (ready && input.kind == BRT_INPUT_COMMAND)
            fprintf(stderr, "[harness] @%.3f input command %d\n", now_s(), input.command);
        else if (ready && (input.kind == BRT_INPUT_TEXT || input.kind == BRT_INPUT_ROUTE))
            fprintf(stderr, "[harness] @%.3f input %s %u\n", now_s(), input.kind == BRT_INPUT_TEXT ? "text" : "route", input.value);
        if (has_frame) {   /* a surface app draws its top screen again after every poll */
            BreadAppFrame frame = {.text = frame_text, .computer = 1, .dots = has_dots ? frame_dots : NULL};
            size_t extent, occupied; static int last_rc = -9;
            int rc = bread_app_present(app, &frame, &extent, &occupied);
            if (rc != last_rc) { fprintf(stderr, "[harness] present rc=%d top=%u\n", rc, bread_app_top(app)); last_rc = rc; }
        }
        BreadEvent e;
        int got;
        while ((got = bread_app_event(app, &e)) == 1) {
            if (e.kind == BREAD_EVENT_ACTIVATED)
                fprintf(stderr, "[harness] @%.3f *** brt_poll: activated row %u on container %u ***\n", now_s(), e.row, e.screen);
            else
                fprintf(stderr, "[harness] @%.3f *** event %s container %u row %u value %d ***\n", now_s(),
                        e.kind == BREAD_EVENT_BACK ? "back" : e.kind == BREAD_EVENT_CLOSED ? "closed"
                        : e.kind == BREAD_EVENT_FOCUSED ? "focused" : e.kind == BREAD_EVENT_MENU ? "menu" : e.kind == BREAD_EVENT_KEY ? "key" : "answered",
                        e.screen, e.row, e.value);
            if (e.kind == BREAD_EVENT_ANSWERED && e.value == 1) {   /* a value dialog's text: until the next poll */
                char text[256];
                if (bread_app_value_text(app, e.screen, text, sizeof text) >= 0)
                    fprintf(stderr, "[harness] value %u: '%s'\n", e.screen, text);
            }
            if (e.kind == BREAD_EVENT_CLOSED) {                     /* an editor's text, if this screen is one */
                char text[512];
                if (bread_app_editor_text(app, e.screen, text, sizeof text) >= 0) {
                    char buf[1024], *o = buf; for (char *c = text; *c; c++) { if (*c=='\n'){*o++='\\';*o++='n';} else *o++=*c; } *o=0;
                    fprintf(stderr, "[harness] editor %u: '%s'\n", e.screen, buf);
                }
            }
        }
        if (got < 0) fprintf(stderr, "[harness] poll err: %s\n", bread_app_error());
        if (cmds) {
            char buf[512]; clearerr(cmds);
            while (fgets(buf, sizeof buf, cmds)) {
                strncat(partial, buf, sizeof partial - strlen(partial) - 1);
                size_t n = strlen(partial);
                if (!n || partial[n - 1] != '\n') continue;
                partial[n - 1] = 0;
                char copy[4096]; snprintf(copy, sizeof copy, "%s", partial);
                int rc = command(app, copy, &quit);
                if (rc == -2) fprintf(stderr, "[harness] cmd %s rc=-2 ERR=unknown command\n", partial);
                else if (rc < 0) fprintf(stderr, "[harness] cmd %s rc=%d ERR=%s\n", partial, rc, bread_app_error());
                else fprintf(stderr, "[harness] cmd %s rc=%d\n", partial, rc);
                partial[0] = 0;
            }
        }
        if (bread_app_top(app) != top) {
            top = bread_app_top(app);
            fprintf(stderr, "[harness] @%.3f *** top %u ***\n", now_s(), top);
        }
    }
    if (cmds) fclose(cmds);
    while (bread_app_close(app) == 1) { BrtInput ignored; (void)bread_app_poll(app, 50, &ignored); }
    fprintf(stderr, "[harness] DONE\n");
    return 0;
}
