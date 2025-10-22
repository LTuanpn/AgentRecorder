import os, time, threading
from datetime import datetime
from pathlib import Path
import socketio, numpy as np, cv2, mss, socket as sk
import numpy as np
import cv2
import requests
import subprocess, shutil, socket, os, json, math, sys, ctypes, ctypes.util


# --- CONFIG ---
SERVER_URL = "http://localhost:5000"   # <-- nếu server chạy khác máy, đổi IP
BASE_OUTPUT = Path(r"C:\Users\Public\ScreenRecords")
BASE_OUTPUT.mkdir(parents=True, exist_ok=True)

# Legacy (giữ lại nếu muốn dùng upload 1 phát)
UPLOAD_URL   = f"{SERVER_URL}/api/upload"

# Resumable endpoints
UPLOAD_INIT_URL   = f"{SERVER_URL}/api/upload/init"
UPLOAD_STATUS_URL = f"{SERVER_URL}/api/upload/status"
UPLOAD_CHUNK_URL  = f"{SERVER_URL}/api/upload/chunk"
UPLOAD_FINISH_URL = f"{SERVER_URL}/api/upload/finish"

UPLOAD_TOKEN = "DAPCHAIVAILON"  # phải trùng server.py
CHUNK_SIZE   = 8 * 1024 * 1024     # 8 MiB/chunk
PENDING_NAME = ".upload_pending.json"

# XÓA file local sau khi server ghép thành công
DELETE_LOCAL_AFTER_UPLOAD = True

# Event đánh thức worker resumable
_UPLOAD_WAKE = threading.Event()

FPS = 15
WIDTH = 1280
# ---------------
# === PyInstaller binary resolver ===
from pathlib import Path

def resolve_bin(exe_name: str) -> str:
    """
    Trả về đường dẫn exe (ffmpeg.exe) theo thứ tự:
    1) cạnh file .exe đang chạy (onefile) hoặc cạnh agent.py (dev)
    2) thư mục giải nén tạm của PyInstaller (sys._MEIPASS)
    3) PATH của hệ thống
    """
    # 1) cạnh executable (onefile) hoặc cạnh file hiện tại (dev)
    if getattr(sys, "frozen", False):
        cand = Path(sys.executable).with_name(exe_name)
        if cand.exists():
            return str(cand)
    else:
        cand = Path(__file__).resolve().with_name(exe_name)
        if cand.exists():
            return str(cand)

    # 2) thư mục giải nén tạm của PyInstaller
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cand = Path(base) / exe_name
        if cand.exists():
            return str(cand)

    # 3) PATH
    found = shutil.which(exe_name)
    return found if found else exe_name

def with_ffmpeg_env(bin_path: str):
    """Bổ sung PATH để ffmpeg load được kèm DLL nếu cần."""
    bdir = str(Path(bin_path).parent)
    env = os.environ.copy()
    env["PATH"] = bdir + os.pathsep + env.get("PATH", "")
    return env

sio = socketio.Client(reconnection=True, reconnection_attempts=0, reconnection_delay=5)
recorder=None
rec_stop_event=None
rec_lock=threading.Lock()
last_record_file=None

class ScreenRecorder(threading.Thread):
    def __init__(self, stop_event, start_time=None, stop_time=None):
        super().__init__(daemon=True)
        self.stop_event=stop_event
        self.start_time=start_time
        self.stop_time=stop_time
        self.filepath=None

    @staticmethod
    def _make_unique_folder(base_dir:Path, base_name:str)->Path:
        candidate = base_dir/base_name
        if not candidate.exists():
            candidate.mkdir(parents=True,exist_ok=True)
            return candidate
        counter=1
        while True:
            candidate2 = base_dir/f"{base_name}_{counter}"
            if not candidate2.exists():
                candidate2.mkdir(parents=True,exist_ok=True)
                return candidate2
            counter+=1

    def run(self):
        global last_record_file
        # 1) Chờ đến start_time (nếu có)
        if self.start_time:
            while not self.stop_event.is_set() and datetime.now() < self.start_time:
                time.sleep(0.1)
        if self.stop_event.is_set():
            return

        # 2) Tạo thư mục output: BASE_OUTPUT/<timestamp>/record.mp4
        base_name = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        folder = self._make_unique_folder(BASE_OUTPUT, base_name)
        out_file = folder / "record.mp4"
        self.filepath = out_file
        last_record_file = str(out_file)

        ffmpeg_bin = resolve_bin("ffmpeg.exe") if sys.platform.startswith("win") else resolve_bin("ffmpeg")
        use_native = False
        proc = None  # tiến trình FFmpeg (native hoặc pipe)
        out = None   # OpenCV VideoWriter fallback


        with mss.mss() as sct:
            # Lấy kích thước màn hình & chiều cao mục tiêu cho fallback OpenCV
            monitor = sct.monitors[1]  # primary
            sw, sh = monitor["width"], monitor["height"]
            height = int(WIDTH * sh / sw)
            if height % 2:
                height -= 1  # yuv420p cần kích thước chẵn

            # ============================================================
            # A) ƯU TIÊN: FFmpeg tự capture (ddagrab/gdigrab) + encoder phần cứng
            # ============================================================
            if ffmpeg_bin:
                # Mục tiêu bitrate "nhẹ" (có thể chỉnh theo nhu cầu)
                TARGET_KBPS = getattr(self, "target_kbps", 1000)  # ~5–8 MB/phút @1280w/10fps
                MAX_KBPS    = int(TARGET_KBPS * 1.6)
                BUF_KBPS    = int(TARGET_KBPS * 3)
                gop         = max(2, int(FPS) * 12)  # GOP dài giúp desktop tĩnh nhẹ hơn

                vf_chain = f"scale={WIDTH}:-2:flags=lanczos"

                # Ưu tiên ddagrab (Win10+), rơi về gdigrab nếu không có
                grabbers = [
                    ["-f", "ddagrab", "-framerate", str(FPS), "-i", "desktop"],
                    ["-f", "gdigrab", "-framerate", str(FPS), "-i", "desktop"],
                ]

                # Encoder ưu tiên: NVENC → HEVC NVENC → QSV → AMF → libx264
                enc_profiles = []
                try:
                    if _has_nvenc():
                        enc_profiles.append([
                            "-c:v","h264_nvenc","-rc","vbr_hq","-cq","28",
                            "-b:v",f"{TARGET_KBPS}k","-maxrate",f"{MAX_KBPS}k","-bufsize",f"{BUF_KBPS}k",
                            "-spatial_aq","1","-temporal-aq","1","-g",str(gop),"-bf","2","-rc-lookahead","16"
                        ])
                        # (tuỳ chọn) HEVC NVENC cho size nhỏ hơn nữa
                        enc_profiles.append([
                            "-c:v","hevc_nvenc","-rc","vbr_hq","-cq","29",
                            "-b:v",f"{int(TARGET_KBPS*0.8)}k","-maxrate",f"{int(MAX_KBPS*0.8)}k","-bufsize",f"{int(BUF_KBPS*0.8)}k",
                            "-spatial_aq","1","-temporal-aq","1","-g",str(gop),"-bf","4","-rc-lookahead","16"
                        ])
                except Exception:
                    pass

                enc_profiles += [
                    ["-c:v","h264_qsv","-global_quality","28","-look_ahead","1","-g",str(gop),"-bf","2"],
                    ["-c:v","h264_amf","-rc","cqp","-qp_i","27","-qp_p","28","-qp_b","30","-g",str(gop),"-bf","2","-quality","quality"],
                    ["-c:v","libx264","-preset","veryfast","-crf","28","-g",str(gop),"-bf","2","-profile:v","high"],
                ]

                for grab in grabbers:
                    for enc in enc_profiles:
                        cmd = [ffmpeg_bin, "-y"] + grab + [
                            "-vf", vf_chain,
                            "-pix_fmt","yuv420p","-movflags","+faststart",
                            "-vsync","cfr","-r",str(FPS)  # khoá CFR ở output
                        ] + enc + [str(out_file)]
                        try:
                            print(f"[FFMPEG-NATIVE] Try: {' '.join(cmd)}")
                            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=with_ffmpeg_env(ffmpeg_bin))

                            time.sleep(0.5)
                            if proc.poll() is None:
                                use_native = True
                                print(f"[FFMPEG-NATIVE] Using: {' '.join(grab)} + {enc[1]}")
                                break
                        except Exception as e:
                            print(f"[FFMPEG-NATIVE] Failed: {e}")
                            try:
                                if proc: proc.kill()
                            except Exception:
                                pass
                            proc = None
                    if use_native:
                        break

            if use_native:
                # ---- Ghi nhận trạng thái & chờ đến khi stop_event/stop_time ----
                print(f"[RECORDER] Start (native) writing to {out_file}")
                sio.emit("update_status", {
                    "hostname": sk.gethostname(),
                    "status": "Đang ghi",
                    "last_record_file": last_record_file,
                    "schedule": {
                        "start": self.start_time.isoformat() if self.start_time else datetime.now().isoformat(),
                        "end": self.stop_time.isoformat() if self.stop_time else None
                    }
                })
                try:
                    while not self.stop_event.is_set():
                        if self.stop_time and datetime.now() >= self.stop_time:
                            break
                        time.sleep(0.1)
                finally:
                    # Đóng FFmpeg gọn gàng
                    try:
                        if proc and proc.poll() is None:
                            try:
                                proc.stdin.write(b"q")  # yêu cầu FFmpeg đóng file sạch
                                proc.stdin.flush()
                                proc.wait(timeout=8)
                            except Exception:
                                try:
                                    proc.terminate()
                                except Exception:
                                    pass
                    except Exception as e:
                        print(f"[FFMPEG-NATIVE] close error: {e}")

                print(f"[RECORDER] Finished. File saved: {out_file}")

                # ---- ENQUEUE upload ----
                try:
                    src_path   = str(out_file)
                    out_dir    = os.path.dirname(src_path)
                    ts_dirname = os.path.basename(out_dir)
                    try:
                        size_bytes = os.path.getsize(src_path)
                    except Exception:
                        size_bytes = 0

                    if size_bytes > 0:
                        enqueue_resumable_upload(src_path, socket.gethostname(), ts_dirname)
                        print(f"[UPLOAD] Enqueued resumable upload. size={size_bytes} bytes")
                    else:
                        print("[UPLOAD] SKIPPED: output is empty. No upload enqueued.")
                except Exception as e:
                    print(f"[UPLOAD] enqueue failed: {e}")

                sio.emit("update_status", {
                    "hostname": sk.gethostname(),
                    "status": "Đã ghi",
                    "last_record_file": last_record_file,
                    "schedule": {
                        "start": self.start_time.isoformat() if self.start_time else None,
                        "end": self.stop_time.isoformat() if self.stop_time else None
                    }
                })
                return  # native path kết thúc ở đây

            # ============================================================
            # B) FALLBACK: Pipeline cũ (pipe raw → FFmpeg; hoặc OpenCV)
            # ============================================================
            use_pipe = False
            proc = None
            out = None
            first_frame = None
            first_written = False

            # Chuẩn bị sẵn frame đầu để "probe" encoder pipe
            img0 = np.array(sct.grab(monitor))
            first_frame = cv2.cvtColor(img0, cv2.COLOR_BGRA2BGR)  # giữ nguyên kích thước gốc sw x sh

            if ffmpeg_bin:
                gop = max(2, int(FPS) * 2)  # ~2 giây/khung I
                in_size = f"{sw}x{sh}"

                # KHÔNG dùng fps filter; chỉ scale
                vf_chain = f"scale={WIDTH}:-2:flags=lanczos"

                common = [
                    ffmpeg_bin, "-y",
                    "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", in_size,
                    "-framerate", str(FPS),   # PTS input CHUẨN, chống tua nhanh
                    "-i", "-",
                    "-vf", vf_chain,
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                    "-g", str(gop), "-bf", "2",
                    "-vsync", "cfr", "-r", str(FPS),
                    "-an"
                ]

                candidates = []
                try:
                    if _has_nvenc():
                        candidates.append(["-c:v", "h264_nvenc", "-cq", "28", "-b:v", "0",
                                        "-preset", "p5", "-rc-lookahead", "16", "-spatial_aq", "1", "-aq-strength", "8"])
                except Exception:
                    pass
                candidates += [
                    ["-c:v", "h264_qsv", "-global_quality", "28", "-look_ahead", "1"],
                    ["-c:v", "h264_amf", "-rc", "cqp", "-qp_i", "27", "-qp_p", "28", "-qp_b", "30", "-quality", "quality"],
                    ["-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-profile:v", "high"]
                ]

                for enc in candidates:
                    try:
                        cmd = common + enc + [str(out_file)]
                        print(f"[FFMPEG-RT] Try: {' '.join(cmd)}")
                        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, env=with_ffmpeg_env(ffmpeg_bin))

                        time.sleep(0.15)  # cho FFmpeg khởi động

                        # Ghi thử frame đầu để xác thực encoder
                        if proc.poll() is None:
                            try:
                                proc.stdin.write(first_frame.tobytes())
                                proc.stdin.flush()
                                time.sleep(0.15)
                            except Exception as werr:
                                print(f"[FFMPEG-RT] probe write failed with {enc[1]}: {werr}")

                        if proc.poll() is None:
                            use_pipe = True
                            first_written = True
                            print(f"[FFMPEG-RT] Using encoder: {enc[1]}")
                            break
                        else:
                            print(f"[FFMPEG-RT] Encoder {enc[1]} exited during probe, trying next...")
                    except Exception as e:
                        print(f"[FFMPEG-RT] start failed with {enc[1]}: {e}")
                    finally:
                        if not use_pipe and proc:
                            try:
                                if proc.stdin: proc.stdin.close()
                            except Exception:
                                pass
                            try:
                                proc.kill()
                            except Exception:
                                pass
                            proc = None

            # Fallback cuối: OpenCV VideoWriter (mp4v) nếu không dùng FFmpeg được
            if not use_pipe:
                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                out = cv2.VideoWriter(str(out_file), fourcc, FPS, (WIDTH, height))

            # ---- Ghi vòng lặp (chỉ chạy ở FALLBACK) ----
            try:
                print(f"[RECORDER] Start writing to {out_file}")
                sio.emit("update_status", {
                    "hostname": sk.gethostname(),
                    "status": "Đang ghi",
                    "last_record_file": last_record_file,
                    "schedule": {
                        "start": self.start_time.isoformat() if self.start_time else datetime.now().isoformat(),
                        "end": self.stop_time.isoformat() if self.stop_time else None
                    }
                })

                frame_interval = 1.0 / FPS
                next_ts = time.monotonic()
                last_frame_bytes = first_frame.tobytes() if first_written else None
                last_frame_bgr = first_frame if first_written else None

                while not self.stop_event.is_set():
                    # bù khung nếu trễ > 1/2 frame
                    now = time.monotonic()
                    while last_frame_bytes is not None and now > next_ts + 0.5 * frame_interval:
                        if use_pipe:
                            try:
                                proc.stdin.write(last_frame_bytes)
                            except Exception as e:
                                print(f"[FFMPEG-RT] duplicate write error: {e}")
                                break
                        else:
                            if last_frame_bgr is not None:
                                dup = last_frame_bgr
                                if (dup.shape[1], dup.shape[0]) != (WIDTH, height):
                                    dup = cv2.resize(dup, (WIDTH, height), interpolation=cv2.INTER_AREA)
                                out.write(dup)
                        next_ts += frame_interval
                        now = time.monotonic()

                    # chờ đến đúng mốc thời gian kế tiếp
                    now = time.monotonic()
                    if now < next_ts:
                        time.sleep(next_ts - now)

                    # chụp & ghi khung mới
                    img = np.array(sct.grab(monitor))
                    frame = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                    fb = frame.tobytes()
                    if use_pipe:
                        try:
                            proc.stdin.write(fb)
                        except Exception as e:
                            print(f"[FFMPEG-RT] stdin write error: {e}")
                            break
                    else:
                        to_write = frame
                        if (to_write.shape[1], to_write.shape[0]) != (WIDTH, height):
                            to_write = cv2.resize(to_write, (WIDTH, height), interpolation=cv2.INTER_AREA)
                        out.write(to_write)

                    last_frame_bytes = fb
                    last_frame_bgr = frame
                    next_ts += frame_interval

            except Exception as e:
                print("[RECORDER] Error:", e)
            finally:
                # Đóng writer/encoder
                try:
                    if use_pipe and proc:
                        try:
                            proc.stdin.close()  # cho FFmpeg flush & finalize mp4
                        except Exception:
                            pass
                        proc.wait(timeout=15)
                        print("[FFMPEG-RT] Closed encoder process.")
                    elif out is not None:
                        out.release()
                except Exception as e:
                    print(f"[RECORDER] close writer error: {e}")

                print(f"[RECORDER] Finished. File saved: {out_file}")

                # Upload resumable
                try:
                    src_path   = str(out_file)
                    out_dir    = os.path.dirname(src_path)
                    ts_dirname = os.path.basename(out_dir)

                    try:
                        size_bytes = os.path.getsize(src_path)
                    except Exception:
                        size_bytes = 0

                    if size_bytes > 0:
                        enqueue_resumable_upload(src_path, socket.gethostname(), ts_dirname)
                        print(f"[UPLOAD] Enqueued resumable upload. size={size_bytes} bytes")
                    else:
                        print("[UPLOAD] SKIPPED: output is empty (encoder failed). No upload enqueued.")
                except Exception as e:
                    print(f"[UPLOAD] enqueue failed: {e}")

                sio.emit("update_status", {
                    "hostname": sk.gethostname(),
                    "status": "Đã ghi",
                    "last_record_file": last_record_file,
                    "schedule": {
                        "start": self.start_time.isoformat() if self.start_time else None,
                        "end": self.stop_time.isoformat() if self.stop_time else None
                    }
                })

def _has_nvenc() -> bool:
    # Windows: NVENC cần nvcuda.dll (CUDA driver)
    try:
        if sys.platform.startswith("win"):
            ctypes.WinDLL("nvcuda.dll")
            return True
        # Linux/macOS (tuỳ): tìm libcuda hoặc device nvidia (đơn giản hoá)
        lib = ctypes.util.find_library("cuda")
        if lib:
            return True
        if os.path.exists("/dev/nvidia0"):
            return True
    except Exception:
        pass
    return False

# ===== Resumable upload helpers =====
def _write_pending(meta: dict):
    folder = os.path.dirname(meta["file_path"])
    path = os.path.join(folder, PENDING_NAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(meta, f)

def _load_pending(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None

def _resumable_init(file_path: str, hostname: str, ts: str, chunk_size: int = CHUNK_SIZE):
    size = os.path.getsize(file_path)
    data = {
        "token": UPLOAD_TOKEN,
        "hostname": hostname,
        "ts": ts,
        "filename": os.path.basename(file_path),
        "size": str(size),
        "chunk_size": str(chunk_size)
    }
    r = requests.post(UPLOAD_INIT_URL, data=data, timeout=60)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"init failed: {j}")
    return j["session_id"], int(j["chunk_size"]), j.get("received", [])

def _resumable_status(session_id: str):
    r = requests.get(UPLOAD_STATUS_URL, params={"token": UPLOAD_TOKEN, "session_id": session_id}, timeout=60)
    try:
        j = r.json()
    except Exception:
        return (False, [])
    if j.get("ok"):
        return (True, j.get("received", []))
    # server trả {"error":"not_found"} khi session không tồn tại
    if j.get("error") == "not_found":
        return (None, [])
    return (False, [])


def _resumable_send_chunk(session_id: str, index: int, chunk: bytes):
    files = {"chunk": ("chunk", chunk, "application/octet-stream")}
    data  = {"token": UPLOAD_TOKEN, "session_id": session_id, "index": str(index)}
    r = requests.post(UPLOAD_CHUNK_URL, data=data, files=files, timeout=180)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"chunk {index} failed: {j}")

def _resumable_finish(session_id: str):
    data = {"token": UPLOAD_TOKEN, "session_id": session_id}
    r = requests.post(UPLOAD_FINISH_URL, data=data, timeout=120)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(f"finish failed: {j}")
    return j

def enqueue_resumable_upload(file_path: str, hostname: str, ts: str):
    meta = {"file_path": file_path, "hostname": hostname, "ts": ts, "session_id": None, "chunk_size": CHUNK_SIZE}
    _write_pending(meta)
    _UPLOAD_WAKE.set()

def _iter_pending_files():
    for root, dirs, files in os.walk(str(BASE_OUTPUT)):
        if PENDING_NAME in files:
            yield os.path.join(root, PENDING_NAME)

def _upload_worker():
    while True:
        did = False
        for pending_path in list(_iter_pending_files()):
            meta = _load_pending(pending_path)
            if not meta:
                continue
            fpath = meta.get("file_path")
            if not fpath or not os.path.exists(fpath):
                try: os.remove(pending_path)
                except: pass
                continue

            try:
                if not meta.get("session_id"):
                    sid, chunk_size, received = _resumable_init(meta["file_path"], meta["hostname"], meta["ts"], meta.get("chunk_size", CHUNK_SIZE))
                    meta["session_id"] = sid
                    meta["chunk_size"] = chunk_size
                    _write_pending(meta)
                else:
                    ok, received = _resumable_status(meta["session_id"])
                    if ok is None:
                        # session trên server không còn -> re-init session mới
                        meta["session_id"] = None
                        _write_pending(meta)
                        continue
                    elif ok is False:
                        # lỗi khác: để vòng lặp ngoài xử lý (log/backoff)
                        raise RuntimeError("resume status failed")

                size = os.path.getsize(fpath)
                chunk_size = meta.get("chunk_size", CHUNK_SIZE)
                total = math.ceil(size / chunk_size)
                missing = [i for i in range(total) if i not in set(received)]

                if missing:
                    with open(fpath, "rb") as fp:
                        for i in missing:
                            fp.seek(i * chunk_size)
                            buf = fp.read(chunk_size)
                            try:
                                _resumable_send_chunk(meta["session_id"], i, buf)
                            except RuntimeError as e:
                                # server báo not_found trong lúc gửi chunk -> session mất giữa chừng
                                if "not_found" in str(e):
                                    meta["session_id"] = None
                                    _write_pending(meta)
                                    break  # ngắt vòng for, lần sau sẽ re-init
                                raise
                    did = True

                if not missing:
                    j = _resumable_finish(meta["session_id"])
                    print(f"[UPLOAD FINISH] {j}")

                    # === XÓA FILE LOCAL SAU KHI GHÉP THÀNH CÔNG ===
                    if DELETE_LOCAL_AFTER_UPLOAD:
                        try:
                            # 1) Xóa BẢN GỐC record.mp4 nếu khác file đã upload
                            orig = os.path.join(os.path.dirname(fpath), "record.mp4")
                            if os.path.abspath(orig) != os.path.abspath(fpath) and os.path.exists(orig):
                                os.remove(orig)
                                print(f"[CLEANUP] Removed original: {orig}")
                        except Exception as e:
                            print(f"[CLEANUP] remove original failed: {e}")

                        try:
                            # 2) Xóa file đã upload (bản nén hoặc bản gốc)
                            if os.path.exists(fpath):
                                os.remove(fpath)
                                print(f"[CLEANUP] Removed uploaded file: {fpath}")
                        except Exception as e:
                            print(f"[CLEANUP] remove uploaded failed: {e}")

                        try:
                            # 3) Nếu thư mục rỗng thì xóa luôn cho sạch
                            ddir = os.path.dirname(fpath)
                            if os.path.isdir(ddir) and not os.listdir(ddir):
                                os.rmdir(ddir)
                        except Exception as e:
                            print(f"[CLEANUP] remove dir failed: {e}")

                    try:
                        os.remove(pending_path)
                    except:
                        pass


            except Exception as e:
                print(f"[UPLOAD RESUME] error: {e}")
                time.sleep(5)

        if not did:
            _UPLOAD_WAKE.wait(timeout=15)
            _UPLOAD_WAKE.clear()

def start_upload_daemon():
    t = threading.Thread(target=_upload_worker, name="upload-worker", daemon=True)
    t.start()

def start_record(start_iso=None,end_iso=None):
    global recorder, rec_stop_event
    with rec_lock:
        if recorder and recorder.is_alive():
            print("[AGENT] Already recording")
            return
        start_dt=datetime.fromisoformat(start_iso) if start_iso else None
        stop_dt=datetime.fromisoformat(end_iso) if end_iso else None
        rec_stop_event=threading.Event()
        recorder=ScreenRecorder(stop_event=rec_stop_event,start_time=start_dt,stop_time=stop_dt)
        recorder.start()
        print("[AGENT] Recorder thread started")

def stop_record():
    global recorder, rec_stop_event
    with rec_lock:
        if recorder and recorder.is_alive() and rec_stop_event:
            rec_stop_event.set()
            recorder.join(timeout=5)
            print("[AGENT] Recorder stopped")
        else:
            print("[AGENT] No active recorder")

@sio.event
def connect():
    host=sk.gethostname()
    ip=None
    try: ip=sk.gethostbyname(host)
    except: ip="127.0.0.1"
    print(f"[AGENT] Connected to server as {host} ({ip})")
    sio.emit("register_agent", {"hostname":host,"ip":ip})

@sio.on("start_record")
def on_start(data):
    print("[AGENT] Received start_record:", data)
    start_iso=data.get("start_time") or datetime.now().isoformat()
    end_iso=data.get("end_time")
    start_record(start_iso=start_iso,end_iso=end_iso)

@sio.on("stop_record")
def on_stop(data):
    print("[AGENT] Received stop_record:", data)
    stop_record()

@sio.event
def disconnect():
    print("[AGENT] Disconnected from server")

def main():
    BASE_OUTPUT.mkdir(parents=True, exist_ok=True)
    print("[AGENT] Output folder:", BASE_OUTPUT)

    # bật worker resumable (tự resume & xóa file local sau finish)
    start_upload_daemon()

    # connect with retry loop (socketio client handles reconnection as well)
    while True:
        try:
            sio.connect(SERVER_URL)
            sio.wait()
        except Exception as e:
            print("[AGENT] Connect error:", e)
            time.sleep(5)

if __name__=="__main__":
    main()
