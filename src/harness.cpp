/* bread-app-runtime test app. Runs INSIDE a firmware chroot under qemu-user against
 * the real libs + live baker.
 *   argv[1] library_directory (default /usr/lib)
 *   argv[2] app name          (default com.humanware.app.terminal)
 *   argv[3] activity id (>0)   (default 1)
 *   argv[4] service name       (default com.humanware.app.terminal)
 * env BREAD_TOGGLE_ONLY=1  -> only the toggle row (id 10); else rows 1,2 + toggle 10
 * env BREAD_POLL_SECONDS=N -> keep polling for N seconds (default 1)
 * env BREAD_POLL_WAIT=1    -> wait until something happens (brt_poll_fds, with an inotify watch
 *                             on the command file) instead of polling every 100 ms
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
 *     insert INDEX ID TEXT       brt_insert_row
 *     remove INDEX               brt_remove_row
 *     status ID FLAGS TEXT       brt_add_status (FLAGS 1: diff, 3.1)
 *     setstatus ID ANNOUNCE TEXT brt_set_status
 *     use ID                     the container the widget commands above act on (default 0)
 *     container ID PARENT TITLE  brt_create_container (PARENT: an id, or - for none)
 *     message ID PARENT TIMEOUT_MS FEEDBACK TEXT        brt_create_message
 *     question ID PARENT FEEDBACK QUESTION|CONFIRM|CANCEL  brt_create_question
 *     askchoice ID PARENT INITIAL TITLE|ID=LABEL;ID=LABEL...   brt_create_ask_choice
 *     document ID PARENT NAME|TEXT   brt_create_document (\n in TEXT: a line break)
 *     setdocument ID TEXT        brt_set_document
 *     show ID                    brt_show_container
 *     destroy ID                 brt_destroy_container
 *     speak TEXT                 brt_speak (with the current generation as the lease)
 *     say TEXT / sayafter TEXT   brt_say / brt_say_after
 *     feedback TYPE              brt_feedback
 *     keys ID FLAGS [CODE...]    brt_set_keys (codes in C notation: 0xf817)
 *     keycommand CODE CONTEXT    brt_key_command, logged as "keycommand CODE CONTEXT = RC NAME"
 *     system KIND FEEDBACK PRIORITY FLAGS TEXT[|OPTION1|OPTION2[|TITLE|EXTRA]]
 *                                brt_system_dialog (a TITLE without options: TEXT|||TITLE|EXTRA),
 *                                logged as "system id ID"; its answer is event system
 *     systemclose [ID]           brt_system_close; ID: the last made
 *     home                       brt_home
 *     quit                       leave the poll loop: brt_close, then exit
 *     wakeups                    log "wakeups N in S s": the poll loop's turns since the last
 *     stress SECONDS             relabel row 0 every poll; every 10th, rebuild the rows with a
 *                                toggle, a text field and a choice; show messages and questions
 * Output lines the UI tests parse:
 *     [harness] @T *** brt_poll: activated row N on container C ***
 *     [harness] @T *** event KIND container C row R value V ***   (closed, exit, answered, focused)
 * Dialogs with ids of 100 and above (the stress dialogs) are destroyed once they close.
 *     [harness] @T *** toggle ID state A -> B ***
 *     [harness] @T *** text ID = [VALUE] ***      (after a text field's activation)
 *     [harness] @T *** choice ID = INDEX ***      (after a choice's activation)
 *     [harness] cmd <line> rc=N [ERR=...]
 */
#include "native_runtime.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <algorithm>
#include <map>
#include <sstream>
#include <string>
#include <vector>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/inotify.h>
#include <poll.h>
#include <fcntl.h>
static uint32_t last_system = 0;   // the last system dialog made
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
    unsigned long turns = 0; double turns_since = 0;
    uint32_t target = 0;                       // container the widget commands act on
    std::vector<std::vector<BrtRow>> menus; std::vector<std::vector<std::string>> menu_labels;
    static uint32_t parent_of(const std::string &word) { return word == "-" ? BRT_NO_PARENT : std::stoul(word); }
    static std::string unescape(std::string text) {   // "\n" in a command: a line break
        for (size_t at; (at = text.find("\\n")) != std::string::npos;) text.replace(at, 2, "\n");
        return text;
    }

    int set_rows(const std::vector<std::pair<uint32_t, std::string>> &rows) {
        std::vector<BrtRow> c; owned.clear();
        for (auto &r : rows) owned.push_back(r.second);
        for (size_t i = 0; i < rows.size(); ++i) c.push_back({rows[i].first, owned[i].c_str()});
        int rc = brt_set_rows(rt, target, c.data(), c.size());
        if (rc >= 0) toggles.clear();
        return rc;
    }
    void command(const std::string &line) {
        std::istringstream in(line); std::string op; in >> op;
        int rc = -2;
        if (op == "label") {
            size_t row; in >> row; std::string text; std::getline(in >> std::ws, text);
            rc = brt_set_label(rt, target, row, text.c_str());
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
            rc = brt_add_toggle(rt, target, id, parts[0].c_str(), parts[1].c_str(), parts[2].c_str(), initial);
            if (rc >= 0) toggles[id] = -1;
        } else if (op == "set") {
            uint32_t id; int state; in >> id >> state;
            rc = brt_set_toggle(rt, target, id, state);
        } else if (op == "cursor") {
            size_t index; in >> index;
            rc = brt_set_cursor(rt, target, index);
        } else if (op == "text") {
            uint32_t id; unsigned flags; in >> id >> flags; std::string spec; std::getline(in >> std::ws, spec);
            auto bar = spec.find('|');
            std::string label = spec.substr(0, bar), initial = bar == std::string::npos ? "" : spec.substr(bar + 1);
            rc = brt_add_text(rt, target, id, label.c_str(), initial.c_str(), flags);
        } else if (op == "settext") {
            uint32_t id; in >> id; std::string value; std::getline(in, value);
            if (!value.empty() && value[0] == ' ') value.erase(0, 1);
            rc = brt_set_text(rt, target, id, value.c_str());
        } else if (op == "choice") {
            uint32_t id; size_t initial; in >> id >> initial; std::string spec; std::getline(in >> std::ws, spec);
            std::vector<std::string> parts; std::istringstream ps(spec); std::string part;
            while (std::getline(ps, part, '|')) parts.push_back(part);
            std::vector<const char*> options;
            for (size_t i = 1; i < parts.size(); ++i) options.push_back(parts[i].c_str());
            rc = parts.empty() ? -1 : brt_add_choice(rt, target, id, parts[0].c_str(), options.data(), options.size(), initial);
        } else if (op == "setchoice") {
            uint32_t id; size_t index; in >> id >> index;
            rc = brt_set_choice(rt, target, id, index);
        } else if (op == "insert") {
            size_t index; uint32_t id; in >> index >> id; std::string text; std::getline(in >> std::ws, text);
            rc = brt_insert_row(rt, target, index, id, text.c_str());
        } else if (op == "remove") {
            size_t index; in >> index;
            rc = brt_remove_row(rt, target, index);
        } else if (op == "move") {
            size_t from, to; in >> from >> to;
            rc = brt_move_row(rt, target, from, to);
        } else if (op == "status") {
            uint32_t id; unsigned flags; in >> id >> flags; std::string text; std::getline(in >> std::ws, text);
            rc = brt_add_status(rt, target, id, text.c_str(), flags);
        } else if (op == "setstatus") {
            uint32_t id; int announce; in >> id >> announce; std::string text; std::getline(in >> std::ws, text);
            rc = brt_set_status(rt, target, id, text.c_str(), announce);
        } else if (op == "document") {
            uint32_t id; std::string parent; in >> id >> parent; std::string spec; std::getline(in >> std::ws, spec);
            auto bar = spec.find('|');
            std::string name = spec.substr(0, bar), text = bar == std::string::npos ? "" : unescape(spec.substr(bar + 1));
            rc = brt_create_document(rt, id, parent_of(parent), name.c_str(), text.c_str());
        } else if (op == "setdocument") {
            uint32_t id; in >> id; std::string text; std::getline(in >> std::ws, text);
            rc = brt_set_document(rt, id, unescape(text).c_str());
        } else if (op == "wait") {
            uint32_t id; std::string parent; unsigned flags = 0; in >> id >> parent >> flags;
            std::string text; std::getline(in >> std::ws, text);
            rc = brt_create_wait(rt, id, parent_of(parent), text.c_str(), flags);
        } else if (op == "setwait") {
            uint32_t id; in >> id; std::string text; std::getline(in >> std::ws, text);
            rc = brt_set_wait(rt, id, text.c_str());
        } else if (op == "progress") {
            uint32_t id; unsigned done = 0, total = 0; in >> id >> done >> total;
            rc = brt_set_progress(rt, id, done, total);
        } else if (op == "step") {
            uint32_t id; in >> id; std::string text; std::getline(in >> std::ws, text);
            rc = brt_set_step(rt, id, text.c_str());
        } else if (op == "close") {
            uint32_t id; in >> id;
            rc = brt_close_container(rt, id);
        } else if (op == "toast") {
            int feedback = 0; unsigned flags = 0; in >> feedback >> flags; std::string text; std::getline(in >> std::ws, text);
            rc = brt_toast(rt, text.c_str(), feedback, flags);
        } else if (op == "translate") {
            int speech = 0; std::string id; in >> speech; std::getline(in >> std::ws, id);
            char text[256];
            rc = brt_translate(rt, id.c_str(), speech, text, sizeof text);
            if (rc >= 0) fprintf(stderr, "[harness] translated %s: '%s'\n", id.c_str(), text);
        } else if (op == "value") {   // value ID PARENT FLAGS LABEL|INITIAL|CONFIRM|CANCEL
            uint32_t id; std::string parent; unsigned flags = 0; in >> id >> parent >> flags;
            std::string spec; std::getline(in >> std::ws, spec);
            std::vector<std::string> f; std::istringstream is(spec); std::string x;
            while (std::getline(is, x, '|')) f.push_back(x);
            while (f.size() < 4) f.emplace_back();
            rc = brt_create_value(rt, id, parent_of(parent), f[0].c_str(), f[1].c_str(), f[2].c_str(), f[3].c_str(), flags);
        } else if (op == "form") {    // form ID PARENT TITLE|CONFIRM|CANCEL
            uint32_t id; std::string parent; in >> id >> parent; std::string spec; std::getline(in >> std::ws, spec);
            std::vector<std::string> f; std::istringstream is(spec); std::string x;
            while (std::getline(is, x, '|')) f.push_back(x);
            while (f.size() < 3) f.emplace_back();
            rc = brt_create_form(rt, id, parent_of(parent), f[0].c_str(), f[1].c_str(), f[2].c_str());
        } else if (op == "valuetext") {
            uint32_t id; in >> id; char text[256];
            rc = brt_value_text(rt, id, text, sizeof text);
            if (rc >= 0) fprintf(stderr, "[harness] value %u: '%s'\n", id, text);
        } else if (op == "editor") {   // editor ID PARENT LABEL|INITIAL  (\n in INITIAL)
            uint32_t id; std::string parent; in >> id >> parent; std::string spec; std::getline(in >> std::ws, spec);
            auto bar = spec.find('|'); std::string lab = spec.substr(0,bar), init = bar==std::string::npos?"":unescape(spec.substr(bar+1));
            rc = brt_create_editor(rt, id, parent_of(parent), lab.c_str(), init.c_str());
        } else if (op == "editortext") {
            uint32_t id; in >> id; char text[512];
            rc = brt_editor_text(rt, id, text, sizeof text);
            if (rc >= 0) { std::string e; for (char c : std::string(text)) { if (c=='\n') e += "\\n"; else e += c; }
                fprintf(stderr, "[harness] editor %u: '%s'\n", id, e.c_str()); }
        } else if (op == "progressrow") {   // progressrow ID FLAGS LABEL
            uint32_t id; unsigned flags=0; in >> id >> flags; std::string lab; std::getline(in >> std::ws, lab);
            rc = brt_add_progress(rt, target, id, lab.c_str(), flags);
        } else if (op == "updateprogress") {   // updateprogress ID DONE TOTAL [STEP]
            uint32_t id; unsigned d=0,t=0; in >> id >> d >> t; std::string step; std::getline(in >> std::ws, step);
            rc = brt_update_progress(rt, target, id, d, t, step.empty()?nullptr:step.c_str());
        } else if (op == "use") {
            in >> target; toggles.clear(); rc = 0;
        } else if (op == "container") {
            uint32_t id; std::string parent; in >> id >> parent; std::string title; std::getline(in >> std::ws, title);
            rc = brt_create_container(rt, id, parent_of(parent), title.c_str());
        } else if (op == "message") {
            uint32_t id; std::string parent; unsigned timeout; int sound; in >> id >> parent >> timeout >> sound;
            std::string text; std::getline(in >> std::ws, text);
            rc = brt_create_message(rt, id, parent_of(parent), text.c_str(), timeout, sound);
        } else if (op == "question") {
            uint32_t id; std::string parent; int sound; in >> id >> parent >> sound;
            std::string spec; std::getline(in >> std::ws, spec);
            std::string parts[3]; std::istringstream ps(spec);
            for (auto &part : parts) std::getline(ps, part, '|');
            rc = brt_create_question(rt, id, parent_of(parent), parts[0].c_str(), parts[1].c_str(), parts[2].c_str(), sound);
        } else if (op == "askchoice") {
            uint32_t id; std::string parent; size_t initial; in >> id >> parent >> initial;
            std::string spec; std::getline(in >> std::ws, spec);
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
            rc = brt_create_ask_choice(rt, id, parent_of(parent), title.c_str(), menus.back().data(), menus.back().size(), initial);
        } else if (op == "show") {
            uint32_t id; in >> id;
            rc = brt_show_container(rt, id);
        } else if (op == "destroy") {
            uint32_t id; in >> id;
            rc = brt_destroy_container(rt, id);
        } else if (op == "speak") {
            std::string text; std::getline(in >> std::ws, text);
            BrtState state{};
            rc = brt_state(rt, &state);
            if (rc >= 0) rc = brt_speak(rt, state.generation, text.c_str());
        } else if (op == "say" || op == "sayafter") {
            std::string text; std::getline(in >> std::ws, text);
            rc = op == "say" ? brt_say(rt, text.c_str()) : brt_say_after(rt, text.c_str());
        } else if (op == "keys") {
            uint32_t id = 0; unsigned flags = 0; std::string word; std::vector<uint32_t> codes;
            in >> id >> flags;
            while (in >> word) codes.push_back(static_cast<uint32_t>(std::stoul(word, nullptr, 0)));
            rc = brt_set_keys(rt, id, codes.data(), codes.size(), flags);
        } else if (op == "keycommand") {
            std::string code, context; in >> code >> context;
            char name[96] = "";
            rc = brt_key_command(rt, static_cast<uint32_t>(std::stoul(code, nullptr, 0)), context.c_str(), name, sizeof name);
            std::fprintf(stderr, "[harness] keycommand %s %s = %d %s\n", code.c_str(), context.c_str(), rc, name);
        } else if (op == "system") {
            int kind = 0, feedback = 0, priority = 0; unsigned flags = 0; std::string rest;
            in >> kind >> feedback >> priority >> flags; std::getline(in >> std::ws, rest);
            std::vector<std::string> part; size_t at = 0;
            for (size_t bar; (bar = rest.find('|', at)) != std::string::npos; at = bar + 1) part.push_back(rest.substr(at, bar - at));
            part.push_back(rest.substr(at)); part.resize(5);
            auto text = [&](int i) { return part[i].empty() ? nullptr : part[i].c_str(); };
            BrtSystemDialog d{part[0].c_str(), text(1), text(2), text(3), text(4), feedback, priority, flags};
            uint32_t uid = 0;
            rc = brt_system_dialog(rt, kind, &d, &uid);
            if (rc >= 0) { std::fprintf(stderr, "[harness] system id %u\n", uid); last_system = uid; }
        } else if (op == "systemclose") {
            uint32_t uid = last_system; std::string word;
            if (in >> word) uid = static_cast<uint32_t>(std::stoul(word));
            rc = brt_system_close(rt, uid);
        } else if (op == "feedback") {
            int type = 0; in >> type;
            rc = brt_feedback(rt, type);
        } else if (op == "home") {
            rc = brt_home(rt);
        } else if (op == "quit") {
            quit = true; rc = 0;
        } else if (op == "wakeups") {
            double now = now_s();
            std::fprintf(stderr, "[harness] wakeups %lu in %.2f s\n", turns, now - turns_since);
            turns = 0; turns_since = now; rc = 0;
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
            if (rc >= 0) rc = brt_add_toggle(rt, target, 10, "Test toggle", "On", "Off", 0), toggles[10] = -1;
            const char *speeds[] = {"Slow", "Medium", "Fast"};
            if (rc >= 0) rc = brt_add_text(rt, target, 20, "Stress text", "abc", 0);
            if (rc >= 0) rc = brt_add_choice(rt, target, 30, "Stress choice", speeds, 3, stress_n % 3);
        } else {
            std::string text = "Count " + std::to_string(stress_n);
            rc = brt_set_label(rt, target, 0, text.c_str());
        }
        // Dialogs over the rebuilding list, until 5 s before the end: messages that time out and
        // questions the injected keys answer or cancel.
        if (rc >= 0 && now_s() < stress_until - 5) {
            uint32_t note = 100 + (stress_n / 15) % 40, question = 200 + (stress_n / 40) % 40;
            if (stress_n % 15 == 0) {
                rc = brt_create_message(rt, note, 0, "Stress note", 1500, 0);
                if (rc >= 0) rc = brt_show_container(rt, note);
            }
            if (rc >= 0 && stress_n % 40 == 0) {
                rc = brt_create_question(rt, question, 0, "Stress?", "Yes", "No", 0);
                if (rc >= 0) rc = brt_show_container(rt, question);
            }
        }
        if (rc < 0) std::fprintf(stderr, "[harness] stress update %u rc=%d ERR=%s\n", stress_n, rc, brt_error());
    }
    void report_toggles() {
        for (auto &t : toggles) {
            int s = brt_toggle_state(rt, target, t.first);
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
    const char *wait_env = std::getenv("BREAD_POLL_WAIT");
    bool wait = wait_env && !std::strcmp(wait_env, "1");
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
    chk("brt_add_toggle(id=10)", brt_add_toggle(h.rt, 0, 10, "Test toggle", "On", "Off", 0));
    h.toggles[10] = -1;
    chk("brt_claim_name", brt_claim_name(h.rt, service));
    chk("brt_start", brt_start(h.rt));
    h.report_toggles();

    FILE *cmds = std::fopen(cmdfile, "w");   // truncate stale commands, then follow appends
    if (cmds) { std::fclose(cmds); chmod(cmdfile, 0666); cmds = std::fopen(cmdfile, "r"); }   // the runner appends
    std::string partial;

    int watch = wait ? inotify_init1(IN_NONBLOCK | IN_CLOEXEC) : -1;
    if (watch >= 0 && inotify_add_watch(watch, cmdfile, IN_MODIFY) < 0) { close(watch); watch = -1; }
    if (wait && watch < 0) std::fprintf(stderr, "[harness] inotify unavailable: waiting 100 ms at a time\n");
    std::fprintf(stderr, "[harness] polling for %d s%s (inject keys now) ...\n", poll_seconds, wait ? ", waiting" : "");
    double end = now_s() + poll_seconds; h.turns_since = now_s();
    for (int i = 0; (wait ? now_s() < end : i < poll_seconds * 10) && !h.quit; ++i) {
        BrtEvent ev{}; int r;
        ++h.turns;
        if (wait) {
            /* Wait on the runtime's descriptors and the command file, then take everything. */
            pollfd fds[4]; int due = -1;
            int n = brt_poll_fds(h.rt, fds, 3, &due);
            if (n < 0) { std::fprintf(stderr, "[harness] poll_fds err: %s\n", brt_error()); n = 0; due = 100; }
            if (watch >= 0) fds[n++] = {watch, POLLIN, 0};
            int left = static_cast<int>((end - now_s()) * 1000) + 1;
            int timeout = due < 0 ? left : std::min(due, left);
            if (h.stress_until || watch < 0) timeout = std::min(timeout, 100);
            poll(fds, n, timeout);
            if (watch >= 0) { char events[512]; while (read(watch, events, sizeof events) > 0) {} }
            r = brt_poll_event(h.rt, 0, &ev);
        } else r = brt_poll_event(h.rt, 100, &ev);
        for (; r == 1; r = wait ? brt_poll_event(h.rt, 0, &ev) : 0) {
            if (ev.kind == BRT_EVENT_ACTIVATED) {
                uint32_t row = ev.row;
                std::fprintf(stderr, "[harness] @%.3f *** brt_poll: activated row %u on container %u ***\n", now_s(), row, ev.container);
                char value[256];
                if (brt_text_value(h.rt, ev.container, row, value, sizeof value) >= 0)
                    std::fprintf(stderr, "[harness] @%.3f *** text %u = [%s] ***\n", now_s(), row, value);
                int index = brt_choice_value(h.rt, ev.container, row);
                if (index >= 0) std::fprintf(stderr, "[harness] @%.3f *** choice %u = %d ***\n", now_s(), row, index);
            } else {
                const char *kind = ev.kind == BRT_EVENT_EXIT ? "exit" : ev.kind == BRT_EVENT_CLOSED ? "closed"
                                 : ev.kind == BRT_EVENT_ANSWERED ? "answered" : ev.kind == BRT_EVENT_FOCUSED ? "focused"
                                 : ev.kind == BRT_EVENT_MENU ? "menu" : ev.kind == BRT_EVENT_KEY ? "key" : ev.kind == BRT_EVENT_SYSTEM ? "system" : "unknown";
                std::fprintf(stderr, "[harness] @%.3f *** event %s container %u row %u value %d ***\n",
                             now_s(), kind, ev.container, ev.row, ev.value);
                if (ev.container >= 100 && (ev.kind == BRT_EVENT_CLOSED || ev.kind == BRT_EVENT_ANSWERED) && brt_destroy_container(h.rt, ev.container) < 0)
                    std::fprintf(stderr, "[harness] destroy %u failed: %s\n", ev.container, brt_error());
            }
        }
        if (r < 0) std::fprintf(stderr, "[harness] poll err: %s\n", brt_error());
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
    if (watch >= 0) close(watch);
    std::fprintf(stderr, "[harness] brt_close\n");
    brt_close(h.rt);
    std::fprintf(stderr, "[harness] DONE\n");
    return 0;
}
