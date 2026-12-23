import json
from api import post_chat
from sh_tool import TOOLS, run_sh

def run_turn(model, messages, max_steps=100):
    for _ in range(max_steps):
        msg = post_chat(model, messages, tools=TOOLS)["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        messages.append({
            "role": "assistant",
            "content": msg.get("content"),
            "tool_calls": calls or None,
        })
        if not calls:
            return msg.get("content") or ""
        for c in calls:
            fn = c.get("function", {})
            raw = fn.get("arguments") or "{}"
            args = json.loads(raw) if isinstance(raw, str) else raw
            res = run_sh(str(args.get("cmd", ""))) if fn.get("name") == "sh" else '{"error":"unknown tool"}'
            messages.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": res})
    return "Max tool steps reached."
