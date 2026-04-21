"""CDP WS holder + socket relay. One daemon per BU_NAME.
On Unix: Unix domain socket. On Windows: TCP localhost (AF_UNIX unavailable).
Headless mode: set BU_HEADLESS=1 (or leave unset — auto-headless when no user
Chrome is found with remote debugging enabled).
"""
import asyncio, json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.request
from collections import deque
from pathlib import Path

from cdp_use.client import CDPClient

_WINDOWS = os.name == "nt"


def _load_env():
    p = Path(__file__).parent / ".env"
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()

NAME = os.environ.get("BU_NAME", "default")
_TMP = tempfile.gettempdir()
SOCK = os.path.join(_TMP, f"bu-{NAME}.sock")
LOG = os.path.join(_TMP, f"bu-{NAME}.log")
PID = os.path.join(_TMP, f"bu-{NAME}.pid")
PORT_FILE = os.path.join(_TMP, f"bu-{NAME}.port")
BUF = 500
PROFILES = [
    Path.home() / "Library/Application Support/Google/Chrome",
    Path.home() / "Library/Application Support/Microsoft Edge",
    Path.home() / "Library/Application Support/Microsoft Edge Beta",
    Path.home() / "Library/Application Support/Microsoft Edge Dev",
    Path.home() / "Library/Application Support/Microsoft Edge Canary",
    Path.home() / ".config/google-chrome",
    Path.home() / ".config/chromium",
    Path.home() / ".config/chromium-browser",
    Path.home() / ".config/microsoft-edge",
    Path.home() / ".config/microsoft-edge-beta",
    Path.home() / ".config/microsoft-edge-dev",
    Path.home() / "AppData/Local/Google/Chrome/User Data",
    Path.home() / "AppData/Local/Chromium/User Data",
    Path.home() / "AppData/Local/Microsoft/Edge/User Data",
    Path.home() / "AppData/Local/Microsoft/Edge Beta/User Data",
    Path.home() / "AppData/Local/Microsoft/Edge Dev/User Data",
    Path.home() / "AppData/Local/Microsoft/Edge SxS/User Data",
]
INTERNAL = ("chrome://", "chrome-untrusted://", "devtools://", "chrome-extension://", "about:")
BU_API = "https://api.browser-use.com/api/v3"
REMOTE_ID = os.environ.get("BU_BROWSER_ID")
API_KEY = os.environ.get("BROWSER_USE_API_KEY")

# Headless Chrome process owned by this daemon (killed on shutdown)
_headless_proc = None
_headless_profile_dir = None


def log(msg):
    open(LOG, "a").write(f"{msg}\n")


# ---------------------------------------------------------------------------
# Headless Chrome support
# ---------------------------------------------------------------------------

def _find_chrome():
    """Return path to a Chrome/Chromium/Edge executable, or None."""
    candidates = []
    if _WINDOWS:
        candidates = [
            os.path.join(os.environ.get("PROGRAMFILES", "C:\\Program Files"),
                         "Google\\Chrome\\Application\\chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)"),
                         "Google\\Chrome\\Application\\chrome.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""),
                         "Google\\Chrome\\Application\\chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", "C:\\Program Files"),
                         "Microsoft\\Edge\\Application\\msedge.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""),
                         "Microsoft\\Edge\\Application\\msedge.exe"),
        ]
    else:
        candidates = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.insert(0, found)

    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _launch_headless_chrome():
    """Launch a headless Chrome with --remote-debugging-port=0.
    Returns (ws_url, profile_dir, proc)."""
    global _headless_proc, _headless_profile_dir

    exe = _find_chrome()
    if not exe:
        raise RuntimeError(
            "No Chrome/Edge found for headless mode. "
            "Install Chrome or set BU_CDP_WS to connect to a remote browser."
        )

    profile_dir = tempfile.mkdtemp(prefix=f"bu-headless-{NAME}-")
    flags = [
        exe,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--remote-debugging-port=0",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-translate",
        "--mute-audio",
        "about:blank",
    ]

    log(f"launching headless Chrome: {exe}")
    kwargs = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if _WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(flags, **kwargs)

    # Wait for DevToolsActivePort to appear
    port_file = Path(profile_dir) / "DevToolsActivePort"
    deadline = time.time() + 30
    while time.time() < deadline:
        if port_file.exists():
            try:
                content = port_file.read_text().strip()
                port, path = content.split("\n", 1)
                # Verify port is actually listening
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(1)
                try:
                    s.connect(("127.0.0.1", int(port.strip())))
                    s.close()
                    ws_url = f"ws://127.0.0.1:{port.strip()}{path.strip()}"
                    log(f"headless Chrome ready on {ws_url}")
                    _headless_proc = proc
                    _headless_profile_dir = profile_dir
                    return ws_url, profile_dir, proc
                except OSError:
                    s.close()
            except Exception:
                pass
        if proc.poll() is not None:
            raise RuntimeError(f"Headless Chrome exited early (code {proc.returncode})")
        time.sleep(0.3)

    proc.terminate()
    raise RuntimeError("Headless Chrome didn't start within 30s")


def _stop_headless_chrome():
    global _headless_proc, _headless_profile_dir
    if _headless_proc:
        try:
            _headless_proc.terminate()
            _headless_proc.wait(timeout=5)
        except Exception:
            try: _headless_proc.kill()
            except Exception: pass
        _headless_proc = None
    if _headless_profile_dir and os.path.isdir(_headless_profile_dir):
        try:
            import shutil as _sh
            _sh.rmtree(_headless_profile_dir, ignore_errors=True)
        except Exception:
            pass
        _headless_profile_dir = None


# ---------------------------------------------------------------------------
# WS URL resolution
# ---------------------------------------------------------------------------

def _user_chrome_ws():
    """Try to find a running user Chrome with remote debugging. Returns url or None."""
    for base in PROFILES:
        try:
            port, path = (base / "DevToolsActivePort").read_text().strip().split("\n", 1)
        except (FileNotFoundError, NotADirectoryError, ValueError):
            continue
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            probe.connect(("127.0.0.1", int(port.strip())))
            probe.close()
            return f"ws://127.0.0.1:{port.strip()}{path.strip()}"
        except OSError:
            probe.close()
    return None


def get_ws_url():
    if url := os.environ.get("BU_CDP_WS"):
        return url

    headless_env = os.environ.get("BU_HEADLESS", "").lower()
    force_headless = headless_env in ("1", "true", "yes")
    force_headed = headless_env in ("0", "false", "no")

    if not force_headless and not force_headed:
        # Auto mode: use user Chrome if available, else go headless
        url = _user_chrome_ws()
        if url:
            log("connected to existing user Chrome")
            return url
        log("no user Chrome found — launching headless Chrome")
        ws_url, _, _ = _launch_headless_chrome()
        return ws_url

    if force_headless:
        ws_url, _, _ = _launch_headless_chrome()
        return ws_url

    # force_headed: wait up to 30s for user Chrome
    deadline = time.time() + 30
    while time.time() < deadline:
        url = _user_chrome_ws()
        if url:
            return url
        time.sleep(1)
    raise RuntimeError(
        f"DevToolsActivePort not found — enable chrome://inspect/#remote-debugging, "
        f"or set BU_HEADLESS=1 to use headless Chrome automatically"
    )


def stop_remote():
    if not REMOTE_ID or not API_KEY: return
    try:
        req = urllib.request.Request(
            f"{BU_API}/browsers/{REMOTE_ID}",
            data=json.dumps({"action": "stop"}).encode(),
            method="PATCH",
            headers={"X-Browser-Use-API-Key": API_KEY, "Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=15).read()
        log(f"stopped remote browser {REMOTE_ID}")
    except Exception as e:
        log(f"stop_remote failed ({REMOTE_ID}): {e}")


def is_real_page(t):
    return t["type"] == "page" and not t.get("url", "").startswith(INTERNAL)


class Daemon:
    def __init__(self):
        self.cdp = None
        self.session = None
        self.events = deque(maxlen=BUF)
        self.dialog = None
        self.stop = None  # asyncio.Event, set inside start()

    async def attach_first_page(self):
        """Attach to a real page (or any page). Sets self.session. Returns attached target or None."""
        targets = (await self.cdp.send_raw("Target.getTargets"))["targetInfos"]
        pages = [t for t in targets if is_real_page(t)]
        if not pages:
            tid = (await self.cdp.send_raw("Target.createTarget", {"url": "about:blank"}))["targetId"]
            log(f"no real pages found, created about:blank ({tid})")
            pages = [{"targetId": tid, "url": "about:blank", "type": "page"}]
        self.session = (await self.cdp.send_raw(
            "Target.attachToTarget", {"targetId": pages[0]["targetId"], "flatten": True}
        ))["sessionId"]
        log(f"attached {pages[0]['targetId']} ({pages[0].get('url','')[:80]}) session={self.session}")
        for d in ("Page", "DOM", "Runtime", "Network"):
            try:
                await asyncio.wait_for(
                    self.cdp.send_raw(f"{d}.enable", session_id=self.session),
                    timeout=5
                )
            except Exception as e:
                log(f"enable {d}: {e}")
        return pages[0]

    async def start(self):
        self.stop = asyncio.Event()
        url = get_ws_url()
        log(f"connecting to {url}")
        self.cdp = CDPClient(url)
        try:
            await self.cdp.start()
        except Exception as e:
            raise RuntimeError(f"CDP WS handshake failed: {e} -- click Allow in Chrome if prompted, then retry")
        await self.attach_first_page()
        orig = self.cdp._event_registry.handle_event
        mark_js = "if(!document.title.startsWith('\U0001F7E2'))document.title='\U0001F7E2 '+document.title"
        async def tap(method, params, session_id=None):
            self.events.append({"method": method, "params": params, "session_id": session_id})
            if method == "Page.javascriptDialogOpening":
                self.dialog = params
            elif method == "Page.javascriptDialogClosed":
                self.dialog = None
            elif method in ("Page.loadEventFired", "Page.domContentEventFired"):
                try: await asyncio.wait_for(self.cdp.send_raw("Runtime.evaluate", {"expression": mark_js}, session_id=self.session), timeout=2)
                except Exception: pass
            return await orig(method, params, session_id)
        self.cdp._event_registry.handle_event = tap

    async def handle(self, req):
        meta = req.get("meta")
        if meta == "drain_events":
            out = list(self.events); self.events.clear()
            return {"events": out}
        if meta == "session":     return {"session_id": self.session}
        if meta == "set_session":
            self.session = req.get("session_id")
            try:
                await asyncio.wait_for(self.cdp.send_raw("Page.enable", session_id=self.session), timeout=3)
                await asyncio.wait_for(self.cdp.send_raw("Runtime.evaluate", {"expression": "if(!document.title.startsWith('\U0001F7E2'))document.title='\U0001F7E2 '+document.title"}, session_id=self.session), timeout=2)
            except Exception: pass
            return {"session_id": self.session}
        if meta == "pending_dialog": return {"dialog": self.dialog}
        if meta == "shutdown":    self.stop.set(); return {"ok": True}

        method = req["method"]
        params = req.get("params") or {}
        sid = None if method.startswith("Target.") else (req.get("session_id") or self.session)
        try:
            return {"result": await self.cdp.send_raw(method, params, session_id=sid)}
        except Exception as e:
            msg = str(e)
            if "Session with given id not found" in msg and sid == self.session and sid:
                log(f"stale session {sid}, re-attaching")
                if await self.attach_first_page():
                    return {"result": await self.cdp.send_raw(method, params, session_id=self.session)}
            return {"error": msg}


async def serve(d):
    async def handler(reader, writer):
        try:
            line = await reader.readline()
            if not line: return
            resp = await d.handle(json.loads(line))
            writer.write((json.dumps(resp, default=str) + "\n").encode())
            await writer.drain()
        except Exception as e:
            log(f"conn: {e}")
            try:
                writer.write((json.dumps({"error": str(e)}) + "\n").encode())
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()

    if _WINDOWS:
        server = await asyncio.start_server(handler, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        open(PORT_FILE, "w").write(str(port))
        log(f"listening on 127.0.0.1:{port} (name={NAME}, remote={REMOTE_ID or 'local'})")
    else:
        if os.path.exists(SOCK):
            os.unlink(SOCK)
        server = await asyncio.start_unix_server(handler, path=SOCK)
        os.chmod(SOCK, 0o600)
        log(f"listening on {SOCK} (name={NAME}, remote={REMOTE_ID or 'local'})")

    async with server:
        await d.stop.wait()

    if _WINDOWS:
        try: os.unlink(PORT_FILE)
        except FileNotFoundError: pass


async def main():
    d = Daemon()
    await d.start()
    await serve(d)


def already_running():
    if _WINDOWS:
        try:
            port_str = open(PORT_FILE).read().strip()
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1)
            s.connect(("127.0.0.1", int(port_str)))
            s.close()
            return True
        except (FileNotFoundError, OSError, ConnectionRefusedError, socket.timeout, ValueError):
            return False
    else:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1)
            s.connect(SOCK)
            s.close()
            return True
        except (FileNotFoundError, OSError, ConnectionRefusedError, socket.timeout):
            return False


if __name__ == "__main__":
    if already_running():
        print(f"daemon already running", file=sys.stderr)
        sys.exit(0)
    open(LOG, "w").close()
    open(PID, "w").write(str(os.getpid()))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log(f"fatal: {e}")
        sys.exit(1)
    finally:
        stop_remote()
        _stop_headless_chrome()
        try: os.unlink(PID)
        except FileNotFoundError: pass
