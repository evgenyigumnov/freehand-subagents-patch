# FreeHand Subagents MCP

Languages: [English](README.md) | [Русский](README.ru.md) | [Español](README.es.md) | [中文](README.zh-CN.md) | [हिन्दी](README.hi.md) | [Français](README.fr.md) | [العربية](README.ar.md)

Ejecute sesiones hijas de FreeHand mediante un servidor MCP independiente.
FreeHand se conecta al servidor con sus comandos de cliente MCP habituales; un
supervisor separado gestiona los procesos hijos y su ciclo de vida.

Este repositorio solo incluye el servidor MCP. No incluye un parcheador de
FreeHand ni modifica los archivos de una instalación de FreeHand.

## Requisitos

- Python 3.9 o posterior
- FreeHand instalado y disponible como `freehand`
- `uv` para usar el comando de instalación siguiente

El paquete de Python no tiene dependencias en tiempo de ejecución. Instalarlo no
modifica la instalación de FreeHand.

## Instalación

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

## Inicio rápido

Registre el servidor en FreeHand:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

Compruebe que FreeHand puede descubrir las herramientas del servidor:

```bash
freehand mcp tools subagents
```

Llame a una herramienta desde la ruta Bash de FreeHand. Los argumentos deben ser
un objeto JSON. Pase el objeto completo a `-` mediante un here-document entre
comillas:

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/ and report concrete issues.","fork_context":true}
JSON
```

Para texto de tarea con varias líneas, codifique los saltos de línea como `\n`
dentro de la cadena JSON. Use valores booleanos de JSON (`true` o `false`): el
argumento `-` no convierte texto sin formato en JSON.

## Herramientas MCP

El servidor ofrece seis herramientas:

- `spawn_agent`: inicia una sesión hija de FreeHand y devuelve su `agent_id`.
- `send_message`: pone instrucciones de seguimiento en cola para entregarlas a la
  sesión hija cuando termine su turno actual.
- `wait_agent`: espera a que termine una sesión hija o una instrucción en cola y,
  si se agota el tiempo, devuelve el estado actual.
- `get_agent_activity`: lee una instantánea acotada y de solo lectura de la
  actividad reciente de una sesión hija.
- `stop_agent`: detiene la sesión hija y sus grupos de procesos descendientes, y
  descarta las instrucciones pendientes.
- `list_agents`: enumera las sesiones hijas que pertenecen a la sesión raíz
  actual.

Consulte la [guía de MCP](docs/mcp.md) para ver argumentos, ejemplos,
configuración, detalles del ciclo de vida, solución de problemas, cómo quitar el
registro y cómo actualizar desde la versión anterior con supervisor integrado.
Las llamadas usan objetos JSON; `list_agents` recibe un objeto vacío.
