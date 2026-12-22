#!/usr/bin/env python3
"""
Дневной контроль расходов OpenAI по одному проекту + алерт в Slack.

Каждый день в 15:17, 15:47 и 21:07 МСК смотрит, сколько $ проект потратил за сегодня.
Если уже больше порога (threshold_usd), шлёт сообщение в Slack. Если нет, молчит.

«Сегодня» считается с 03:00 МСК: OpenAI отдаёт расходы целыми днями по UTC.
За день уходит не больше одного алерта (дата последнего — в daily_state.json).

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


def fetch_today(admin_key, project_id, now):
    """Расход проекта в $ с начала текущего дня UTC (03:00 МСК) по сейчас."""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total, page = 0.0, None
    while True:
        params = [("start_time", int(start.timestamp())), ("bucket_width", "1d"),
                  ("group_by", "project_id"), ("project_ids", project_id), ("limit", 7)]
        if page:
            params.append(("page", page))
        resp = http_json(COSTS_URL + "?" + urllib.parse.urlencode(params),
                         {"Authorization": f"Bearer {admin_key}"})
        for bucket in resp.get("data", []):
            for res in bucket.get("results", []):
                if res.get("project_id") == project_id:
                    total += float((res.get("amount") or {}).get("value") or 0)
        page = resp.get("next_page") if resp.get("has_more") else None
        if not page:
            return total


# ---------- Сообщение ----------

def build_message(cfg, usd, period, alert):
    ids = cfg.get("slack_mention") or []
    ids = [ids] if isinstance(ids, str) else ids
    limit = float(cfg["threshold_usd"])
    if alert:
        tags = " ".join(f"<@{u}>" for u in ids)
        return (f"{tags} :rotating_light: *{cfg['name']}*: расход OpenAI за сегодня уже *${usd:.2f}*, "
                f"порог ${limit:g}\nПериод: {period}").strip()
    return (f":information_source: *{cfg['name']}*: расход OpenAI за сегодня ${usd:.2f}, порог ${limit:g}\n"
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
    today = now.date().isoformat()
    tag = project_tag(cfg["project_id"])
    state = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    if state.get("project") != tag:
        state = {"project": tag}
    if mode == "normal" and state.get("alerted_on") == today:
        print("Сегодня алерт уже отправлен, пропускаю")
        return

    usd = fetch_today(admin_key, cfg["project_id"], now)
    alert = usd > float(cfg["threshold_usd"])
    period = f"{now:%d.%m}, 03:00 – {now.astimezone(MSK):%H:%M} МСК"
    text = build_message(cfg, usd, period, alert)
    print(text)

    if mode == "status" or (mode == "normal" and alert):
        http_json(webhook, payload={"text": text})
        print("Отправлено в Slack")
    if mode == "normal":
        state["checked_on"] = today
        if alert:
            state["alerted_on"] = today
        STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", "utf-8")


if __name__ == "__main__":
    main()
