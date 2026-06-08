import socket
import threading
import json
import uuid
import queue
import time
import sys
import os
import ssl
import platform
import datetime
import psutil

# ── Configuration ─────────────────────────────────────────────────
MASTER_ID = sys.argv[1] if len(sys.argv) > 1 else "MASTER_A"
HOST      = "0.0.0.0"   # escuta em todas as interfaces
PORT      = 10000 

IP_MASTER_A = "10.62.206.39"   # nossa máquina
IP_MASTER_B = "10.62.206.13"   # máquina deles
MY_IP       = IP_MASTER_A if MASTER_ID == "MASTER_A" else IP_MASTER_B

CAPACITY          = 5
RELEASE_THRESHOLD = 2
REQUEST_HELP_TIMEOUT = 5  # criterion 7

# Masters to contact when overloaded — used only by MASTER_A
NEIGHBORS = (
    {
        "MASTER_B": (IP_MASTER_B, 10000),
        # "MASTER_C": ("...", 5002),  # uncomment for second master (criterion 3)
    }
    if MASTER_ID == "MASTER_A"
    else {}
)

# ── Supervisor monitor configuration ─────────────────────────────
TCP_SOCKET_HOST  = "nuted-ia.dev"
TCP_SOCKET_PORT  = 443
TCP_SOCKET_SNI   = "nuted-ia.dev"
MONITOR_INTERVAL = 10  # seconds between each report

SERVER_UUID  = os.environ.get("SERVER_UUID", "MASTER_14")
HOSTNAME_DNS = socket.gethostname()

# ── Shared state ──────────────────────────────────────────────────
_lock = threading.Lock()

workers           = {}   # wid -> conn          (all workers connected here)
idle_workers      = set()  # wids currently idle (between tasks)
worker_out_queues = {}   # wid -> queue.Queue   (per-worker command channel)
borrowed_info     = {}   # wid -> original_master_address  (borrowed workers only)

task_queue = queue.Queue()

_bufs = {}  # id(conn) -> leftover bytes string (per-connection recv buffer)


# ── I/O helpers ───────────────────────────────────────────────────
def log(msg):
    print(f"[{MASTER_ID}] {msg}", flush=True)


def _send(conn, data):
    conn.sendall((json.dumps(data) + "\n").encode("utf-8"))


def _recv(conn):
    """Thread-safe buffered line reader for one connection."""
    cid = id(conn)
    with _lock:
        buf = _bufs.get(cid, "")

    while "\n" not in buf:
        try:
            chunk = conn.recv(4096).decode("utf-8")
        except Exception:
            return None
        if not chunk:
            return None
        buf += chunk

    line, remainder = buf.split("\n", 1)
    with _lock:
        _bufs[cid] = remainder

    line = line.strip()
    if not line:
        return _recv(conn)
    try:
        return json.loads(line)
    except Exception:
        return None


def _free_buf(conn):
    with _lock:
        _bufs.pop(id(conn), None)


# ── Task generation (Master A only) ──────────────────────────────
def _generate_tasks():
    ctr = 0
    while True:
        time.sleep(2)
        task_queue.put(f"user_{ctr}")
        ctr += 1
        log(f"Task added → queue={task_queue.qsize()}")


# ── Load monitor (Master A only) ──────────────────────────────────
def _monitor_load():
    while True:
        time.sleep(5)
        load = task_queue.qsize()

        if load > CAPACITY:
            needed = load - CAPACITY
            log(f"OVERLOADED load={load}. Requesting {needed} worker(s).")
            _request_help_concurrent(needed)   # criterion 2

        elif load < RELEASE_THRESHOLD:
            _release_borrowed_workers()        # criterion 6


# ── Criterion 3: concurrent request_help ─────────────────────────
def _request_help_concurrent(workers_needed):
    """Spawn one thread per neighbor — all requests run in parallel."""
    threads = [
        threading.Thread(
            target=_request_help_one,
            args=(nid, addr, workers_needed),
            daemon=True,
        )
        for nid, addr in NEIGHBORS.items()
    ]
    for t in threads:
        t.start()


# ── Criteria 1, 7, 8: single neighbor request_help ───────────────
def _request_help_one(neighbor_id, address, workers_needed):
    log(f"→ request_help to {neighbor_id} (workers_needed={workers_needed})")
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(REQUEST_HELP_TIMEOUT)  # criterion 7
        sock.connect(address)

        _send(sock, {
            "type": "request_help",
            "request_id": str(uuid.uuid4()),
            "payload": {
                "master_id":      MASTER_ID,
                "master_address": f"{MY_IP}:{PORT}",
                "current_load":   task_queue.qsize(),
                "capacity":       CAPACITY,
                "workers_needed": workers_needed,   # criterion 1
            },
        })

        resp = _recv(sock)
        if resp is None:
            log(f"No response from {neighbor_id}.")
            return

        if resp["type"] == "response_accepted":
            n = resp["payload"]["workers_offered"]
            log(f"✓ {neighbor_id} accepted — {n} worker(s) incoming.")
        elif resp["type"] == "response_rejected":
            reason = resp["payload"].get("reason", "?")
            log(f"✗ {neighbor_id} rejected: {reason}")
        else:
            log(f"Unexpected response from {neighbor_id}: {resp.get('type')}")

    except socket.timeout:
        # Criterion 7: no response within 5 s
        log(f"TIMEOUT: {neighbor_id} did not respond in {REQUEST_HELP_TIMEOUT}s.")
    except OSError as e:
        # Criterion 8: connection lost during lending
        log(f"CONNECTION LOST with {neighbor_id}: {e}")
    except Exception as e:
        log(f"Error contacting {neighbor_id}: {e}")
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass


# ── Criterion 6: release borrowed workers ────────────────────────
def _release_borrowed_workers():
    with _lock:
        to_release = list(borrowed_info.items())

    if not to_release:
        return

    log(f"Load < {RELEASE_THRESHOLD}. Releasing {len(to_release)} borrowed worker(s).")
    for wid, orig_addr in to_release:
        q = worker_out_queues.get(wid)
        if q:
            q.put({
                "type": "command_release",
                "request_id": str(uuid.uuid4()),
                "payload": {"original_master_address": orig_addr},
            })
            log(f"Queued release for borrowed worker {wid} → {orig_addr}.")
        else:
            log(f"Worker {wid} already disconnected.")


# ── Worker serving loop ───────────────────────────────────────────
def _serve_worker(wid, conn, is_borrowed=False):
    """
    Serve tasks to one worker.
    - Uses a per-worker out_q so redirect/release commands are written by
      exactly one thread (this one), preventing concurrent socket writes.
    - Does NOT block waiting for a response after NO_TASK (avoids deadlock).
    - Criterion 5: borrowed workers receive tasks from Master A's queue.
    """
    out_q = queue.Queue()
    with _lock:
        workers[wid] = conn
        idle_workers.add(wid)
        worker_out_queues[wid] = out_q

    try:
        while True:
            # Priority: check for redirect or release commands first
            try:
                cmd = out_q.get_nowait()
                _send(conn, cmd)
                log(f"Sent {cmd['type']} to worker {wid}.")
                break
            except queue.Empty:
                pass

            # Mark idle before deciding what to send
            with _lock:
                idle_workers.add(wid)

            if task_queue.empty():
                _send(conn, {"TASK": "NO_TASK"})
                # Do NOT wait for a response — worker sends nothing back for NO_TASK.
                # Poll again after a short delay.
                time.sleep(2)
                continue

            with _lock:
                idle_workers.discard(wid)

            task = task_queue.get()
            _send(conn, {"TASK": "QUERY", "USER": task})
            log(f"Task '{task}' → worker {wid}. Queue={task_queue.qsize()}")

            resp = _recv(conn)
            if resp is None:
                log(f"Worker {wid} disconnected mid-task.")
                task_queue.put(task)  # re-queue the unfinished task
                break

            _send(conn, {"STATUS": "ACK"})
            time.sleep(0.5)

    except Exception as e:
        log(f"Serve error for {wid}: {e}")

    finally:
        with _lock:
            workers.pop(wid, None)
            idle_workers.discard(wid)
            worker_out_queues.pop(wid, None)
            borrowed_info.pop(wid, None)
        _free_buf(conn)
        try:
            conn.close()
        except Exception:
            pass
        log(f"Worker {wid} removed.")


# ── Master B: handle request_help ────────────────────────────────
def _handle_request_help(conn, msg):
    """
    Respond to request_help from another master.
    - Criterion 1: honor workers_needed, use only idle workers.
    - Criterion 9: catch-all for unknown types is in _handle_conn.
    """
    rid            = msg["request_id"]
    payload        = msg["payload"]
    requester_id   = payload.get("master_id", "?")
    master_address = payload.get("master_address", "127.0.0.1:5000")
    workers_needed = int(payload.get("workers_needed", 1))

    log(f"request_help from {requester_id}: workers_needed={workers_needed}")

    with _lock:
        available = list(idle_workers)[:workers_needed]  # criterion 1: idle only

    if not available:
        log("No idle workers. Rejecting request_help.")
        _send(conn, {
            "type": "response_rejected",
            "request_id": rid,
            "payload": {"reason": "no_workers_available"},
        })
        return

    log(f"Accepting: offering {len(available)} worker(s) to {requester_id}.")
    _send(conn, {
        "type": "response_accepted",
        "request_id": rid,
        "payload": {
            "workers_offered": len(available),
            "worker_details":  [{"id": w, "address": "redirect"} for w in available],
        },
    })

    # Remove from idle set and queue command_redirect via each worker's out_q
    with _lock:
        idle_workers.difference_update(available)

    for wid in available:
        q = worker_out_queues.get(wid)
        if q:
            q.put({
                "type": "command_redirect",
                "request_id": str(uuid.uuid4()),
                "payload": {"new_master_address": master_address},
            })
            log(f"Queued redirect for worker {wid} → {master_address}.")
        else:
            log(f"Worker {wid} out_q not found (already gone?).")


# ── Connection dispatcher ─────────────────────────────────────────
def _handle_conn(conn, addr):
    try:
        msg = _recv(conn)
        if msg is None:
            return

        mtype = msg.get("type") or msg.get("WORKER")

        if mtype == "request_help":
            _handle_request_help(conn, msg)

        elif mtype == "register_temporary_worker":
            # Criterion 4: borrowed worker connecting after command_redirect
            wid  = msg["payload"]["worker_id"]
            orig = msg["payload"].get("original_master_address", "")
            log(f"Temporary worker {wid} registered (from {orig}).")
            with _lock:
                borrowed_info[wid] = orig
            _serve_worker(wid, conn, is_borrowed=True)

        elif mtype == "ALIVE":
            wid = msg["WORKER_UUID"]
            log(f"Local worker {wid} connected.")
            _serve_worker(wid, conn, is_borrowed=False)

        else:
            # Criterion 9: unknown message type
            log(f"Unknown message type received: {mtype!r}. Sending error response.")
            _send(conn, {
                "type": "error",
                "payload": {
                    "reason":        "unknown_type",
                    "received_type": str(mtype),
                },
            })

    except Exception as e:
        log(f"Handler error from {addr}: {e}")
    finally:
        _free_buf(conn)
        try:
            conn.close()
        except Exception:
            pass


# ── Sprint-4 metrics monitor ──────────────────────────────────────
def _collect_system_metrics():
    uptime = int(time.time() - psutil.boot_time())

    try:
        load1, load5, _ = psutil.getloadavg()
    except (AttributeError, NotImplementedError, OSError):
        cpu_now = psutil.cpu_percent(interval=None)
        cores   = psutil.cpu_count() or 1
        load1 = load5 = round(cpu_now / 100 * cores, 2)

    cpu_pct      = psutil.cpu_percent(interval=1)
    cpu_logical  = psutil.cpu_count(logical=True)  or 1
    cpu_physical = psutil.cpu_count(logical=False) or cpu_logical

    mem  = psutil.virtual_memory()
    root = "C:\\" if platform.system() == "Windows" else "/"
    disk = psutil.disk_usage(root)

    return {
        "uptime_seconds":  uptime,
        "load_average_1m": round(float(load1), 2),
        "load_average_5m": round(float(load5), 2),
        "cpu": {
            "usage_percent":  round(cpu_pct, 2),
            "count_logical":  cpu_logical,
            "count_physical": cpu_physical,
        },
        "memory": {
            "total_mb":     mem.total    // (1024 * 1024),
            "available_mb": mem.available // (1024 * 1024),
            "percent_used": round(mem.percent, 2),
            "memory_used":  mem.used     // (1024 * 1024),
        },
        "disk": {
            "total_gb":    round(disk.total / (1024 ** 3), 1),
            "free_gb":     round(disk.free  / (1024 ** 3), 1),
            "percent_used": round(disk.percent, 1),
        },
    }


def _collect_farm_state():
    with _lock:
        n_total    = len(workers)
        n_idle     = len(idle_workers)
        borrowed   = dict(borrowed_info)

    n_busy      = n_total - n_idle
    n_received  = len(borrowed)
    borrowed_list = [
        {"direction": "in", "peer_uuid": orig_addr}
        for orig_addr in borrowed.values()
    ]

    return {
        "workers": {
            "total_registered":        n_total,
            "workers_utilization":     n_busy,
            "workers_alive":           n_total,
            "workers_idle":            n_idle,
            "workers_borrowed":        0,
            "workers_received":        n_received,
            "workers_failed":          0,
            "workers_home":            n_total - n_received,
            "workers_available_capacity": n_idle,
            "borrowed_workers":        borrowed_list,
        },
        "tasks": {
            "tasks_pending":    task_queue.qsize(),
            "tasks_running":    n_busy,
            "tasks_completed":  0,
            "tasks_failed":     0,
            "oldest_task_age_s": 0,
        },
    }


def _collect_neighbors():
    now = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    return [
        {
            "server_uuid":    nid.lower(),
            "status":         "available",
            "last_heartbeat": now,
        }
        for nid in NEIGHBORS
    ]


def _build_payload():
    now = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "server_uuid":     SERVER_UUID,
        "hostname":        f"{HOSTNAME_DNS}.farm.local",
        "role":            "master",
        "task":            "performance_report",
        "timestamp":       now,
        "message_id":      str(uuid.uuid4()),
        "payload_version": "sprint4-monitor",
        "performance": {
            "system": _collect_system_metrics(),
            "farm_state": _collect_farm_state(),
            "config_thresholds": {
                "max_task":           CAPACITY,
                "warn_cpu_percent":   85,
                "warn_memory_percent": 85,
                "release_task":       RELEASE_THRESHOLD,
            },
            "neighbors": _collect_neighbors(),
        },
    }


def _send_metrics():
    try:
        payload = _build_payload()
        data    = (json.dumps(payload) + "\n").encode("utf-8")

        ctx     = ssl.create_default_context()
        raw     = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw.settimeout(10)
        tls_sock = ctx.wrap_socket(raw, server_hostname=TCP_SOCKET_SNI)
        tls_sock.connect((TCP_SOCKET_HOST, TCP_SOCKET_PORT))
        tls_sock.sendall(data)
        tls_sock.close()
        log(f"[monitor] Metrics sent ({len(data)} bytes).")
    except Exception as e:
        log(f"[monitor] Failed to send metrics: {e}")


def _metrics_monitor():
    while True:
        time.sleep(MONITOR_INTERVAL)
        _send_metrics()


# ── Server ────────────────────────────────────────────────────────
def _server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT))
    srv.listen()
    log(f"Listening on {HOST}:{PORT}")

    threading.Thread(target=_metrics_monitor, daemon=True).start()

    if MASTER_ID == "MASTER_A":
        threading.Thread(target=_generate_tasks, daemon=True).start()
        threading.Thread(target=_monitor_load,   daemon=True).start()

    while True:
        conn, addr = srv.accept()
        threading.Thread(
            target=_handle_conn, args=(conn, addr), daemon=True
        ).start()


_server()
