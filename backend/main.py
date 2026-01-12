from fastapi import FastAPI, UploadFile, File, Body
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

import zipfile
import io
import json
import uuid
from pathlib import Path
from datetime import datetime, date, time, timedelta
from collections import defaultdict

import pandas as pd


app = FastAPI(title="Pointage API", version="2.1")

# Helpful if later you use browser fetch / charts; doesn't hurt your current Django requests.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -----------------------------
# Storage (no DB): JSON files
# -----------------------------
DATA_DIR = Path(__file__).resolve().parent / "data"
DATA_DIR.mkdir(exist_ok=True)

SUMMARIES_DIR = DATA_DIR / "summaries"
SUMMARIES_DIR.mkdir(exist_ok=True)

DEFAULT_SETTINGS = {
    "work_start": "08:00",
    "work_end": "17:00",
    "late_cutoff": "08:15",
    "workdays": [0, 1, 2, 3, 4],      # Mon-Fri
    "weekend_days": [5, 6],           # Sat-Sun
    "overtime_threshold_daily_minutes": 480,  # 8h
}

def _load_json(filename: str, default):
    p = DATA_DIR / filename
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default

def _save_json(filename: str, obj):
    p = DATA_DIR / filename
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

def get_settings() -> dict:
    s = _load_json("settings.json", DEFAULT_SETTINGS.copy())
    for k, v in DEFAULT_SETTINGS.items():
        s.setdefault(k, v)
    return s

def parse_hhmm(s: str) -> time:
    h, m = s.strip().split(":")
    return time(int(h), int(m))

def month_bounds(month_yyyy_mm: str):
    y, m = map(int, month_yyyy_mm.split("-"))
    start = date(y, m, 1)
    if m == 12:
        end = date(y + 1, 1, 1) - timedelta(days=1)
    else:
        end = date(y, m + 1, 1) - timedelta(days=1)
    return start, end

def daterange(d1: date, d2: date):
    cur = d1
    while cur <= d2:
        yield cur
        cur += timedelta(days=1)

def is_holiday(d: date, holidays_list: list[dict]) -> bool:
    ds = d.isoformat()
    return any(h.get("date") == ds for h in holidays_list)

def is_leave_approved(emp_id: str, d: date, leaves_list: list[dict]) -> bool:
    """
    If there is an APPROVED leave/authorization covering that day.
    Per your rule: if there is an authorization/leave created by admin (approved),
    it excludes absence calculation for that day.
    """
    ds = d.isoformat()
    for lv in leaves_list:
        if str(lv.get("employee_id", "")).strip() != str(emp_id).strip():
            continue
        if lv.get("status") != "APPROVED":
            continue

        mode = (lv.get("mode") or "").upper()  # DAY / HALF_DAY / HOUR

        # DAY/HALF_DAY: start/end are YYYY-MM-DD
        if mode in ("DAY", "HALF_DAY"):
            start = lv.get("start")
            end = lv.get("end") or start
            if start and end and start <= ds <= end:
                return True

        # HOUR: start/end are ISO datetimes; any leave starting on that date counts as covered
        if mode == "HOUR":
            start_dt = lv.get("start", "")
            if isinstance(start_dt, str) and start_dt.startswith(ds):
                return True

    return False

def save_month_summaries(month_key: str, daily_rows: list[dict]):
    p = SUMMARIES_DIR / f"{month_key}.json"
    p.write_text(json.dumps(daily_rows, ensure_ascii=False, indent=2), encoding="utf-8")

def load_month_summaries(month_key: str) -> list[dict]:
    p = SUMMARIES_DIR / f"{month_key}.json"
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []

# -----------------------------
# CSV parsing (robust)
# -----------------------------
REQUIRED_COLS = [
    "Identifiant de la personne",
    "Nom",
    "Service",
    "Heure",
    "Point de vérification de présence",
]

HEADER_HINTS = ["Identifiant de la personne", "Nom", "Heure"]

def _preprocess_csv_bytes(raw: bytes) -> bytes:
    """
    Cleans messy CSV exports:
    - decodes with latin-1
    - removes leading metadata lines before the real header
    - strips trailing ';' junk on lines (common in some months)
    """
    text = raw.decode("latin-1", errors="ignore")
    lines = text.splitlines()

    header_idx = None
    for i, line in enumerate(lines):
        l = line.strip()
        if not l:
            continue
        if all(h.lower() in l.lower() for h in HEADER_HINTS):
            header_idx = i
            break

    if header_idx is None:
        cleaned = "\n".join(lines)
        return cleaned.encode("latin-1", errors="ignore")

    lines = lines[header_idx:]
    cleaned_lines = []
    for ln in lines:
        ln = ln.rstrip()
        while ln.endswith(";"):
            ln = ln[:-1]
        cleaned_lines.append(ln)

    cleaned = "\n".join(cleaned_lines)
    return cleaned.encode("latin-1", errors="ignore")

def read_csv_any_separator(content: bytes):
    last_error = None
    cleaned = _preprocess_csv_bytes(content)

    for sep in [";", ","]:
        try:
            df = pd.read_csv(
                io.BytesIO(cleaned),
                sep=sep,
                dtype=str,
                encoding="latin-1",
                engine="python",
            )
            df.columns = [str(c).strip() for c in df.columns]

            if len(df.columns) == 1:
                col0 = df.columns[0]
                if sep == ";" and "," in col0:
                    continue
                if sep == "," and ";" in col0:
                    continue

            return df, sep, None
        except Exception as e:
            last_error = str(e)

    return None, None, last_error

# -----------------------------
# Event detection & metrics
# -----------------------------
def parse_datetime(dt_str: str) -> datetime:
    s = str(dt_str).strip()
    for fmt in ["%d/%m/%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M"]:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    raise ValueError(f"Unsupported datetime format: {dt_str}")

def detect_event_type_from_text(text: str):
    s = str(text).lower()
    if "entrée" in s or "entree" in s or s.strip() == "in":
        return "IN"
    if "sortie" in s or s.strip() == "out":
        return "OUT"
    return None

def detect_event_type(pointage_str: str, etat_presence: str | None = None):
    t1 = detect_event_type_from_text(pointage_str)
    if t1 is not None:
        return t1
    if etat_presence is not None:
        t2 = detect_event_type_from_text(etat_presence)
        if t2 is not None:
            return t2
    return None

def compute_work_minutes(events: list[tuple[datetime, str]]) -> int:
    """
    Worked time = sum of IN -> next OUT pairs.
    """
    total = 0
    i = 0
    while i < len(events):
        dt, typ = events[i]
        if typ == "IN":
            j = i + 1
            while j < len(events) and events[j][1] != "OUT":
                j += 1
            if j < len(events):
                out_dt = events[j][0]
                if out_dt > dt:
                    total += int((out_dt - dt).total_seconds() / 60)
                i = j + 1
            else:
                break
        else:
            i += 1
    return total

def compute_pause_stats(events: list[tuple[datetime, str]]):
    """
    Pause = OUT -> IN
    """
    pause_minutes = 0
    pause_count = 0
    for i in range(len(events) - 1):
        dt1, t1 = events[i]
        dt2, t2 = events[i + 1]
        if t1 == "OUT" and t2 == "IN" and dt2 > dt1:
            pause_count += 1
            pause_minutes += int((dt2 - dt1).total_seconds() / 60)
    avg = round(pause_minutes / pause_count, 2) if pause_count else 0
    return pause_count, pause_minutes, avg

def compute_anomalies(events: list[tuple[datetime, str]]):
    anomalies = []
    if not events:
        return anomalies

    for i in range(len(events) - 1):
        if events[i][1] == events[i + 1][1]:
            anomalies.append({
                "type": "CONSECUTIVE_SAME_EVENT",
                "at": events[i + 1][0].isoformat(timespec="minutes"),
                "detail": f"{events[i][1]} then {events[i+1][1]}",
            })

    if events[0][1] == "OUT":
        anomalies.append({
            "type": "OUT_WITHOUT_IN",
            "at": events[0][0].isoformat(timespec="minutes"),
            "detail": "Day starts with OUT",
        })

    if events[-1][1] == "IN":
        anomalies.append({
            "type": "IN_WITHOUT_OUT",
            "at": events[-1][0].isoformat(timespec="minutes"),
            "detail": "Day ends with IN",
        })

    if len(events) % 2 != 0:
        anomalies.append({
            "type": "ODD_EVENT_COUNT",
            "at": events[-1][0].isoformat(timespec="minutes"),
            "detail": f"{len(events)} events",
        })

    return anomalies

def first_in_time(events: list[tuple[datetime, str]]):
    for dt, typ in events:
        if typ == "IN":
            return dt
    return None

def last_out_time(events: list[tuple[datetime, str]]):
    for dt, typ in reversed(events):
        if typ == "OUT":
            return dt
    return None

def compute_late_minutes(first_in: datetime | None, settings: dict) -> int:
    """
    Rule:
    - if first IN <= 08:15 => no late
    - if first IN > 08:15 => late from 08:00 (not 08:15)
    """
    if not first_in:
        return 0

    cutoff = parse_hhmm(settings["late_cutoff"])  # 08:15
    start = parse_hhmm(settings["work_start"])    # 08:00

    if first_in.time() <= cutoff:
        return 0

    ref = datetime.combine(first_in.date(), start)
    if first_in <= ref:
        return 0

    return int((first_in - ref).total_seconds() / 60)

def compute_overtime_minutes(worked_minutes: int, settings: dict) -> int:
    thr = int(settings.get("overtime_threshold_daily_minutes", 480))
    return max(0, worked_minutes - thr)

# -----------------------------
# Aggregation helpers
# -----------------------------
def aggregate_monthly_from_daily(daily_rows: list[dict], settings: dict):
    per_emp = defaultdict(lambda: {
        "worked_minutes": 0,
        "pause_minutes": 0,
        "pause_count": 0,
        "late_minutes": 0,
        "late_days": 0,
        "absences": 0,
        "anomalies_count": 0,
        "weekend_worked_days": 0,
        "holiday_worked_days": 0,
        "overtime_minutes": 0,
        "name": "Unknown",
        "service": "Unknown",
        "month": "",
    })

    month_key = None
    for r in daily_rows:
        month_key = (r.get("date") or "")[:7] or month_key

        emp_id = str(r.get("employee_id"))
        agg = per_emp[emp_id]
        agg["month"] = month_key or agg["month"]

        agg["name"] = r.get("name", agg["name"])
        agg["service"] = r.get("service", agg["service"])

        agg["worked_minutes"] += int(r.get("worked_minutes", 0))
        agg["pause_minutes"] += int(r.get("pause_minutes", 0))
        agg["pause_count"] += int(r.get("pause_count", 0))
        agg["overtime_minutes"] += int(r.get("overtime_minutes", 0))
        agg["anomalies_count"] += int(r.get("anomalies_count", 0))

        lm = int(r.get("late_minutes", 0))
        if lm > 0:
            agg["late_minutes"] += lm
            agg["late_days"] += 1

        if r.get("status") == "ABSENT":
            agg["absences"] += 1

        if r.get("is_weekend") and r.get("status") == "PRESENT":
            agg["weekend_worked_days"] += 1
        if r.get("is_holiday") and r.get("status") == "PRESENT":
            agg["holiday_worked_days"] += 1

    monthly_report = []
    for emp_id, agg in per_emp.items():
        pause_avg = round(agg["pause_minutes"] / agg["pause_count"], 2) if agg["pause_count"] else 0
        monthly_report.append({
            "employee_id": emp_id,
            "name": agg["name"],
            "service": agg["service"],
            "month": agg["month"],

            "worked_minutes": agg["worked_minutes"],
            "worked_hours": round(agg["worked_minutes"] / 60, 2),

            "pause_count": agg["pause_count"],
            "pause_minutes": agg["pause_minutes"],
            "pause_hours": round(agg["pause_minutes"] / 60, 2),
            "pause_avg_minutes": pause_avg,

            "late_days": agg["late_days"],
            "late_minutes": agg["late_minutes"],

            "absences": agg["absences"],

            "overtime_minutes": agg["overtime_minutes"],
            "overtime_hours": round(agg["overtime_minutes"] / 60, 2),

            "anomalies_count": agg["anomalies_count"],

            "weekend_worked_days": agg["weekend_worked_days"],
            "holiday_worked_days": agg["holiday_worked_days"],
        })

    monthly_report.sort(key=lambda x: (x["employee_id"], x["month"]))
    return monthly_report

def build_alerts(daily_rows: list[dict]):
    alerts = []
    for r in daily_rows:
        if r.get("status") == "ABSENT":
            alerts.append({"type": "ABSENCE", "employee_id": r["employee_id"], "date": r["date"]})
        if int(r.get("late_minutes", 0)) > 0:
            alerts.append({"type": "LATE", "employee_id": r["employee_id"], "date": r["date"], "minutes": r["late_minutes"]})
        if int(r.get("anomalies_count", 0)) > 0:
            alerts.append({"type": "ANOMALY", "employee_id": r["employee_id"], "date": r["date"], "count": r["anomalies_count"]})
    return alerts

# -----------------------------
# Endpoints
# -----------------------------
@app.get("/")
def root():
    return {"message": "FastAPI is running ✅"}

@app.get("/api/admin/settings")
def admin_get_settings():
    return {"settings": get_settings()}

@app.post("/api/admin/settings")
def admin_set_settings(payload: dict = Body(...)):
    s = get_settings()
    s.update(payload or {})
    _save_json("settings.json", s)
    return {"ok": True, "settings": s}

@app.get("/api/admin/employees")
def admin_list_employees():
    return {"employees": _load_json("employees.json", [])}

@app.post("/api/admin/employees")
def admin_upsert_employee(payload: dict = Body(...)):
    employees = _load_json("employees.json", [])
    emp_id = str(payload.get("employee_id", "")).strip()
    if not emp_id:
        return JSONResponse(status_code=400, content={"error": "employee_id_required"})

    found = False
    for e in employees:
        if str(e.get("employee_id", "")).strip() == emp_id:
            e.update(payload)
            found = True
            break
    if not found:
        payload.setdefault("active", True)
        employees.append(payload)

    _save_json("employees.json", employees)
    return {"ok": True, "employees": employees}

@app.get("/api/admin/leaves")
def admin_list_leaves():
    return {"leaves": _load_json("leaves.json", [])}

@app.post("/api/admin/leaves")
def admin_create_leave(payload: dict = Body(...)):
    """
    Admin creates leave/authorization directly => APPROVED by default (no request workflow).
    """
    leaves = _load_json("leaves.json", [])
    payload = payload or {}

    emp_id = str(payload.get("employee_id", "")).strip()
    if not emp_id:
        return JSONResponse(status_code=400, content={"error": "employee_id_required"})

    lv_type = str(payload.get("type", "")).strip()
    if not lv_type:
        return JSONResponse(status_code=400, content={"error": "type_required"})

    mode = str(payload.get("mode", "")).strip().upper()
    if mode not in ("DAY", "HALF_DAY", "HOUR"):
        return JSONResponse(status_code=400, content={"error": "mode_invalid"})

    start = str(payload.get("start", "")).strip()
    if not start:
        return JSONResponse(status_code=400, content={"error": "start_required"})

    payload["id"] = payload.get("id") or f"LV-{uuid.uuid4().hex[:10]}"
    payload["employee_id"] = emp_id
    payload["type"] = lv_type
    payload["mode"] = mode

    # Direct approval
    payload["status"] = "APPROVED"
    payload["created_at"] = datetime.now().isoformat(timespec="seconds")
    payload["validated_at"] = payload["created_at"]

    # end defaults
    if mode in ("DAY", "HALF_DAY"):
        payload["end"] = payload.get("end") or start

    leaves.append(payload)
    _save_json("leaves.json", leaves)
    return {"ok": True, "leave": payload}

@app.post("/api/admin/leaves/{leave_id}/delete")
def admin_delete_leave(leave_id: str):
    leaves = _load_json("leaves.json", [])
    before = len(leaves)
    leaves = [lv for lv in leaves if lv.get("id") != leave_id]
    if len(leaves) == before:
        return JSONResponse(status_code=404, content={"error": "leave_not_found"})
    _save_json("leaves.json", leaves)
    return {"ok": True}

@app.get("/api/admin/holidays")
def admin_list_holidays():
    return {"holidays": _load_json("holidays.json", [])}

@app.post("/api/admin/holidays")
def admin_add_holiday(payload: dict = Body(...)):
    holidays = _load_json("holidays.json", [])
    payload = payload or {}
    if not payload.get("date"):
        return JSONResponse(status_code=400, content={"error": "date_required"})
    holidays.append(payload)
    _save_json("holidays.json", holidays)
    return {"ok": True, "holidays": holidays}

@app.get("/api/debug/columns")
async def debug_columns(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".zip"):
        return JSONResponse(status_code=400, content={"error": "Please upload a .zip file"})

    zip_bytes = await file.read()

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid ZIP file"})

    csv_files = [n for n in zf.namelist() if n.lower().endswith(".csv")]
    if not csv_files:
        return {"error": "No CSV files found inside ZIP"}

    first_csv_name = csv_files[0]
    content = zf.read(first_csv_name)

    df, sep_used, err = read_csv_any_separator(content)
    if df is None:
        return {"error": f"Could not read CSV: {err}"}

    return {
        "first_csv_file": first_csv_name,
        "separator_used": sep_used,
        "columns_found": list(df.columns),
        "first_rows_preview": df.head(3).to_dict(orient="records"),
    }

@app.get("/api/reports/monthly")
def get_monthly_report(month: str):
    settings = get_settings()
    daily = load_month_summaries(month)
    monthly_report = aggregate_monthly_from_daily(daily, settings)
    alerts = build_alerts(daily)
    return {"month": month, "daily_report": daily, "monthly_report": monthly_report, "alerts": alerts}

@app.get("/api/reports/employee/{employee_id}")
def get_employee_report(employee_id: str, month: str):
    settings = get_settings()
    daily = load_month_summaries(month)
    rows = [r for r in daily if str(r.get("employee_id")) == str(employee_id)]
    rows.sort(key=lambda x: x["date"])
    monthly_report = aggregate_monthly_from_daily(rows, settings)
    return {
        "employee_id": employee_id,
        "month": month,
        "summary": monthly_report[0] if monthly_report else {},
        "days": rows,
    }

@app.get("/api/alerts")
def get_alerts(month: str):
    daily = load_month_summaries(month)
    return {"month": month, "alerts": build_alerts(daily)}

# -----------------------------
# MAIN import endpoint (same URL your Django uses)
# -----------------------------
@app.post("/api/attendance/upload-zip")
async def upload_zip(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".zip"):
        return JSONResponse(status_code=400, content={"error": "Please upload a .zip file"})

    zip_bytes = await file.read()

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid ZIP file"})

    settings = get_settings()
    leaves = _load_json("leaves.json", [])
    holidays = _load_json("holidays.json", [])
    employees_master = _load_json("employees.json", [])

    master_by_id = {str(e.get("employee_id")).strip(): e for e in employees_master if e.get("employee_id")}
    active_employee_ids = [eid for eid, e in master_by_id.items() if e.get("active", True)]

    duplicates_in_zip = 0
    invalid_rows = 0
    seen_rows = set()

    events_by_employee_day = defaultdict(list)
    employees_info = {}

    csv_files = [n for n in zf.namelist() if n.lower().endswith(".csv")]

    file_stats = []
    skipped_files = []

    for name in csv_files:
        content = zf.read(name)

        df, sep_used, err = read_csv_any_separator(content)
        if df is None:
            skipped_files.append({"file": name, "reason": f"read_csv_error: {err}"})
            continue

        if not all(col in df.columns for col in REQUIRED_COLS):
            skipped_files.append({
                "file": name,
                "reason": "missing_required_columns",
                "separator_used": sep_used,
                "columns_found": list(df.columns),
            })
            continue

        rows_count = len(df)
        events_count = 0

        etat_presence_exists = ("État de présence" in df.columns) or ("Etat de présence" in df.columns)
        etat_col = "État de présence" if "État de présence" in df.columns else "Etat de présence"

        for _, row in df.iterrows():
            try:
                emp_id = str(row["Identifiant de la personne"]).strip()
                emp_name = str(row["Nom"]).strip()
                emp_service = str(row["Service"]).strip()
                heure_str = str(row["Heure"]).strip()
                pointage_str = str(row["Point de vérification de présence"]).strip()
                etat_presence = str(row[etat_col]).strip() if etat_presence_exists else None

                event_type = detect_event_type(pointage_str, etat_presence)
                if event_type is None:
                    invalid_rows += 1
                    continue

                dt = parse_datetime(heure_str)
                day = dt.date()

                row_key = (emp_id, heure_str, event_type)
                if row_key in seen_rows:
                    duplicates_in_zip += 1
                    continue
                seen_rows.add(row_key)

                if emp_id not in employees_info:
                    employees_info[emp_id] = {"name": emp_name, "service": emp_service}

                events_by_employee_day[(emp_id, day)].append((dt, event_type))
                events_count += 1

            except Exception:
                invalid_rows += 1
                continue

        file_stats.append({
            "file": name,
            "separator_used": sep_used,
            "rows_in_file": rows_count,
            "valid_events_extracted": events_count,
        })

    daily_report = []
    months_touched = set()

    # Build daily rows for days with events
    for (emp_id, day), events in events_by_employee_day.items():
        events.sort(key=lambda x: x[0])

        worked_minutes = compute_work_minutes(events)
        pause_count, pause_minutes, pause_avg = compute_pause_stats(events)
        anomalies = compute_anomalies(events)

        fin = first_in_time(events)
        lout = last_out_time(events)
        late_minutes = compute_late_minutes(fin, settings)
        overtime_minutes = compute_overtime_minutes(worked_minutes, settings)

        holiday_flag = is_holiday(day, holidays)
        weekend_flag = (day.weekday() in settings["weekend_days"])
        leave_flag = is_leave_approved(emp_id, day, leaves)

        # status for days with events
        if leave_flag:
            status = "LEAVE"
        else:
            status = "PRESENT"

        month_key = day.strftime("%Y-%m")
        months_touched.add(month_key)

        # Prefer master employee info if exists
        m = master_by_id.get(emp_id)
        if m:
            name = m.get("name") or employees_info.get(emp_id, {}).get("name", "Unknown")
            service = m.get("department") or employees_info.get(emp_id, {}).get("service", "Unknown")
        else:
            info = employees_info.get(emp_id, {"name": "Unknown", "service": "Unknown"})
            name = info["name"]
            service = info["service"]

        daily_report.append({
            "employee_id": emp_id,
            "name": name,
            "service": service,
            "date": day.isoformat(),

            "worked_minutes": worked_minutes,
            "worked_hours": round(worked_minutes / 60, 2),

            "pause_count": pause_count,
            "pause_minutes": pause_minutes,
            "pause_hours": round(pause_minutes / 60, 2),
            "pause_avg_minutes": pause_avg,

            "first_in": fin.isoformat(timespec="minutes") if fin else None,
            "last_out": lout.isoformat(timespec="minutes") if lout else None,

            "late_minutes": late_minutes,

            "overtime_minutes": overtime_minutes,
            "overtime_hours": round(overtime_minutes / 60, 2),

            "anomalies_count": len(anomalies),
            "anomalies": anomalies,

            "is_weekend": weekend_flag,
            "is_holiday": holiday_flag,

            "status": status,
        })

    # Generate ABSENT / LEAVE rows for all active employees (if master list is present)
    # This is required to have real absence counts.
    if active_employee_ids and months_touched:
        existing_day_keys = {(r["employee_id"], r["date"]) for r in daily_report}

        for month_key in sorted(months_touched):
            start_d, end_d = month_bounds(month_key)

            for emp_id in active_employee_ids:
                for d in daterange(start_d, end_d):
                    ds = d.isoformat()

                    # Only workdays count for absence; holidays excluded
                    if d.weekday() not in settings["workdays"]:
                        continue
                    if is_holiday(d, holidays):
                        continue

                    # Leave excludes absence
                    if is_leave_approved(emp_id, d, leaves):
                        if (emp_id, ds) not in existing_day_keys:
                            e = master_by_id.get(emp_id, {})
                            daily_report.append({
                                "employee_id": emp_id,
                                "name": e.get("name", "Unknown"),
                                "service": e.get("department", "Unknown"),
                                "date": ds,
                                "worked_minutes": 0,
                                "worked_hours": 0.0,
                                "pause_count": 0,
                                "pause_minutes": 0,
                                "pause_hours": 0.0,
                                "pause_avg_minutes": 0,
                                "first_in": None,
                                "last_out": None,
                                "late_minutes": 0,
                                "overtime_minutes": 0,
                                "overtime_hours": 0.0,
                                "anomalies_count": 0,
                                "anomalies": [],
                                "is_weekend": False,
                                "is_holiday": False,
                                "status": "LEAVE",
                            })
                            existing_day_keys.add((emp_id, ds))
                        continue

                    # No events and no leave => ABSENT
                    if (emp_id, ds) not in existing_day_keys:
                        e = master_by_id.get(emp_id, {})
                        daily_report.append({
                            "employee_id": emp_id,
                            "name": e.get("name", "Unknown"),
                            "service": e.get("department", "Unknown"),
                            "date": ds,
                            "worked_minutes": 0,
                            "worked_hours": 0.0,
                            "pause_count": 0,
                            "pause_minutes": 0,
                            "pause_hours": 0.0,
                            "pause_avg_minutes": 0,
                            "first_in": None,
                            "last_out": None,
                            "late_minutes": 0,
                            "overtime_minutes": 0,
                            "overtime_hours": 0.0,
                            "anomalies_count": 0,
                            "anomalies": [],
                            "is_weekend": False,
                            "is_holiday": False,
                            "status": "ABSENT",
                        })
                        existing_day_keys.add((emp_id, ds))

    daily_report.sort(key=lambda x: (x["employee_id"], x["date"]))

    # Persist month summaries & build monthly report from daily
    monthly_report_all = []
    for month_key in sorted({r["date"][:7] for r in daily_report if r.get("date")}):
        month_daily = [r for r in daily_report if r["date"].startswith(month_key)]
        save_month_summaries(month_key, month_daily)
        monthly_report_all.extend(aggregate_monthly_from_daily(month_daily, settings))

    monthly_report_all.sort(key=lambda x: (x["employee_id"], x["month"]))

    alerts = build_alerts(daily_report)

    return {
        "files_found_in_zip": len(csv_files),
        "files_successfully_processed": len(file_stats),
        "files_skipped": len(skipped_files),
        "total_unique_events": len(seen_rows),
        "duplicates_in_zip": duplicates_in_zip,
        "invalid_rows": invalid_rows,
        "file_stats": file_stats,
        "skipped_files": skipped_files,

        "months_touched": sorted(list(months_touched)),

        "daily_report": daily_report,
        "monthly_report": monthly_report_all,
        "alerts": alerts,
    }
