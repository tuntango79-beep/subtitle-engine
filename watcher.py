#!/usr/bin/env python3
"""Telegram watcher — single pass, self-chaining (like the video pipes).

One run: (first time only) set the bot's Mini App menu button +
commands; poll getUpdates once using the cached offset; for every
message containing an http link, reply "လက်ခံပြီး ✓" and dispatch
process.yml for it; save the offset; sleep 50s; dispatch watch.yml
again so the chain never dies. Offset + setup flag live in ./state,
carried between runs by actions/cache.

Env: BOT_TOKEN, GH_TOKEN, GH_REPO. Optional: GH_REF (default main),
TELEGRAPH_TOKEN + EXPORTS_PATH (the editor's export-ticket page; when
set, each pass also dispatches render jobs for unsent tickets).
"""
import html, json, os, pathlib, re, time, uuid

import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
GH_TOKEN = os.environ["GH_TOKEN"]
GH_REPO = os.environ["GH_REPO"]
REF = os.environ.get("GH_REF", "main")
TELEGRAPH_TOKEN = os.environ.get("TELEGRAPH_TOKEN", "")
EXPORTS_PATH = os.environ.get("EXPORTS_PATH", "")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
APP_URL = "https://tuntango79.neocities.org/subtitle/"
# Owner lock (his decision 2026-12-02): the bot serves ONLY his own
# Telegram account. Messages from anyone else are silently ignored —
# no reply, no job, no quota spent.
OWNER_ID = 8067263811
STATE = pathlib.Path("state")
STATE.mkdir(exist_ok=True)
OFF_FILE = STATE / "offset.txt"
SETUP_FILE = STATE / "setup_done"


def tg(method, **kw):
    r = requests.post(f"{API}/{method}", json=kw, timeout=30)
    try:
        return r.json()
    except Exception:
        return {"ok": False, "status": r.status_code}


def gh_dispatch(workflow, inputs=None):
    body = {"ref": REF}
    if inputs:
        body["inputs"] = inputs
    r = requests.post(
        f"https://api.github.com/repos/{GH_REPO}/actions/workflows/"
        f"{workflow}/dispatches",
        headers={"Authorization": f"Bearer {GH_TOKEN}",
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "subtitle-watcher"},
        json=body, timeout=60)
    print(f"dispatch {workflow}: HTTP {r.status_code}", flush=True)
    return r.status_code


def setup_once():
    d = tg("setChatMenuButton",
           menu_button={"type": "web_app", "text": "🎬 Subtitle App",
                        "web_app": {"url": APP_URL}})
    print("setChatMenuButton:", d.get("ok"), flush=True)
    d = tg("setMyCommands",
           commands=[{"command": "start",
                      "description": "Video link ပို့ပြီး စတင်ရန်"},
                     {"command": "help",
                      "description": "အကူအညီ"}])
    print("setMyCommands:", d.get("ok"), flush=True)
    SETUP_FILE.write_text("1")


def poll_exports():
    """Dispatch a render job for every unsent export ticket on the
    EXPORTS_PATH Telegraph page, then mark them sent and write the
    page back. Any failure is swallowed — polling must never kill
    the watch loop."""
    if not (TELEGRAPH_TOKEN and EXPORTS_PATH):
        return
    try:
        r = requests.get(
            f"https://api.telegra.ph/getPage/{EXPORTS_PATH}",
            params={"return_content": "true"}, timeout=30)
        d = r.json()
        if not d.get("ok"):
            print("exports getPage not ok", flush=True)
            return
        text = ""

        def walk(nodes):
            nonlocal text
            for n in nodes or []:
                if isinstance(n, str):
                    text += n
                elif isinstance(n, dict):
                    walk(n.get("children"))

        walk(d["result"].get("content"))
        entries = json.loads(html.unescape(text).strip())
        if not isinstance(entries, list):
            return
        changed = False
        for e in entries:
            if isinstance(e, dict) and not e.get("sent"):
                # Owner lock: render only the owner's own tickets
                # (an empty chat_id is the owner's browser fallback).
                if str(e.get("chat_id") or "") not in ("",
                                                       str(OWNER_ID)):
                    e["sent"] = True
                    changed = True
                    continue
                gh_dispatch("process.yml",
                            {"job_id": str(e.get("job_id", "")),
                             "chat_id": str(e.get("chat_id") or ""),
                             "message_id": "", "src_url": "",
                             "mode": "render"})
                e["sent"] = True
                changed = True
        if changed:
            content = json.dumps(
                [{"tag": "pre",
                  "children": [json.dumps(entries,
                                          ensure_ascii=False)]}],
                ensure_ascii=False)
            r = requests.post(
                "https://api.telegra.ph/editPage",
                data={"access_token": TELEGRAPH_TOKEN,
                      "path": EXPORTS_PATH,
                      "title": "Subtitle-Exports-12-01",
                      "content": content}, timeout=30)
            print("exports page write-back:", r.json().get("ok"),
                  flush=True)
    except Exception as e:
        print("exports poll skipped:", e, flush=True)


def main():
    # DEBUG (2026-12-02): print which bot this token actually is —
    # if the token belongs to a different bot than the one the owner
    # messages, getUpdates stays empty forever.
    me = tg("getMe")
    print("getMe:", (me.get("result") or {}).get("username"),
          (me.get("result") or {}).get("id"), flush=True)
    if not SETUP_FILE.exists():
        setup_once()
    offset = 0
    if OFF_FILE.exists():
        try:
            offset = int(OFF_FILE.read_text().strip() or 0)
        except ValueError:
            offset = 0
    processed = 0
    try:
        wh = tg("getWebhookInfo")
        pending = (wh.get("result") or {}).get("pending_update_count")
        print("offset=", offset, "pending=", pending, flush=True)
        r = requests.get(f"{API}/getUpdates",
                         params={"offset": offset, "timeout": 5,
                                 "allowed_updates": '["message"]'},
                         timeout=30)
        data = r.json()
        if not data.get("ok"):
            print("getUpdates not ok:", data, flush=True)
        if not data.get("result") and pending:
            # Self-heal: updates are waiting but the stored offset
            # skips past them (poisoned bookmark) — refetch from 0.
            print("offset skips pending updates; refetching from 0",
                  flush=True)
            r = requests.get(f"{API}/getUpdates",
                             params={"offset": 0, "timeout": 5,
                                     "allowed_updates": '["message"]'},
                             timeout=30)
            data = r.json()
        for upd in data.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            # DEBUG (2026-12-02): log every sender so a wrong OWNER_ID
            # can be diagnosed from the run log.
            print("update: from_id=", (msg.get("from") or {}).get("id"),
                  "chat_id=", (msg.get("chat") or {}).get("id"),
                  "text=", (msg.get("text") or "")[:60], flush=True)
            # Owner lock: silently ignore everyone but the owner.
            if (msg.get("from") or {}).get("id") != OWNER_ID:
                continue
            text = msg.get("text") or msg.get("caption") or ""
            m = re.search(r"https?://\S+", text)
            chat = (msg.get("chat") or {}).get("id")
            if not m or chat is None:
                continue
            url = m.group(0).rstrip(").,]>\"'")
            rep = tg("sendMessage", chat_id=chat,
                     text="လက်ခံပြီး ✓ လုပ်နေပါတယ်…",
                     reply_to_message_id=msg.get("message_id"))
            mid = (rep.get("result") or {}).get("message_id", "")
            job_id = uuid.uuid4().hex[:10]
            gh_dispatch("process.yml",
                        {"src_url": url, "chat_id": str(chat),
                         "message_id": str(mid), "job_id": job_id,
                         "mode": "draft"})
            processed += 1
        OFF_FILE.write_text(str(offset))
        poll_exports()
    finally:
        print(f"processed {processed} job(s); self-chaining…",
              flush=True)
        time.sleep(50)
        gh_dispatch("watch.yml")


if __name__ == "__main__":
    main()
