"""Bulk Config — push a per-router device config built from a CSV and a JSON template.

What it does:

* Left editor: a CSV with one row per router. It holds the router identifier
  (router ID, MAC or serial number) and the device-specific values (hostname,
  LAN IP address, passwords, ...).
* Right editor: the config JSON copied from NCM (device Edit Config screen ->
  "View Pending Changes"). Any value can be swapped for a placeholder such as
  ``{{hostname}}`` that names a CSV column.
* One button builds each router's config from its row and PATCHes it to NCM
  with 8 worker threads, showing progress and writing a log file per run.

Config writes are PATCH on /configuration_managers/ by default: only the
settings in the template are sent. An opt-in "Replace" mode uses PUT instead,
which overwrites each router's whole individual config with the template. The
SDK session leaves out any masked "*" secret in both modes, so nothing that was
read back from NCM can overwrite a password.

Usage:
    source .venv/bin/activate && python3 -u web_apps/bulk_config/serve.py

Then open http://localhost:8110 in your browser.

Binds 127.0.0.1 because it writes to fleet configuration. There is no
authentication: anyone who can reach the port can read the credentials in the
Settings panel and push configs, so do not expose it on a network.
"""

import json
import os
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import requests
from fastapi import Body, FastAPI
from fastapi.requests import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

import ncm

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
import bulk_logic as bl  # noqa: E402

PORT = int(os.environ.get("BULK_CONFIG_PORT", "8110"))
THREADS = 8                      # fixed by design: 8 routers in parallel
# What this server build can do. The page checks this so a server that was
# started before an upgrade can never be asked for a mode it would ignore.
FEATURES = ["replace", "retry_by_router"]
LOG_DIR = Path(os.environ.get("BULK_CONFIG_LOG_DIR") or APP_DIR / "logs")
PROFILES_PATH = APP_DIR / "profiles.json"   # saved *credential* profiles
STATIC_DIR = APP_DIR / "static"

REQUEST_TIMEOUT = 60
RETRY_STATUSES = (408, 429, 500, 502, 503, 504)
MAX_ATTEMPTS = 4                 # first try + 3 retries, exponential backoff
LOG_BUFFER_MAX = 20000


# ---------------------------------------------------------------------------
# Credentials (v2 only: configuration_managers and routers are v2 endpoints)
# ---------------------------------------------------------------------------

_KEYS = ["X_CP_API_ID", "X_CP_API_KEY", "X_ECM_API_ID", "X_ECM_API_KEY"]


def _missing_keys():
    return [k for k in _KEYS if not os.environ.get(k)]


def _build_client():
    missing = _missing_keys()
    if missing:
        raise RuntimeError(
            f"Missing credentials: {', '.join(missing)}. Use the Settings "
            f"panel (gear icon) to configure them.")
    return ncm.NcmClientv2(api_keys={
        "X-CP-API-ID": os.environ["X_CP_API_ID"],
        "X-CP-API-KEY": os.environ["X_CP_API_KEY"],
        "X-ECM-API-ID": os.environ["X_ECM_API_ID"],
        "X-ECM-API-KEY": os.environ["X_ECM_API_KEY"],
    }, log_events=False)


def _load_profiles():
    if PROFILES_PATH.exists():
        try:
            return json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_profiles(profiles):
    PROFILES_PATH.write_text(json.dumps(profiles, indent=2), encoding="utf-8")
    try:
        os.chmod(PROFILES_PATH, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Job state and logging — one datetime-stamped file per run
# ---------------------------------------------------------------------------

_job = {"state": "idle"}
_job_lock = threading.Lock()
_log_lock = threading.Lock()


def write_log(log_path, message):
    """Append a timestamped line to the run's log file and the live buffer."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    if log_path:
        try:
            with _log_lock:
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        except OSError as exc:
            print(f"Log write failed: {exc}", file=sys.stderr)
    with _job_lock:
        buf = _job.setdefault("log", [])
        if len(buf) < LOG_BUFFER_MAX:
            buf.append(line)
    print(line, flush=True)


def _job_busy():
    with _job_lock:
        return _job.get("state") in ("running",)


def _set_row(row_n, **fields):
    with _job_lock:
        for row in _job.get("rows", []):
            if row["n"] == row_n:
                row.update(fields)
                return


def _tally(outcome):
    with _job_lock:
        _job["processed"] += 1
        _job[outcome] = _job.get(outcome, 0) + 1


def _cancel_requested():
    with _job_lock:
        return bool(_job.get("cancel"))


# ---------------------------------------------------------------------------
# NCM calls
# ---------------------------------------------------------------------------

class PushError(RuntimeError):
    """A router could not be configured. The message is safe to show."""


def _http_detail(resp):
    text = (resp.text or "").strip().replace("\n", " ")
    return text[:300] or resp.reason or ""


def _request(v2, verb, url, **kwargs):
    """One v2 request with exponential backoff on transient failures.

    The SDK adapter only retries GET-style calls, and a config PATCH is safe
    to repeat, so retries are done here for every verb.
    """
    kwargs.setdefault("timeout", REQUEST_TIMEOUT)
    delay = 2
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = v2.session.request(verb, url, **kwargs)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == MAX_ATTEMPTS:
                raise
        else:
            if resp.status_code not in RETRY_STATUSES or attempt == MAX_ATTEMPTS:
                return resp
        time.sleep(delay)
        delay *= 2
    raise RuntimeError("unreachable")


def resolve_router_id(v2, id_type, ident):
    """Router ID for a normalized identifier. Raises PushError."""
    if id_type == "id":
        return ident
    resp = _request(v2, "get", f"{v2.base_url}/routers/",
                    params={id_type: ident, "fields": "id,name"})
    if resp.status_code != 200:
        raise PushError(f"Router lookup failed: HTTP {resp.status_code} "
                        f"{_http_detail(resp)}")
    data = resp.json().get("data") or []
    if not data:
        raise PushError(f"No router with {id_type.replace('_', ' ')} {ident}")
    if len(data) > 1:
        raise PushError(f"{len(data)} routers match {id_type.replace('_', ' ')} "
                        f"{ident}; use the router ID instead")
    return str(data[0]["id"])


def config_manager_id(v2, router_id):
    resp = _request(v2, "get", f"{v2.base_url}/configuration_managers/",
                    params={"router.id": router_id, "fields": "id"})
    if resp.status_code != 200:
        raise PushError(f"Config manager lookup failed: HTTP "
                        f"{resp.status_code} {_http_detail(resp)}")
    data = resp.json().get("data") or []
    if not data:
        raise PushError(f"No device found for router ID {router_id}")
    return str(data[0]["id"])


def write_config(v2, cm_id, payload, replace=False):
    """Send the config. Returns the HTTP status code.

    Default is PATCH: only the template's settings are sent and everything
    else on the device is left alone. ``replace=True`` is the opt-in PUT that
    overwrites the device's whole individual config with the template, so any
    setting the template leaves out is reset. The SDK session drops masked "*"
    secrets from both verbs.
    """
    verb = "put" if replace else "patch"
    resp = _request(v2, verb, f"{v2.base_url}/configuration_managers/{cm_id}/",
                    data=json.dumps(payload))
    if resp.status_code not in (200, 202):
        raise PushError(f"{verb.upper()} rejected: HTTP {resp.status_code} "
                        f"{_http_detail(resp)}")
    return resp.status_code


def put_router_field(v2, router_id, field, value):
    """Set one router field (custom1/custom2). A router record, not config."""
    resp = _request(v2, "put", f"{v2.base_url}/routers/{router_id}/",
                    data=json.dumps({field: str(value)}))
    if resp.status_code not in (200, 202):
        raise PushError(f"Setting {field} failed: HTTP {resp.status_code} "
                        f"{_http_detail(resp)}")


# ---------------------------------------------------------------------------
# Building a plan from the editors
# ---------------------------------------------------------------------------

def build_plan(body):
    """Validate the editors and render every row. Never touches the API.

    Returns a dict with the template/column checks and one entry per CSV row.
    ``rendered`` maps row number to the PATCH body for rows that are ready.
    """
    id_type = body.get("id_type") or "id"
    empty_mode = body.get("empty_mode") or "error"
    if id_type not in bl.ID_TYPES:
        raise ValueError(f"id_type must be one of {bl.ID_TYPES}")
    if empty_mode not in bl.EMPTY_MODES:
        raise ValueError(f"empty_mode must be one of {bl.EMPTY_MODES}")

    plan = {"id_type": id_type, "empty_mode": empty_mode, "headers": [],
            "rows": [], "rendered": {}, "csv_error": None,
            "template_error": None, "placeholders": [], "missing": [],
            "bad_filters": [], "id_column": None, "template": None,
            "set_custom": bool(body.get("set_custom")),
            "replace": bool(body.get("replace"))}

    try:
        headers, rows = bl.parse_csv(body.get("csv") or "")
    except ValueError as exc:
        plan["csv_error"] = str(exc)
        headers, rows = [], []
    plan["headers"] = headers

    template = None
    try:
        template = bl.parse_template(body.get("template") or "")
        plan["template"] = template
    except bl.TemplateError as exc:
        plan["template_error"] = str(exc)

    wanted = (body.get("id_column") or "").strip()
    id_col = (bl.find_column(headers, wanted) if wanted
              else bl.guess_id_column(headers, id_type))
    plan["id_column"] = id_col
    label_col = bl.guess_label_column(headers)

    if template is not None:
        for col, flt in bl.find_placeholders(template):
            plan["placeholders"].append(
                {"column": col, "filter": flt,
                 "found": bl.find_column(headers, col) is not None})
        plan["missing"], plan["bad_filters"] = bl.check_placeholders(
            template, headers)

    seen = {}
    # "Retry failed" names routers, not row numbers, so it still means the
    # same routers after rows are inserted, deleted or the CSV is replaced.
    only = body.get("only_idents")
    only = {str(i) for i in only} if only else None
    for row in rows:
        entry = {"n": row["n"], "line": row["line"], "ident": "",
                 "label": row["data"].get(label_col, "") if label_col else "",
                 "error": row["error"], "included": True}
        if id_col is None:
            entry["error"] = entry["error"] or "no router identifier column"
        elif not entry["error"]:
            try:
                entry["ident"] = bl.normalize_identifier(
                    id_type, row["data"].get(id_col, ""))
                if entry["ident"] in seen:
                    entry["error"] = f"duplicate of row {seen[entry['ident']]}"
                else:
                    seen[entry["ident"]] = row["n"]
            except ValueError as exc:
                entry["error"] = str(exc)
        if (not entry["error"] and template is not None
                and not plan["missing"] and not plan["bad_filters"]):
            try:
                plan["rendered"][row["n"]] = bl.render_row(
                    template, row["data"], headers, empty_mode)
            except bl.RenderError as exc:
                entry["error"] = str(exc)
        if only is not None:
            entry["included"] = entry["ident"] in only
        plan["rows"].append(entry)
        row["entry"] = entry
    plan["csv_rows"] = rows
    return plan


def plan_blocking_error(plan):
    """Problem that stops every push, or None."""
    if plan["csv_error"]:
        return plan["csv_error"]
    if not plan["rows"]:
        return "The CSV has no data rows"
    if plan["template_error"]:
        return plan["template_error"]
    if plan["bad_filters"]:
        return ("Unknown placeholder filter: " + ", ".join(plan["bad_filters"])
                + " (use " + ", ".join(bl.FILTERS) + ")")
    if plan["missing"]:
        return "Template uses columns that are not in the CSV: " + ", ".join(
            plan["missing"])
    if plan["id_column"] is None:
        return "Pick the CSV column that holds the router identifier"
    return None


# ---------------------------------------------------------------------------
# Push job
# ---------------------------------------------------------------------------

def _compact(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True)


def _push_row(v2, plan, row, log_path):
    """Configure one router. Returns (outcome, message)."""
    n = row["n"]
    entry = row["entry"]
    label = f"row {n}" + (f" '{entry['label']}'" if entry["label"] else "")
    payload = plan["rendered"][n]
    secrets = {s for s in bl.secret_values(payload) if len(s) >= 3}
    try:
        router_id = resolve_router_id(v2, plan["id_type"], entry["ident"])
        label += f" router {router_id}"
        cm_id = config_manager_id(v2, router_id)
        status = write_config(v2, cm_id, payload, plan["replace"])
        verb = "PUT" if plan["replace"] else "PATCH"
        write_log(log_path,
                  f"{label}: {verb} configuration_managers/{cm_id} -> HTTP "
                  f"{status}. Sent (secrets redacted): "
                  f"{_compact(bl.redact(payload))}")
        notes = [f"Config {'replaced' if plan['replace'] else 'sent'} "
                 f"(HTTP {status})"]
        if plan["set_custom"]:
            for field in ("custom1", "custom2"):
                col = bl.find_column(plan["headers"], field)
                value = row["data"].get(col, "") if col else ""
                if value:
                    put_router_field(v2, router_id, field, value)
                    notes.append(f"{field} set")
                    write_log(log_path, f"{label}: set {field}")
        msg = "; ".join(notes)
        write_log(log_path, f"SUCCESS {label}: {msg}")
        return "success", msg
    except PushError as exc:
        msg = bl.scrub(str(exc), secrets)
    except Exception as exc:  # noqa: BLE001 — a worker must never be lost
        msg = bl.scrub(f"{type(exc).__name__}: {exc}", secrets)
    write_log(log_path, f"FAILED {label}: {msg}")
    return "failed", msg


def start_push(v2, plan, label_text):
    """Create the job record and run the rows on THREADS worker threads."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOG_DIR / f"bulk_config_{stamp}.log"
    suffix = 1
    while log_path.exists():          # two runs in the same second must not share a log
        log_path = LOG_DIR / f"bulk_config_{stamp}_{suffix}.log"
        suffix += 1
    log_path.touch()

    selected = [r for r in plan["csv_rows"] if r["entry"]["included"]]
    job_rows = []
    for r in selected:
        e = r["entry"]
        job_rows.append({"n": r["n"], "ident": e["ident"], "label": e["label"],
                         "status": "skipped" if e["error"] else "pending",
                         "message": e["error"] or ""})
    skipped = sum(1 for r in job_rows if r["status"] == "skipped")
    with _job_lock:
        _job.clear()
        _job.update({
            "id": uuid.uuid4().hex[:12], "state": "running",
            "label": label_text, "threads": THREADS,
            "replace": plan["replace"],
            "total": len(job_rows), "processed": skipped, "success": 0,
            "failed": 0, "skipped": skipped, "canceled": 0, "cancel": False,
            "error": None, "started_at": time.time(), "finished_at": None,
            "log_name": log_path.name, "rows": job_rows, "log": [],
        })
    todo = [r for r in selected if not r["entry"]["error"]]
    by_n = {r["n"]: r for r in selected}

    def run():
        try:
            write_log(log_path, "=" * 72)
            write_log(log_path, f"Bulk Config — {label_text}")
            write_log(log_path, f"Router identifier: {plan['id_type']} "
                                f"(column '{plan['id_column']}') | empty cells: "
                                f"{plan['empty_mode']} | threads: {THREADS}")
            if plan["replace"]:
                write_log(log_path, "Method: PUT configuration_managers — "
                                    "REPLACE MODE. Each router's whole "
                                    "individual config is overwritten with "
                                    "the template; settings it leaves out "
                                    "are reset.")
            else:
                write_log(log_path, "Method: PATCH configuration_managers "
                                    "(only the template's settings are sent)")
            write_log(log_path, "Placeholders: " + (", ".join(
                p["column"] + (f"|{p['filter']}" if p["filter"] else "")
                for p in plan["placeholders"]) or "(none)"))
            write_log(log_path, "Template (secrets redacted): "
                      + _compact(bl.redact(plan["template"])))
            write_log(log_path, f"Rows: {len(job_rows)} selected, "
                                f"{len(todo)} to push, {skipped} skipped "
                                f"with errors")
            for r in job_rows:
                if r["status"] == "skipped":
                    write_log(log_path, f"SKIPPED row {r['n']}: {r['message']}")
            write_log(log_path, "=" * 72)

            def work(n):
                row = by_n[n]
                if _cancel_requested():
                    _set_row(n, status="canceled",
                             message="Canceled before start")
                    _tally("canceled")
                    return
                _set_row(n, status="running", message="Working…")
                outcome, message = _push_row(v2, plan, row, log_path)
                _set_row(n, status=outcome, message=message)
                _tally(outcome)

            with ThreadPoolExecutor(max_workers=THREADS,
                                    thread_name_prefix="bulkcfg") as pool:
                list(pool.map(work, [r["n"] for r in todo]))

            with _job_lock:
                canceled = bool(_job.get("cancel"))
                counts = {k: _job[k] for k in
                          ("success", "failed", "skipped", "canceled", "total")}
            write_log(log_path, "-" * 72)
            write_log(log_path,
                      f"Run {'CANCELED' if canceled else 'complete'}: "
                      f"{counts['success']} succeeded, {counts['failed']} "
                      f"failed, {counts['skipped']} skipped, "
                      f"{counts['canceled']} canceled, of {counts['total']}.")
            write_log(log_path, "Success means NCM accepted the change. Each "
                                "router applies it on its next sync.")
            write_log(log_path, "=" * 72)
            with _job_lock:
                _job["state"] = "canceled" if canceled else "done"
                _job["finished_at"] = time.time()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            write_log(log_path, f"ERROR run aborted: {type(exc).__name__}: {exc}")
            with _job_lock:
                _job["state"] = "error"
                _job["error"] = str(exc)
                _job["finished_at"] = time.time()

    threading.Thread(target=run, daemon=True).start()
    return {"job_id": _job["id"], "total": len(job_rows), "skipped": skipped,
            "log_name": log_path.name}


# ---------------------------------------------------------------------------
# Web app
# ---------------------------------------------------------------------------

app = FastAPI(title="Bulk Config")
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _error(exc, code=400):
    return JSONResponse({"status": "error", "message": str(exc)},
                        status_code=code)


@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse(str(APP_DIR / "index.html"))


@app.get("/api/config")
async def get_config():
    return JSONResponse({"status": "ok", "threads": THREADS,
                         "features": FEATURES,
                         "credentials_ready": not _missing_keys(),
                         "id_types": list(bl.ID_TYPES),
                         "filters": list(bl.FILTERS)})


@app.post("/api/validate")
def validate(body: dict = Body(...)):
    """Check both editors and optionally render one row. No NCM calls."""
    try:
        plan = build_plan(body)
    except ValueError as exc:
        return _error(exc)
    preview = None
    want = body.get("preview_row")
    if want is not None and int(want) in plan["rendered"]:
        cfg = plan["rendered"][int(want)]
        preview = {"row": int(want), "config": cfg,
                   "text": json.dumps(cfg, indent=2)}
    ready = [r for r in plan["rows"] if not r["error"]]
    return JSONResponse({
        "status": "ok", "headers": plan["headers"],
        "csv_error": plan["csv_error"], "template_error": plan["template_error"],
        "placeholders": plan["placeholders"], "missing": plan["missing"],
        "bad_filters": plan["bad_filters"], "id_column": plan["id_column"],
        "blocking_error": plan_blocking_error(plan),
        "rows": plan["rows"], "ready_count": len(ready), "preview": preview,
    })


@app.post("/api/jobs/push")
def job_push(body: dict = Body(...)):
    if _job_busy():
        return JSONResponse({"status": "error", "message":
                             "A push is already running"}, status_code=409)
    try:
        plan = build_plan(body)
        problem = plan_blocking_error(plan)
        if problem:
            raise ValueError(problem)
        if not any(r["included"] and not r["error"] for r in plan["rows"]):
            raise ValueError("No rows are ready to push")
        v2 = _build_client()
        label = ("Retry failed routers" if body.get("only_idents")
                 else "Push config to routers")
        if plan["replace"]:
            label += " (REPLACE with PUT)"
        result = start_push(v2, plan, label)
        return JSONResponse(dict(result, status="ok"))
    except Exception as exc:  # noqa: BLE001
        return _error(exc)


@app.get("/api/jobs/status")
async def job_status():
    with _job_lock:
        if _job.get("state") in (None, "idle"):
            return JSONResponse({"status": "ok", "state": "idle"})
        snap = {k: v for k, v in _job.items() if k not in ("rows", "log")}
        snap["rows"] = [dict(r) for r in _job.get("rows", [])]
        snap["log_lines"] = len(_job.get("log", []))
    snap["status"] = "ok"
    return JSONResponse(snap)


@app.get("/api/jobs/log")
async def job_log(after: int = 0):
    with _job_lock:
        lines = _job.get("log", [])[max(after, 0):]
        nxt = len(_job.get("log", []))
    return JSONResponse({"status": "ok", "lines": lines, "next": nxt})


@app.post("/api/jobs/cancel")
async def job_cancel():
    with _job_lock:
        if _job.get("state") != "running":
            return JSONResponse({"status": "ok", "state": _job.get("state", "idle")})
        _job["cancel"] = True
        log_name = _job.get("log_name")
    write_log(LOG_DIR / log_name if log_name else None,
              "CANCEL requested — no further routers will be started")
    return JSONResponse({"status": "ok", "canceling": True})


@app.get("/api/logs")
async def list_logs():
    if not LOG_DIR.is_dir():
        return JSONResponse({"status": "ok", "logs": []})
    entries = [{"name": p.name, "size": p.stat().st_size,
                "modified": p.stat().st_mtime}
               for p in LOG_DIR.glob("bulk_config_*.log")]
    entries.sort(key=lambda e: e["modified"], reverse=True)
    return JSONResponse({"status": "ok", "logs": entries[:50]})


@app.get("/api/log")
async def get_log(name: str = ""):
    """Download a run log. Confined to this app's logs directory."""
    filename = os.path.basename(name or "")
    path = (LOG_DIR / filename).resolve() if filename else None
    if not path or LOG_DIR.resolve() not in path.parents or not path.is_file():
        return JSONResponse({"status": "error", "message": "Log not found"},
                            status_code=404)
    return FileResponse(str(path), media_type="text/plain", filename=filename)


# --- Saved credential profiles ---

@app.get("/api/profiles")
async def list_cred_profiles():
    profiles = _load_profiles()
    return JSONResponse({
        name: {k: (v[:4] + "…" if v and len(v) > 4 else "")
               for k, v in creds.items()}
        for name, creds in profiles.items()})


@app.post("/api/profiles")
async def save_cred_profile(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    creds = body.get("credentials", {})
    if not name:
        return JSONResponse({"error": "Profile name required"}, status_code=400)
    profiles = _load_profiles()
    if name in profiles and not body.get("overwrite"):
        return JSONResponse({"error": "exists",
                             "message": f"Profile '{name}' already exists"},
                            status_code=409)
    profiles[name] = {k: creds.get(k, "") for k in _KEYS}
    _save_profiles(profiles)
    return JSONResponse({"status": "ok", "name": name})


@app.post("/api/profiles/load")
async def load_cred_profile(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    profiles = _load_profiles()
    if name not in profiles:
        return JSONResponse({"error": f"Profile '{name}' not found"},
                            status_code=404)
    for key, val in profiles[name].items():
        if val:
            os.environ[key] = val
    return JSONResponse({"status": "ok", "name": name})


@app.delete("/api/profiles/{name}")
async def delete_cred_profile(name: str):
    profiles = _load_profiles()
    if name not in profiles:
        return JSONResponse({"error": f"Profile '{name}' not found"},
                            status_code=404)
    del profiles[name]
    _save_profiles(profiles)
    return JSONResponse({"status": "ok", "deleted": name})


@app.get("/api/profiles/current")
async def current_credentials():
    return JSONResponse({k: {"set": bool(os.environ.get(k, "")),
                             "value": os.environ.get(k, "")} for k in _KEYS})


@app.post("/api/credentials/apply")
async def apply_credentials(request: Request):
    body = await request.json()
    creds = body.get("credentials", {})
    for key in _KEYS:
        val = (creds.get(key) or "").strip()
        if val:
            os.environ[key] = val
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    missing = _missing_keys()
    if missing:
        print(f"WARNING: Missing environment variables: {', '.join(missing)}. "
              f"Use the Settings panel (gear icon) to configure credentials.")
    print("Bulk Config starting…")
    print(f"Open http://localhost:{PORT} in your browser")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="info")
