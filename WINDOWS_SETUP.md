# Browser-Harness — Windows Setup Guide

Everything you need to get browser-harness running on a fresh Windows machine.

---

## Prerequisites

Install these once. Both have simple Windows installers.

### 1. Python 3.11 or later
Download from https://www.python.org/downloads/

During install — tick **"Add python.exe to PATH"** before clicking Install.

Verify:
```
python --version
```

### 2. uv (Python package manager)
Open PowerShell and run:
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```
Close and reopen PowerShell after install.

Verify:
```
uv --version
```

### 3. Google Chrome
Download from https://www.google.com/chrome/

That's all you need. No other tools required.

---

## Get the Code

### Option A — Clone with Git (recommended if you have Git)
```powershell
git clone https://github.com/browser-use/browser-harness
cd browser-harness
```

### Option B — Download ZIP
1. Go to https://github.com/browser-use/browser-harness
2. Click **Code → Download ZIP**
3. Extract the ZIP to a folder, e.g. `C:\browser-harness`
4. Open PowerShell and `cd` into that folder

---

## Install Dependencies

Inside the `browser-harness` folder run:
```powershell
uv sync
```

This downloads and installs all Python packages into a local `.venv` folder.
Takes about 30 seconds on first run.

---

## Quick Test

Run this to verify everything is working:
```powershell
uv run run.py
```
Then paste this and press Enter twice (or Ctrl+Z then Enter on Windows):
```python
print(page_info())
```

You should see Chrome open (or run headless) and print the current page info.

---

## Running Scripts

All scripts are run with `uv run run.py` and Python code piped in via stdin.

**Inline (heredoc style):**
```powershell
uv run run.py << 'PY'
goto("https://example.com")
wait_for_load()
print(page_info())
PY
```

**From a .py file:**
```powershell
uv run run.py < my_script.py
```

---

## Headless vs Headed Mode

| Mode | How | When to use |
|------|-----|-------------|
| Auto (default) | Connects to your open Chrome, else launches headless | Day-to-day use |
| Headless | `$env:BU_HEADLESS=1` before running | Servers, automation, no screen |
| Headed (wait for Chrome) | `$env:BU_HEADLESS=0` before running | You want to watch the browser |

Set headless for a session:
```powershell
$env:BU_HEADLESS = "1"
uv run run.py < my_script.py
```

---

## Key Features & How to Use Them

### Navigation
```python
goto("https://example.com")
wait_for_load()
info = page_info()        # returns url, title, viewport size
print(info)
```

### Extract Page Text
```python
text = js("document.body.innerText")
print(text)
```

### Screenshot
```python
screenshot("C:/Users/YourName/Desktop/shot.png")
# or full-page:
screenshot("shot.png", full=True)
```

### Click & Type
```python
click(500, 300)           # click at x=500, y=300
type_text("hello world")
press_key("Enter")
```

### HTTP Fetch (no browser, fast)
```python
html = http_get("https://example.com")
print(len(html), "chars")
```

### Token Estimation
```python
# Check cost before sending text to an AI model
t = tokens("some large text here", model="sonnet")
print(t)   # {'chars': 20, 'tokens': 5, 'cost_usd': 0.000015, 'model': 'sonnet'}

# Session running total (shown automatically on each page load)
token_summary()
```

### Checkpoint — Crash-Safe Resume
```python
ckpt = Checkpoint("my-job")
for item in my_list:
    if ckpt.skip(item):    # skips items already done on previous runs
        continue
    # ... do work ...
    ckpt.done(item)
ckpt.finish()
```

### Staged Releases + Process Controls
```python
runner = StageRunner("my-job", items=my_list)
for item in runner:
    progress(runner.i, runner.total, str(item))
    result = js("document.body.innerText")
    runner.result(item, {"text": result})
runner.finish()
```

Auto-saves snapshots at Alpha(5%), Beta-A(10%), Beta-B(15%), Partial(20%), Half(50%), Full(100%)
into `.stage-results/` folder.

**Keyboard controls during a run:**
- `P` — Pause after current item
- `R` — Resume
- `Q` — Quit and save checkpoint

**Or use a control file (works in scripts):**
```powershell
echo pause > .bh-control
echo resume > .bh-control
echo quit > .bh-control
```

### Retry with Back-off
```python
result = retry(lambda: goto("https://example.com"), attempts=3, delay=2.0)
```

### Audit Log
Every action is automatically logged to:
```
C:\Users\<YourName>\.browser-harness\audit\YYYY-MM-DD_<session>.jsonl
```

```python
audit_tail(10)            # last 10 entries
audit_search(action="goto")
audit_search(error=True)  # all failures
audit_summary()           # print full session report
```

### Multiple Tabs
```python
tabs = list_tabs()
new_tab("https://example.com")
switch_tab(tabs[0]["targetId"])
```

---

## Example: Scrape a Product Page

```python
goto("https://shop.pyramidvalley.org/products/gir-cow-a2-ghee")
wait_for_load()
info = page_info()
text = js("document.body.innerText")

# Save to file
with open("product.txt", "w", encoding="utf-8") as f:
    f.write(f"URL: {info['url']}\n")
    f.write(f"Title: {info['title']}\n\n")
    f.write(text)

token_summary()
print("Done. Saved to product.txt")
```

---

## Example: Scrape Multiple Pages with StageRunner

```python
PAGES = [
    ("page1", "https://example.com/page1"),
    ("page2", "https://example.com/page2"),
    ("page3", "https://example.com/page3"),
]

runner = StageRunner("my-scrape", items=PAGES)
results = {}

for name, url in runner:
    progress(runner.i, runner.total, name)
    goto(url)
    wait_for_load()
    text = js("document.body.innerText") or ""
    runner.result(name, {"url": url, "text": text})

runner.finish()
token_summary()
```

---

## Troubleshooting

| Problem | Fix |
|---------|-----|
| `uv: command not found` | Close and reopen PowerShell after installing uv |
| `python: command not found` | Reinstall Python and tick "Add to PATH" |
| `no close frame received or sent` | Daemon lost connection. Run: `python -c "import sys; sys.path.insert(0,'.'); from admin import restart_daemon; restart_daemon()"` then retry |
| Chrome shows "Allow remote debugging" | Click **Allow** in Chrome. Only needed once per profile |
| Script hangs at `wait_for_load` | Page may need more time — try `wait_for_load(30)` |
| Unicode errors on Windows | Already handled. If you see one, ensure your .py file is saved as UTF-8 |

---

## Folder Structure After Install

```
browser-harness/
├── helpers.py          ← all browser functions (goto, js, screenshot, etc.)
├── daemon.py           ← background CDP relay process
├── admin.py            ← daemon management
├── run.py              ← entry point
├── .env.example        ← copy to .env for API keys
├── .checkpoints/       ← auto-created: crash-safe checkpoint files
├── .stage-results/     ← auto-created: milestone snapshot files
└── .venv/              ← auto-created by uv sync
```

Audit logs go to: `C:\Users\<YourName>\.browser-harness\audit\`

---

## Environment Variables (optional)

Copy `.env.example` to `.env` and edit:

```
BROWSER_USE_API_KEY=your_key   # only needed for cloud browsers
BU_HEADLESS=1                  # force headless Chrome
BU_NAME=myproject              # isolate daemon per project
BU_AUDIT=0                     # disable audit logging
```

---

*Built on [browser-harness](https://github.com/browser-use/browser-harness) with Windows support, token estimation, staged releases, and process controls.*
