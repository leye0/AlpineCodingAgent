import sys
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
import cfg
from loop import run_turn

console = Console()
if not cfg.API_KEY:
    console.print("[bold red]Missing OPENROUTER_API_KEY[/bold red]")
    sys.exit(1)

messages = [cfg.SYSTEM_MSG.copy()]
console.print(Panel.fit(f"Model: {cfg.MODEL} | /model <id> | clear | exit", border_style="cyan"))

while True:
    try:
        q = Prompt.ask("\n[bold green]You[/bold green]").strip()
        if not q:
            continue
        low = q.lower()
        if low in ("exit", "quit"):
            break
        if low == "clear":
            messages = [cfg.SYSTEM_MSG.copy()]
            continue
        if low.startswith("/model "):
            cfg.MODEL = q.split(" ", 1)[1].strip()
            console.print(f"Model: {cfg.MODEL}")
            continue
        messages.append({"role": "user", "content": q})
        with console.status("Thinking...", spinner="dots"):
            reply = run_turn(cfg.MODEL, messages)
        console.print(Panel(Markdown(reply or "(empty)"), title="Agent", border_style="blue"))
    except KeyboardInterrupt:
        break
    except Exception as e:
        if messages and messages[-1]["role"] == "user":
            messages.pop()
        console.print(f"[bold red]Error:[/bold red] {e}")
