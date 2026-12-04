"""Install Claude Lens into Claude Code's settings, and run the receiver as a service.

    python install.py hook install                # SessionEnd, SubagentStop, StopFailure, SessionStart
    python install.py hook install --events SessionEnd
    python install.py hook uninstall
    python install.py otel install [--port 4318] [--log-prompts] [--force]
    python install.py otel uninstall
    python install.py service install [--name N] [--port N] [--db PATH]
    python install.py service uninstall

Every subcommand takes --dry-run (say what would happen, write nothing) and
the settings ones take --settings PATH (default: settings.json inside
$CLAUDE_CONFIG_DIR or ~/.claude).

Rules for touching a file that is not ours (borrowed from the sibling Rust
project that already made these mistakes once):

- A settings file that is not valid JSON, or not a JSON object, is refused and
  left alone. It is never read as empty: that would write `{}` over it.
- Every write is preceded by a timestamped backup beside the file
  (settings.json.claude-lens-YYYYMMDD-HHMMSS.bak); the newest five are kept.
- The write itself is a temp file in the same folder and an os.replace,
  retried with backoff because Windows refuses a rename while another process
  has the target open.
- Only entries recognised as ours are touched: a hook whose command or args
  name session_end_hook.*, an env key we would write with the value we would
  write. A hooks value that is not an object, or an event value that is not a
  list, is skipped with a message rather than replaced.
- Running it twice changes nothing the second time, and writes no backup.

Standard library only; console output is ASCII.
"""
import argparse
import datetime
import json
import ntpath
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import sources  # noqa: E402

HOOK_SCRIPT = os.path.join(HERE, "hooks", "session_end_hook.py")
RECEIVER = os.path.join(HERE, "receiver.py")
OUR_MARK = "session_end_hook"          # in the command or args of every entry
BACKUP_TAG = ".claude-lens-"
KEEP_BACKUPS = 5
DEFAULT_PORT = 4318
DEFAULT_SERVICE_NAME = "ClaudeLensReceiver"
SYSTEMD_UNIT = "claude-lens-receiver.service"


class InstallError(Exception):
    """A refusal the user should read; main() prints it and exits non-zero."""


# ---------------------------------------------------------------------------
# settings.json: read, back up, write
# ---------------------------------------------------------------------------

def default_settings_path():
    return os.path.join(sources.primary_dir(), "settings.json")


def load_settings(path):
    """The settings object, {} when the file does not exist.

    Raises InstallError for anything that is not a JSON object; an unreadable
    file is never treated as an empty one.
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise InstallError("cannot read %s: %s" % (path, e))
    try:
        data = json.loads(text)
    except ValueError as e:
        raise InstallError("%s is not valid JSON (%s). Fix it by hand before "
                           "installing; nothing was changed." % (path, e))
    if not isinstance(data, dict):
        raise InstallError("%s holds JSON that is not an object. Fix it by "
                           "hand before installing; nothing was changed."
                           % path)
    return data


def dump(settings):
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def make_backup(path, now=None):
    """Copy path to path.claude-lens-<stamp>.bak and return the new name.

    The stamp is to the second and names sort by time, so a collision (two
    writes in one second) takes the next free second rather than a suffix
    that would sort before its predecessor.
    """
    when = now or datetime.datetime.now()
    while True:
        name = "%s%s%s.bak" % (path, BACKUP_TAG, when.strftime("%Y%m%d-%H%M%S"))
        if not os.path.exists(name):
            break
        when += datetime.timedelta(seconds=1)
    with open(path, "rb") as src, open(name, "wb") as dst:
        dst.write(src.read())
    return name


def prune_backups(path, keep=KEEP_BACKUPS):
    folder = os.path.dirname(os.path.abspath(path))
    prefix = os.path.basename(path) + BACKUP_TAG
    try:
        names = sorted(n for n in os.listdir(folder)
                       if n.startswith(prefix) and n.endswith(".bak"))
    except OSError:
        return []
    gone = names[:max(0, len(names) - keep)]
    for n in gone:
        try:
            os.remove(os.path.join(folder, n))
        except OSError:
            pass
    return gone


def write_atomic(path, text, attempts=6, delay=0.05):
    """Temp file beside path, then os.replace, retried on PermissionError."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".claude-lens-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for i in range(attempts):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == attempts - 1:
                    raise
                time.sleep(delay * (2 ** i))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def save_settings(path, settings, before, say, dry_run):
    """Write settings if (and only if) they differ from `before`."""
    if settings == before:
        say("settings: already up to date, nothing written (%s)" % path)
        return False
    if dry_run:
        say("settings: would write %s" % path)
        return False
    if os.path.exists(path):
        say("backup  : " + make_backup(path))
    write_atomic(path, dump(settings))
    for old in prune_backups(path):
        say("pruned  : " + old)
    say("settings: wrote %s" % path)
    return True


# ---------------------------------------------------------------------------
# hooks
# ---------------------------------------------------------------------------

# event -> (matcher, async, timeout seconds).
#
# SessionEnd is deliberately NOT async. Measured on Claude Code 2.1.336 with a
# probe hook that sleeps 5 s: an async SessionEnd hook is killed when the CLI
# exits (the probe never reached its end marker), while a synchronous one with
# a `timeout` makes the CLI wait for it and finishes. So SessionEnd keeps the
# per-hook timeout (up to 60 s) that lifts the 1.5 s shutdown budget. The
# others fire while the CLI is still running and take milliseconds.
HOOK_EVENTS = {
    "SessionEnd": (None, False, 60),
    "SubagentStop": (None, True, 30),
    "StopFailure": (None, True, 30),
    "SessionStart": ("resume|fork", True, 30),
}
DEFAULT_EVENTS = tuple(HOOK_EVENTS)


def hook_entry(event, python, script, db=None):
    matcher, is_async, timeout = HOOK_EVENTS[event]
    args = [script]
    if db:
        args += ["--db", db]
    hook = {"type": "command", "command": python, "args": args,
            "timeout": timeout}
    if is_async:
        hook["async"] = True
    block = {"hooks": [hook]}
    if matcher:
        block["matcher"] = matcher
    return block


def is_ours(block):
    """A hook block with any hook that runs session_end_hook.*"""
    if not isinstance(block, dict):
        return False
    inner = block.get("hooks")
    if not isinstance(inner, list):
        return False
    for h in inner:
        if not isinstance(h, dict):
            continue
        cmd = h.get("command")
        args = h.get("args")
        texts = [cmd] if isinstance(cmd, str) else []
        if isinstance(args, list):
            texts += [a for a in args if isinstance(a, str)]
        if any(OUR_MARK in t.lower() for t in texts):
            return True
    return False


def apply_hooks(settings, uninstall, events, python, script, db=None):
    """Edit settings in place; return the list of human-readable changes."""
    changes = []
    hooks = settings.get("hooks")
    if hooks is None:
        if uninstall:
            return changes
        hooks = {}
    elif not isinstance(hooks, dict):
        return ["SKIP hooks: the existing value is not an object, left alone"]
    if uninstall:
        targets = list(hooks)          # ours may be under any event
    else:
        targets = list(events)
    for event in targets:
        current = hooks.get(event)
        if current is None:
            current = []
        elif not isinstance(current, list):
            changes.append("SKIP %s: the existing value is not a list, "
                           "left alone" % event)
            continue
        kept_idx = [i for i, b in enumerate(current) if not is_ours(b)]
        n_ours = len(current) - len(kept_idx)
        if uninstall:
            if not n_ours:
                continue
            rest = [current[i] for i in kept_idx]
            if rest:
                hooks[event] = rest
            else:
                del hooks[event]
            changes.append("remove %s (%d entr%s)"
                           % (event, n_ours, "y" if n_ours == 1 else "ies"))
            continue
        want = hook_entry(event, python, script, db)
        if n_ours == 1 and current[[i for i in range(len(current))
                                    if i not in kept_idx][0]] == want:
            continue                   # already exactly right
        # Keep our entry where the first of ours stood, drop duplicates.
        first_ours = next(i for i in range(len(current)) if i not in kept_idx) \
            if n_ours else None
        out = []
        placed = False
        for i, b in enumerate(current):
            if i == first_ours:
                out.append(want)
                placed = True
            elif i in kept_idx:
                out.append(b)
        if not placed:
            out.append(want)
        hooks[event] = out
        changes.append(("replace " if n_ours else "add ") + event)
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)
    return changes


def parse_events(text):
    if not text:
        return DEFAULT_EVENTS
    wanted = [e.strip() for e in re.split(r"[,\s]+", text) if e.strip()]
    lowered = {e.lower(): e for e in HOOK_EVENTS}
    out = []
    for w in wanted:
        if w.lower() not in lowered:
            raise InstallError("unknown event %r; choose from %s"
                               % (w, ", ".join(HOOK_EVENTS)))
        out.append(lowered[w.lower()])
    return tuple(out)


def cmd_hook(args, say):
    uninstall = args.action == "uninstall"
    events = parse_events(args.events)
    path = args.settings or default_settings_path()
    before = load_settings(path)
    settings = json.loads(json.dumps(before))
    python = os.path.abspath(sys.executable)
    changes = apply_hooks(settings, uninstall, events, python, HOOK_SCRIPT,
                          args.db)
    for c in changes:
        say(("would " if args.dry_run else "") + c)
    if not changes:
        say("hooks: nothing to %s" % ("remove" if uninstall else "change"))
    save_settings(path, settings, before, say, args.dry_run)
    return 0


# ---------------------------------------------------------------------------
# OTel env block
# ---------------------------------------------------------------------------

def otel_env(port, log_prompts=False):
    env = {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:%d" % port,
        # Unlocks skill, plugin and MCP server names in tool events.
        "OTEL_LOG_TOOL_DETAILS": "1",
    }
    if log_prompts:
        env["OTEL_LOG_USER_PROMPTS"] = "1"
    return env


def apply_otel(settings, uninstall, port, log_prompts, force):
    changes = []
    env = settings.get("env")
    if env is None:
        env = {}
    elif not isinstance(env, dict):
        return ["SKIP env: the existing value is not an object, left alone"]
    want = otel_env(port, log_prompts)
    if uninstall:
        # Remove a key only when it holds what we would have written (the
        # prompt flag is checked even when --log-prompts is not given).
        full = otel_env(port, True)
        for k, v in full.items():
            if k in env and str(env[k]) == v:
                del env[k]
                changes.append("remove env.%s" % k)
            elif k in env:
                changes.append("keep env.%s (not our value: %r)" % (k, env[k]))
    else:
        for k, v in want.items():
            cur = env.get(k)
            if k not in env:
                env[k] = v
                changes.append("add env.%s=%s" % (k, v))
            elif str(cur) == v:
                continue
            elif force:
                env[k] = v
                changes.append("replace env.%s (was %r) with %s" % (k, cur, v))
            else:
                changes.append("CONFLICT env.%s is %r, not %s; left alone "
                               "(use --force to overwrite)" % (k, cur, v))
    if env:
        settings["env"] = env
    else:
        settings.pop("env", None)
    return changes


def cmd_otel(args, say):
    uninstall = args.action == "uninstall"
    path = args.settings or default_settings_path()
    before = load_settings(path)
    settings = json.loads(json.dumps(before))
    changes = apply_otel(settings, uninstall, args.port, args.log_prompts,
                         args.force)
    for c in changes:
        say(("would " if args.dry_run and not c.startswith(("CONFLICT", "keep",
                                                            "SKIP")) else "") + c)
    if not changes:
        say("env: nothing to %s" % ("remove" if uninstall else "change"))
    save_settings(path, settings, before, say, args.dry_run)
    if any(c.startswith("CONFLICT") for c in changes):
        return 1
    if not uninstall:
        say("note: telemetry env vars are read from user settings only; "
            "project and local settings files ignore them.")
    return 0


# ---------------------------------------------------------------------------
# service: Task Scheduler (Windows) and systemd user unit (Linux)
# ---------------------------------------------------------------------------

def xml_escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def quote_arg(arg):
    return '"%s"' % arg if (not arg or " " in arg or "\t" in arg) else arg


def console_python(exe=None):
    """python.exe, never pythonw.exe: pythonw has no stdout, and print goes
    nowhere. A headless conhost supplies the console without a window."""
    exe = exe or sys.executable
    folder, name = os.path.split(exe)
    if name.lower() == "pythonw.exe":
        cand = os.path.join(folder, "python.exe")
        if os.path.exists(cand):
            return cand
    return exe


def receiver_args(port, db):
    out = ["--exit-on-code-change"]
    if port is not None and int(port) != DEFAULT_PORT:
        out += ["--port", str(int(port))]
    if db:
        # An absolute path in either spelling is left as given: task_xml()
        # writes a Windows task, and its unit test runs on Linux too, where
        # os.path would read "C:\x" as relative and prefix the cwd.
        # posixpath too: from Python 3.13, Windows no longer counts a rooted
        # path without a drive ("/data/m.db") as absolute.
        absolute = posixpath.isabs(db) or ntpath.isabs(db)
        out += ["--db", db if absolute else os.path.abspath(db)]
    return out


def task_xml(python, receiver, port=None, db=None, user="", start=None,
             workdir=None):
    """Task Scheduler XML for the receiver.

    A logon trigger plus a repeating one-minute time trigger: a killed
    process is otherwise only restarted at the next logon. IgnoreNew makes
    the heartbeat harmless while the receiver is up (and the port is the real
    lock anyway). No time limit, runs on battery, no admin.
    """
    start = start or datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    arguments = " ".join(
        ["--headless", quote_arg(python), quote_arg(receiver)]
        + [quote_arg(a) for a in receiver_args(port, db)])
    # ntpath: this is a Windows task, built on any OS (its test runs on Linux).
    workdir = workdir or ntpath.dirname(receiver)
    user_xml = "<UserId>%s</UserId>" % xml_escape(user) if user else ""
    return """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Claude Lens - receives Claude Code telemetry into metrics.db</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled>%(user_xml)s</LogonTrigger>
    <TimeTrigger><Repetition><Interval>PT1M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition><StartBoundary>%(start)s</StartBoundary><Enabled>true</Enabled></TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author">%(user_xml)s<LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>C:\\Windows\\System32\\conhost.exe</Command><Arguments>%(args)s</Arguments><WorkingDirectory>%(wd)s</WorkingDirectory></Exec></Actions>
</Task>
""" % {"user_xml": user_xml, "start": start, "args": xml_escape(arguments),
       "wd": xml_escape(workdir)}


def systemd_unit(python, receiver, port=None, db=None, workdir=None):
    workdir = workdir or os.path.dirname(receiver)
    cmd = " ".join(['"%s"' % python, '"%s"' % receiver]
                   + ['"%s"' % a if " " in a else a
                      for a in receiver_args(port, db)])
    return """[Unit]
Description=Claude Lens receiver (Claude Code telemetry into metrics.db)

[Service]
WorkingDirectory=%s
ExecStart=%s
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
""" % (workdir, cmd)


def run(cmd, say, check=False):
    say("run: " + " ".join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        say("     failed to run: %s" % e)
        return 1, ""
    out = (proc.stdout or "") + (proc.stderr or "")
    for line in out.strip().splitlines()[:6]:
        say("     " + line.encode("ascii", "replace").decode("ascii"))
    return proc.returncode, out


def leftover_pids(receiver, port):
    """Receivers started by the task: same script, same port selection."""
    if os.name != "nt":
        return []
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
          "$_.CommandLine.Contains('%s') -and $_.CommandLine.Contains("
          "'--exit-on-code-change') } | ForEach-Object { "
          "$_.ProcessId.ToString() + ' ' + $_.CommandLine }"
          % receiver.replace("'", "''"))
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    pids = []
    want = "--port %d" % port if port != DEFAULT_PORT else None
    for line in out.splitlines():
        pid, _, cmdline = line.strip().partition(" ")
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        if (want is None and "--port" in cmdline) or \
                (want is not None and want not in cmdline):
            continue
        pids.append(pid)
    return pids


def cmd_service(args, say):
    uninstall = args.action == "uninstall"
    port = args.port
    if sys.platform == "win32":
        return service_windows(args, say, uninstall, port)
    if sys.platform.startswith("linux"):
        return service_linux(args, say, uninstall, port)
    say("service: macOS (launchd) is not supported by this installer. Run "
        "`python receiver.py --exit-on-code-change` under your own supervisor.")
    return 1


def service_windows(args, say, uninstall, port):
    name = args.name
    if uninstall:
        cmds = [["schtasks", "/End", "/TN", name],
                ["schtasks", "/Delete", "/F", "/TN", name]]
        if args.dry_run:
            for c in cmds:
                say("would run: " + " ".join(c))
            say("would end any leftover receiver process for port %d" % port)
            return 0
        run(cmds[0], say)
        rc, _ = run(cmds[1], say)
        # One at a time and re-listed: /T takes the children with it, so the
        # rest of the list is usually gone by the time its turn comes.
        for _ in range(5):
            pids = leftover_pids(RECEIVER, port)
            if not pids:
                break
            run(["taskkill", "/F", "/T", "/PID", pids[0]], say)
        return 0 if rc == 0 else 1
    user = "%s\\%s" % (os.environ.get("USERDOMAIN", ""),
                       os.environ.get("USERNAME", ""))
    if user == "\\":
        user = ""
    xml = task_xml(console_python(), RECEIVER, port, args.db, user)
    if args.dry_run:
        say("would register task %s with this XML:" % name)
        say(xml)
        say("would run: schtasks /Create /F /TN %s /XML <file>" % name)
        say("would run: schtasks /Run /TN %s" % name)
        return 0
    fd, tmp = tempfile.mkstemp(prefix="claude-lens-task-", suffix=".xml")
    os.close(fd)
    try:
        with open(tmp, "wb") as f:
            f.write(b"\xff\xfe" + xml.encode("utf-16-le"))
        run(["schtasks", "/End", "/TN", name], say)      # fine if not running
        rc, _ = run(["schtasks", "/Create", "/F", "/TN", name, "/XML", tmp],
                    say)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if rc != 0:
        say("service: could not register the task")
        return 1
    run(["schtasks", "/Run", "/TN", name], say)
    say("service: task %s registered; it starts at logon and a one-minute "
        "heartbeat restarts it if it dies" % name)
    return 0


def systemd_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user")


def service_linux(args, say, uninstall, port):
    unit_path = os.path.join(systemd_dir(), SYSTEMD_UNIT)
    unit = SYSTEMD_UNIT
    if uninstall:
        cmds = [["systemctl", "--user", "disable", "--now", unit]]
        if args.dry_run:
            for c in cmds:
                say("would run: " + " ".join(c))
            say("would delete %s" % unit_path)
            say("would run: systemctl --user daemon-reload")
            return 0
        for c in cmds:
            run(c, say)
        if os.path.exists(unit_path):
            os.remove(unit_path)
            say("deleted %s" % unit_path)
        run(["systemctl", "--user", "daemon-reload"], say)
        return 0
    text = systemd_unit(sys.executable, RECEIVER, port, args.db)
    if args.dry_run:
        say("would write %s:" % unit_path)
        say(text)
        say("would run: systemctl --user daemon-reload")
        say("would run: systemctl --user enable --now %s" % unit)
        return 0
    os.makedirs(os.path.dirname(unit_path), exist_ok=True)
    write_atomic(unit_path, text)
    say("wrote %s" % unit_path)
    run(["systemctl", "--user", "daemon-reload"], say)
    rc, _ = run(["systemctl", "--user", "enable", "--now", unit], say)
    return 0 if rc == 0 else 1


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------

def build_parser():
    ap = argparse.ArgumentParser(
        description="Install Claude Lens hooks, the telemetry settings and "
                    "the receiver service.")
    top = ap.add_subparsers(dest="what", required=True)

    def common(p, settings=True):
        p.add_argument("--dry-run", action="store_true",
                       help="say what would happen; write and run nothing")
        if settings:
            p.add_argument("--settings", metavar="PATH", default=None,
                           help="settings file (default: settings.json in "
                                "$CLAUDE_CONFIG_DIR or ~/.claude)")

    hook = top.add_parser("hook", help="merge the hook entries into settings")
    hook.add_argument("action", choices=["install", "uninstall"])
    hook.add_argument("--events", default=None, metavar="LIST",
                      help="comma-separated subset of %s (default: all)"
                           % ", ".join(HOOK_EVENTS))
    hook.add_argument("--db", default=None, metavar="PATH",
                      help="pass --db PATH to the hook (default: its usual "
                           "resolution)")
    common(hook)

    otel = top.add_parser("otel", help="merge the telemetry env block")
    otel.add_argument("action", choices=["install", "uninstall"])
    otel.add_argument("--port", type=int, default=DEFAULT_PORT)
    otel.add_argument("--log-prompts", action="store_true",
                      help="also set OTEL_LOG_USER_PROMPTS=1 (prompt text "
                           "is sent to the local receiver)")
    otel.add_argument("--force", action="store_true",
                      help="overwrite keys already set to another value")
    common(otel)

    svc = top.add_parser("service", help="run the receiver at logon")
    svc.add_argument("action", choices=["install", "uninstall"])
    svc.add_argument("--name", default=DEFAULT_SERVICE_NAME,
                     help="Task Scheduler task name (default: %(default)s)")
    svc.add_argument("--port", type=int, default=DEFAULT_PORT)
    svc.add_argument("--db", default=None, metavar="PATH")
    common(svc, settings=False)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)

    def say(text):
        print(text.encode("ascii", "replace").decode("ascii"))

    try:
        if args.what == "hook":
            return cmd_hook(args, say)
        if args.what == "otel":
            return cmd_otel(args, say)
        return cmd_service(args, say)
    except InstallError as e:
        say("error: %s" % e)
        return 2
    except OSError as e:
        say("error: %s" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
