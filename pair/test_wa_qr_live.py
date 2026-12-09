# -*- coding: utf-8 -*-
r"""Regression test for wa_qr_live.py. No phone, no network, no server needed:
we swap the paths out.

The test checks BEHAVIOUR (QR parsing out of the log, link detection, environment
diagnosis, port fallback, exit codes), not the fact that the module imports -- a test
that cannot go red on broken code is not a test.

Two regressions are pinned here forever, both paid for in the field:
  * 2026-08-05 (morning): the crash guard caught BaseException and therefore swallowed
    its own SystemExit -- EVERY clean exit was painted 4, including a PASSing selftest.
    A tool with a lying exit code is a watchdog you cannot trust.
  * 2026-08-05 (evening): "healing" a pause between QR codes by killing the live client
    made WhatsApp throttle us. Hands-off: 17 codes in a row. With three restarts: 2 codes
    per client and a dead end in 4 minutes. We only ever respawn a corpse.

Run: python test_wa_qr_live.py   (exit 0 = all green)
"""
import importlib.util
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "wa_qr_live.py")
sys.path.insert(0, HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

os.environ.setdefault("WA_QR_WORK_DIR", tempfile.mkdtemp(prefix="wa_qr_selftest_"))
import wa_qr_live as w  # noqa: E402

# Real upstream shape (@sjawhar/whatsapp-mcp 2.4.0, dist/whatsapp.js), cut down to the two
# regions the patches touch plus filler. Lines are verbatim from the npm tarball; note
# `QRC.generate(` (qrcode-terminal imported as QRC), not `qrcode.generate(`.
UPSTREAM_V240 = """\
export async function getChats(limit = 20) {
    await connectionReady;
    return db.getChats(limit);
}
export async function getChat(jid) {
    await connectionReady;
    const normalJid = toJid(jid);
    const chat = db.getChat(normalJid);
    // Resolve name if missing
    if (chat && !chat.name) {
        const name = await resolveChatName(normalJid);
        if (name)
            chat.name = name;
    }
    return chat;
}
export async function getMessages(jid, limit = 50) {
    await connectionReady;
    return db.getMessages(toJid(jid), limit);
}
function extensionFromMime(mime) {
    const map = {
        "image/jpeg": "jpg",
    };
    return map[mime] || mime.split("/").pop()?.replace(/[^a-z0-9]/g, "") || "bin";
}
// \u2500\u2500\u2500 QR Code Rendering \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
function printQrToStderr(qr) {
    // @ts-ignore - qrcode-terminal has no types
    import("qrcode-terminal").then((mod) => {
        const QRC = mod.default || mod;
        QRC.generate(qr, { small: true }, (code) => {
            console.error(code);
        });
    }).catch(() => {
        console.error("QR Data (copy to a QR code generator):");
        console.error(qr);
    });
}
//# sourceMappingURL=whatsapp.js.map"""

FAILS, RAN = [], []


def check(name, cond, detail=""):
    RAN.append(name)
    print(("  OK   " if cond else "  FAIL ") + name +
          (("  -- " + detail) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _respawn_case(tmp, second_code):
    """Drive pair() with stubbed children: the first prints CODE-1 and dies, the
    second prints `second_code` after the loop has respawned it.

    Returns (rendered codes, status calls). No node, no network, no phone.
    """
    work = tempfile.mkdtemp(dir=tmp, prefix="respawn_")
    rendered, states = [], []
    log_path = os.path.join(work, "server.log")
    children = []

    class FakeChild:
        def __init__(self, log, start_code=None, poll_code=None):
            self.log, self.poll_code, self.polls = log, poll_code, 0
            self.pid = 4242
            if start_code:
                self._write(start_code)

        def _write(self, code):
            self.log.write("QR_RAW_BEGIN" + code + "QR_RAW_END")
            self.log.flush()

        def poll(self):
            self.polls += 1
            if len(children) == 2 and self.poll_code and self.polls == 1:
                self._write(self.poll_code)
            # The first bridge dies after its first turn; the second stays alive.
            return 1 if len(children) == 1 and self.polls >= 1 else None

    def fake_popen(_args, **kwargs):
        log = kwargs.get("stdout")
        if not children:
            child = FakeChild(log, start_code="CODE-1")
        else:
            child = FakeChild(log, poll_code=second_code)
        children.append(child)
        return child

    def record_state(state, **extra):
        states.append((state, extra.get("generation")))

    with patch.object(w, "WORK", work), patch.object(w, "LOG", log_path), \
         patch.object(w, "QR_TXT", os.path.join(work, "qr_string.txt")), \
         patch.object(w, "QR_PNG", os.path.join(work, "qr.png")), \
         patch.object(w, "PAGE", os.path.join(work, "index.html")), \
         patch.object(w, "STATUS", os.path.join(work, "status.json")), \
         patch.object(w, "paired", return_value=False), \
         patch.object(w, "vendor_ok", return_value=[]), \
         patch.object(w, "live_nodes", return_value=[]), \
         patch.object(w, "write_page", lambda port: None), \
         patch.object(w, "serve", return_value=(object(), 9123)), \
         patch.object(w, "render", side_effect=lambda code: rendered.append(code)), \
         patch.object(w, "set_status", side_effect=record_state), \
         patch.object(w, "hard_kill", lambda pid: None), \
         patch.object(w.shutil, "which", return_value="node"), \
         patch.object(w.subprocess, "Popen", side_effect=fake_popen):
        w.pair(9123, 6, False, False)
    return rendered, states


def main():
    tmp = tempfile.mkdtemp(prefix="wa_qr_test_")

    # --- 1. link detection: a code request can save draft creds before pairing.
    w.CREDS = os.path.join(tmp, "creds.json")
    check("no creds -> not linked", w.paired() is False)
    open(w.CREDS, "w").close()
    check("empty creds -> not linked", w.paired() is False, "a zero-byte file proves nothing")
    def creds_case(name, value, expected):
        with open(w.CREDS, "w", encoding="utf-8") as f:
            json.dump(value, f)
        check(name, w.paired() is expected)

    creds_case("draft me is not pairing", {"me": {"id": "test"}}, False)
    creds_case("requested pairing code is not pairing", {"pairingCode": "test"}, False)
    creds_case("registered alone is not pairing", {"registered": True}, False)
    creds_case("non-object JSON is not pairing", [], False)
    creds_case("account without identities is not pairing", {"account": {"signature": "test"}}, False)
    creds_case("identities without account is not pairing", {"signalIdentities": [{}]}, False)
    creds_case("empty identities is not pairing", {"account": {"signature": "test"}, "signalIdentities": []}, False)
    creds_case("wrong account type is not pairing", {"account": "test", "signalIdentities": [{}]}, False)
    creds_case("wrong identities type is not pairing", {"account": {"signature": "test"}, "signalIdentities": "test"}, False)
    linked = {"account": {"signature": "synthetic"}, "signalIdentities": [{"synthetic": True}]}
    creds_case("account and identities are structural pairing evidence", linked, True)
    creds_case("registered false cannot reject structural evidence", dict(linked, registered=False), True)
    with open(w.CREDS, "w", encoding="utf-8") as f:
        f.write("{broken")
    check("malformed JSON is not pairing", w.paired() is False)

    # --- 2. QR parsing: take the LAST block, codes rotate
    log = "noise\nQR_RAW_BEGIN1@aaaQR_RAW_END\nmore noise\nQR_RAW_BEGIN2@bbbQR_RAW_END\n"
    blocks = w.QR_RE.findall(log)
    check("parser sees every code", len(blocks) == 2, str(blocks))
    check("we take the freshest", blocks[-1] == "2@bbb", str(blocks[-1:]))
    check("no codes -> empty", w.QR_RE.findall("nothing here") == [])

    # --- 3. environment diagnosis goes red on a wiped vendor patch
    w.VENDOR_ENTRY = os.path.join(tmp, "index.js")
    w.VENDOR_PATCH_FILE = os.path.join(tmp, "whatsapp.js")
    check("no server -> problem named", any("server not found" in p for p in w.vendor_ok()))
    open(w.VENDOR_ENTRY, "w").close()
    with open(w.VENDOR_PATCH_FILE, "w", encoding="utf-8") as f:
        f.write("QRC.generate(qr)")               # both patches absent
    probs = w.vendor_ok()
    check("QR patch wiped -> problem named", any("QR_RAW" in p for p in probs))
    check("group patch wiped -> not a pairing blocker", not any("0002" in p for p in probs))
    check("group patch wiped -> --check note names it", any("0002" in n for n in w.vendor_notes()))
    with open(w.VENDOR_PATCH_FILE, "w", encoding="utf-8") as f:
        f.write('console.error("QR_RAW_BEGIN"+qr+"QR_RAW_END");QRC.generate(qr)')
    probs = w.vendor_ok()
    check("QR patch present -> silent about it", not any("QR_RAW" in p for p in probs))
    check("0002 still missing -> pairing is not blocked", probs == [] or not any("patch" in p for p in probs))
    check("0002 still missing -> --check note says so", any("0002" in n for n in w.vendor_notes()))
    with open(w.VENDOR_PATCH_FILE, "w", encoding="utf-8") as f:
        f.write('console.error("QR_RAW_BEGIN"+qr+"QR_RAW_END");const isPlaceholder = 1;')
    check("both patches present -> silent about patches",
          not any("patch" in p for p in w.vendor_ok()) and w.vendor_notes() == [])

    # --- 3b. heal_patch applies EVERY patches/*.patch against the real upstream shape, is
    # idempotent, and REPORTS FAILURE. A repair tool that says "ok" after repairing nothing
    # is the false silence this kit exists to kill (panel finding, 2026-08-10). The first
    # version only knew `qrcode.generate(`; upstream v2.4.0 writes `QRC.generate(`, so it
    # failed on the real file and the tests (which used a fake literal) never noticed.
    def server_dir(name, text):
        d = os.path.join(tmp, name)
        os.makedirs(os.path.join(d, "dist"))
        target = os.path.join(d, "dist", "whatsapp.js")
        with open(target, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return d, target

    def slurp(path):
        with open(path, "rb") as f:
            return f.read()

    def heal_cli(d):
        r = subprocess.run([sys.executable, ENGINE, "--heal-patch"], capture_output=True,
                           text=True, env=dict(os.environ, WHATSAPP_MCP_DIR=d))
        return r.returncode, r.stdout

    p1, p2 = "0001-qr-raw-to-stderr.patch", "0002-group-subject-resolve.patch"
    d1, w.VENDOR_PATCH_FILE = server_dir("upstream", UPSTREAM_V240)
    healed_in = slurp(w.VENDOR_PATCH_FILE)
    ok, msg = w.heal_patch()
    healed = slurp(w.VENDOR_PATCH_FILE).decode("utf-8")
    check("heal-patch on real upstream shape succeeds", ok, msg)
    check("heal-patch applies 0001 (QR_RAW)", "QR_RAW_BEGIN" in healed and p1 + ": applied now" in msg, msg)
    check("heal-patch applies 0002 (group names)", "isPlaceholder" in healed and p2 + ": applied now" in msg, msg)
    check("heal-patch keeps the pre-patch backup", slurp(w.VENDOR_PATCH_FILE + ".bak-prepatch") == healed_in)
    after_first = slurp(w.VENDOR_PATCH_FILE)
    ok, msg = w.heal_patch()
    check("second heal-patch: ok, both already applied, file unchanged",
          ok and msg.count("already applied") == 2 and "applied now" not in msg
          and slurp(w.VENDOR_PATCH_FILE) == after_first, msg)
    check("healed file passes --check's patch diagnosis",
          not any("patch" in p for p in w.vendor_ok()) and w.vendor_notes() == [])

    only1 = UPSTREAM_V240.replace(
        "function printQrToStderr(qr) {\n",
        'function printQrToStderr(qr) {\n    console.error("QR_RAW_BEGIN" + qr + "QR_RAW_END");\n', 1)
    _, w.VENDOR_PATCH_FILE = server_dir("only-0001", only1)
    ok, msg = w.heal_patch()
    check("0002 missing: it alone is applied, 0001 reported as already there",
          ok and p1 + ": already applied" in msg and p2 + ": applied now" in msg
          and "isPlaceholder" in slurp(w.VENDOR_PATCH_FILE).decode("utf-8"), msg)

    drifted = UPSTREAM_V240.replace("// Resolve name if missing", "// Resolve the name lazily")
    d3, w.VENDOR_PATCH_FILE = server_dir("conflict", drifted)
    before = slurp(w.VENDOR_PATCH_FILE)
    ok, msg = w.heal_patch()
    check("conflict -> FAILURE naming the patch", ok is False and p2 + ": CONFLICT" in msg
          and p1 + ": applies cleanly, NOT written" in msg and "applied now" not in msg, msg)
    check("conflict leaves the file byte-identical, no backup",
          slurp(w.VENDOR_PATCH_FILE) == before and not os.path.exists(w.VENDOR_PATCH_FILE + ".bak-prepatch"))
    rc_c, _ = heal_cli(d3)
    check("conflicting heal-patch exits 3", rc_c == 3, "code %s" % rc_c)

    d4, w.VENDOR_PATCH_FILE = server_dir("legacy-fake", "qrcode.generate(qr)")
    ok, msg = w.heal_patch()
    check("unrecognisable server -> heal-patch reports FAILURE", ok is False, msg)
    check("unrecognisable server stays untouched", slurp(w.VENDOR_PATCH_FILE) == b"qrcode.generate(qr)")

    d5, w.VENDOR_PATCH_FILE = server_dir("crlf", UPSTREAM_V240.replace("\n", "\r\n"))
    check("CRLF file is never reported healed unless patches are present",
          w.heal_patch()[0] == ("isPlaceholder" in slurp(w.VENDOR_PATCH_FILE).decode("utf-8")
                                and "QR_RAW_BEGIN" in slurp(w.VENDOR_PATCH_FILE).decode("utf-8")))

    # TMPDIR inside a git worktree: git apply must not adopt that repo (it would ignore paths
    # outside the subdirectory and call a missing patch "already applied").
    enclosing = os.path.join(tmp, "enclosing-repo")
    os.makedirs(enclosing)
    subprocess.run(["git", "init", "-q", enclosing], capture_output=True)
    _, w.VENDOR_PATCH_FILE = server_dir("in-repo-tmp", UPSTREAM_V240)
    with patch.object(tempfile, "tempdir", enclosing):
        ok, msg = w.heal_patch()
    healed = slurp(w.VENDOR_PATCH_FILE).decode("utf-8")
    check("TMPDIR inside a git repo: both patches really applied",
          ok and "QR_RAW_BEGIN" in healed and "isPlaceholder" in healed and msg.count("applied now") == 2, msg)

    w.VENDOR_PATCH_FILE = os.path.join(tmp, "does-not-exist.js")
    check("missing file -> heal-patch reports FAILURE", w.heal_patch()[0] is False)
    with patch.object(w, "PATCH_DIR", os.path.join(tmp, "no-patches-here")):
        _, w.VENDOR_PATCH_FILE = server_dir("no-patch-dir", UPSTREAM_V240)
        check("no patches found -> FAILURE, not a silent success", w.heal_patch()[0] is False)

    import shutil
    bracket = os.path.join(tmp, "kit[3]", "patches")     # glob metacharacters in the checkout path
    shutil.copytree(w.PATCH_DIR, bracket)
    with patch.object(w, "PATCH_DIR", bracket):
        _, w.VENDOR_PATCH_FILE = server_dir("bracket-dir", UPSTREAM_V240)
        ok, msg = w.heal_patch()
        check("checkout path with glob characters: patches still found and applied",
              ok and msg.count("applied now") == 2, msg)

    d6, _ = server_dir("cli", UPSTREAM_V240)
    rc1, out1 = heal_cli(d6)
    rc2, out2 = heal_cli(d6)
    check("CLI: heal-patch on upstream shape exits 0 and names both patches",
          rc1 == 0 and p1 in out1 and p2 in out1, "code %s: %s" % (rc1, out1))
    check("CLI: second run exits 0, both already applied", rc2 == 0 and out2.count("already applied") == 2, out2)
    rc_heal = subprocess.run([sys.executable, ENGINE, "--heal-patch"],
                             capture_output=True, text=True,
                             env=dict(os.environ, WHATSAPP_MCP_DIR=os.path.join(tmp, "nope")))
    check("failed heal-patch exits non-zero", rc_heal.returncode != 0,
          "code %s -- a repair that repaired nothing must not exit 0" % rc_heal.returncode)

    # --- 4. page and status: the whole live loop hangs off these two
    w.WORK = tmp
    w.PAGE = os.path.join(tmp, "index.html")
    w.STATUS = os.path.join(tmp, "status.json")
    w.write_page(1234)
    page = open(w.PAGE, encoding="utf-8").read()
    check("page polls the status", "status.json" in page)
    check("page busts the image cache", "qr.png?t=" in page)
    check("page knows about success", "LINKED" in page)
    w.set_status("QR", generation=7)
    st = json.load(open(w.STATUS, encoding="utf-8"))
    check("status written whole", st["state"] == "QR" and st["generation"] == 7, str(st))
    check("temp file cleaned up", not os.path.exists(w.STATUS + ".tmp"))

    # --- 5. port: first one taken -> sit on the next, do not die
    squat = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squat.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    squat.bind(("127.0.0.1", 8901))
    squat.listen(1)
    httpd, got = w.serve(8901)
    check("busy port -> next one", httpd is not None and got == 8902, "got=%s" % got)
    if httpd:
        httpd.shutdown()
    squat.close()
    src = open(ENGINE, encoding="utf-8").read()
    check("no file:// fallback (the page would lie)", "url = PAGE" not in src)

    # --- 6. REGRESSION (2026-08-05 evening): never kill a LIVE vendor over a pause
    stale_block = src.split("stale = not paired()")[1].split("if paired():")[0]
    check("pause -> honest status, not a kill", "hard_kill" not in stale_block,
          stale_block[:120])
    check("pause -> WAIT state", '"WAIT"' in stale_block)
    check("pause threshold >= 3 minutes", w.STALE_SEC >= 180, "STALE_SEC=%s" % w.STALE_SEC)
    check("page explains the pause", "s.note" in open(w.PAGE, encoding="utf-8").read())

    # --- 7. REGRESSION (2026-08-05 morning): a clean exit is not painted as a crash
    if importlib.util.find_spec("qrcode") is None or importlib.util.find_spec("PIL") is None:
        check("selftest exits 0, not 4", False,
              "qrcode/pillow not installed: pip install qrcode pillow")
    else:
        rc = subprocess.run([sys.executable, ENGINE, "--selftest"], capture_output=True, text=True)
        check("selftest exits 0, not 4", rc.returncode == 0,
              "code %s -- the crash guard is swallowing SystemExit again" % rc.returncode)
    rc2 = subprocess.run([sys.executable, ENGINE, "--check"], capture_output=True, text=True)
    check("check exits meaningfully (0/1), not 4", rc2.returncode in (0, 1),
          "code %s" % rc2.returncode)

    # argparse exits are normal, not crashes.
    for args, expected in [(["--help"], 0), (["--bogus"], 2), (["--port", "abc"], 2)]:
        result = subprocess.run([sys.executable, ENGINE, *args], capture_output=True, text=True)
        check("CLI %s exits %d without CRASH" % (" ".join(args), expected),
              result.returncode == expected and "CRASH:" not in result.stderr,
              "code %s; stderr %s" % (result.returncode, result.stderr))

    # Unexpected exceptions must still be reported as crashes.
    probe = ("import argparse, runpy, sys; from unittest.mock import patch; "
             "p = patch.object(argparse.ArgumentParser, 'parse_args', "
             "side_effect=RuntimeError('synthetic parser failure')); "
             "p.start(); runpy.run_path(sys.argv[1], run_name='__main__')")
    result = subprocess.run([sys.executable, "-c", probe, ENGINE], capture_output=True, text=True)
    check("unexpected parser exception exits 4 with CRASH",
          result.returncode == 4 and "CRASH: RuntimeError: synthetic parser failure" in result.stderr,
          "code %s; stderr %s" % (result.returncode, result.stderr))

    # --- 8. Native absolute paths keep this valid on Windows Python 3.13+ too.
    entry = os.path.abspath(os.path.join(tmp, "isolated", "node_modules", "@sjawhar", "whatsapp-mcp", "dist", "index.js"))
    global_entry = os.path.abspath(os.path.join(tmp, "global", "node_modules", "@sjawhar", "whatsapp-mcp", "dist", "index.js"))
    unrelated = os.path.abspath(os.path.join(tmp, "other", "server.js"))
    def command(*argv):
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    rows = [
        (100, 90, "python3", command("python3", "whatsapp-mcp-kit/pair/wa_qr_live.py")),
        (90, 80, "node", command("node", entry)),
        (80, 1, "bash", "bash -c whatsapp-mcp-kit"),
        (101, 1, "node", command("node", unrelated)),
        (102, 1, "node", command("node", entry, "--http")),
        (103, 1, "node", command("node", entry + ".other")),
        (104, 1, "python3", command("python3", entry)),
    ]
    with patch.object(w, "VENDOR_ENTRY", entry), patch.object(w, "_process_cwd", return_value=None, create=True):
        found = w._server_rows(rows, 100)
        check("native selector excludes self and unrelated, counts real ancestor", found is not None and [p for p, _ in found] == [90, 102], str(found))
        found_global = w._server_rows([(200, 1, "node", command("node", global_entry))], 100)
        check("other installation of same vendor is detected", found_global is not None and [p for p, _ in found_global] == [200], str(found_global))
        alias = os.path.abspath(os.path.join(tmp, "bin", "custom-server-alias"))
        original_realpath = w.os.path.realpath
        def resolved_alias(value):
            return global_entry if os.path.normcase(os.path.abspath(value)) == os.path.normcase(alias) else original_realpath(value)
        with patch.object(w.os.path, "realpath", side_effect=resolved_alias):
            aliased = w._server_rows([(207, 1, "node", command("node", alias, "--http"))], 100)
            check("resolved npm bin alias from other install is detected", aliased is not None and [p for p, _ in aliased] == [207], str(aliased))
        shim = os.path.abspath(os.path.join(tmp, "bin", "whatsapp-mcp.cmd"))
        shimmed = w._server_rows([(208, 1, "node", command("node", shim, "--http"))], 100)
        check("explicit absolute WhatsApp bin name is conservative match", shimmed is not None and [p for p, _ in shimmed] == [208], str(shimmed))
        check("unrelated relative Node and REPL do not block", w._server_rows([(201, 1, "node", "node server.js"), (202, 1, "node", "node")], 100) == [])
        check("hidden Node command needs manual inventory", w._server_rows([(203, 1, "node.exe", "")], 100) is None)
        check("unresolved plausible npm start is UNKNOWN", w._server_rows([(204, 1, "node", "node dist/index.js")], 100) is None)
        check("unrelated relative mjs is not a WhatsApp owner", w._server_rows([(205, 1, "node", "node ./server.mjs")], 100) == [])
    cwd = os.path.dirname(os.path.dirname(entry))
    with patch.object(w, "VENDOR_ENTRY", entry), patch.object(w, "_process_cwd", return_value=cwd, create=True):
        resolved = w._server_rows([(206, 1, "node", "node dist/index.js")], 100)
        check("relative installed entry uses its own process cwd", resolved is not None and [p for p, _ in resolved] == [206], str(resolved))
    listing = "300 1 node " + shlex.quote(entry)
    with patch.object(w.os, "name", "posix"), patch.object(w, "VENDOR_ENTRY", entry), \
         patch.object(w.subprocess, "run", return_value=SimpleNamespace(stdout=listing, returncode=0)):
        parsed = w.live_nodes()
        check("POSIX ps parses pid ppid and argv without comm column", parsed is not None and [p for p, _ in parsed] == [300], str(parsed))
    spaced_listing = "301 1 /Applications/My Runtime/node " + shlex.quote(entry)
    with patch.object(w.os, "name", "posix"), patch.object(w, "VENDOR_ENTRY", entry), \
         patch.object(w.subprocess, "run", return_value=SimpleNamespace(stdout=spaced_listing, returncode=0)):
        parsed = w.live_nodes()
        check("POSIX executable path with spaces does not hide owner", parsed is not None and [p for p, _ in parsed] == [301], str(parsed))
    with patch.object(w.os, "name", "posix"), \
         patch.object(w.subprocess, "run", return_value=SimpleNamespace(stdout="", returncode=1)):
        check("failed process inventory is UNKNOWN not empty", w.live_nodes() is None)
    with patch.object(w, "paired", return_value=False), patch.object(w, "vendor_ok", return_value=[]), \
         patch.object(w, "WORK", tmp), \
         patch.object(w, "live_nodes", return_value=[(102, "node test")]), \
         patch.object(w, "hard_kill") as killer, patch.object(w, "serve", return_value=(None, None)):
        rc_force = w.pair(1234, 1, True, False)
        check("force never kills a foreign process", rc_force == 3 and not killer.called)
    with patch.object(w, "paired", return_value=False), patch.object(w, "vendor_ok", return_value=[]), \
         patch.object(w, "WORK", tmp), \
         patch.object(w, "live_nodes", return_value=None), patch.object(w, "serve") as server:
        try:
            rc_unknown = w.pair(1234, 1, False, False)
        except TypeError:
            rc_unknown = -1
        check("unknown inventory refuses pairing before server start", rc_unknown == 3 and not server.called)

    # --- 7. REGRESSION (issue #6): a respawn must not show the dead bridge's code again
    rendered, states = _respawn_case(tmp, "CODE-2")
    check("respawn: the dead bridge's code is not rendered again",
          rendered == ["CODE-1", "CODE-2"], "rendered=%s" % rendered)
    after_boot = states[[i for i, s in enumerate(states) if s[0] == "BOOT" and s[1] == 1][0]:]
    check("respawn: the page leaves BOOT only when the new code arrives",
          [s for s in after_boot if s[0] == "QR"][:1] == [("QR", 2)], str(after_boot))
    check("respawn: the new code is generation 2",
          states[-1][1] == 2 or any(s == ("QR", 2) for s in states), str(states[-3:]))

    rendered_same, states_same = _respawn_case(tmp, "CODE-1")
    check("respawn: the same string after a respawn is still a new code",
          rendered_same == ["CODE-1", "CODE-1"] and any(s == ("QR", 2) for s in states_same),
          "rendered=%s states=%s" % (rendered_same, states_same[-3:]))

    print("\n" + ("ALL GREEN (%d checks)" % len(RAN) if not FAILS
                  else "RED (%d of %d): %s" % (len(FAILS), len(RAN), ", ".join(FAILS))))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
