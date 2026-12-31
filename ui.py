#!/usr/bin/env python3
"""rss2tg web UI - edit config.yml from a browser.

Stdlib-only (http.server + the yaml already required by rss2tg.py) so the
Docker image stays dependency-free. Started via `python rss2tg.py --ui`.

NO AUTHENTICATION: the page shows bot tokens and accepts changes for anyone
who can reach the port. Intended for a LAN / private network only - do not
expose it to the internet without adding auth in front (reverse proxy, ...).

What it edits (mirrors the YAML config exactly):
  global: interval, send_delay, state_db, http_timeout, retention_days,
          log_level, bootstrap
  per feed: url, name, bot_token, chat_id, interval (override),
            include_description, include_statistics, disable_preview
  feeds can be added (draft) and deleted.

Workflow (deliberately git-like):
  * Every change - field edits, "Add feed", "Delete this feed" - is kept in
    a server-side in-memory draft. Nothing touches config.yml until
    "Save config" (the commit), which validates and writes the file.
  * "Discard changes" drops the draft and reloads the file. Restarting the
    UI also drops unsaved drafts.

Notes:
  * Saving rewrites config.yml with yaml.safe_dump - original comments are
    NOT preserved. The previous file is kept as config.yml.bak first.
  * The poller reads the config once at startup; after editing, restart the
    service (docker compose restart rss2tg) for changes to take effect.
"""

from __future__ import annotations

import copy
import html
import os
import shutil
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

from rss2tg import Config, ConfigError

DEFAULT_UI_HOST = "0.0.0.0"
DEFAULT_UI_PORT = 8080

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
BOOTSTRAPS = ("skip", "send")

_HEADER = (
    "# rss2telegram configuration - edited via the web UI.\n"
    "# Comments are not preserved; the previous version is in config.yml.bak.\n"
)

CSS = """
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { font-family: system-ui, sans-serif; margin: 0; background: #f4f5f7;
       color: #1c1e21; }
@media (prefers-color-scheme: dark) { body { background: #17181c; color: #e8e8ea; }
  .card, header { background: #232429 !important; border-color: #3a3b40 !important; }
  input, select { background: #17181c; color: #e8e8ea; border-color: #3a3b40 !important; } }
header { background: #fff; border-bottom: 1px solid #ddd; padding: 14px 22px;
         display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
header h1 { font-size: 19px; margin: 0; }
header .path { color: #777; font-size: 13px; }
main { max-width: 980px; margin: 0 auto; padding: 18px; }
.card { background: #fff; border: 1px solid #ddd; border-radius: 10px;
        padding: 16px 18px; margin-bottom: 16px; }
.card h2 { font-size: 15px; margin: 0 0 12px; text-transform: uppercase;
           letter-spacing: .04em; color: #555; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
        gap: 10px 16px; }
label { display: flex; flex-direction: column; font-size: 13px; gap: 4px; }
label.check { flex-direction: row; align-items: center; gap: 8px; font-size: 14px; }
input[type=text], input[type=number], select {
  padding: 7px 9px; border: 1px solid #bbb; border-radius: 6px; font-size: 14px;
  font-family: inherit; width: 100%; }
.hint { font-size: 12px; color: #888; }
button { padding: 8px 16px; border-radius: 7px; border: 1px solid #999;
         background: #fff; font-size: 14px; cursor: pointer; }
button.primary { background: #1a63d1; border-color: #1a63d1; color: #fff; }
button.danger { color: #b3261e; border-color: #b3261e; }
button:hover { filter: brightness(0.95); }
.bar { display: flex; gap: 10px; align-items: center; margin: 4px 0 18px;
       flex-wrap: wrap; }
.banner { padding: 10px 14px; border-radius: 8px; margin-bottom: 14px;
          font-size: 14px; white-space: pre-wrap; }
.banner.ok { background: #e2f3e5; color: #1e4620; }
.banner.err { background: #fdecea; color: #7a1c15; }
.banner.info { background: #e3edfb; color: #1a3d6d; }
.banner.warn { background: #fff4d9; color: #6b530a; }
.feedhead { display: flex; justify-content: space-between; align-items: center; }
.badge { font-size: 12px; color: #888; }
/* Must come after the base button rules: same specificity, last one wins. */
@media (prefers-color-scheme: dark) {
  button { background: #2e2f34; color: #e8e8ea; border-color: #4a4b50; }
  button.primary { background: #1f6fe0; border-color: #1f6fe0; color: #fff; }
  button.danger { color: #f28b82; border-color: #f28b82; }
}
"""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>rss2tg config</title><style>{css}</style></head>
<body>
<header><h1>rss2telegram &mdash; config editor</h1>
<span class="path">{path}</span></header>
<main>
{banner}
<form method="post" action="/">
<input type="hidden" name="delete_i" value="">
<div class="bar">
  <button type="submit" name="action" value="save" class="primary">Save config</button>
  <button type="submit" name="action" value="add" formnovalidate>Add feed</button>
  <button type="submit" name="action" value="discard" formnovalidate>Discard changes</button>
  <span class="hint">Edits stay in memory; Save commits them to config.yml.</span>
</div>
<div class="card"><h2>Global settings</h2>
<div class="grid">
  <label>interval, seconds<input type="number" name="g_interval" min="30" value="{g_interval}">
    <span class="hint">default poll interval for feeds without their own</span></label>
  <label>send_delay, seconds<input type="number" name="g_send_delay" min="0" step="0.1" value="{g_send_delay}">
    <span class="hint">pause between two consecutive messages</span></label>
  <label>http_timeout, seconds<input type="number" name="g_http_timeout" min="1" step="1" value="{g_http_timeout}"></label>
  <label>retention_days<input type="number" name="g_retention_days" min="0" value="{g_retention_days}">
    <span class="hint">0 = keep history forever</span></label>
  <label>log_level<select name="g_log_level">{log_levels}</select></label>
  <label>bootstrap<select name="g_bootstrap">{bootstraps}</select>
    <span class="hint">skip = baseline current items on first sight</span></label>
  <label>state_db<input type="text" name="g_state_db" value="{g_state_db}">
    <span class="hint">SQLite dedupe database path inside the container</span></label>
</div></div>
{feeds}
</form>
</main></body></html>
"""

FEED_CARD = """<div class="card">
<div class="feedhead"><h2>Feed {i}: {title}</h2>
<span class="badge">effective interval: {eff_interval}s</span></div>
<div class="grid">
  <label>url<input type="text" name="f_url_{i}" value="{url}" required>
  <label>name (display)<input type="text" name="f_name_{i}" value="{name}">
  <label>bot_token<input type="text" name="f_token_{i}" value="{token}" required>
  <label>chat_id<input type="text" name="f_chat_{i}" value="{chat}" required>
  <label>interval, seconds (override)<input type="number" name="f_interval_{i}" min="30" value="{interval}">
    <span class="hint">empty = use global ({g_interval}s)</span></label>
  <label class="check"><input type="checkbox" name="f_desc_{i}" {desc_checked}>include_description</label>
  <label class="check"><input type="checkbox" name="f_stats_{i}" {stats_checked}>include_statistics</label>
  <label class="check"><input type="checkbox" name="f_preview_{i}" {preview_checked}>disable_preview</label>
</div>
<div class="bar"><button type="submit" name="action" value="delete" class="danger"
  formnovalidate onclick="this.form.delete_i.value='{i}'">Delete this feed</button></div>
</div>"""


class Store:
    """Config file access with an in-memory draft, validation and .bak backup.

    Git-like: add/delete/field edits accumulate in `draft` (memory only);
    commit() is the single place that writes the file, and only after
    validation passes. discard() drops the draft.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.draft = None  # in-memory working copy; None = "same as the file"

    @property
    def has_draft(self):
        with self.lock:
            return self.draft is not None

    def load_raw(self):
        """Read the config file from disk."""
        with open(self.path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
        if not isinstance(raw, dict):
            raise ConfigError("config root must be a mapping")
        return raw

    def working_raw(self):
        """The draft if one exists, else a fresh read of the file."""
        with self.lock:
            if self.draft is not None:
                return copy.deepcopy(self.draft), None
        try:
            return self.load_raw(), None
        except Exception as exc:  # noqa: BLE001 - surface any load problem
            return None, f"cannot read config: {exc}"

    def set_draft(self, raw):
        with self.lock:
            self.draft = raw

    def discard(self):
        with self.lock:
            self.draft = None

    def commit(self, raw, validate=True):
        """Validate and write the file; clears the draft on success."""
        error = self.write_raw(raw, validate)
        if error is None:
            self.discard()
        return error

    def write_raw(self, raw, validate):
        """Write raw back to the config file. Returns None or an error string."""
        if validate:
            try:
                Config(raw)  # full validation, same rules as the poller
            except ConfigError as exc:
                return str(exc)
            except (TypeError, ValueError) as exc:
                return f"invalid value: {exc}"
        text = _HEADER + yaml.safe_dump(raw, allow_unicode=True, sort_keys=False)
        mode = 0o644
        if os.path.isfile(self.path):
            mode = os.stat(self.path).st_mode & 0o777
            shutil.copy2(self.path, self.path + ".bak")
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(self.path)) or ".",
                                   prefix=".config-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            # mkstemp creates 0600; the poller may run under a different uid
            # and must still be able to read the file - keep the old mode.
            os.chmod(tmp, mode)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return None


def _bool(form, key):
    return key in form


def _form_get(form, key, default=""):
    values = form.get(key)
    return values[0].strip() if values else default


def _int_flex(value):
    """int() that also accepts '1800.0' (hand-edited YAML floats)."""
    return int(float(value))


def build_raw(base, form):
    """Merge form values into base (a private copy of the working config)."""
    raw = copy.deepcopy(base)
    feeds = raw.get("feeds")
    if not isinstance(feeds, list):
        feeds = []

    # --- global section ---
    def put_number(key, yaml_key, cast, minimum=None):
        value = _form_get(form, key)
        if value == "":
            raw.pop(yaml_key, None)  # empty = built-in default
            return None
        try:
            number = cast(value)
        except ValueError:
            return f"{yaml_key}: not a number: {value!r}"
        if minimum is not None and number < minimum:
            return f"{yaml_key}: must be >= {minimum}"
        raw[yaml_key] = number
        return None

    for key, yaml_key, cast, minimum in (
        ("g_interval", "interval", _int_flex, 30),
        ("g_send_delay", "send_delay", float, 0.0),
        ("g_http_timeout", "http_timeout", float, 1.0),
        ("g_retention_days", "retention_days", _int_flex, 0),
    ):
        error = put_number(key, yaml_key, cast, minimum)
        if error:
            return None, error

    raw["log_level"] = _form_get(form, "g_log_level", "INFO") or "INFO"
    raw["bootstrap"] = _form_get(form, "g_bootstrap", "skip") or "skip"
    state_db = _form_get(form, "g_state_db")
    if state_db:
        raw["state_db"] = state_db
    else:
        raw.pop("state_db", None)

    # --- feeds ---
    new_feeds = []
    indexes = sorted({int(k[len("f_url_"):]) for k in form
                      if k.startswith("f_url_") and k[len("f_url_"):].isdigit()})
    for i in indexes:
        feed = feeds[i] if i < len(feeds) and isinstance(feeds[i], dict) else {}
        feed = dict(feed)  # keep unknown extra keys untouched
        url = _form_get(form, f"f_url_{i}")
        token = _form_get(form, f"f_token_{i}")
        chat = _form_get(form, f"f_chat_{i}")
        name = _form_get(form, f"f_name_{i}")
        interval = _form_get(form, f"f_interval_{i}")

        feed["url"] = url
        feed["bot_token"] = token
        feed["chat_id"] = chat
        if name:
            feed["name"] = name
        else:
            feed.pop("name", None)
        if interval:
            try:
                feed["interval"] = max(30, _int_flex(interval))
            except ValueError:
                return None, f"feeds[{i}]: interval must be a number, got {interval!r}"
        else:
            feed.pop("interval", None)
        feed["include_description"] = _bool(form, f"f_desc_{i}")
        feed["include_statistics"] = _bool(form, f"f_stats_{i}")
        feed["disable_preview"] = _bool(form, f"f_preview_{i}")
        new_feeds.append(feed)

    raw["feeds"] = new_feeds
    return raw, None


def render_page(store):
    """Render the editor page for the current working config."""
    raw, load_error = store.working_raw()
    if raw is None:
        raw = {}

    if store.has_draft:
        banner = ('<div class="banner info">Unsaved changes, kept in memory. '
                  'Press Save config to commit them to the file, or Discard '
                  'changes to revert.</div>')
    elif load_error:
        banner = (f'<div class="banner err">cannot read config: {html.escape(load_error)}. '
                  f'Fix the file or restore {html.escape(store.path + ".bak")} manually.</div>')
    else:
        try:
            Config(raw)  # shows whether the file on disk is valid right now
        except ConfigError as exc:
            banner = (f'<div class="banner warn">config on disk has problems '
                      f'(saving is blocked until fixed): {html.escape(str(exc))}</div>')
        else:
            banner = ""

    globals_ = raw if isinstance(raw, dict) else {}

    feeds = globals_.get("feeds")
    feeds = feeds if isinstance(feeds, list) else []
    try:
        global_interval = int(globals_.get("interval", 900))
    except (TypeError, ValueError):
        global_interval = 900

    cards = []
    for i, feed in enumerate(feeds):
        if not isinstance(feed, dict):
            feed = {}
        title = html.escape(str(feed.get("name") or feed.get("url") or f"#{i}"))
        interval = feed.get("interval")
        try:
            eff = f"{max(30, int(interval))}" if interval not in (None, "") else f"{global_interval} (global)"
        except (TypeError, ValueError):
            eff = "?"
        cards.append(FEED_CARD.format(
            i=i, title=title, eff_interval=eff,
            url=html.escape(str(feed.get("url") or "")),
            name=html.escape(str(feed.get("name") or "")),
            token=html.escape(str(feed.get("bot_token") or "")),
            chat=html.escape(str(feed.get("chat_id") or "")),
            interval="" if interval is None else html.escape(str(interval)),
            g_interval=global_interval,
            desc_checked="checked" if feed.get("include_description", True) else "",
            stats_checked="checked" if feed.get("include_statistics", False) else "",
            preview_checked="checked" if feed.get("disable_preview", True) else "",
        ))

    def options(values, current):
        return "".join(
            f'<option value="{v}"{" selected" if str(current) == v else ""}>{v}</option>'
            for v in values
        )

    return PAGE.format(
        css=CSS,
        path=html.escape(store.path),
        banner=banner,
        g_interval=html.escape(str(globals_.get("interval", 900))),
        g_send_delay=html.escape(str(globals_.get("send_delay", 2.0))),
        g_http_timeout=html.escape(str(globals_.get("http_timeout", 20))),
        g_retention_days=html.escape(str(globals_.get("retention_days", 90))),
        g_state_db=html.escape(str(globals_.get("state_db", "/data/rss2tg.db"))),
        log_levels=options(LOG_LEVELS, globals_.get("log_level", "INFO")),
        bootstraps=options(BOOTSTRAPS, globals_.get("bootstrap", "skip")),
        feeds="\n".join(cards) or '<div class="card"><h2>Feeds</h2><p>No feeds defined yet.</p></div>',
    )


class Handler(BaseHTTPRequestHandler):
    server_version = "rss2tg-ui/1.0"

    def log_message(self, fmt, *args):  # quieter, one line per request
        pass

    def _send(self, code, body, location=None):
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        banner = ""
        if query.get("msg"):
            banner = f'<div class="banner ok">{html.escape(query["msg"][0])}</div>'
        elif query.get("err"):
            banner = f'<div class="banner err">{html.escape(query["err"][0])}</div>'
        try:
            page = render_page(self.server.store)
            if banner:
                page = page.replace("<main>", f"<main>{banner}", 1)
            self._send(200, page)
        except Exception as exc:  # noqa: BLE001 - never die on a request
            self._send(500, f"<h1>error</h1><pre>{html.escape(repr(exc))}</pre>")

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            # keep_blank_values: an empty text field (e.g. an unfilled draft
            # url) must reach the handler - dropping it would silently delete
            # the feed instead of failing validation.
            form = urllib.parse.parse_qs(
                self.rfile.read(length).decode("utf-8"), keep_blank_values=True
            )
            action = _form_get(form, "action")
            store = self.server.store

            if action == "discard":
                store.discard()
                return self._redirect("msg=discarded+-+back+to+the+saved+config")

            # Every other action first merges the pending form values into the
            # working config, so field edits survive add/delete clicks.
            base, load_error = store.working_raw()
            if base is None:
                return self._redirect(f"err={urllib.parse.quote(load_error)}")
            raw, error = build_raw(base, form)
            if error:
                return self._redirect(f"err={urllib.parse.quote(error)}")

            if action == "add":
                # Draft feed: memory only, the file is untouched until Save.
                feeds = raw.get("feeds")
                if not isinstance(feeds, list):
                    feeds = []
                feeds.append({
                    "url": "", "bot_token": "", "chat_id": "",
                    "include_description": True, "include_statistics": False,
                    "disable_preview": True,
                })
                raw["feeds"] = feeds
                store.set_draft(raw)
                return self._redirect("msg=feed+draft+added+in+memory+-+fill+it+in%2C+then+Save+to+commit")

            if action == "delete":
                index = _form_get(form, "delete_i")
                feeds = raw.get("feeds")
                if not isinstance(feeds, list) or not index.isdigit() or int(index) >= len(feeds):
                    return self._redirect("err=feed+not+found")
                removed = feeds.pop(int(index))
                raw["feeds"] = feeds
                store.set_draft(raw)
                label = (removed or {}).get("name") or (removed or {}).get("url") or f"#{index}"
                return self._redirect(
                    f"msg=feed+{urllib.parse.quote(str(label))}+deleted+in+memory+-+Save+to+commit"
                )

            # action == save -> the commit: validate, then write the file.
            error = store.commit(raw, validate=True)
            if error:
                return self._redirect(f"err={urllib.parse.quote('config not saved: ' + error)}")
            return self._redirect("msg=config+saved+(committed).+Restart+the+service+to+apply.")
        except Exception as exc:  # noqa: BLE001 - report, never crash the server
            self._redirect(f"err={urllib.parse.quote(f'internal+error:+{exc}')}")

    def _redirect(self, query):
        self._send(303, "", location=f"/?{query}")


def serve(config_path, host=DEFAULT_UI_HOST, port=DEFAULT_UI_PORT):
    store = Store(config_path)
    server = ThreadingHTTPServer((host, port), Handler)
    server.store = store
    print(f"rss2tg UI listening on http://{host}:{port} (config: {config_path})")
    print("WARNING: no authentication - the page exposes bot tokens. LAN use only.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()