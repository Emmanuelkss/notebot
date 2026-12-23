"""
Tests de NoteBot. Aucun ne fait d'appel réel à l'API : un faux client renvoie
des réponses préparées à l'avance.

Lancer les tests depuis la racine du projet :
    python -m unittest -v
"""

import datetime as dt
import json
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import script as s  # noqa: E402


# --------------------------------------------------------------------------
# Outils de test
# --------------------------------------------------------------------------

def objet(**champs):
    return types.SimpleNamespace(**champs)


def bloc_texte(texte):
    return objet(type="text", text=texte)


def bloc_outil(nom, arguments, identifiant="t1"):
    return objet(type="tool_use", id=identifiant, name=nom, input=arguments)


def reponse_api(*blocs, stop="end_turn", entree=10, sortie=5):
    return objet(stop_reason=stop, content=list(blocs),
                 usage=objet(input_tokens=entree, output_tokens=sortie))


class FauxClient:
    """Imite client.messages.create : renvoie les réponses données, dans l'ordre,
    et garde une copie des messages reçus à chaque appel."""

    def __init__(self, *reponses):
        self.reponses = list(reponses)
        self.recus = []
        self.systemes = []
        self.messages = objet(create=self._create)

    def _create(self, **arguments):
        self.recus.append(list(arguments["messages"]))
        self.systemes.append(arguments.get("system"))
        if callable(self.reponses[0]):
            return self.reponses[0](arguments["messages"])
        return self.reponses.pop(0)


class AvecDossierTemporaire(unittest.TestCase):
    """Fait pointer les dossiers et fichiers de NoteBot vers un dossier temporaire et restaure ses réglages après chaque test."""

    A_RESTAURER = ("DOSSIER", "FICHES", "CONVERSATIONS", "CARTES", "PROGRES", "ERREURS", "ACTIVITE",
                   "EXAMENS", "GLOSSAIRES", "HISTORIQUE", "REGLAGES",
                   "QUIZ_QUESTIONS", "EXAMEN_MINUTES", "EXAMEN_QUESTIONS", "NB_CARTES", "NIVEAU_QUIZ")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.racine = Path(self._tmp.name)
        self._anciens = {nom: getattr(s, nom) for nom in self.A_RESTAURER}
        s.DOSSIER = self.racine / "notes"
        s.FICHES = self.racine / "fiches"
        s.CONVERSATIONS = self.racine / "conversations"
        s.CARTES = self.racine / "cartes"
        s.PROGRES = self.racine / "progres.json"
        s.ERREURS = self.racine / "erreurs.json"
        s.ACTIVITE = self.racine / "activite.json"
        s.EXAMENS = self.racine / "examens.json"
        s.GLOSSAIRES = self.racine / "glossaires"
        s.HISTORIQUE = self.racine / "historique"
        s.REGLAGES = self.racine / "reglages.json"
        s.DOSSIER.mkdir()
        self._consommation = s.CONSOMMATION
        s.CONSOMMATION = s.Consommation()
        s.COURS = None

    def tearDown(self):
        for nom, valeur in self._anciens.items():
            setattr(s, nom, valeur)
        s.CONSOMMATION = self._consommation
        s.COURS = None
        self._tmp.cleanup()

    def note(self, nom, contenu):
        chemin = s.DOSSIER / nom
        chemin.parent.mkdir(parents=True, exist_ok=True)
        chemin.write_text(contenu, encoding="utf-8")
        return chemin


# --------------------------------------------------------------------------
# Lecture des notes et outils
# --------------------------------------------------------------------------

class TestNotes(AvecDossierTemporaire):
    def test_lister_ignore_les_extensions_non_prises_en_charge(self):
        self.note("b.md", "x")
        self.note("a.txt", "x")
        self.note("image.png", "x")
        self.assertEqual(s.lister_fichiers(), "a.txt\nb.md")

    def test_lister_sans_notes(self):
        self.assertEqual(s.lister_fichiers(), "Aucune note disponible.")

    def test_lire_fichier(self):
        self.note("a.txt", "bonjour")
        self.assertEqual(s.lire_fichier("a.txt"), "bonjour")

    def test_lire_fichier_refuse_de_sortir_du_dossier(self):
        (self.racine / "secret.txt").write_text("secret")
        self.assertEqual(s.lire_fichier("../secret.txt"), "Erreur : fichier non autorisé.")

    def test_lire_fichier_absent(self):
        self.assertIn("n'existe pas", s.lire_fichier("absent.txt"))

    def test_lire_fichier_tronque_les_longues_notes(self):
        self.note("long.txt", "x" * (s.MAX_CARACTERES + 10))
        texte = s.lire_fichier("long.txt")
        self.assertTrue(texte.endswith("[... contenu tronqué]"))
        self.assertEqual(texte.count("x"), s.MAX_CARACTERES)

    def test_chercher_sans_tenir_compte_des_majuscules(self):
        self.note("pointeurs.txt", "Les pointeurs\nAprès delete, mettre à NullPtr\n")
        self.assertEqual(s.chercher("nullptr"), "pointeurs.txt:2: Après delete, mettre à NullPtr")

    def test_chercher_sans_resultat(self):
        self.note("a.txt", "rien")
        self.assertEqual(s.chercher("avl"), "Aucun résultat pour 'avl'.")

    def test_chercher_vide(self):
        self.assertEqual(s.chercher("  "), "Erreur : texte de recherche vide.")

    def test_executer_outil_inconnu_ou_mauvais_arguments(self):
        self.assertIn("outil inconnu", s.executer_outil("effacer", {}))
        self.assertTrue(s.executer_outil("lire_fichier", {"mauvais": 1}).startswith("Erreur"))

    def test_recherche_rapide_conseille_quand_rien_nest_trouve(self):
        self.note("a.txt", "rien")
        self.assertIn("Astuce", s.recherche_rapide("  avl  "))
        self.assertIn("Précise", s.recherche_rapide(""))

    def test_resume_notes(self):
        self.assertIn("Aucune note", s.resume_notes())
        self.note("a.txt", "x" * 2048)
        self.assertIn("a.txt (2,0 Ko", s.resume_notes())

    def test_taille_lisible(self):
        self.assertEqual(s.taille_lisible(500), "500 o")
        self.assertEqual(s.taille_lisible(1536), "1,5 Ko")
        self.assertEqual(s.taille_lisible(3 * 1024 ** 2), "3,0 Mo")


class TestSousDossiers(AvecDossierTemporaire):
    def setUp(self):
        super().setUp()
        self.note("intro.txt", "Bienvenue")
        self.note("INF1120/pointeurs.txt", "Après delete, mettre à nullptr")
        self.note("INF1120/tp/enonce.md", "Le TP parle de nullptr")
        self.note("MAT1600/matrices.md", "Produit matriciel")
        self.note(".cache/secret.txt", "nullptr caché")
        self.note("INF1120/.brouillon.txt", "nullptr caché")

    def test_lister_avec_les_chemins_sans_fichiers_caches(self):
        self.assertEqual(s.lister_fichiers().splitlines(),
                         ["INF1120/pointeurs.txt", "INF1120/tp/enonce.md", "intro.txt", "MAT1600/matrices.md"])

    def test_lire_avec_le_chemin(self):
        self.assertEqual(s.lire_fichier("INF1120/tp/enonce.md"), "Le TP parle de nullptr")

    def test_lire_avec_le_nom_seul_si_aucune_ambiguite(self):
        self.assertEqual(s.lire_fichier("pointeurs.txt"), "Après delete, mettre à nullptr")

    def test_nom_ambigu(self):
        self.note("MAT1600/pointeurs.txt", "autre")
        message = s.lire_fichier("pointeurs.txt")
        self.assertIn("plusieurs notes", message)
        self.assertIn("INF1120/pointeurs.txt, MAT1600/pointeurs.txt", message)

    def test_fichiers_caches_refuses(self):
        self.assertEqual(s.lire_fichier(".cache/secret.txt"), "Erreur : fichier non autorisé.")
        self.assertEqual(s.lire_fichier("INF1120/.brouillon.txt"), "Erreur : fichier non autorisé.")

    def test_sortie_du_dossier_refusee(self):
        (self.racine / "secret.txt").write_text("secret")
        for nom in ("INF1120/../../secret.txt", str(self.racine / "secret.txt"), ".", "INF1120"):
            self.assertEqual(s.lire_fichier(nom), "Erreur : fichier non autorisé.", nom)

    @unittest.skipIf(sys.platform == "win32", "les liens symboliques demandent des droits sous Windows")
    def test_lien_vers_l_exterieur_ignore(self):
        (self.racine / "dehors.txt").write_text("nullptr de dehors")
        (s.DOSSIER / "lien.txt").symlink_to(self.racine / "dehors.txt")
        self.assertNotIn("lien.txt", s.lister_fichiers())
        self.assertEqual(s.lire_fichier("lien.txt"), "Erreur : fichier non autorisé.")

    def test_chercher_donne_le_chemin(self):
        self.assertEqual(s.chercher("nullptr").splitlines(),
                         ["INF1120/pointeurs.txt:1: Après delete, mettre à nullptr",
                          "INF1120/tp/enonce.md:1: Le TP parle de nullptr"])

    def test_resume_notes_avec_les_chemins(self):
        texte = s.resume_notes()
        self.assertIn("4 notes", texte)
        self.assertIn("- INF1120/tp/enonce.md (", texte)


class TestCours(AvecDossierTemporaire):
    def setUp(self):
        super().setUp()
        self.note("intro.txt", "nullptr général")
        self.note("INF1120/pointeurs.txt", "nullptr en C++")
        self.note("INF1120/tp/enonce.md", "TP")
        self.note("MAT1600/matrices.md", "matrices")
        (s.DOSSIER / "Vide").mkdir()
        (s.DOSSIER / ".cache").mkdir()

    def test_liste_des_cours(self):
        self.assertEqual(s.liste_cours(), [("INF1120", 2), ("MAT1600", 1)])
        self.assertIn("Cours actif : aucun", s.resume_cours())

    def test_choisir_un_cours_sans_tenir_compte_des_majuscules(self):
        self.assertIn("Cours actif : INF1120 (2 notes)", s.changer_cours("inf1120"))
        self.assertEqual(s.COURS, "INF1120")
        self.assertEqual(s.lister_fichiers().splitlines(), ["INF1120/pointeurs.txt", "INF1120/tp/enonce.md"])
        self.assertEqual(s.chercher("nullptr"), "INF1120/pointeurs.txt:1: nullptr en C++")
        self.assertIn("INF1120 (2 notes)  ← actif", s.resume_cours())
        self.assertEqual(s.liste_cours(), [("INF1120", 2), ("MAT1600", 1)])  # la liste reste complète

    def test_sous_dossier_plus_profond(self):
        s.changer_cours("inf1120/TP")
        self.assertEqual(s.COURS, "INF1120/tp")
        self.assertEqual(s.lister_fichiers(), "INF1120/tp/enonce.md")

    def test_notes_hors_du_cours_refusees(self):
        s.changer_cours("MAT1600")
        message = s.lire_fichier("INF1120/pointeurs.txt")
        self.assertIn("ne fait pas partie du cours actif « MAT1600 »", message)
        self.assertIn("ne fait pas partie", s.lire_fichier("intro.txt"))
        self.assertEqual(s.lire_fichier("matrices.md"), "matrices")  # nom seul, retrouvé dans le cours
        self.assertIn("n'existe pas", s.lire_fichier("pointeurs.txt"))  # pas cherché hors du cours

    def test_cours_inconnu_ou_interdit(self):
        for nom in ("Chimie", "..", "../notes", ".cache", "INF1120/pointeurs.txt"):
            self.assertIn("Je ne trouve pas", s.changer_cours(nom), nom)
            self.assertIsNone(s.COURS)

    def test_cours_vide_et_retour_a_tous(self):
        self.assertIn("aucune note", s.changer_cours("vide"))
        self.assertEqual(s.lister_fichiers(), "Aucune note disponible dans le cours « Vide ».")
        self.assertIn("toutes tes notes", s.changer_cours("tous"))
        self.assertIsNone(s.COURS)
        self.assertEqual(len(s.lister_fichiers().splitlines()), 4)

    def test_consigne_envoyee_a_claude(self):
        self.assertEqual(s.systeme(), s.SYSTEME)
        s.changer_cours("INF1120")
        self.assertIn("le cours « INF1120 »", s.systeme())
        client = FauxClient(reponse_api(bloc_texte("ok")))
        s.repondre([{"role": "user", "content": "?"}], client)
        self.assertIn("le cours « INF1120 »", client.systemes[0])


# --------------------------------------------------------------------------
# Échange avec l'API (faux client)
# --------------------------------------------------------------------------

class TestRepondre(AvecDossierTemporaire):
    def test_appel_d_outil_puis_reponse_finale(self):
        self.note("a.txt", "contenu")
        client = FauxClient(
            reponse_api(bloc_outil("lister_fichiers", {}), stop="tool_use"),
            reponse_api(bloc_texte("Tu as a.txt.")),
        )
        messages = [{"role": "user", "content": "Quelles notes ?"}]
        texte, outils = s.repondre(messages, client)
        self.assertEqual(texte, "Tu as a.txt.")
        self.assertEqual(outils, [{"nom": "lister_fichiers", "arguments": {}}])
        resultat = client.recus[1][-1]["content"][0]
        self.assertEqual((resultat["type"], resultat["content"]), ("tool_result", "a.txt"))

    def test_reponse_coupee_ne_garde_pas_l_appel_d_outil(self):
        client = FauxClient(reponse_api(bloc_texte("Début"), bloc_outil("chercher", {"texte": "x"}),
                                        stop="max_tokens"))
        messages = [{"role": "user", "content": "?"}]
        texte, _ = s.repondre(messages, client)
        self.assertIn("Réponse coupée", texte)
        self.assertTrue(all(b.type == "text" for b in messages[-1]["content"]))

    def test_trop_d_etapes(self):
        client = FauxClient(lambda _: reponse_api(bloc_outil("lister_fichiers", {}), stop="tool_use"))
        with self.assertRaises(s.TropDEtapes):
            s.repondre([{"role": "user", "content": "?"}], client)

    def test_consommation_additionnee(self):
        client = FauxClient(
            reponse_api(bloc_outil("lister_fichiers", {}), stop="tool_use", entree=100, sortie=20),
            reponse_api(bloc_texte("ok"), entree=150, sortie=30),
        )
        s.repondre([{"role": "user", "content": "?"}], client)
        self.assertEqual((s.CONSOMMATION.appels, s.CONSOMMATION.entree, s.CONSOMMATION.sortie), (2, 250, 50))

    def test_conversation_annule_la_question_en_cas_d_erreur(self):
        def erreur(_):
            raise RuntimeError("panne")
        conversation = s.Conversation(FauxClient(erreur))
        with self.assertRaises(RuntimeError):
            conversation.envoyer("Question")
        self.assertEqual(conversation.messages, [])

    def test_conversation_limite_l_historique(self):
        conversation = s.Conversation(FauxClient(lambda _: reponse_api(bloc_texte("ok"))))
        for i in range(s.MAX_QUESTIONS + 3):
            conversation.envoyer(f"Question {i}")
        questions = [m for m in conversation.messages if m["role"] == "user"]
        self.assertEqual(len(questions), s.MAX_QUESTIONS)
        self.assertEqual(questions[-1]["content"], f"Question {s.MAX_QUESTIONS + 2}")


class TestConsommation(unittest.TestCase):
    def test_cout_et_resume(self):
        c = s.Consommation()
        self.assertIn("Aucun appel", c.resume())
        c.ajouter(objet(input_tokens=2000, output_tokens=400, cache_read_input_tokens=700))
        c.ajouter(None)
        self.assertEqual((c.appels, c.entree, c.sortie), (2, 2700, 400))
        self.assertAlmostEqual(c.cout(3, 15), 0.0141)
        self.assertIn("0,0141 $", c.resume(3, 15))
        self.assertIn("NOTEBOT_PRIX_ENTREE", c.resume())

    def test_prix_env(self):
        anciens = dict(s.os.environ)
        try:
            for valeur, attendu in (("3,5", 3.5), ("15", 15.0), ("abc", None), ("-1", None), ("", None)):
                s.os.environ["NOTEBOT_TEST_PRIX"] = valeur
                self.assertEqual(s.prix_env("NOTEBOT_TEST_PRIX"), attendu, valeur)
        finally:
            s.os.environ.clear()
            s.os.environ.update(anciens)


# --------------------------------------------------------------------------
# Quiz
# --------------------------------------------------------------------------

class TestQuiz(AvecDossierTemporaire):
    def test_lire_verdict(self):
        self.assertEqual(s.lire_verdict("Verdict : correct\nBravo"), "correct")
        self.assertEqual(s.lire_verdict("**Verdict :** Partiel"), "partiel")
        self.assertEqual(s.lire_verdict("verdict:incorrect"), "incorrect")
        self.assertIsNone(s.lire_verdict("Bonne réponse !"))

    def test_score(self):
        self.assertEqual(s.points_quiz(["correct", "partiel", None, "incorrect"]), (1.5, 3))
        self.assertIn("1.5/3 (50 %)", s.resume_score(["correct", "partiel", "incorrect"]))
        self.assertIn("Parfait", s.resume_score(["correct"]))
        self.assertIn("aucune réponse notée", s.resume_score([None]))

    def test_lire_commande_quiz(self):
        self.assertEqual(s.lire_commande_quiz(""), ("normal", ""))
        self.assertEqual(s.lire_commande_quiz(" AVL "), ("normal", "AVL"))
        self.assertEqual(s.lire_commande_quiz("Difficile les AVL"), ("difficile", "les AVL"))
        self.assertEqual(s.lire_commande_quiz("facile"), ("facile", ""))
        self.assertEqual(s.lire_commande_quiz("difficiles AVL"), ("normal", "difficiles AVL"))

    def test_consignes_selon_le_niveau(self):
        self.assertEqual(s.demande_question(1, 5, "AVL"), s.demande_question(1, 5, "AVL", "normal"))
        self.assertIn("Niveau difficile", s.demande_question(1, 5, "AVL", "difficile"))
        self.assertIn("indulgent", s.demande_correction("x", "facile"))

    def test_lancer_quiz(self):
        def reponses(messages):
            dernier = messages[-1]["content"]
            if dernier.startswith("Ma réponse"):
                return reponse_api(bloc_texte("Verdict : partiel\nPresque."))
            return reponse_api(bloc_texte("Pourquoi rééquilibrer un AVL ?"))
        client = FauxClient(reponses)
        conversation = s.Conversation(client)
        saisies = iter(["pour rester en O(log n)", "", "stop"])
        affiche = []
        verdicts = s.lancer_quiz(conversation, "AVL", nombre=5, demander=lambda _: next(saisies),
                                 afficher=lambda *a: affiche.append(" ".join(map(str, a))), niveau="difficile")
        self.assertEqual(verdicts, ["partiel", "partiel"])  # 'stop' arrête avant la 3e correction
        self.assertTrue(any("niveau difficile" in ligne for ligne in affiche))
        envoyes = [m["content"] for m in conversation.messages if m["role"] == "user"]
        self.assertTrue(envoyes[3].startswith("Ma réponse : je ne sais pas"))  # réponse vide
        carnet = s.charger_carnet()["cartes"]  # les deux réponses partielles sont notées une seule fois
        self.assertEqual([(c["question"], c["reponse"], c["sujet"], c["ratee"]) for c in carnet],
                         [("Pourquoi rééquilibrer un AVL ?", "Presque.", "AVL", 2)])


class FausseHorloge:
    """Horloge que les tests avancent à la main, à la place de time.monotonic."""

    def __init__(self):
        self.maintenant = 1000.0

    def __call__(self):
        return self.maintenant


class TestExamen(AvecDossierTemporaire):
    CORRECTION = ("Question 1 — Verdict : correct\nBien.\n"
                  "**Question 2 — Verdict : partiel**\nIncomplet.\n"
                  "Question 3 - verdict: Incorrect\nNon.\n"
                  "À retravailler : les rotations.")

    def client(self):
        def reponses(messages):
            dernier = messages[-1]["content"]
            if dernier.startswith("Mode examen"):
                return reponse_api(bloc_texte(self.CORRECTION))
            return reponse_api(bloc_texte(f"Question n°{len(messages)} ?"))
        return FauxClient(reponses)

    def test_progression_des_niveaux(self):
        self.assertEqual([s.niveau_examen(i, 10) for i in range(1, 11)],
                         ["facile"] * 3 + ["normal"] * 4 + ["difficile"] * 3)
        self.assertEqual([s.niveau_examen(i, 3) for i in range(1, 4)], ["facile", "normal", "difficile"])

    def test_lire_commande_examen(self):
        self.assertEqual(s.lire_commande_examen(""), (s.EXAMEN_MINUTES, ""))
        self.assertEqual(s.lire_commande_examen(" 30 "), (30, ""))
        self.assertEqual(s.lire_commande_examen("45 les AVL"), (45, "les AVL"))
        self.assertEqual(s.lire_commande_examen("AVL"), (s.EXAMEN_MINUTES, "AVL"))
        self.assertEqual(s.lire_commande_examen("0 AVL"), (s.EXAMEN_MINUTES, "0 AVL"))

    def test_lire_verdicts_examen(self):
        self.assertEqual(s.lire_verdicts_examen(self.CORRECTION, 4), ["correct", "partiel", "incorrect", None])
        self.assertEqual(s.lire_verdicts_examen("Question 9 — Verdict : correct", 2), [None, None])

    def test_examen_complet_corrige_en_une_seule_fois(self):
        client = self.client()
        horloge = FausseHorloge()
        saisies = iter(["réponse 1", "", "réponse 3"])

        def demander(_):
            horloge.maintenant += 60
            return next(saisies)
        affiche = []
        verdicts = s.lancer_examen(s.Conversation(client), "AVL", nombre=3, minutes=10, demander=demander,
                                   afficher=lambda *a: affiche.append(" ".join(map(str, a))), horloge=horloge)
        self.assertEqual(verdicts, ["correct", "partiel", "incorrect"])
        self.assertEqual(len(client.recus), 4)  # 3 questions + 1 seule correction
        copie = client.recus[-1][-1]["content"]
        self.assertIn("Question 1 (niveau facile)", copie)
        self.assertIn("Question 3 (niveau difficile)", copie)
        self.assertIn("Ma réponse : je ne sais pas", copie)  # réponse vide
        carnet = s.charger_carnet()["cartes"]
        self.assertEqual([c["reponse"] for c in carnet], ["Incomplet.", "Non.\nÀ retravailler : les rotations."])
        bilan = affiche[-1]
        self.assertIn("Note : 1.5/3 (50 %)", bilan)
        self.assertIn("Temps utilisé : 3 min 00 s", bilan)
        self.assertIn("Questions difficiles : 0/1", bilan)
        self.assertTrue(any("il reste 10 min 00 s" in ligne for ligne in affiche))

    def test_temps_ecoule(self):
        client = self.client()
        horloge = FausseHorloge()
        pas = iter([60, 120, 60])  # la 2e réponse arrive après 3 minutes au total, pour 2 minutes accordées

        def demander(_):
            horloge.maintenant += next(pas)
            return "ma réponse"
        affiche = []
        verdicts = s.lancer_examen(s.Conversation(client), nombre=3, minutes=2, demander=demander,
                                   afficher=lambda *a: affiche.append(" ".join(map(str, a))), horloge=horloge)
        self.assertEqual(verdicts, ["correct", "incorrect", "incorrect"])
        self.assertNotIn("Question 2 (", client.recus[-1][-1]["content"])
        self.assertTrue(any("Temps écoulé" in ligne for ligne in affiche))
        self.assertIn("Temps utilisé : 2 min 00 s", affiche[-1])
        self.assertIn("temps écoulé (comptées incorrectes) : 2", affiche[-1])

    def test_abandon(self):
        client = self.client()
        verdicts = s.lancer_examen(s.Conversation(client), nombre=3, demander=lambda _: "stop",
                                   afficher=lambda *a: None, horloge=FausseHorloge())
        self.assertEqual(verdicts, [])
        self.assertEqual(len(client.recus), 1)  # aucune correction demandée

    def test_export_lisible(self):
        self.assertEqual(s.question_affichee(s.demande_correction_examen([(1, "Q ?", "R", "facile")])),
                         "*Examen blanc : mes réponses à corriger*")


class TestCarnetErreurs(AvecDossierTemporaire):
    def test_sans_verdict(self):
        self.assertEqual(s.sans_verdict("Verdict : incorrect\nC'est nullptr."), "C'est nullptr.")
        self.assertEqual(s.sans_verdict("**Question 2 — Verdict : partiel**\nIncomplet."), "Incomplet.")
        self.assertEqual(s.sans_verdict("Pas de verdict ici."), "Pas de verdict ici.")

    def test_sections_examen(self):
        texte = "Intro\nQuestion 1 — Verdict : correct\nA\n**Question 2 — Verdict : partiel**\nB\nC"
        self.assertEqual(s.sections_examen(texte), {1: "Question 1 — Verdict : correct\nA",
                                                    2: "**Question 2 — Verdict : partiel**\nB\nC"})

    def test_noter_sans_doublon(self):
        date = dt.datetime(2026, 12, 5, 21)
        self.assertTrue(s.noter_erreur("Que vaut p après delete ?", "Verdict : incorrect\nIndéfini.", "", date=date))
        self.assertTrue(s.noter_erreur("que vaut p après delete ?", "Verdict : partiel\nÀ mettre à nullptr.", "C++"))
        self.assertFalse(s.noter_erreur("Q ?", "Verdict : incorrect"))  # correction vide
        cartes = s.charger_carnet()["cartes"]
        self.assertEqual(len(cartes), 1)
        self.assertEqual((cartes[0]["reponse"], cartes[0]["ratee"], cartes[0]["sujet"], cartes[0]["date"]),
                         ("À mettre à nullptr.", 2, s.SUJET_GENERAL, "2026-12-05T21:00"))

    def test_resume(self):
        self.assertIn("vide", s.resume_carnet(s.charger_carnet()))
        s.noter_erreur("Q1 ?", "Verdict : incorrect\nR1", "AVL")
        s.noter_erreur("Q2 ?", "Verdict : incorrect\nR2", "AVL")
        s.noter_erreur("Q3 ?", "Verdict : incorrect\nR3", "Tri")
        texte = s.resume_carnet(s.charger_carnet())
        self.assertIn("3 questions à retravailler", texte)
        self.assertLess(texte.index("- AVL : 2"), texte.index("- Tri : 1"))

    def test_erreur_retiree_apres_deux_reussites_d_affilee(self):
        s.noter_erreur("Q1 ?", "Verdict : incorrect\nR1")
        s.noter_erreur("Q2 ?", "Verdict : incorrect\nR2")
        silence = lambda *a: None
        # 1re révision : Q1 sue, Q2 ratée
        saisies = iter(["", "o", "", "n"])
        self.assertEqual(s.reviser_carnet(demander=lambda _: next(saisies), afficher=silence), 0)
        # 2e révision : Q2 sue (1 fois), Q1 sue (2e fois d'affilée) -> Q1 retirée
        saisies = iter(["", "o", "", "o"])
        self.assertEqual(s.reviser_carnet(demander=lambda _: next(saisies), afficher=silence), 1)
        cartes = s.charger_carnet()["cartes"]
        self.assertEqual([(c["question"], c["serie"]) for c in cartes], [("Q2 ?", 1)])
        # une nouvelle erreur sur Q2 remet sa série à zéro
        s.noter_erreur("Q2 ?", "Verdict : incorrect\nR2 bis")
        self.assertEqual(s.charger_carnet()["cartes"][0]["serie"], 0)

    def test_revision_du_carnet_comptee_dans_le_bilan(self):
        s.noter_erreur("Q1 ?", "Verdict : incorrect\nR1")
        saisies = iter(["", "o"])
        s.reviser_carnet(demander=lambda _: next(saisies), afficher=lambda *a: None)
        self.assertEqual(s.charger_activite()[dt.date.today().isoformat()], {"erreurs": 1})

    def test_carnet_vide(self):
        affiche = []
        self.assertEqual(s.reviser_carnet(demander=lambda _: "", afficher=affiche.append), 0)
        self.assertIn("vide", affiche[0])


class TestFeynman(AvecDossierTemporaire):
    REPONSE = ("**Note : 6/10**\nJuste : l'adresse mémoire.\nManque : le déréférencement avec *.\n"
               "Corrigé : un pointeur contient l'adresse d'une variable (pointeurs.txt).")

    def test_lire_note(self):
        self.assertEqual(s.lire_note_feynman("Note : 8/10\nBien."), 8)
        self.assertEqual(s.lire_note_feynman(self.REPONSE), 6)
        self.assertEqual(s.lire_note_feynman("note: 7,5 / 10"), 7.5)
        self.assertIsNone(s.lire_note_feynman("Note : 12/10"))
        self.assertIsNone(s.lire_note_feynman("Très bien !"))
        self.assertTrue(s.sans_note(self.REPONSE).startswith("Juste :"))

    def test_lire_explication_sur_plusieurs_lignes(self):
        saisies = iter(["Un pointeur, c'est", "  une adresse.  ", "", "ignoré"])
        self.assertEqual(s.lire_explication(lambda _: next(saisies)), "Un pointeur, c'est\n  une adresse.")
        self.assertIsNone(s.lire_explication(lambda _: ""))
        self.assertIsNone(s.lire_explication(lambda _: "stop"))

    def lancer(self, reponse, saisies):
        client = FauxClient(reponse_api(bloc_texte(reponse)))
        saisies = iter(saisies)
        affiche = []
        note = s.lancer_feynman(s.Conversation(client), "les pointeurs", demander=lambda _: next(saisies),
                                afficher=lambda *a: affiche.append(" ".join(map(str, a))))
        return note, client, affiche

    def test_note_basse_ajoutee_au_carnet(self):
        note, client, affiche = self.lancer(self.REPONSE, ["Une adresse.", ""])
        self.assertEqual(note, 6)
        self.assertIn("Mon explication :\nUne adresse.\n", client.recus[0][-1]["content"])
        self.assertEqual(s.charger_progres()[0]["points"], 6)
        self.assertEqual(s.charger_progres()[0]["total"], 10)
        carnet = s.charger_carnet()["cartes"]
        self.assertEqual(carnet[0]["question"], "Explique : les pointeurs")
        self.assertTrue(carnet[0]["reponse"].startswith("Juste :"))
        self.assertEqual(s.charger_activite()[dt.date.today().isoformat()], {"explications": 1})
        self.assertIn("ajoutée à ton carnet", affiche[-1])

    def test_bonne_note_pas_dans_le_carnet(self):
        note, _, _ = self.lancer("Note : 9/10\nTrès clair.", ["Explication.", ""])
        self.assertEqual(note, 9)
        self.assertEqual(s.charger_carnet()["cartes"], [])

    def test_sans_note_rien_n_est_enregistre(self):
        note, _, affiche = self.lancer("Bonne explication !", ["Explication.", ""])
        self.assertIsNone(note)
        self.assertEqual(s.charger_progres(), [])
        self.assertIn("rien n'est enregistré", affiche[-1])

    def test_annulation_sans_appel(self):
        note, client, _ = self.lancer(self.REPONSE, ["stop"])
        self.assertIsNone(note)
        self.assertEqual(client.recus, [])

    def test_export_lisible(self):
        texte = s.question_affichee(s.demande_feynman("les AVL", "Un arbre\néquilibré."))
        self.assertEqual(texte, "*Méthode Feynman : les AVL*\n\nUn arbre\néquilibré.")


class TestPlanning(AvecDossierTemporaire):
    AUJOURDHUI = dt.date(2026, 12, 8)  # un mardi

    def setUp(self):
        super().setUp()
        self.note("INF1120/pointeurs.txt", "x")
        self.note("INF1120/avl.md", "x")
        self.note("INF1120/tri-rapide.md", "x")
        self.note("MAT1600/matrices.md", "x")

    def test_lire_date(self):
        a = self.AUJOURDHUI
        self.assertEqual(s.lire_date("2026-12-15", a), dt.date(2026, 12, 15))
        self.assertEqual(s.lire_date("15/12", a), dt.date(2026, 12, 15))
        self.assertEqual(s.lire_date("5/1", a), dt.date(2027, 1, 5))  # déjà passé cette année
        self.assertEqual(s.lire_date("15/12/2027", a), dt.date(2027, 12, 15))
        for texte in ("31/02", "demain", "15-12", ""):
            self.assertIsNone(s.lire_date(texte, a), texte)

    def test_dernier_score(self):
        historique = [{"sujet": "Les pointeurs", "points": 1, "total": 5},
                      {"sujet": "pointeurs", "points": 4, "total": 5},
                      {"sujet": "tri rapide", "points": 2, "total": 4}]
        self.assertEqual(s.dernier_score(Path("pointeurs.txt"), historique), 80)
        self.assertEqual(s.dernier_score(Path("tri-rapide.md"), historique), 50)
        self.assertIsNone(s.dernier_score(Path("avl.md"), historique))

    def test_plan_jamais_testees_puis_plus_faibles_et_veille(self):
        historique = [{"sujet": "pointeurs", "points": 1, "total": 5}, {"sujet": "tri rapide", "points": 4, "total": 5}]
        plan = s.plan_revision("INF1120", dt.date(2026, 12, 12), historique, self.AUJOURDHUI)
        self.assertEqual([jour.day for jour, _ in plan], [8, 9, 10, 11])
        self.assertIn("relis INF1120/avl.md puis 'quiz avl' (jamais testée)", plan[0][1][0])
        self.assertIn("pointeurs.txt", plan[1][1][0])
        self.assertIn("(dernier score 20 %)", plan[1][1][0])
        self.assertIn("tri-rapide.md", plan[2][1][0])
        self.assertEqual(plan[3][1], ["examen blanc ('cours INF1120' puis 'examen')", "carnet d'erreurs ('erreurs revoir')"])

    def test_plus_de_notes_que_de_jours(self):
        plan = s.plan_revision("INF1120", dt.date(2026, 12, 10), [], self.AUJOURDHUI)
        self.assertEqual([len(taches) for _, taches in plan], [3, 2])  # 3 notes en 1 jour, puis la veille

    def test_plus_de_jours_que_de_notes(self):
        plan = s.plan_revision("MAT1600", dt.date(2026, 12, 12), [], self.AUJOURDHUI)
        self.assertTrue(all("matrices.md" in taches[0] for _, taches in plan[:3]))

    def test_examen_demain_ou_passe(self):
        plan = s.plan_revision(s.TOUT, dt.date(2026, 12, 9), [], self.AUJOURDHUI)
        self.assertEqual(plan, [(self.AUJOURDHUI, ["examen blanc ('examen')", "carnet d'erreurs ('erreurs revoir')"])])
        self.assertEqual(s.plan_revision(s.TOUT, self.AUJOURDHUI, [], self.AUJOURDHUI), [])

    def test_programmer_puis_resumer_et_annuler(self):
        texte = s.programmer_examen("12/12 inf1120", [], aujourdhui=self.AUJOURDHUI)
        self.assertIn("l'examen INF1120, le sam 12 déc. (dans 4 jours)", texte)
        self.assertIn("Aujourd'hui : relis INF1120/avl.md", texte)
        self.assertIn("Demain : ", texte)
        self.assertEqual(s.charger_examens(), {"INF1120": dt.date(2026, 12, 12)})
        s.programmer_examen("20/12", [], aujourdhui=self.AUJOURDHUI)  # sans cours : toutes les notes
        resume = s.resume_planning(s.charger_examens(), [], self.AUJOURDHUI)
        self.assertLess(resume.index("INF1120 : sam 12 déc., dans 4 jours"), resume.index("Examen : dim 20 déc."))
        self.assertIn("Examen INF1120 retiré", s.annuler_examen("inf1120"))
        self.assertIn("Aucun examen enregistré", s.annuler_examen("Chimie"))
        self.assertEqual(list(s.charger_examens()), [s.TOUT])

    def test_cours_actif_utilise_par_defaut(self):
        s.changer_cours("MAT1600")
        s.programmer_examen("12/12", [], aujourdhui=self.AUJOURDHUI)
        self.assertEqual(list(s.charger_examens()), ["MAT1600"])
        # le plan d'un autre cours reste complet, même si MAT1600 est actif
        self.assertEqual(len(s.notes_du_cours("INF1120")), 3)

    def test_erreurs(self):
        a = self.AUJOURDHUI
        self.assertIn("pas compris la date", s.programmer_examen("bientôt INF1120", [], aujourdhui=a))
        self.assertIn("déjà passée", s.programmer_examen("2026-12-08", [], aujourdhui=a))
        self.assertIn("Je ne trouve pas de cours « Chimie »", s.programmer_examen("12/12 Chimie", [], aujourdhui=a))
        self.assertEqual(s.charger_examens(), {})
        self.assertIn("Aucun examen à venir", s.resume_planning({}, [], a))
        s.EXAMENS.write_text("{abîmé")
        self.assertEqual(s.charger_examens(), {})


class TestGlossaire(AvecDossierTemporaire):
    TEXTE = ("Voici le glossaire :\n\n"
             "- **Pointeur** : variable qui contient une adresse mémoire (INF1120/pointeurs.txt).\n"
             "2. nullptr : valeur d'un pointeur qui ne pointe sur rien (pointeurs.txt)\n"
             "**AVL** : arbre binaire de recherche équilibré (avl.md)\n"
             "Arbre AVL : arbre où les hauteurs des sous-arbres diffèrent d'au plus 1\n"
             "pointeur : doublon à ignorer (pointeurs.txt)\n"
             "Ceci est une phrase beaucoup trop longue pour être un terme du glossaire : ignorée\n"
             "Ligne sans deux-points")

    def test_lire_glossaire(self):
        termes = s.lire_glossaire(self.TEXTE)
        self.assertEqual([t["terme"] for t in termes], ["Arbre AVL", "AVL", "nullptr", "Pointeur"])
        pointeur = termes[-1]
        self.assertEqual((pointeur["definition"], pointeur["source"]),
                         ("variable qui contient une adresse mémoire", "INF1120/pointeurs.txt"))
        self.assertEqual(termes[0]["source"], "")

    def test_normaliser(self):
        self.assertEqual(s.normaliser("  Récursivité  Terminale! "), "recursivite terminale")
        self.assertEqual(s.normaliser("C++"), "c++")

    def creer(self):
        client = FauxClient(reponse_api(bloc_texte(self.TEXTE)))
        return s.creer_glossaire(client, afficher=lambda *a: None), client

    def test_creer_et_recharger(self):
        glossaire, client = self.creer()
        self.assertEqual(len(glossaire["termes"]), 4)
        self.assertIn("de toutes mes notes", client.recus[0][0]["content"])
        self.assertTrue((s.GLOSSAIRES / "toutes-mes-notes.json").exists())
        self.assertEqual(s.charger_glossaire(), glossaire)
        self.assertIsNone(s.charger_glossaire("INF1120"))
        self.assertIn("4 termes", s.resume_glossaire(glossaire))

    def test_glossaire_par_cours(self):
        self.note("INF1120/pointeurs.txt", "x")
        s.changer_cours("INF1120")
        glossaire, client = self.creer()
        self.assertIn("du cours « INF1120 »", client.recus[0][0]["content"])
        self.assertTrue((s.GLOSSAIRES / "inf1120.json").exists())
        self.assertEqual(glossaire["cours"], "INF1120")
        self.assertIn("du cours INF1120", s.resume_glossaire(glossaire))

    def test_definir(self):
        glossaire, _ = self.creer()
        self.assertEqual(s.definir("POINTEUR", glossaire),
                         "Pointeur : variable qui contient une adresse mémoire (INF1120/pointeurs.txt)")
        self.assertEqual(s.definir("nullptr", glossaire), "nullptr : valeur d'un pointeur qui ne pointe sur rien (pointeurs.txt)")
        self.assertTrue(s.definir("pointuer", glossaire).startswith("Tu voulais dire « Pointeur » ?"))
        self.assertTrue(s.definir("arbre", glossaire).startswith("Arbre AVL :"))
        plusieurs = s.definir("avl", glossaire)
        self.assertTrue(plusieurs.startswith("AVL :"))  # l'exact passe avant les partiels
        self.assertIn("n'est pas dans le glossaire", s.definir("matrice", glossaire))
        self.assertIn("Précise", s.definir("  ", glossaire))

    def test_aucune_note_ou_reponse_illisible(self):
        client = FauxClient(reponse_api(bloc_texte(s.AUCUNE_NOTE)))
        self.assertIsNone(s.creer_glossaire(client, afficher=lambda *a: None))
        client = FauxClient(reponse_api(bloc_texte("Désolé, je ne peux pas.")))
        self.assertIsNone(s.creer_glossaire(client, afficher=lambda *a: None))
        self.assertFalse(s.GLOSSAIRES.exists())

    def test_fichier_abime(self):
        s.GLOSSAIRES.mkdir()
        (s.GLOSSAIRES / "toutes-mes-notes.json").write_text("{abîmé")
        self.assertIsNone(s.charger_glossaire())


class TestSaisie(AvecDossierTemporaire):
    def setUp(self):
        super().setUp()
        self.note("INF1120/pointeurs.txt", "x")
        self.note("MAT1600/matrices.md", "x")
        client = FauxClient(reponse_api(bloc_texte("Arbre AVL : arbre équilibré\nPointeur : une adresse")))
        s.creer_glossaire(client, afficher=lambda *a: None)

    def test_commandes(self):
        self.assertEqual(s.completions("qu"), ["quitter", "quiz "])
        self.assertEqual(s.completions("GLO"), ["glossaire "])
        self.assertEqual(s.completions("xyz"), [])
        self.assertIn("bilan", s.completions(""))

    def test_arguments(self):
        self.assertEqual(s.completions("quiz d"), ["quiz difficile"])
        self.assertEqual(s.completions("cours inf"), ["cours INF1120"])
        self.assertEqual(s.completions("cours "), ["cours INF1120", "cours MAT1600", "cours tous"])
        self.assertEqual(s.completions("def arbre"), ["def Arbre AVL"])  # terme avec une espace
        self.assertEqual(s.completions("feynman poin"), ["feynman Pointeur"])
        self.assertEqual(s.completions("erreurs r"), ["erreurs revoir"])
        self.assertEqual(s.completions("bilan x"), [])

    def test_paquets_de_cartes(self):
        s.CARTES.mkdir()
        s.sauver_paquet({"sujet": "Les pointeurs", "cartes": [{"question": "q", "reponse": "r"}]},
                        s.CARTES / "les-pointeurs.json")
        self.assertEqual(s.completions("cartes "), ["cartes Les pointeurs", "cartes refaire"])

    @unittest.skipIf(sys.platform == "win32", "readline n'existe pas sous Windows")
    def test_readline_et_historique(self):
        readline = s.activer_saisie()
        if readline is None:
            self.skipTest("module readline absent")
        try:
            readline.clear_history()
            self.assertEqual(readline.get_completer()("", 0), s.completions("")[0])
            readline.add_history("quiz AVL")
            s.sauver_historique(readline)
            readline.clear_history()
            readline.read_history_file(s.HISTORIQUE)  # relu comme NoteBot le relira au prochain lancement
            self.assertEqual(readline.get_history_item(readline.get_current_history_length()), "quiz AVL")
            s.sauver_historique(None)  # sans readline : rien ne se passe
        finally:
            readline.set_completer(None)
            readline.clear_history()


class TestReglages(AvecDossierTemporaire):
    def test_valeurs_par_defaut(self):
        self.assertEqual(s.charger_reglages(), s.REGLAGES_DEFAUT)
        self.assertIn("- quiz : 5 questions par quiz (de 1 à 20)", s.texte_reglages(s.charger_reglages()))

    def test_changer_et_appliquer(self):
        self.assertEqual(s.changer_reglage("quiz 8"), "C'est noté : 8 questions par quiz.")
        self.assertEqual(s.changer_reglage("Examen 45"), "C'est noté : 45 minutes pour un examen blanc.")
        s.changer_reglage("examen-questions 15")
        s.changer_reglage("cartes 20")
        s.changer_reglage("niveau difficile")
        self.assertEqual((s.QUIZ_QUESTIONS, s.EXAMEN_MINUTES, s.EXAMEN_QUESTIONS, s.NB_CARTES), (8, 45, 15, 20))
        self.assertEqual(s.lire_commande_quiz("AVL"), ("difficile", "AVL"))
        self.assertEqual(s.lire_commande_examen(""), (45, ""))
        self.assertIn("8 questions sur tes notes", s.texte_aide())
        self.assertEqual(json.loads(s.REGLAGES.read_text()),
                         {"cartes": 20, "examen": 45, "examen-questions": 15, "niveau": "difficile", "quiz": 8})

    def test_valeurs_refusees(self):
        self.assertIn("entre 1 et 20", s.changer_reglage("quiz 50"))
        self.assertIn("entre 1 et 20", s.changer_reglage("quiz beaucoup"))
        self.assertIn("Niveaux possibles", s.changer_reglage("niveau expert"))
        self.assertIn("oui ou non", s.changer_reglage("retenir-cours peut-être"))
        self.assertIn("Réglage inconnu", s.changer_reglage("couleur bleu"))
        self.assertFalse(s.REGLAGES.exists())

    def test_fichier_abime_ou_invalide(self):
        s.REGLAGES.write_text("{abîmé")
        self.assertEqual(s.charger_reglages(), s.REGLAGES_DEFAUT)
        s.REGLAGES.write_text(json.dumps({"quiz": 99, "examen": True, "niveau": "expert", "cartes": 12, "cours": 3}))
        self.assertEqual(s.charger_reglages(), {**s.REGLAGES_DEFAUT, "cartes": 12})

    def test_defaut_garde_le_cours(self):
        s.changer_reglage("quiz 8")
        s.sauver_reglages({**s.charger_reglages(), "cours": "INF1120"})
        self.assertEqual(s.changer_reglage("defaut"), "Réglages remis par défaut.")
        self.assertEqual(s.QUIZ_QUESTIONS, 5)
        self.assertEqual(json.loads(s.REGLAGES.read_text()), {"cours": "INF1120"})

    def test_cours_retenu_entre_les_seances(self):
        self.note("INF1120/a.txt", "x")
        s.changer_cours("inf1120")
        s.memoriser_cours()
        s.COURS = None  # nouvelle séance
        self.assertIn("Cours actif : INF1120 (retenu", s.restaurer_cours(s.charger_reglages()))
        self.assertEqual(s.COURS, "INF1120")
        s.changer_cours("tous")
        s.memoriser_cours()
        s.COURS = None
        self.assertIsNone(s.restaurer_cours(s.charger_reglages()))

    def test_cours_disparu_ou_non_retenu(self):
        s.sauver_reglages({**s.REGLAGES_DEFAUT, "cours": "Chimie"})
        self.assertIn("n'existe plus", s.restaurer_cours(s.charger_reglages()))
        self.assertIsNone(s.COURS)
        self.note("INF1120/a.txt", "x")
        s.changer_reglage("retenir-cours non")
        s.changer_cours("INF1120")
        s.memoriser_cours()
        self.assertIsNone(s.charger_reglages()["cours"])

    def test_completion(self):
        self.assertEqual(s.completions("regl"), ["reglages "])
        self.assertEqual(s.completions("reglages ex"), ["reglages examen", "reglages examen-questions"])


class TestCouverture(AvecDossierTemporaire):
    def setUp(self):
        super().setUp()
        self.note("INF1120/pointeurs.txt", "Les pointeurs")
        self.note("INF1120/avl.md", "Les AVL")
        self.note("INF1120/tri.md", "Le tri")

    def test_notes_lues_retenues_par_la_conversation(self):
        client = FauxClient(
            reponse_api(bloc_outil("lire_fichier", {"nom": "pointeurs.txt"}, "a"),
                        bloc_outil("lire_fichier", {"nom": "../secret.txt"}, "b"), stop="tool_use"),
            reponse_api(bloc_outil("lire_fichier", {"nom": "INF1120/pointeurs.txt"}), stop="tool_use"),
            reponse_api(bloc_texte("ok")),
            reponse_api(bloc_outil("lire_fichier", {"nom": "INF1120/avl.md"}), stop="tool_use"),
            reponse_api(bloc_texte("ok")),
        )
        conversation = s.Conversation(client)
        conversation.envoyer("Question 1")
        repere = len(conversation.notes_lues)
        conversation.envoyer("Question 2")
        self.assertEqual(conversation.notes_lues, ["INF1120/pointeurs.txt", "INF1120/pointeurs.txt", "INF1120/avl.md"])
        self.assertEqual(conversation.notes_depuis(0), ["INF1120/pointeurs.txt", "INF1120/avl.md"])
        self.assertEqual(conversation.notes_depuis(repere), ["INF1120/avl.md"])

    def test_resoudre_note(self):
        self.assertEqual(s.resoudre_note("avl.md"), "INF1120/avl.md")
        self.assertEqual(s.resoudre_note("INF1120/tri.md"), "INF1120/tri.md")
        self.assertIsNone(s.resoudre_note("absent.md"))
        self.assertIsNone(s.resoudre_note("../avl.md"))
        self.assertIsNone(s.resoudre_note(""))

    def test_un_quiz_compte_pour_les_notes_qu_il_a_utilisees(self):
        # « C++ » ne ressemble pas à « pointeurs », mais le quiz a lu pointeurs.txt
        s.enregistrer_quiz("C++", ["correct", "incorrect"], notes=["INF1120/pointeurs.txt"])
        historique = s.charger_progres()
        self.assertEqual(historique[0]["notes"], ["INF1120/pointeurs.txt"])
        notes = {n.name: n for n in s.fichiers_notes()}
        self.assertEqual(s.dernier_score(notes["pointeurs.txt"], historique), 50)
        self.assertIsNone(s.dernier_score(notes["avl.md"], historique))

    def test_un_resultat_avec_notes_ne_compte_pas_par_son_nom(self):
        s.enregistrer_quiz("avl", ["correct"], notes=["INF1120/tri.md"])
        notes = {n.name: n for n in s.fichiers_notes()}
        historique = s.charger_progres()
        self.assertIsNone(s.dernier_score(notes["avl.md"], historique))
        self.assertEqual(s.dernier_score(notes["tri.md"], historique), 100)

    def test_texte_couverture(self):
        aujourdhui = dt.date(2026, 12, 20)
        s.enregistrer_quiz("x", ["correct", "incorrect"], date=dt.datetime(2026, 12, 18, 9), notes=["INF1120/tri.md"])
        s.enregistrer_quiz("x", ["correct"], date=dt.datetime(2026, 12, 20, 9), notes=["INF1120/tri.md"])
        s.enregistrer_quiz("pointeurs", ["incorrect", "partiel"], date=dt.datetime(2026, 12, 19, 9))  # ancien format
        texte = s.texte_couverture(s.charger_progres(), aujourdhui)
        self.assertIn("Couverture de tes notes : 2/3 testées (67 %)", texte)
        lignes = texte.splitlines()
        self.assertEqual(lignes[2:5], ["- INF1120/avl.md : jamais testée",
                                       "- INF1120/pointeurs.txt : 25 % (hier, 1 test)",
                                       "- INF1120/tri.md : 100 % (aujourd'hui, 2 tests)"])
        self.assertIn("Commence par INF1120/avl.md → 'quiz avl'", texte)

    def test_tout_teste_et_cours_actif(self):
        for nom in ("pointeurs", "avl", "tri"):
            s.enregistrer_quiz(nom, ["correct"] if nom != "avl" else ["partiel"])
        self.note("MAT1600/matrices.md", "x")
        s.changer_cours("INF1120")
        texte = s.texte_couverture(s.charger_progres())
        self.assertIn("du cours INF1120 : 3/3 testées (100 %)", texte)
        self.assertNotIn("matrices", texte)
        self.assertIn("La plus faible : INF1120/avl.md", texte)
        s.changer_cours("MAT1600")
        self.assertIn("0/1 testées", s.texte_couverture([]))

    def test_planning_utilise_les_notes_lues(self):
        s.enregistrer_quiz("C++", ["incorrect"], notes=["INF1120/pointeurs.txt"])
        plan = s.plan_revision("INF1120", dt.date.today() + dt.timedelta(days=4), s.charger_progres())
        self.assertIn("pointeurs.txt", plan[2][1][0])  # après les deux notes jamais testées
        self.assertIn("dernier score 0 %", plan[2][1][0])


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def creer_docx(chemin, paragraphes):
    """Petit fichier Word : chaque paragraphe est une liste de morceaux ('\t' pour une tabulation)."""
    corps = ""
    for morceaux in paragraphes:
        corps += "<w:p>" + "".join("<w:r><w:tab/></w:r>" if m == "\t" else f"<w:r><w:t>{m}</w:t></w:r>"
                                   for m in morceaux) + "</w:p>"
    with zipfile.ZipFile(chemin, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W_NS}"><w:body>{corps}</w:body></w:document>')


def creer_pptx(chemin, diapos, ordre=None):
    """Petite présentation : `diapos` est une liste de listes de paragraphes, rangées dans slide1.xml,
    slide2.xml... ; `ordre` donne l'ordre de présentation (numéros de fichiers), par défaut le même."""
    with zipfile.ZipFile(chemin, "w") as archive:
        for numero, paragraphes in enumerate(diapos, start=1):
            texte = "".join(f"<a:p><a:r><a:t>{p}</a:t></a:r></a:p>" for p in paragraphes)
            archive.writestr(f"ppt/slides/slide{numero}.xml",
                             f'<p:sld xmlns:p="{P_NS}" xmlns:a="{A_NS}"><p:cSld><p:spTree><p:sp><p:txBody>'
                             f'{texte}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
        ordre = ordre or list(range(1, len(diapos) + 1))
        ids = "".join(f'<p:sldId id="{255 + i}" r:id="rId{n}"/>' for i, n in enumerate(ordre, start=1))
        archive.writestr("ppt/presentation.xml",
                         f'<p:presentation xmlns:p="{P_NS}" xmlns:r="{R_NS}"><p:sldIdLst>{ids}</p:sldIdLst></p:presentation>')
        liens = "".join(f'<Relationship Id="rId{n}" Target="slides/slide{n}.xml"/>' for n in range(1, len(diapos) + 1))
        archive.writestr("ppt/_rels/presentation.xml.rels",
                         f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{liens}</Relationships>')


def lire(nom):
    """Lit une note comme Claude le fait, avec l'outil : les erreurs de lecture deviennent un message."""
    return s.executer_outil("lire_fichier", {"nom": nom})


class TestFormatsOffice(AvecDossierTemporaire):
    def test_docx(self):
        creer_docx(s.DOSSIER / "cours.docx", [["Les ", "pointeurs"], ["Après delete :", "\t", "nullptr"], []])
        self.assertIn("cours.docx", s.lister_fichiers())
        self.assertEqual(s.lire_fichier("cours.docx"), "Les pointeurs\nAprès delete :\tnullptr")
        self.assertEqual(s.chercher("nullptr"), "cours.docx:2: Après delete :\tnullptr")

    def test_pptx_dans_l_ordre_de_la_presentation(self):
        # slide2.xml est présentée en premier
        creer_pptx(s.DOSSIER / "chap1.pptx", [["Introduction"], ["Plan du cours", "Les AVL"], ["Rotations AVL"]],
                   ordre=[2, 1, 3])
        texte = s.lire_fichier("chap1.pptx")
        self.assertEqual(texte, "[Diapo 1]\nPlan du cours\nLes AVL\n\n[Diapo 2]\nIntroduction\n\n[Diapo 3]\nRotations AVL")
        self.assertEqual(s.chercher("avl").splitlines(), ["chap1.pptx:diapo 1: Les AVL", "chap1.pptx:diapo 3: Rotations AVL"])
        self.assertIn("chap1.pptx (3 diapos", s.resume_notes())

    def test_pptx_sans_presentation_xml(self):
        chemin = s.DOSSIER / "brut.pptx"
        with zipfile.ZipFile(chemin, "w") as archive:
            for numero, texte in ((10, "dix"), (2, "deux")):
                archive.writestr(f"ppt/slides/slide{numero}.xml",
                                 f'<p:sld xmlns:p="{P_NS}" xmlns:a="{A_NS}"><a:p><a:r><a:t>{texte}</a:t></a:r></a:p></p:sld>')
        self.assertEqual(s.diapos_pptx(chemin), ["deux", "dix"])  # 2 avant 10, pas l'ordre alphabétique

    def test_fichiers_abimes_ou_anciens_formats(self):
        (s.DOSSIER / "ancien.docx").write_bytes(b"ceci n'est pas une archive")
        self.assertIn("pas un fichier Word valide", lire("ancien.docx"))
        self.assertIn(".doc et .ppt ne sont pas pris en charge", lire("ancien.docx"))
        with zipfile.ZipFile(s.DOSSIER / "vide.pptx", "w") as archive:
            archive.writestr("autre.xml", "<x/>")
        self.assertIn("aucune diapositive", lire("vide.pptx"))
        with zipfile.ZipFile(s.DOSSIER / "casse.docx", "w") as archive:
            archive.writestr("word/document.xml", "<w:document")
        self.assertIn("impossible de lire 'casse.docx'", lire("casse.docx"))
        self.note("ok.txt", "nullptr")
        self.assertIn("[Fichiers non lus : ancien.docx, casse.docx, vide.pptx]", s.chercher("nullptr"))
        self.assertIn("illisible", s.resume_notes())

    def test_presentation_en_images(self):
        creer_pptx(s.DOSSIER / "images.pptx", [[], []])
        self.assertIn("aucun texte trouvé dans 'images.pptx'", lire("images.pptx"))
        self.assertIn("images.pptx (2 diapos", s.resume_notes())
        self.assertIn("aucun texte (images ?)", s.resume_notes())

    def test_cache_relu_apres_modification(self):
        chemin = s.DOSSIER / "cours.docx"
        creer_docx(chemin, [["version 1"]])
        self.assertEqual(s.lire_fichier("cours.docx"), "version 1")
        creer_docx(chemin, [["version 2"]])
        s.os.utime(chemin, (chemin.stat().st_atime, chemin.stat().st_mtime + 10))
        self.assertEqual(s.lire_fichier("cours.docx"), "version 2")

    def test_partie_xml_trop_grosse(self):
        ancien = s.MAX_OCTETS_XML
        s.MAX_OCTETS_XML = 10
        try:
            creer_docx(s.DOSSIER / "gros.docx", [["un texte un peu long"]])
            self.assertIn("trop volumineux", lire("gros.docx"))
        finally:
            s.MAX_OCTETS_XML = ancien


class TestQCM(AvecDossierTemporaire):
    TEXTE = ("Voici ton QCM :\n\n"
             "**Q1 : Que contient un pointeur ?**\nA) Une valeur\nB) Une adresse mémoire\nC) Un type\nD) Rien\n"
             "Réponse : B\nExplication : Un pointeur stocke une adresse\n(pointeurs.txt).\n\n"
             "Q2. Après delete, on met le pointeur à :\n(A) 0xFF\n(B) nullptr\nC: void\n"
             "**Bonne réponse : (B)**\nExplication : Pour éviter un pointeur pendant.\n\n"
             "Q3 : Question sans bonne réponse valide\nA) oui\nB) non\nRéponse : D\n\n"
             "Q4 : Un seul choix\nA) seul\nRéponse : A")

    def test_lire_qcm(self):
        questions = s.lire_qcm(self.TEXTE)
        self.assertEqual(len(questions), 2)
        self.assertEqual(questions[0]["question"], "Que contient un pointeur ?")
        self.assertEqual(questions[0]["choix"], {"A": "Une valeur", "B": "Une adresse mémoire", "C": "Un type", "D": "Rien"})
        self.assertEqual(questions[0]["reponse"], "B")
        self.assertEqual(questions[0]["explication"], "Un pointeur stocke une adresse (pointeurs.txt).")
        self.assertEqual((questions[1]["choix"], questions[1]["reponse"]),
                         ({"A": "0xFF", "B": "nullptr", "C": "void"}, "B"))

    def lancer(self, texte, saisies, nombre=5):
        client = FauxClient(reponse_api(bloc_texte(texte)))
        saisies = iter(saisies)
        affiche = []
        verdicts = s.lancer_qcm(s.Conversation(client), "pointeurs", nombre=nombre, demander=lambda _: next(saisies),
                                afficher=lambda *a: affiche.append(" ".join(map(str, a))))
        return verdicts, client, affiche

    def test_un_seul_appel_et_correction_locale(self):
        verdicts, client, affiche = self.lancer(self.TEXTE, ["b", "E", "a"])
        self.assertEqual(verdicts, ["correct", "incorrect"])
        self.assertEqual(len(client.recus), 1)  # la correction ne fait aucun appel
        self.assertIn("Mode QCM : prépare 5 questions", client.recus[0][0]["content"])
        self.assertTrue(any(l.startswith("Correct ! Un pointeur stocke") for l in affiche))
        self.assertTrue(any("Réponds par une des lettres A/B/C" in l for l in affiche))  # « E » refusé
        self.assertTrue(any(l.startswith("Non : la bonne réponse est B) nullptr") for l in affiche))
        self.assertIn("1/2 (50 %)", affiche[-1])
        carnet = s.charger_carnet()["cartes"]
        self.assertEqual(len(carnet), 1)
        self.assertTrue(carnet[0]["question"].startswith("Après delete, on met le pointeur à :\nA) 0xFF"))
        self.assertTrue(carnet[0]["reponse"].startswith("Bonne réponse : B) nullptr"))

    def test_stop_et_nombre_limite(self):
        verdicts, _, _ = self.lancer(self.TEXTE, ["stop"])
        self.assertEqual(verdicts, [])
        verdicts, _, affiche = self.lancer(self.TEXTE, ["B"], nombre=1)
        self.assertEqual(verdicts, ["correct"])
        self.assertTrue(any("QCM prêt : 1 question." in l for l in affiche))

    def test_sujet_absent_ou_reponse_illisible(self):
        verdicts, _, affiche = self.lancer(s.AUCUNE_NOTE, [])
        self.assertEqual(verdicts, [])
        self.assertIn("pas de QCM", affiche[-1])
        verdicts, _, affiche = self.lancer("Désolé.", [])
        self.assertIn("pas réussi à lire", affiche[-1])

    def test_niveau_et_export(self):
        demande = s.demande_qcm("AVL", 3, "difficile")
        self.assertIn("Niveau difficile", demande)
        self.assertEqual(s.question_affichee(demande), "*QCM sur « AVL »*")
        self.assertEqual(s.question_affichee(s.demande_qcm("", 3)), "*QCM*")
        self.assertEqual(s.completions("qcm d"), ["qcm difficile"])


class TestBilan(AvecDossierTemporaire):
    AUJOURDHUI = dt.date(2026, 12, 6)  # un dimanche

    def jour(self, decalage):
        return self.AUJOURDHUI - dt.timedelta(days=decalage)

    def test_noter_et_charger(self):
        self.assertTrue(s.noter_activite("quiz", date=self.jour(0)))
        self.assertTrue(s.noter_activite("cartes", 12, date=self.jour(0)))
        self.assertTrue(s.noter_activite("quiz", date=self.jour(0)))
        self.assertFalse(s.noter_activite("inconnu"))
        self.assertFalse(s.noter_activite("cartes", 0))
        self.assertEqual(s.charger_activite(), {"2026-12-06": {"cartes": 12, "quiz": 2}})

    def test_journal_abime(self):
        s.ACTIVITE.write_text("pas du json")
        self.assertEqual(s.charger_activite(), {})
        s.ACTIVITE.write_text(json.dumps({"hier": {"quiz": 1}, "2026-12-01": {"quiz": "2", "inconnu": 3, "cartes": 4}}))
        self.assertEqual(s.charger_activite(), {"2026-12-01": {"cartes": 4}})

    def test_series(self):
        journal = {self.jour(d).isoformat(): {"quiz": 1} for d in (0, 1, 2, 5, 6, 7, 8)}
        self.assertEqual(s.series(journal, self.AUJOURDHUI), (3, 4))
        # pas encore révisé aujourd'hui, mais hier oui : la série tient toujours
        del journal[self.jour(0).isoformat()]
        self.assertEqual(s.series(journal, self.AUJOURDHUI), (2, 4))
        # rien hier ni aujourd'hui : série perdue
        self.assertEqual(s.series(journal, self.AUJOURDHUI + dt.timedelta(days=1)), (0, 4))
        self.assertEqual(s.series({}, self.AUJOURDHUI), (0, 0))

    def test_pluriel(self):
        self.assertEqual(s.pluriel(1, "carte révisée"), "1 carte révisée")
        self.assertEqual(s.pluriel(3, "carte révisée"), "3 cartes révisées")
        self.assertEqual(s.pluriel(2, "quiz"), "2 quiz")
        self.assertEqual(s.pluriel(2, "examen blanc"), "2 examens blancs")

    def test_texte_bilan(self):
        for decalage in (1, 2, 3):
            s.noter_activite("quiz", date=self.jour(decalage))
        s.noter_activite("cartes", 10, date=self.jour(2))
        s.noter_activite("questions", date=self.jour(9))  # hors de la semaine
        s.enregistrer_quiz("AVL", ["correct", "incorrect"], date=dt.datetime(2026, 12, 4, 10))
        s.enregistrer_quiz("Tri", ["correct", "correct"], date=dt.datetime(2026, 11, 1, 10))  # hors de la semaine
        s.noter_erreur("Q ?", "Verdict : incorrect\nR")
        texte = s.texte_bilan(s.charger_activite(), s.charger_progres(), s.charger_carnet(), self.AUJOURDHUI)
        self.assertIn("Série en cours : 3 jours de révision d'affilée (meilleure : 3).", texte)
        self.assertIn("pas encore révisé aujourd'hui", texte)
        self.assertIn("  L M M J V S D\n  · · · ■ ■ ■ ·", texte)
        self.assertIn("- 3 quiz\n- 10 cartes révisées\n- Score moyen aux quiz et examens : 50 %", texte)
        self.assertNotIn("question posée", texte)
        self.assertIn("2 sujets à revoir aujourd'hui", texte)  # AVL (50 %, il y a 2 jours) et Tri
        self.assertIn("1 erreur dans ton carnet", texte)

    def test_bilan_vide(self):
        texte = s.texte_bilan({}, [], {"cartes": []}, self.AUJOURDHUI)
        self.assertTrue(texte.startswith("Pas de série en cours. Révise aujourd'hui"))
        self.assertNotIn("Cette semaine", texte)
        self.assertNotIn("À faire", texte)


# --------------------------------------------------------------------------
# Progression et révision espacée
# --------------------------------------------------------------------------

def le(jour):
    return dt.datetime(2026, 11, jour, 9)


class TestProgression(AvecDossierTemporaire):
    def test_enregistrer_et_charger(self):
        self.assertFalse(s.enregistrer_quiz("x", [None]))
        self.assertTrue(s.enregistrer_quiz("AVL", ["correct", "partiel"], date=le(20), niveau="facile"))
        self.assertTrue(s.enregistrer_quiz("", ["incorrect"], date=le(21)))
        historique = s.charger_progres()
        self.assertEqual(historique[0], {"date": "2026-11-20T09:00", "sujet": "AVL", "points": 1.5,
                                         "total": 2, "niveau": "facile"})
        self.assertEqual(historique[1]["sujet"], s.SUJET_GENERAL)

    def test_fichier_abime(self):
        s.PROGRES.write_text("{pas du json")
        self.assertEqual(s.charger_progres(), [])
        s.PROGRES.write_text(json.dumps([{"sujet": "x"}, {"sujet": "y", "points": 1, "total": 0}]))
        self.assertEqual(s.charger_progres(), [])

    def test_resume_progres(self):
        self.assertIn("Aucun quiz", s.resume_progres([]))
        s.enregistrer_quiz("Pointeurs", ["incorrect", "correct", "incorrect"], date=le(20))
        s.enregistrer_quiz("pointeurs", ["correct", "correct", "partiel"], date=le(21))
        s.enregistrer_quiz("AVL", ["incorrect", "partiel"], date=le(21))
        texte = s.resume_progres(s.charger_progres())
        self.assertLess(texte.index("AVL"), texte.index("pointeurs"))  # le plus faible d'abord
        self.assertIn("83 % au dernier quiz, meilleur 83 % (2 quiz)  ↑ +50", texte)
        self.assertIn("À réviser en priorité : AVL", texte)

    def test_intervalle_selon_score_et_niveau(self):
        attendus = {(40, "difficile"): 1, (70, None): 3, (70, "facile"): 2, (90, "difficile"): 10,
                    (100, "facile"): 7, (100, "normal"): 14, (100, "difficile"): 21, (100, "inconnu"): 14}
        for (score, niveau), jours in attendus.items():
            self.assertEqual(s.intervalle(score, niveau), jours, (score, niveau))

    def test_sujets_a_revoir(self):
        s.enregistrer_quiz("Tri", ["correct"], date=le(20), niveau="facile")      # dû le 27
        s.enregistrer_quiz("AVL", ["correct"], date=le(20), niveau="difficile")   # dû le 11 décembre
        s.enregistrer_quiz("Graphes", ["incorrect"], date=le(25))                 # dû le 26
        s.enregistrer_quiz("Graphes", ["correct"], date=le(27))                   # le plus récent compte : 11 décembre
        s.enregistrer_quiz("", ["incorrect"], date=le(1))                         # « sujets variés » ignoré
        a_revoir = s.sujets_a_revoir(s.charger_progres(), dt.date(2026, 11, 28))
        self.assertEqual(a_revoir, [("Tri", 100, 1)])
        self.assertIn("quiz revoir", s.resume_revision(a_revoir))
        self.assertIn("Rien à revoir", s.resume_revision([]))


# --------------------------------------------------------------------------
# Fiches, export et cartes mémoire
# --------------------------------------------------------------------------

class TestFiches(AvecDossierTemporaire):
    def test_nom_fiche(self):
        self.assertEqual(s.nom_fiche("Les pointeurs C++"), "les-pointeurs-c")
        self.assertEqual(s.nom_fiche("Récursivité !"), "recursivite")
        self.assertEqual(s.nom_fiche("???"), "fiche")

    def test_nettoyer_fiche(self):
        brut = "Voici ta fiche sur C# :\n```markdown\n# Fiche : C#\n## L'essentiel\n- a\n```"
        self.assertEqual(s.nettoyer_fiche(brut), "# Fiche : C#\n## L'essentiel\n- a\n")

    def test_chemin_libre_n_ecrase_jamais(self):
        s.FICHES.mkdir()
        (s.FICHES / "avl.md").write_text("x")
        (s.FICHES / "avl-2.md").write_text("x")
        self.assertEqual(s.chemin_libre("avl").name, "avl-3.md")

    def test_creer_fiche(self):
        client = FauxClient(reponse_api(bloc_texte("# Fiche : AVL\n## L'essentiel\n- équilibré")))
        chemin = s.creer_fiche("AVL", client, afficher=lambda *a: None)
        self.assertEqual(chemin.read_text(encoding="utf-8"), "# Fiche : AVL\n## L'essentiel\n- équilibré\n")
        client = FauxClient(reponse_api(bloc_texte(s.AUCUNE_NOTE)))
        self.assertIsNone(s.creer_fiche("Chimie", client, afficher=lambda *a: None))


class TestExport(AvecDossierTemporaire):
    def test_exporter_conversation(self):
        def reponses(messages):
            if messages[-1]["content"] == "Où est nullptr ?":
                return reponse_api(bloc_texte("Je cherche..."), bloc_outil("chercher", {"texte": "nullptr"}),
                                   stop="tool_use")
            return reponse_api(bloc_texte("Dans pointeurs.txt."))
        conversation = s.Conversation(FauxClient(reponses))
        self.assertIsNone(s.exporter_conversation(conversation))
        conversation.envoyer("Où est nullptr ?")
        conversation.envoyer("Mode quiz, question 2 sur 5, sur « AVL ». Consulte mes notes...")
        date = dt.datetime(2026, 11, 30, 15, 6)
        chemin = s.exporter_conversation(conversation, date=date)
        self.assertEqual(chemin.name, "2026-11-30_15h06.md")
        self.assertEqual(s.exporter_conversation(conversation, date=date).name, "2026-11-30_15h06-2.md")
        texte = chemin.read_text(encoding="utf-8")
        self.assertIn("## Toi\n\nOù est nullptr ?\n\n## NoteBot\n\nDans pointeurs.txt.", texte)
        self.assertIn("*Quiz : question 2 sur 5*", texte)
        self.assertNotIn("Je cherche", texte)


class TestCartes(AvecDossierTemporaire):
    TEXTE = ("Voici tes cartes :\n\n"
             "**Q : Qu'est-ce qu'un pointeur ?**\nR : Une adresse mémoire\n(pointeurs.txt).\n\n"
             "1. Q : Que faire après delete ?\nR : Mettre à nullptr (pointeurs.txt).\n"
             "Q : Carte sans réponse\n"
             "Q: Différence entre * et & ?\nR: * déréférence, & donne l'adresse.")

    def test_lire_cartes(self):
        cartes = s.lire_cartes(self.TEXTE)
        self.assertEqual([c["question"] for c in cartes],
                         ["Qu'est-ce qu'un pointeur ?", "Que faire après delete ?", "Différence entre * et & ?"])
        self.assertEqual(cartes[0]["reponse"], "Une adresse mémoire (pointeurs.txt).")

    def test_creer_puis_reviser_sans_api(self):
        client = FauxClient(reponse_api(bloc_texte(self.TEXTE)))
        paquet = s.creer_paquet("Les pointeurs", client, afficher=lambda *a: None)
        chemin = s.chemin_paquet("Les pointeurs")
        self.assertEqual(chemin.name, "les-pointeurs.json")

        saisies = iter(["", "o", "", "peut-être", "n", "stop"])
        self.assertEqual(s.reviser_paquet(paquet, demander=lambda _: next(saisies), afficher=lambda *a: None),
                         (1, 2))
        s.sauver_paquet(paquet, chemin)
        recharge = s.charger_paquet(chemin)
        self.assertEqual([(c["sue"], c["ratee"]) for c in recharge["cartes"]], [(1, 0), (0, 1), (0, 0)])
        # la carte ratée passe en premier, puis celle jamais vue, puis celle sue
        self.assertEqual([c["question"][:3] for c in s.ordre_revision(recharge["cartes"])], ["Que", "Dif", "Qu'"])
        self.assertEqual(len(client.recus), 1)
        self.assertIn("Les pointeurs (3 cartes, 1 à retravailler, 1 jamais vue)", s.resume_paquets())

    def test_paquet_abime_ou_vide(self):
        self.assertIsNone(s.charger_paquet(self.racine / "absent.json"))
        chemin = self.racine / "paquet.json"
        chemin.write_text("[1]")
        self.assertIsNone(s.charger_paquet(chemin))
        chemin.write_text(json.dumps({"sujet": "x", "cartes": [{"question": "q"}]}))
        self.assertIsNone(s.charger_paquet(chemin))

    def test_sujet_absent_des_notes(self):
        client = FauxClient(reponse_api(bloc_texte(s.AUCUNE_NOTE)))
        self.assertIsNone(s.creer_paquet("Chimie", client, afficher=lambda *a: None))
        self.assertFalse(s.chemin_paquet("Chimie").exists())


class TestAide(unittest.TestCase):
    def test_toutes_les_commandes_sont_listees(self):
        aide = s.texte_aide()
        for commande in ("quiz revoir", "examen [minutes] [sujet]", "erreurs", "bilan", "feynman <notion>", "planning <date> [cours]", "glossaire", "def <terme>", "reglages", "couverture", "qcm [niveau] [sujet]", "cartes <sujet>", "cours <nom>", "fiche <sujet>", "cherche <mot>", "progres",
                         "revoir", "conso", "export", "reset", "quitter"):
            self.assertIn(commande, aide)


if __name__ == "__main__":
    unittest.main()
