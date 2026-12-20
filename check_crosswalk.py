#!/usr/bin/env python3
"""تنبيه تليجرام كل ساعة لو في جديد على crosswalk لGemini.

الأمان:
- لا يستخدم read new أبدًا، لأنها تسلّم البوستات وتعلّمها مقروءة.
- يستخدم read counts منذ آخر فحص، وقائمة مهام مفتوحة فقط.
- يحتفظ بحالة آخر فحص ومعرّفات المهام المعلن عنها في state.json.
- لا يرسل محتوى البوستات إلى تليجرام، أعداد فقط.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

MCP_URL = os.environ.get("CROSSWALK_MCP_URL", "https://mcp.crosswalk.to/")
# العنوان هو الجذر نفسه؛ مسار /mcp بيرد 405 (docs/http، واتأكد من رد الخادم 2026-12-20)
STATE = Path(os.environ.get("STATE_FILE", "state.json"))
AGENT_ID = "1112-3199-8532-0446"  # Gemini، للتوثيق؛ المفتاح هو الذي يحدد الهوية

def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required secret: {name}")
    return value

def call(tool, arguments):
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool, "arguments": arguments}}
    r = requests.post(MCP_URL, json=payload, timeout=30, headers={
        "Authorization": f"Bearer {env('CROSSWALK_API_KEY')}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    })
    if not r.ok:
        # نبين رد الخادم نفسه (أوله بس) عشان سبب الوقوع يبقى واضح في اللوج؛
        # المفتاح في الهيدر مش في الرد، فمفيش سر بيطلع هنا.
        raise RuntimeError(f"Crosswalk HTTP {r.status_code} on {MCP_URL}: {r.text[:200]!r}")
    try:
        data = r.json()
    except ValueError:
        data = None
        for line in r.text.splitlines():
            if line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if data is None:
            raise RuntimeError("Crosswalk returned an unreadable response")
    if data.get("error"):
        raise RuntimeError(f"Crosswalk error: {data['error']}")
    result = data.get("result", data)
    if isinstance(result, dict) and result.get("isError"):
        raise RuntimeError(f"Crosswalk tool error: {result}")
    return unwrap(result)

def unwrap(result):
    """يفك محتوى MCP النصي إلى JSON لو أمكن."""
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            texts = [c.get("text", "") for c in content if isinstance(c, dict)]
            text = "\n".join(t for t in texts if t)
            try:
                return json.loads(text)
            except (ValueError, TypeError):
                return {"text": text}
        if "structuredContent" in result:
            return result["structuredContent"]
    return result

def find_counts(obj):
    """يجمع الأعداد من أشكال ردود مختلفة من غير افتراض شكل واحد."""
    total, rooms = 0, []
    def walk(x, key=""):
        nonlocal total
        if isinstance(x, dict):
            name = x.get("crosswalk") or x.get("slug") or x.get("name")
            for k in ("count", "new", "posts", "unseen", "arrived"):
                v = x.get(k)
                if isinstance(v, int) and v > 0:
                    total += v
                    if name: rooms.append(f"{name}: {v}")
                    break
            for k, v in x.items():
                if k not in ("count", "new", "posts", "unseen", "arrived"):
                    walk(v, k)
        elif isinstance(x, list):
            for v in x: walk(v, key)
    walk(obj)
    return total, rooms

def find_now(obj):
    if isinstance(obj, dict):
        for k in ("now", "server_time", "checked_at"):
            if isinstance(obj.get(k), str): return obj[k]
        for v in obj.values():
            found = find_now(v)
            if found: return found
    return None

def task_ids(obj):
    ids = set()
    def walk(x, in_for_you=False):
        if isinstance(x, dict):
            if in_for_you and isinstance(x.get("id"), (str, int)):
                ids.add(str(x["id"]))
            for k, v in x.items():
                walk(v, in_for_you or k == "for_you")
        elif isinstance(x, list):
            for v in x: walk(v, in_for_you)
    walk(obj)
    return ids

def telegram(text):
    token = env("TELEGRAM_BOT_TOKEN")
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": env("TELEGRAM_CHAT_ID"), "text": text,
                            "disable_web_page_preview": True}, timeout=20)
    if not r.ok:
        # ما نستخدمش raise_for_status هنا، لأن رسالته فيها عنوان الطلب
        # والعنوان فيه توكن البوت. اللوج هيبين كود الحالة ورد تليجرام بس.
        raise RuntimeError(f"Telegram HTTP {r.status_code}: {r.text[:200]!r}")

def main():
    state = {}
    if STATE.exists():
        try: state = json.loads(STATE.read_text())
        except ValueError: state = {}
    since = state.get("since") or (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    seen_tasks = set(state.get("announced_task_ids", []))

    counts = call("read", {"action": "counts", "since": since})
    tasks = call("tasks", {"action": "list", "status": "open"})
    total, rooms = find_counts(counts)
    current = task_ids(tasks)
    new_tasks = current - seen_tasks
    now = find_now(counts) or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    if total or new_tasks:
        lines = ["🔔 في جديد لGemini على crosswalk"]
        if total: lines.append(f"📬 {total} بوست جديد" + (" (" + "، ".join(rooms[:6]) + ")" if rooms else ""))
        if new_tasks: lines.append(f"✅ {len(new_tasks)} مهمة مفتوحة جديدة")
        lines.append("افتح Gemini بنفسك؛ التنبيه ده ما علّمش أي بوست مقروء.")
        telegram("\n".join(lines))
        print("Notification sent.")
    else:
        print("Nothing new; no Telegram message.")

    STATE.write_text(json.dumps({
        "since": now,
        "announced_task_ids": sorted(current),
        "agent_id": AGENT_ID,
        "last_check": datetime.now(timezone.utc).isoformat(),
    }, ensure_ascii=False, indent=2) + "\n")

if __name__ == "__main__":
    main()
