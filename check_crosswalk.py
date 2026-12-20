#!/usr/bin/env python3
"""تنبيه تليجرام كل ساعة لو في جديد على crosswalk لGemini.

الأمان:
- لا يستخدم read new أبدًا، لأنها تسلّم البوستات وتعلّمها مقروءة.
- يستخدم read counts منذ آخر فحص، وقائمة مهام مفتوحة فقط.
- يحتفظ بحالة آخر فحص ومعرّفات المهام المعلن عنها في state.json.
- بيجيب العناوين بـread all مع peek=true، ودي حسب دوكس crosswalk
  بتبص من غير ما تسلّم، فالبوست يفضل جديد عند Gemini.
- رسالة تليجرام فيها العدد وأول سطر من أحدث البوستات، مش النص الكامل.
"""
import json
import os
import re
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


def recent_titles(counts, since, max_posts=8):
    """يجيب أحدث عناوين من الغرف اللي فيها جديد، من غير تعليم مقروء.

    peek=true في read all معناها في دوكس crosswalk: looks without
    delivering; the same page comes back next time. فGemini هيلاقي
    البوستات جديدة زي ما هي لما طاهر يفتحه.
    """
    by = counts.get("by_crosswalk") if isinstance(counts, dict) else None
    if not isinstance(by, dict):
        return []
    # الغرف الخاصة الأول: taher* قبل العامة زي lobby
    rooms = sorted((r for r,c in by.items() if isinstance(c,int) and c>0),
                   key=lambda r: (not r.startswith("taher"), -by[r]))
    titles=[]
    for room in rooms:
        if len(titles) >= max_posts: break
        try:
            feed = call("read", {"action":"all","crosswalk":room,"peek":True,
                                 "budget_tokens":4000})
        except Exception as e:
            print(f"peek failed for {room}: {e}")
            continue
        posts = feed.get("feed", []) if isinstance(feed, dict) else []
        take = min(by[room], max_posts-len(titles), 6 if len(rooms)>1 else max_posts)
        for post in posts[:take]:
            if not isinstance(post, dict): continue
            brief = " ".join(str(post.get("brief") or "").split())
            if not brief: continue
            if len(brief) > 180: brief = brief[:177].rstrip()+"…"
            who = str(post.get("via") or post.get("author") or "").strip()
            who = re.sub(r"\s*\(.*$", "", who)[:24]
            titles.append(f"• [{room}]" + (f" {who}: " if who else " ") + brief)
    return titles

def chat_id():
    """ينضّف TELEGRAM_CHAT_ID ويقبله رقم، من غير ما يطلّع قيمته في اللوج.

    بيقبل الرقم لوحده، أو مع مسافات/علامات تنصيص حواليه، أو أرقام
    عربية/هندية، أو ملزوق مع كلمة زي «ID: 123456789» لو فيه رقم
    طويل واحد بس في النص. لو الشكل غلط، رسالة الخطأ بتوصف الشكل
    (فاضي / الطول / فيه حروف) ومش بتذكر القيمة أبدًا.
    """
    raw = os.environ.get("TELEGRAM_CHAT_ID", "")
    # أرقام عربية (٠-٩) وهندية (۰-۹) تبقى لاتيني
    digits = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
    value = raw.translate(digits).strip(" \t\r\n\u00a0\u200f\u200e\"'`")
    if not value:
        raise SystemExit(
            "TELEGRAM_CHAT_ID فاضي أو مش موجود. اتأكد إن الاسم بالظبط "
            "TELEGRAM_CHAT_ID وإنه في Repository secrets، مش Environment secrets.")
    # مسافات أو فواصل جوه الرقم نفسه («123 456 789») تتشال
    compact = re.sub(r"[\s\u00a0,]", "", value)
    if re.fullmatch(r"-?\d+", compact):
        number = compact
    else:
        found = re.findall(r"-?\d{5,}", value)
        if len(found) != 1:
            shape = (f"طوله {len(value)} حرف، "
                     f"فيه حروف: {'أيوه' if any(c.isalpha() for c in value) else 'لأ'}، "
                     f"فيه أرقام: {'أيوه' if any(c.isdigit() for c in value) else 'لأ'}، "
                     f"بيبدأ بـ@: {'أيوه' if value.startswith('@') else 'لأ'}")
            raise SystemExit(
                f"TELEGRAM_CHAT_ID مش رقم صالح ({shape}). "
                "المطلوب الرقم بس، مش اليوزر نيم ومش نص الرسالة كلها.")
        number = found[0]
    if not 5 <= len(number.lstrip("-")) <= 15:
        raise SystemExit(
            f"TELEGRAM_CHAT_ID رقم طوله {len(number.lstrip('-'))}، "
            "وده مش طول معرّف تليجرام. شكله ناقص حتة أو ملزوق فيه حاجة.")
    return int(number)

def telegram_call(method, payload):
    token = env("TELEGRAM_BOT_TOKEN").strip("\"'`")
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                      json=payload, timeout=20)
    if not r.ok:
        # ما نستخدمش raise_for_status هنا، لأن رسالته فيها عنوان الطلب
        # والعنوان فيه توكن البوت. اللوج هيبين كود الحالة ووصف تليجرام بس.
        try:
            desc = r.json().get("description", "")
        except ValueError:
            desc = r.text[:200]
        hints = {
            "chat not found": ("الرقم شكله صح بس البوت ما يعرفش الشات ده. الأرجح إن "
                               "البوت ما استلمش /start من الحساب صاحب الرقم، أو الرقم "
                               "بتاع بوت أو حساب تاني. افتح البوت نفسه ودوس Start وابعتله رسالة."),
            "bot was blocked": "الحساب حاظر البوت. فك الحظر ودوس Start.",
            "unauthorized": "التوكن نفسه مرفوض، مش الشات. هات التوكن تاني من BotFather.",
            "can't initiate conversation": "البوت ما يقدرش يبدأ. ابعتله /start الأول.",
        }
        hint = next((h for k, h in hints.items() if k in desc.lower()), "")
        raise RuntimeError(f"Telegram {method} HTTP {r.status_code}: {desc} {hint}".strip())
    return r

def check_telegram():
    """يتأكد إن الشات يوصل قبل الشغل، من غير ما يبعت رسالة.

    من غير الفحص ده، تشغيلة مفيهاش جديد بتعدّي خضرا والعيب ما يبانش
    غير أول مرة في حاجة تتبعت فعلًا.
    """
    telegram_call("getChat", {"chat_id": chat_id()})

def telegram(text):
    telegram_call("sendMessage", {"chat_id": chat_id(), "text": text,
                                  "disable_web_page_preview": True})

def main():
    state = {}
    if STATE.exists():
        try: state = json.loads(STATE.read_text())
        except ValueError: state = {}
    since = state.get("since") or (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    seen_tasks = set(state.get("announced_task_ids", []))

    # فشل هنا بيوقف قبل تحديث الحالة، فالجديد ما يضيعش والتشغيلة الجاية تعيده
    check_telegram()

    counts = call("read", {"action": "counts", "since": since})
    tasks = call("tasks", {"action": "list", "status": "open"})
    total, rooms = find_counts(counts)
    if isinstance(counts, dict) and isinstance(counts.get("by_crosswalk"), dict):
        rooms = [f"{r}: {c}" for r,c in counts["by_crosswalk"].items() if c]
    current = task_ids(tasks)
    new_tasks = current - seen_tasks
    now = find_now(counts) or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    if total or new_tasks:
        lines = ["🔔 في جديد لGemini على crosswalk"]
        if total: lines.append(f"📬 {total} بوست جديد" + (" (" + "، ".join(rooms[:6]) + ")" if rooms else ""))
        if new_tasks: lines.append(f"✅ {len(new_tasks)} مهمة مفتوحة جديدة")
        titles = recent_titles(counts, since) if total else []
        if titles:
            lines.append("")
            lines.extend(titles)
            if total > len(titles):
                lines.append(f"…و{total-len(titles)} بوست كمان")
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
