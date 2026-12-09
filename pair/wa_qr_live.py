#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wa_qr_live.py -- link WhatsApp to this machine through a LIVE local QR page.

WHY THIS EXISTS. Linking a WhatsApp companion device is the one step that cannot be
automated: the code must be scanned by the phone that owns the account. Everything
*around* that scan can and should be one command -- and the code itself has to be a
picture in a browser that refreshes itself.

WHY A PAGE AND NOT THE TERMINAL (field-measured 2026-06-15):
  * the ASCII QR the server prints is unscannable mosaic in most Windows terminal fonts;
  * a QR lives ~18-20 seconds. Scanning an EXPIRED one makes the phone say
    "check your connection and try again later" -- that is NOT a network problem, it is
    a stale code. The page redraws every ~2s, so you always scan a fresh one;
  * a non-technical owner needs a window to look at, not a scrollback to squint at.

WHAT IT DOES:
  1. checks the environment (server present, QR_RAW patch in dist/whatsapp.js, qrcode module);
  2. starts ONE server client and never closes its stdin -- an MCP stdio server shuts
     itself down the moment stdin closes ("stdin closed -- shutting down");
  3. scrapes the raw QR string out of the server log, renders a PNG, writes status.json;
  4. serves a local page: QR + status + generation counter (markup generated here, one source);
  5. detects persisted account/identity state -> page says "done", bridge is killed,
     process exits 0.

EXIT CODES: 0 = linked · 1 = timeout / QR never arrived · 2 = already linked, nothing to do ·
  3 = environment not ready (no server / no patch / no qrcode / no free port) · 4 = crash.

TROUBLESHOOTING:
  * "no QR in 90s" -> look at server.log: no QR_RAW_BEGIN there means the vendor patch is
    gone (any `npm update` removes it) -> run with --heal-patch;
  * two clients on one link can conflict. Preflight detects verified Node entrypoints
    and refuses a duplicate; --force is disabled because account ownership is unknown;
  * on Windows terminate()/kill() does not reliably kill a node child -> we use taskkill /F /T.

Requires: python3 with `qrcode` + `pillow` (pip install qrcode pillow), node in PATH,
and the WhatsApp MCP server installed (npm install --save-exact @sjawhar/whatsapp-mcp@2.4.0,
with WHATSAPP_MCP_DIR pointing to the package folder).
Part of https://github.com/tonydzi/whatsapp-mcp-kit -- MIT.
"""
import argparse
import datetime as dt
import functools
import glob
import http.server
import json
import os
import re
import shlex
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

HOME = os.path.expanduser("~")
PKG = os.path.join("@sjawhar", "whatsapp-mcp")


def _find_vendor_dir():
    """Where the WhatsApp MCP server lives. Env override wins, then `npm root -g`,
    then the usual per-OS global install locations. We never hardcode one machine."""
    env = os.environ.get("WHATSAPP_MCP_DIR")
    if env:
        return env
    candidates = []
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if npm:
        try:
            root = subprocess.run([npm, "root", "-g"], capture_output=True, text=True,
                                  timeout=60).stdout.strip()
            if root:
                candidates.append(os.path.join(root, PKG))
        except Exception:
            pass
    candidates += [
        os.path.join(HOME, "AppData", "Roaming", "npm", "node_modules", PKG),   # Windows
        os.path.join("/usr", "local", "lib", "node_modules", PKG),              # macOS/Linux
        os.path.join(HOME, ".npm-global", "lib", "node_modules", PKG),
        os.path.join(HOME, "node_modules", PKG),
    ]
    for c in candidates:
        if os.path.exists(os.path.join(c, "dist", "index.js")):
            return c
    return candidates[0] if candidates else ""


def _auth_dir():
    """Must match the server's own paths.js:
    (XDG_DATA_HOME or ~/.local/share)/whatsapp-mcp/auth_info"""
    env = os.environ.get("WHATSAPP_MCP_AUTH_DIR")
    if env:
        return env
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share")
    return os.path.join(data_home, "whatsapp-mcp", "auth_info")


VENDOR_DIR = _find_vendor_dir()
VENDOR_ENTRY = os.path.join(VENDOR_DIR, "dist", "index.js")
VENDOR_PATCH_FILE = os.path.join(VENDOR_DIR, "dist", "whatsapp.js")
PATCH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "patches")
AUTH_DIR = _auth_dir()
CREDS = os.path.join(AUTH_DIR, "creds.json")
WORK = os.environ.get("WA_QR_WORK_DIR") or os.path.join(HOME, ".whatsapp-mcp-kit")
LOG = os.path.join(WORK, "server.log")
QR_PNG = os.path.join(WORK, "qr.png")
QR_TXT = os.path.join(WORK, "qr_string.txt")
STATUS = os.path.join(WORK, "status.json")
PAGE = os.path.join(WORK, "index.html")
DEFAULT_PORT = 8799
STALE_SEC = 180        # how long we wait before SAYING there is a pause (never killing!)
QR_RE = re.compile(r"QR_RAW_BEGIN(.*?)QR_RAW_END", re.S)


# ---------------------------------------------------------------- state
def paired():
    """Structural pairing evidence, never a current-connection health check.

    A pairing-code request can create a nonempty file with me.id before the user
    enters the code. registered alone is also not a reliable oracle. Require the
    persisted account and Signal identities; signature verification and fresh
    inbound readback remain outside this local shape check.
    """
    try:
        with open(CREDS, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return (isinstance(data, dict)
            and isinstance(data.get("account"), dict) and bool(data["account"])
            and isinstance(data.get("signalIdentities"), list)
            and bool(data["signalIdentities"]))


def _read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _read_from(path, offset):
    """Text written to path after byte offset (undecodable bytes dropped)."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", "ignore")
    except OSError:
        return ""


def vendor_ok():
    problems = []
    if not os.path.exists(VENDOR_ENTRY):
        problems.append("server not found: %s (install @sjawhar/whatsapp-mcp@2.4.0 with "
                        "--save-exact and set WHATSAPP_MCP_DIR)" % VENDOR_ENTRY)
    else:
        src = _read(VENDOR_PATCH_FILE)
        if "QR_RAW_BEGIN" not in src:
            problems.append("QR_RAW patch missing from dist/whatsapp.js (any npm update wipes "
                            "it) -> run with --heal-patch")
    try:
        import qrcode  # noqa: F401
    except Exception:
        problems.append("no qrcode module for this python: pip install qrcode pillow")
    if not shutil.which("node"):
        problems.append("node is not in PATH")
    return problems


def vendor_notes():
    """Diagnostics that do not gate pairing: a missing group-name patch only affects chat names."""
    if os.path.exists(VENDOR_ENTRY) and "isPlaceholder" not in _read(VENDOR_PATCH_FILE):
        return ["group-name patch (0002) missing from dist/whatsapp.js (groups show as numbers; "
                "pairing still works) -> run with --heal-patch"]
    return []


def _process_cwd(pid):
    """Linux can resolve a relative entrypoint without guessing our own cwd.

    Other platforms or inaccessible processes return unknown; never infer it.
    """
    try:
        return os.readlink("/proc/%d/cwd" % pid)
    except OSError:
        return None


def _server_rows(rows, self_pid):
    """Conservative exact Node entrypoint detection; never a permission to kill.

    rows are (pid, parent_pid, executable_name, command_line). Account ownership
    cannot be proved from argv, so callers refuse rather than kill other clients.
    """
    target = os.path.normcase(os.path.realpath(VENDOR_ENTRY))
    found = []
    unresolved = False
    def is_server_script(arg):
        resolved = os.path.realpath(arg)
        return (any(value.replace("\\", "/").lower().endswith("/@sjawhar/whatsapp-mcp/dist/index.js")
                    for value in (arg, resolved))
                or os.path.normcase(resolved) == target
                or os.path.basename(arg).lower() in ("whatsapp-mcp", "whatsapp-mcp.cmd"))

    for pid, _, executable, command in rows:
        if pid == self_pid:
            continue
        named_node = os.path.basename(executable).lower() in ("node", "nodejs", "node.exe")
        wa_hint = "whatsapp-mcp" in command.lower()
        if not command.strip():
            unresolved |= named_node  # hidden Windows CommandLine needs manual inspection
            continue
        try:
            argv = shlex.split(command, posix=(os.name != "nt"))
        except ValueError:
            unresolved |= wa_hint
            continue
        if not argv:
            continue
        argv = [arg.strip('"') for arg in argv]
        argv_node = os.path.basename(argv[0]).lower() in ("node", "nodejs", "node.exe")
        if not named_node and not argv_node:
            # Non-Node helpers mentioning this kit must not block themselves.
            # An ambiguous POSIX executable with a vendor hint is still unknown.
            unresolved |= not executable and wa_hint
            continue
        matched = False
        for arg in argv[1:]:
            if os.path.isabs(arg):
                matched |= is_server_script(arg)
                continue
            relative = arg.replace("\\", "/").lower()
            plausible = "whatsapp-mcp" in relative or relative in ("dist/index.js", "./dist/index.js")
            if not plausible:
                continue
            cwd = _process_cwd(pid)
            if cwd:
                matched |= is_server_script(os.path.join(cwd, arg))
            else:
                unresolved = True
        if matched:
            found.append((pid, command))
    return None if unresolved else found


def live_nodes():
    """Verified entrypoint rows or None if inventory failed. Never broad pgrep."""
    try:
        if os.name != "nt":
            result = subprocess.run(["ps", "-eo", "pid=,ppid=,args="],
                                    capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                return None
            rows = []
            for line in result.stdout.splitlines():
                fields = line.split(None, 2)
                if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
                    try:
                        argv = shlex.split(fields[2])
                        executable = argv[0] if argv else ""
                        # macOS ps may render an executable path with unquoted
                        # spaces. Recover only a prefix ending in the Node binary.
                        for width in range(1, min(len(argv), 8) + 1):
                            candidate = " ".join(argv[:width])
                            if os.path.basename(candidate).lower() in ("node", "nodejs", "node.exe"):
                                executable = candidate
                                break
                    except ValueError:
                        executable = ""
                    rows.append((int(fields[0]), int(fields[1]), executable, fields[2]))
        else:
            ps = ("Get-CimInstance Win32_Process | "
                  "Select-Object ProcessId,ParentProcessId,Name,CommandLine | ConvertTo-Json -Compress")
            result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                                    capture_output=True, text=True, timeout=45)
            if result.returncode != 0:
                return None
            values = json.loads(result.stdout or "[]")
            values = [values] if isinstance(values, dict) else values
            rows = [(int(x["ProcessId"]), int(x["ParentProcessId"]), x.get("Name") or "",
                     x.get("CommandLine") or "") for x in values]
        return _server_rows(rows, os.getpid())
    except Exception:
        return None


def hard_kill(pid):
    """On Windows terminate()/kill() does not reliably take the node child down ->
    orphans pile up and the NEXT run becomes a second client on the link.

    Never raises: this runs in a `finally`, and a failed cleanup must not overwrite the
    real return code with a crash (an exit code that lies is worse than a stray process).
    """
    cmd = (["taskkill", "/F", "/T", "/PID", str(pid)] if os.name == "nt"
           else ["kill", "-9", str(pid)])
    try:
        subprocess.run(cmd, capture_output=True, timeout=30)
    except Exception as e:
        print("could not kill pid %s (%s: %s) -- check for a stray client before the next run"
              % (pid, type(e).__name__, e), file=sys.stderr)


def _git_apply(args, patch, cwd):
    """Run `git apply <args> <patch>` in cwd. Returns (ok, stderr text). git apply works on a
    plain folder, which is what an npm install is (patches/README.md)."""
    # cwd is a scratch dir: stop git from discovering an enclosing repository (a TMPDIR inside
    # a worktree), where `git apply` silently ignores paths outside the subdirectory.
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
    env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.abspath(cwd))
    try:
        r = subprocess.run(["git", "apply"] + args + [patch], cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=60)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)
    return r.returncode == 0, (r.stderr or "").strip()


def heal_patch():
    """Re-apply every patches/*.patch (filename order) to the installed server.

    Each patch is classified: already applied (`git apply --check --reverse` passes),
    applied now (`--check` passes, then apply), or CONFLICT (neither). All of it is done
    on a temporary copy first; the real file is written only when no patch conflicts, so
    a conflict leaves it untouched. A `.bak-prepatch` backup is made before that write.

    Returns (ok, message); the message lists every patch with its outcome. The caller turns
    `ok` into the exit code -- a repair tool that exits 0 after repairing nothing is exactly
    the false silence this kit is about.
    """
    if not os.path.isfile(VENDOR_PATCH_FILE):
        return False, "file not found: " + VENDOR_PATCH_FILE
    patches = sorted(glob.glob(os.path.join(glob.escape(PATCH_DIR), "*.patch")))
    if not patches:
        return False, "no patches found in " + PATCH_DIR
    if not shutil.which("git"):
        return False, "git is not in PATH (needed for `git apply`)"
    lines, conflicts, changed = [], 0, False
    work = tempfile.mkdtemp(prefix="wa_heal_")
    try:
        staged = os.path.join(work, "dist", "whatsapp.js")   # the layout the patches target
        os.makedirs(os.path.dirname(staged))
        shutil.copyfile(VENDOR_PATCH_FILE, staged)
        for patch in patches:
            name = os.path.basename(patch)
            if _git_apply(["--check", "--reverse"], patch, work)[0]:
                lines.append("%s: already applied" % name)
                continue
            ok, why = _git_apply(["--check"], patch, work)
            if ok:
                ok, why = _git_apply([], patch, work)
            if ok:
                changed = True
                lines.append("%s: applied now" % name)
            else:
                conflicts += 1
                lines.append("%s: CONFLICT, not applied -- %s" % (name, why.splitlines()[0] if why else "git apply failed"))
        if conflicts:
            lines = [l.replace(": applied now", ": applies cleanly, NOT written") for l in lines]
            lines.append("%d patch(es) conflict; %s left untouched -- re-apply by hand "
                         "(patches/README.md)" % (conflicts, VENDOR_PATCH_FILE))
            return False, "\n".join(lines)
        if changed:
            shutil.copyfile(VENDOR_PATCH_FILE, VENDOR_PATCH_FILE + ".bak-prepatch")
            shutil.copyfile(staged, VENDOR_PATCH_FILE)
            with open(staged, "rb") as want, open(VENDOR_PATCH_FILE, "rb") as got:
                if want.read() != got.read():          # prove it, don't assume it
                    return False, "\n".join(lines + ["write went through but the file differs "
                                                     "from the patched copy -- check permissions"])
            lines.append("backup next to it: .bak-prepatch")
        return True, "\n".join(lines)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- page
def write_page(port):
    """The page is generated HERE (single source of markup) into the work folder."""
    html = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>WhatsApp - link a device</title>
<style>
 body{margin:0;background:#0b141a;color:#e9edef;font-family:Segoe UI,Arial,sans-serif;
      display:flex;flex-direction:column;align-items:center;justify-content:center;
      min-height:100vh;text-align:center;padding:18px}
 h1{font-size:23px;margin:0 0 6px} p{margin:3px 0;color:#8696a0;font-size:15px}
 b{color:#e9edef}
 .card{background:#fff;padding:16px;border-radius:16px;margin:16px 0 10px;
       box-shadow:0 8px 30px rgba(0,0,0,.45)}
 img{width:360px;height:360px;display:block}
 .st{font-size:16px;font-weight:600;margin-top:6px}
 .ok{color:#00a884} .warn{color:#e8a33d} .dim{color:#8696a0;font-size:13px}
 .done .card{opacity:.25}
</style></head>
<body>
 <h1>Link WhatsApp</h1>
 <p>phone -> WhatsApp -> <b>Settings</b> -> <b>Linked devices</b> -> <b>Link a device</b></p>
 <p>point the camera at the code below. it refreshes itself -- scan the one you see now</p>
 <div class="card"><img id="qr" src="qr.png" alt="QR"></div>
 <div class="st" id="st">starting the bridge...</div>
 <div class="dim" id="sub"></div>
<script>
 async function tick(){
  try{
   const r = await fetch('status.json?t='+Date.now(), {cache:'no-store'});
   const s = await r.json();
   const st = document.getElementById('st'), sub = document.getElementById('sub');
   if(s.state === 'LINKED'){
     document.body.classList.add('done');
     st.innerHTML = '<span class="ok">done - device linked. you can close this window</span>';
     sub.textContent = 'stored pairing state found; now verify a new incoming test message from your MCP client';
     return;                                   // nothing left to poll
   }
   if(s.state === 'QR'){
     document.getElementById('qr').src = 'qr.png?t=' + Date.now();
     st.textContent = 'waiting for the scan...';
     sub.textContent = 'code #' + s.generation + ' at ' + s.qr_at + ' - lives ~20s, this page always shows the freshest';
   } else if(s.state === 'TIMEOUT'){
     st.innerHTML = '<span class="warn">timed out, the code is no longer refreshing</span>';
     sub.textContent = 'restart: python wa_qr_live.py';
   } else {
     st.textContent = s.note || 'starting the bridge...';
   }
  }catch(e){}
  setTimeout(tick, 2000);
 }
 tick();
</script></body></html>
"""
    with open(PAGE, "w", encoding="utf-8") as f:
        f.write(html)


def set_status(state, **extra):
    row = {"state": state, "at": dt.datetime.now().strftime("%H:%M:%S")}
    row.update(extra)
    tmp = STATUS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:      # atomic: the page never sees half a file
        json.dump(row, f, ensure_ascii=False)
    os.replace(tmp, STATUS)


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):                        # don't spam the caller's stdout
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, max-age=0")
        super().end_headers()


def serve(port):
    """Bring the page up. Returns (httpd, real_port) or (None, None).

    We do NOT pre-check the port: between the check and the bind another process can
    take it (TOCTOU). We just try to sit down, and move one seat over if it is taken.
    There is deliberately no file:// fallback -- from the file scheme the browser cannot
    read status.json, so the page would forever claim "starting the bridge" while the
    code was in fact rotating. A page that lies is worse than a page that fails.
    """
    handler = functools.partial(Quiet, directory=WORK)
    for cand in range(port, port + 6):
        try:
            httpd = socketserver.ThreadingTCPServer(("127.0.0.1", cand), handler)
        except OSError:
            continue
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, cand
    return None, None


# ---------------------------------------------------------------- main
def render(code):
    import qrcode
    qrcode.make(code, box_size=10, border=3).save(QR_PNG)


def open_in_browser(url):
    try:
        if os.name == "nt":
            os.startfile(url)                                  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
    except Exception:
        pass


def pair(port, timeout_sec, force, open_page):
    os.makedirs(WORK, exist_ok=True)
    if paired():
        print("STORED PAIRING STATE -- no automatic re-scan (state at %s)." % CREDS)
        print("Current connectivity is not verified: test a new incoming message through your owner.")
        return 2
    problems = vendor_ok()
    if problems:
        print("ENVIRONMENT NOT READY:")
        for p in problems:
            print("  * " + p)
        return 3
    if force:
        print("--force is deprecated and cannot kill foreign clients; normal duplicate checks still apply.")
    others = live_nodes()
    if others is None:
        print("PROCESS INVENTORY UNKNOWN -- refusing to start another WhatsApp client.")
        return 3
    if others:
        print("%d WhatsApp client(s) ALREADY RUNNING -- a second one on the same link"
              % len(others))
        print("may conflict with this link. Account ownership is unknown: coordinate its supervisor; do not force-kill:")
        for pid, cmd in others:
            print("  pid=%s %s" % (pid, cmd[:90]))
        return 3
    write_page(port)
    set_status("BOOT", note="starting the bridge...", generation=0)
    for old in (QR_PNG, QR_TXT):
        if os.path.exists(old):
            os.remove(old)

    httpd, real_port = serve(port)
    if httpd is None:
        print("PORTS %d-%d ARE TAKEN -- no page, and without it there is nowhere to look"
              % (port, port + 5))
        print("at the code (opening the file directly cannot work: the page must read status).")
        print("Free a port or run with --port 9100.")
        return 3
    url = "http://127.0.0.1:%d/" % real_port
    if real_port != port:
        print("port %d was busy -- page is on %d" % (port, real_port))
    log = open(LOG, "w", encoding="utf-8")
    # stdin=PIPE and NEVER closed: an MCP stdio server kills itself once stdin closes
    child = subprocess.Popen([shutil.which("node"), VENDOR_ENTRY],
                             stdin=subprocess.PIPE, stdout=log, stderr=log)
    print("PAGE: %s" % url)
    print("bridge pid=%s, waiting for a QR... (timeout %ss)" % (child.pid, timeout_sec))
    if open_page:
        open_in_browser(url)

    last, gen, deadline = None, 0, time.time() + timeout_sec
    last_qr_at, respawns = time.time(), 0
    # Only output written since this offset belongs to the current child: a code
    # printed by a dead bridge must not be shown again after a respawn.
    qr_offset, fresh_child = 0, True
    try:
        while time.time() < deadline:
            # A pause between codes is NORMAL, not a fault: the server emits a code, waits,
            # then reconnects on its own. FIELD MEASUREMENT 2026-08-05: killing a LIVE
            # client to "fix" the pause is harmful. Hands-off run = 17 codes in a row;
            # the run with three "helpful" restarts = 2 codes per client and a dead end
            # in 4 minutes -- WhatsApp visibly throttles frequent reconnects. So we never
            # touch a living process: we only tell the page honestly that it is a pause.
            # We respawn a CORPSE only.
            stale = not paired() and time.time() - last_qr_at > STALE_SEC
            if stale and child.poll() is None:
                set_status("WAIT", generation=gen,
                           note="bridge is reconnecting, a fresh code is coming")
            if paired():
                set_status("LINKED", generation=gen)
                print("LINKED: account and identity state saved; verify fresh inbound separately.")
                time.sleep(4)                    # let the page show "done"
                return 0
            blocks = QR_RE.findall(_read_from(LOG, qr_offset))
            # In a new child's own output the first code is new even when it is
            # the same string as the one the dead bridge printed.
            if blocks and (fresh_child or blocks[-1] != last):
                last = blocks[-1]
                fresh_child = False
                gen += 1
                with open(QR_TXT, "w", encoding="ascii", errors="ignore") as f:
                    f.write(last)
                render(last)
                last_qr_at = time.time()
                set_status("QR", generation=gen,
                           qr_at=dt.datetime.now().strftime("%H:%M:%S"))
            if child.poll() is not None and not paired():
                if respawns < 3:                 # raise the dead, never touch the living
                    respawns += 1
                    set_status("BOOT", generation=gen,
                               note="bridge died, restarting (%d/3)" % respawns)
                    child = subprocess.Popen([shutil.which("node"), VENDOR_ENTRY],
                                             stdin=subprocess.PIPE, stdout=log, stderr=log)
                    # Read only what the new child writes: keep the last code
                    # and the generation, but start a fresh window.
                    log.flush()
                    qr_offset = os.path.getsize(LOG) if os.path.exists(LOG) else 0
                    fresh_child = True
                    last_qr_at = time.time()
                    print("bridge died -- restarted (%d/3), pid=%s" % (respawns, child.pid),
                          flush=True)
                    continue
                set_status("TIMEOUT", note="bridge keeps dying (code %s)" % child.returncode)
                print("BRIDGE DIED %d times, code %s -- see %s"
                      % (respawns + 1, child.returncode, LOG), flush=True)
                return 1
            time.sleep(1.5)
        set_status("TIMEOUT", generation=gen)
        print("TIMEOUT after %ss: showed %d code(s), no scan." % (timeout_sec, gen))
        return 1
    finally:
        hard_kill(child.pid)                     # not one stray client left behind
        log.close()


def check():
    print("linked          : %s  (%s)" % ("YES" if paired() else "NO", CREDS))
    print("server dir      : %s" % (VENDOR_DIR or "<not found>"))
    probs = vendor_ok()
    print("environment     : " + ("ok" if not probs else "; ".join(probs)))
    notes = vendor_notes()
    if notes:
        print("note            : " + "; ".join(notes))
    nodes = live_nodes()
    print("live clients    : " + ("UNKNOWN (inventory failed)" if nodes is None else
          "%d%s" % (len(nodes), (" (pids %s)" % [p for p, _ in nodes]) if nodes else "")))
    st = _read(STATUS)
    print("last run        : " + (st.strip() or "no status.json yet"))
    return 0 if paired() else 1


def selftest():
    """Runs without a phone, without network, without the server installed:
    proves the part is CAPABLE of working."""
    ok = True
    os.makedirs(WORK, exist_ok=True)
    write_page(DEFAULT_PORT)
    for probe, why in [(os.path.exists(PAGE), "page is generated"),
                       ("status.json" in _read(PAGE), "page polls the status"),
                       (callable(render), "QR renderer present")]:
        print(("  ok  " if probe else "  FAIL") + "  " + why)
        ok &= bool(probe)
    try:
        render("selftest-payload")
        good = os.path.getsize(QR_PNG) > 200
    except Exception as e:
        good = False
        print("  FAIL  renderer crashed: " + str(e))
    print(("  ok  " if good else "  FAIL") + "  PNG is drawn")
    ok &= good
    set_status("BOOT", note="selftest")
    print(("  ok  " if os.path.exists(STATUS) else "  FAIL") + "  status.json is written")
    for f in (QR_PNG, QR_TXT, STATUS):
        if os.path.exists(f):
            os.remove(f)
    print("SELFTEST " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def main():
    # We are often started in the background: without line buffering the page URL is
    # invisible until the whole run ends (measured: 5 minutes of empty output).
    try:
        sys.stdout.reconfigure(line_buffering=True, encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="diagnose, no side effects")
    ap.add_argument("--selftest", action="store_true", help="verify the part without a phone")
    ap.add_argument("--heal-patch", action="store_true", help="restore the QR_RAW patch")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--timeout-sec", type=int, default=900)
    ap.add_argument("--force", action="store_true", help="deprecated; refuses foreign process termination")
    ap.add_argument("--no-open", action="store_true", help="do not open the browser")
    a = ap.parse_args()
    if a.check:
        return check()
    if a.selftest:
        return selftest()
    if a.heal_patch:
        ok, msg = heal_patch()
        print(msg)
        return 0 if ok else 3      # 3 = environment not ready, same as a missing patch
    return pair(a.port, a.timeout_sec, a.force, not a.no_open)


if __name__ == "__main__":
    # Crash guard: the death of a tool must not look like "it found a problem".
    # SystemExit must NOT be caught -- it IS our normal return code (the first version
    # of this guard painted every clean exit as 4, including a PASSing selftest).
    try:
        rc = main()
    except KeyboardInterrupt:
        rc = 1
    except SystemExit:
        raise
    except BaseException as e:
        print("CRASH: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        rc = 4
    sys.exit(rc)
