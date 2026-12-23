import requests
from cfg import HEADERS, URL

SESSION = requests.Session()

def post_chat(model, messages, tools=None, timeout=90):
    body = {"model": model, "messages": messages}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    r = SESSION.post(URL, headers=HEADERS, json=body, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(str(data["error"]))
    return data
