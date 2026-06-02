import socket
import json
import uuid
import random
import time
import sys

MASTER_HOST = "10.62.206.13"   # IP da máquina do MASTER_B
MASTER_PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 10000

WORKER_ID       = str(uuid.uuid4())[:8]
ORIGINAL_MASTER = (MASTER_HOST, MASTER_PORT)

_sock = None
_buf  = ""   # per-connection receive buffer (reset on every new connection)


def log(msg):
    print(f"[WORKER {WORKER_ID}] {msg}", flush=True)


def _send(data):
    global _sock
    _sock.sendall((json.dumps(data) + "\n").encode("utf-8"))


def _recv():
    global _buf
    while "\n" not in _buf:
        try:
            chunk = _sock.recv(4096).decode("utf-8")
        except Exception:
            return None
        if not chunk:
            return None
        _buf += chunk
    line, _buf = _buf.split("\n", 1)
    line = line.strip()
    if not line:
        return _recv()
    try:
        return json.loads(line)
    except Exception:
        return None


def _connect(host, port, borrowed=False):
    """Open a new socket and register with the master."""
    global _sock, _buf
    _sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    _sock.connect((host, port))
    _buf = ""  # always reset buffer on new connection

    if borrowed:
        # Criterion 4: send register_temporary_worker after command_redirect
        _send({
            "type": "register_temporary_worker",
            "request_id": str(uuid.uuid4()),
            "payload": {
                "worker_id": WORKER_ID,
                "original_master_address": f"{ORIGINAL_MASTER[0]}:{ORIGINAL_MASTER[1]}",
            },
        })
        log(f"Registered as temporary worker at {host}:{port}")
    else:
        _send({"WORKER": "ALIVE", "WORKER_UUID": WORKER_ID})
        log(f"Connected to master {host}:{port}")


def _work_loop():
    """
    Receive tasks forever, reconnecting transparently on redirect/release.

    Protocol (no deadlock):
    - QUERY  → process task, send STATUS, wait for ACK
    - NO_TASK → do nothing; master will send next message after its poll delay
    - command_redirect → connect to new master as temporary worker, continue loop
    - command_release  → reconnect to original master, continue loop
    """
    global _sock

    while True:
        try:
            msg = _recv()

            if msg is None:
                log("Connection lost. Reconnecting to original master in 3s.")
                time.sleep(3)
                try:
                    _sock.close()
                except Exception:
                    pass
                _connect(ORIGINAL_MASTER[0], ORIGINAL_MASTER[1], borrowed=False)
                continue

            if msg.get("TASK") == "NO_TASK":
                # Master does not expect a response; just wait for the next message.
                pass

            elif msg.get("TASK") == "QUERY":
                user = msg["USER"]
                log(f"Processing task: {user}")
                time.sleep(random.randint(1, 3))
                status = random.choice(["OK", "OK", "OK", "NOK"])
                _send({"STATUS": status, "TASK": "QUERY", "WORKER_UUID": WORKER_ID})
                ack = _recv()
                if ack is None:
                    log("Lost connection waiting for ACK. Reconnecting.")
                    time.sleep(3)
                    _connect(ORIGINAL_MASTER[0], ORIGINAL_MASTER[1], borrowed=False)
                    continue
                log(f"ACK: {ack}")

            elif msg.get("type") == "command_redirect":
                # Criterion 4: redirect to a different master
                address = msg["payload"]["new_master_address"]
                ip, port_str = address.split(":")
                log(f"Redirecting → {address}")
                try:
                    _sock.close()
                except Exception:
                    pass
                _connect(ip, int(port_str), borrowed=True)

            elif msg.get("type") == "command_release":
                # Criterion 6: return to original master
                orig = msg["payload"].get("original_master_address", "")
                log(f"Releasing → {orig or 'original master'}")
                try:
                    _sock.close()
                except Exception:
                    pass
                _connect(ORIGINAL_MASTER[0], ORIGINAL_MASTER[1], borrowed=False)

            elif msg.get("type") == "error":
                log(f"Error from master: {msg['payload']}")

            else:
                log(f"Unknown message received: {msg}")

        except Exception as e:
            log(f"Error in work loop: {e}. Reconnecting in 3s.")
            time.sleep(3)
            try:
                _sock.close()
            except Exception:
                pass
            try:
                _connect(ORIGINAL_MASTER[0], ORIGINAL_MASTER[1], borrowed=False)
            except Exception as ce:
                log(f"Reconnect failed: {ce}")


def run():
    while True:
        try:
            _connect(MASTER_HOST, MASTER_PORT, borrowed=False)
            _work_loop()
        except Exception as e:
            log(f"Startup error: {e}. Retrying in 3s.")
            time.sleep(3)


run()
