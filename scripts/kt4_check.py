"""Проверка учебного стенда КТ 4 в изолированном CI."""
import json
import os
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

OUT = Path("kt4-run")
OUT.mkdir(exist_ok=True)
WEB = "http://127.0.0.1:8080"
PROM = "http://127.0.0.1:9090"
GRAF = "http://127.0.0.1:3000"
COUNT = 'devops_http_requests_total{role="web",status="200"}'
RATE = 'rate(devops_http_requests_total{role="web",status="200"}[1m])'
UP = 'up{job="workshop"}'
failures = []

def now():
    return datetime.now(timezone.utc).isoformat()

def dc(*args, base=False):
    cmd = ["docker", "compose"] + ([] if base else ["-f", "compose.student.yaml"]) + list(args)
    print("$", " ".join(cmd))
    result = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(result.stdout)
    result.check_returncode()
    return result.stdout

def http(url, data=None):
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)

def get(url):
    status, data = http(url)
    assert status == 200, (url, status, data)
    return data

def wait(check, timeout=90):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError("Ожидание превышено")

def query(expr):
    return get(PROM + "/api/v1/query?" + urlencode({"query": expr}))["data"]["result"]

def both_up():
    rows = query(UP)
    return rows if len(rows) == 2 and all(float(r["value"][1]) == 1 for r in rows) else None

def post(kind):
    status, data = http(WEB + "/api/requests", {"kind": kind, "key": str(uuid.uuid4())})
    assert status == 201, (status, data)
    return data["request"]

def emit(task, value):
    print("RESULT " + task + " " + json.dumps(value, ensure_ascii=False))
    (OUT / (task + ".json")).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

def k401():
    before = get(WEB + "/api/requests")["total"]
    ts = now()
    method = "HTTP POST"
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                raise RuntimeError("Chrome unavailable")
            browser = p.chromium.launch(executable_path=chrome, headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            page.goto(WEB)
            page.locator("#kind").select_option("screen")
            page.locator("#submit").click()
            page.locator("#status.ok").wait_for()
            status = page.locator("#status").inner_text()
            assert "принята" in status, status
            page.screenshot(path=str(OUT / "K4-01-browser.png"))
            browser.close()
            method = "browser"
    except Exception as exc:
        print("Browser unavailable:", str(exc))
        if get(WEB + "/api/requests")["total"] == before:
            post("screen")
    rows = get(WEB + "/api/requests")
    assert rows["total"] > before
    logs = dc("logs", "--tail=30", "api", "web")
    health = get(WEB + "/health")
    emit("K4-01", {"time": ts, "method": method, "old": rows["requests"][0],
                    "health": health, "list_total": rows["total"], "logs": logs})

def k402():
    dc("--profile", "monitoring", "up", "-d")
    targets = wait(both_up)
    wait(lambda: get(GRAF + "/api/health"))
    start = query(COUNT)
    for _ in range(12):
        get(WEB + "/api/requests")
        time.sleep(3)
    end = query(COUNT)
    rate = query(RATE)
    assert start and end and rate
    assert float(end[0]["value"][1]) > float(start[0]["value"][1])
    assert float(rate[0]["value"][1]) > 0
    dashboard = json.loads(Path("evidence/K4-02-dashboard.json").read_text())
    dashboard.pop("id", None)
    dashboard["version"] = 0
    status, saved = http(GRAF + "/api/dashboards/db", {"dashboard": dashboard, "overwrite": True})
    assert status == 200, (status, saved)
    exported = get(GRAF + "/api/dashboards/uid/kt4-workshop")["dashboard"]
    (OUT / "K4-02-dashboard.json").write_text(json.dumps(exported, ensure_ascii=False, indent=2))
    emit("K4-02", {"up": targets, "before": start, "after": end, "rate": rate,
                   "dashboard": saved, "exported": exported})

def k403():
    demo1 = dc("run", "--rm", "ansible", "demo.yml", base=True)
    demo2 = dc("run", "--rm", "ansible", "demo.yml", base=True)
    assert "changed=0" in demo2 and "failed=0" in demo2
    first = dc("run", "--rm", "ansible", "banner.yml", base=True)
    second = dc("run", "--rm", "ansible", "banner.yml", base=True)
    assert "changed=0" in second and "failed=0" in second
    before = get(WEB + "/api/banner")
    assert "250101" in before["message"]
    revised = "ФЭ-9.24.1, 250101: проверка обновления"
    change = dc("run", "--rm", "ansible", "banner.yml", "-e", json.dumps({"workshop_message": revised}, ensure_ascii=False), base=True)
    after = get(WEB + "/api/banner")
    assert after["message"] == revised
    restore = dc("run", "--rm", "ansible", "banner.yml", base=True)
    emit("K4-03", {"demo_first": demo1, "demo_second": demo2, "banner_first": first,
                    "banner_second": second, "before": before, "change": change,
                    "after": after, "restore": restore})

def k404():
    wait(both_up)
    old = get(WEB + "/api/requests")["requests"][0]
    onset = now()
    dc("stop", "api")
    try:
        status, body = http(WEB + "/api/requests")
        assert status == 503, (status, body)
        assert get(WEB + "/health")["process"] == "running"
        time.sleep(15)
        up_down = wait(lambda: [r for r in query(UP) if r["metric"].get("instance") == "api:8000" and r["value"][1] == "0"])
        count = query('devops_http_requests_total{role="web",status="503"}')
        assert count and float(count[0]["value"][1]) >= 1
        logs = dc("logs", "--tail=30", "web")
        assert "upstream_unavailable" in logs
        recovery = now()
    finally:
        dc("start", "api")
    up = wait(both_up)
    rows = wait(lambda: get(WEB + "/api/requests"))
    assert old in rows["requests"], (old, rows)
    new = post("battery")
    assert new["id"] != old["id"]
    emit("K4-04", {"old": old, "stop": onset, "http": status, "body": body,
                    "up_down": up_down, "count_503": count, "web_logs": logs,
                    "start": recovery, "recovered": now(), "up": up, "new": new})

dc("up", "-d")
wait(lambda: get(WEB + "/health"))
wait(lambda: get(WEB + "/api/requests"))
for name, fn in [("K4-01", k401), ("K4-02", k402), ("K4-03", k403), ("K4-04", k404)]:
    try:
        fn()
        print("PASS", name)
    except Exception as exc:
        failures.append(name)
        print("FAIL", name, repr(exc))
        emit(name + "-error", {"error": repr(exc)})
if failures:
    raise SystemExit("Не прошли: " + ", ".join(failures))
print("Все автоматические проверки K4-01—K4-04 прошли")
