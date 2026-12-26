from __future__ import annotations
import asyncio, hashlib, hmac, json, os, secrets, sqlite3, time, re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse
import httpx, keyring
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

NAME = "local-api-router"  # Keep the existing credential-store namespace for upgrades.
DATA = Path.home() / ".local-api-router"
DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
DB = DATA / "router.sqlite3"
COOKIE = "drout_session"
SESSIONS: dict[str, float] = {}
app = FastAPI(title="DrouT Local Router", docs_url=None, redoc_url=None, openapi_url=None)
REQUEST_QUEUE = []
ACTIVE_REQUESTS = {}
QUEUE_CONDITION = asyncio.Condition()
QUEUE_WORKERS = []
QUEUE_STOP = False
QUEUE_LIMIT = 60
DEFAULT_CATEGORIES = ["General", "Chat", "Coding", "Research", "Vision"]


def conn():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init():
    with conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS routes(id TEXT PRIMARY KEY,name TEXT NOT NULL,base TEXT NOT NULL,model TEXT NOT NULL,protocol TEXT NOT NULL DEFAULT 'openai',alias TEXT NOT NULL,cap INTEGER NOT NULL DEFAULT 0,priority INTEGER NOT NULL DEFAULT 100,enabled INTEGER NOT NULL DEFAULT 1,created TEXT NOT NULL,category TEXT NOT NULL DEFAULT 'General',cooldown_until TEXT NOT NULL DEFAULT '',cooldown_reason TEXT NOT NULL DEFAULT '',test_status TEXT NOT NULL DEFAULT '',test_message TEXT NOT NULL DEFAULT '',tested_at TEXT NOT NULL DEFAULT '',test_latency INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY,label TEXT NOT NULL,digest TEXT UNIQUE NOT NULL,created TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,category TEXT NOT NULL DEFAULT 'General',priority INTEGER NOT NULL DEFAULT 100,connected_at TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,at TEXT NOT NULL,route_id TEXT,client TEXT NOT NULL,client_id TEXT,model TEXT NOT NULL,status TEXT NOT NULL,http_status INTEGER,prompt INTEGER DEFAULT 0,completion INTEGER DEFAULT 0,error TEXT,FOREIGN KEY(route_id) REFERENCES routes(id) ON DELETE SET NULL);
        CREATE INDEX IF NOT EXISTS events_at_idx ON events(at);
        CREATE TABLE IF NOT EXISTS token_usage(route_id TEXT NOT NULL,client_id TEXT NOT NULL DEFAULT '',month TEXT NOT NULL,tokens INTEGER NOT NULL DEFAULT 0,requests INTEGER NOT NULL DEFAULT 0,last_seen TEXT NOT NULL DEFAULT '',PRIMARY KEY(route_id,client_id,month));
        """)
        migrations = {
            "routes": {"protocol": "TEXT NOT NULL DEFAULT 'openai'", "category": "TEXT NOT NULL DEFAULT 'General'", "cooldown_until": "TEXT NOT NULL DEFAULT ''", "cooldown_reason": "TEXT NOT NULL DEFAULT ''", "test_status": "TEXT NOT NULL DEFAULT ''", "test_message": "TEXT NOT NULL DEFAULT ''", "tested_at": "TEXT NOT NULL DEFAULT ''", "test_latency": "INTEGER NOT NULL DEFAULT 0"},
            "clients": {"category": "TEXT NOT NULL DEFAULT 'General'", "priority": "INTEGER NOT NULL DEFAULT 100", "connected_at": "TEXT NOT NULL DEFAULT ''"},
            "events": {"client_id": "TEXT", "route_reason": "TEXT NOT NULL DEFAULT ''"},
        }
        for table, cols in migrations.items():
            existing = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
            for col, decl in cols.items():
                if col not in existing:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        c.execute("""INSERT OR IGNORE INTO token_usage(route_id,client_id,month,tokens,requests,last_seen)
            SELECT COALESCE(e.route_id,''),COALESCE(e.client_id,(SELECT cl.id FROM clients cl WHERE cl.label=e.client LIMIT 1),''),substr(e.at,1,7),
            SUM(CASE WHEN e.status='success' THEN COALESCE(e.prompt,0)+COALESCE(e.completion,0) ELSE 0 END),COUNT(*),MAX(e.at)
            FROM events e GROUP BY COALESCE(e.route_id,''),COALESCE(e.client_id,(SELECT cl.id FROM clients cl WHERE cl.label=e.client LIMIT 1),''),substr(e.at,1,7)""")
    try:
        os.chmod(DATA, 0o700); os.chmod(DB, 0o600)
    except OSError:
        pass

init()


def now(): return datetime.now(timezone.utc).isoformat(timespec="seconds")
def get_setting(k):
    with conn() as c:
        r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return r[0] if r else None
def set_setting(k, v):
    with conn() as c: c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
def pw_hash(pw, salt): return hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
def guard(req):
    t = req.cookies.get(COOKIE)
    if not t or SESSIONS.get(t, 0) < time.time(): raise HTTPException(401, "Sign in required")
    SESSIONS[t] = time.time() + 8 * 3600
def origin_guard(req):
    origin = req.headers.get("origin")
    if origin:
        u = urlparse(origin)
        if u.netloc.lower() != req.headers.get("host", "").lower() or u.scheme not in ("http", "https"):
            raise HTTPException(403, "Cross-origin request blocked")
def clean_url(value):
    u = urlparse(value)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password: raise HTTPException(400, "Enter a valid provider base URL")
    if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1", "::1"): raise HTTPException(400, "Remote provider URLs must use HTTPS")
    return value.rstrip("/")
def slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower()).strip("-")
    return s or "general"
def is_gemini_interactions(route): return route.get("protocol", "openai") == "gemini_interactions"
def route_endpoint(route):
    base = route["base"].rstrip("/")
    if is_gemini_interactions(route): return base if base.endswith("/interactions") else base + "/interactions"
    return base + "/chat/completions"
def route_headers(route, secret):
    return {"Content-Type": "application/json", ("x-goog-api-key" if is_gemini_interactions(route) else "Authorization"): (secret if is_gemini_interactions(route) else "Bearer " + secret)}
def message_text(content):
    if isinstance(content, str): return content
    if isinstance(content, list): return "".join(str(x.get("text", "")) for x in content if isinstance(x, dict) and x.get("type") == "text")
    return ""
def to_interactions_payload(body, model):
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages: raise HTTPException(400, "Gemini Interactions routing requires a non-empty messages array")
    system, transcript = [], []
    for message in messages:
        if not isinstance(message, dict): continue
        role = str(message.get("role", "user")).lower(); text = message_text(message.get("content"))
        if not text: continue
        if role in ("system", "developer"): system.append(text)
        else: transcript.append(("Assistant" if role == "assistant" else "User") + ": " + text)
    if not transcript: raise HTTPException(400, "Gemini Interactions needs at least one user or assistant text message")
    payload = {"model": model, "input": "\n\n".join(transcript), "stream": False, "store": False}
    if system: payload["system_instruction"] = "\n\n".join(system)
    limit = body.get("max_completion_tokens", body.get("max_tokens"))
    if limit is not None:
        try: limit = max(1, min(int(limit), 8192))
        except (TypeError, ValueError): raise HTTPException(400, "max_tokens must be a whole number")
        payload["generation_config"] = {"max_output_tokens": limit}
    return payload
def interactions_text(data):
    if isinstance(data.get("output_text"), str): return data["output_text"]
    pieces = []
    for output in data.get("outputs", []) or []:
        if isinstance(output, dict) and output.get("type") == "text": pieces.append(str(output.get("text", "")))
    for step in data.get("steps", []) or []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            for part in step.get("content", []) or []:
                if isinstance(part, dict) and part.get("type") == "text": pieces.append(str(part.get("text", "")))
    return "".join(pieces)
def interactions_usage(data):
    usage = data.get("usage") or {}; prompt = int(usage.get("total_input_tokens", 0) or 0)
    total = int(usage.get("total_tokens", prompt + (usage.get("total_output_tokens", 0) or 0)) or 0)
    return prompt, max(0, total - prompt)
def to_chat_completion(data, model):
    prompt, completion = interactions_usage(data)
    return {"id": "chatcmpl_" + str(data.get("id", secrets.token_hex(8))), "object": "chat.completion", "created": int(time.time()), "model": str(data.get("model", model)), "choices": [{"index": 0, "message": {"role": "assistant", "content": interactions_text(data)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}}
def login_cookie(t):
    SESSIONS[t] = time.time() + 8 * 3600
    r = JSONResponse({"ok": True}); r.set_cookie(COOKIE, t, httponly=True, samesite="strict", secure=False, max_age=8*3600, path="/"); return r

def credential(service):
    try: return keyring.get_password(NAME, service)
    except Exception: return None
def set_credential(service, value):
    try: keyring.set_password(NAME, service, value)
    except Exception as e: raise HTTPException(500, "OS credential store unavailable. Configure a keyring backend before saving credentials.") from e
def delete_credential(service):
    try: keyring.delete_password(NAME, service)
    except Exception: pass
def route_used(rid):
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    with conn() as c: return int(c.execute("SELECT COALESCE(SUM(tokens),0) FROM token_usage WHERE route_id=? AND month=?", (rid, month)).fetchone()[0])
def record(route, client, model, status, code=None, prompt=0, completion=0, error=None, client_id=None, route_reason=None):
    stamp = now(); month = stamp[:7]; token_delta = (int(prompt or 0) + int(completion or 0)) if status == "success" else 0
    route_key = str(route or ""); client_key = str(client_id or "")
    with conn() as c:
        c.execute("INSERT INTO events(at,route_id,client,client_id,model,status,http_status,prompt,completion,error,route_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (stamp, route, client, client_id, model, status, code, int(prompt or 0), int(completion or 0), str(error or "")[:240], str(route_reason or "")[:200]))
        c.execute("""INSERT INTO token_usage(route_id,client_id,month,tokens,requests,last_seen) VALUES(?,?,?,?,1,?)
            ON CONFLICT(route_id,client_id,month) DO UPDATE SET tokens=tokens+excluded.tokens,requests=requests+1,last_seen=excluded.last_seen""", (route_key, client_key, month, token_delta, stamp))

def all_categories():
    with conn() as c:
        vals = [x[0] for x in c.execute("SELECT category FROM routes UNION SELECT category FROM clients ORDER BY category")]
    try: saved = json.loads(get_setting("categories_json") or "[]")
    except Exception: saved = []
    return list(dict.fromkeys(DEFAULT_CATEGORIES + [str(x) for x in saved if x] + [x for x in vals if x]))
def get_active_routes():
    with conn() as c: return [dict(x) for x in c.execute("SELECT * FROM routes WHERE enabled=1 ORDER BY priority,created")]
def set_cooldown(route, status):
    seconds = 60 if status == 429 else 35 if status == 503 else 15 if status in (502, 504) else 0
    if seconds:
        until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        with conn() as c: c.execute("UPDATE routes SET cooldown_until=?,cooldown_reason=? WHERE id=?", (until, f"HTTP {status} · {seconds}s", route["id"]))
def route_candidates(model, client_category=None):
    routes = get_active_routes()
    requested = str(model or "").strip()
    if requested.lower().startswith("drout/") and requested.lower() != "drout/auto":
        wanted = requested.split("/", 1)[1]
        routes = [r for r in routes if slug(r["category"]) == slug(wanted)]
    elif requested and requested.lower() not in ("auto", "drout/auto"):
        routes = [r for r in routes if r["alias"].lower() == requested.lower()]
    elif client_category:
        chosen = [r for r in routes if slug(r["category"]) == slug(client_category)]
        if chosen: routes = chosen
    fresh = []
    now_dt = datetime.now(timezone.utc)
    for r in routes:
        if r["cap"] and route_used(r["id"]) >= r["cap"]: continue
        until = r.get("cooldown_until", "")
        if until:
            try:
                if datetime.fromisoformat(until) > now_dt: continue
                with conn() as c: c.execute("UPDATE routes SET cooldown_until='',cooldown_reason='' WHERE id=?", (r["id"],))
            except ValueError: pass
        if not credential("route:" + r["id"]): continue
        fresh.append(r)
    return fresh

async def invoke(body, client_label, client_category=None, client_id=None, request_id=None):
    requested = str(body.get("model", "")).strip()
    routes = route_candidates(requested, client_category)
    if not routes: raise HTTPException(503, "No eligible provider routes. Check category, provider pause state, credentials, cooldowns, and local caps.")
    failures = []
    for route in routes:
        if request_id and request_id in ACTIVE_REQUESTS: ACTIVE_REQUESTS[request_id]["route_name"] = route["name"]
        secret = credential("route:" + route["id"])
        if not secret: continue
        try:
            if is_gemini_interactions(route):
                payload = to_interactions_payload(body, route["model"])
            else:
                payload = dict(body); payload["model"] = route["model"]; payload["stream"] = False
            started = time.perf_counter()
            async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=15), follow_redirects=False) as s:
                upstream = await s.post(route_endpoint(route), headers=route_headers(route, secret), json=payload)
            elapsed = round((time.perf_counter() - started) * 1000)
            if 200 <= upstream.status_code < 300:
                try: raw = upstream.json()
                except Exception:
                    record(route["id"], client_label, route["alias"], "error", 502, error="invalid provider JSON", client_id=client_id)
                    failures.append({"provider": route["name"], "reason": "Provider returned invalid JSON"}); continue
                result = to_chat_completion(raw, route["model"]) if is_gemini_interactions(route) else raw
                usage = result.get("usage") or {}; prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0; completion = usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0
                reason = ("Category " + requested.split("/",1)[1] if requested.lower().startswith("drout/") and requested.lower() != "drout/auto" else ("Alias " + requested if requested and requested.lower() not in ("auto", "drout/auto") else "Automatic fallback")) + " · priority " + str(route["priority"])
                record(route["id"], client_label, route["alias"], "success", upstream.status_code, prompt, completion, client_id=client_id, route_reason=reason)
                return result, {"provider": route["name"], "model": route["model"], "elapsed_ms": elapsed, "route_id": route["id"], "reason": reason}
            try:
                err = upstream.json().get("error", {}); msg = err.get("message") if isinstance(err, dict) else str(err)
                if not msg: msg = upstream.text[:220]
            except Exception: msg = upstream.text[:220]
            set_cooldown(route, upstream.status_code)
            record(route["id"], client_label, route["alias"], "error", upstream.status_code, error=msg, client_id=client_id)
            failures.append({"provider": route["name"], "reason": f"HTTP {upstream.status_code}: {str(msg)[:180]}"})
        except httpx.TimeoutException:
            set_cooldown(route, 504); record(route["id"], client_label, route["alias"], "error", 504, error="timeout", client_id=client_id)
            failures.append({"provider": route["name"], "reason": "Provider timed out"})
        except httpx.HTTPError as e:
            set_cooldown(route, 502); record(route["id"], client_label, route["alias"], "error", 502, error=type(e).__name__, client_id=client_id)
            failures.append({"provider": route["name"], "reason": "Could not reach provider"})
    raise HTTPException(502, {"message": "All eligible providers failed.", "attempts": failures})
def sse_payload(result):
    choice = (result.get("choices") or [{}])[0]; content = choice.get("message", {}).get("content", "")
    if isinstance(content, list): content = "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    common = {"id": result.get("id", "chatcmpl_drout"), "object": "chat.completion.chunk", "created": result.get("created", int(time.time())), "model": result.get("model", "drout/auto")}
    chunks = [{**common, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}]
    text = str(content or "")
    for i in range(0, len(text), 32): chunks.append({**common, "choices": [{"index": 0, "delta": {"content": text[i:i+32]}, "finish_reason": None}]})
    chunks.append({**common, "choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}]})
    return chunks

def client_priority(cid):
    with conn() as c:
        row = c.execute("SELECT priority FROM clients WHERE id=?", (cid,)).fetchone()
    return int(row[0]) if row else 10**9

async def queue_worker():
    while True:
        async with QUEUE_CONDITION:
            while not QUEUE_STOP and not REQUEST_QUEUE:
                await QUEUE_CONDITION.wait()
            if QUEUE_STOP and not REQUEST_QUEUE:
                return
            job = min(REQUEST_QUEUE, key=lambda x: (x.get("queue_order", 0), x["seq"]))
            REQUEST_QUEUE.remove(job)
        future = job["future"]
        if future.cancelled():
            continue
        ACTIVE_REQUESTS[job["id"]] = {"client": job["client_label"], "client_id": job["client_id"], "category": job["client_category"], "started_at": now()}
        try:
            if job["client_id"] != "__simulator__":
                with conn() as c: allowed = c.execute("SELECT enabled FROM clients WHERE id=?", (job["client_id"],)).fetchone()
                if not allowed or not allowed[0]: raise HTTPException(403, "This app was denied while its request was waiting in the queue.")
            result = await invoke(job["body"], job["client_label"], job["client_category"], job["client_id"] if job["client_id"] != "__simulator__" else None, job["id"])
            if not future.done(): future.set_result(result)
        except Exception as exc:
            if not future.done(): future.set_exception(exc)
        finally:
            ACTIVE_REQUESTS.pop(job["id"], None)

async def enqueue_request(body, client):
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    job = {"id": secrets.token_hex(8), "queue_order": client_priority(client["id"]) * 10**15 + (time.monotonic_ns() % 10**15), "seq": time.monotonic_ns(), "client_id": client["id"], "client_label": client["label"], "client_category": client.get("category", "General"), "body": body, "future": future, "queued_at": now()}
    async with QUEUE_CONDITION:
        if len(REQUEST_QUEUE) >= QUEUE_LIMIT:
            raise HTTPException(429, "DrouT request queue is full. Try again shortly.")
        REQUEST_QUEUE.append(job)
        QUEUE_CONDITION.notify_all()
    try:
        return await asyncio.wait_for(future, timeout=210)
    except asyncio.TimeoutError:
        async with QUEUE_CONDITION:
            if job in REQUEST_QUEUE: REQUEST_QUEUE.remove(job)
            QUEUE_CONDITION.notify_all()
        raise HTTPException(504, "Request expired while waiting in the DrouT queue.")

@app.on_event("startup")
async def start_queue_workers():
    global QUEUE_STOP, QUEUE_WORKERS
    QUEUE_STOP = False
    QUEUE_WORKERS = [asyncio.create_task(queue_worker()) for _ in range(3)]

@app.on_event("shutdown")
async def stop_queue_workers():
    global QUEUE_STOP, QUEUE_WORKERS
    QUEUE_STOP = True
    async with QUEUE_CONDITION:
        QUEUE_CONDITION.notify_all()
    for worker in QUEUE_WORKERS:
        worker.cancel()
    if QUEUE_WORKERS:
        await asyncio.gather(*QUEUE_WORKERS, return_exceptions=True)
    QUEUE_WORKERS = []

@app.get("/", response_class=HTMLResponse)
async def home(): return HTMLResponse(Path(__file__).with_name("index.html").read_text(encoding="utf-8"))
@app.get("/api/status")
async def status(req: Request):
    t = req.cookies.get(COOKIE)
    return {"configured": get_setting("salt") is not None, "logged_in": bool(t and SESSIONS.get(t, 0) > time.time())}
@app.post("/api/setup")
async def setup(req: Request):
    origin_guard(req)
    if get_setting("salt"): raise HTTPException(409, "Setup already completed")
    b = await req.json(); pw = str(b.get("password", ""))
    if len(pw) < 12: raise HTTPException(400, "Use a password with at least 12 characters")
    salt = secrets.token_bytes(16); set_setting("salt", salt.hex()); set_setting("pw_hash", pw_hash(pw, salt).hex())
    return login_cookie(secrets.token_urlsafe(32))
@app.post("/api/login")
async def login(req: Request):
    origin_guard(req); b = await req.json(); salt = get_setting("salt"); saved = get_setting("pw_hash")
    if not salt or not saved: raise HTTPException(400, "Complete setup first")
    try: actual = pw_hash(str(b.get("password", "")), bytes.fromhex(salt)).hex()
    except Exception: actual = ""
    if not hmac.compare_digest(actual, saved): await asyncio.sleep(.4); raise HTTPException(401, "Incorrect password")
    return login_cookie(secrets.token_urlsafe(32))
@app.post("/api/logout")
async def logout(req: Request):
    origin_guard(req); SESSIONS.pop(req.cookies.get(COOKIE, ""), None)
    r = JSONResponse({"ok": True}); r.delete_cookie(COOKIE, path="/"); return r
@app.get("/api/dashboard")
async def dashboard(req: Request):
    guard(req)
    with conn() as c:
        routes = [dict(x) for x in c.execute("SELECT * FROM routes ORDER BY priority,created")]
        clients = [dict(x) for x in c.execute("SELECT id,label,created,enabled,category,priority,connected_at FROM clients ORDER BY priority,created")]
        events = [dict(x) for x in c.execute("SELECT e.*,r.name route_name FROM events e LEFT JOIN routes r ON r.id=e.route_id ORDER BY e.id DESC LIMIT 40")]
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        total = c.execute("SELECT COUNT(*) requests,COALESCE(SUM(prompt+completion),0) tokens FROM events WHERE substr(at,1,7)=?", (month,)).fetchone()
        used = {x["route_id"]: int(x["n"] or 0) for x in c.execute("SELECT route_id,SUM(prompt+completion) n FROM events WHERE substr(at,1,7)=? AND status='success' GROUP BY route_id", (month,))}
        client_stats = {(x["client_id"] or ("label:" + x["client"])): (int(x["n"] or 0), int(x["t"] or 0), x["last"]) for x in c.execute("SELECT client_id,client,COUNT(*) n,SUM(prompt+completion) t,MAX(at) last FROM events GROUP BY client_id,client")}
    now_dt = datetime.now(timezone.utc)
    for r in routes:
        r["used"] = used.get(r["id"], 0); r["has_key"] = bool(credential("route:" + r["id"]))
        r["cooling"] = False; r["cooldown_seconds"] = 0
        try:
            if r["cooldown_until"]:
                remain = int((datetime.fromisoformat(r["cooldown_until"]) - now_dt).total_seconds())
                r["cooling"] = remain > 0; r["cooldown_seconds"] = max(0, remain)
        except ValueError: pass
        r.pop("created", None); r.pop("cooldown_until", None)
    pending_counts = {}
    for job in REQUEST_QUEUE: pending_counts[job["client_id"]] = pending_counts.get(job["client_id"], 0) + 1
    for c in clients:
        n, t, last = client_stats.get(c["id"], client_stats.get("label:" + c["label"], (0, 0, None))); c["requests"] = n; c["tokens"] = t; c["last_seen"] = last; c["has_key"] = bool(credential("client:" + c["id"])); c["pending"] = pending_counts.get(c["id"], 0)
    queue_view = [{"id": j["id"], "client": j["client_label"], "client_id": j["client_id"], "category": j["client_category"], "queued_at": j["queued_at"], "priority": client_priority(j["client_id"])} for j in sorted(REQUEST_QUEUE, key=lambda x: (x.get("queue_order", 0), x["seq"]))]
    active_view = [{"id": ident, **item} for ident, item in ACTIVE_REQUESTS.items()]
    return {"routes": routes, "clients": clients, "events": events, "queue": queue_view, "active": active_view, "queue_limit": QUEUE_LIMIT, "categories": all_categories(), "month": month, "totals": {"requests": total["requests"], "tokens": total["tokens"]}}

@app.post("/api/categories")
async def add_category(req: Request):
    guard(req); origin_guard(req); b = await req.json()
    name = str(b.get("name", "")).strip()[:40]
    if len(name) < 2: raise HTTPException(400, "Category name must be at least two characters.")
    categories = all_categories()
    existing = next((x for x in categories if x.lower() == name.lower()), None)
    if existing:
        name = existing
    else:
        categories.append(name)
        set_setting("categories_json", json.dumps(categories, ensure_ascii=False))
    return {"ok": True, "categories": all_categories(), "name": name}

@app.post("/api/routes")
async def add_route(req: Request):
    guard(req); origin_guard(req); b = await req.json(); return save_route(b)
@app.put("/api/routes/{rid}")
async def update_route(rid: str, req: Request):
    guard(req); origin_guard(req); b = await req.json()
    with conn() as c:
        if not c.execute("SELECT id FROM routes WHERE id=?", (rid,)).fetchone(): raise HTTPException(404, "Route not found")
    return save_route(b, rid)
def save_route(b, rid=None):
    name = str(b.get("name", "")).strip()[:80]; base = clean_url(str(b.get("base_url", "")).strip())
    model = str(b.get("model", "")).strip()[:160]; alias = str(b.get("alias", "")).strip()[:160] or model
    key = str(b.get("api_key", "")).strip(); protocol = str(b.get("protocol", "openai")).strip().lower(); category = str(b.get("category", "General")).strip()[:40] or "General"
    if protocol not in ("openai", "gemini_interactions"): raise HTTPException(400, "Unsupported provider protocol")
    try: cap = max(0, int(b.get("cap", 0))); priority = int(b.get("priority", 100))
    except (TypeError, ValueError): raise HTTPException(400, "Cap and priority must be whole numbers")
    if not name or not model: raise HTTPException(400, "Name and model are required")
    if not rid and not key: raise HTTPException(400, "Provider API key is required")
    rid = rid or secrets.token_hex(12)
    if key: set_credential("route:" + rid, key)
    with conn() as c:
        if rid and c.execute("SELECT id FROM routes WHERE id=?", (rid,)).fetchone():
            c.execute("UPDATE routes SET name=?,base=?,model=?,protocol=?,alias=?,cap=?,priority=?,category=?,cooldown_until='',cooldown_reason='',test_status='',test_message='',tested_at='',test_latency=0 WHERE id=?", (name, base, model, protocol, alias, cap, priority, category, rid))
        else:
            c.execute("INSERT INTO routes(id,name,base,model,protocol,alias,cap,priority,created,category) VALUES(?,?,?,?,?,?,?,?,?,?)", (rid, name, base, model, protocol, alias, cap, priority, now(), category))
    return {"ok": True, "id": rid}
@app.post("/api/routes/{rid}/test")
async def test_route(rid: str, req: Request):
    guard(req); origin_guard(req)
    with conn() as c: route = c.execute("SELECT * FROM routes WHERE id=?", (rid,)).fetchone()
    if not route: raise HTTPException(404, "Provider route not found")
    route = dict(route); secret = credential("route:" + rid)
    if not secret: return {"ok": False, "message": "Add or restore this provider's API key in Edit."}
    payload = ({"model": route["model"], "input": "Reply with OK.", "stream": False, "store": False, "generation_config": {"max_output_tokens": 8}} if is_gemini_interactions(route) else {"model": route["model"], "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 8, "temperature": 0, "stream": False})
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(35, connect=10), follow_redirects=False) as s: response = await s.post(route_endpoint(route), headers=route_headers(route, secret), json=payload)
        elapsed = round((time.perf_counter() - started) * 1000)
        if 200 <= response.status_code < 300:
            try:
                data = response.json()
                if is_gemini_interactions(route): p, co, answer = *interactions_usage(data), interactions_text(data)
                else:
                    u = data.get("usage") or {}; p = u.get("prompt_tokens", u.get("input_tokens", 0)) or 0; co = u.get("completion_tokens", u.get("output_tokens", 0)) or 0
                    answer = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                    if isinstance(answer, list): answer = " ".join(str(x.get("text", "")) for x in answer if isinstance(x, dict))
            except Exception: p = co = 0; answer = ""
            test_message = "Connection and model response succeeded."
            with conn() as c: c.execute("UPDATE routes SET cooldown_until='',cooldown_reason='',test_status='success',test_message=?,tested_at=?,test_latency=? WHERE id=?", (test_message, now(), elapsed, rid))
            record(rid, "Provider test", route["alias"], "success", response.status_code, p, co)
            return {"ok": True, "http_status": response.status_code, "elapsed_ms": elapsed, "message": test_message, "sample": str(answer)[:100]}
        set_cooldown(route, response.status_code)
        try:
            err = response.json().get("error", {}); message = err.get("message") if isinstance(err, dict) else str(err)
            if not message: message = response.text[:240]
        except Exception: message = response.text[:240]
        message = str(message or "Provider returned an error")[:240]
        test_message = f"Provider returned HTTP {response.status_code}: {message}"
        with conn() as c: c.execute("UPDATE routes SET test_status='error',test_message=?,tested_at=?,test_latency=? WHERE id=?", (test_message, now(), elapsed, rid))
        record(rid, "Provider test", route["alias"], "error", response.status_code, error=message)
        return {"ok": False, "http_status": response.status_code, "elapsed_ms": elapsed, "message": test_message}
    except httpx.TimeoutException:
        elapsed = round((time.perf_counter() - started) * 1000); set_cooldown(route, 504); message = "Timed out while contacting provider."
        with conn() as c: c.execute("UPDATE routes SET test_status='error',test_message=?,tested_at=?,test_latency=? WHERE id=?", (message, now(), elapsed, rid))
        record(rid, "Provider test", route["alias"], "error", 504, error="timeout")
        return {"ok": False, "http_status": 504, "elapsed_ms": elapsed, "message": message}
    except httpx.HTTPError as e:
        elapsed = round((time.perf_counter() - started) * 1000); set_cooldown(route, 502); message = "Could not reach provider. Check URL and network."
        with conn() as c: c.execute("UPDATE routes SET test_status='error',test_message=?,tested_at=?,test_latency=? WHERE id=?", (message, now(), elapsed, rid))
        record(rid, "Provider test", route["alias"], "error", 502, error=type(e).__name__)
        return {"ok": False, "http_status": 502, "elapsed_ms": elapsed, "message": message}
@app.post("/api/routes/{rid}/toggle")
async def toggle_route(rid: str, req: Request):
    guard(req); origin_guard(req); b = await req.json()
    with conn() as c:
        if not c.execute("UPDATE routes SET enabled=? WHERE id=?", (1 if b.get("enabled") else 0, rid)).rowcount: raise HTTPException(404, "Route not found")
    return {"ok": True}
@app.delete("/api/routes/{rid}")
async def delete_route(rid: str, req: Request):
    guard(req); origin_guard(req)
    with conn() as c:
        if not c.execute("SELECT id FROM routes WHERE id=?", (rid,)).fetchone(): raise HTTPException(404, "Route not found")
        c.execute("DELETE FROM routes WHERE id=?", (rid,))
    delete_credential("route:" + rid); return {"ok": True}
@app.post("/api/clients")
async def add_client(req: Request):
    guard(req); origin_guard(req); b = await req.json(); label = str(b.get("label", "")).strip()[:80]
    if not label: raise HTTPException(400, "Enter an app or agent label")
    raw = "drout_" + secrets.token_urlsafe(32); cid = secrets.token_hex(12); digest = hashlib.sha256(raw.encode()).hexdigest()
    category = str(b.get("category", "General")).strip()[:40] or "General"
    priority = int(b.get("priority", 100))
    set_credential("client:" + cid, raw)
    with conn() as c: c.execute("INSERT INTO clients(id,label,digest,created,category,priority) VALUES(?,?,?,?,?,?)", (cid, label, digest, now(), category, priority))
    return {"id": cid, "key": raw}
@app.patch("/api/clients/{cid}")
async def update_client(cid: str, req: Request):
    guard(req); origin_guard(req); b = await req.json()
    with conn() as c:
        row = c.execute("SELECT * FROM clients WHERE id=?", (cid,)).fetchone()
        if not row: raise HTTPException(404, "App not found")
        enabled = int(bool(b.get("enabled", row["enabled"]))); category = str(b.get("category", row["category"])).strip()[:40] or "General"
        label = str(b.get("label", row["label"])).strip()[:80] or row["label"]
        c.execute("UPDATE clients SET enabled=?,category=?,label=? WHERE id=?", (enabled, category, label, cid))
    return {"ok": True}
@app.post("/api/clients/{cid}/rotate")
async def rotate_client(cid: str, req: Request):
    guard(req); origin_guard(req)
    with conn() as c:
        if not c.execute("SELECT id FROM clients WHERE id=?", (cid,)).fetchone(): raise HTTPException(404, "App not found")
    raw = "drout_" + secrets.token_urlsafe(32); digest = hashlib.sha256(raw.encode()).hexdigest(); set_credential("client:" + cid, raw)
    with conn() as c: c.execute("UPDATE clients SET digest=? WHERE id=?", (digest, cid))
    return {"key": raw}
@app.get("/api/clients/{cid}/setup")
async def client_setup(cid: str, req: Request):
    guard(req)
    with conn() as c: client = c.execute("SELECT label,category FROM clients WHERE id=?", (cid,)).fetchone()
    if not client: raise HTTPException(404, "App not found")
    return {"label": client["label"], "category": client["category"], "base_url": "http://127.0.0.1:8317/v1", "model": "drout/" + slug(client["category"]), "key": credential("client:" + cid)}
@app.delete("/api/clients/{cid}")
async def revoke_client(cid: str, req: Request):
    guard(req); origin_guard(req)
    with conn() as c: c.execute("UPDATE clients SET enabled=0 WHERE id=?", (cid,))
    return {"ok": True}
@app.post("/api/order")
async def reorder(req: Request):
    guard(req); origin_guard(req); b = await req.json(); kind = b.get("kind"); ids = b.get("ids", [])
    if kind not in ("routes", "clients") or not isinstance(ids, list): raise HTTPException(400, "Invalid order")
    table = kind
    with conn() as c:
        for i, ident in enumerate(ids): c.execute(f"UPDATE {table} SET priority=? WHERE id=?", ((i+1)*10, str(ident)))
    if kind == "clients":
        async with QUEUE_CONDITION:
            for job in REQUEST_QUEUE:
                job["queue_order"] = client_priority(job["client_id"]) * 10**15 + (job["seq"] % 10**15)
            QUEUE_CONDITION.notify_all()
    return {"ok": True}
@app.post("/api/queue/order")
async def reorder_queue(req: Request):
    guard(req); origin_guard(req); b = await req.json(); ids = b.get("ids", [])
    if not isinstance(ids, list): raise HTTPException(400, "Invalid queue order")
    order = {str(ident): i for i, ident in enumerate(ids)}
    async with QUEUE_CONDITION:
        for job in REQUEST_QUEUE:
            if job["id"] in order: job["queue_order"] = order[job["id"]]
        QUEUE_CONDITION.notify_all()
    return {"ok": True}

@app.get("/api/export")
async def export_config(req: Request):
    guard(req)
    with conn() as c:
        routes = [dict(x) for x in c.execute("SELECT name,base,model,protocol,alias,cap,priority,enabled,category FROM routes ORDER BY priority")]
        clients = [dict(x) for x in c.execute("SELECT label,enabled,category,priority FROM clients ORDER BY priority")]
    return {"format": "drout-config-v1", "exported_at": now(), "secrets_included": False, "routes": routes, "clients": clients, "categories": all_categories()}
@app.post("/api/import")
async def import_config(req: Request):
    guard(req); origin_guard(req); b = await req.json()
    if not isinstance(b, dict) or not isinstance(b.get("routes", []), list) or not isinstance(b.get("clients", []), list): raise HTTPException(400, "This is not a valid DrouT configuration export")
    made = []; imported_routes = 0
    imported_categories = [str(x).strip()[:40] for x in b.get("categories", []) if str(x).strip()][:100] if isinstance(b.get("categories", []), list) else []
    if imported_categories:
        merged = list(dict.fromkeys(all_categories() + imported_categories))
        set_setting("categories_json", json.dumps(merged, ensure_ascii=False))
    for r in b.get("routes", [])[:100]:
        try:
            data = {k: r.get(k) for k in ("name", "base", "model", "protocol", "alias", "cap", "priority", "enabled", "category")}
            if not data.get("name") or not data.get("base") or not data.get("model"): continue
            rid = secrets.token_hex(12); base = clean_url(str(data["base"])); protocol = data.get("protocol", "openai")
            if protocol not in ("openai", "gemini_interactions"): continue
            with conn() as c: c.execute("INSERT INTO routes(id,name,base,model,protocol,alias,cap,priority,enabled,created,category) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (rid, str(data["name"])[:80], base, str(data["model"])[:160], protocol, str(data.get("alias") or data["model"])[:160], max(0, int(data.get("cap", 0))), int(data.get("priority", 100)), int(bool(data.get("enabled", True))), now(), str(data.get("category") or "General")[:40]))
            imported_routes += 1
        except Exception: continue
    for cdata in b.get("clients", [])[:100]:
        label = str(cdata.get("label", "")).strip()[:80]
        if not label: continue
        raw = "drout_" + secrets.token_urlsafe(32); cid = secrets.token_hex(12); digest = hashlib.sha256(raw.encode()).hexdigest(); category = str(cdata.get("category") or "General")[:40]
        try:
            set_credential("client:" + cid, raw)
            with conn() as c: c.execute("INSERT INTO clients(id,label,digest,created,enabled,category,priority) VALUES(?,?,?,?,?,?,?)", (cid, label, digest, now(), int(bool(cdata.get("enabled", True))), category, int(cdata.get("priority", 100))))
            made.append({"label": label, "key": raw, "category": category})
        except Exception: delete_credential("client:" + cid)
    return {"ok": True, "providers_imported": imported_routes, "clients": made, "note": "Provider API keys are excluded; edit imported providers to add credentials."}

async def identify(req):
    auth = req.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "): raise HTTPException(401, "Use Authorization: Bearer <DrouT-key>")
    digest = hashlib.sha256(auth[7:].strip().encode()).hexdigest()
    with conn() as c: row = c.execute("SELECT id,label,category,connected_at FROM clients WHERE digest=? AND enabled=1", (digest,)).fetchone()
    if not row: raise HTTPException(401, "Invalid, denied, or revoked DrouT key")
    if not row["connected_at"]:
        with conn() as c: c.execute("UPDATE clients SET connected_at=? WHERE id=? AND connected_at=''", (now(), row["id"]))
    return dict(row)
@app.get("/v1/models")
async def models(req: Request):
    await identify(req)
    with conn() as c: routes = [dict(x) for x in c.execute("SELECT alias,category,enabled FROM routes WHERE enabled=1 ORDER BY priority")]
    unique = {}
    for r in routes: unique[r["alias"]] = {"id": r["alias"], "object": "model", "owned_by": "DrouT"}
    for cat in all_categories(): unique["drout/" + slug(cat)] = {"id": "drout/" + slug(cat), "object": "model", "owned_by": "DrouT"}
    return {"object": "list", "data": list(unique.values())}
@app.post("/v1/chat/completions")
async def completions(req: Request):
    client = await identify(req)
    try: body = await req.json()
    except Exception: raise HTTPException(400, "Expected a JSON request body")
    if not isinstance(body, dict): raise HTTPException(400, "Expected a JSON object")
    want_stream = bool(body.get("stream")); result, meta = await enqueue_request(body, client)
    headers = {"X-DrouT-Provider": meta["provider"], "X-DrouT-Model": meta["model"], "X-DrouT-Latency-Ms": str(meta["elapsed_ms"]), "X-DrouT-Route-Reason": meta.get("reason", "Priority routing")}
    if not want_stream: return JSONResponse(result, headers=headers)
    async def output():
        for chunk in sse_payload(result):
            yield "data: " + json.dumps(chunk, ensure_ascii=False, separators=(",", ":")) + "\n\n"
        yield "data: [DONE]\n\n"
    headers.update({"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return StreamingResponse(output(), media_type="text/event-stream", headers=headers)
@app.delete("/api/events")
async def clear_events(req: Request):
    guard(req); origin_guard(req)
    with conn() as c: c.execute("DELETE FROM events")
    return {"ok": True}

@app.post("/api/simulate")
async def simulate(req: Request):
    guard(req); origin_guard(req); b = await req.json()
    prompt = str(b.get("prompt", "")).strip()
    if not prompt: raise HTTPException(400, "Enter a prompt for the live test")
    category = str(b.get("category", "General")); model = "drout/" + slug(category)
    result, meta = await enqueue_request({"model": model, "messages": [{"role": "user", "content": prompt}], "max_tokens": 500}, {"id": "__simulator__", "label": "DrouT Simulator", "category": category})
    choice = (result.get("choices") or [{}])[0]
    return {"ok": True, "provider": meta["provider"], "model": meta["model"], "elapsed_ms": meta["elapsed_ms"], "text": choice.get("message", {}).get("content", "")}
