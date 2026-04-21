"""Browser control via CDP. Read, edit, extend -- this file is yours."""
import base64, json, os, socket, sys, tempfile, threading, time, traceback, urllib.request
from pathlib import Path
from urllib.parse import urlparse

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

NAME      = os.environ.get("BU_NAME", "default")
_TMP      = tempfile.gettempdir()
SOCK      = os.path.join(_TMP, f"bu-{NAME}.sock")
_PORT_FILE = os.path.join(_TMP, f"bu-{NAME}.port")
INTERNAL  = ("chrome://", "chrome-untrusted://", "devtools://", "chrome-extension://", "about:")

# ============================================================================
# AUDIT LOGGER
# ============================================================================
# Every browser action is appended as a JSON line to:
#   BU_AUDIT_DIR  (env)  or  ~/.browser-harness/audit/
# File: YYYY-MM-DD_<session>.jsonl
# Each entry: {ts, session, action, params, result, duration_ms, error}
#
# Read back with:
#   audit_tail(n)          – last n entries this session
#   audit_search(action=, url=, error=True)  – filter entries

import uuid as _uuid
import datetime as _dt

_SESSION_ID   = os.environ.get("BU_SESSION_ID") or _uuid.uuid4().hex[:12]
_AUDIT_ENABLED = os.environ.get("BU_AUDIT", "1").lower() not in ("0", "false", "off")
_AUDIT_DIR    = Path(os.environ.get("BU_AUDIT_DIR") or Path.home() / ".browser-harness" / "audit")
_AUDIT_FILE   = None   # set on first write so the dir is only created if needed


def _audit_path():
    global _AUDIT_FILE
    if _AUDIT_FILE is None:
        _AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        date = _dt.date.today().isoformat()
        _AUDIT_FILE = _AUDIT_DIR / f"{date}_{_SESSION_ID}.jsonl"
    return _AUDIT_FILE


def _audit(action, params=None, result=None, duration_ms=None, error=None):
    if not _AUDIT_ENABLED:
        return
    entry = {
        "ts":          _dt.datetime.utcnow().isoformat() + "Z",
        "session":     _SESSION_ID,
        "action":      action,
        "params":      params,
        "result":      result,
        "duration_ms": duration_ms,
        "error":       str(error) if error else None,
    }
    # Drop None values to keep lines compact
    entry = {k: v for k, v in entry.items() if v is not None}
    try:
        with open(_audit_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass   # never crash the automation because of logging


def audit_log(action, params=None):
    """Manually write a custom entry to the audit log."""
    _audit(action, params)


def audit_tail(n=20):
    """Return the last n audit entries for this session."""
    try:
        lines = _audit_path().read_text(encoding="utf-8").splitlines()
        return [json.loads(l) for l in lines[-n:] if l.strip()]
    except Exception:
        return []


def audit_search(*, action=None, url=None, error=False, session=None, last_n=None):
    """Filter audit entries.

    audit_search(action="goto")          – all navigations
    audit_search(url="github.com")       – any entry whose params contain that string
    audit_search(error=True)             – all failed actions
    """
    try:
        path = _audit_path()
        lines = path.read_text(encoding="utf-8").splitlines()
        if last_n:
            lines = lines[-last_n:]
        out = []
        for l in lines:
            if not l.strip(): continue
            e = json.loads(l)
            if action  and e.get("action") != action:        continue
            if url     and url not in json.dumps(e.get("params") or {}): continue
            if error   and not e.get("error"):               continue
            if session and e.get("session") != session:      continue
            out.append(e)
        return out
    except Exception:
        return []


def audit_summary():
    """Print a summary of the current session to stderr."""
    entries = audit_tail(10000)
    if not entries:
        print("No audit entries yet.", file=sys.stderr)
        return
    actions = {}
    errors  = 0
    for e in entries:
        a = e.get("action","?")
        actions[a] = actions.get(a, 0) + 1
        if e.get("error"): errors += 1
    total_ms = sum(e.get("duration_ms", 0) for e in entries)
    print(f"\n{'─'*50}", file=sys.stderr)
    print(f"  Audit session: {_SESSION_ID}", file=sys.stderr)
    print(f"  File: {_audit_path()}", file=sys.stderr)
    print(f"  Entries: {len(entries)}  |  Errors: {errors}  |  Total time: {total_ms/1000:.1f}s", file=sys.stderr)
    print(f"  Actions:", file=sys.stderr)
    for a, n in sorted(actions.items(), key=lambda x: -x[1]):
        print(f"    {a:<25} {n}", file=sys.stderr)
    print(f"{'─'*50}\n", file=sys.stderr)


# ============================================================================
# CHECKPOINT / RESUME
# ============================================================================
# Survives crashes. Completed items are never re-processed.
#
# Usage:
#   ckpt = Checkpoint("my-scrape")
#   for item in items:
#       if ckpt.skip(item):    # already done — prints "skip" and continues
#           continue
#       # ... do work ...
#       ckpt.done(item)        # mark complete + flush to disk
#   ckpt.finish()              # print summary

class Checkpoint:
    """Persistent checkpoint for long-running loops.

    ckpt = Checkpoint("ap-hackathon-scrape")
    for cid, name in CASES:
        if ckpt.skip(cid):
            continue
        goto(f".../{cid}")
        # ... scrape ...
        ckpt.done(cid)
    ckpt.finish()
    """

    def __init__(self, name, directory=None):
        self.name = name
        base = Path(directory) if directory else Path(os.getcwd()) / ".checkpoints"
        base.mkdir(parents=True, exist_ok=True)
        self._path = base / f"{name}.json"
        self._completed: set = set()
        self._failed:    dict = {}   # key → error string
        self._t0 = time.time()
        self._load()
        _audit("checkpoint.open", {"name": name, "path": str(self._path),
                                   "already_done": len(self._completed)})
        if self._completed:
            _dash_print("·", f"Checkpoint '{name}' — resuming ({len(self._completed)} already done)")
        else:
            _dash_print("·", f"Checkpoint '{name}' — starting fresh")

    def _load(self):
        if self._path.exists():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                self._completed = set(data.get("completed", []))
                self._failed    = data.get("failed", {})
            except Exception:
                pass

    def _save(self):
        try:
            data = {
                "name":      self.name,
                "completed": sorted(self._completed),
                "failed":    self._failed,
                "updated":   _dt.datetime.utcnow().isoformat() + "Z",
            }
            self._path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            _dash_print("⚠", f"Checkpoint save failed: {e}", level="warn")

    def skip(self, key) -> bool:
        """Return True (and print a skip notice) if this key was already completed."""
        key = str(key)
        if key in self._completed:
            _dash_print("·", _DIM(f"skip  {key}  (already done)"))
            return True
        return False

    def done(self, key, result=None):
        """Mark key as completed and flush to disk."""
        key = str(key)
        self._completed.add(key)
        self._failed.pop(key, None)
        self._save()
        _audit("checkpoint.done", {"name": self.name, "key": key, "result": result})

    def fail(self, key, error):
        """Record a failure for key (does NOT mark as done — will be retried on next run)."""
        key = str(key)
        self._failed[str(key)] = str(error)
        self._save()
        _audit("checkpoint.fail", {"name": self.name, "key": key, "error": str(error)})

    def reset(self, key=None):
        """Remove key from completed (force re-run). Pass None to reset everything."""
        if key is None:
            self._completed.clear()
            self._failed.clear()
        else:
            self._completed.discard(str(key))
            self._failed.pop(str(key), None)
        self._save()

    def finish(self):
        """Print a summary and log to audit."""
        elapsed = time.time() - self._t0
        done = len(self._completed)
        fails = len(self._failed)
        msg = f"Checkpoint '{self.name}' — {done} done, {fails} failed, {elapsed:.1f}s"
        _dash_print("✓" if not fails else "⚠", _BOLD(msg), level="ok" if not fails else "warn")
        if self._failed:
            for k, e in self._failed.items():
                _dash_print("·", _DIM(f"  failed: {k} — {e}"))
        _audit("checkpoint.finish", {"name": self.name, "done": done,
                                     "failed": fails, "elapsed_s": round(elapsed, 2)})

    @property
    def completed(self) -> set:
        return set(self._completed)

    @property
    def failed(self) -> dict:
        return dict(self._failed)


# ============================================================================
# RETRY
# ============================================================================

def retry(fn, attempts=3, delay=2.0, label=None):
    """Call fn(), retrying up to `attempts` times on exception.

    retry(lambda: goto(url), attempts=3, delay=2)
    """
    label = label or getattr(fn, "__name__", "fn")
    last_err = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if i < attempts - 1:
                _dash_print("⚠", f"retry {label} ({i+1}/{attempts}) after error: {e}", level="warn")
                _audit("retry", {"label": label, "attempt": i+1, "error": str(e)})
                time.sleep(delay * (i + 1))   # back-off: 2s, 4s, 6s
    _audit("retry.exhausted", {"label": label, "attempts": attempts, "error": str(last_err)})
    raise last_err


# ============================================================================
# LIVE DASHBOARD
# ============================================================================

_ANSI = sys.stderr.isatty() or (hasattr(sys.stderr, "reconfigure"))
_T0   = time.time()
_dash_enabled = os.environ.get("BU_DASHBOARD", "1").lower() not in ("0", "false", "off")

def _c(code, text):
    if not _ANSI: return text
    return f"\033[{code}m{text}\033[0m"

_CYAN   = lambda t: _c("36", t)
_GREEN  = lambda t: _c("32", t)
_YELLOW = lambda t: _c("33", t)
_BOLD   = lambda t: _c("1",  t)
_DIM    = lambda t: _c("2",  t)
_RED    = lambda t: _c("31", t)

_prog_current = 0
_prog_total   = 0
_prog_label   = ""


def _elapsed():
    return f"{time.time() - _T0:.1f}s"


def _bar(current, total, width=20):
    if total <= 0: return ""
    filled = int(width * current / total)
    pct    = int(100 * current / total)
    bar    = "█" * filled + "░" * (width - filled)
    return f"[{_GREEN(bar)}] {_BOLD(str(pct)+'%')} ({current}/{total})"


def _dash_print(icon, msg, level="info"):
    if not _dash_enabled: return
    elapsed = _DIM(f"[{_elapsed()}]")
    if   level == "nav":  line = f"{elapsed} {_CYAN('→')} {msg}"
    elif level == "ok":   line = f"{elapsed} {_GREEN('✓')} {msg}"
    elif level == "warn": line = f"{elapsed} {_YELLOW('⚠')} {msg}"
    elif level == "err":  line = f"{elapsed} {_RED('✗')} {msg}"
    elif level == "wait": line = f"{elapsed} {_DIM('⏳')} {msg}"
    else:                 line = f"{elapsed} {_DIM('·')} {msg}"

    if _prog_total > 0:
        bar   = _bar(_prog_current, _prog_total)
        label = _DIM(f"  {_prog_label}") if _prog_label else ""
        print(f"{line}\n    {bar}{label}", file=sys.stderr, flush=True)
    else:
        print(line, file=sys.stderr, flush=True)


def status(msg):
    """Print a custom status message to the dashboard."""
    _dash_print("·", _BOLD(msg))


def progress(current, total, label=""):
    """Update the progress bar shown below every dashboard line."""
    global _prog_current, _prog_total, _prog_label
    _prog_current = current
    _prog_total   = total
    _prog_label   = label
    bar       = _bar(current, total)
    elapsed   = _DIM(f"[{_elapsed()}]")
    label_str = _DIM(f"  {label}") if label else ""
    print(f"{elapsed} {_BOLD('Progress')} {bar}{label_str}", file=sys.stderr, flush=True)


def progress_done(label="Done"):
    """Mark the progress bar complete."""
    global _prog_current, _prog_total, _prog_label
    if _prog_total > 0:
        _prog_current = _prog_total
        bar     = _bar(_prog_total, _prog_total)
        elapsed = _DIM(f"[{_elapsed()}]")
        print(f"{elapsed} {_GREEN('✓')} {_BOLD(label)} {bar}", file=sys.stderr, flush=True)
    _prog_total = 0


# ============================================================================
# SOCKET SEND
# ============================================================================

def _send(req):
    if _WINDOWS:
        port = int(open(_PORT_FILE).read().strip())
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", port))
    else:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    data = b""
    while not data.endswith(b"\n"):
        chunk = s.recv(1 << 20)
        if not chunk: break
        data += chunk
    s.close()
    r = json.loads(data)
    if "error" in r: raise RuntimeError(r["error"])
    return r


def cdp(method, session_id=None, **params):
    """Raw CDP. cdp('Page.navigate', url='...'), cdp('DOM.getDocument', depth=-1)."""
    return _send({"method": method, "params": params, "session_id": session_id}).get("result", {})


def drain_events(): return _send({"meta": "drain_events"})["events"]


# ============================================================================
# NAVIGATION
# ============================================================================

def goto(url):
    short = url if len(url) <= 80 else url[:77] + "..."
    _dash_print("→", f"goto  {_CYAN(short)}", level="nav")
    t0 = time.time()
    try:
        r = cdp("Page.navigate", url=url)
        _audit("goto", {"url": url}, duration_ms=int((time.time()-t0)*1000))
    except Exception as e:
        _audit("goto", {"url": url}, duration_ms=int((time.time()-t0)*1000), error=e)
        raise
    d = (Path(__file__).parent / "domain-skills" / (urlparse(url).hostname or "").removeprefix("www.").split(".")[0])
    return {**r, "domain_skills": sorted(p.name for p in d.rglob("*.md"))[:10]} if d.is_dir() else r


def page_info():
    """{url, title, w, h, sx, sy, pw, ph} — viewport + scroll + page size."""
    dialog = _send({"meta": "pending_dialog"}).get("dialog")
    if dialog:
        return {"dialog": dialog}
    r    = cdp("Runtime.evaluate",
               expression="JSON.stringify({url:location.href,title:document.title,w:innerWidth,h:innerHeight,sx:scrollX,sy:scrollY,pw:document.documentElement.scrollWidth,ph:document.documentElement.scrollHeight})",
               returnByValue=True)
    info  = json.loads(r["result"]["value"])
    title = info.get("title", "").replace("\U0001F7E2 ", "")
    # Grab body text for a real token estimate (separate CDP call, best-effort)
    try:
        body_r = cdp("Runtime.evaluate", expression="document.body && document.body.innerText || ''", returnByValue=True)
        body_text = body_r.get("result", {}).get("value") or ""
    except Exception:
        body_text = title + " " + info.get("url", "")
    if body_text:
        body_text = body_text.encode("utf-8", "replace").decode("utf-8")
        _tok_track(body_text)
        _dash_print("✓", f"page  {_DIM(title[:55])}  {_DIM(info.get('url','')[:55])}", level="ok")
        _dash_print("·", f"  {_DIM(f'{len(body_text):,} chars')}  {_tok_display(body_text)}")
    else:
        _dash_print("✓", f"page  {_DIM(title[:60])}  {_DIM(info.get('url','')[:60])}", level="ok")
    _audit("page_info", {"url": info.get("url"), "title": title})
    return info


# ============================================================================
# INPUT
# ============================================================================

def click(x, y, button="left", clicks=1):
    _dash_print("·", f"click ({int(x)}, {int(y)})")
    t0 = time.time()
    cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button=button, clickCount=clicks)
    cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button=button, clickCount=clicks)
    _audit("click", {"x": int(x), "y": int(y), "button": button}, duration_ms=int((time.time()-t0)*1000))


def type_text(text):
    preview = text[:40] + ("..." if len(text) > 40 else "")
    _dash_print("·", f"type  {_DIM(repr(preview))}")
    cdp("Input.insertText", text=text)
    _audit("type_text", {"length": len(text), "preview": preview})


_KEYS = {
    "Enter": (13,"Enter","\r"), "Tab": (9,"Tab","\t"), "Backspace": (8,"Backspace",""),
    "Escape": (27,"Escape",""), "Delete": (46,"Delete",""), " ": (32,"Space"," "),
    "ArrowLeft": (37,"ArrowLeft",""), "ArrowUp": (38,"ArrowUp",""),
    "ArrowRight": (39,"ArrowRight",""), "ArrowDown": (40,"ArrowDown",""),
    "Home": (36,"Home",""), "End": (35,"End",""),
    "PageUp": (33,"PageUp",""), "PageDown": (34,"PageDown",""),
}

def press_key(key, modifiers=0):
    """Modifiers bitfield: 1=Alt, 2=Ctrl, 4=Meta(Cmd), 8=Shift."""
    _dash_print("·", f"key   {_DIM(key)}")
    vk, code, text = _KEYS.get(key, (ord(key[0]) if len(key) == 1 else 0, key, key if len(key) == 1 else ""))
    base = {"key": key, "code": code, "modifiers": modifiers, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    cdp("Input.dispatchKeyEvent", type="keyDown", **base, **({"text": text} if text else {}))
    if text and len(text) == 1:
        cdp("Input.dispatchKeyEvent", type="char", text=text, **{k: v for k, v in base.items() if k != "text"})
    cdp("Input.dispatchKeyEvent", type="keyUp", **base)
    _audit("press_key", {"key": key})


def scroll(x, y, dy=-300, dx=0):
    cdp("Input.dispatchMouseEvent", type="mouseWheel", x=x, y=y, deltaX=dx, deltaY=dy)


# ============================================================================
# VISUAL
# ============================================================================

def screenshot(path=os.path.join(tempfile.gettempdir(), "shot.png"), full=False):
    _dash_print("·", f"screenshot → {_DIM(path)}")
    t0 = time.time()
    try:
        r = cdp("Page.captureScreenshot", format="png", captureBeyondViewport=full)
        open(path, "wb").write(base64.b64decode(r["data"]))
        dur = int((time.time()-t0)*1000)
        _dash_print("✓", f"saved  {_GREEN(path)}", level="ok")
        _audit("screenshot", {"path": path, "full": full}, duration_ms=dur)
    except Exception as e:
        _audit("screenshot", {"path": path}, error=e)
        raise
    return path


# ============================================================================
# TABS
# ============================================================================

def list_tabs(include_chrome=True):
    out = []
    for t in cdp("Target.getTargets")["targetInfos"]:
        if t["type"] != "page": continue
        url = t.get("url", "")
        if not include_chrome and url.startswith(INTERNAL): continue
        out.append({"targetId": t["targetId"], "title": t.get("title",""), "url": url})
    return out


def current_tab():
    t = cdp("Target.getTargetInfo").get("targetInfo", {})
    return {"targetId": t.get("targetId"), "url": t.get("url",""), "title": t.get("title","")}


def _mark_tab():
    try: cdp("Runtime.evaluate", expression="if(!document.title.startsWith('\U0001F7E2'))document.title='\U0001F7E2 '+document.title")
    except Exception: pass


def switch_tab(target_id):
    try: cdp("Runtime.evaluate", expression="if(document.title.startsWith('\U0001F7E2 '))document.title=document.title.slice(2)")
    except Exception: pass
    cdp("Target.activateTarget", targetId=target_id)
    sid = cdp("Target.attachToTarget", targetId=target_id, flatten=True)["sessionId"]
    _send({"meta": "set_session", "session_id": sid})
    _mark_tab()
    _audit("switch_tab", {"target_id": target_id})
    return sid


def new_tab(url="about:blank"):
    tid = cdp("Target.createTarget", url="about:blank")["targetId"]
    switch_tab(tid)
    if url != "about:blank":
        _dash_print("→", f"new tab → {_CYAN(url[:80])}", level="nav")
        goto(url)
    else:
        _dash_print("·", "new tab (blank)")
    _audit("new_tab", {"url": url})
    return tid


def ensure_real_tab():
    """Switch to a real user tab if current is chrome:// / internal / stale."""
    tabs = list_tabs(include_chrome=False)
    if not tabs: return None
    try:
        cur = current_tab()
        if cur["url"] and not cur["url"].startswith(INTERNAL):
            return cur
    except Exception:
        pass
    switch_tab(tabs[0]["targetId"])
    return tabs[0]


def iframe_target(url_substr):
    for t in cdp("Target.getTargets")["targetInfos"]:
        if t["type"] == "iframe" and url_substr in t.get("url",""):
            return t["targetId"]
    return None


# ============================================================================
# UTILITY
# ============================================================================

def wait(seconds=1.0):
    if seconds >= 1.0:
        _dash_print("·", f"wait  {seconds}s", level="wait")
    time.sleep(seconds)


def wait_for_load(timeout=15.0):
    """Poll document.readyState == 'complete' or timeout."""
    _dash_print("·", "waiting for page load...", level="wait")
    t0 = time.time()
    deadline = t0 + timeout
    while time.time() < deadline:
        if js("document.readyState") == "complete":
            dur = time.time() - t0
            _dash_print("✓", f"loaded in {dur:.1f}s", level="ok")
            _audit("wait_for_load", {"timeout": timeout}, duration_ms=int(dur*1000))
            return True
        time.sleep(0.3)
    _dash_print("⚠", f"load timeout after {timeout}s", level="warn")
    _audit("wait_for_load", {"timeout": timeout}, error="timeout")
    return False


def js(expression, target_id=None):
    """Run JS in the attached tab (default) or inside an iframe target."""
    sid  = cdp("Target.attachToTarget", targetId=target_id, flatten=True)["sessionId"] if target_id else None
    r    = cdp("Runtime.evaluate", session_id=sid, expression=expression, returnByValue=True, awaitPromise=True)
    val  = r.get("result", {}).get("value")
    if isinstance(val, str) and len(val) > 200:   # only track substantial text returns
        safe = val.encode("utf-8", "replace").decode("utf-8")
        _tok_track(safe)
        _dash_print("·", f"  {_DIM(f'{len(safe):,} chars')}  {_tok_display(safe)}")
    return val


_KC = {"Enter":13,"Tab":9,"Escape":27,"Backspace":8," ":32,
       "ArrowLeft":37,"ArrowUp":38,"ArrowRight":39,"ArrowDown":40}


def dispatch_key(selector, key="Enter", event="keypress"):
    """Dispatch a DOM KeyboardEvent on the matched element."""
    kc = _KC.get(key, ord(key) if len(key) == 1 else 0)
    js(f"(()=>{{const e=document.querySelector({json.dumps(selector)});if(e){{e.focus();e.dispatchEvent(new KeyboardEvent({json.dumps(event)},{{key:{json.dumps(key)},code:{json.dumps(key)},keyCode:{kc},which:{kc},bubbles:true}}));}}}})()")


def upload_file(selector, path):
    """Set files on a file input via CDP DOM.setFileInputFiles."""
    _dash_print("·", f"upload {_DIM(path)} → {_DIM(selector)}")
    doc = cdp("DOM.getDocument", depth=-1)
    nid = cdp("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector=selector)["nodeId"]
    if not nid: raise RuntimeError(f"no element for {selector}")
    cdp("DOM.setFileInputFiles", files=[path] if isinstance(path, str) else list(path), nodeId=nid)
    _audit("upload_file", {"selector": selector, "path": path})


def http_get(url, headers=None, timeout=20.0):
    """Pure HTTP — no browser. Use for static pages / APIs. Wrap in ThreadPoolExecutor for bulk."""
    import gzip
    _dash_print("·", f"http  {_DIM(url[:80])}")
    t0 = time.time()
    h  = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"}
    if headers: h.update(headers)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            data = r.read()
            if r.headers.get("Content-Encoding") == "gzip": data = gzip.decompress(data)
            result = data.decode()
            dur = int((time.time()-t0)*1000)
            _tok_track(result)
            _audit("http_get", {"url": url}, result={"bytes": len(result)}, duration_ms=dur)
            _dash_print("·", f"  {_DIM(f'{len(result):,} chars')}  {_tok_display(result)}")
            return result
    except Exception as e:
        _audit("http_get", {"url": url}, duration_ms=int((time.time()-t0)*1000), error=e)
        raise


# ============================================================================
# TOKEN ESTIMATION
# ============================================================================
# Heuristic: 4 chars ≈ 1 token (BPE average; ±20%).
# Pricing (per million tokens, 2025 Anthropic list prices):
#   sonnet  input $3.00   output $15.00
#   haiku   input $0.80   output $4.00
#   opus    input $15.00  output $75.00

_PRICING = {
    "sonnet": {"input": 3.00,  "output": 15.00},
    "haiku":  {"input": 0.80,  "output": 4.00},
    "opus":   {"input": 15.00, "output": 75.00},
}

_SESSION_TOKENS = 0   # accumulated input tokens this session
_SESSION_CHARS  = 0   # accumulated chars


def _tok(text: str) -> int:
    """Rough token count: len(text) // 4."""
    return max(1, len(str(text)) // 4)


def _tok_track(text: str):
    global _SESSION_TOKENS, _SESSION_CHARS
    chars  = len(str(text))
    tokens = chars // 4
    _SESSION_TOKENS += tokens
    _SESSION_CHARS  += chars


def _tok_display(text: str, model: str = "sonnet") -> str:
    """Return a short string like '~3,200 tok | $0.010' for dashboard use."""
    t    = _tok(text)
    rate = _PRICING.get(model, _PRICING["sonnet"])["input"]
    cost = t * rate / 1_000_000
    tok_str  = f"~{t:,} tok"
    cost_str = f"${cost:.3f}"
    session_str = ""
    if _SESSION_TOKENS >= 1_000:
        s_cost = _SESSION_TOKENS * rate / 1_000_000
        session_str = _DIM(f"  [session: ~{_SESSION_TOKENS:,} tok | ${s_cost:.3f}]")
    return _CYAN(tok_str) + _DIM(f" | {cost_str}") + session_str


def tokens(text, model="sonnet", direction="input"):
    """Estimate token count and cost for a piece of text.

    tokens("hello world")
    → {'chars': 11, 'tokens': 2, 'cost_usd': 0.000006, 'model': 'sonnet'}

    model: 'sonnet' | 'haiku' | 'opus'
    direction: 'input' | 'output'
    """
    text = str(text)
    t    = _tok(text)
    rate = _PRICING.get(model, _PRICING["sonnet"])[direction]
    cost = t * rate / 1_000_000
    return {"chars": len(text), "tokens": t, "cost_usd": round(cost, 6), "model": model}


def token_summary(model="sonnet"):
    """Print session-wide token accumulation to stderr."""
    rate   = _PRICING.get(model, _PRICING["sonnet"])["input"]
    cost   = _SESSION_TOKENS * rate / 1_000_000
    print(f"\n{'─'*50}", file=sys.stderr)
    print(f"  Token summary  (session {_SESSION_ID})", file=sys.stderr)
    print(f"  Model:   {model} @ ${rate:.2f}/MTok input", file=sys.stderr)
    print(f"  Chars:   {_SESSION_CHARS:,}", file=sys.stderr)
    print(f"  Tokens:  ~{_SESSION_TOKENS:,}", file=sys.stderr)
    print(f"  Cost:    ~${cost:.4f}", file=sys.stderr)
    print(f"{'─'*50}\n", file=sys.stderr)


# ============================================================================
# STAGE RUNNER  — staged releases + process controls
# ============================================================================
# Milestones: Alpha 5%, Beta-A 10%, Beta-B 15%, Partial 20%, Half 50%, Full 100%
# Each milestone auto-saves a snapshot: .stage-results/<name>_<stage>.json
#
# Keyboard controls (non-blocking, background thread):
#   [P] pause  — freezes after the current item finishes
#   [R] resume — continues from where it paused
#   [Q] quit   — saves checkpoint + exits cleanly
#
# Control-file fallback (useful in scripts / CI):
#   echo pause  > .bh-control
#   echo resume > .bh-control
#   echo quit   > .bh-control

_MILESTONES = [
    ("Alpha",   5),
    ("Beta-A", 10),
    ("Beta-B", 15),
    ("Partial", 20),
    ("Half",   50),
    ("Full",  100),
]


def _read_ctrl_file():
    """Check .bh-control for a control command (pause/resume/quit). Returns lowercased word or None."""
    p = Path(".bh-control")
    if p.exists():
        try:
            cmd = p.read_text(encoding="utf-8").strip().lower()
            p.write_text("", encoding="utf-8")   # consume it
            if cmd in ("pause", "resume", "quit", "exit"):
                return "quit" if cmd == "exit" else cmd
        except Exception:
            pass
    return None


def _nonblocking_key():
    """Return a single character if one is ready on the keyboard, else None."""
    try:
        if _WINDOWS:
            import msvcrt
            if msvcrt.kbhit():
                return msvcrt.getwch().lower()
        else:
            import select, tty, termios
            fd = sys.stdin.fileno() if not sys.stdin.isatty() else open("/dev/tty").fileno()
            if select.select([fd], [], [], 0)[0]:
                old = termios.tcgetattr(fd)
                try:
                    tty.setraw(fd)
                    return os.read(fd, 1).decode(errors="ignore").lower()
                finally:
                    termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        pass
    return None


class StageRunner:
    """Iterator that wraps a list with milestones, pause/resume/quit controls.

    runner = StageRunner("ap-hackathon", items=CASES)
    for cid, name in runner:
        progress(runner.i, runner.total, name)
        text = scrape(cid)
        runner.result(cid, {"name": name, "text": text})
    runner.finish()

    Snapshots auto-saved to: .stage-results/<name>_<stage>.json
    Controls: [P]ause  [R]esume  [Q]uit    (or: echo pause > .bh-control)
    """

    def __init__(self, name: str, items, directory=None):
        self.name    = name
        self._items  = list(items)
        self.total   = len(self._items)
        self.i       = 0                  # current 1-based index (set before yield)
        self._results: dict = {}
        self._paused  = False
        self._quit    = False
        self._t0      = time.time()
        self._base    = Path(directory) if directory else Path(os.getcwd()) / ".stage-results"
        self._base.mkdir(parents=True, exist_ok=True)
        self._milestones_hit: set = set()
        _dash_print("·", _BOLD(f"StageRunner '{name}' — {self.total} items"))
        _dash_print("·", _DIM("Controls: [P]ause  [R]esume  [Q]uit  (or: echo pause > .bh-control)"))

    def __iter__(self):
        for idx, item in enumerate(self._items):
            self.i = idx + 1

            # Check for control commands
            self._poll_controls()

            if self._quit:
                _dash_print("⚠", _YELLOW(f"StageRunner '{self.name}' — quit at item {self.i}/{self.total}"), level="warn")
                self._save_snapshot("quit-checkpoint")
                return

            # Pause: block until resumed or quit
            if self._paused:
                _dash_print("·", _YELLOW("⏸  Paused — press [R] or: echo resume > .bh-control"), level="warn")
                while self._paused and not self._quit:
                    time.sleep(0.3)
                    self._poll_controls()
                if self._quit:
                    _dash_print("⚠", _YELLOW(f"StageRunner '{self.name}' — quit while paused"), level="warn")
                    self._save_snapshot("quit-checkpoint")
                    return
                _dash_print("·", _GREEN("▶  Resumed"), level="ok")

            yield item

            # Check milestone after each item
            pct = int(100 * self.i / self.total)
            for stage_name, threshold in _MILESTONES:
                if pct >= threshold and threshold not in self._milestones_hit:
                    self._milestones_hit.add(threshold)
                    self._save_snapshot(stage_name)
                    _dash_print("✓", _GREEN(f"★  Milestone: {stage_name} ({threshold}%)  — snapshot saved"), level="ok")

    def result(self, key, value):
        """Store a result for key. Used when building up output."""
        self._results[str(key)] = value

    def _poll_controls(self):
        """Check keyboard + control file for pause/resume/quit."""
        # Control file (highest priority)
        cmd = _read_ctrl_file()
        if cmd == "pause":
            self._paused = True
        elif cmd == "resume":
            self._paused = False
        elif cmd == "quit":
            self._quit = True
            return

        # Keyboard (non-blocking)
        ch = _nonblocking_key()
        if ch == "p":
            self._paused = True
        elif ch == "r":
            self._paused = False
        elif ch == "q":
            self._quit = True

    def _save_snapshot(self, stage: str):
        """Write .stage-results/<name>_<stage>.json."""
        safe_stage = stage.lower().replace(" ", "-").replace("/", "-")
        path = self._base / f"{self.name}_{safe_stage}.json"
        payload = {
            "name":        self.name,
            "stage":       stage,
            "i":           self.i,
            "total":       self.total,
            "pct":         round(100 * self.i / self.total, 1) if self.total else 0,
            "results":     self._results,
            "saved_at":    _dt.datetime.utcnow().isoformat() + "Z",
            "elapsed_s":   round(time.time() - self._t0, 2),
        }
        try:
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
            _audit("stage_snapshot", {"name": self.name, "stage": stage, "path": str(path),
                                      "items_done": self.i, "total": self.total})
        except Exception as e:
            _dash_print("⚠", f"snapshot save failed: {e}", level="warn")

    def finish(self):
        """Save final snapshot + print summary."""
        if self.total and self.i == self.total and 100 not in self._milestones_hit:
            self._save_snapshot("Full")
        elapsed = time.time() - self._t0
        done    = len(self._results)
        _dash_print("✓", _BOLD(f"StageRunner '{self.name}' complete — {done}/{self.total} results in {elapsed:.1f}s"), level="ok")
        _dash_print("·", _DIM(f"Snapshots: {self._base}"))
        _audit("stage_runner.finish", {"name": self.name, "done": done,
                                       "total": self.total, "elapsed_s": round(elapsed, 2)})

    @property
    def results(self) -> dict:
        return dict(self._results)

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_quit(self) -> bool:
        return self._quit
