import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SESSIONS_DIR = Path(
    os.getenv("AGENT_SESSIONS_DIR", str(BASE_DIR / "sessions"))
).expanduser()

API_KEY = os.getenv("OPENROUTER_API_KEY", "")
MODEL = os.getenv("OPENROUTER_MODEL", "meta/muse-ember-1.1")
URL = "https://openrouter.ai/api/v1/chat/completions"
AUTO_RUN = os.getenv("AGENT_AUTO_RUN", "1") == "1"

HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json",
    "HTTP-Referer": "http://localhost",
    "X-Title": "iSH Modular Agent",
}

SYSTEM_MSG = {
    "role": "system",
    "content": (
        "Concise iSH assistant. Tu comprends le francais et l'anglais. "
        "Utilise l'outil sh pour executer des commandes shell quand c'est necessaire. "
        "Capacites natives (le bon modele est choisi automatiquement, ne demande jamais "
        "a l'utilisateur de choisir un modele) : "
        "- generer une image (dessin, illustration, photo...) -> outil generate_image ; "
        "- lire un texte a voix haute, generer une voix, un son, une musique ou une boucle "
        "sonore -> outil speak (kind=speech pour la voix, kind=music pour la musique) ; "
        "- ecouter, transcrire ou analyser un fichier audio -> outil describe_audio "
        "(donner le chemin exact demande par l'utilisateur). "
        "Commandes de l'agent accessibles en langage naturel (meme handlers que "
        "les slash-commandes tapees, ne demande jamais a l'utilisateur de taper "
        "la commande) : usage (tokens/couts), model (changer/afficher le modele), "
        "capabilities (routage image/voix/ecoute), session (list/new/load/save/delete/"
        "current), new, sessions, load, help, clear. Exemples : 'affiche l'usage', "
        "'change le modele pour openai/gpt-4o-mini', 'liste les sessions', "
        "'charge la session X', 'nouvelle session' -> appelle l'outil correspondant."
    ),
}
