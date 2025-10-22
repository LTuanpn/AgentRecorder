import json, threading
from flask import Flask, render_template, request, jsonify, send_file, Response, abort

from flask_socketio import SocketIO
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta

import os
import mimetypes

import threading, uuid, json, math, os
from pathlib import Path
from werkzeug.utils import secure_filename

app = Flask(__name__, template_folder="templates")
socketio = SocketIO(app, async_mode="gevent")
scheduler = BackgroundScheduler()
scheduler.start()

connected_agents = {}
agents_lock = threading.Lock()
# === Upload config ===
from pathlib import Path
from werkzeug.utils import secure_filename

UPLOAD_ROOT = Path("records")
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024 * 1024  # 20GB
UPLOAD_TOKEN = "DAPCHAIVAILON"  # đổi ở môi trường thật
# === Resumable (chunked) upload ===
UPLOAD_TMP = Path("records_tmp")
UPLOAD_TMP.mkdir(parents=True, exist_ok=True)
CHUNK_SIZE_DEFAULT = 8 * 1024 * 1024  # 8 MiB

def _session_dir(session_id: str) -> Path:
    return UPLOAD_TMP / session_id

def _session_info_path(session_id: str) -> Path:
    return _session_dir(session_id) / "info.json"

def _load_session(session_id: str):
    p = _session_info_path(session_id)
    if not p.exists():
        return None
    with p.open("r", encoding="utf-8") as f:
        return json.load(f)

def _save_session(info: dict) -> None:
    d = _session_dir(info["session_id"])
    d.mkdir(parents=True, exist_ok=True)
    with (d / "info.json").open("w", encoding="utf-8") as f:
        json.dump(info, f)

RECORD_FILE = "records.json"
records_lock = threading.Lock()

# --- JSON utils ---
def load_records():
    if not os.path.exists(RECORD_FILE):
        return {}
    try:
        with open(RECORD_FILE,"r",encoding="utf-8") as f:
            return json.load(f)
    except:
        return {}

def save_records(data):
    with open(RECORD_FILE,"w",encoding="utf-8") as f:
        json.dump(data,f,indent=2,ensure_ascii=False)

def update_record(hostname, status=None, schedule=None, last_file=None):
    with records_lock:
        rec = load_records()
        if hostname not in rec:
            rec[hostname] = {"status":"Không có lịch","schedule":None,"last_record_file":None}
        if status:
            rec[hostname]["status"]=status
        if schedule:
            rec[hostname]["schedule"]=schedule
        if last_file:
            rec[hostname]["last_record_file"]=last_file
        save_records(rec)
        return rec[hostname]

# --- ROUTES ---
@app.route("/")
def index():
    with agents_lock:
        hosts = list(connected_agents.keys())
    rec = load_records()
    return render_template("index.html", agents=hosts, records=rec)

@app.route("/api/command", methods=["POST"])
def api_command():
    data = request.get_json() if request.is_json else request.form
    hostname = data.get("hostname")
    action = data.get("action")
    start_time = data.get("start_time")
    end_time = data.get("end_time")

    if not hostname or not action:
        return jsonify({"status":"error","message":"hostname and action required"}),400

    # 1. Kiểm tra agent có online hay không
    with agents_lock:
        sid = connected_agents.get(hostname)
    if not sid:
        return jsonify({"status":"error","message":"Error: Agent không hoạt động"}),400

    # 2. Nếu có lịch start/end gửi lên từ form -> xử lý scheduling như cũ
    if start_time and end_time:
        start_dt = datetime.strptime(start_time,"%Y-%m-%dT%H:%M")
        end_dt   = datetime.strptime(end_time,"%Y-%m-%dT%H:%M")

        # Nếu đã hết hạn lịch → không schedule
        if datetime.now() > end_dt:
            return jsonify({"status":"error","message":"Lịch đã qua thời gian, không thể đặt!"}),400

        schedule={"start":start_time,"end":end_time}
        update_record(hostname,status="Không có lịch",schedule=schedule)

        # Schedule start/stop
        scheduler.add_job(lambda: socketio.emit(
            "start_record", {"start_time": start_dt.isoformat(), "end_time": end_dt.isoformat()}, to=sid
        ), 'date', run_date=start_dt)

        scheduler.add_job(lambda: socketio.emit(
            "stop_record", {"time": datetime.now().isoformat()}, to=sid
        ), 'date', run_date=end_dt)

        socketio.emit("record_status", {"hostname": hostname, "status":"Không có lịch","schedule":schedule})
        return jsonify({"status":"ok","message":f"Scheduled {hostname} from {start_time} to {end_time}"})

    # 3. Nếu action là start → kiểm tra file records.json xem lịch còn hợp lệ không
    if action == "start":
        rec = load_records().get(hostname)
        if rec and rec.get("schedule"):
            s = datetime.fromisoformat(rec["schedule"]["start"])
            e = datetime.fromisoformat(rec["schedule"]["end"])
            if datetime.now() > e:
                return jsonify({"status":"error","message":"Lịch đã quá hạn – không record nữa"}),400

        socketio.emit("start_record", {"time": datetime.now().isoformat()}, to=sid)
        update_record(hostname,status="Đang ghi")
        socketio.emit("record_status", {"hostname": hostname,"status":"Đang ghi"})
        return jsonify({"status":"ok","message":f"Sent start to {hostname}"})

    elif action == "stop":
        socketio.emit("stop_record", {"time": datetime.now().isoformat()}, to=sid)
        rec = load_records().get(hostname, {})
        schedule = rec.get("schedule")
        last_file = rec.get("last_record_file")
        update_record(hostname,status="Đã ghi",schedule=schedule,last_file=last_file)
        socketio.emit("record_status", {"hostname": hostname,"status":"Đã ghi","schedule":schedule,"last_record_file":last_file})
        # CHÈN MỚI: báo cho UI làm mới ngay
        socketio.emit("recordings_changed", {"hostname": hostname})
        return jsonify({"status":"ok","message":f"Stop Record to {hostname}"})


    else:
        return jsonify({"status":"error","message":"Unknown action"}),400


# --- SOCKET.IO ---
@socketio.on("connect")
def on_connect():
    print(f"[+] socket connect sid={request.sid}")

@socketio.on("register_agent")
def on_register(data):
    hostname = data.get("hostname")
    sid = request.sid
    with agents_lock:
        connected_agents[hostname] = sid
    print(f"[+] Agent registered: {hostname} (sid={sid})")
    socketio.emit("agent_connected", {"hostname": hostname})
    rec = load_records()
    if hostname in rec:
        socketio.emit("record_status", {"hostname": hostname, **rec[hostname]})

@socketio.on("disconnect")
def on_disconnect():
    sid = request.sid
    removed = None
    with agents_lock:
        for host,s in list(connected_agents.items()):
            if s==sid:
                removed = host
                del connected_agents[host]
    if removed:
        print(f"[-] Agent disconnected: {removed}")
        socketio.emit("agent_disconnected", {"hostname": removed})

@socketio.on("update_status")
def on_update_status(data):
    hostname = data.get("hostname")
    status = data.get("status")
    schedule = data.get("schedule")
    last_file = data.get("last_record_file")
    update_record(hostname,status=status,schedule=schedule,last_file=last_file)
    socketio.emit("record_status", {"hostname": hostname, "status": status, "schedule": schedule, "last_record_file": last_file})

    # CHÈN MỚI: nếu trạng thái cho thấy đã có file mới → báo UI
    st = str(status or "").lower()
    if st in ("đã ghi", "success", "done", "completed", "finish") or last_file:
        socketio.emit("recordings_changed", {"hostname": hostname})

@app.post("/api/upload")
def api_upload():
    token = request.form.get("token", "")
    if token != UPLOAD_TOKEN:
        return jsonify({"error": "unauthorized"}), 401

    hostname = secure_filename(request.form.get("hostname", "unknown"))
    ts       = secure_filename(request.form.get("ts", "ts"))
    f        = request.files.get("file")
    if not f:
        return jsonify({"error": "no file"}), 400

    outdir = UPLOAD_ROOT / hostname / ts
    outdir.mkdir(parents=True, exist_ok=True)
    dst = outdir / "record.mp4"
    f.save(dst)  # lưu trực tiếp luồng multipart, không giữ cả file trong RAM

    # CHÈN MỚI: báo UI làm mới vì đã có file mới
    socketio.emit("recordings_changed", {"hostname": hostname})
    return jsonify({"ok": True, "saved": str(dst)})


@app.post("/api/upload/init")
def api_upload_init():
    token = request.form.get("token", "")
    if token != UPLOAD_TOKEN:
        return jsonify({"error": "unauthorized"}), 401

    hostname   = secure_filename(request.form.get("hostname", "unknown"))
    ts         = secure_filename(request.form.get("ts", "ts"))
    filename   = secure_filename(request.form.get("filename", "record.mp4"))
    try:
        size       = int(request.form.get("size", "0"))
        chunk_size = int(request.form.get("chunk_size", CHUNK_SIZE_DEFAULT))
    except ValueError:
        return jsonify({"error": "bad size"}), 400

    session_id = str(uuid.uuid4())
    total_chunks = math.ceil(size / chunk_size) if size > 0 else 0
    info = {
        "session_id": session_id,
        "hostname": hostname,
        "ts": ts,
        "filename": filename,
        "size": size,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "received": []
    }
    _save_session(info)
    return jsonify({"ok": True, "session_id": session_id, "chunk_size": chunk_size, "received": []})

@app.get("/api/upload/status")
def api_upload_status():
    token = request.args.get("token", "")
    if token != UPLOAD_TOKEN:
        return jsonify({"error": "unauthorized"}), 401
    session_id = request.args.get("session_id", "")
    info = _load_session(session_id)
    if not info:
        return jsonify({"error": "not_found"}), 404
    return jsonify({"ok": True, "received": info.get("received", [])})

@app.post("/api/upload/chunk")
def api_upload_chunk():
    token = request.form.get("token", "")
    if token != UPLOAD_TOKEN:
        return jsonify({"error": "unauthorized"}), 401
    session_id = request.form.get("session_id", "")
    try:
        index = int(request.form.get("index", "-1"))
    except ValueError:
        return jsonify({"error": "bad index"}), 400

    info = _load_session(session_id)
    if not info:
        return jsonify({"error": "not_found"}), 404

    f = request.files.get("chunk")
    if not f:
        return jsonify({"error": "no chunk"}), 400

    d = _session_dir(session_id)
    d.mkdir(parents=True, exist_ok=True)
    part_path = d / f"chunk_{index:08d}.part"
    f.save(part_path)

    if index not in info["received"]:
        info["received"].append(index)
        info["received"].sort()
        _save_session(info)

    return jsonify({"ok": True})

@app.post("/api/upload/finish")
def api_upload_finish():
    token = request.form.get("token", "")
    if token != UPLOAD_TOKEN:
        return jsonify({"error": "unauthorized"}), 401

    session_id = request.form.get("session_id", "")
    info = _load_session(session_id)
    if not info:
        return jsonify({"error": "not_found"}), 404

    needed = set(range(info["total_chunks"]))
    got    = set(info.get("received", []))
    missing = sorted(list(needed - got))
    if missing:
        return jsonify({"error": "missing_chunks", "missing": missing}), 409

    outdir = UPLOAD_ROOT / info["hostname"] / info["ts"]
    outdir.mkdir(parents=True, exist_ok=True)
    dst = outdir / info["filename"]
    with dst.open("wb") as out_f:
        for i in range(info["total_chunks"]):
            part_path = _session_dir(session_id) / f"chunk_{i:08d}.part"
            with part_path.open("rb") as pf:
                out_f.write(pf.read())

    # cleanup temp
    try:
        for i in range(info["total_chunks"]):
            (_session_dir(session_id) / f"chunk_{i:08d}.part").unlink(missing_ok=True)
        _session_info_path(session_id).unlink(missing_ok=True)
        _session_dir(session_id).rmdir()
    except Exception:
        pass

    # CHÈN MỚI: báo UI làm mới vì file đã ráp xong
    socketio.emit("recordings_changed", {"hostname": info["hostname"]})
    return jsonify({"ok": True, "saved": str(dst)})


# ===== Recordings listing + media streaming =====

# Tiện xét loại video
mimetypes.add_type("video/mp4", ".mp4")
VIDEO_EXTS = {".mp4", ".webm", ".mkv"}

def _parse_iso_datetime(s: str):
    """Parse 'YYYY-MM-DD' hoặc 'YYYY-MM-DDTHH:MM' → datetime | None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        try:
            # Trường hợp chỉ có ngày
            return datetime.strptime(s, "%Y-%m-%d")
        except Exception:
            return None

def _scan_recordings(host_filter=None):
    """
    Quét records/<host>/<ts>/*.(mp4|webm|mkv) → trả list dict {hostname, ts, filename, size_bytes, created_at, url}
    """
    out = []
    root = UPLOAD_ROOT
    if not root.exists():
        return out

    for host_dir in sorted(root.iterdir()):
        if not host_dir.is_dir():
            continue
        hostname = host_dir.name
        if host_filter and hostname != host_filter:
            continue

        for ts_dir in sorted(host_dir.iterdir()):
            if not ts_dir.is_dir():
                continue
            ts = ts_dir.name
            for f in sorted(ts_dir.iterdir()):
                if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                    st = f.stat()
                    out.append({
                        "hostname": hostname,
                        "ts": ts,
                        "filename": f.name,
                        "size_bytes": st.st_size,
                        "created_at": datetime.fromtimestamp(st.st_mtime).isoformat(),
                        "url": f"/media/{hostname}/{ts}/{f.name}",
                    })

    # Mới nhất lên đầu
    out.sort(key=lambda x: x["created_at"], reverse=True)
    return out


@app.get("/api/recordings")
def api_recordings():
    """
    Danh sách recordings (có phân trang + lọc ngày).
    Query:
      host=NAME (optional)
      page=1 (default)
      page_size=50 (1..500)
      sort=created_at:desc|asc (default: desc)
      date_from=YYYY-MM-DD hoặc YYYY-MM-DDTHH:MM (optional)
      date_to=YYYY-MM-DD hoặc YYYY-MM-DDTHH:MM (optional; nếu chỉ ngày → mở rộng tới 23:59:59)
    """
    host = request.args.get("host")
    sort_q = request.args.get("sort", "created_at:desc")
    page = max(int(request.args.get("page", 1)), 1)
    page_size = int(request.args.get("page_size", 50))
    page_size = max(1, min(page_size, 500))

    date_from = _parse_iso_datetime(request.args.get("date_from"))
    date_to   = _parse_iso_datetime(request.args.get("date_to"))
    if date_to and date_to.hour == 0 and date_to.minute == 0:
        # nếu chỉ nhập YYYY-MM-DD → nới tới 23:59:59
        date_to = date_to + timedelta(days=1) - timedelta(seconds=1)

    items = _scan_recordings(host_filter=host)

    # lọc theo khoảng ngày dựa created_at
    if date_from or date_to:
        def _keep(it):
            try:
                t = datetime.fromisoformat(it["created_at"])
            except Exception:
                return True
            if date_from and t < date_from: return False
            if date_to   and t > date_to:   return False
            return True
        items = [it for it in items if _keep(it)]

    # sắp xếp
    try:
        field, direction = sort_q.split(":")
        reverse = direction.lower() == "desc"
        if field in {"created_at", "hostname", "ts", "filename", "size_bytes"}:
            items.sort(key=lambda x: x[field], reverse=reverse)
    except Exception:
        pass

    total = len(items)
    start = (page - 1) * page_size
    end   = start + page_size
    items_page = items[start:end]
    return jsonify({
        "items": items_page,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_next": end < total
    })

def _scan_hosts_summary():
    """
    records/<host>/<ts>/*.(mp4|webm|mkv) → mỗi host: total, latest_ts, latest_filename, latest_url, latest_created_at
    """
    root = UPLOAD_ROOT
    out = []
    if not root.exists():
        return out

    for host_dir in sorted(root.iterdir()):
        if not host_dir.is_dir():
            continue
        hostname = host_dir.name
        total = 0
        latest = None  # (created_at, ts, filename, url)

        for ts_dir in sorted(host_dir.iterdir()):
            if not ts_dir.is_dir():
                continue
            ts = ts_dir.name
            for f in ts_dir.iterdir():
                if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
                    st = f.stat()
                    created = datetime.fromtimestamp(st.st_mtime).isoformat()
                    total += 1
                    url = f"/media/{hostname}/{ts}/{f.name}"
                    if (latest is None) or (created > latest[0]):
                        latest = (created, ts, f.name, url)

        out.append({
            "hostname": hostname,
            "total": total,
            "latest_ts": latest[1] if latest else None,
            "latest_filename": latest[2] if latest else None,
            "latest_url": latest[3] if latest else None,
            "latest_created_at": latest[0] if latest else None,
        })

    out.sort(key=lambda x: x["latest_created_at"] or "", reverse=True)
    return out


@app.get("/api/recordings/hosts")
def api_recordings_hosts():
    """Tóm tắt theo host."""
    items = _scan_hosts_summary()
    return jsonify({"items": items, "total": len(items)})


def _send_range_file(path: Path, mimetype="video/mp4"):
    """
    Trả file có hỗ trợ HTTP Range (206) để tua nhanh trong <video>.
    """
    if not path.exists() or not path.is_file():
        abort(404)

    file_size = path.stat().st_size
    range_header = request.headers.get("Range")

    if not range_header:
        return send_file(path, mimetype=mimetype, as_attachment=False)

    # Parse dạng: bytes=start-end
    units, _, rng = range_header.partition("=")
    if units.strip().lower() != "bytes":
        return send_file(path, mimetype=mimetype, as_attachment=False)

    start_s, _, end_s = rng.partition("-")
    try:
        start = int(start_s) if start_s else 0
    except Exception:
        start = 0
    end = int(end_s) if end_s else file_size - 1

    if start > end or start >= file_size:
        rv = Response(status=416)
        rv.headers["Content-Range"] = f"bytes */{file_size}"
        return rv

    chunk_len = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(chunk_len)

    rv = Response(data, 206, mimetype=mimetype, direct_passthrough=True)
    rv.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    rv.headers["Accept-Ranges"] = "bytes"
    rv.headers["Content-Length"] = str(chunk_len)
    return rv


@app.get("/media/<hostname>/<ts>/<path:filename>")
def media_video(hostname, ts, filename):
    """
    Phát/tải video: /media/<hostname>/<ts>/<filename>
    """
    # Ngăn path traversal
    p = (UPLOAD_ROOT / hostname / ts / filename).resolve()
    root = UPLOAD_ROOT.resolve()
    if p == root or (root not in p.parents):
        abort(400)

    mime = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
    return _send_range_file(p, mimetype=mime)

@app.after_request
def _no_cache_for_recordings(resp):
    try:
        p = request.path or ""
        if p.startswith("/api/recordings"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
    except Exception:
        pass
    return resp

if __name__=="__main__":
    print("Starting server on :5000")
    socketio.run(app, host="0.0.0.0", port=5000)
