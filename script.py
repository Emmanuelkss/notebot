import datetime as dt
import difflib
import json
import logging
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import anthropic

try:
    from pypdf import PdfReader
except ImportError:  # pypdf est optionnel : sans lui, les PDF sont listés mais pas lus
    PdfReader = None

# pypdf écrit des avertissements techniques dans la console pour les PDF imparfaits ;
# NoteBot gère déjà ces cas et affiche son propre message.
logging.getLogger("pypdf").setLevel(logging.ERROR)

MODELE = os.environ.get("NOTEBOT_MODELE", "claude-sonnet-5-5")
DOSSIER = Path(os.environ.get("NOTEBOT_NOTES", Path(__file__).parent / "notes")).resolve()
FICHES = Path(os.environ.get("NOTEBOT_FICHES", Path(__file__).parent / "fiches")).resolve()
CONVERSATIONS = Path(os.environ.get("NOTEBOT_CONVERSATIONS", Path(__file__).parent / "conversations")).resolve()
CARTES = Path(os.environ.get("NOTEBOT_CARTES", Path(__file__).parent / "cartes")).resolve()
REGLAGES = Path(os.environ.get("NOTEBOT_REGLAGES", Path(__file__).parent / "reglages.json")).resolve()
HISTORIQUE = Path(os.environ.get("NOTEBOT_HISTORIQUE", Path(__file__).parent / ".notebot_historique")).resolve()
GLOSSAIRES = Path(os.environ.get("NOTEBOT_GLOSSAIRES", Path(__file__).parent / "glossaires")).resolve()
EXAMENS = Path(os.environ.get("NOTEBOT_EXAMENS", Path(__file__).parent / "examens.json")).resolve()
ACTIVITE = Path(os.environ.get("NOTEBOT_ACTIVITE", Path(__file__).parent / "activite.json")).resolve()
ERREURS = Path(os.environ.get("NOTEBOT_ERREURS", Path(__file__).parent / "erreurs.json")).resolve()
PROGRES = Path(os.environ.get("NOTEBOT_PROGRES", Path(__file__).parent / "progres.json")).resolve()
MAX_TOURS = 10
MAX_TOKENS = 2048
MAX_TOKENS_FICHE = 4096
MAX_QUESTIONS = 20
MAX_CARACTERES = 20000
MAX_RESULTATS = 50
EXTENSIONS = {".txt", ".md", ".pdf", ".docx", ".pptx"}
MAX_OCTETS_XML = 50 * 1024 ** 2  # taille maximale d'une partie XML décompressée d'un .docx ou .pptx
QUIZ_QUESTIONS = 5
EXAMEN_QUESTIONS = 10
EXAMEN_MINUTES = 20
NB_CARTES = 10
VERDICTS = {"correct": 1.0, "partiel": 0.5, "incorrect": 0.0}

SYSTEME = (
    "Tu es NoteBot, un assistant qui aide un étudiant à réviser. "
    "Avant de répondre, consulte ses notes avec les outils disponibles. "
    "Indique le fichier sur lequel tu t'appuies. "
    "Si l'information n'est pas dans ses notes, dis-le clairement avant de répondre avec tes connaissances. "
    "Réponds dans la langue de l'étudiant."
)


def systeme():
    """Consignes envoyées à Claude, avec le cours actif s'il y en a un."""
    if not COURS:
        return SYSTEME
    return (SYSTEME + f" L'étudiant révise en ce moment le cours « {COURS} » : seules les notes de ce cours "
            "sont accessibles avec les outils. Si sa question porte sur un autre cours, dis-lui qu'il peut "
            "taper 'cours tous' pour accéder à toutes ses notes.")

OUTILS = [
    {
        "name": "lister_fichiers",
        "description": "Liste les fichiers de notes disponibles (.txt, .md, .pdf, .docx et .pptx), sous-dossiers compris. "
                       "Les notes rangées dans un sous-dossier apparaissent avec leur chemin, ex. 'INF1120/pointeurs.txt'.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "lire_fichier",
        "description": "Retourne le contenu complet d'un fichier de notes. Pour un PDF, le texte est découpé avec des marqueurs [Page N] ; "
                       "pour une présentation .pptx, avec des marqueurs [Diapo N].",
        "input_schema": {
            "type": "object",
            "properties": {"nom": {"type": "string", "description": "Nom du fichier tel que donné par lister_fichiers, ex. 'pointeurs.txt' ou 'INF1120/chapitre2.pdf'"}},
            "required": ["nom"],
        },
    },
    {
        "name": "chercher",
        "description": "Cherche un mot ou une expression dans toutes les notes et retourne les lignes trouvées avec leur fichier et leur numéro de ligne (ou de page pour un PDF).",
        "input_schema": {
            "type": "object",
            "properties": {"texte": {"type": "string", "description": "Mot ou expression à chercher (insensible à la casse)"}},
            "required": ["texte"],
        },
    },
]


class TropDEtapes(RuntimeError):
    pass


class ErreurLecture(Exception):
    """Une note existe mais son texte ne peut pas être extrait (PDF protégé, corrompu, etc.)."""


def nom_note(chemin):
    """Nom d'une note relatif au dossier des notes, avec des « / » : 'INF1120/pointeurs.txt'."""
    return chemin.relative_to(DOSSIER).as_posix()


# Cours actif : chemin d'un sous-dossier de notes/ (ex. 'INF1120'), ou None pour toutes les notes.
# Changé avec la commande 'cours'.
COURS = None


def dossier_actif():
    return DOSSIER / COURS if COURS else DOSSIER


def note_autorisee(chemin, limiter_au_cours=True):
    """Vrai si `chemin` (déjà résolu) est une note que NoteBot a le droit de lire : dans le dossier
    des notes (sous-dossiers compris), avec une extension prise en charge, sans dossier ou fichier
    caché. Un lien qui mène hors du dossier des notes est refusé, car `resolve()` suit les liens.
    Si un cours est actif, la note doit aussi être dans le dossier de ce cours."""
    if not chemin.is_relative_to(DOSSIER) or chemin == DOSSIER:
        return False
    if any(partie.startswith(".") for partie in chemin.relative_to(DOSSIER).parts):
        return False
    if limiter_au_cours and COURS and not chemin.is_relative_to(dossier_actif().resolve()):
        return False
    return chemin.suffix.lower() in EXTENSIONS


def fichiers_notes():
    """Toutes les notes du cours actif (ou de tout le dossier), sous-dossiers compris, triées par chemin."""
    if not dossier_actif().is_dir():
        return []
    notes = []
    for fichier in dossier_actif().rglob("*"):
        try:
            if fichier.is_file() and note_autorisee(fichier.resolve()):
                notes.append(fichier)
        except OSError:
            continue  # lien cassé ou fichier inaccessible
    return sorted(notes, key=lambda f: nom_note(f).lower())


# --------------------------------------------------------------------------
# Lecture des notes : texte brut ou PDF (avec cache, car extraire un PDF est lent)
# --------------------------------------------------------------------------

_cache_documents = {}  # chemin -> (date de modification, texte extrait ou ErreurLecture)


def en_cache(chemin, extraire):
    """Appelle `extraire(chemin)` et garde le résultat tant que le fichier n'est pas modifié,
    pour que `chercher` reste rapide. Les échecs sont gardés aussi : un fichier abîmé n'est pas relu
    à chaque recherche."""
    date = chemin.stat().st_mtime
    garde = _cache_documents.get(chemin)
    if garde is None or garde[0] != date:
        try:
            resultat = extraire(chemin)
        except ErreurLecture as erreur:
            resultat = erreur
        except Exception as erreur:  # les fichiers abîmés lèvent des erreurs variées
            resultat = ErreurLecture(f"impossible de lire '{chemin.name}' ({erreur}).")
        garde = _cache_documents[chemin] = (date, resultat)
    if isinstance(garde[1], ErreurLecture):
        raise garde[1]
    return garde[1]


def _extraire_pdf(chemin):
    lecteur = PdfReader(chemin)
    if lecteur.is_encrypted and not lecteur.decrypt(""):
        raise ErreurLecture(f"'{chemin.name}' est protégé par un mot de passe.")
    return [(page.extract_text() or "").strip() for page in lecteur.pages]


def pages_pdf(chemin):
    """Retourne la liste du texte de chaque page d'un PDF."""
    if PdfReader is None:
        raise ErreurLecture("lire les PDF demande le module pypdf. Installe-le avec : pip install pypdf")
    return en_cache(chemin, _extraire_pdf)


# Espaces de noms XML d'Office (Word : w, PowerPoint : a pour le texte, p pour les diapositives)
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _xml_office(archive, nom, chemin):
    """Lit une partie XML d'un fichier Office (une archive ZIP), en refusant les parties démesurées."""
    infos = archive.getinfo(nom)
    if infos.file_size > MAX_OCTETS_XML:
        raise ErreurLecture(f"'{chemin.name}' est trop volumineux pour être lu.")
    return ET.fromstring(archive.read(nom))


def _ouvrir_office(chemin, type_fichier):
    try:
        return zipfile.ZipFile(chemin)
    except zipfile.BadZipFile:
        raise ErreurLecture(f"'{chemin.name}' n'est pas un fichier {type_fichier} valide. "
                            "Les anciens formats .doc et .ppt ne sont pas pris en charge : enregistre-le "
                            "en .docx ou .pptx.") from None


def _extraire_docx(chemin):
    """Texte d'un document Word : un paragraphe par ligne, tableaux compris."""
    with _ouvrir_office(chemin, "Word") as archive:
        try:
            racine = _xml_office(archive, "word/document.xml", chemin)
        except KeyError:
            raise ErreurLecture(f"'{chemin.name}' n'est pas un fichier Word valide.") from None
    paragraphes = []
    for paragraphe in racine.iter(f"{W}p"):
        morceaux = []
        for element in paragraphe.iter():
            if element.tag == f"{W}t":
                morceaux.append(element.text or "")
            elif element.tag == f"{W}tab":
                morceaux.append("\t")
            elif element.tag in (f"{W}br", f"{W}cr"):
                morceaux.append("\n")
        paragraphes.append("".join(morceaux).rstrip())
    return "\n".join(paragraphes).strip()


def _extraire_pptx(chemin):
    """Texte de chaque diapositive d'une présentation PowerPoint, dans l'ordre des diapositives."""
    with _ouvrir_office(chemin, "PowerPoint") as archive:
        diapos = _ordre_diapos(archive, chemin)
        if not diapos:
            raise ErreurLecture(f"'{chemin.name}' ne contient aucune diapositive.")
        textes = []
        for nom in diapos:
            racine = _xml_office(archive, nom, chemin)
            lignes = ["".join(t.text or "" for t in p.iter(f"{A}t")).strip() for p in racine.iter(f"{A}p")]
            textes.append("\n".join(ligne for ligne in lignes if ligne))
    return textes


def _ordre_diapos(archive, chemin):
    """Noms des diapositives dans l'ordre de la présentation (lu dans presentation.xml).
    Si cet ordre est illisible, on se rabat sur les numéros des fichiers slide1.xml, slide2.xml..."""
    noms = set(archive.namelist())
    try:
        presentation = _xml_office(archive, "ppt/presentation.xml", chemin)
        liens = _xml_office(archive, "ppt/_rels/presentation.xml.rels", chemin)
        cibles = {lien.get("Id"): lien.get("Target", "") for lien in liens.iter(f"{REL}Relationship")}
        ordre = []
        for diapo in presentation.iter(f"{P}sldId"):
            cible = cibles.get(diapo.get(f"{R}id"), "").lstrip("/")
            nom = cible if cible.startswith("ppt/") else f"ppt/{cible}"
            if nom in noms:
                ordre.append(nom)
        if ordre:
            return ordre
    except (KeyError, ET.ParseError):
        pass
    numerotees = []
    for nom in noms:
        trouve = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", nom)
        if trouve:
            numerotees.append((int(trouve.group(1)), nom))
    return [nom for _, nom in sorted(numerotees)]


def diapos_pptx(chemin):
    return en_cache(chemin, _extraire_pptx)


def texte_docx(chemin):
    return en_cache(chemin, _extraire_docx)


# Pour les notes découpées en morceaux : extension -> (mot pour un morceau, fonction de lecture)
DECOUPAGES = {".pdf": ("page", pages_pdf), ".pptx": ("diapo", diapos_pptx)}


def sections(chemin):
    """Découpe une note en sections : une par page pour un PDF, une par diapositive pour un .pptx,
    une seule sinon. Retourne une liste de (étiquette comme 'page 3' ou 'diapo 2', ou None ; texte)."""
    extension = chemin.suffix.lower()
    if extension in DECOUPAGES:
        mot, lire = DECOUPAGES[extension]
        return [(f"{mot} {numero}", texte) for numero, texte in enumerate(lire(chemin), start=1)]
    if extension == ".docx":
        return [(None, texte_docx(chemin))]
    return [(None, chemin.read_text(encoding="utf-8", errors="replace"))]


def texte_note(chemin):
    morceaux = sections(chemin)
    extension = chemin.suffix.lower()
    if not any(texte for _, texte in morceaux):
        if extension == ".pdf":
            raise ErreurLecture(
                f"aucun texte trouvé dans '{chemin.name}'. C'est sans doute un PDF numérisé (des images) : "
                "il faudrait d'abord le passer dans un logiciel de reconnaissance de texte (OCR)."
            )
        if extension in (".pptx", ".docx"):
            raise ErreurLecture(f"aucun texte trouvé dans '{chemin.name}' : il ne contient peut-être que des images.")
    if extension not in DECOUPAGES:
        return morceaux[0][1]
    return "\n\n".join(f"[{etiquette.capitalize()}]\n{texte}" for etiquette, texte in morceaux)


def lister_fichiers():
    noms = [nom_note(f) for f in fichiers_notes()]
    if noms:
        return "\n".join(noms)
    return f"Aucune note disponible dans le cours « {COURS} »." if COURS else "Aucune note disponible."


def resoudre_note(nom):
    """Nom canonique ('INF1120/pointeurs.txt') de la note que lire_fichier ouvrirait pour `nom`, ou None."""
    if not nom.strip():
        return None
    chemin = (DOSSIER / nom).resolve()
    if chemin.is_file() and note_autorisee(chemin):
        return nom_note(chemin)
    if "/" in nom or "\\" in nom:
        return None
    homonymes = [f for f in fichiers_notes() if f.name.lower() == Path(nom).name.lower()]
    return nom_note(homonymes[0].resolve()) if len(homonymes) == 1 else None


def lire_fichier(nom):
    chemin = (DOSSIER / nom).resolve()
    if not note_autorisee(chemin, limiter_au_cours=False):
        return "Erreur : fichier non autorisé."
    if chemin.is_file() and not note_autorisee(chemin):
        return (f"Erreur : '{nom}' ne fait pas partie du cours actif « {COURS} ». "
                "L'étudiant peut taper 'cours tous' pour accéder à toutes ses notes.")
    if not chemin.is_file():
        # Nom donné sans son dossier (ex. 'pointeurs.txt' pour 'INF1120/pointeurs.txt') :
        # on le retrouve s'il n'y a aucune ambiguïté.
        homonymes = [f for f in fichiers_notes() if f.name.lower() == Path(nom).name.lower()]
        if "/" not in nom and "\\" not in nom and len(homonymes) == 1:
            chemin = homonymes[0].resolve()
        elif len(homonymes) > 1:
            return (f"Erreur : plusieurs notes s'appellent '{Path(nom).name}' : "
                    f"{', '.join(nom_note(f) for f in homonymes)}. Précise le dossier.")
        else:
            return f"Erreur : '{nom}' n'existe pas."
    texte = texte_note(chemin)
    if len(texte) > MAX_CARACTERES:
        return texte[:MAX_CARACTERES] + "\n[... contenu tronqué]"
    return texte


def chercher(texte):
    cible = texte.strip().lower()
    if not cible:
        return "Erreur : texte de recherche vide."
    resultats = []
    illisibles = []
    for fichier in fichiers_notes():
        try:
            morceaux = sections(fichier)
        except ErreurLecture:
            illisibles.append(nom_note(fichier))
            continue
        for page, contenu in morceaux:
            for numero, ligne in enumerate(contenu.splitlines(), start=1):
                if cible in ligne.lower():
                    position = page or str(numero)
                    resultats.append(f"{nom_note(fichier)}:{position}: {ligne.strip()}")
                    if len(resultats) >= MAX_RESULTATS:
                        return "\n".join(resultats) + f"\n[... limité aux {MAX_RESULTATS} premiers résultats]"
    texte_final = "\n".join(resultats) if resultats else f"Aucun résultat pour '{texte}'."
    if illisibles:
        texte_final += f"\n[Fichiers non lus : {', '.join(illisibles)}]"
    return texte_final


# --------------------------------------------------------------------------
# Commandes rapides : 'notes' et 'cherche' fonctionnent sans appel à l'API
# --------------------------------------------------------------------------

def taille_lisible(octets):
    for unite, taille in (("Mo", 1024 ** 2), ("Ko", 1024)):
        if octets >= taille:
            return f"{octets / taille:.1f} {unite}".replace(".", ",")
    return f"{octets} o"


def resume_notes():
    """Liste les notes avec leur taille, leur date de modification et, pour un PDF ou un .pptx,
    son nombre de pages ou de diapositives."""
    fichiers = fichiers_notes()
    if not fichiers:
        return f"Aucune note pour l'instant. Ajoute des fichiers .txt, .md, .pdf, .docx ou .pptx dans : {dossier_actif()}"
    lignes = [f"{len(fichiers)} note{'s' if len(fichiers) > 1 else ''} dans {dossier_actif()} :", ""]
    for chemin in fichiers:
        infos = chemin.stat()
        details = [taille_lisible(infos.st_size),
                   f"modifié le {dt.datetime.fromtimestamp(infos.st_mtime):%d/%m/%Y}"]
        extension = chemin.suffix.lower()
        try:
            if extension in DECOUPAGES:
                mot, lire = DECOUPAGES[extension]
                pages = lire(chemin)
                details.insert(0, pluriel(len(pages), mot))
                if not any(pages):
                    details.append("aucun texte (PDF numérisé ?)" if extension == ".pdf" else "aucun texte (images ?)")
            elif extension == ".docx" and not texte_docx(chemin):
                details.append("aucun texte (images ?)")
        except ErreurLecture as erreur:
            details.append(f"illisible : {erreur}")
        lignes.append(f"- {nom_note(chemin)} ({', '.join(details)})")
    return "\n".join(lignes)


def recherche_rapide(texte):
    """Lance l'outil `chercher` directement, et aide l'étudiant si rien n'est trouvé."""
    texte = texte.strip()
    if not texte:
        return "Précise ce que tu cherches, par exemple : cherche nullptr"
    resultat = chercher(texte)
    if resultat.startswith("Aucun résultat"):
        resultat += ("\nAstuce : 'cherche' trouve le texte exact. Essaie un mot plus court, "
                     "ou pose ta question sans 'cherche' devant pour que NoteBot t'aide.")
    return resultat


ACTIONS = {
    "lister_fichiers": lister_fichiers,
    "lire_fichier": lire_fichier,
    "chercher": chercher,
}


def executer_outil(nom, arguments):
    action = ACTIONS.get(nom)
    if action is None:
        return f"Erreur : outil inconnu '{nom}'."
    try:
        return action(**arguments)
    except ErreurLecture as erreur:
        return f"Erreur : {erreur}"
    except (TypeError, OSError) as erreur:
        return f"Erreur : {erreur}"


# --------------------------------------------------------------------------
# Consommation : tokens utilisés depuis le lancement de NoteBot
# --------------------------------------------------------------------------

def prix_env(nom):
    """Lit un prix en dollars par million de tokens (ex. '3' ou '3,5'). None si absent ou invalide."""
    valeur = os.environ.get(nom, "").strip().replace(",", ".")
    try:
        prix = float(valeur)
    except ValueError:
        return None
    return prix if prix >= 0 else None


class Consommation:
    """Additionne les tokens de chaque appel à l'API pendant la séance."""

    def __init__(self):
        self.appels = 0
        self.entree = 0
        self.sortie = 0

    def ajouter(self, usage):
        self.appels += 1
        if usage is not None:
            self.entree += (getattr(usage, "input_tokens", 0) or 0)
            # Les tokens lus ou écrits en cache comptent aussi comme tokens d'entrée
            self.entree += (getattr(usage, "cache_read_input_tokens", 0) or 0)
            self.entree += (getattr(usage, "cache_creation_input_tokens", 0) or 0)
            self.sortie += (getattr(usage, "output_tokens", 0) or 0)

    def cout(self, prix_entree, prix_sortie):
        """Coût estimé en dollars, avec des prix en dollars par million de tokens."""
        return (self.entree * prix_entree + self.sortie * prix_sortie) / 1_000_000

    def resume(self, prix_entree=None, prix_sortie=None):
        if not self.appels:
            return "Aucun appel à l'API pour l'instant dans cette séance."
        nombre = lambda n: f"{n:,}".replace(",", " ")
        lignes = [
            f"Consommation de la séance ({MODELE}) :",
            f"- {self.appels} appel{'s' if self.appels > 1 else ''} à l'API",
            f"- {nombre(self.entree)} tokens envoyés (notes, historique, questions)",
            f"- {nombre(self.sortie)} tokens générés (réponses)",
        ]
        if prix_entree is not None and prix_sortie is not None:
            lignes.append(f"- Coût estimé : {self.cout(prix_entree, prix_sortie):.4f} $".replace(".", ","))
        else:
            lignes.append("Pour voir un coût estimé, indique les prix de ton modèle (en $ par million de tokens) "
                          "avec NOTEBOT_PRIX_ENTREE et NOTEBOT_PRIX_SORTIE.")
        return "\n".join(lignes)


CONSOMMATION = Consommation()


def repondre(messages, client, max_tokens=MAX_TOKENS):
    outils_utilises = []
    for _ in range(MAX_TOURS):
        reponse = client.messages.create(
            model=MODELE,
            max_tokens=max_tokens,
            system=systeme(),
            tools=OUTILS,
            messages=messages,
        )
        CONSOMMATION.ajouter(getattr(reponse, "usage", None))
        if reponse.stop_reason != "tool_use":
            # Réponse finale. Si elle a été coupée (max_tokens) pendant un appel d'outil, le
            # bloc tool_use n'a jamais de tool_result : le garder dans l'historique ferait
            # échouer toutes les questions suivantes. On ne conserve donc que le texte.
            textes = [bloc for bloc in reponse.content if bloc.type == "text"]
            texte = "".join(bloc.text for bloc in textes)
            if reponse.stop_reason == "max_tokens":
                texte = (texte.rstrip() + "\n\n[Réponse coupée : limite de longueur atteinte. "
                         "Demande la suite ou pose une question plus précise.]").lstrip()
            messages.append({"role": "assistant", "content": textes or texte or "(réponse vide)"})
            return texte, outils_utilises

        messages.append({"role": "assistant", "content": reponse.content})

        resultats = []
        for bloc in reponse.content:
            if bloc.type == "tool_use":
                outils_utilises.append({"nom": bloc.name, "arguments": bloc.input})
                resultats.append({
                    "type": "tool_result",
                    "tool_use_id": bloc.id,
                    "content": executer_outil(bloc.name, bloc.input),
                })
        messages.append({"role": "user", "content": resultats})

    raise TropDEtapes(f"Aucune réponse finale après {MAX_TOURS} étapes.")


class Conversation:
    def __init__(self, client):
        self.client = client
        self.messages = []
        self.verrou = threading.Lock()
        self.notes_lues = []  # notes ouvertes avec lire_fichier, dans l'ordre (pour la couverture)

    def envoyer(self, question):
        with self.verrou:
            self._limiter_historique()
            debut = len(self.messages)
            self.messages.append({"role": "user", "content": question})
            try:
                texte, outils = repondre(self.messages, self.client)
            except Exception:
                del self.messages[debut:]
                raise
            for outil in outils:
                if outil["nom"] == "lire_fichier":
                    nom = resoudre_note(str(outil["arguments"].get("nom", "")))
                    if nom:
                        self.notes_lues.append(nom)
            return texte, outils

    def notes_depuis(self, repere):
        """Notes lues depuis `repere` (une valeur de len(notes_lues)), sans doublon, dans l'ordre."""
        return list(dict.fromkeys(self.notes_lues[repere:]))

    def echanges(self):
        """Retourne la conversation sous forme de [(message de l'étudiant, réponse finale de NoteBot)]."""
        with self.verrou:
            return echanges(self.messages)

    def reinitialiser(self):
        with self.verrou:
            self.messages.clear()

    def _limiter_historique(self):
        debuts = [i for i, m in enumerate(self.messages) if m["role"] == "user" and isinstance(m["content"], str)]
        if len(debuts) >= MAX_QUESTIONS:
            del self.messages[:debuts[len(debuts) - MAX_QUESTIONS + 1]]


# --------------------------------------------------------------------------
# Export : enregistre la conversation dans un fichier Markdown
# --------------------------------------------------------------------------

def texte_message(contenu):
    """Extrait le texte d'un message : une chaîne, ou une liste de blocs (objets de l'API ou dict)."""
    if isinstance(contenu, str):
        return contenu
    morceaux = []
    for bloc in contenu:
        if isinstance(bloc, dict):
            if bloc.get("type") == "text":
                morceaux.append(bloc.get("text", ""))
        elif getattr(bloc, "type", None) == "text":
            morceaux.append(bloc.text)
    return "".join(morceaux)


def echanges(messages):
    """Regroupe l'historique en (question, réponse). Les appels d'outils sont ignorés : pour chaque
    question, on garde seulement le dernier message de NoteBot, c'est-à-dire sa réponse finale."""
    resultat = []
    for message in messages:
        if message["role"] == "user" and isinstance(message["content"], str):
            resultat.append([message["content"], ""])
        elif message["role"] == "assistant" and resultat:
            resultat[-1][1] = texte_message(message["content"])
    return [(question, reponse) for question, reponse in resultat]


def question_affichee(question):
    """Remplace les consignes internes du quiz par un texte lisible dans l'export."""
    if question.startswith("Mode QCM : "):
        trouve = re.match(r"Mode QCM : prépare (\d+) questions à choix multiples (sur « (.+?) »)?", question)
        sujet = f" sur « {trouve.group(3)} »" if trouve and trouve.group(3) else ""
        return f"*QCM{sujet}*"
    if question.startswith("Méthode Feynman : "):
        trouve = re.search(r"« (.+?) ».*?Mon explication :\n(.*?)\n\nConsulte d'abord", question, re.DOTALL)
        return f"*Méthode Feynman : {trouve.group(1)}*\n\n{trouve.group(2)}" if trouve else "*Méthode Feynman*"
    if question.startswith("Mode examen : "):
        return "*Examen blanc : mes réponses à corriger*"
    if question.startswith("Mode quiz, question "):
        numero = re.match(r"Mode quiz, question (\d+ sur \d+)", question)
        return f"*Quiz : question {numero.group(1)}*" if numero else "*Quiz*"
    if question.startswith("Ma réponse : "):
        return "Ma réponse : " + question[len("Ma réponse : "):].split("\n", 1)[0]
    return question


def conversation_markdown(liste, date=None):
    date = date or dt.datetime.now()
    lignes = [f"# Conversation NoteBot du {date:%d/%m/%Y à %H:%M}", ""]
    for question, reponse in liste:
        lignes += ["## Toi", "", question_affichee(question), "", "## NoteBot", "",
                   reponse.strip() or "*(pas de réponse)*", ""]
    return "\n".join(lignes)


def exporter_conversation(conversation, dossier=None, date=None):
    """Enregistre la conversation dans <dossier>/AAAA-MM-JJ_HHhMM.md.
    Retourne le chemin créé, ou None si la conversation est vide."""
    liste = conversation.echanges()
    if not liste:
        return None
    dossier = dossier or CONVERSATIONS
    date = date or dt.datetime.now()
    dossier.mkdir(parents=True, exist_ok=True)
    chemin = chemin_libre(f"{date:%Y-%m-%d_%Hh%M}", dossier)
    chemin.write_text(conversation_markdown(liste, date), encoding="utf-8")
    return chemin


# --------------------------------------------------------------------------
# Mode quiz : NoteBot pose des questions tirées des notes et corrige
# --------------------------------------------------------------------------

# Consignes ajoutées selon le niveau choisi : 'quiz facile <sujet>' ou 'quiz difficile <sujet>'
NIVEAUX = {
    "facile": {
        "question": "Niveau facile : demande une définition ou un fait qui se trouve tel quel dans mes notes.",
        "correction": "Sois indulgent : si l'idée principale est là, compte la réponse comme correcte.",
    },
    "normal": {"question": "", "correction": ""},
    "difficile": {
        "question": ("Niveau difficile : pose une question qui demande de comprendre ou d'appliquer "
                     "(expliquer pourquoi, comparer deux notions, prévoir le résultat d'un exemple), "
                     "pas seulement de réciter."),
        "correction": "Sois exigeant : une réponse juste mais incomplète ou imprécise est « partiel ».",
    },
}
NIVEAU_PAR_DEFAUT = "normal"
NIVEAU_QUIZ = NIVEAU_PAR_DEFAUT  # niveau d'un quiz lancé sans niveau ; modifiable avec 'reglages niveau'


def lire_commande_quiz(arguments):
    """Sépare le niveau et le sujet : 'difficile les AVL' -> ('difficile', 'les AVL')."""
    premier, _, reste = arguments.strip().partition(" ")
    if premier.lower() in NIVEAUX:
        return premier.lower(), reste.strip()
    return NIVEAU_QUIZ, arguments.strip()


def demande_question(numero, total, sujet, niveau=NIVEAU_PAR_DEFAUT):
    portee = f"sur « {sujet} »" if sujet else "sur un sujet de mes notes de ton choix"
    consigne = NIVEAUX[niveau]["question"]
    return (
        f"Mode quiz, question {numero} sur {total}, {portee}. "
        "Consulte mes notes avec les outils, puis pose-moi UNE seule question courte "
        "dont la réponse se trouve dans mes notes. Ne donne pas la réponse, "
        "et ne répète pas une question déjà posée dans ce quiz."
        + (f" {consigne}" if consigne else "")
    )


def demande_correction(reponse, niveau=NIVEAU_PAR_DEFAUT):
    consigne = NIVEAUX[niveau]["correction"]
    return (
        f"Ma réponse : {reponse}\n"
        "Corrige-la en t'appuyant sur mes notes. Commence ta réponse EXACTEMENT par "
        "une de ces lignes : « Verdict : correct », « Verdict : partiel » ou "
        "« Verdict : incorrect ». Ensuite, donne la bonne réponse en deux ou trois "
        "phrases et cite le fichier."
        + (f" {consigne}" if consigne else "")
    )


def lire_verdict(texte):
    """Retourne 'correct', 'partiel', 'incorrect', ou None si le verdict est absent."""
    trouve = re.search(r"verdict\s*:\s*\**\s*(correct|partiel|incorrect)", texte, re.IGNORECASE)
    return trouve.group(1).lower() if trouve else None


def points_quiz(verdicts):
    """Retourne (points, nombre de réponses notées). Les verdicts absents ne comptent pas."""
    notes = [VERDICTS[v] for v in verdicts if v in VERDICTS]
    return sum(notes), len(notes)


def resume_score(verdicts):
    points, total = points_quiz(verdicts)
    if not total:
        return "Quiz terminé : aucune réponse notée."
    pourcentage = round(100 * points / total)
    affichage = f"{points:g}/{total}"
    if pourcentage == 100:
        bilan = "Parfait, tu maîtrises ce sujet !"
    elif pourcentage >= 60:
        bilan = "Bon travail. Relis les points marqués partiel ou incorrect."
    else:
        bilan = "Ce sujet mérite encore une révision. Relis tes notes puis refais un quiz."
    return f"Quiz terminé : {affichage} ({pourcentage} %). {bilan}"


def lancer_quiz(conversation, sujet="", nombre=QUIZ_QUESTIONS, demander=input, afficher=print,
                niveau=NIVEAU_PAR_DEFAUT):
    """Pose `nombre` questions tirées des notes, corrige chaque réponse et affiche le score.

    `demander` et `afficher` remplacent input/print (utile pour les tests ou une interface).
    Tape 'stop' pendant le quiz pour l'arrêter. Retourne la liste des verdicts.
    """
    verdicts = []
    titre_niveau = "" if niveau == NIVEAU_PAR_DEFAUT else f" (niveau {niveau})"
    afficher(f"\nQuiz de {pluriel(nombre, 'question')}{f' sur « {sujet} »' if sujet else ''}{titre_niveau}. "
             "Tape 'stop' pour arrêter.")
    for numero in range(1, nombre + 1):
        question, _ = conversation.envoyer(demande_question(numero, nombre, sujet, niveau))
        afficher(f"\nQuestion {numero}/{nombre} : {question}")
        try:
            reponse = demander("Ta réponse : ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if reponse.lower() in ("stop", "quitter", "q"):
            break
        if not reponse:
            reponse = "je ne sais pas"
        correction, _ = conversation.envoyer(demande_correction(reponse, niveau))
        verdict = lire_verdict(correction)
        verdicts.append(verdict)
        if verdict in ("partiel", "incorrect"):
            noter_erreur(question, correction, sujet or COURS or "")
        afficher(f"\nNoteBot : {correction}")
    afficher("\n" + resume_score(verdicts))
    return verdicts


# --------------------------------------------------------------------------
# Examen blanc : questions de plus en plus difficiles, chronométrées, corrigées à la fin
# --------------------------------------------------------------------------

def niveau_examen(numero, total):
    """Premier tiers facile, dernier tiers difficile, le reste normal."""
    tiers = total / 3
    if numero <= round(tiers):
        return "facile"
    if numero > total - round(tiers):
        return "difficile"
    return "normal"


def lire_commande_examen(arguments):
    """'examen', 'examen 30', 'examen AVL' ou 'examen 30 AVL' -> (minutes, sujet)."""
    premier, _, reste = arguments.strip().partition(" ")
    if premier.isdigit() and int(premier) > 0:
        return int(premier), reste.strip()
    return EXAMEN_MINUTES, arguments.strip()


def demande_correction_examen(copie):
    """`copie` : liste de (numéro, question, réponse, niveau)."""
    lignes = ["Mode examen : voici mes réponses. Corrige chaque question en t'appuyant sur mes notes.", ""]
    for numero, question, reponse, niveau in copie:
        lignes += [f"Question {numero} (niveau {niveau}) : {question}", f"Ma réponse : {reponse}", ""]
    lignes.append(
        "Pour CHAQUE question, dans l'ordre, commence par une ligne EXACTEMENT de la forme "
        "« Question N — Verdict : correct », « Question N — Verdict : partiel » ou "
        "« Question N — Verdict : incorrect », puis donne la bonne réponse en une ou deux phrases en citant le fichier. "
        "Sois indulgent pour les questions faciles et exigeant pour les difficiles. "
        "Termine par deux ou trois phrases sur les notions à retravailler en priorité."
    )
    return "\n".join(lignes)


def lire_verdicts_examen(texte, total):
    """Retourne un verdict par question (None si la correction n'en donne pas)."""
    verdicts = [None] * total
    for numero, verdict in re.findall(
            r"Question\s*(\d+)[^\n]*?Verdict\s*\**\s*:\s*\**\s*(correct|partiel|incorrect)", texte, re.IGNORECASE):
        if 1 <= int(numero) <= total and verdicts[int(numero) - 1] is None:
            verdicts[int(numero) - 1] = verdict.lower()
    return verdicts


def sections_examen(texte):
    """Découpe la correction d'un examen en {numéro de question: texte de sa correction}."""
    reperes = list(re.finditer(r"^[*\s]*Question\s*(\d+)[^\n]*?Verdict[^\n]*$", texte, re.IGNORECASE | re.MULTILINE))
    parties = {}
    for i, repere in enumerate(reperes):
        fin = reperes[i + 1].start() if i + 1 < len(reperes) else len(texte)
        parties.setdefault(int(repere.group(1)), texte[repere.start():fin].strip())
    return parties


def duree_lisible(secondes):
    minutes, secondes = divmod(int(secondes), 60)
    return f"{minutes} min {secondes:02d} s"


def lancer_examen(conversation, sujet="", nombre=EXAMEN_QUESTIONS, minutes=EXAMEN_MINUTES,
                  demander=None, afficher=print, horloge=time.monotonic):
    """Pose `nombre` questions sans corriger, dans le temps donné, puis corrige tout à la fin.

    Le temps est vérifié après chaque réponse : une fois écoulé, l'examen s'arrête et les
    questions restantes comptent comme non répondues (incorrectes). 'stop' abandonne l'examen.
    Retourne la liste des verdicts (vide si l'examen est abandonné avant la fin)."""
    demander = demander or input
    afficher(f"\nExamen blanc : {pluriel(nombre, 'question')}{f' sur « {sujet} »' if sujet else ''}, {minutes} min. "
             "Les questions deviennent de plus en plus difficiles et la correction arrive à la fin. "
             "Tape 'stop' pour abandonner.")
    debut = horloge()
    limite = debut + minutes * 60
    copie = []
    for numero in range(1, nombre + 1):
        niveau = niveau_examen(numero, nombre)
        question, _ = conversation.envoyer(demande_question(numero, nombre, sujet, niveau))
        restant = max(0, limite - horloge())
        afficher(f"\nQuestion {numero}/{nombre} ({niveau}, il reste {duree_lisible(restant)}) : {question}")
        try:
            reponse = demander("Ta réponse : ").strip()
        except (EOFError, KeyboardInterrupt):
            reponse = "stop"
        if reponse.lower() in ("stop", "quitter", "q"):
            afficher("\nExamen abandonné : rien n'est enregistré.")
            return []
        if horloge() > limite:
            afficher("\nTemps écoulé ! Cette dernière réponse arrive trop tard et ne compte pas.")
            break
        copie.append((numero, question, reponse or "je ne sais pas", niveau))
    duree = min(horloge(), limite) - debut

    verdicts = [None] * nombre
    if copie:
        afficher("\nCorrection en cours...")
        correction, _ = conversation.envoyer(demande_correction_examen(copie))
        lus = lire_verdicts_examen(correction, nombre)
        parties = sections_examen(correction)
        for numero, question, *_ in copie:
            verdicts[numero - 1] = lus[numero - 1]
            if lus[numero - 1] in ("partiel", "incorrect") and numero in parties:
                noter_erreur(question, parties[numero], sujet or COURS or "")
        afficher(f"\nNoteBot : {correction}")
    # Une question sans réponse (temps écoulé) compte comme incorrecte
    repondues = {numero for numero, *_ in copie}
    for numero in range(1, nombre + 1):
        if numero not in repondues:
            verdicts[numero - 1] = "incorrect"
    afficher("\n" + bilan_examen(verdicts, duree, len(copie)))
    return verdicts


def bilan_examen(verdicts, duree, repondues):
    total = len(verdicts)
    points, notees = points_quiz(verdicts)
    lignes = ["Bilan de l'examen blanc :"]
    if notees:
        lignes.append(f"- Note : {points:g}/{notees} ({round(100 * points / notees)} %)")
    if notees < total:
        lignes.append(f"- Questions sans verdict lisible (non comptées) : {total - notees}")
    lignes.append(f"- Temps utilisé : {duree_lisible(duree)}")
    if repondues < total:
        lignes.append(f"- Questions sans réponse, temps écoulé (comptées incorrectes) : {total - repondues}")
    for niveau, libelle in (("facile", "faciles"), ("normal", "de niveau normal"), ("difficile", "difficiles")):
        du_niveau = [v for i, v in enumerate(verdicts, start=1) if niveau_examen(i, total) == niveau]
        p, n = points_quiz(du_niveau)
        if n:
            lignes.append(f"- Questions {libelle} : {p:g}/{n}")
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# Progression : chaque quiz est enregistré pour suivre ses points faibles
# --------------------------------------------------------------------------

SUJET_GENERAL = "sujets variés"
SEUIL_A_REVOIR = 60


def charger_progres(fichier=None):
    """Lit l'historique des quiz. Un fichier absent ou abîmé donne une liste vide."""
    fichier = fichier or PROGRES
    try:
        donnees = json.loads(fichier.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(donnees, list):
        return []
    return [d for d in donnees if isinstance(d, dict) and {"sujet", "points", "total"} <= d.keys()
            and isinstance(d["total"], int) and d["total"] > 0]


def enregistrer_quiz(sujet, verdicts, fichier=None, date=None, niveau=NIVEAU_PAR_DEFAUT, notes=None):
    """Ajoute le résultat d'un quiz à l'historique. Un quiz sans réponse notée n'est pas gardé.
    Retourne True si le résultat a été enregistré."""
    points, total = points_quiz(verdicts)
    return enregistrer_resultat(sujet, points, total, fichier, date, niveau, notes)


def enregistrer_resultat(sujet, points, total, fichier=None, date=None, niveau=NIVEAU_PAR_DEFAUT, notes=None):
    """Ajoute un résultat (points sur total) à l'historique de progression.
    `notes` : les fichiers de notes utilisés pendant le quiz, pour la couverture."""
    fichier = fichier or PROGRES
    if not total:
        return False
    historique = charger_progres(fichier)
    resultat = {
        "date": (date or dt.datetime.now()).isoformat(timespec="minutes"),
        "sujet": sujet.strip() or SUJET_GENERAL,
        "points": points,
        "total": total,
        "niveau": niveau,
    }
    if notes:
        resultat["notes"] = list(notes)
    historique.append(resultat)
    fichier.parent.mkdir(parents=True, exist_ok=True)
    fichier.write_text(json.dumps(historique, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def resume_progres(historique):
    """Tableau par sujet : nombre de quiz, dernier score, meilleur score et tendance.
    Les sujets les plus faibles sont affichés en premier."""
    if not historique:
        return "Aucun quiz enregistré pour l'instant. Lance 'quiz <sujet>' pour commencer."

    par_sujet = {}
    for quiz in historique:  # l'historique est dans l'ordre chronologique
        cle = quiz["sujet"].strip().lower()
        scores = par_sujet.get(cle, (None, []))[1]
        scores.append(round(100 * quiz["points"] / quiz["total"]))
        par_sujet[cle] = (quiz["sujet"], scores)  # on garde l'écriture la plus récente

    lignes = ["Ta progression (sujets les plus faibles en premier) :", ""]
    a_revoir = []
    for nom, scores in sorted(par_sujet.values(), key=lambda x: (x[1][-1], x[0].lower())):
        dernier = scores[-1]
        if len(scores) == 1:
            tendance = ""
        elif dernier > scores[-2]:
            tendance = f"  ↑ +{dernier - scores[-2]}"
        elif dernier < scores[-2]:
            tendance = f"  ↓ {dernier - scores[-2]}"
        else:
            tendance = "  ="
        lignes.append(f"- {nom} : {dernier} % au dernier quiz, meilleur {max(scores)} % "
                      f"({len(scores)} quiz){tendance}")
        if dernier < SEUIL_A_REVOIR and nom != SUJET_GENERAL:
            a_revoir.append(nom)

    if a_revoir:
        lignes += ["", f"À réviser en priorité : {', '.join(a_revoir)}. "
                       f"Essaie 'fiche {a_revoir[0]}' puis refais un quiz."]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# Révision espacée : plus un sujet est maîtrisé, plus on attend avant de le revoir
# --------------------------------------------------------------------------

# (score minimum en %, nombre de jours avant de refaire un quiz), du plus haut au plus bas
INTERVALLES = ((100, 14), (80, 7), (60, 3), (0, 1))


# Un bon score en facile prouve moins qu'en difficile : le délai est ajusté selon le niveau.
# Sous 60 %, on revoit le sujet le lendemain quel que soit le niveau.
FACTEUR_NIVEAU = {"facile": 0.5, "normal": 1, "difficile": 1.5}


def intervalle(score, niveau=None):
    """Nombre de jours à attendre avant de revoir un sujet, selon le dernier score et son niveau.
    Un niveau absent ou inconnu (anciens quiz) compte comme normal."""
    jours = next(jours for minimum, jours in INTERVALLES if score >= minimum)
    if jours == 1:
        return 1
    return max(1, round(jours * FACTEUR_NIVEAU.get(niveau, 1)))


def sujets_a_revoir(historique, aujourdhui=None):
    """Retourne les sujets dont la date de révision est arrivée, sous forme de
    [(sujet, dernier score, jours de retard)], les plus en retard en premier.
    Les quiz « sujets variés » et ceux sans date valide sont ignorés."""
    aujourdhui = aujourdhui or dt.date.today()
    derniers = {}  # sujet en minuscules -> (sujet, date, score, niveau) du quiz le plus récent
    for quiz in historique:
        if quiz["sujet"] == SUJET_GENERAL:
            continue
        try:
            date = dt.datetime.fromisoformat(quiz["date"]).date()
        except (KeyError, TypeError, ValueError):
            continue
        cle = quiz["sujet"].strip().lower()
        if cle not in derniers or date >= derniers[cle][1]:
            derniers[cle] = (quiz["sujet"], date, round(100 * quiz["points"] / quiz["total"]),
                             quiz.get("niveau"))

    resultat = []
    for sujet, date, score, niveau in derniers.values():
        retard = (aujourdhui - date).days - intervalle(score, niveau)
        if retard >= 0:
            resultat.append((sujet, score, retard))
    return sorted(resultat, key=lambda x: (-x[2], x[1], x[0].lower()))


def resume_revision(a_revoir):
    if not a_revoir:
        return ("Rien à revoir aujourd'hui. Les sujets reviennent ici quand il est temps "
                "de refaire un quiz : 1 jour après un score sous 60 %, puis 3, 7 ou 14 jours selon ton score "
                "(délai divisé par 2 en facile, multiplié par 1,5 en difficile).")
    lignes = ["À revoir aujourd'hui :", ""]
    for sujet, score, retard in a_revoir:
        quand = "prévu aujourd'hui" if retard == 0 else f"en retard de {retard} jour{'s' if retard > 1 else ''}"
        lignes.append(f"- {sujet} : {score} % au dernier quiz, {quand}")
    lignes += ["", f"Tape 'quiz revoir' pour commencer par {a_revoir[0][0]}."]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# Fiches de révision : NoteBot résume un sujet de tes notes dans un fichier Markdown
# --------------------------------------------------------------------------

AUCUNE_NOTE = "AUCUNE_NOTE"


def demande_fiche(sujet):
    return (
        f"Rédige une fiche de révision sur « {sujet} » à partir de mes notes. "
        "Consulte d'abord mes notes avec les outils (cherche le sujet et ses mots-clés, puis lis les fichiers pertinents). "
        f"Si mes notes ne parlent pas du tout de ce sujet, réponds uniquement : {AUCUNE_NOTE}\n\n"
        "Sinon, réponds UNIQUEMENT avec la fiche en Markdown, sans phrase d'introduction, avec exactement ce plan :\n"
        f"# Fiche : {sujet}\n"
        "## L'essentiel\n(3 à 5 puces : ce qu'il faut absolument retenir)\n"
        "## Définitions\n(les termes importants, une ligne chacun)\n"
        "## Règles et formules\n(écris « Aucune dans tes notes. » s'il n'y en a pas)\n"
        "## Exemple\n(un exemple concret, avec un bloc de code si c'est du code)\n"
        "## Pièges à éviter\n(les erreurs fréquentes)\n"
        "## Teste-toi\n(3 questions numérotées, sans les réponses)\n"
        "## Sources\n(les fichiers utilisés, avec la ligne ou la page)\n\n"
        "Reste fidèle à mes notes. Si tu ajoutes une information qui n'y est pas, marque-la avec « (hors notes) ». "
        "Sois concis : la fiche doit tenir sur une page."
    )


def nom_fiche(sujet):
    """Transforme un sujet en nom de fichier sûr, ex. « Les pointeurs C++ » -> 'les-pointeurs-c'."""
    sans_accents = unicodedata.normalize("NFKD", sujet).encode("ascii", "ignore").decode()
    nom = re.sub(r"[^a-z0-9]+", "-", sans_accents.lower()).strip("-")[:60].strip("-")
    return nom or "fiche"


def nettoyer_fiche(texte):
    """Retire un éventuel texte avant le titre et les balises ```markdown autour de la fiche."""
    texte = texte.strip()
    texte = re.sub(r"^```(?:markdown|md)?\s*\n", "", texte)
    texte = re.sub(r"\n```\s*$", "", texte)
    # Cherche un vrai titre en début de ligne (« # Fiche… »), pas un « # » au milieu
    # d'une phrase comme « Voici ta fiche sur C# : ».
    titre = re.search(r"^# ", texte, re.MULTILINE)
    return (texte[titre.start():] if titre else texte).strip() + "\n"


def chemin_libre(nom, dossier=None):
    """Retourne <dossier>/<nom>.md, ou <nom>-2.md, <nom>-3.md... pour ne jamais écraser un fichier.
    Le dossier par défaut est celui des fiches."""
    dossier = dossier or FICHES
    chemin = dossier / f"{nom}.md"
    numero = 2
    while chemin.exists():
        chemin = dossier / f"{nom}-{numero}.md"
        numero += 1
    return chemin


def creer_fiche(sujet, client, afficher=print):
    """Rédige une fiche de révision sur `sujet` et l'enregistre dans le dossier des fiches.

    La fiche est générée dans un échange séparé pour ne pas alourdir la conversation.
    Retourne le chemin du fichier créé, ou None si les notes ne couvrent pas le sujet.
    """
    afficher(f"\nJe consulte tes notes pour rédiger la fiche « {sujet} »...")
    texte, outils = repondre([{"role": "user", "content": demande_fiche(sujet)}], client, MAX_TOKENS_FICHE)
    for outil in outils:
        afficher(f"  [outil] {outil['nom']}({outil['arguments']})")
    if AUCUNE_NOTE in texte or not texte.strip():
        afficher(f"\nJe n'ai rien trouvé sur « {sujet} » dans tes notes, donc je n'ai pas créé de fiche. "
                 "Essaie un autre mot-clé, ou ajoute des notes sur ce sujet.")
        return None
    FICHES.mkdir(parents=True, exist_ok=True)
    chemin = chemin_libre(nom_fiche(sujet))
    chemin.write_text(nettoyer_fiche(texte), encoding="utf-8")
    afficher(f"\nFiche enregistrée : {chemin}")
    return chemin


# --------------------------------------------------------------------------
# Cartes mémoire : générées une fois avec l'API, puis révisées gratuitement
# --------------------------------------------------------------------------

def demande_cartes(sujet, nombre=NB_CARTES):
    return (
        f"Crée {nombre} cartes mémoire sur « {sujet} » à partir de mes notes. "
        "Consulte d'abord mes notes avec les outils (cherche le sujet et ses mots-clés, puis lis les fichiers pertinents). "
        f"Si mes notes ne parlent pas du tout de ce sujet, réponds uniquement : {AUCUNE_NOTE}\n\n"
        "Sinon, réponds UNIQUEMENT avec les cartes, sans introduction, dans ce format exact :\n"
        "Q : <question courte>\nR : <réponse en une ou deux phrases> (fichier)\n\n"
        "Une carte = une seule notion. Varie les types : définitions, pourquoi, différences, exemples. "
        "Reste fidèle à mes notes et ne répète pas deux fois la même notion."
    )


def lire_cartes(texte):
    """Extrait les cartes d'une réponse au format « Q : ... / R : ... ».
    Une réponse peut tenir sur plusieurs lignes ; une carte sans réponse est ignorée."""
    cartes, question, reponse = [], None, []

    def terminer():
        if question and reponse:
            cartes.append({"question": question, "reponse": " ".join(reponse).strip(), "sue": 0, "ratee": 0})

    for ligne in texte.splitlines():
        ligne = ligne.strip().strip("*").strip()
        q = re.match(r"^(?:\d+[.)]\s*)?Q\s*:\s*(.+)", ligne, re.IGNORECASE)
        r = re.match(r"^R\s*:\s*(.+)", ligne, re.IGNORECASE)
        if q:
            terminer()
            question, reponse = q.group(1).strip(), []
        elif r and question:
            reponse = [r.group(1).strip()]
        elif ligne and question and reponse:
            reponse.append(ligne)
    terminer()
    return cartes


def chemin_paquet(sujet, dossier=None):
    return (dossier or CARTES) / f"{nom_fiche(sujet)}.json"


def charger_paquet(chemin):
    """Lit un paquet de cartes. Retourne None si le fichier est absent ou abîmé."""
    try:
        paquet = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(paquet, dict) or not isinstance(paquet.get("cartes"), list):
        return None
    paquet["cartes"] = [c for c in paquet["cartes"]
                        if isinstance(c, dict) and c.get("question") and c.get("reponse")]
    for carte in paquet["cartes"]:
        carte["sue"] = int(carte.get("sue", 0) or 0)
        carte["ratee"] = int(carte.get("ratee", 0) or 0)
    return paquet if paquet["cartes"] else None


def sauver_paquet(paquet, chemin):
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_text(json.dumps(paquet, ensure_ascii=False, indent=2), encoding="utf-8")


def creer_paquet(sujet, client, afficher=print, dossier=None, date=None):
    """Génère un paquet de cartes avec l'API et l'enregistre. Retourne le paquet, ou None
    si les notes ne couvrent pas le sujet ou si aucune carte n'a pu être lue."""
    afficher(f"\nJe consulte tes notes pour créer des cartes sur « {sujet} »...")
    texte, outils = repondre([{"role": "user", "content": demande_cartes(sujet, NB_CARTES)}], client, MAX_TOKENS_FICHE)
    for outil in outils:
        afficher(f"  [outil] {outil['nom']}({outil['arguments']})")
    if AUCUNE_NOTE in texte:
        afficher(f"\nJe n'ai rien trouvé sur « {sujet} » dans tes notes, donc je n'ai pas créé de cartes.")
        return None
    cartes = lire_cartes(texte)
    if not cartes:
        afficher("\nJe n'ai pas réussi à lire les cartes générées. Réessaie dans un instant.")
        return None
    paquet = {"sujet": sujet, "cree": (date or dt.datetime.now()).isoformat(timespec="minutes"), "cartes": cartes}
    chemin = chemin_paquet(sujet, dossier)
    sauver_paquet(paquet, chemin)
    afficher(f"\n{len(cartes)} cartes enregistrées dans {chemin}. Les prochaines révisions seront gratuites.")
    return paquet


def ordre_revision(cartes):
    """Les cartes les plus souvent ratées passent en premier ; à égalité, l'ordre d'origine est gardé."""
    return sorted(cartes, key=lambda c: c["sue"] - c["ratee"])


def reviser_paquet(paquet, demander=None, afficher=print):
    """Révise les cartes une par une, sans appel à l'API. Met à jour les compteurs de chaque carte.
    Retourne (cartes sues, cartes vues)."""
    demander = demander or input
    cartes = ordre_revision(paquet["cartes"])
    afficher(f"\n{len(cartes)} carte{'s' if len(cartes) > 1 else ''} sur « {paquet['sujet']} ». "
             "Les plus souvent ratées passent en premier. "
             "Tape 'stop' pour arrêter.")
    sues = vues = 0
    for numero, carte in enumerate(cartes, start=1):
        afficher(f"\nCarte {numero}/{len(cartes)} : {carte['question']}")
        try:
            if demander("(Entrée pour voir la réponse) ").strip().lower() in ("stop", "q", "quitter"):
                break
            afficher(f"Réponse : {carte['reponse']}")
            reponse = ""
            while reponse not in ("o", "n", "stop"):
                reponse = demander("Tu la savais ? (o/n) ").strip().lower()[:4]
                reponse = {"oui": "o", "non": "n", "q": "stop"}.get(reponse, reponse)
        except (EOFError, KeyboardInterrupt):
            break
        if reponse == "stop":
            break
        vues += 1
        if reponse == "o":
            sues += 1
            carte["sue"] += 1
            carte["serie"] = carte.get("serie", 0) + 1  # réussites d'affilée
        else:
            carte["ratee"] += 1
            carte["serie"] = 0
    if vues:
        a_retravailler = vues - sues
        bilan = ("Tout est su, bravo !" if not a_retravailler else
                 f"{a_retravailler} cartes à retravailler : elles reviendront en premier la prochaine fois."
                 if a_retravailler > 1 else
                 "1 carte à retravailler : elle reviendra en premier la prochaine fois.")
        afficher(f"\nRévision terminée : {sues}/{vues} carte{'s' if vues > 1 else ''} sue{'s' if vues > 1 else ''}. {bilan}")
    else:
        afficher("\nRévision arrêtée avant la première carte.")
    return sues, vues


def resume_paquets(dossier=None):
    dossier = dossier or CARTES
    paquets = [(chemin, charger_paquet(chemin)) for chemin in sorted(dossier.glob("*.json"))] if dossier.is_dir() else []
    paquets = [(chemin, p) for chemin, p in paquets if p]
    if not paquets:
        return "Aucun paquet de cartes pour l'instant. Crée-en un avec : cartes <sujet>"
    lignes = ["Tes paquets de cartes :", ""]
    for _, paquet in paquets:
        cartes = paquet["cartes"]
        a_retravailler = sum(1 for c in cartes if c["ratee"] > c["sue"])
        jamais = sum(1 for c in cartes if not c["sue"] and not c["ratee"])
        details = [f"{len(cartes)} cartes"]
        if a_retravailler:
            details.append(f"{a_retravailler} à retravailler")
        if jamais:
            details.append(f"{jamais} jamais vue{'s' if jamais > 1 else ''}")
        lignes.append(f"- {paquet['sujet']} ({', '.join(details)})")
    lignes += ["", "Tape 'cartes <sujet>' pour réviser un paquet, ou 'cartes refaire <sujet>' pour le régénérer."]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# QCM : toutes les questions préparées en un seul appel, puis corrigées sans l'API
# --------------------------------------------------------------------------

LETTRES = "ABCD"


def demande_qcm(sujet, nombre, niveau=NIVEAU_PAR_DEFAUT):
    portee = f"sur « {sujet} »" if sujet else "sur des sujets variés de mes notes"
    consigne = NIVEAUX[niveau]["question"]
    return (
        f"Mode QCM : prépare {nombre} questions à choix multiples {portee}. "
        "Consulte d'abord mes notes avec les outils et ne pose que des questions dont la réponse s'y trouve. "
        + (f"{consigne} " if consigne else "")
        + f"Si mes notes ne parlent pas du sujet, réponds uniquement : {AUCUNE_NOTE}\n\n"
        "Sinon, réponds UNIQUEMENT avec les questions, dans ce format exact pour chacune :\n"
        "Q1 : <question>\nA) <choix>\nB) <choix>\nC) <choix>\nD) <choix>\n"
        "Réponse : <une seule lettre>\nExplication : <une ou deux phrases> (fichier)\n\n"
        "Une seule bonne réponse par question. Les mauvais choix doivent être plausibles. "
        "Varie la position de la bonne réponse."
    )


def lire_qcm(texte):
    """Extrait [{'question', 'choix': {'A': ...}, 'reponse': 'B', 'explication'}] d'une réponse au format QCM.
    Une question est gardée seulement si elle a au moins 2 choix et une bonne réponse parmi eux."""
    questions, actuelle = [], None

    def terminer():
        if actuelle and len(actuelle["choix"]) >= 2 and actuelle["reponse"] in actuelle["choix"]:
            questions.append(actuelle)

    for ligne in texte.splitlines():
        ligne = ligne.strip().strip("*").strip()
        if (trouve := re.match(r"^Q\s*\d*\s*[:.)-]\s*(.+)", ligne, re.IGNORECASE)):
            terminer()
            actuelle = {"question": trouve.group(1).strip(), "choix": {}, "reponse": None, "explication": ""}
        elif actuelle is None:
            continue
        elif (trouve := re.match(r"^\(?([A-D])[).:]\s*(.+)", ligne)):
            actuelle["choix"][trouve.group(1)] = trouve.group(2).strip()
        elif (trouve := re.match(r"^(?:Bonne\s+)?r[ée]ponse\s*:\s*\**\s*\(?([A-D])\b", ligne, re.IGNORECASE)):
            actuelle["reponse"] = trouve.group(1).upper()
        elif (trouve := re.match(r"^Explication\s*:\s*(.+)", ligne, re.IGNORECASE)):
            actuelle["explication"] = trouve.group(1).strip()
        elif ligne and actuelle["explication"]:
            actuelle["explication"] += " " + ligne
    terminer()
    return questions


def texte_question_qcm(question):
    return "\n".join([question["question"]] + [f"{l}) {c}" for l, c in question["choix"].items()])


def lancer_qcm(conversation, sujet="", nombre=None, niveau=NIVEAU_PAR_DEFAUT, demander=None, afficher=print):
    """Prépare le QCM en un appel, puis pose les questions et corrige chaque réponse tout de suite, sans l'API.
    Les questions ratées vont dans le carnet d'erreurs. Retourne la liste des verdicts."""
    demander = demander or input
    nombre = nombre or QUIZ_QUESTIONS
    afficher(f"\nJe prépare un QCM de {pluriel(nombre, 'question')}{f' sur « {sujet} »' if sujet else ''}...")
    texte, outils = conversation.envoyer(demande_qcm(sujet, nombre, niveau))
    for outil in outils:
        afficher(f"  [outil] {outil['nom']}({outil['arguments']})")
    if AUCUNE_NOTE in texte:
        afficher(f"\nJe n'ai rien trouvé sur « {sujet} » dans tes notes, donc pas de QCM.")
        return []
    questions = lire_qcm(texte)[:nombre]
    if not questions:
        afficher("\nJe n'ai pas réussi à lire le QCM préparé. Réessaie dans un instant.")
        return []
    afficher(f"\nQCM prêt : {pluriel(len(questions), 'question')}. Réponds par une lettre, ou 'stop' pour arrêter.")
    verdicts = []
    for numero, question in enumerate(questions, start=1):
        afficher(f"\nQuestion {numero}/{len(questions)} : {texte_question_qcm(question)}")
        lettres = "/".join(question["choix"])
        while True:
            try:
                reponse = demander(f"Ta réponse ({lettres}) : ").strip().upper()
            except (EOFError, KeyboardInterrupt):
                reponse = "STOP"
            if reponse in ("STOP", "Q", "QUITTER") or reponse in question["choix"]:
                break
            afficher(f"Réponds par une des lettres {lettres}, ou 'stop'.")
        if reponse in ("STOP", "Q", "QUITTER"):
            break
        bonne = question["reponse"]
        correction = f"{bonne}) {question['choix'][bonne]}" + (f"\n{question['explication']}" if question["explication"] else "")
        if reponse == bonne:
            verdicts.append("correct")
            afficher(f"Correct ! {question['explication']}".rstrip())
        else:
            verdicts.append("incorrect")
            afficher(f"Non : la bonne réponse est {correction}")
            noter_erreur(texte_question_qcm(question), f"Bonne réponse : {correction}", sujet or COURS or "")
    afficher("\n" + resume_score(verdicts).replace("Quiz terminé", "QCM terminé", 1))
    return verdicts


# --------------------------------------------------------------------------
# Carnet d'erreurs : les questions ratées en quiz ou en examen, à revoir sans l'API
# --------------------------------------------------------------------------

REUSSITES_POUR_RETIRER = 2


def sans_verdict(correction):
    """Retire la ligne « Verdict : ... » (ou « Question N — Verdict : ... ») d'une correction."""
    lignes = correction.strip().splitlines()
    if lignes and re.search(r"verdict\s*\**\s*:", lignes[0], re.IGNORECASE):
        lignes = lignes[1:]
    return "\n".join(lignes).strip()


def charger_carnet(fichier=None):
    """Le carnet est un paquet de cartes comme les autres, enregistré dans erreurs.json."""
    paquet = charger_paquet(fichier or ERREURS)
    return paquet or {"sujet": "Carnet d'erreurs", "cartes": []}


def noter_erreur(question, correction, sujet="", fichier=None, date=None):
    """Ajoute une question ratée au carnet. Si elle y est déjà, sa correction est mise à jour
    et ses réussites d'affilée repartent de zéro. Une erreur d'écriture n'arrête pas le quiz."""
    reponse = sans_verdict(correction)
    if not question.strip() or not reponse:
        return False
    fichier = fichier or ERREURS
    carnet = charger_carnet(fichier)
    for carte in carnet["cartes"]:
        if carte["question"].strip().lower() == question.strip().lower():
            carte.update(reponse=reponse, serie=0)
            carte["ratee"] += 1
            break
    else:
        carnet["cartes"].append({
            "question": question.strip(), "reponse": reponse, "sujet": sujet.strip() or SUJET_GENERAL,
            "date": (date or dt.datetime.now()).isoformat(timespec="minutes"),
            "sue": 0, "ratee": 1, "serie": 0,
        })
    try:
        sauver_paquet(carnet, fichier)
    except OSError:
        return False
    return True


def resume_carnet(carnet):
    cartes = carnet["cartes"]
    if not cartes:
        return ("Ton carnet d'erreurs est vide. Les questions ratées en quiz ou en examen blanc "
                "y sont notées automatiquement.")
    par_sujet = {}
    for carte in cartes:
        par_sujet[carte.get("sujet", SUJET_GENERAL)] = par_sujet.get(carte.get("sujet", SUJET_GENERAL), 0) + 1
    lignes = [f"Ton carnet d'erreurs : {len(cartes)} question{'s' if len(cartes) > 1 else ''} à retravailler", ""]
    for sujet, nombre in sorted(par_sujet.items(), key=lambda x: (-x[1], x[0].lower())):
        lignes.append(f"- {sujet} : {nombre}")
    lignes += ["", f"Tape 'erreurs revoir' pour les réviser (gratuit). Une erreur sort du carnet quand tu la "
                   f"sais {REUSSITES_POUR_RETIRER} fois de suite."]
    return "\n".join(lignes)


def reviser_carnet(fichier=None, demander=None, afficher=print):
    """Révise le carnet comme un paquet de cartes, puis retire les erreurs maîtrisées.
    Retourne le nombre d'erreurs retirées."""
    fichier = fichier or ERREURS
    carnet = charger_carnet(fichier)
    if not carnet["cartes"]:
        afficher("\n" + resume_carnet(carnet))
        return 0
    _, vues = reviser_paquet(carnet, demander=demander, afficher=afficher)
    noter_activite("erreurs", vues)
    avant = len(carnet["cartes"])
    carnet["cartes"] = [c for c in carnet["cartes"] if c.get("serie", 0) < REUSSITES_POUR_RETIRER]
    retirees = avant - len(carnet["cartes"])
    sauver_paquet(carnet, fichier)
    if retirees:
        afficher(f"{retirees} erreur{'s' if retirees > 1 else ''} maîtrisée{'s' if retirees > 1 else ''} "
                 f"et retirée{'s' if retirees > 1 else ''} du carnet. Il en reste {len(carnet['cartes'])}.")
    return retirees


# --------------------------------------------------------------------------
# Méthode Feynman : l'étudiant explique une notion, Claude la compare à ses notes
# --------------------------------------------------------------------------

NOTE_FEYNMAN_A_RETRAVAILLER = 7  # sous cette note sur 10, la notion va dans le carnet d'erreurs


def demande_feynman(notion, explication):
    return (
        f"Méthode Feynman : je t'explique « {notion} » avec mes propres mots, comme à quelqu'un qui ne connaît pas le sujet.\n\n"
        f"Mon explication :\n{explication}\n\n"
        "Consulte d'abord mes notes avec les outils, puis compare mon explication à ce qu'elles disent. "
        "Commence ta réponse EXACTEMENT par une ligne « Note : X/10 » (X entier). Ensuite, en restant bref :\n"
        "- Ce qui est juste\n- Ce qui manque ou est faux (le plus important d'abord)\n"
        "- Une explication corrigée en 3 ou 4 phrases simples, en citant le fichier.\n"
        "Juge la justesse et la clarté, pas le style. Si mes notes ne parlent pas de cette notion, dis-le."
    )


def lire_note_feynman(texte):
    """Retourne la note sur 10 (entre 0 et 10) trouvée dans la réponse, ou None."""
    trouve = re.search(r"Note\s*\**\s*:\s*\**\s*(\d+(?:[.,]\d+)?)\s*/\s*10", texte, re.IGNORECASE)
    if not trouve:
        return None
    note = float(trouve.group(1).replace(",", "."))
    return note if 0 <= note <= 10 else None


def sans_note(texte):
    """Retire la ligne « Note : X/10 » du début de la réponse."""
    lignes = texte.strip().splitlines()
    if lignes and lire_note_feynman(lignes[0]) is not None:
        lignes = lignes[1:]
    return "\n".join(lignes).strip()


def lire_explication(demander):
    """Lit une explication sur plusieurs lignes, terminée par une ligne vide.
    Retourne None si l'étudiant n'écrit rien ou tape 'stop'."""
    lignes = []
    while True:
        try:
            ligne = demander("... " if lignes else "Ton explication : ")
        except (EOFError, KeyboardInterrupt):
            return None
        if not lignes and ligne.strip().lower() in ("", "stop", "q", "quitter"):
            return None
        if not ligne.strip():
            return "\n".join(lignes)
        lignes.append(ligne.rstrip())


def lancer_feynman(conversation, notion, demander=None, afficher=print):
    """Demande une explication, la fait évaluer, puis l'enregistre dans la progression.
    Sous 7/10, la notion et sa correction vont dans le carnet d'erreurs. Retourne la note, ou None."""
    demander = demander or input
    afficher(f"\nExplique « {notion} » avec tes propres mots, comme à quelqu'un qui ne connaît pas le sujet. "
             "Écris sur autant de lignes que tu veux, puis laisse une ligne vide pour terminer ('stop' pour annuler).")
    explication = lire_explication(demander)
    if explication is None:
        afficher("\nExplication annulée.")
        return None
    repere = len(conversation.notes_lues)
    texte, outils = conversation.envoyer(demande_feynman(notion, explication))
    for outil in outils:
        afficher(f"  [outil] {outil['nom']}({outil['arguments']})")
    afficher(f"\nNoteBot : {texte}")
    note = lire_note_feynman(texte)
    if note is None:
        afficher("\n(Je n'ai pas trouvé de note sur 10 dans la réponse : rien n'est enregistré.)")
        return None
    try:
        enregistrer_resultat(notion, note, 10, niveau="feynman", notes=conversation.notes_depuis(repere))
    except OSError as erreur:
        afficher(f"\nImpossible d'enregistrer le résultat : {erreur}")
    noter_activite("explications")
    if note < NOTE_FEYNMAN_A_RETRAVAILLER and noter_erreur(f"Explique : {notion}", sans_note(texte), notion):
        afficher(f"\n{note:g}/10 : cette notion est ajoutée à ton carnet d'erreurs ('erreurs revoir').")
    return note


# --------------------------------------------------------------------------
# Bilan : jours de révision, série de jours d'affilée et résumé de la semaine
# --------------------------------------------------------------------------

# Ce que NoteBot compte chaque jour, avec son libellé dans le bilan
ACTIVITES = {
    "questions": "question posée", "quiz": "quiz", "qcm": "QCM", "examen": "examen blanc",
    "cartes": "carte révisée", "erreurs": "erreur révisée", "explications": "explication Feynman",
}
JOURS_SEMAINE = "LMMJVSD"


def charger_activite(fichier=None):
    """Lit le journal {'AAAA-MM-JJ': {'quiz': 2, ...}}. Un fichier absent ou abîmé donne {}."""
    try:
        donnees = json.loads((fichier or ACTIVITE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(donnees, dict):
        return {}
    journal = {}
    for jour, compteurs in donnees.items():
        try:
            dt.date.fromisoformat(jour)
        except (TypeError, ValueError):
            continue
        if isinstance(compteurs, dict):
            journal[jour] = {k: v for k, v in compteurs.items() if k in ACTIVITES and isinstance(v, int) and v > 0}
    return journal


def noter_activite(type_activite, nombre=1, fichier=None, date=None):
    """Ajoute `nombre` au compteur du jour. Ne lève jamais d'erreur : le bilan ne doit pas gêner la révision."""
    if type_activite not in ACTIVITES or nombre <= 0:
        return False
    fichier = fichier or ACTIVITE
    journal = charger_activite(fichier)
    jour = journal.setdefault((date or dt.date.today()).isoformat(), {})
    jour[type_activite] = jour.get(type_activite, 0) + nombre
    try:
        fichier.parent.mkdir(parents=True, exist_ok=True)
        fichier.write_text(json.dumps(journal, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except OSError:
        return False
    return True


def series(journal, aujourdhui=None):
    """Retourne (série actuelle, meilleure série) en jours d'affilée avec au moins une activité.
    La série actuelle compte encore si le dernier jour actif est hier : il reste la journée pour la prolonger."""
    aujourdhui = aujourdhui or dt.date.today()
    jours = sorted({dt.date.fromisoformat(j) for j, c in journal.items() if c})
    meilleure = actuelle_fin = 0
    longueur = 0
    precedent = None
    for jour in jours:
        longueur = longueur + 1 if precedent and (jour - precedent).days == 1 else 1
        meilleure = max(meilleure, longueur)
        precedent = jour
    if precedent and (aujourdhui - precedent).days <= 1:
        actuelle_fin = longueur
    return actuelle_fin, meilleure


def pluriel(nombre, libelle):
    """'1 quiz', '2 questions posées' : met chaque mot du libellé au pluriel si besoin."""
    if nombre <= 1:
        return f"{nombre} {libelle}"
    mots = [m if m.endswith(("s", "x", "z")) else m + "s" for m in libelle.split()]
    return f"{nombre} {' '.join(mots)}"


def texte_bilan(journal, historique, carnet, aujourdhui=None):
    aujourdhui = aujourdhui or dt.date.today()
    actuelle, meilleure = series(journal, aujourdhui)
    if actuelle:
        lignes = [f"Série en cours : {pluriel(actuelle, 'jour')} de révision d'affilée (meilleure : {meilleure})."]
        if not journal.get(aujourdhui.isoformat()):
            lignes.append("Tu n'as pas encore révisé aujourd'hui : un quiz ou quelques cartes suffisent pour la prolonger.")
    else:
        lignes = ["Pas de série en cours." + (f" Ta meilleure : {pluriel(meilleure, 'jour')}." if meilleure else "")
                  + " Révise aujourd'hui pour en commencer une."]

    semaine = [aujourdhui - dt.timedelta(days=i) for i in range(6, -1, -1)]
    lignes += ["", "7 derniers jours :",
               "  " + " ".join(JOURS_SEMAINE[j.weekday()] for j in semaine),
               "  " + " ".join("■" if journal.get(j.isoformat()) else "·" for j in semaine)]

    totaux = {}
    for jour in semaine:
        for cle, valeur in journal.get(jour.isoformat(), {}).items():
            totaux[cle] = totaux.get(cle, 0) + valeur
    if totaux:
        lignes += ["", "Cette semaine :"]
        lignes += [f"- {pluriel(totaux[cle], libelle)}" for cle, libelle in ACTIVITES.items() if totaux.get(cle)]
        debut = semaine[0].isoformat()
        recents = [q for q in historique if str(q.get("date", ""))[:10] >= debut]
        if recents:
            moyenne = round(100 * sum(q["points"] for q in recents) / sum(q["total"] for q in recents))
            lignes.append(f"- Score moyen aux quiz et examens : {moyenne} %")

    a_faire = []
    a_revoir = sujets_a_revoir(historique, aujourdhui)
    if a_revoir:
        a_faire.append(f"{pluriel(len(a_revoir), 'sujet')} à revoir aujourd'hui ('quiz revoir')")
    if carnet["cartes"]:
        a_faire.append(f"{pluriel(len(carnet['cartes']), 'erreur')} dans ton carnet ('erreurs revoir')")
    if a_faire:
        lignes += ["", "À faire :"] + [f"- {texte}" for texte in a_faire]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# Cours : limiter NoteBot aux notes d'un sous-dossier
# --------------------------------------------------------------------------

def liste_cours():
    """Sous-dossiers directs de notes/ qui contiennent au moins une note : [(nom, nombre de notes)]."""
    if not DOSSIER.is_dir():
        return []
    global COURS
    ancien, COURS = COURS, None  # compter toutes les notes, quel que soit le cours actif
    try:
        comptes = {}
        for note in fichiers_notes():
            parties = note.relative_to(DOSSIER).parts
            if len(parties) > 1:
                comptes[parties[0]] = comptes.get(parties[0], 0) + 1
    finally:
        COURS = ancien
    return sorted(comptes.items(), key=lambda x: x[0].lower())


def trouver_cours(nom):
    """Retourne le chemin relatif (avec « / ») du sous-dossier `nom`, en ignorant les majuscules,
    ou None s'il n'existe pas. 'INF1120/tp' est accepté pour un sous-dossier plus profond."""
    actuel = DOSSIER
    for partie in Path(nom.strip().replace("\\", "/")).parts:
        if partie in (".", "..") or partie.startswith(".") or not actuel.is_dir():
            return None
        trouves = [d for d in actuel.iterdir() if d.is_dir() and d.name.lower() == partie.lower()]
        if not trouves:
            return None
        actuel = trouves[0]
    if actuel == DOSSIER or not actuel.resolve().is_relative_to(DOSSIER):
        return None
    return actuel.relative_to(DOSSIER).as_posix()


def resume_cours():
    cours = liste_cours()
    actif = f"Cours actif : {COURS}" if COURS else "Cours actif : aucun (toutes tes notes sont utilisées)"
    if not cours:
        return (f"{actif}\n\nAucun cours pour l'instant. Range tes notes dans des sous-dossiers de {DOSSIER} "
                "(un par cours, ex. INF1120/) pour pouvoir choisir un cours.")
    lignes = [actif, "", "Tes cours :"]
    for nom, nombre in cours:
        marque = "  ← actif" if COURS and COURS.split("/")[0] == nom else ""
        lignes.append(f"- {nom} ({nombre} note{'s' if nombre > 1 else ''}){marque}")
    lignes += ["", "Tape 'cours <nom>' pour choisir un cours, ou 'cours tous' pour toutes tes notes."]
    return "\n".join(lignes)


def changer_cours(nom):
    """Change le cours actif et retourne le message à afficher."""
    global COURS
    nom = nom.strip()
    if nom.lower() in ("tous", "toutes", "aucun"):
        COURS = None
        return "NoteBot utilise de nouveau toutes tes notes."
    trouve = trouver_cours(nom)
    if trouve is None:
        noms = ", ".join(n for n, _ in liste_cours())
        return f"Je ne trouve pas de cours « {nom} »." + (f" Tes cours : {noms}." if noms else "")
    COURS = trouve
    nombre = len(fichiers_notes())
    message = f"Cours actif : {COURS} ({nombre} note{'s' if nombre > 1 else ''})."
    if not nombre:
        message += " Attention : ce dossier ne contient encore aucune note."
    return message + " Les questions, quiz, fiches, cartes et recherches n'utilisent plus que ces notes."


# --------------------------------------------------------------------------
# Planning : un plan de révision jour par jour jusqu'à la date d'un examen
# --------------------------------------------------------------------------

TOUT = "toutes mes notes"  # nom de l'examen quand il ne porte pas sur un cours précis
JOURS = ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"]
MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
RAPPEL_JOURS = 14  # au démarrage, rappeler les examens des 14 prochains jours


def date_courte(jour):
    return f"{JOURS[jour.weekday()]} {jour.day} {MOIS[jour.month - 1]}"


def lire_date(texte, aujourdhui=None):
    """Accepte 'AAAA-MM-JJ', 'JJ/MM/AAAA' ou 'JJ/MM' (cette année, ou l'an prochain si la date est passée).
    Retourne une date, ou None si le texte n'est pas une date valide."""
    aujourdhui = aujourdhui or dt.date.today()
    texte = texte.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", texte):
            return dt.date.fromisoformat(texte)
        trouve = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?", texte)
        if not trouve:
            return None
        jour, mois, annee = int(trouve.group(1)), int(trouve.group(2)), trouve.group(3)
        if annee:
            return dt.date(int(annee), mois, jour)
        date = dt.date(aujourdhui.year, mois, jour)
        return date if date >= aujourdhui else dt.date(aujourdhui.year + 1, mois, jour)
    except ValueError:
        return None


def charger_examens(fichier=None):
    """Lit les examens enregistrés : {cours: date}. Un fichier absent ou abîmé donne {}."""
    try:
        donnees = json.loads((fichier or EXAMENS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    examens = {}
    if isinstance(donnees, dict):
        for cours, date in donnees.items():
            try:
                examens[cours] = dt.date.fromisoformat(date)
            except (TypeError, ValueError):
                continue
    return examens


def sauver_examens(examens, fichier=None):
    fichier = fichier or EXAMENS
    fichier.parent.mkdir(parents=True, exist_ok=True)
    fichier.write_text(json.dumps({c: d.isoformat() for c, d in sorted(examens.items())},
                                  ensure_ascii=False, indent=2), encoding="utf-8")


def notes_du_cours(cours):
    """Notes d'un cours (ou de tout le dossier pour TOUT), quel que soit le cours actif."""
    global COURS
    ancien, COURS = COURS, (None if cours == TOUT else cours)
    try:
        return fichiers_notes()
    finally:
        COURS = ancien


def quiz_de_la_note(note, historique):
    """Résultats qui portent sur une note : ceux qui l'ont utilisée (champ « notes »), ou, pour les
    anciens résultats sans ce champ, ceux dont le sujet ressemble à son nom ('pointeurs.txt' et
    « les pointeurs »). Dans l'ordre chronologique."""
    nom = note.stem.lower().replace("_", " ").replace("-", " ")
    chemin = nom_note(note) if note.is_absolute() and note.is_relative_to(DOSSIER) else note.as_posix()
    resultats = []
    for quiz in historique:
        if "notes" in quiz:
            if chemin in quiz["notes"]:
                resultats.append(quiz)
            continue
        sujet = quiz["sujet"].strip().lower()
        if sujet and sujet != SUJET_GENERAL and (sujet in nom or nom in sujet):
            resultats.append(quiz)
    return resultats


def dernier_score(note, historique):
    """Dernier score (en %) obtenu sur une note, ou None si elle n'a jamais été testée."""
    resultats = quiz_de_la_note(note, historique)
    return round(100 * resultats[-1]["points"] / resultats[-1]["total"]) if resultats else None


def plan_revision(cours, date_examen, historique, aujourdhui=None):
    """Construit le plan : [(jour, [tâches])], d'aujourd'hui jusqu'à la veille de l'examen.
    Les notes jamais testées passent en premier, puis les plus faibles. La veille est réservée
    à un examen blanc et au carnet d'erreurs."""
    aujourdhui = aujourdhui or dt.date.today()
    nb_jours = (date_examen - aujourdhui).days
    if nb_jours <= 0:
        return []
    jours = [aujourdhui + dt.timedelta(days=i) for i in range(nb_jours)]
    commande_examen = "'examen'" if cours == TOUT else f"'cours {cours}' puis 'examen'"
    veille = [f"examen blanc ({commande_examen})", "carnet d'erreurs ('erreurs revoir')"]
    if nb_jours == 1:
        return [(jours[0], veille)]

    notes = [(note, dernier_score(note, historique)) for note in notes_du_cours(cours)]
    notes.sort(key=lambda n: (n[1] is not None, n[1] or 0, nom_note(n[0]).lower()))
    jours_etude = jours[:-1]
    plan = []
    if not notes:
        plan = [(jour, ["'quiz revoir' et 'cartes' sur tes sujets de ce cours"]) for jour in jours_etude]
    else:
        par_jour = -(-len(notes) // len(jours_etude))  # arrondi au-dessus
        for i, jour in enumerate(jours_etude):
            if len(notes) >= len(jours_etude):
                du_jour = notes[i * par_jour:(i + 1) * par_jour]
            else:
                du_jour = [notes[i % len(notes)]]  # plus de jours que de notes : on repasse sur les plus faibles
            taches = []
            for note, score in du_jour:
                etat = "jamais testée" if score is None else f"dernier score {score} %"
                taches.append(f"relis {nom_note(note)} puis 'quiz {note.stem}' ({etat})")
            plan.append((jour, taches or ["'erreurs revoir' et 'cartes' pour consolider"]))
    return plan + [(jours[-1], veille)]


def texte_planning(cours, date_examen, historique, aujourdhui=None):
    aujourdhui = aujourdhui or dt.date.today()
    nb_jours = (date_examen - aujourdhui).days
    titre = "ton examen" if cours == TOUT else f"l'examen {cours}"
    lignes = [f"Plan de révision pour {titre}, le {date_courte(date_examen)} "
              f"(dans {pluriel(nb_jours, 'jour')}) :", ""]
    for jour, taches in plan_revision(cours, date_examen, historique, aujourdhui):
        quand = "Aujourd'hui" if jour == aujourdhui else ("Demain" if (jour - aujourdhui).days == 1 else date_courte(jour))
        lignes.append(f"{quand} : " + " ; ".join(taches))
    lignes += ["", "Le plan se recalcule avec tes derniers scores : tape 'planning' chaque jour pour voir le tien."]
    return "\n".join(lignes)


def programmer_examen(arguments, historique, fichier=None, aujourdhui=None):
    """'planning 15/12 INF1120' : enregistre l'examen et retourne le plan, ou un message d'erreur."""
    aujourdhui = aujourdhui or dt.date.today()
    morceau, _, cours = arguments.strip().partition(" ")
    date = lire_date(morceau, aujourdhui)
    if date is None:
        return "Je n'ai pas compris la date. Exemples : planning 15/12 INF1120, planning 2026-12-15"
    if date <= aujourdhui:
        return "Cette date est déjà passée (ou c'est aujourd'hui) : donne une date à venir."
    cours = cours.strip() or COURS or TOUT
    if cours != TOUT:
        trouve = trouver_cours(cours)
        if trouve is None:
            noms = ", ".join(n for n, _ in liste_cours())
            return f"Je ne trouve pas de cours « {cours} »." + (f" Tes cours : {noms}." if noms else "")
        cours = trouve
    examens = charger_examens(fichier)
    examens[cours] = date
    sauver_examens(examens, fichier)
    return texte_planning(cours, date, historique, aujourdhui)


def examens_a_venir(examens, aujourdhui=None):
    aujourdhui = aujourdhui or dt.date.today()
    return sorted(((c, d) for c, d in examens.items() if d > aujourdhui), key=lambda x: x[1])


def resume_planning(examens, historique, aujourdhui=None):
    """'planning' tout court : les examens à venir et ce qu'il y a à faire aujourd'hui pour chacun."""
    aujourdhui = aujourdhui or dt.date.today()
    a_venir = examens_a_venir(examens, aujourdhui)
    if not a_venir:
        return ("Aucun examen à venir. Enregistre-en un avec : planning <date> [cours], "
                "par exemple planning 15/12 INF1120")
    lignes = ["Tes examens à venir :", ""]
    for cours, date in a_venir:
        plan = plan_revision(cours, date, historique, aujourdhui)
        nom = "Examen" if cours == TOUT else cours
        lignes.append(f"- {nom} : {date_courte(date)}, dans {pluriel((date - aujourdhui).days, 'jour')}")
        lignes.append(f"  Aujourd'hui : {' ; '.join(plan[0][1])}")
    lignes += ["", "'planning <date> [cours]' pour voir le plan complet ou changer une date, "
                   "'planning annuler <cours>' pour retirer un examen."]
    return "\n".join(lignes)


def annuler_examen(cours, fichier=None):
    examens = charger_examens(fichier)
    cle = next((c for c in examens if c.lower() == (cours.strip() or TOUT).lower()), None)
    if cle is None:
        return f"Aucun examen enregistré pour « {cours.strip() or TOUT} »."
    del examens[cle]
    sauver_examens(examens, fichier)
    return f"Examen {cle} retiré du planning."


# --------------------------------------------------------------------------
# Glossaire : termes clés extraits une fois avec l'API, puis définitions instantanées
# --------------------------------------------------------------------------

def demande_glossaire():
    portee = f"du cours « {COURS} »" if COURS else "de toutes mes notes"
    return (
        f"Crée le glossaire {portee}. Liste d'abord mes notes, puis lis-les toutes avec les outils. "
        f"Si je n'ai aucune note, réponds uniquement : {AUCUNE_NOTE}\n\n"
        "Sinon, réponds UNIQUEMENT avec le glossaire, sans introduction : entre 15 et 40 termes clés "
        "(notions, définitions, mots techniques, sigles), un par ligne, dans ce format exact :\n"
        "Terme : définition courte et précise en une phrase, fidèle à mes notes (fichier)\n\n"
        "Pour un sigle, mets le sigle comme terme et sa forme longue dans la définition."
    )


def normaliser(texte):
    """Minuscules, sans accents ni espaces superflus : pour comparer des termes."""
    sans_accents = unicodedata.normalize("NFKD", texte).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9+#]+", " ", sans_accents.lower()).split())


def lire_glossaire(texte):
    """Extrait [{'terme', 'definition', 'source'}] d'une réponse au format « Terme : définition (fichier) ».
    Les doublons (mêmes termes à l'accent ou à la majuscule près) sont ignorés."""
    termes, vus = [], set()
    for ligne in texte.splitlines():
        ligne = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", ligne.strip())
        trouve = re.match(r"^\**([^:*]{1,80}?)\**\s*:\s*\**\s*(.{3,})$", ligne)
        if not trouve:
            continue
        terme, definition = trouve.group(1).strip(), trouve.group(2).strip()
        source = ""
        fin = re.search(r"\s*\(([^()]+\.(?:txt|md|pdf|docx|pptx))\)\.?$", definition, re.IGNORECASE)
        if fin:
            source, definition = fin.group(1), definition[:fin.start()].rstrip()
        cle = normaliser(terme)
        if cle and cle not in vus and len(terme.split()) <= 8:
            vus.add(cle)
            termes.append({"terme": terme, "definition": definition, "source": source})
    return sorted(termes, key=lambda t: normaliser(t["terme"]))


def chemin_glossaire(cours=None):
    return GLOSSAIRES / f"{nom_fiche(cours) if cours else 'toutes-mes-notes'}.json"


def charger_glossaire(cours=None):
    """Lit le glossaire d'un cours (ou de toutes les notes). None s'il n'existe pas ou est abîmé."""
    try:
        donnees = json.loads(chemin_glossaire(cours).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(donnees, dict) or not isinstance(donnees.get("termes"), list):
        return None
    termes = [t for t in donnees["termes"] if isinstance(t, dict) and t.get("terme") and t.get("definition")]
    return {**donnees, "termes": termes} if termes else None


def creer_glossaire(client, afficher=print, date=None):
    """Génère le glossaire de la portée actuelle avec l'API et l'enregistre. Retourne le glossaire ou None."""
    portee = f"du cours « {COURS} »" if COURS else "de toutes tes notes"
    afficher(f"\nJe lis tes notes pour créer le glossaire {portee}...")
    texte, outils = repondre([{"role": "user", "content": demande_glossaire()}], client, MAX_TOKENS_FICHE)
    for outil in outils:
        afficher(f"  [outil] {outil['nom']}({outil['arguments']})")
    if AUCUNE_NOTE in texte:
        afficher("\nJe n'ai trouvé aucune note, donc pas de glossaire.")
        return None
    termes = lire_glossaire(texte)
    if not termes:
        afficher("\nJe n'ai pas réussi à lire le glossaire généré. Réessaie dans un instant.")
        return None
    glossaire = {"cours": COURS, "cree": (date or dt.datetime.now()).isoformat(timespec="minutes"), "termes": termes}
    chemin = chemin_glossaire(COURS)
    chemin.parent.mkdir(parents=True, exist_ok=True)
    chemin.write_text(json.dumps(glossaire, ensure_ascii=False, indent=2), encoding="utf-8")
    afficher(f"\n{pluriel(len(termes), 'terme enregistré')} dans {chemin}.")
    return glossaire


def resume_glossaire(glossaire):
    termes = [t["terme"] for t in glossaire["termes"]]
    portee = f"du cours {glossaire['cours']}" if glossaire.get("cours") else "de toutes tes notes"
    return (f"Glossaire {portee} ({pluriel(len(termes), 'terme')}) :\n\n" + ", ".join(termes)
            + "\n\nTape 'def <terme>' pour une définition, ou 'glossaire refaire' après avoir ajouté des notes.")


def definir(recherche, glossaire):
    """Cherche un terme : correspondance exacte, puis partielle, puis approchante (faute de frappe)."""
    cle = normaliser(recherche)
    if not cle:
        return "Précise le terme, par exemple : def pointeur"
    termes = glossaire["termes"]
    formater = lambda t: f"{t['terme']} : {t['definition']}" + (f" ({t['source']})" if t.get("source") else "")
    exacts = [t for t in termes if normaliser(t["terme"]) == cle]
    if exacts:
        return formater(exacts[0])
    partiels = [t for t in termes if cle in normaliser(t["terme"]) or normaliser(t["terme"]) in cle.split()]
    if len(partiels) == 1:
        return formater(partiels[0])
    if partiels:
        return "Plusieurs termes correspondent :\n" + "\n".join(f"- {formater(t)}" for t in partiels[:5])
    proches = difflib.get_close_matches(cle, [normaliser(t["terme"]) for t in termes], n=1, cutoff=0.75)
    if proches:
        terme = next(t for t in termes if normaliser(t["terme"]) == proches[0])
        return f"Tu voulais dire « {terme['terme']} » ?\n{formater(terme)}"
    return (f"« {recherche.strip()} » n'est pas dans le glossaire. Pose ta question directement "
            "pour que NoteBot cherche dans tes notes.")


# --------------------------------------------------------------------------
# Couverture : quelles notes ont été testées, et avec quel score
# --------------------------------------------------------------------------

def texte_couverture(historique, aujourdhui=None):
    """Pour chaque note du cours actif (ou de tout le dossier) : jamais testée, ou date et score du dernier test."""
    aujourdhui = aujourdhui or dt.date.today()
    notes = fichiers_notes()
    if not notes:
        return "Aucune note à couvrir" + (f" dans le cours « {COURS} »." if COURS else ".")
    lignes_notes = []
    for note in notes:
        resultats = quiz_de_la_note(note, historique)
        if not resultats:
            lignes_notes.append((0, -1, note, f"- {nom_note(note)} : jamais testée"))
            continue
        dernier = resultats[-1]
        score = round(100 * dernier["points"] / dernier["total"])
        try:
            jours = (aujourdhui - dt.datetime.fromisoformat(dernier["date"]).date()).days
            quand = "aujourd'hui" if jours == 0 else ("hier" if jours == 1 else f"il y a {jours} jours")
        except (KeyError, TypeError, ValueError):
            quand = "date inconnue"
        lignes_notes.append((1, score, note, f"- {nom_note(note)} : {score} % ({quand}, {pluriel(len(resultats), 'test')})"))
    lignes_notes.sort(key=lambda x: (x[0], x[1]))  # jamais testées, puis les scores les plus faibles (tri stable)

    testees = sum(1 for deja, *_ in lignes_notes if deja)
    portee = f" du cours {COURS}" if COURS else ""
    lignes = [f"Couverture de tes notes{portee} : {testees}/{len(notes)} testées "
              f"({round(100 * testees / len(notes))} %)", ""]
    lignes += [texte for *_, texte in lignes_notes]
    deja, _, premiere, _ = lignes_notes[0]
    conseil = "La plus faible :" if deja else "Commence par"
    lignes += ["", f"{conseil} {nom_note(premiere)} → 'quiz {premiere.stem}' ou 'feynman {premiere.stem}'."]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# Aide : toutes les commandes, regroupées par usage
# --------------------------------------------------------------------------

def commandes():
    """(groupe, [(commande, description, appelle l'API ?)]), avec les valeurs des réglages actuels."""
    return [
    ("Réviser", [
        ("<ta question>", "NoteBot répond à partir de tes notes", True),
        ("quiz [sujet]", f"{pluriel(QUIZ_QUESTIONS, 'question')} sur tes notes, corrigées une par une ('stop' pour arrêter)", True),
        ("quiz difficile [sujet]", "questions plus exigeantes (ou 'quiz facile' pour plus simple)", True),
        ("quiz revoir", "quiz sur le sujet le plus en retard dans ta révision", True),
        ("qcm [niveau] [sujet]", "questions à choix multiples, corrigées tout de suite et sans API", True),
        ("feynman <notion>", "explique une notion avec tes mots, Claude te note sur 10", True),
        ("examen [minutes] [sujet]", f"examen blanc : {pluriel(EXAMEN_QUESTIONS, 'question')} chronométrées, corrigées à la fin", True),
        ("fiche <sujet>", "génère une fiche de révision dans fiches/", True),
        ("cartes <sujet>", "révise un paquet de cartes mémoire (créé avec l'API la première fois)", False),
        ("cartes", "liste tes paquets ; 'cartes refaire <sujet>' en génère un nouveau", False),
        ("cherche <mot>", "trouve le texte exact dans tes notes", False),
        ("glossaire", "termes clés de tes notes (créé avec l'API la première fois)", False),
        ("def <terme>", "définition d'un terme du glossaire, instantanée", False),
        ("cours <nom>", "limite NoteBot aux notes d'un cours ('cours tous' pour tout reprendre)", False),
        ("cours", "liste tes cours et indique le cours actif", False),
        ("notes", "liste tes fichiers de notes", False),
    ]),
    ("Suivre tes progrès", [
        ("progres", "tes scores de quiz par sujet, les plus faibles en premier", False),
        ("erreurs", "ton carnet des questions ratées ; 'erreurs revoir' pour les réviser", False),
        ("revoir", "les sujets à réviser aujourd'hui (révision espacée)", False),
        ("bilan", "ta série de jours de révision et le résumé de ta semaine", False),
        ("couverture", "les notes déjà testées, leur score, et celles jamais travaillées", False),
        ("planning <date> [cours]", "plan de révision jour par jour jusqu'à un examen ; 'planning' pour aujourd'hui", False),
    ]),
    ("Gérer la séance", [
        ("conso", "appels à l'API et tokens utilisés depuis le lancement", False),
        ("export", "enregistre la conversation dans conversations/", False),
        ("reset", "efface la conversation pour repartir de zéro", False),
        ("aide", "affiche cette liste", False),
        ("reglages", "nombre de questions, durée d'examen, niveau, cours retenu...", False),
        ("quitter", "ferme NoteBot (aussi 'q' ou 'exit')", False),
    ]),
    ]


def texte_aide():
    liste_commandes = commandes()
    largeur = max(len(commande) for _, liste in liste_commandes for commande, _, _ in liste)
    lignes = ["Commandes de NoteBot :"]
    for groupe, liste in liste_commandes:
        lignes += ["", groupe]
        for commande, description, api in liste:
            lignes.append(f"  {commande.ljust(largeur)}  {'*' if api else ' '} {description}")
    lignes += ["", "* utilise l'API (voir 'conso'). Les autres commandes sont gratuites et instantanées."]
    return "\n".join(lignes)


# --------------------------------------------------------------------------
# Réglages : préférences gardées d'une séance à l'autre dans reglages.json
# --------------------------------------------------------------------------

# nom -> (variable du module, description, minimum, maximum) ; les bornes ne valent que pour les nombres
REGLAGES_NOMBRES = {
    "quiz": ("QUIZ_QUESTIONS", "questions par quiz", 1, 20),
    "examen": ("EXAMEN_MINUTES", "minutes pour un examen blanc", 5, 180),
    "examen-questions": ("EXAMEN_QUESTIONS", "questions par examen blanc", 3, 30),
    "cartes": ("NB_CARTES", "cartes par nouveau paquet", 3, 30),
}
REGLAGES_DEFAUT = {"quiz": 5, "examen": 20, "examen-questions": 10, "cartes": 10,
                   "niveau": NIVEAU_PAR_DEFAUT, "retenir-cours": True, "cours": None}
OUI, NON = ("oui", "o", "on", "vrai", "1"), ("non", "n", "off", "faux", "0")


def charger_reglages(fichier=None):
    """Réglages enregistrés, complétés par les valeurs par défaut. Les valeurs invalides sont ignorées."""
    reglages = dict(REGLAGES_DEFAUT)
    try:
        donnees = json.loads((fichier or REGLAGES).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return reglages
    if not isinstance(donnees, dict):
        return reglages
    for nom, (_, _, minimum, maximum) in REGLAGES_NOMBRES.items():
        valeur = donnees.get(nom)
        if isinstance(valeur, int) and not isinstance(valeur, bool) and minimum <= valeur <= maximum:
            reglages[nom] = valeur
    if donnees.get("niveau") in NIVEAUX:
        reglages["niveau"] = donnees["niveau"]
    if isinstance(donnees.get("retenir-cours"), bool):
        reglages["retenir-cours"] = donnees["retenir-cours"]
    if isinstance(donnees.get("cours"), str) and donnees["cours"]:
        reglages["cours"] = donnees["cours"]
    return reglages


def sauver_reglages(reglages, fichier=None):
    fichier = fichier or REGLAGES
    a_garder = {nom: valeur for nom, valeur in reglages.items() if valeur != REGLAGES_DEFAUT.get(nom)}
    fichier.parent.mkdir(parents=True, exist_ok=True)
    fichier.write_text(json.dumps(a_garder, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def appliquer_reglages(reglages):
    """Met les réglages dans les variables du module utilisées par les commandes."""
    global NIVEAU_QUIZ
    for nom, (variable, *_) in REGLAGES_NOMBRES.items():
        globals()[variable] = reglages[nom]
    NIVEAU_QUIZ = reglages["niveau"]


def restaurer_cours(reglages):
    """Au démarrage, réactive le cours de la dernière séance s'il existe encore. Retourne un message ou None."""
    global COURS
    if not reglages["retenir-cours"] or not reglages["cours"]:
        return None
    trouve = trouver_cours(reglages["cours"])
    if trouve is None:
        return f"Le cours « {reglages['cours']} » de ta dernière séance n'existe plus : NoteBot utilise toutes tes notes."
    COURS = trouve
    return f"Cours actif : {COURS} (retenu de ta dernière séance ; 'cours tous' pour toutes tes notes)."


def memoriser_cours(fichier=None):
    """Enregistre le cours actif pour la prochaine séance, si ce réglage est activé."""
    reglages = charger_reglages(fichier)
    if reglages["retenir-cours"] and reglages["cours"] != COURS:
        reglages["cours"] = COURS
        sauver_reglages(reglages, fichier)


def texte_reglages(reglages):
    lignes = ["Tes réglages :", ""]
    for nom, (_, description, minimum, maximum) in REGLAGES_NOMBRES.items():
        lignes.append(f"- {nom} : {reglages[nom]} {description} (de {minimum} à {maximum})")
    lignes.append(f"- niveau : {reglages['niveau']}, niveau d'un quiz lancé sans niveau ({', '.join(NIVEAUX)})")
    lignes.append(f"- retenir-cours : {'oui' if reglages['retenir-cours'] else 'non'}, "
                  "réactiver le cours actif à la prochaine séance")
    lignes += ["", "Pour changer : reglages <nom> <valeur>, par exemple 'reglages quiz 8' ou 'reglages niveau difficile'.",
               "'reglages defaut' remet tout comme au départ."]
    return "\n".join(lignes)


def changer_reglage(arguments, fichier=None):
    """'quiz 8', 'niveau difficile', 'retenir-cours non' ou 'defaut'. Enregistre, applique et retourne le message."""
    nom, _, valeur = arguments.strip().lower().partition(" ")
    valeur = valeur.strip()
    reglages = charger_reglages(fichier)
    if nom in ("defaut", "défaut"):
        reglages = {**REGLAGES_DEFAUT, "cours": reglages["cours"]}
        message = "Réglages remis par défaut."
    elif nom in REGLAGES_NOMBRES:
        _, description, minimum, maximum = REGLAGES_NOMBRES[nom]
        if not valeur.isdigit() or not minimum <= int(valeur) <= maximum:
            return f"Donne un nombre entre {minimum} et {maximum}, par exemple : reglages {nom} {minimum + 2}"
        reglages[nom] = int(valeur)
        message = f"C'est noté : {valeur} {description}."
    elif nom == "niveau":
        if valeur not in NIVEAUX:
            return f"Niveaux possibles : {', '.join(NIVEAUX)}."
        reglages["niveau"] = valeur
        message = f"C'est noté : les quiz sans niveau précisé seront de niveau {valeur}."
    elif nom == "retenir-cours":
        if valeur not in OUI + NON:
            return "Réponds par oui ou non, par exemple : reglages retenir-cours non"
        reglages["retenir-cours"] = valeur in OUI
        if not reglages["retenir-cours"]:
            reglages["cours"] = None
        message = ("C'est noté : NoteBot retiendra ton cours actif." if reglages["retenir-cours"]
                   else "C'est noté : chaque séance commencera avec toutes tes notes.")
    else:
        noms = ", ".join(list(REGLAGES_NOMBRES) + ["niveau", "retenir-cours"])
        return f"Réglage inconnu. Réglages possibles : {noms}."
    sauver_reglages(reglages, fichier)
    appliquer_reglages(reglages)
    return message


# --------------------------------------------------------------------------
# Saisie confortable : complétion avec Tab et historique avec les flèches
# --------------------------------------------------------------------------

# Commandes proposées par Tab ; True si la commande attend un argument
COMMANDES_SAISIE = {
    "aide": False, "bilan": False, "couverture": False, "cartes": True, "cherche": True, "conso": False, "cours": True,
    "def": True, "erreurs": True, "examen": True, "export": False, "feynman": True, "fiche": True,
    "glossaire": True, "notes": False, "planning": True, "progres": False, "qcm": True, "quiz": True,
    "quitter": False, "reglages": True, "reset": False, "revoir": False,
}
TAILLE_HISTORIQUE = 500


def termes_glossaire():
    glossaire = charger_glossaire(COURS) or (charger_glossaire() if COURS else None)
    return [t["terme"] for t in glossaire["termes"]] if glossaire else []


def sujets_paquets():
    if not CARTES.is_dir():
        return []
    return [p["sujet"] for p in (charger_paquet(c) for c in sorted(CARTES.glob("*.json"))) if p]


def options_commande(commande):
    """Ce que Tab propose après une commande."""
    options = {
        "quiz": lambda: list(NIVEAUX) + ["revoir"],
        "qcm": lambda: list(NIVEAUX),
        "cours": lambda: [nom for nom, _ in liste_cours()] + ["tous"],
        "cartes": lambda: sujets_paquets() + ["refaire"],
        "def": termes_glossaire,
        "feynman": termes_glossaire,
        "fiche": termes_glossaire,
        "cherche": termes_glossaire,
        "erreurs": lambda: ["revoir"],
        "glossaire": lambda: ["refaire"],
        "planning": lambda: ["annuler"],
        "reglages": lambda: list(REGLAGES_NOMBRES) + ["niveau", "retenir-cours", "defaut"],
    }.get(commande)
    try:
        return options() if options else []
    except OSError:
        return []


def completions(ligne):
    """Complétions possibles de la ligne entière (sans tenir compte des majuscules).
    'qu' -> ['quiz ', 'quitter'] ; 'cours inf' -> ['cours INF1120'] ; 'def arbre' -> ['def Arbre AVL']."""
    commande, espace, reste = ligne.partition(" ")
    if not espace:
        return [c + (" " if argument else "") for c, argument in sorted(COMMANDES_SAISIE.items())
                if c.startswith(ligne.lower())]
    commande = commande.lower()
    debut = normaliser(reste) if reste.strip() else ""
    resultats = []
    for option in options_commande(commande):
        if normaliser(option).startswith(debut) and f"{commande} {option}" not in resultats:
            resultats.append(f"{commande} {option}")
    return resultats


def activer_saisie():
    """Active Tab et l'historique si le module readline est disponible (Linux, macOS).
    Retourne le module, ou None (par exemple sous Windows sans pyreadline3) : NoteBot marche alors sans."""
    try:
        import readline
    except ImportError:
        return None
    candidats = []

    def completer(_texte, etat):
        if etat == 0:
            candidats[:] = completions(readline.get_line_buffer()[:readline.get_endidx()])
        return candidats[etat] if etat < len(candidats) else None

    readline.set_completer_delims("")  # on complète la ligne entière : les termes peuvent contenir des espaces
    readline.set_completer(completer)
    if "libedit" in (readline.__doc__ or ""):  # readline de macOS
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")
    readline.set_auto_history(False)  # seules les commandes vont dans l'historique, pas les réponses aux quiz
    readline.set_history_length(TAILLE_HISTORIQUE)
    try:
        readline.read_history_file(HISTORIQUE)
    except OSError:
        pass
    return readline


def sauver_historique(readline):
    if readline is None:
        return
    try:
        readline.write_history_file(HISTORIQUE)
    except OSError:
        pass


def main():
    DOSSIER.mkdir(parents=True, exist_ok=True)
    saisie = activer_saisie()
    reglages = charger_reglages()
    appliquer_reglages(reglages)
    if PdfReader is None and any(f.suffix.lower() == ".pdf" for f in fichiers_notes()):
        print("Attention : tu as des notes en PDF, mais le module pypdf n'est pas installé. "
              "Lance 'pip install pypdf' pour que NoteBot puisse les lire.")
    conversation = Conversation(anthropic.Anthropic())
    print("NoteBot prêt ! Pose ta question sur tes notes, ou tape 'aide' pour voir toutes les commandes "
          "(quiz, fiche, revoir...). 'quitter' pour sortir.")
    message_cours = restaurer_cours(reglages)
    if message_cours:
        print(message_cours)
    for cours, date in examens_a_venir(charger_examens()):
        restant = (date - dt.date.today()).days
        if restant <= RAPPEL_JOURS:
            nom = "Examen" if cours == TOUT else f"Examen {cours}"
            print(f"{nom} dans {pluriel(restant, 'jour')} ({date_courte(date)}). Tape 'planning' pour le plan du jour.")
    actuelle, _ = series(charger_activite())
    if actuelle:
        print(f"Série en cours : {pluriel(actuelle, 'jour')} de révision d'affilée. Tape 'bilan' pour le détail.")
    a_revoir = sujets_a_revoir(charger_progres())
    if a_revoir:
        noms = ", ".join(sujet for sujet, _, _ in a_revoir)
        print(f"Rappel : {len(a_revoir)} sujet{'s' if len(a_revoir) > 1 else ''} à revoir aujourd'hui ({noms}). "
              "Tape 'revoir' pour les détails.")

    while True:
        try:
            question = input(f"\n[{COURS}] Toi : " if COURS else "\nToi : ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if saisie and question:
            saisie.add_history(question)
            sauver_historique(saisie)
        if question.lower() in ("quitter", "exit", "q"):
            break
        if question.lower() == "feynman" or question.lower().startswith("feynman "):
            notion = question[7:].strip()
            if not notion:
                print("Précise la notion à expliquer, par exemple : feynman les pointeurs")
                continue
            try:
                lancer_feynman(conversation, notion)
            except anthropic.APIError as erreur:
                print("\nErreur de l'API :", erreur)
            except TropDEtapes as erreur:
                print("\nErreur :", erreur)
            continue
        if question.lower() in ("glossaire", "glossaire refaire"):
            glossaire = None if question.lower() == "glossaire refaire" else charger_glossaire(COURS)
            if glossaire is None:
                try:
                    glossaire = creer_glossaire(conversation.client)
                except anthropic.APIError as erreur:
                    print("\nErreur de l'API :", erreur)
                except TropDEtapes as erreur:
                    print("\nErreur :", erreur)
                except OSError as erreur:
                    print("\nImpossible d'enregistrer le glossaire :", erreur)
            if glossaire:
                print("\n" + resume_glossaire(glossaire))
            continue
        if question.lower() == "def" or question.lower().startswith("def "):
            glossaire = charger_glossaire(COURS) or (charger_glossaire() if COURS else None)
            if glossaire is None:
                print("\nPas encore de glossaire" + (f" pour le cours {COURS}" if COURS else "")
                      + ". Crée-le une fois avec 'glossaire' (un appel à l'API), puis 'def' sera gratuit.")
            else:
                print("\n" + definir(question[3:], glossaire))
            continue
        if question.lower() == "planning":
            print("\n" + resume_planning(charger_examens(), charger_progres()))
            continue
        if question.lower().startswith("planning "):
            arguments = question[9:].strip()
            try:
                if arguments.lower() == "annuler" or arguments.lower().startswith("annuler "):
                    print("\n" + annuler_examen(arguments[7:]))
                else:
                    print("\n" + programmer_examen(arguments, charger_progres()))
            except OSError as erreur:
                print("\nImpossible d'enregistrer le planning :", erreur)
            continue
        if question.lower() == "couverture":
            print("\n" + texte_couverture(charger_progres()))
            continue
        if question.lower() == "bilan":
            print("\n" + texte_bilan(charger_activite(), charger_progres(), charger_carnet()))
            continue
        if question.lower() == "erreurs":
            print("\n" + resume_carnet(charger_carnet()))
            continue
        if question.lower() == "erreurs revoir":
            try:
                reviser_carnet()
            except OSError as erreur:
                print("\nImpossible d'enregistrer ta révision :", erreur)
            continue
        if question.lower() == "cours":
            print("\n" + resume_cours())
            continue
        if question.lower().startswith("cours "):
            print("\n" + changer_cours(question[6:]))
            try:
                memoriser_cours()
            except OSError:
                pass  # le cours ne sera simplement pas retenu
            continue
        if question.lower() == "reglages" or question.lower() == "réglages":
            print("\n" + texte_reglages(charger_reglages()))
            continue
        if question.lower().startswith(("reglages ", "réglages ")):
            try:
                print("\n" + changer_reglage(question.split(" ", 1)[1]))
            except OSError as erreur:
                print("\nImpossible d'enregistrer le réglage :", erreur)
            continue
        if question.lower() in ("aide", "help", "?"):
            print("\n" + texte_aide())
            continue
        if question.lower() == "reset":
            conversation.reinitialiser()
            print("Conversation effacée.")
            continue
        if not question:
            continue
        if question.lower() == "export":
            try:
                chemin = exporter_conversation(conversation)
            except OSError as erreur:
                print("\nImpossible d'enregistrer la conversation :", erreur)
                continue
            print(f"\nConversation enregistrée : {chemin}" if chemin else "\nRien à exporter : pose d'abord une question.")
            continue
        if question.lower() == "conso":
            print("\n" + CONSOMMATION.resume(prix_env("NOTEBOT_PRIX_ENTREE"), prix_env("NOTEBOT_PRIX_SORTIE")))
            continue
        if question.lower() == "notes":
            print("\n" + resume_notes())
            continue
        if question.lower() == "cherche" or question.lower().startswith("cherche "):
            print("\n" + recherche_rapide(question[7:]))
            continue
        if question.lower() == "revoir":
            print("\n" + resume_revision(sujets_a_revoir(charger_progres())))
            continue
        if question.lower() in ("progres", "progrès"):
            print("\n" + resume_progres(charger_progres()))
            continue
        if question.lower() == "cartes" or question.lower().startswith("cartes "):
            sujet = question[6:].strip()
            if not sujet:
                print("\n" + resume_paquets())
                continue
            refaire = sujet.lower() == "refaire" or sujet.lower().startswith("refaire ")
            if refaire:
                sujet = sujet[7:].strip()
                if not sujet:
                    print("Précise le sujet du paquet à refaire, par exemple : cartes refaire pointeurs")
                    continue
            chemin = chemin_paquet(sujet)
            paquet = None if refaire else charger_paquet(chemin)
            if paquet is None:
                try:
                    paquet = creer_paquet(sujet, conversation.client)
                except anthropic.APIError as erreur:
                    print("\nErreur de l'API :", erreur)
                except TropDEtapes as erreur:
                    print("\nErreur :", erreur)
                except OSError as erreur:
                    print("\nImpossible d'enregistrer les cartes :", erreur)
                if paquet is None:
                    continue
            _, vues = reviser_paquet(paquet)
            noter_activite("cartes", vues)
            try:
                sauver_paquet(paquet, chemin)
            except OSError as erreur:
                print("\nImpossible d'enregistrer ta révision :", erreur)
            continue
        if question.lower() == "fiche" or question.lower().startswith("fiche "):
            sujet = question[5:].strip()
            if not sujet:
                print("Précise un sujet, par exemple : fiche pointeurs")
                continue
            try:
                creer_fiche(sujet, conversation.client)
            except anthropic.APIError as erreur:
                print("\nErreur de l'API :", erreur)
            except TropDEtapes as erreur:
                print("\nErreur :", erreur)
            except OSError as erreur:
                print("\nImpossible d'enregistrer la fiche :", erreur)
            continue
        if question.lower() == "qcm" or question.lower().startswith("qcm "):
            niveau, sujet = lire_commande_quiz(question[3:])
            repere = len(conversation.notes_lues)
            try:
                verdicts = lancer_qcm(conversation, sujet, nombre=QUIZ_QUESTIONS, niveau=niveau)
            except anthropic.APIError as erreur:
                print("\nErreur de l'API :", erreur)
                continue
            except TropDEtapes as erreur:
                print("\nErreur :", erreur)
                continue
            if verdicts:
                noter_activite("qcm")
            try:
                if enregistrer_quiz(sujet or COURS or "", verdicts, niveau=niveau,
                                    notes=conversation.notes_depuis(repere)):
                    print("Résultat enregistré. Tape 'progres' pour voir ton évolution.")
            except OSError as erreur:
                print("\nImpossible d'enregistrer le résultat du QCM :", erreur)
            continue
        if question.lower() == "examen" or question.lower().startswith("examen "):
            minutes, sujet = lire_commande_examen(question[6:])
            repere = len(conversation.notes_lues)
            try:
                verdicts = lancer_examen(conversation, sujet, nombre=EXAMEN_QUESTIONS, minutes=minutes)
            except anthropic.APIError as erreur:
                print("\nErreur de l'API :", erreur)
                continue
            except TropDEtapes as erreur:
                print("\nErreur :", erreur)
                continue
            try:
                if verdicts:
                    noter_activite("examen")
                if verdicts and enregistrer_quiz(sujet or COURS or "", verdicts, niveau="examen",
                                                 notes=conversation.notes_depuis(repere)):
                    print("Résultat enregistré. Tape 'progres' pour voir ton évolution.")
            except OSError as erreur:
                print("\nImpossible d'enregistrer le résultat de l'examen :", erreur)
            continue
        if question.lower() == "quiz" or question.lower().startswith("quiz "):
            niveau, sujet = lire_commande_quiz(question[4:])
            if sujet.lower() == "revoir":
                a_revoir = sujets_a_revoir(charger_progres())
                if not a_revoir:
                    print("\n" + resume_revision(a_revoir))
                    continue
                sujet = a_revoir[0][0]
                reste = len(a_revoir) - 1
                print(f"\nSujet le plus en retard : {sujet}."
                      + (f" Encore {reste} autre{'s' if reste > 1 else ''} à revoir après." if reste else ""))
            repere = len(conversation.notes_lues)
            try:
                verdicts = lancer_quiz(conversation, sujet, nombre=QUIZ_QUESTIONS, niveau=niveau)
            except anthropic.APIError as erreur:
                print("\nErreur de l'API :", erreur)
                continue
            except TropDEtapes as erreur:
                print("\nErreur :", erreur)
                continue
            if verdicts:
                noter_activite("quiz")
            try:
                if enregistrer_quiz(sujet or COURS or "", verdicts, niveau=niveau,
                                    notes=conversation.notes_depuis(repere)):
                    print("Résultat enregistré. Tape 'progres' pour voir ton évolution.")
            except OSError as erreur:
                print("\nImpossible d'enregistrer le résultat du quiz :", erreur)
            continue

        try:
            texte, outils = conversation.envoyer(question)
        except anthropic.APIError as erreur:
            print("\nErreur de l'API :", erreur)
            continue
        except TropDEtapes as erreur:
            print("\nErreur :", erreur)
            continue

        noter_activite("questions")
        for outil in outils:
            print(f"  [outil] {outil['nom']}({outil['arguments']})")
        print("\nNoteBot :", texte)

    if CONSOMMATION.appels:
        print("\n" + CONSOMMATION.resume(prix_env("NOTEBOT_PRIX_ENTREE"), prix_env("NOTEBOT_PRIX_SORTIE")))
    print("À plus !")


if __name__ == "__main__":
    main()