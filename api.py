"""Envoi ET reception en streaming.

- envoi    : corps genere morceau par morceau (generateur passe a requests en
             `data=`), jamais de dict messages ni de json= qui materialiserait tout.
- reception: stream=True + iteration ligne par ligne sur les evenements SSE.
             Au mode non-stream, on lit la reponse par blocs (_CHUNK) en bornant
             la memoire ; le message assistant est assemble au fil des deltas
             puis libere (l'appelant l'ecrit sur disque ligne par ligne).
"""
import json

import requests

from cfg import HEADERS, URL

SESSION = requests.Session()
_CHUNK = 8192


def iter_request_body(model, message_sources, tools=None):
    """Yield le corps JSON morceau par morceau.

    message_sources : iterable de sources, chacune etant soit un dict message,
    soit un iterable de messages (consomme un par un), soit un callable
    renvoyant un iterable de messages. Rien n'est materialise en entier.
    """
    yield b'{"model":' + json.dumps(model).encode("utf-8") + b',"messages":['
    first = True
    for src in message_sources:
        if callable(src):
            src = src()
        if isinstance(src, dict):  # message unique (ex. system)
            items = (src,)
        else:  # iterable de messages, lu un par un depuis le disque
            items = src
        for msg in items:
            if not first:
                yield b","
            first = False
            yield json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    yield b"]"
    if tools:
        yield b',"tools":' + json.dumps(tools, ensure_ascii=False).encode("utf-8")
        yield b',"tool_choice":"auto"'
    tail = ',"stream":true,"stream_options":{"include_usage":true}}'
    yield tail.encode("utf-8")



def _post_stream(model, message_sources, tools=None, timeout=90):
    r = SESSION.post(
        URL,
        headers=HEADERS,
        data=iter_request_body(model, message_sources, tools),
        stream=True,
        timeout=timeout,
    )
    return r


def stream_chat(model, message_sources, tools=None, on_delta=None, timeout=90, on_reasoning=None, should_stop=None):
    """Chat en streaming SSE. on_delta(texte) est rappele au fil des deltas.

    Renvoye le message assistant assemble : {"role":"assistant","content":str,"tool_calls":[...]|None}
    La reponse est lue ligne par ligne (iter_lines), jamais chargee d'un bloc.
    """
    r = _post_stream(model, message_sources, tools, timeout)
    try:
        if r.status_code >= 400:
            # le body OpenRouter contient la cause reelle (ex. "No tool output
            # found for function call ...") : le remonter au lieu du seul code.
            try:
                detail = r.text[:2000]
            except Exception:
                detail = ""
            r.close()
            raise RuntimeError(f"HTTP {r.status_code} {URL} : {detail}")
        content_parts = []
        reasoning_parts = []
        tool_calls = {}  # index -> {"id","type","function":{"name","arguments"}}
        finish_reason = None
        usage = None
        for raw in r.iter_lines():
            if should_stop is not None and should_stop():
                break  # annulation demandee (double ESC) : on arrete proprement
            if not raw:
                continue
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                ev = json.loads(payload)
            except ValueError:
                continue
            if "error" in ev:
                raise RuntimeError(str(ev["error"]))
            if ev.get("usage"):
                usage = ev["usage"]
            for choice in ev.get("choices") or []:
                finish_reason = choice.get("finish_reason") or finish_reason
                delta = choice.get("delta") or choice.get("message") or {}
                reasoning = delta.get("reasoning") or delta.get("reasoning_content") or delta.get("thinking")
                if reasoning:
                    reasoning_parts.append(str(reasoning))
                    if on_reasoning:
                        # SNAPSHOT courant (remplacement), jamais le fragment seul :
                        # l'UI remplace tout le bloc Thinking a chaque delta.
                        on_reasoning("".join(reasoning_parts))
                text = delta.get("content")
                if text:
                    content_parts.append(text)
                    if on_delta:
                        on_delta("".join(content_parts))
                for tc in delta.get("tool_calls") or []:
                    slot = tool_calls.setdefault(
                        tc.get("index", len(tool_calls)),
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    if tc.get("type"):
                        slot["type"] = tc["type"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
        calls = [tool_calls[k] for k in sorted(tool_calls)]
        return {
            "role": "assistant",
            "content": "".join(content_parts),
            "tool_calls": calls or None,
            "_finish_reason": finish_reason,
            "usage": usage,
        }
    finally:
        r.close()


def post_chat_streamed_body(model, message_sources, tools=None, timeout=90):
    """Compat : meme envoi streamé, mais reponse non-stream lue par blocs bornes.

    Conserve pour les appels qui ne veulent pas du SSE. Retourne le dict
    de reponse parse JSON (un seul message assistant : taille bornee par nature).
    """
    body = (b'{"model":' + json.dumps(model).encode("utf-8") + b',"messages":[')
    # on reconstruit le meme generateur, sans "stream":true
    def gen():
        yield body
        first = True
        for src in message_sources:
            if callable(src):
                src = src()
            items = (src,) if isinstance(src, dict) else src
            for msg in items:
                if not first:
                    yield b","
                first = False
                yield json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        yield b"]"
        if tools:
            yield b',"tools":' + json.dumps(tools, ensure_ascii=False).encode("utf-8")
            yield b',"tool_choice":"auto"'
        yield b"}"

    r = SESSION.post(URL, headers=HEADERS, data=gen(), stream=True, timeout=timeout)
    try:
        if r.status_code >= 400:
            try:
                detail = r.text[:2000]
            except Exception:
                detail = ""
            r.close()
            raise RuntimeError(f"HTTP {r.status_code} {URL} : {detail}")
        buf = bytearray()
        for chunk in r.iter_content(_CHUNK):  # lus par blocs, jamais charges d'un bloc
            if chunk:
                buf.extend(chunk)
        data = json.loads(bytes(buf))
        if "error" in data:
            raise RuntimeError(str(data["error"]))
        return data
    finally:
        r.close()
