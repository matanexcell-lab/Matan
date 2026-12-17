import os
import json
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta
import pytz

from flask import Flask, jsonify, render_template, request, make_response
from sqlalchemy import Column, DateTime, Integer, String, Boolean, create_engine
from sqlalchemy.orm import declarative_base, scoped_session, sessionmaker

# ====================================================
# הגדרות בסיסיות
# ====================================================
TZ = pytz.timezone("Asia/Jerusalem")

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://matan_nb_user:Qzcukb3uonnqU3wgDxKyzkxeEaT83PJp@dpg-d40u1m7gi27c73d0oorg-a:5432/matan_nb"
)

# SQLAlchemy 2.1 עבר לדרייבר psycopg (גרסה 3) כברירת מחדל.
# מכריחים את psycopg2 שכבר מותקן אצלך
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg2://" + DATABASE_URL[len("postgresql://"):]

engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
Session = scoped_session(
    sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
)
Base = declarative_base()

ACTIVE = ("running", "paused", "pending")


@contextmanager
def session_scope():
    s = Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def now():
    return datetime.now(TZ)


def aware(dt):
    if dt is None:
        return None
    return TZ.localize(dt) if dt.tzinfo is None else dt


def hhmmss(total_seconds):
    total_seconds = max(0, int(total_seconds or 0))
    h = total_seconds // 3600
    m = (total_seconds % 3600) // 60
    s = total_seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def to_ms(dt):
    return int(dt.timestamp() * 1000) if dt else None


# ====================================================
# מודלים
# ====================================================
class Task(Base):
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    duration = Column(Integer, nullable=False)       # משך מקורי בשניות
    remaining = Column(Integer, nullable=False)      # כמה נשאר בשניות
    status = Column(String, nullable=False)          # pending/running/paused/done
    end_time = Column(DateTime(timezone=True))       # מתי תסתיים (כשב־running)
    position = Column(Integer, nullable=False, default=0)
    is_work = Column(Boolean, nullable=False, default=False)   # ✓ נספר לזמנים (שעת סיום)
    counts_pct = Column(Boolean, nullable=False, default=False)  # 🆕 ✓ נספר לאחוז הביצוע

    def live_remaining(self, now_ts=None):
        if self.status == "running" and self.end_time:
            now_ts = now_ts or now()
            return max(0, int((aware(self.end_time) - now_ts).total_seconds()))
        return int(self.remaining or 0)

    def to_dict(self):
        rem = self.live_remaining()
        return {
            "id": self.id,
            "name": self.name,
            "duration": int(self.duration),
            "remaining": int(rem),
            "remaining_hhmmss": hhmmss(rem),
            "status": self.status,
            "end_time_str": aware(self.end_time).astimezone(TZ).strftime("%H:%M:%S") if self.end_time else "-",
            "position": self.position,
            "is_work": self.is_work,
            "counts_pct": bool(self.counts_pct),
        }


# 🆕 טבלת הגדרות קטנה (key/value) – שומרת את שעת הסיום המתוכננת
class Meta(Base):
    __tablename__ = "meta"
    key = Column(String, primary_key=True)
    value = Column(String)


# 🆕 מטלות קבועות (הפסקה, אוכל...) – נשמרות במסד הנתונים וניתנות לעריכה
class FixedTask(Base):
    __tablename__ = "fixed_tasks"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    minutes = Column(Integer, nullable=False, default=15)
    icon = Column(String, nullable=False, default="📌")
    position = Column(Integer, nullable=False, default=0)

    def to_dict(self):
        return {"id": self.id, "name": self.name, "minutes": self.minutes,
                "icon": self.icon or "📌", "position": self.position}


Base.metadata.create_all(engine)


def _migrate():
    """🆕 מוסיף לטבלה הקיימת את העמודה counts_pct (פעם אחת). בהתחלה = כמו הסימון הקיים."""
    from sqlalchemy import inspect, text
    cols = [c["name"] for c in inspect(engine).get_columns("tasks")]
    if "counts_pct" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE tasks ADD COLUMN counts_pct BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text("UPDATE tasks SET counts_pct = is_work"))


_migrate()

DEFAULT_FIXED = [("הפסקה", 15, "☕"), ("התארגנות", 15, "🧹"), ("אוכל", 35, "🍽️")]


def get_meta(s, key):
    m = s.get(Meta, key)
    return m.value if m and m.value else None


def set_meta(s, key, value):
    m = s.get(Meta, key)
    if value is None:
        if m:
            s.delete(m)
            s.flush()
        return
    if m:
        m.value = str(value)
    else:
        s.add(Meta(key=key, value=str(value)))
    # שומר מיד, כדי שקריאה נוספת באותה פעולה תמצא את השורה ולא תנסה ליצור אותה שוב
    s.flush()


def get_meta_dt(s, key):
    v = get_meta(s, key)
    return aware(datetime.fromisoformat(v)) if v else None


def set_meta_dt(s, key, dt):
    set_meta(s, key, dt.isoformat() if dt else None)


def get_meta_int(s, key):
    v = get_meta(s, key)
    try:
        return int(v) if v else 0
    except ValueError:
        return 0


# ---- 🆕 זמן ספייר ----
# spare_budget = כמה ספייר הגדרת (שניות)
# spare_used   = כמה ספייר כבר נוצל (שניות)
# spare_start  = מתי הופעל הספייר (אם הוא פועל עכשיו)
def spare_elapsed_live(s, now_ts):
    started = get_meta_dt(s, "spare_start")
    return max(0, int((now_ts - started).total_seconds())) if started else 0


def spare_remaining(s, now_ts):
    budget = get_meta_int(s, "spare_budget")
    used = get_meta_int(s, "spare_used") + spare_elapsed_live(s, now_ts)
    return max(0, budget - used)


def spare_stop(s, resume):
    """
    עוצר את הספייר (אם פועל) ורושם כמה נוצל.
    resume=True → ממשיך את המשימה שהושהתה כשהספייר הופעל.
    """
    started = get_meta_dt(s, "spare_start")
    if not started:
        return
    now_ts = now()
    set_meta(s, "spare_used", get_meta_int(s, "spare_used") + spare_elapsed_live(s, now_ts))
    set_meta(s, "spare_start", None)

    tid = get_meta_int(s, "spare_task_id")
    set_meta(s, "spare_task_id", None)
    if resume and tid:
        running = s.query(Task).filter(Task.status == "running").first()
        t = s.get(Task, tid)
        if t and not running and t.status == "paused":
            t.status = "running"
            t.end_time = now_ts + timedelta(seconds=t.remaining)


def refill_spare(s):
    """סשן חדש: הספייר חוזר להיות מלא (ההגדרה נשמרת)."""
    for k in ("spare_start", "spare_task_id", "spare_used"):
        set_meta(s, k, None)


def clear_plan(s):
    set_meta_dt(s, "planned_end", None)
    set_meta_dt(s, "last_done_at", None)


def counted_tasks(tasks):
    """
    🆕 המשימות שנספרות לשעת הסיום: רק המסומנות ב"עבודה".
    אם אף משימה לא מסומנת – כולן נספרות.
    """
    marked = [t for t in tasks if t.is_work]
    return marked if marked else tasks


def total_active_remaining(tasks, now_ts):
    return sum(t.live_remaining(now_ts) for t in counted_tasks(tasks) if t.status in ACTIVE)


def counted_total(s, now_ts):
    s.flush()
    return total_active_remaining(s.query(Task).all(), now_ts)


def shift_planned(s, before, now_ts):
    """שינוי תכנון (הוספה/מחיקה/סימון/עריכה) מזיז את היעד – לא נחשב חריגה"""
    planned = get_meta_dt(s, "planned_end")
    if planned:
        after = counted_total(s, now_ts)
        set_meta_dt(s, "planned_end", planned + timedelta(seconds=after - before))


# ====================================================
# אפליקציית Flask
# ====================================================
app = Flask(__name__)


def recompute_chain():
    """
    מעדכן משימות שרצות. משימה שהסתיימה → done, והבאה מתחילה
    בדיוק מרגע הסיום (גם אם האתר היה סגור באותו זמן).
    """
    with session_scope() as s:
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()
        now_ts = now()

        for i, t in enumerate(tasks):
            if t.status == "running" and t.end_time:
                end = aware(t.end_time)
                if end <= now_ts:
                    t.status = "done"
                    t.remaining = 0
                    t.end_time = None
                    set_meta_dt(s, "last_done_at", end)

                    for j in range(i + 1, len(tasks)):
                        nxt = tasks[j]
                        if nxt.status == "pending":
                            nxt.status = "running"
                            nxt.end_time = end + timedelta(seconds=nxt.remaining)
                            break
                else:
                    t.remaining = int((end - now_ts).total_seconds())


def work_total_seconds():
    with session_scope() as s:
        items = s.query(Task).filter(Task.is_work == True).all()
        return sum(int(x.duration or 0) for x in items)


# ====================================================
# ROUTES
# ====================================================
@app.route("/")
def index():
    return render_template("index.html")


def current_overrun_seconds(s, now_ts):
    """
    כמה אני חורג כרגע (שניות): שעת סיום צפויה פחות שעת סיום מתוכננת.
    חיובי = חריגה, שלילי = מקדים. None = אין סשן פעיל (לא נקבע יעד).
    """
    planned = get_meta_dt(s, "planned_end")
    if not planned:
        return None
    tasks = s.query(Task).all()
    any_active = any(t.status in ACTIVE for t in tasks)
    if any_active or get_meta_dt(s, "spare_start"):
        projected = now_ts + timedelta(seconds=total_active_remaining(tasks, now_ts)
                                       + spare_remaining(s, now_ts))
    else:
        projected = get_meta_dt(s, "last_done_at")
        if not projected:
            return None
    return int((projected - planned).total_seconds())


@app.route("/state")
def state():
    recompute_chain()
    with session_scope() as s:
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()
        payload = [t.to_dict() for t in tasks]
        now_ts = now()

        planned = get_meta_dt(s, "planned_end")
        any_running = any(t.status == "running" for t in tasks)
        any_active = any(t.status in ACTIVE for t in tasks)

        spare_left = spare_remaining(s, now_ts)
        spare_start = get_meta_dt(s, "spare_start")

        if any_active or spare_start:
            # הספייר שנשאר נכלל בשעת הסיום
            projected = now_ts + timedelta(seconds=total_active_remaining(tasks, now_ts) + spare_left)
            # כשאין משימה רצה (השהיה / ספייר פעיל) – החישוב מתעדכן עם השעון
            projected_live = not any_running
        else:
            projected = get_meta_dt(s, "last_done_at")
            projected_live = False

        # 🆕 התקדמות: כמה זמן כבר בוצע מתוך המשימות המסומנות ב־✓ אחוזים
        # (אם אף משימה לא מסומנת לאחוזים – כולן נספרות)
        prog_tasks = [t for t in tasks if t.counts_pct] or tasks
        progress_total = sum(int(t.duration or 0) for t in prog_tasks)
        progress_done = sum(max(0, int(t.duration or 0) - t.live_remaining(now_ts)) for t in prog_tasks)

        spare = {
            "progress_total_seconds": progress_total,
            "progress_done_seconds": progress_done,
            "counted_only_marked": any(t.counts_pct for t in tasks),
            "spare_budget_seconds": get_meta_int(s, "spare_budget"),
            "spare_used_seconds": get_meta_int(s, "spare_used"),
            "spare_active": spare_start is not None,
            "spare_start_ms": to_ms(spare_start),
        }

    ws = work_total_seconds()
    return jsonify({
        "ok": True,
        "tasks": payload,
        "work_total_seconds": ws,
        "work_total_hhmmss": hhmmss(ws),
        "now": now_ts.strftime("%H:%M:%S %d.%m.%Y"),
        "server_now_ms": to_ms(now_ts),
        "planned_end_ms": to_ms(planned),
        "projected_end_ms": to_ms(projected),
        "projected_is_live": projected_live,
        **spare,
        "sheet_status": SHEET_STATUS,
    })


# 🆕 הגדרת זמן ספייר (בדקות)
@app.route("/spare/set", methods=["POST"])
def spare_set():
    data = request.json or {}
    try:
        new_budget = max(0, int(float(data.get("minutes", 0)) * 60))
    except Exception:
        return jsonify({"ok": False, "error": "invalid minutes"}), 400
    with session_scope() as s:
        old_budget = get_meta_int(s, "spare_budget")
        set_meta(s, "spare_budget", new_budget)
        # שינוי הספייר הוא תכנון, לא חריגה → מזיז את היעד
        planned = get_meta_dt(s, "planned_end")
        if planned:
            set_meta_dt(s, "planned_end", planned + timedelta(seconds=new_budget - old_budget))
    return jsonify({"ok": True})


# 🆕 הפעלת ספייר: משהה את המשימה הרצה, הספייר מתחיל לרדת
@app.route("/spare/start", methods=["POST"])
def spare_start_route():
    with session_scope() as s:
        if get_meta_dt(s, "spare_start"):
            return jsonify({"ok": True})
        t = s.query(Task).filter(Task.status == "running").first()
        if t:
            t.remaining = t.live_remaining()
            t.end_time = None
            t.status = "paused"
            set_meta(s, "spare_task_id", t.id)
        set_meta_dt(s, "spare_start", now())
    return jsonify({"ok": True})


# 🆕 עצירת ספייר: שומר כמה נוצל וממשיך את המשימה
@app.route("/spare/stop", methods=["POST"])
def spare_stop_route():
    with session_scope() as s:
        spare_stop(s, resume=True)
    return jsonify({"ok": True})


# 🆕 מילוי הספייר מחדש (בלי לשנות את היעד)
@app.route("/spare/refill", methods=["POST"])
def spare_refill_route():
    with session_scope() as s:
        spare_stop(s, resume=True)
        set_meta(s, "spare_used", None)
    return jsonify({"ok": True})


@app.route("/add", methods=["POST"])
def add():
    data = request.json or {}
    name = (data.get("name") or "משימה חדשה").strip()
    h = int(data.get("hours", 0))
    m = int(data.get("minutes", 0))
    ssec = int(data.get("seconds", 0))
    dur = max(0, h * 3600 + m * 60 + ssec)

    insert_pos = data.get("insert_position", None)
    with session_scope() as s:
        now_ts = now()
        before = counted_total(s, now_ts)
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()

        if insert_pos is None:
            insert_pos = len(tasks) + 1
        try:
            insert_pos = int(insert_pos)
        except Exception:
            insert_pos = len(tasks) + 1

        if insert_pos <= 0 or insert_pos > len(tasks) + 1:
            pos = len(tasks)
            s.add(Task(name=name, duration=dur, remaining=dur, status="pending", position=pos))
        else:
            idx_new = insert_pos - 1
            for t in tasks:
                if t.position >= idx_new:
                    t.position += 1
            s.add(Task(name=name, duration=dur, remaining=dur,
                       status="pending", position=idx_new))

        # משימה חדשה = תכנון חדש, לא חריגה → מזיז את היעד (רק אם היא נספרת)
        shift_planned(s, before, now_ts)
    return jsonify({"ok": True})


@app.route("/start/<int:tid>", methods=["POST"])
def start(tid):
    with session_scope() as s:
        running_exists = s.query(Task).filter(Task.status == "running").first()
        if running_exists:
            return jsonify({"ok": False, "error": "already running"}), 400

        t = s.get(Task, tid)
        if t and t.status in ("pending", "paused"):
            # 🆕 לחיצה על "התחל" בזמן חריגה – סוגרת את החריגה
            spare_stop(s, resume=False)
            now_ts = now()
            t.status = "running"
            t.end_time = now_ts + timedelta(seconds=t.remaining)

            # 🆕 הלחיצה הראשונה על "התחל" קובעת את שעת הסיום המתוכננת
            if get_meta_dt(s, "planned_end") is None:
                tasks = s.query(Task).all()
                total = total_active_remaining(tasks, now_ts) + spare_remaining(s, now_ts)
                set_meta_dt(s, "planned_end", now_ts + timedelta(seconds=total))

    return jsonify({"ok": True})


@app.route("/pause/<int:tid>", methods=["POST"])
def pause(tid):
    with session_scope() as s:
        t = s.get(Task, tid)
        if t and t.status == "running" and t.end_time:
            t.remaining = t.live_remaining()
            t.end_time = None
            t.status = "paused"
    return jsonify({"ok": True})


@app.route("/reset/<int:tid>", methods=["POST"])
def reset(tid):
    with session_scope() as s:
        t = s.get(Task, tid)
        if t:
            t.remaining = t.duration
            if t.status == "running":
                t.status = "pending"
                t.end_time = None
    return jsonify({"ok": True})


@app.route("/set_pending/<int:tid>", methods=["POST"])
def set_pending(tid):
    with session_scope() as s:
        t = s.get(Task, tid)
        if t:
            if t.status == "running":
                t.remaining = t.live_remaining()
            t.status = "pending"
            t.end_time = None
    return jsonify({"ok": True})


@app.route("/skip/<int:tid>", methods=["POST"])
def skip(tid):
    with session_scope() as s:
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()
        now_ts = now()

        idx = None
        for i, t in enumerate(tasks):
            if t.id == tid:
                t.status = "done"
                t.remaining = 0
                t.end_time = None
                idx = i
                set_meta_dt(s, "last_done_at", now_ts)
                break

        if idx is not None:
            for j in range(idx + 1, len(tasks)):
                nxt = tasks[j]
                if nxt.status == "pending":
                    nxt.status = "running"
                    nxt.end_time = now_ts + timedelta(seconds=nxt.remaining)
                    break

    return jsonify({"ok": True})


@app.route("/done/<int:tid>", methods=["POST"])
def mark_done(tid):
    with session_scope() as s:
        t = s.get(Task, tid)
        if t:
            t.status = "done"
            t.remaining = 0
            t.end_time = None
            set_meta_dt(s, "last_done_at", now())
    return jsonify({"ok": True})


@app.route("/update/<int:tid>", methods=["POST"])
def update_task(tid):
    data = request.json or {}
    with session_scope() as s:
        t = s.get(Task, tid)
        if not t:
            return jsonify({"ok": False, "error": "not found"}), 404

        if t.status == "running":
            return jsonify({"ok": False, "error": "cannot edit running task"}), 400

        name = data.get("name", None)
        if name is not None:
            name = name.strip()
            if name:
                t.name = name

        if any(k in data for k in ("hours", "minutes", "seconds")):
            h = int(data.get("hours", 0))
            m = int(data.get("minutes", 0))
            ssec = int(data.get("seconds", 0))
            dur = max(0, h * 3600 + m * 60 + ssec)
            t.duration = dur
            set_meta(s, f"ext_{t.id}", None)  # זמן חדש שנקבע ידנית = הבסיס החדש
            t.remaining = dur
            t.end_time = None

    return jsonify({"ok": True})


@app.route("/extend/<int:tid>", methods=["POST"])
def extend_task(tid):
    data = request.json or {}
    extra = int(data.get("hours", 0)) * 3600 + int(data.get("minutes", 0)) * 60 + int(data.get("seconds", 0))
    if extra <= 0:
        return jsonify({"ok": False, "error": "extra must be > 0"}), 400

    with session_scope() as s:
        t = s.get(Task, tid)
        if not t:
            return jsonify({"ok": False, "error": "not found"}), 404

        t.duration += extra
        # 🆕 זוכרים כמה הוארך היום, כדי שהאיפוס ב־04:00 יחזיר לזמן המקורי
        set_meta(s, f"ext_{t.id}", get_meta_int(s, f"ext_{t.id}") + extra)
        if t.status == "running" and t.end_time:
            t.remaining = t.live_remaining() + extra
            t.end_time = aware(t.end_time) + timedelta(seconds=extra)
        else:
            t.remaining += extra
        # הארכה לא משנה את היעד → נספרת כחריגה

    return jsonify({"ok": True})


@app.route("/reorder_single", methods=["POST"])
def reorder_single():
    data = request.json or {}
    task_id = data.get("task_id")
    try:
        new_pos = int(data.get("new_position", 0))
    except Exception:
        return jsonify({"ok": False, "error": "invalid new_position"}), 400

    if not task_id:
        return jsonify({"ok": False, "error": "no task_id"}), 400

    with session_scope() as s:
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()
        ids = [t.id for t in tasks]
        if task_id not in ids:
            return jsonify({"ok": False, "error": "task not found"}), 404

        old_idx = ids.index(task_id)
        new_idx = max(0, min(new_pos - 1, len(ids) - 1))
        ids.insert(new_idx, ids.pop(old_idx))

        for idx, tid in enumerate(ids):
            obj = s.get(Task, tid)
            if obj and obj.position != idx:
                obj.position = idx

    return jsonify({"ok": True})


@app.route("/workflag/<int:tid>", methods=["POST"])
def workflag(tid):
    data = request.json or {}
    val = bool(data.get("is_work", False))
    with session_scope() as s:
        t = s.get(Task, tid)
        if t:
            now_ts = now()
            before = counted_total(s, now_ts)
            t.is_work = val
            # סימון/ביטול סימון משנה מה נספר → מזיז את היעד בהתאם
            shift_planned(s, before, now_ts)
    return jsonify({"ok": True})


# 🆕 ✓ אחוזים – משפיע רק על אחוז הביצוע, לא על שעת הסיום
@app.route("/pctflag/<int:tid>", methods=["POST"])
def pctflag(tid):
    data = request.json or {}
    with session_scope() as s:
        t = s.get(Task, tid)
        if t:
            t.counts_pct = bool(data.get("counts_pct", False))
    return jsonify({"ok": True})


@app.route("/export")
def export():
    with session_scope() as s:
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()
        payload = [t.to_dict() for t in tasks]
    raw = json.dumps({"tasks": payload}, ensure_ascii=False, indent=2)
    resp = make_response(raw)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = "attachment; filename=tasks_export.json"
    return resp


@app.route("/import", methods=["POST"])
def import_tasks():
    data = request.json or {}
    items = data.get("tasks", [])
    with session_scope() as s:
        s.query(Task).delete()
        clear_plan(s)
        refill_spare(s)
        for i, t in enumerate(items):
            duration = int(t.get("duration", 0))
            status = t.get("status", "pending")
            if status == "running":
                status = "pending"
            s.add(Task(
                name=t.get("name", "משימה"),
                duration=duration,
                remaining=duration,
                status=status,
                position=i,
                is_work=bool(t.get("is_work", False)),
                counts_pct=bool(t.get("counts_pct", t.get("is_work", False)))
            ))
    return jsonify({"ok": True})


@app.route("/set_all_pending", methods=["POST"])
def set_all_pending():
    with session_scope() as s:
        tasks = s.query(Task).order_by(Task.position.asc(), Task.id.asc()).all()
        for t in tasks:
            t.status = "pending"
            t.end_time = None
        clear_plan(s)  # 🆕 סשן חדש → יעד חדש בלחיצה הבאה על "התחל"
        refill_spare(s)  # והספייר מתמלא מחדש
    return jsonify({"ok": True})


# 🆕 קביעת יעד מחדש
@app.route("/reset_plan", methods=["POST"])
def reset_plan():
    """
    אם משימה רצה – היעד החדש = שעת הסיום הצפויה עכשיו.
    אחרת – היעד יימחק וייקבע בלחיצה הבאה על "התחל".
    """
    with session_scope() as s:
        tasks = s.query(Task).all()
        clear_plan(s)
        if any(t.status == "running" for t in tasks):
            now_ts = now()
            total = total_active_remaining(tasks, now_ts) + spare_remaining(s, now_ts)
            set_meta_dt(s, "planned_end", now_ts + timedelta(seconds=total))
    return jsonify({"ok": True})


@app.route("/delete/<int:tid>", methods=["POST"])
def delete_task(tid):
    with session_scope() as s:
        t = s.get(Task, tid)
        if not t:
            return jsonify({"ok": False, "error": "not found"}), 404

        now_ts = now()
        before = counted_total(s, now_ts)
        set_meta(s, f"ext_{t.id}", None)
        old_pos = t.position
        s.delete(t)
        # מחיקת משימה שעוד לא בוצעה מקדימה את היעד (לא נחשב "הקדמה")
        shift_planned(s, before, now_ts)

        others = (
            s.query(Task)
            .filter(Task.position > old_pos)
            .order_by(Task.position.asc())
            .all()
        )
        for o in others:
            o.position -= 1

    return jsonify({"ok": True})

# ====================================================
# 🆕 מטלות קבועות – הוספה / עריכה / מחיקה
# ====================================================
def _seed_fixed(s):
    """בפעם הראשונה – יוצר את שלוש המטלות שהיו קבועות בקוד"""
    if get_meta(s, "fixed_seeded"):
        return
    if s.query(FixedTask).count() == 0:
        for i, (n, m, ic) in enumerate(DEFAULT_FIXED):
            s.add(FixedTask(name=n, minutes=m, icon=ic, position=i))
    set_meta(s, "fixed_seeded", "1")


def _parse_fixed(data):
    name = (data.get("name") or "").strip()
    try:
        minutes = max(1, int(float(data.get("minutes", 0))))
    except Exception:
        minutes = 0
    icon = (data.get("icon") or "").strip()[:4] or "📌"
    return name, minutes, icon


@app.route("/fixed")
def fixed_list():
    with session_scope() as s:
        _seed_fixed(s)
        items = s.query(FixedTask).order_by(FixedTask.position.asc(), FixedTask.id.asc()).all()
        return jsonify({"ok": True, "items": [f.to_dict() for f in items]})


@app.route("/fixed/add", methods=["POST"])
def fixed_add():
    name, minutes, icon = _parse_fixed(request.json or {})
    if not name or not minutes:
        return jsonify({"ok": False, "error": "צריך שם וזמן"}), 400
    with session_scope() as s:
        _seed_fixed(s)
        last = s.query(FixedTask).order_by(FixedTask.position.desc()).first()
        s.add(FixedTask(name=name, minutes=minutes, icon=icon,
                        position=(last.position + 1) if last else 0))
    return jsonify({"ok": True})


@app.route("/fixed/update/<int:fid>", methods=["POST"])
def fixed_update(fid):
    name, minutes, icon = _parse_fixed(request.json or {})
    if not name or not minutes:
        return jsonify({"ok": False, "error": "צריך שם וזמן"}), 400
    with session_scope() as s:
        f = s.get(FixedTask, fid)
        if not f:
            return jsonify({"ok": False, "error": "not found"}), 404
        f.name, f.minutes, f.icon = name, minutes, icon
    return jsonify({"ok": True})


@app.route("/fixed/delete/<int:fid>", methods=["POST"])
def fixed_delete(fid):
    with session_scope() as s:
        f = s.get(FixedTask, fid)
        if f:
            s.delete(f)
    return jsonify({"ok": True})


# ====================================================
# 🆕 סנכרון חריגה ל־Google Sheets – פעם בשעה
# ====================================================
# משתני סביבה ב־Render:
#   GOOGLE_CREDENTIALS_JSON = כל התוכן של קובץ ה־JSON של ה־service account
#   SHEET_ID  (לא חובה)     = מזהה הגיליון
#   SHEET_GID (לא חובה)     = מזהה הלשונית (gid מהקישור)
SHEET_ID = os.getenv("SHEET_ID", "1U6hD4elzqIOpVgyP-7eLrDXS6t_xPPhvoILomFuJW5g")
SHEET_GID = int(os.getenv("SHEET_GID", "9640767"))
DATE_ROW = 3        # שורת התאריכים
HOUR_COL = 1        # עמודה A – טווחי השעות

SHEET_STATUS = {"enabled": False, "last_ok": None, "last_error": None}
_ws_cache = {"ws": None}


def _get_worksheet():
    if _ws_cache["ws"] is not None:
        return _ws_cache["ws"]
    import gspread
    raw = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if raw:
        gc = gspread.service_account_from_dict(json.loads(raw))
    elif os.path.exists("service_account.json"):
        gc = gspread.service_account(filename="service_account.json")
    else:
        return None
    ws = gc.open_by_key(SHEET_ID).get_worksheet_by_id(SHEET_GID)
    _ws_cache["ws"] = ws
    return ws


def _norm_date(text):
    """'26/11/2026' / '26.11.2026' / '2026-11-26' → date, אחרת None"""
    text = (text or "").strip()
    for fmt in ("%d/%m/%Y", "%d.%m.%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _find_cell(ws, day, hour):
    """מוצא את התא: עמודה לפי התאריך בשורה 3, שורה לפי השעה בעמודה A"""
    col = None
    for i, v in enumerate(ws.row_values(DATE_ROW), start=1):
        if _norm_date(v) == day:
            col = i
            break
    row = None
    prefix = f"{hour:02d}:00"
    for i, v in enumerate(ws.col_values(HOUR_COL), start=1):
        v = (v or "").strip()
        if v.startswith(prefix) or v.startswith(f"{hour}:00"):
            row = i
            break
    return row, col


NOT_STARTED_TEXT = "טרם התחיל"


def write_overrun_to_sheet(slot_start, overrun_seconds):
    """
    כותב את החריגה (בדקות, שלילי = מקדים) לתא של השעה slot_start.
    למשל slot_start=09:00 → השורה '09:00-10:00' בעמודת התאריך של היום.
    overrun_seconds=None → כותב "טרם התחיל".
    """
    ws = _get_worksheet()
    if ws is None:
        SHEET_STATUS["enabled"] = False
        return False, "לא הוגדר GOOGLE_CREDENTIALS_JSON"
    SHEET_STATUS["enabled"] = True
    row, col = _find_cell(ws, slot_start.date(), slot_start.hour)
    if not col:
        return False, f"לא נמצא התאריך {slot_start:%d/%m/%Y} בשורה {DATE_ROW}"
    if not row:
        # שעה שאין לה שורה בגיליון (למשל לילה) – פשוט מדלגים
        return True, f"{slot_start:%H}:00 – אין שורה בגיליון, דילגתי"
    if overrun_seconds is None:
        ws.update_cell(row, col, NOT_STARTED_TEXT)
        return True, f"{slot_start:%H}:00 → {NOT_STARTED_TEXT}"
    minutes = round(overrun_seconds / 60)
    ws.update_cell(row, col, minutes)
    return True, f"{slot_start:%H}:00 → {minutes} דק'"


def _sync_slot(slot_start, force=False):
    """כותב לשעה slot_start (אם עוד לא נכתבה). מחזיר הודעה."""
    slot_key = slot_start.strftime("%Y-%m-%d %H")
    with session_scope() as s:
        if not force and get_meta(s, "sheet_last_slot") == slot_key:
            return None
        started_today = get_meta_dt(s, "planned_end") is not None
        ov = current_overrun_seconds(s, now()) if started_today else None
        # הסשן כבר הסתיים לפני שהשעה הזו התחילה → משאירים ריק
        any_active = s.query(Task).filter(Task.status.in_(ACTIVE)).first() is not None
        last_done = get_meta_dt(s, "last_done_at")
        finished_before = (started_today and not any_active and not get_meta_dt(s, "spare_start")
                           and last_done and last_done < slot_start)
        if finished_before or (started_today and ov is None):
            set_meta(s, "sheet_last_slot", slot_key)
            return "הסשן הסתיים – לא נכתב"
        # לא לחצת "התחל" היום → ov=None → נרשם "טרם התחיל"
    try:
        ok, msg = write_overrun_to_sheet(slot_start, ov)
    except Exception as e:
        _ws_cache["ws"] = None
        ok, msg = False, f"{type(e).__name__}: {e}"
        traceback.print_exc()
    if ok:
        with session_scope() as s:
            set_meta(s, "sheet_last_slot", slot_key)  # רק אחרי הצלחה; אחרת ננסה שוב
        SHEET_STATUS["last_ok"] = f"{now():%H:%M} · {msg}"
        SHEET_STATUS["last_error"] = None
    else:
        SHEET_STATUS["last_error"] = msg
        print("[sheet sync]", msg, flush=True)
    return msg


# ---- 🆕 איפוס יומי ב־04:00 ----
DAY_START_HOUR = 4


def daily_reset(s):
    """יום חדש: כל המשימות חוזרות ל־pending עם הזמן המלא, היעד נמחק והספייר מתמלא."""
    spare_stop(s, resume=False)
    for t in s.query(Task).all():
        ext = get_meta_int(s, f"ext_{t.id}")
        if ext:
            t.duration = max(0, t.duration - ext)  # מבטל את ההארכות של אתמול
            set_meta(s, f"ext_{t.id}", None)
        t.status = "pending"
        t.remaining = t.duration
        t.end_time = None
    clear_plan(s)
    refill_spare(s)


def maybe_daily_reset():
    n = now()
    if n.hour < DAY_START_HOUR:
        return
    today = n.strftime("%Y-%m-%d")
    with session_scope() as s:
        last = get_meta(s, "last_daily_reset")
        if last is None:
            # הפעלה ראשונה – לא מאפסים באמצע היום, רק מתחילים לספור
            set_meta(s, "last_daily_reset", today)
        elif last != today:
            daily_reset(s)
            set_meta(s, "last_daily_reset", today)
            print("[daily reset]", today, flush=True)


def _sheet_loop():
    """
    רץ ברקע. בכל פעם שעוברת שעה עגולה (למשל 10:00) – כותב את החריגה
    של אותו רגע לשורה של השעה שהסתיימה (09:00-10:00).
    """
    while True:
        try:
            recompute_chain()
            n = now()
            # קודם רושמים את השעה שהסתיימה, ורק אחר כך האיפוס היומי
            if n.minute < 15:
                slot = (n - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
                _sync_slot(slot)
            maybe_daily_reset()
        except Exception:
            traceback.print_exc()
        time.sleep(30)


@app.route("/sheet/sync_now", methods=["POST"])
def sheet_sync_now():
    """בדיקה: כותב עכשיו את החריגה הנוכחית לשורה של השעה הנוכחית."""
    recompute_chain()
    slot = now().replace(minute=0, second=0, microsecond=0)
    msg = _sync_slot(slot, force=True)
    return jsonify({"ok": SHEET_STATUS["last_error"] is None, "message": msg,
                    "status": SHEET_STATUS})


if os.getenv("DISABLE_SHEET_SYNC") != "1":
    threading.Thread(target=_sheet_loop, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
