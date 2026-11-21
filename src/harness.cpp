/* bread-app-runtime test app. Runs INSIDE a firmware chroot under qemu-user against
 * the real libs + live baker.
 *   argv[1] library_directory (default /usr/lib)
 *   argv[2] app name          (default com.humanware.app.terminal)
 *   argv[3] activity id (>0)   (default 1)
 *   argv[4] service name       (default com.humanware.app.terminal)
 * env BREAD_TOGGLE_ONLY=1  -> only the toggle row (id 10); else rows 1,2 + toggle 10
 * env BREAD_POLL_SECONDS=N -> keep polling for N seconds (default 1)
 * env BREAD_CMD_FILE=path  -> live-update commands, one per line, appended while running
 *                             (default /tmp/bread-harness.cmd):
 *     label ROW TEXT             brt_set_label
 *     rows ID=TEXT;ID=TEXT...    brt_set_rows
 *     toggle ID INITIAL LABEL|ON|OFF   brt_add_toggle
 *     set ID STATE               brt_set_toggle
 *     cursor INDEX               brt_set_cursor
 *     text ID FLAGS LABEL|INITIAL      brt_add_text (FLAGS: 1 silent, 2 numeric)
 *     settext ID VALUE           brt_set_text
 *     choice ID INITIAL LABEL|OPT|OPT...   brt_add_choice
 *     setchoice ID INDEX         brt_set_choice
 *     push ID FLAGS TITLE        brt_push_screen (becomes the target)
 *     message ID TIMEOUT_MS FEEDBACK TEXT        brt_push_message
 *     question ID FEEDBACK QUESTION|CONFIRM|CANCEL  brt_push_question
 *     menu ID INITIAL TITLE|ID=LABEL;ID=LABEL...   brt_push_menu
 *     pop ID                     brt_pop_screen
 *     select ID                  brt_select_screen
 *     speak TEXT                 brt_speak (with the current generation as the lease)
 *     home                       brt_home
 *     quit                       leave the poll loop: brt_close, then exit
 *     stress SECONDS             relabel row 0 every poll; every 10th, rebuild the rows with a
 *                                toggle, a text field and a choice; push messages and questions
 * Output lines the UI tests parse:
 *     [harness] @T *** brt_poll: activated row N on screen S ***
 *     [harness] @T *** event KIND screen S row R value V ***   (back, closed, answered)
 *     [harness] @T *** toggle ID state A -> B ***
 *     [harness] @T *** text ID = [VALUE] ***      (after a text field's activation)
 *     [harness] @T *** choice ID = INDEX ***      (after a choice's activation)
 *     [harness] cmd <line> rc=N [ERR=...]
 */
#include "native_runtime.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <sstream>
#include <string>
#include <vector>
#include <unistd.h>
#include <sys/time.h>
static double now_s() { struct timeval t; gettimeofday(&t, nullptr); return t.tv_sec + t.tv_usec / 1e6; }

static int chk(const char *what, int rc) {
    if (rc < 0) std::fprintf(stderr, "[harness] %-28s rc=%d ERR=%s\n", what, rc, brt_error());
    else        std::fprintf(stderr, "[harness] %-28s rc=%d\n", what, rc);
    return rc;
}

struct Harness {
    BrtRuntime *rt;
    std::map<uint32_t, int> toggles;           // id -> last reported state
    std::vector<std::string> owned;            // label storage for brt_set_rows
    double stress_until = 0; unsigned stress_n = 0;
    bool quit = false;
    long target = 0;                           // screen that value queries refer to (-1: closed)
    std::vector<std::vector<BrtRow>> menus; std::vector<std::vector<std::string>> menu_labels;

    int set_rows(const std::vector<std::pair<uint32_t, std::string>> &rows) {
        std::vector<BrtRow> c; owned.clear();
        for (auto &r : rows) owned.push_back(r.second);
        for (size_t i = 0; i < rows.size(); ++i) c.push_back({rows[i].first, owned[i].c_str()});
        int rc = brt_set_rows(rt, c.data(), c.size());
        if (rc >= 0) toggles.clear();
        return rc;
    }
    void command(const std::string &line) {
        std::istringstream in(line); std::string op; in >> op;
        int rc = -2;
        if (op == "label") {
            size_t row; in >> row; std::string text; std::getline(in >> std::ws, text);
            rc = brt_set_label(rt, row, text.c_str());
        } else if (op == "rows") {
            std::string spec; std::getline(in >> std::ws, spec);
            std::vector<std::pair<uint32_t, std::string>> rows;
            std::istringstream items(spec); std::string item;
            while (std::getline(items, item, ';')) {
                auto eq = item.find('=');
                if (eq != std::string::npos) rows.emplace_back(std::stoul(item.substr(0, eq)), item.substr(eq + 1));
            }
            rc = set_rows(rows);
        } else if (op == "toggle") {
            uint32_t id; int initial; in >> id >> initial; std::string spec; std::getline(in >> std::ws, spec);
            std::string parts[3]; std::istringstream ps(spec);
            for (auto &p : parts) std::getline(ps, p, '|');
            rc = brt_add_toggle(rt, id, parts[0].c_str(), parts[1].c_str(), parts[2].c_str(), initial);
            if (rc >= 0) toggles[id] = -1;
        } else if (op == "set") {
            uint32_t id; int state; in >> id >> state;
            rc = brt_set_toggle(rt, id, state);
        } else if (op == "cursor") {
            size_t index; in >> index;
            rc = brt_set_cursor(rt, index);
        } else if (op == "text") {
            uint32_t id; unsigned flags; in >> id >> flags; std::string spec; std::getline(in >> std::ws, spec);
            auto bar = spec.find('|');
            std::string label = spec.substr(0, bar), initial = bar == std::string::npos ? "" : spec.substr(bar + 1);
            rc = brt_add_text(rt, id, label.c_str(), initial.c_str(), flags);
        } else if (op == "settext") {
            uint32_t id; in >> id; std::string value; std::getline(in, value);
            if (!value.empty() && value[0] == ' ') value.erase(0, 1);
            rc = brt_set_text(rt, id, value.c_str());
        } else if (op == "choice") {
            uint32_t id; size_t initial; in >> id >> initial; std::string spec; std::getline(in >> std::ws, spec);
            std::vector<std::string> parts; std::istringstream ps(spec); std::string part;
            while (std::getline(ps, part, '|')) parts.push_back(part);
            std::vector<const char*> options;
            for (size_t i = 1; i < parts.size(); ++i) options.push_back(parts[i].c_str());
            rc = parts.empty() ? -1 : brt_add_choice(rt, id, parts[0].c_str(), options.data(), options.size(), initial);
        } else if (op == "setchoice") {
            uint32_t id; size_t index; in >> id >> index;
            rc = brt_set_choice(rt, id, index);
        } else if (op == "push") {
            uint32_t id; unsigned flags; in >> id >> flags; std::string title; std::getline(in >> std::ws, title);
            rc = brt_push_screen(rt, id, title.c_str(), flags);
            if (rc >= 0) { target = id; toggles.clear(); }
        } else if (op == "message") {
            uint32_t id; unsigned timeout; int sound; in >> id >> timeout >> sound;
            std::string text; std::getline(in >> std::ws, text);
            rc = brt_push_message(rt, id, text.c_str(), timeout, sound);
        } else if (op == "question") {
            uint32_t id; int sound; in >> id >> sound; std::string spec; std::getline(in >> std::ws, spec);
            std::string parts[3]; std::istringstream ps(spec);
            for (auto &part : parts) std::getline(ps, part, '|');
            rc = brt_push_question(rt, id, parts[0].c_str(), parts[1].c_str(), parts[2].c_str(), sound);
        } else if (op == "menu") {
            uint32_t id; size_t initial; in >> id >> initial; std::string spec; std::getline(in >> std::ws, spec);
            auto bar = spec.find('|');
            std::string title = spec.substr(0, bar), items = bar == std::string::npos ? "" : spec.substr(bar + 1);
            std::vector<std::pair<uint32_t, std::string>> rows;
            std::istringstream is(items); std::string item;
            while (std::getline(is, item, ';')) {
                auto eq = item.find('=');
                if (eq != std::string::npos) rows.emplace_back(std::stoul(item.substr(0, eq)), item.substr(eq + 1));
            }
            menu_labels.emplace_back(); menus.emplace_back();
            for (auto &r : rows) menu_labels.back().push_back(r.second);
            for (size_t i = 0; i < rows.size(); ++i) menus.back().push_back({rows[i].first, menu_labels.back()[i].c_str()});
            rc = brt_push_menu(rt, id, title.c_str(), menus.back().data(), menus.back().size(), initial);
        } else if (op == "pop") {
            uint32_t id; in >> id;
            rc = brt_pop_screen(rt, id);
            if (rc >= 0 && (long)id == target) target = -1;
        } else if (op == "select") {
            uint32_t id; in >> id;
            rc = brt_select_screen(rt, id);
            if (rc >= 0) { target = id; toggles.clear(); }
        } else if (op == "speak") {
            std::string text; std::getline(in >> std::ws, text);
            BrtState state{};
            rc = brt_state(rt, &state);
            if (rc >= 0) rc = brt_speak(rt, state.generation, text.c_str());
        } else if (op == "home") {
            rc = brt_home(rt);
        } else if (op == "quit") {
            quit = true; rc = 0;
        } else if (op == "stress") {
            double seconds = 0; in >> seconds; stress_until = now_s() + seconds; stress_n = 0; rc = 0;
        }
        if (rc == -2) std::fprintf(stderr, "[harness] cmd %s rc=-2 ERR=unknown command\n", line.c_str());
        else if (rc < 0) std::fprintf(stderr, "[harness] cmd %s rc=%d ERR=%s\n", line.c_str(), rc, brt_error());
        else std::fprintf(stderr, "[harness] cmd %s rc=%d\n", line.c_str(), rc);
    }
    void stress_step() {
        if (!stress_until) return;
        if (now_s() > stress_until) {
            stress_until = 0;
            std::fprintf(stderr, "[harness] stress done after %u updates\n", stress_n);
            return;
        }
        ++stress_n;
        int rc;
        if (stress_n % 10 == 0) {
            rc = set_rows({{1, "Stress one " + std::to_string(stress_n)},
                           {2, "Stress two"}, {3, "Stress three"}});
            if (rc >= 0) rc = brt_add_toggle(rt, 10, "Test toggle", "On", "Off", 0), toggles[10] = -1;
            const char *speeds[] = {"Slow", "Medium", "Fast"};
            if (rc >= 0) rc = brt_add_text(rt, 20, "Stress text", "abc", 0);
            if (rc >= 0) rc = brt_add_choice(rt, 30, "Stress choice", speeds, 3, stress_n % 3);
        } else {
            std::string text = "Count " + std::to_string(stress_n);
            rc = brt_set_label(rt, 0, text.c_str());
        }
        // Dialogs over the rebuilding list, until 5 s before the end: messages that time out and
        // questions the injected keys answer or cancel.
        if (rc >= 0 && now_s() < stress_until - 5) {
            if (stress_n % 15 == 0) rc = brt_push_message(rt, 100 + (stress_n / 15) % 40, "Stress note", 1500, 0);
            if (rc >= 0 && stress_n % 40 == 0) rc = brt_push_question(rt, 200 + (stress_n / 40) % 40, "Stress?", "Yes", "No", 0);
        }
        if (rc < 0) std::fprintf(stderr, "[harness] stress update %u rc=%d ERR=%s\n", stress_n, rc, brt_error());
    }
    void report_toggles() {
        for (auto &t : toggles) {
            int s = brt_toggle_state(rt, t.first);
            if (s < 0) continue;                 // queued: not applied yet
            if (t.second >= 0 && s != t.second)
                std::fprintf(stderr, "[harness] @%.3f *** toggle %u state %d -> %d ***\n", now_s(), t.first, t.second, s);
            t.second = s;
        }
    }
};

int main(int argc, char **argv) {
    const char *libdir  = argc > 1 ? argv[1] : "/usr/lib";
    const char *name    = argc > 2 ? argv[2] : "com.humanware.app.terminal";
    int activity        = argc > 3 ? std::atoi(argv[3]) : 1;
    const char *service = argc > 4 ? argv[4] : "com.humanware.app.terminal";
    const char *only    = std::getenv("BREAD_TOGGLE_ONLY");
    const char *secs    = std::getenv("BREAD_POLL_SECONDS");
    const char *cmdfile = std::getenv("BREAD_CMD_FILE");
    if (!cmdfile) cmdfile = "/tmp/bread-harness.cmd";
    int poll_seconds    = secs ? std::atoi(secs) : 1;

    std::fprintf(stderr, "[harness] brt_probe(%s)\n", libdir);
    const char *prof = brt_probe(libdir);
    if (!prof) { std::fprintf(stderr, "[harness] probe FAILED: %s\n", brt_error()); return 2; }
    std::fprintf(stderr, "[harness] profile = %s\n", prof);

    std::fprintf(stderr, "[harness] brt_open(%s, activity=%d)\n", name, activity);
    Harness h{brt_open(libdir, name, activity)};
    if (!h.rt) { std::fprintf(stderr, "[harness] brt_open FAILED: %s\n", brt_error()); return 3; }
    std::fprintf(stderr, "[harness] brt_open OK\n");

    if (only && !std::strcmp(only, "1")) chk("brt_set_rows(0)", h.set_rows({}));
    else chk("brt_set_rows(2)", h.set_rows({{1, "First action"}, {2, "Second action"}}));
    chk("brt_add_toggle(id=10)", brt_add_toggle(h.rt, 10, "Test toggle", "On", "Off", 0));
    h.toggles[10] = -1;
    chk("brt_claim_name", brt_claim_name(h.rt, service));
    chk("brt_start", brt_start(h.rt));
    h.report_toggles();

    FILE *cmds = std::fopen(cmdfile, "w");   // truncate stale commands, then follow appends
    if (cmds) { std::fclose(cmds); cmds = std::fopen(cmdfile, "r"); }
    std::string partial;

    std::fprintf(stderr, "[harness] polling for %d s (inject keys now) ...\n", poll_seconds);
    for (int i = 0; i < poll_seconds * 10 && !h.quit; ++i) {
        BrtEvent ev{}; int r = brt_poll_event(h.rt, 100, &ev);
        if (r == 1 && ev.kind == BRT_EVENT_ACTIVATED) {
            uint32_t row = ev.row;
            std::fprintf(stderr, "[harness] @%.3f *** brt_poll: activated row %u on screen %u ***\n", now_s(), row, ev.screen);
            char value[256];
            if ((long)ev.screen == h.target && brt_text_value(h.rt, row, value, sizeof value) >= 0)
                std::fprintf(stderr, "[harness] @%.3f *** text %u = [%s] ***\n", now_s(), row, value);
            int index = (long)ev.screen == h.target ? brt_choice_value(h.rt, row) : -1;
            if (index >= 0) std::fprintf(stderr, "[harness] @%.3f *** choice %u = %d ***\n", now_s(), row, index);
        } else if (r == 1) {
            const char *kind = ev.kind == BRT_EVENT_BACK ? "back" : ev.kind == BRT_EVENT_CLOSED ? "closed"
                             : ev.kind == BRT_EVENT_ANSWERED ? "answered" : "unknown";
            std::fprintf(stderr, "[harness] @%.3f *** event %s screen %u row %u value %d ***\n",
                         now_s(), kind, ev.screen, ev.row, ev.value);
            if (ev.kind == BRT_EVENT_CLOSED && (long)ev.screen == h.target) h.target = -1;
        }
        else if (r < 0) std::fprintf(stderr, "[harness] poll err: %s\n", brt_error());
        if (cmds) {
            char buf[512]; clearerr(cmds);
            while (std::fgets(buf, sizeof buf, cmds)) {
                partial += buf;
                if (partial.back() != '\n') continue;
                partial.pop_back();
                if (!partial.empty()) h.command(partial);
                partial.clear();
            }
        }
        h.stress_step();
        h.report_toggles();
    }
    if (cmds) std::fclose(cmds);
    std::fprintf(stderr, "[harness] brt_close\n");
    brt_close(h.rt);
    std::fprintf(stderr, "[harness] DONE\n");
    return 0;
}
