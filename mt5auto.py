"""
mt5auto.py — make the MetaTrader 5 MCP server "just work" on a fresh machine.
===========================================================================

The MT5 tools the trading side of ARIA calls (mcp_get_account_info,
mcp_place_market_order, ...) come from one external MCP server:

    metatrader-mcp-server  (PyPI, MIT — module: metatrader_mcp.cli)

Out of the box it needs three things that are easy to get wrong:

  1. it has to be INSTALLED         → pip install metatrader-mcp-server
  2. it has to be REGISTERED        → ~/.aria/mcp_servers.json entry
  3. it has to reach the terminal   → MetaTrader 5 must be found, launched if
                                      needed, and logged in

Step 3 is where "MetaTrader 5 not found" came from: the upstream client only
probes three hard-coded paths (see mt5locate.py).  We pass our own detected
``--path`` instead.

This module does all three automatically on start-up (and on demand from the
Strategy → 🔌 MT5 panel):

    auto_setup(mcp)  →  detect terminal → install if missing → register/refresh
                        the "metatrader" server entry → connect → report

Every step is best-effort and never raises: a machine with no MetaTrader 5
simply reports ``state: "no_terminal"`` and the rest of ARIA is unaffected.

Storage (under ~/.aria, ARIA_HOME overrides — tests sandbox it):
    mt5.json   {"login": "...", "password": "...", "server": "...",
                "terminal_path": "..."}   (chmod 600)
"""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

# The server name in ~/.aria/mcp_servers.json — the one the desk panel manages.
SERVER_NAME = "metatrader"
PACKAGE = "metatrader-mcp-server"          # pip name
MODULE = "metatrader_mcp.cli"              # python -m metatrader_mcp.cli
INSTALL_TIMEOUT = 900                      # seconds — first install pulls pandas/numpy

_LOCK = threading.RLock()
_STATUS = {"at": 0.0, "state": "unknown", "detail": ""}
_INSTALL_TRIED = {"done": False, "ok": False, "log": ""}


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------
def home() -> str:
    return os.environ.get("ARIA_HOME") or os.path.expanduser("~/.aria")


def config_path() -> str:
    return os.path.join(home(), "mt5.json")


# ---------------------------------------------------------------------------
# credentials / settings (mt5.json)
# ---------------------------------------------------------------------------
_DEFAULTS = {"login": "", "password": "", "server": "", "terminal_path": "",
             "auto": True}


def load_config() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        with open(config_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            for k in _DEFAULTS:
                if k in data:
                    cfg[k] = data[k]
    except Exception:
        pass
    for k in ("login", "password", "server", "terminal_path"):
        cfg[k] = str(cfg.get(k) or "")
    cfg["auto"] = bool(cfg.get("auto", True))
    return cfg


def save_config(patch: dict) -> dict:
    """Merge ``patch`` into mt5.json (0600).  Returns the merged config."""
    patch = patch or {}
    with _LOCK:
        cfg = load_config()
        for k in _DEFAULTS:
            if k in patch:
                cfg[k] = patch[k]
        for k in ("login", "password", "server", "terminal_path"):
            cfg[k] = str(cfg.get(k) or "").strip()
        cfg["auto"] = bool(cfg.get("auto", True))
        try:
            os.makedirs(home(), exist_ok=True)
            tmp = config_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, config_path())
        except Exception:
            pass
    return cfg


def has_credentials(cfg: dict | None = None) -> bool:
    cfg = cfg if cfg is not None else load_config()
    return bool(cfg.get("login") and cfg.get("password") and cfg.get("server"))


# ---------------------------------------------------------------------------
# is the package installed?
# ---------------------------------------------------------------------------
def module_available() -> bool:
    """True when ``import metatrader_mcp`` would work in this interpreter."""
    try:
        return importlib.util.find_spec("metatrader_mcp") is not None
    except Exception:
        return False


def console_script() -> str:
    """Path of the ``metatrader-mcp-server`` console script, if one exists."""
    for name in ("metatrader-mcp-server.exe", "metatrader-mcp-server"):
        d = os.path.dirname(sys.executable)
        for cand in (os.path.join(d, name),
                     os.path.join(d, "Scripts", name),
                     os.path.join(os.path.dirname(d), "Scripts", name)):
            try:
                if os.path.isfile(cand):
                    return cand
            except OSError:
                continue
    # PATH lookup without shutil.which (keeps this importable in tests)
    for folder in (os.environ.get("PATH") or "").split(os.pathsep):
        for name in ("metatrader-mcp-server.exe", "metatrader-mcp-server"):
            cand = os.path.join(folder, name)
            try:
                if os.path.isfile(cand):
                    return cand
            except OSError:
                continue
    return ""


def is_installed() -> bool:
    return module_available() or bool(console_script())


def install(timeout: int = INSTALL_TIMEOUT) -> tuple[bool, str]:
    """``pip install metatrader-mcp-server`` into THIS interpreter.

    Only runs once per process (a failed pip is not retried in a loop).
    Returns ``(ok, log_tail)``.
    """
    with _LOCK:
        if module_available():
            return True, "already installed"
        if _INSTALL_TRIED["done"]:
            return _INSTALL_TRIED["ok"], _INSTALL_TRIED["log"]
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
               "--no-input", PACKAGE]
        log = ""
        ok = False
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=timeout)
            log = (p.stdout or "")[-2000:]
            ok = p.returncode == 0 and module_available()
        except Exception as e:                      # timeout, no pip, no network …
            log = f"{type(e).__name__}: {e}"
            ok = False
        finally:
            # importlib caches the failed find_spec — drop it so the next
            # check sees a fresh install
            try:
                import importlib
                importlib.invalidate_caches()
            except Exception:
                pass
        _INSTALL_TRIED.update({"done": True, "ok": ok, "log": log[-800:]})
        return ok, _INSTALL_TRIED["log"]


# ---------------------------------------------------------------------------
# the argv the MCP server is launched with
# ---------------------------------------------------------------------------
# The upstream CLI declares --login INT / --password TEXT / --server TEXT as
# REQUIRED.  Omit them and the server dies the instant it starts (click prints
# "Error: Missing option '--login'" and exits 2), its stdout closes, and the
# next write to that dead pipe raises "OSError: [Errno 22] Invalid argument".
# So these three flags are ALWAYS emitted.  When no account has been saved yet
# we borrow login + server from the terminal that is already authorised and
# send an empty password, which the MetaTrader5 client reads as "attach to the
# logged-in session" instead of calling mt5.login().
ATTACH_LOGIN = "0"                  # placeholder: click wants an int, MT5 ignores it
ATTACH_SERVER = "MetaTrader5"


def live_credentials() -> dict:
    """Login/server of the terminal that is ALREADY logged in (read-only).

    Best effort: returns empty strings when MetaTrader5 is missing, no terminal
    executable is known, or nobody is logged in.  Never raises, never writes.
    """
    out = {"login": "", "server": ""}
    try:
        import MetaTrader5 as mt5
    except Exception:
        return out
    try:
        import mt5locate
        terminal = mt5locate.resolve_terminal(load_config())
        if not terminal or not os.path.isfile(terminal):
            return out                      # nothing to attach to
        if not mt5.initialize(terminal):
            return out
        try:
            info = mt5.account_info()
            if info is not None:
                out["login"] = str(getattr(info, "login", "") or "")
                out["server"] = str(getattr(info, "server", "") or "")
        finally:
            try:
                mt5.shutdown()
            except Exception:
                pass
    except Exception:
        pass
    return out


def argv_credentials(cfg: dict | None = None) -> dict:
    """The three values the CLI insists on: login / password / server.

    Saved account first; otherwise borrow login + server from the logged-in
    terminal and keep the password empty (= attach mode).
    """
    cfg = cfg if cfg is not None else load_config()
    login = str(cfg.get("login") or "").strip()
    password = str(cfg.get("password") or "")
    server = str(cfg.get("server") or "").strip()
    if not (login and server):
        live = live_credentials()
        login = login or str(live.get("login") or "").strip()
        server = server or str(live.get("server") or "").strip()
    return {"login": login or ATTACH_LOGIN, "password": password,
            "server": server or ATTACH_SERVER}


def server_argv(cfg: dict | None = None) -> list[str]:
    """argv for the stdio server, with the detected terminal path filled in.

    ``--login/--password/--server`` are REQUIRED by the upstream CLI, so they
    are always passed — see argv_credentials().
    """
    cfg = cfg if cfg is not None else load_config()
    import mt5locate
    script = console_script()
    argv = [script] if script else [sys.executable, "-m", MODULE]
    creds = argv_credentials(cfg)
    argv += ["--login", creds["login"], "--password", creds["password"],
             "--server", creds["server"]]
    argv += ["--transport", "stdio"]
    terminal = mt5locate.resolve_terminal(cfg)
    if terminal:
        argv += ["--path", terminal]
    return argv


def server_env(cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else load_config()
    import mt5locate
    terminal = mt5locate.resolve_terminal(cfg)
    return {"MT5_PATH": terminal} if terminal else {}


# ---------------------------------------------------------------------------
# registration in ~/.aria/mcp_servers.json
# ---------------------------------------------------------------------------
def find_entry(mcp) -> dict | None:
    try:
        for s in (mcp.list() if mcp is not None else []):
            if isinstance(s, dict) and str(s.get("name", "")) == SERVER_NAME:
                return s
    except Exception:
        return None
    return None


def _drop_procs(mcp) -> None:
    """Forget (and terminate) any cached stdio process for the metatrader server."""
    try:
        procs = mcp._procs() if hasattr(mcp, "_procs") else None
        ent = (procs or {}).get(SERVER_NAME)
        if ent and ent.get("proc") is not None:
            try:
                ent["proc"].terminate()
            except Exception:
                pass
        if procs and SERVER_NAME in procs:
            procs.pop(SERVER_NAME, None)
    except Exception:
        pass
    for attr in ("_procs_cache", "procs"):
        try:
            if hasattr(mcp, attr) and isinstance(getattr(mcp, attr), dict):
                getattr(mcp, attr).pop(SERVER_NAME, None)
        except Exception:
            pass
    try:
        mcp._procs_cache = {}
    except Exception:
        pass


def _is_our_entry(entry: dict, cfg: dict) -> bool:
    """True when this entry is the plain `python -m metatrader_mcp.cli` one we own.

    A hand-written wrapper (a .sh/.cmd/.bat launcher, or any foreign command) is
    NOT ours — it is kept: it already knows how to reach this machine's terminal.
    """
    args = [str(a) for a in (entry.get("args") or [])]
    cmd = str(entry.get("command", ""))
    if MODULE in args:
        return True
    try:
        if cmd and os.path.basename(cmd).lower().startswith(("metatrader-mcp-server", "metatrader_mcp")):
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# can the registered entry actually be launched?
# ---------------------------------------------------------------------------
# The upstream CLI declares --login / --password / --server as REQUIRED.  An
# entry without them is not "registered" in any useful sense: the server prints
# "Error: Missing option '--login'" and exits 2, its stdout closes, and the next
# write to that pipe raises "OSError: [Errno 22] Invalid argument" - the exact
# error this module exists to kill.  So an entry only counts as healthy when it
# carries all three flags, a stdio transport, a command that exists on disk and
# a --path that points at a real terminal.
_REQUIRED_FLAGS = ("--login", "--password", "--server")


def _flag_value(args: list, flag: str) -> str:
    """The value that follows ``flag`` in ``args`` ("" when the flag is absent)."""
    low = [str(a).lower() for a in args]
    if flag.lower() not in low:
        return ""
    i = low.index(flag.lower())
    return str(args[i + 1]) if i + 1 < len(args) else ""


def entry_problems(entry: dict | None) -> list:
    """Why this ``metatrader`` entry would fail to start - [] when it is usable."""
    if not isinstance(entry, dict):
        return ["the 'metatrader' server is not registered"]
    out = []
    cmd = str(entry.get("command") or "")
    if not cmd:
        out.append("no command")
    elif not (os.path.isfile(cmd) or shutil.which(cmd)):
        out.append(f"command not found: {cmd}")
    args = [str(a) for a in (entry.get("args") or [])]
    low = [a.lower() for a in args]
    for flag in _REQUIRED_FLAGS:
        if flag not in low:
            out.append(f"missing {flag}")
    transport = _flag_value(args, "--transport")
    if transport.lower() != "stdio":
        out.append(f"--transport is {transport or 'missing'} (needs stdio)")
    path = _flag_value(args, "--path")
    if path and not os.path.isfile(path):
        out.append(f"--path does not exist: {path}")
    return out


def _entry_ok(entry: dict | None) -> bool:
    """True when the entry is enabled AND would really launch."""
    return bool(isinstance(entry, dict) and entry.get("enabled", True)
                and not entry_problems(entry))


def ensures_required_flags(argv: list) -> bool:
    """True when ``argv`` carries the three flags the CLI insists on."""
    low = [str(a).lower() for a in (argv or [])]
    return all(f in low for f in _REQUIRED_FLAGS)


def registered_entry() -> dict | None:
    """The ``metatrader`` entry as it is on disk right now (no MCP manager needed)."""
    try:
        with open(os.path.join(home(), "mcp_servers.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    servers = data.get("servers") if isinstance(data, dict) else data
    for s in (servers or []):
        if isinstance(s, dict) and str(s.get("name", "")) == SERVER_NAME:
            return s
    return None


def ensure_registered(mcp, cfg: dict | None = None, force: bool = False) -> tuple[bool, str]:
    """Create/refresh the ``metatrader`` entry so it points at a REAL terminal.

    - no entry            → add one
    - our own entry       → refresh it whenever its args are out of date
      (e.g. the terminal moved → a fresh --path), or when ``force``
    - a foreign wrapper   → kept as-is unless ``force`` (it is a working custom
      launcher such as the Wine wrapper on macOS)
    Returns ``(changed, detail)``.
    """
    cfg = cfg if cfg is not None else load_config()
    argv = server_argv(cfg)
    command, args = argv[0], argv[1:]
    entry = find_entry(mcp)
    if entry is not None and entry.get("enabled", True) and not force:
        cur_args = [str(a) for a in (entry.get("args") or [])]
        if _is_our_entry(entry, cfg):
            # an entry that cannot launch (no --login/--password/--server, a
            # dead command, a stale --path) is NEVER "up to date"
            if entry_problems(entry):
                pass                      # fall through and rewrite it
            elif cur_args == args and str(entry.get("command", "")) == command:
                return False, "already registered and up to date"
        else:
            return False, f"existing wrapper kept ({os.path.basename(str(entry.get('command', '')))})"
    if entry is not None:
        mcp.update(SERVER_NAME, command=command, args=args,
                   env=server_env(cfg), enabled=True)
    else:
        mcp.add(SERVER_NAME, command, args, server_env(cfg))
    _drop_procs(mcp)
    return True, "registered " + " ".join([os.path.basename(command)] + args[:2])


# ---------------------------------------------------------------------------
# probing the live connection
# ---------------------------------------------------------------------------
def _json_from_text(txt: str):
    """MCP tools answer with text; grab the JSON out of it when there is one."""
    if isinstance(txt, (dict, list)):
        return txt
    s = str(txt or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    # "### Result\n{...}" style wrappers
    i = s.find("{")
    j = s.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(s[i:j + 1])
        except Exception:
            return None
    return None


def probe(mcp, timeout: float = 90.0) -> tuple[bool, dict, str]:
    """Call get_account_info through the MCP manager.

    Talks to the ``metatrader`` entry directly (not through the generic
    call_tool fan-out) so it can use a longer timeout — the first launch of the
    server has to start the terminal, which is slow.

    Returns ``(ok, account_dict, message)``.
    """
    if mcp is None:
        return False, {}, "no MCP manager"
    entry = find_entry(mcp)
    if entry is None:
        return False, {}, "mcp server 'metatrader' is not registered"
    if not entry.get("enabled", True):
        return False, {}, "mcp server 'metatrader' is disabled"
    try:
        if hasattr(mcp, "_rpc"):
            r = mcp._rpc(entry, "tools/call",
                         {"name": "get_account_info", "arguments": {}},
                         timeout=timeout)
            content = r.get("content") or []
            txt = "\n".join(str(c.get("text", "")) for c in content
                             if isinstance(c, dict) and c.get("type") == "text")
            if r.get("isError"):
                return False, {}, txt[:300] or "tool error"
        else:                                     # simple test double
            ok, txt = mcp.call_tool("mcp_get_account_info", {})
            if not ok:
                return False, {}, str(txt)[:300]
    except Exception as e:
        return False, {}, f"{type(e).__name__}: {e}"
    data = _json_from_text(txt)
    if isinstance(data, dict) and ("equity" in data or "balance" in data):
        return True, data, "connected"
    return False, {}, str(txt)[:300] or "no answer"


# ---------------------------------------------------------------------------
# terminal process helpers
# ---------------------------------------------------------------------------
def terminal_running(terminal_path: str = "") -> bool:
    """Best-effort: is a MetaTrader 5 terminal process alive?

    Uses the name (terminal64.exe / terminal.exe) rather than the full path so
    it works no matter which folder the terminal was installed in.
    """
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 text=True, timeout=15).stdout or ""
            return "terminal64.exe" in out.lower() or "terminal.exe" in out.lower()
        out = subprocess.run(["ps", "-ax", "-o", "command"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=15).stdout or ""
        return "terminal64.exe" in out or "/terminal.exe" in out
    except Exception:
        return False


def launch_terminal(terminal_path: str) -> tuple[bool, str]:
    """Start the terminal so the MT5 API has something to attach to."""
    if not terminal_path or not os.path.isfile(terminal_path):
        return False, "no terminal executable"
    try:
        kw = {}
        if sys.platform.startswith("win"):
            kw["creationflags"] = 0x00000008  # DETACHED_PROCESS
        subprocess.Popen([terminal_path], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **kw)
        return True, "terminal launched"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# the one call the app makes
# ---------------------------------------------------------------------------
def auto_setup(mcp=None, force: bool = False, allow_install: bool = True) -> dict:
    """Detect → install → register → connect.  Never raises.

    Returns a report the UI renders (also cached in ``last_status()``).
    """
    import mt5locate
    cfg = load_config()
    rep = {"at": time.time(), "state": "unknown", "detail": "", "platform": sys.platform,
           "terminal": "", "terminals": 0, "installed": False, "registered": False,
           "connected": False, "account": {}, "credentials": has_credentials(cfg),
           "changed": False, "hint": ""}

    # 1 — is MetaTrader 5 on this machine at all?
    try:
        rows = mt5locate.find_terminals(force=force)
    except Exception as e:
        rows = []
        rep["detail"] = f"detection failed: {e}"
    rep["terminals"] = len(rows)
    terminal = mt5locate.resolve_terminal(cfg)
    rep["terminal"] = terminal
    if not terminal:
        rep["state"] = "no_terminal"
        rep["hint"] = ("MetaTrader 5 was not found on this PC. Install it from "
                       "metatrader5.com, or set the terminal path by hand below.")
        return _remember(rep)

    # 2 — is the MCP server package present?
    rep["installed"] = is_installed()
    if not rep["installed"] and allow_install and sys.platform.startswith("win"):
        ok, log = install()
        rep["installed"] = ok
        rep["install_log"] = log[-400:]
        if not ok:
            rep["state"] = "install_failed"
            rep["detail"] = "pip install metatrader-mcp-server failed"
            rep["hint"] = ("Could not install the MT5 MCP server (no internet? no pip?). "
                           "Run:  " + sys.executable + " -m pip install " + PACKAGE)
            return _remember(rep)

    # 3 — registered with a real --path?
    if mcp is None:
        rep["state"] = "no_mcp"
        rep["detail"] = "no MCP manager"
        return _remember(rep)
    try:
        changed, detail = ensure_registered(mcp, cfg, force=force)
        rep["changed"] = bool(changed)
        rep["register_detail"] = detail
    except Exception as e:
        rep["detail"] = f"register failed: {e}"
    entry = find_entry(mcp)
    rep["registered"] = entry is not None and entry.get("enabled", True)

    # 4 — connect
    ok, account, msg = probe(mcp)
    if not ok:
        # The registered entry may predate the required-flag fix (no --login ->
        # the server exits 2 -> dead stdio pipe -> "OSError: [Errno 22]").
        # Rewrite it from scratch and try once more before blaming the terminal.
        try:
            problems = entry_problems(find_entry(mcp))
        except Exception:
            problems = []
        if problems:
            rep["register_problem"] = "; ".join(problems)
            try:
                ensure_registered(mcp, cfg, force=True)
                rep["changed"] = True
                rep["register_detail"] = "repaired: " + rep["register_problem"]
            except Exception as e:
                rep["detail"] = f"re-register failed: {e}"
            ok, account, msg = probe(mcp)
    if not ok and not terminal_running(terminal) and sys.platform.startswith("win"):
        # MT5's python API can only attach to a live terminal — start it
        launched, lmsg = launch_terminal(terminal)
        rep["launched"] = launched
        if launched:
            for _ in range(6):
                time.sleep(2)
                ok, account, msg = probe(mcp)
                if ok:
                    break
    rep["connected"] = ok
    rep["account"] = account or {}
    if ok:
        rep["state"] = "connected"
        rep["detail"] = "MetaTrader 5 connected"
    elif not has_credentials(cfg):
        rep["state"] = "needs_login"
        rep["detail"] = msg[:200]
        rep["hint"] = ("MetaTrader 5 found — enter the account login, password and "
                       "server once and ARIA will connect automatically from then on.")
    else:
        rep["state"] = "not_connected"
        rep["detail"] = msg[:200]
        rep["hint"] = ("Terminal found but the connection failed. Check the login / "
                       "password / server and that 'Allow algorithmic trading' is on "
                       "in Tools → Options → Expert Advisors.")
    return _remember(rep)


def _remember(rep: dict) -> dict:
    with _LOCK:
        _STATUS.clear()
        _STATUS.update(rep)
    return rep


def last_status() -> dict:
    with _LOCK:
        return dict(_STATUS)


def status_dict() -> dict:
    """What the UI's 🔌 MT5 panel shows: the cached report + live config."""
    import mt5locate
    cfg = load_config()
    rep = last_status()
    try:
        rows = mt5locate.find_terminals()
    except Exception:
        rows = []
    out = dict(rep)
    live_entry = registered_entry()
    out.update({
        "login": cfg.get("login", ""),
        "server": cfg.get("server", ""),
        "has_password": bool(cfg.get("password")),
        "configured_path": cfg.get("terminal_path", ""),
        "auto": cfg.get("auto", True),
        "found": [{"path": r["path"], "sources": r["sources"], "is_64": r["is_64"]} for r in rows],
        "live_terminal_running": terminal_running(),
        "installed": is_installed(),
        "package": PACKAGE,
        # live truth, not the cached report: the panel must never show
        # "registered" for an entry that cannot launch.
        "registered": _entry_ok(live_entry),
        "registered_problem": "; ".join(entry_problems(live_entry)) if live_entry else "",
    })
    return out


def reset_install_cache() -> None:
    """Tests only."""
    _INSTALL_TRIED.update({"done": False, "ok": False, "log": ""})
    _STATUS.update({"at": 0.0, "state": "unknown", "detail": ""})
