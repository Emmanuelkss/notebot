# NoteBot

[![Tests](https://github.com/Emmanuelkss/notebot/actions/workflows/tests.yml/badge.svg)](https://github.com/Emmanuelkss/notebot/actions/workflows/tests.yml)

**Un assistant de révision propulsé par Claude qui répond à tes questions à partir de tes propres notes de cours.**

NoteBot est un agent IA en ligne de commande. Au lieu de répondre de mémoire, il **consulte d'abord tes fichiers de notes** : il les liste, y cherche des mots-clés et les lit, puis construit sa réponse en indiquant le fichier sur lequel il s'appuie. Il garde le fil de la conversation, ce qui permet d'enchaîner les questions comme avec un tuteur.
---

## Aperçu

```text
NoteBot prêt ! Pose ta question ('reset' pour recommencer, 'quitter' pour sortir).

Toi : Où est-ce que je parle de nullptr dans mes notes ?
  [outil] chercher({'texte': 'nullptr'})

NoteBot : Tu en parles dans pointeurs.txt (lignes 12 et 27). Tu y notes qu'après
un delete, on remet le pointeur à nullptr pour éviter un double delete...

Toi : Fais-moi un quiz de 3 questions là-dessus
  [outil] lire_fichier({'nom': 'pointeurs.txt'})

NoteBot : Question 1 : ...
```

## Fonctionnalités

- **Réponses fondées sur tes notes** : l'agent consulte tes fichiers avant de répondre et cite sa source.
- **Trois outils** que le modèle choisit lui-même d'utiliser :
  - `lister_fichiers` : liste les notes disponibles ;
  - `lire_fichier` : lit le contenu d'un fichier (page par page pour un PDF, diapositive par diapositive pour un `.pptx`) ;
  - `chercher` : trouve un mot ou une expression dans toutes les notes, avec le fichier et le numéro de ligne (ou de page pour un PDF, de diapositive pour un `.pptx`).
- **Mode quiz** : `quiz [sujet]` pose 5 questions tirées de tes notes, corrige chaque réponse (correct, partiel ou incorrect) et donne ton score à la fin.
- **QCM** : `qcm [niveau] [sujet]` demande à Claude de préparer en un seul appel toutes les questions à choix multiples (choix A à D, bonne réponse et explication avec le fichier source). Tu réponds par une lettre, et la correction s'affiche tout de suite, sans aucun autre appel à l'API : c'est plus rapide et moins cher qu'un quiz classique. Les questions ratées vont dans ton carnet d'erreurs, et le score dans ta progression et ta couverture. Le nombre de questions suit `reglages quiz`.
- **Niveaux de difficulté** : `quiz facile <sujet>` pose des questions de définition et corrige avec indulgence, et `quiz difficile <sujet>` demande d'expliquer, de comparer ou d'appliquer, avec une correction plus exigeante. Le niveau est enregistré avec le résultat dans `progres.json`.
- **Cartes mémoire** : `cartes <sujet>` génère une fois un paquet de 10 cartes par défaut (question et réponse, avec le fichier source) à partir de tes notes et l'enregistre dans `cartes/`. Les révisions suivantes ne font aucun appel à l'API : tu vois la question, tu appuies sur Entrée pour la réponse et tu dis si tu la savais. Les cartes les plus souvent ratées reviennent en premier. `cartes` liste tes paquets, et `cartes refaire <sujet>` en génère un nouveau.
- **Méthode Feynman** : `feynman <notion>` te demande d'expliquer une notion avec tes propres mots, sur plusieurs lignes. Claude compare ton explication à tes notes et te donne une note sur 10, ce qui est juste, ce qui manque ou est faux, et une explication corrigée. La note est enregistrée dans ta progression, et sous 7/10 la notion va dans ton carnet d'erreurs.
- **Examen blanc** : `examen` pose par défaut 10 questions de plus en plus difficiles (3 faciles, 4 normales, 3 difficiles) en 20 minutes, sans correction pendant l'examen. Tout est corrigé à la fin en un seul appel, avec un bilan : note, temps utilisé et score par niveau. Les questions restées sans réponse quand le temps est écoulé comptent comme incorrectes. `examen 30 AVL` donne 30 minutes sur les AVL. Le résultat est enregistré dans ta progression.
- **Carnet d'erreurs** : chaque question ratée (ou à moitié réussie) en quiz ou en examen blanc est notée dans `erreurs.json` avec sa correction. `erreurs` montre le carnet par sujet, et `erreurs revoir` te repose ces questions comme des cartes mémoire, sans appel à l'API. Une erreur sort du carnet quand tu la sais 2 fois de suite.
- **Couverture des notes** : NoteBot retient quels fichiers de notes ont servi à chaque quiz, examen blanc ou explication Feynman. `couverture` affiche, pour chaque note du cours actif, si elle a déjà été testée, avec son dernier score, sa date et le nombre de tests. Les notes jamais testées et les plus faibles apparaissent en premier, avec le pourcentage de notes couvertes et la prochaine note à travailler. Le planning s'en sert aussi : un quiz lancé sous un autre nom (« quiz C++ ») compte pour `pointeurs.txt` s'il a utilisé ce fichier.
- **Planning d'examen** : `planning 15/12 INF1120` enregistre la date de l'examen et propose un plan jour par jour jusqu'à la veille. Les notes jamais testées passent en premier, puis celles avec les scores les plus faibles, et la veille est réservée à un examen blanc et au carnet d'erreurs. Le plan se recalcule avec tes derniers résultats, sans appel à l'API. `planning` montre ce qu'il y a à faire aujourd'hui pour chaque examen, et NoteBot rappelle au démarrage les examens des 14 prochains jours.
- **Bilan et série de jours** : NoteBot note chaque jour où tu révises (questions, quiz, examens, cartes, carnet d'erreurs) dans `activite.json`. `bilan` affiche ta série de jours d'affilée et ta meilleure série, les 7 derniers jours en un coup d'œil, ce que tu as fait cette semaine avec ton score moyen, et ce qui reste à faire. La série en cours est aussi rappelée au démarrage.
- **Suivi de progression** : chaque quiz est enregistré dans `progres.json`. La commande `progres` montre, pour chaque sujet, ton dernier score, ton meilleur score et ta tendance, avec les sujets les plus faibles en premier et ceux à réviser en priorité.
- **Fiches de révision** : `fiche <sujet>` rédige une fiche en Markdown à partir de tes notes (l'essentiel, définitions, règles et formules, exemple, pièges, 3 questions pour te tester, sources) et l'enregistre dans `fiches/`.
- **Révision espacée** : selon ton dernier score à chaque sujet, NoteBot calcule quand refaire un quiz (1 jour sous 60 %, 3 jours sous 80 %, 7 jours sous 100 %, 14 jours à 100 %). Le délai tient compte du niveau du dernier quiz : divisé par 2 en facile, multiplié par 1,5 en difficile (sous 60 %, c'est toujours le lendemain). La commande `revoir` liste les sujets à revoir aujourd'hui, les plus en retard en premier, `quiz revoir` lance directement un quiz sur le premier, et NoteBot te les rappelle à son démarrage.
- **Glossaire** : `glossaire` demande une seule fois à Claude d'extraire de tes notes 15 à 40 termes clés avec leur définition et leur fichier source, puis l'enregistre dans `glossaires/` (un glossaire par cours). Ensuite, `def <terme>` donne la définition instantanément et sans appel à l'API, même avec une faute de frappe (« Tu voulais dire… ? »). `glossaire refaire` le régénère après l'ajout de notes.
- **Réglages enregistrés** : `reglages` affiche tes préférences, et `reglages <nom> <valeur>` les change : nombre de questions par quiz (`reglages quiz 8`), durée et nombre de questions de l'examen blanc, nombre de cartes par paquet, niveau des quiz lancés sans niveau. NoteBot retient aussi ton cours actif d'une séance à l'autre (désactivable avec `reglages retenir-cours non`). Tout est gardé dans `reglages.json`, et `reglages defaut` remet tout comme au départ.
- **Saisie confortable** : la touche Tab complète les commandes et leurs arguments (niveaux de quiz, cours, paquets de cartes, termes du glossaire, même avec des espaces). Les flèches haut et bas rappellent tes commandes précédentes, gardées d'une séance à l'autre dans `.notebot_historique`. Les réponses aux quiz n'y sont pas enregistrées. Fonctionne sous Linux et macOS ; sous Windows, installe `pyreadline3` pour en profiter (sans lui, NoteBot marche normalement).
- **Commandes rapides, sans API** : `notes` liste tes notes (taille, date de modification, nombre de pages des PDF et de diapositives des `.pptx`, fichiers illisibles signalés), et `cherche <mot>` trouve un mot dans toutes tes notes. Les deux répondent instantanément et ne coûtent rien.
- **Suivi de la consommation** : `conso` affiche le nombre d'appels à l'API et de tokens utilisés depuis le lancement (y compris pour les quiz et les fiches). Un résumé s'affiche aussi quand tu quittes. Si tu indiques les prix de ton modèle, NoteBot estime le coût de la séance.
- **Export de la conversation** : `export` enregistre tes questions et les réponses de NoteBot dans un fichier Markdown (`conversations/AAAA-MM-JJ_HHhMM.md`), sans les détails techniques des outils, pour relire une séance de révision plus tard.
- **Conversation continue** : le bot se souvient des questions précédentes. La commande `reset` repart de zéro.
- **Coûts maîtrisés** : l'historique est limité aux 20 dernières questions, et le nombre d'étapes par réponse est plafonné.
- **Robuste** : si un appel à l'API échoue, l'échange raté est annulé proprement et la conversation reste utilisable.
- **Notes rangées par cours** : tu peux organiser `notes/` en sous-dossiers (`notes/INF1120/pointeurs.txt`, `notes/MAT1600/matrices.pdf`...). NoteBot les parcourt tous et cite chaque note avec son chemin. Les dossiers et fichiers cachés (qui commencent par un point) sont ignorés.
- **Révision par cours** : `cours INF1120` limite NoteBot aux notes de ce cours. Les réponses, les quiz, les fiches, les cartes et `cherche` n'utilisent alors que ces notes, et le cours actif s'affiche devant `Toi :`. `cours` liste tes cours, et `cours tous` revient à toutes tes notes. Un quiz sans sujet lancé dans un cours est enregistré sous le nom du cours.
- **Sécuritaire** : l'agent n'a accès qu'au dossier `notes/` et à ses sous-dossiers, en lecture seule. Les chemins comme `../` et les liens qui mènent hors du dossier sont refusés.
- **Notes en PDF** : NoteBot lit aussi tes PDF (diapos, notes exportées). Il cite la page où il a trouvé l'information, par exemple `chapitre3.pdf:page 4`. Les PDF protégés par mot de passe, abîmés ou numérisés (images sans texte) sont signalés clairement au lieu de faire planter le bot.
- **Notes Word et PowerPoint** : NoteBot lit aussi les documents Word (`.docx`, tableaux compris) et les présentations PowerPoint (`.pptx`), sans rien installer de plus : ce sont des archives ZIP de XML que Python sait lire seul. Les diapositives sont lues dans l'ordre de la présentation et citées comme `chapitre1.pptx:diapo 3`. Les anciens formats `.doc` et `.ppt` ne sont pas pris en charge : NoteBot te propose de les enregistrer en `.docx` ou `.pptx`.
- Formats acceptés : `.txt`, `.md` et `.pdf`.

## Fonctionnement

NoteBot repose sur la boucle d'agent de l'API Claude (*tool use*) : le modèle décide quels outils appeler, le programme les exécute localement, puis lui renvoie les résultats jusqu'à obtenir une réponse finale.

```mermaid
sequenceDiagram
    participant U as Utilisateur
    participant N as NoteBot (script.py)
    participant C as API Claude
    participant F as Dossier notes/

    U->>N: Question
    N->>C: Historique + question + outils disponibles
    C-->>N: Demande d'outil (ex. chercher "nullptr")
    N->>F: Exécute l'outil
    F-->>N: Résultat
    N->>C: Résultat de l'outil
    C-->>N: Réponse finale
    N-->>U: Réponse + outils utilisés
```

## Installation

**Prérequis :** Python 3.10 ou plus récent, et une clé API Anthropic ([console Claude](https://platform.claude.com/settings/keys)).

```bash
git clone https://github.com/Emmanuelkss/notebot.git
cd notebot
python -m venv .venv
```

Active l'environnement virtuel :

```bash
# Windows (PowerShell)
.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate
```

Installe les dépendances :

```bash
pip install -r requirements.txt
```

`pypdf` sert uniquement à lire les notes en PDF. Sans lui, NoteBot fonctionne quand même avec tes `.txt` et `.md`, et te rappelle de l'installer si tu as des PDF.

## Configuration

La clé API se donne **par variable d'environnement**, jamais dans le code.

```bash
# Windows (PowerShell)
$env:ANTHROPIC_API_KEY="sk-ant-..."

# macOS / Linux
export ANTHROPIC_API_KEY="sk-ant-..."
```

Variables optionnelles :

| Variable | Rôle | Valeur par défaut |
|---|---|---|
| `NOTEBOT_MODELE` | Modèle Claude utilisé | `claude-sonnet-5-5` |
| `NOTEBOT_NOTES` | Dossier contenant les notes | `notes/` à côté du script |
| `NOTEBOT_FICHES` | Dossier où sont enregistrées les fiches | `fiches/` à côté du script |
| `NOTEBOT_ACTIVITE` | Fichier du journal des jours de révision | `activite.json` à côté du script |
| `NOTEBOT_CARTES` | Dossier où sont enregistrés les paquets de cartes mémoire | `cartes/` à côté du script |
| `NOTEBOT_CONVERSATIONS` | Dossier où sont enregistrées les conversations exportées | `conversations/` à côté du script |
| `NOTEBOT_PRIX_ENTREE` | Prix des tokens envoyés, en $ par million (pour estimer le coût) | aucun |
| `NOTEBOT_PRIX_SORTIE` | Prix des tokens générés, en $ par million (pour estimer le coût) | aucun |
| `NOTEBOT_REGLAGES` | Fichier des réglages (commande `reglages`) | `reglages.json` à côté du script |
| `NOTEBOT_HISTORIQUE` | Fichier de l'historique des commandes (flèches haut et bas) | `.notebot_historique` à côté du script |
| `NOTEBOT_GLOSSAIRES` | Dossier des glossaires | `glossaires/` à côté du script |
| `NOTEBOT_EXAMENS` | Fichier des dates d'examen du planning | `examens.json` à côté du script |
| `NOTEBOT_ERREURS` | Fichier du carnet d'erreurs | `erreurs.json` à côté du script |
| `NOTEBOT_PROGRES` | Fichier où sont enregistrés les résultats des quiz | `progres.json` à côté du script |

Pour réduire les coûts, utilise `NOTEBOT_MODELE=claude-haiku-5-5`. Les prix de chaque modèle sont sur la [page des tarifs](https://claude.com/pricing#api) ; le coût affiché par `conso` reste une estimation (les tokens en cache, par exemple, sont facturés à un autre tarif).

## Utilisation

1. Place tes notes (`.txt`, `.md`, `.pdf`, `.docx` ou `.pptx`) dans le dossier `notes/`, directement ou dans des sous-dossiers par cours. Il est créé automatiquement au premier lancement.
2. Lance NoteBot :

```bash
python script.py
```

| Commande | Effet |
|---|---|
| *(ta question)* | NoteBot consulte tes notes et répond |
| `quiz` ou `quiz <sujet>` | Quiz de 5 questions corrigées (modifiable avec `reglages quiz`), avec score (`stop` pour arrêter) |
| `quiz facile <sujet>` / `quiz difficile <sujet>` | Même quiz, en plus simple ou en plus exigeant |
| `feynman <notion>` | Explique une notion avec tes mots ; Claude la compare à tes notes et te note sur 10 |
| `examen [minutes] [sujet]` | Examen blanc chronométré de 10 questions, corrigé à la fin (`stop` pour abandonner) |
| `qcm [niveau] [sujet]` | QCM préparé en un seul appel, corrigé instantanément sans API (`stop` pour arrêter) |
| `quiz revoir` | Quiz sur le sujet le plus en retard dans ta révision espacée (marche aussi avec un niveau : `quiz difficile revoir`) |
| `fiche <sujet>` | Crée une fiche de révision dans `fiches/<sujet>.md` (une fiche existante n'est jamais écrasée : `<sujet>-2.md`, etc.) |
| `progres` | Affiche tes résultats de quiz par sujet et ce qu'il faut réviser en priorité |
| `cartes <sujet>` | Révise un paquet de cartes mémoire (créé avec l'API la première fois, gratuit ensuite) |
| `cartes` / `cartes refaire <sujet>` | Liste tes paquets / régénère un paquet |
| `cours` / `cours <nom>` / `cours tous` | Liste tes cours / limite NoteBot à un cours / revient à toutes les notes |
| `glossaire` / `glossaire refaire` | Termes clés de tes notes (créés avec l'API la première fois) / régénère le glossaire |
| `def <terme>` | Définition d'un terme du glossaire, instantanée et gratuite |
| `notes` | Liste tes notes, sans appel à l'API |
| `cherche <mot>` | Recherche rapide du texte exact dans tes notes, sans appel à l'API |
| `aide` | Liste toutes les commandes, regroupées par usage, en indiquant celles qui utilisent l'API |
| `erreurs` / `erreurs revoir` | Affiche le carnet des questions ratées / les révise gratuitement |
| `planning <date> [cours]` / `planning` / `planning annuler <cours>` | Plan de révision jusqu'à un examen / tâches du jour / retirer un examen |
| `couverture` | Notes déjà testées (score, date) et notes jamais travaillées, sans appel à l'API |
| `bilan` | Ta série de jours de révision, tes 7 derniers jours et le résumé de ta semaine |
| `revoir` | Liste les sujets à revoir aujourd'hui (révision espacée) |
| `conso` | Affiche les appels et les tokens utilisés pendant la séance |
| `reglages` / `reglages <nom> <valeur>` | Affiche / change tes réglages (questions par quiz, durée d'examen, niveau, cours retenu...) |
| `export` | Enregistre la conversation dans `conversations/` |
| `reset` | Efface la conversation et recommence |
| `quitter`, `exit` ou `q` | Ferme NoteBot |

## Structure du projet

```text
notebot/
├── script.py     # Agent : outils, boucle d'agent, conversation, quiz, fiches et interface console
├── push.py       # Commit et push sur GitHub en une commande
├── requirements.txt  # Dépendances Python (anthropic, pypdf)
├── tests/        # Tests automatiques (unittest), sans appel à l'API
├── .github/workflows/tests.yml  # Lance les tests sur GitHub à chaque push
├── notes/        # Tes fichiers de notes (.txt, .md, .pdf, .docx, .pptx), sous-dossiers acceptés, non versionnés
├── fiches/       # Fiches de révision générées, non versionnées
├── cartes/        # Paquets de cartes mémoire, non versionnés
├── conversations/  # Conversations exportées, non versionnées
├── activite.json # Jours de révision (pour le bilan), non versionné
├── glossaires/    # Glossaires par cours, non versionnés
├── reglages.json  # Tes réglages, non versionné
├── examens.json  # Dates d'examen du planning, non versionné
├── erreurs.json  # Carnet des questions ratées, non versionné
├── progres.json  # Résultats de tes quiz, non versionné
└── README.md
```

## Feuille de route

- [ ] API web (Flask) avec sessions, mot de passe et limite de requêtes
- [ ] Interface web de chat
- [x] Prise en charge des notes en PDF
- [x] Prise en charge des notes Word (.docx) et PowerPoint (.pptx)
- [x] Génération de quiz et de fiches de révision
- [x] Tests automatiques et intégration continue
- [ ] Déploiement en ligne

## Tests

```bash
python -m unittest -v
```

Les 131 tests couvrent la lecture des notes (Word et PowerPoint, sous-dossiers, cours et sécurité compris), la boucle d'agent, les quiz, les QCM, l'examen blanc (avec une horloge factice), le carnet d'erreurs, le bilan, la méthode Feynman, le planning, le glossaire, la complétion avec Tab, les réglages, la couverture des notes, la progression, la révision espacée, les fiches, l'export et les cartes mémoire. Ils remplacent l'API par un faux client : ils ne coûtent rien, ne demandent pas de clé et s'exécutent en moins d'une seconde. Sur GitHub, ils tournent automatiquement à chaque push avec Python 3.11, 3.12 et 3.13.

## Publier tes changements

```bash
python push.py "Décris ton changement"
```

Ajoute tous les changements, fait le commit et pousse la branche actuelle sur GitHub.

## Technologies

- **Python**
- **[API Claude d'Anthropic](https://platform.claude.com/docs)** : modèles Claude et utilisation d'outils (*tool use*)
- **[pypdf](https://pypi.org/project/pypdf/)** : extraction du texte des notes en PDF

## Auteur

**Emmanuel** — [@Emmanuelkss](https://github.com/Emmanuelkss)
