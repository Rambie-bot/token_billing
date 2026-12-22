#!/usr/bin/env python3
"""
Суточный контроль расходов OpenAI по одному проекту + алерт в Slack.

Каждый день в 18:00 МСК считает, сколько $ потрачено с прошлой проверки (18:00 → 18:00).
Если больше порога (threshold_usd), шлёт сообщение в Slack. Если нет, молчит.

OpenAI отдаёт расходы только целыми днями по UTC (03:00 → 03:00 МСК), поэтому скрипт
запоминает в daily_state.json, сколько было за текущий день на момент проверки:
  сутки = всё с начала того дня по сейчас − то, что уже было учтено в прошлую проверку
Если прошлой проверки нет (первый запуск) или она была давно, проверяются
дни по UTC: берётся самый дорогой.

Переменные окружения:
  OPENAI_ADMIN_KEY   — Admin-ключ (sk-admin-...) организации, где лежит проект
  OPENAI_PROJECT_ID  — номер проекта (proj_...)
  SLACK_WEBHOOK_URL  — Incoming Webhook нужного канала
  MODE               — normal (по умолчанию) | status (прислать цифры сейчас) | dry (только в лог)
"""

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

COSTS_URL = "https://api.openai.com/v1/organization/costs"
CONFIG_FILE = Path(os.getenv("CONFIG_FILE", "daily_config.json"))
STATE_FILE = Path(os.getenv("STATE_FILE", "daily_state.json"))
MSK = timezone(timedelta(hours=3))
CHECK_HOUR_MSK = 18
MAX_WAIT = timedelta(minutes=30)    # запуск стартует чуть раньше и ждёт ровно 18:00
MAX_WINDOW = timedelta(hours=30)    # прошлая проверка старше — считаем по дням UTC


# ---------- HTTP ----------

def http_json(url, headers=None, payload=None, retries=3):
    data = json.dumps(payload).encode() if payload is not None else None
    headers = dict(headers or {})
    if data:
        headers["Content-Type"] = "application/json"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8")
                return json.loads(body) if payload is None else body
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < retries - 1:
                time.sleep(2 ** attempt * 5)
                continue
            # адрес не печатаем: вебхук Slack секретный
            text = e.read().decode("utf-8", "ignore")[:500]
            who = "OpenAI" if payload is None else "Slack"
            raise RuntimeError(f"{who}: HTTP {e.code}: {text}") from None
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(5)
                continue
            raise


def fetch_days(admin_key, project_id, start_day):
    """{дата UTC: расход в $} с start_day по сейчас."""
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc)
    days, page = {}, None
    while True:
        params = [("start_time", int(start.timestamp())), ("bucket_width", "1d"),
                  ("group_by", "project_id"), ("project_ids", project_id), ("limit", 180)]
        if page:
            params.append(("page", page))
        resp = http_json(COSTS_URL + "?" + urllib.parse.urlencode(params),
                         {"Authorization": f"Bearer {admin_key}"})
        for bucket in resp.get("data", []):
            day = datetime.fromtimestamp(bucket["start_time"], timezone.utc).date()
            for res in bucket.get("results", []):
                if res.get("project_id") == project_id:
                    days[day] = days.get(day, 0.0) + float((res.get("amount") or {}).get("value") or 0)
        page = resp.get("next_page") if resp.get("has_more") else None
        if not page:
            return days


# ---------- Расчёт ----------

def last_slot(now):
    """Последние наступившие 18:00 МСК."""
    slot = now.astimezone(MSK).replace(hour=CHECK_HOUR_MSK, minute=0, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def msk(dt):
    return dt.astimezone(MSK).strftime("%d.%m %H:%M")


def spend_for_window(state, now, fetch):
    """(расход $, описание периода, расход за текущий день UTC)."""
    today = now.date()
    last = datetime.fromisoformat(state["checked_at"]) if state else None

    if last and now - last <= MAX_WINDOW:
        days = fetch(last.date())
        usd = sum(days.values()) - float(state["day_usd"])
        return max(usd, 0.0), f"{msk(last)} – {msk(now)} МСК", days.get(today, 0.0)

    first = min(last.date(), today - timedelta(days=1)) if last else today - timedelta(days=1)
    days = fetch(first)
    n = (today - first).days + 1
    all_days = [first + timedelta(days=i) for i in range(n)]
    top = max(all_days, key=lambda d: days.get(d, 0.0))
    start = datetime(top.year, top.month, top.day, tzinfo=timezone.utc)
    end = min(start + timedelta(days=1), now)
    return days.get(top, 0.0), f"{msk(start)} – {msk(end)} МСК", days.get(today, 0.0)


def build_message(cfg, usd, period, alert):
    ids = cfg.get("slack_mention") or []
    ids = [ids] if isinstance(ids, str) else ids
    limit = float(cfg["threshold_usd"])
    if alert:
        tags = " ".join(f"<@{u}>" for u in ids)
        return (f"{tags} :rotating_light: *{cfg['name']}*: расход OpenAI за сутки *${usd:.2f}*, "
                f"порог ${limit:g}\nПериод: {period}").strip()
    return (f":information_source: *{cfg['name']}*: расход OpenAI ${usd:.2f}, порог ${limit:g}\n"
            f"Период: {period}")


# ---------- Main ----------

def load_config():
    cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
    pid = (os.getenv("OPENAI_PROJECT_ID") or cfg.get("project_id") or "").strip()
    if not pid.startswith("proj_"):
        sys.exit("OPENAI_PROJECT_ID должен быть номером проекта вида proj_..., а не ключом sk-...")
    cfg["project_id"] = pid
    return cfg


def project_tag(pid):
    """Метка проекта для daily_state.json: сам ID в репозиторий не пишем."""
    return hashlib.sha256(pid.encode()).hexdigest()[:12]


def main():
    mode = os.getenv("MODE") or "normal"
    if mode not in ("normal", "status", "dry"):
        sys.exit(f"Неизвестный MODE: {mode}")
    cfg = load_config()
    admin_key = os.getenv("OPENAI_ADMIN_KEY")
    webhook = os.getenv("SLACK_WEBHOOK_URL")
    if not admin_key:
        sys.exit("Не задан OPENAI_ADMIN_KEY")
    if mode != "dry" and not webhook:
        sys.exit("Не задан SLACK_WEBHOOK_URL")

    now = datetime.now(timezone.utc)
    if mode == "normal":
        wait = last_slot(now) + timedelta(days=1) - now
        if wait <= MAX_WAIT:
            print(f"Жду 18:00 МСК: {int(wait.total_seconds())} с", flush=True)
            time.sleep(wait.total_seconds() + 1)
            now = datetime.now(timezone.utc)

    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    if state and state.get("project") != project_tag(cfg["project_id"]):
        state = {}  # проект сменили — начинаем заново
    if mode == "normal" and state and datetime.fromisoformat(state["checked_at"]) >= last_slot(now):
        print("Сегодняшняя проверка уже была, пропускаю")
        return

    usd, period, day_usd = spend_for_window(
        state, now, lambda start: fetch_days(admin_key, cfg["project_id"], start))
    alert = usd > float(cfg["threshold_usd"])
    text = build_message(cfg, usd, period, alert)
    print(text)

    if mode == "status" or (mode == "normal" and alert):
        http_json(webhook, payload={"text": text})
        print("Отправлено в Slack")
    if mode == "normal":
        STATE_FILE.write_text(json.dumps({
            "project": project_tag(cfg["project_id"]),
            "checked_at": now.isoformat(timespec="seconds"),
            "day_usd": round(day_usd, 6),
        }, indent=2) + "\n", "utf-8")


if __name__ == "__main__":
    main()
