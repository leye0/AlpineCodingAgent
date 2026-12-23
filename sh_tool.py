"""Outil sh : sortie lue par chunks, memoire bornee.

subprocess.Popen + lecture ligne par ligne des stdout/stderr via des threads.
On ne garde qu'une queue bornee (_TAIL_BYTES) de chaque flux : un `cat` de
10 Go ne fera jamais grossir la RAM. Le resultat envoye au modele est ce
suffixe borne, jamais la sortie complete.
"""
import json
import subprocess
import threading

from rich.console import Console

from cfg import AUTO_RUN

console = Console()

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "sh",
            "description": "Run a shell command in /bin/sh",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    }
]

_TAIL_BYTES = 16 * 1024  # queue bornee gardee en memoire par flux


class _Tail:
    """Queue bornee d'un flux : ne conserve que les _TAIL_BYTES derniers octets."""

    def __init__(self, limit=_TAIL_BYTES):
        self._limit = limit
        self._buf = bytearray()
        self._lock = threading.Lock()

    def feed(self, chunk):
        if not chunk:
            return
        with self._lock:
            self._buf.extend(chunk)
            excess = len(self._buf) - self._limit
            if excess > 0:
                del self._buf[:excess]

    def text(self):
        with self._lock:
            return bytes(self._buf).decode("utf-8", "replace")


def _drain(stream, tail):
    try:
        while True:
            chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
            if not chunk:
                break
            tail.feed(chunk)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_sh(cmd, timeout=30):
    if not AUTO_RUN:
        console.print(f"\n[yellow]$ {cmd}[/yellow]")
        ans = input("Execute? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            return json.dumps({"denied": True, "rc": -1, "out": "", "err": "denied"})
    try:
        p = subprocess.Popen(
            ["/bin/sh", "-c", cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except Exception as e:
        return json.dumps({"denied": False, "rc": -1, "out": "", "err": str(e)})
    out_tail, err_tail = _Tail(), _Tail()
    threads = [
        threading.Thread(target=_drain, args=(p.stdout, out_tail), daemon=True),
        threading.Thread(target=_drain, args=(p.stderr, err_tail), daemon=True),
    ]
    for t in threads:
        t.start()
    try:
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        rc = p.wait()
        for t in threads:
            t.join(timeout=1)
        return json.dumps(
            {"denied": False, "rc": rc if rc is not None else -1,
             "out": out_tail.text(), "err": (err_tail.text() + "\n<timeout>").strip()}
        )
    for t in threads:
        t.join(timeout=1)
    return json.dumps(
        {"denied": False, "rc": rc, "out": out_tail.text(), "err": err_tail.text()},
        ensure_ascii=False,
    )
