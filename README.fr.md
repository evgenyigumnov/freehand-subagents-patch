# FreeHand Subagents MCP

Languages: [English](README.md) | [Русский](README.ru.md) | [Español](README.es.md) | [中文](README.zh-CN.md) | [हिन्दी](README.hi.md) | [Français](README.fr.md) | [العربية](README.ar.md)

Exécutez des sessions FreeHand enfants via un serveur MCP autonome. FreeHand se
connecte au serveur avec ses commandes client MCP existantes ; un superviseur
distinct gère les processus enfants et leur cycle de vie.

Ce dépôt prend actuellement en charge uniquement le serveur MCP. Il ne contient
pas de correctif pour FreeHand et ne modifie pas les fichiers de l'installation
de FreeHand.

## Prérequis

- Python 3.9 ou version ultérieure
- FreeHand installé et accessible avec la commande `freehand`
- `uv` pour utiliser la commande d'installation ci-dessous

Le paquet Python n'a aucune dépendance à l'exécution. Son installation ne
modifie pas l'installation de FreeHand.

## Installation

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

## Démarrage rapide

Enregistrez le serveur dans FreeHand :

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

Vérifiez que FreeHand détecte les outils du serveur :

```bash
freehand mcp tools subagents
```

Appelez un outil depuis le chemin Bash de FreeHand. Les arguments doivent former
un objet JSON. Transmettez l'objet complet à `-` avec un here-document entre
guillemets :

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/ and report concrete issues.","fork_context":true}
JSON
```

Pour un texte de tâche sur plusieurs lignes, encodez les retours à la ligne sous
la forme `\n` dans la chaîne JSON. Utilisez les valeurs booléennes JSON (`true`
ou `false`) : l'argument `-` ne convertit pas du texte brut en JSON.

## Outils MCP

Le serveur fournit six outils :

- `spawn_agent` — démarre une session FreeHand enfant et renvoie son `agent_id`.
- `send_message` — met en file des instructions de suivi, envoyées à la session
  enfant lorsque son tour en cours est terminé.
- `wait_agent` — attend la fin d'une session enfant ou d'une instruction en file ;
  en cas de délai dépassé, renvoie l'état actuel.
- `get_agent_activity` — lit un aperçu limité et en lecture seule de l'activité
  récente d'une session enfant.
- `stop_agent` — arrête la session enfant et ses groupes de processus descendants,
  et supprime les instructions en attente.
- `list_agents` — répertorie les sessions enfants appartenant à la session racine
  actuelle.

Consultez le [guide MCP](docs/mcp.md) pour les arguments, les exemples, la
configuration, le cycle de vie, le dépannage, la suppression d'une inscription et
la mise à niveau depuis l'ancienne version avec superviseur intégré. Les appels
utilisent des objets JSON ; `list_agents` reçoit un objet vide.
