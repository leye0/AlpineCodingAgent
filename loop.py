"""Boucle d'outils en streaming : l'historique reste sur disque, jamais en RAM.

Chaque tour :
  1. les messages sont relus du .jsonl ligne par ligne et envoyes au modele
     morceau par morceau (api.iter_request_body),
  2. la reponse SSE est affichee au fil des deltas puis APPENDUE au fichier
     (une ligne, fsync immediat) avant l'appel d'outil suivant,
  3. les resultats d'outils sont eux-memes appendus un par un.
Aucun `messages=[...]` en memoire, a aucun moment.
"""
import json

import usage as usage_mod

from api import stream_chat
from sessions import SessionStore, iter_valid_messages
from sh_tool import TOOLS as SH_TOOLS, run_sh
from media import MEDIA_TOOLS, describe_audio, generate_image, speak
from commands import COMMANDS, run_tool as _run_cmd_tool

TOOLS = SH_TOOLS + MEDIA_TOOLS + COMMANDS.tool_schemas()


class TurnCancelled(Exception):
    """Tour annule par l'utilisateur (double ESC) : rien n'est appendu apres."""


def run_turn(model, session_name, store=None, max_steps=100, on_delta=None, on_reasoning=None, on_tool=None, should_stop=None, on_usage=None, ctx=None):
    """Execute un tour complet pour la session `session_name` (fichier .jsonl).

    store    : SessionStore (defaut : lu paresseusement depuis cfg.SESSIONS_DIR)
    on_delta : callback texte affiche en direct pendant la generation
    on_reasoning : callback reasoning/thinking recu (jamais stocke dans l'historique)
    on_tool : callback(nom_outil) notifie avant l'execution d'un outil
    Retourne le contenu texte final assistant ("" si termine par un tool_call).
    """
    if store is None:
        import cfg

        store = SessionStore(cfg.SESSIONS_DIR)
    from cfg import SYSTEM_MSG

    def history():
        yield dict(SYSTEM_MSG)
        # iter_valid_messages ne laisse passer que des paires completes
        # assistant(tool_calls) -> tool : un orphelin au sol (tour annule/
        # kille, crash) ne peut plus provoquer de 400 OpenRouter, meme si
        # sanitize() n'a pas encore ete lance. Buffer borne a un message.
        first = True

        def _raw():
            nonlocal first
            for m in store.iter_messages(session_name):  # relu ligne par ligne
                if first and m.get("role") == "system":
                    first = False
                    continue  # system deja envoye ci-dessus : pas de doublon
                first = False
                yield m

        yield from iter_valid_messages(_raw())

    step = 0
    while step < max_steps:
        step += 1
        msg = stream_chat(
            model,
            [history],
            tools=TOOLS,
            on_delta=on_delta,
            on_reasoning=on_reasoning,
            should_stop=should_stop,
        )
        if should_stop is not None and should_stop():
            # annule avant tout append : rien a nettoyer sur disque
            raise TurnCancelled()
        msg.pop("_finish_reason", None)
        _usage = msg.pop("usage", None)
        store.append_message(session_name, msg)  # une ligne sur disque, avant tout outil
        # journalisation couts/tokens de CET appel (avant les outils eventuels)
        _row = usage_mod.record(model, "chat", usage=_usage, completion_text=msg.get("content") or "")
        if on_usage:
            try:
                on_usage(_row)
            except Exception:
                pass
        calls = msg.get("tool_calls") or []
        if not calls:
            return msg.get("content") or ""
        for c in calls:
            if should_stop is not None and should_stop():
                # annulation EN PLEINE boucle d'outils : l'assistant deja
                # appendu sur disque deviendrait orphelin (ses reponses tool
                # n'arriveront jamais) -> on le retire, sinon 400 a vie.
                store.truncate_last_if_incomplete_toolcall(session_name)
                raise TurnCancelled()
            fn = c.get("function", {})
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                args = {}
            name = fn.get("name")
            if on_tool:
                on_tool(name or "outil")
            if name == "sh":
                res = run_sh(str(args.get("cmd", "")))
            elif name == "generate_image":
                res = generate_image(str(args.get("prompt", "")))
            elif name == "speak":
                res = speak(str(args.get("text", "")), voice=args.get("voice"), kind=str(args.get("kind") or "speech"))
            elif name == "describe_audio":
                res = describe_audio(str(args.get("path", "")), question=args.get("question"))
            elif ctx is not None and COMMANDS.get(name) is not None:
                # Slash-commande invoquee par le modele en langage naturel :
                # meme handler que la commande tapee (commands.py).
                res = _run_cmd_tool(name, ctx, args)
            else:
                res = '{"error":"unknown tool"}'
            store.append_message(
                session_name,
                {"role": "tool", "tool_call_id": c.get("id", ""), "content": res},
            )
    return "Max tool steps reached."
