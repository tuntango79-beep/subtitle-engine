#!/usr/bin/env python3
"""Telegram watcher — single pass, self-chaining (like the video pipes).

One run: (first time only) set the bot's Mini App menu button +
commands; poll getUpdates once using the cached offset; for every
message containing an http link, reply "လက်ခံပြီး ✓" and dispatch
process.yml for it; save the offset; sleep 50s; dispatch watch.yml
again so the chain never dies. Offset + setup flag live in ./state,
carried between runs by actions/cache.

Env: BOT_TOKEN, GH_TOKEN, GH_REPO. Optional: GH_REF (default main).
"""
import json, os, pathlib, re, time, uuid

import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
GH_TOKEN = os.environ["GH_TOKEN"]
GH_REPO = os.environ["GH_REPO"]
REF = os.environ.get("GH_REF", "main")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
APP_URL = "https://tuntango79.neocities.org/subtitle/"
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


def main():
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
        r = requests.get(f"{API}/getUpdates",
                         params={"offset": offset, "timeout": 5,
                                 "allowed_updates": '["message"]'},
                         timeout=30)
        data = r.json()
        if not data.get("ok"):
            print("getUpdates not ok:", data, flush=True)
        for upd in data.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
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
                         "message_id": str(mid), "job_id": job_id})
            processed += 1
        OFF_FILE.write_text(str(offset))
    finally:
        print(f"processed {processed} job(s); self-chaining…",
              flush=True)
        time.sleep(50)
        gh_dispatch("watch.yml")


if __name__ == "__main__":
    main()
