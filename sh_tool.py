import json
import subprocess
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

def run_sh(cmd, timeout=30):
    if not AUTO_RUN:
        console.print(f"\n[yellow]$ {cmd}[/yellow]")
        ans = input("Execute? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            return json.dumps({"denied": True, "rc": -1, "out": "", "err": "denied"})
    try:
        p = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return json.dumps({
            "denied": False,
            "rc": p.returncode,
            "out": (p.stdout or "")[-3000:],
            "err": (p.stderr or "")[-1500:],
        })
    except Exception as e:
        return json.dumps({"denied": False, "rc": -1, "out": "", "err": str(e)})
