# FreeHand Subagents MCP

Languages: [English](README.md) | [Русский](README.ru.md) | [Español](README.es.md) | [中文](README.zh-CN.md) | [हिन्दी](README.hi.md) | [Français](README.fr.md) | [العربية](README.ar.md)

एक अलग MCP सर्वर के माध्यम से FreeHand के child sessions चलाएँ। FreeHand अपने
मौजूदा MCP client commands से सर्वर से जुड़ता है; अलग supervisor process child
processes और उनके lifecycle को संभालता है।

इस repository में फिलहाल केवल MCP server है। इसमें FreeHand patcher शामिल नहीं
है और यह इंस्टॉल किए गए FreeHand की files में बदलाव नहीं करता।

## आवश्यकताएँ

- Python 3.9 या नया
- FreeHand इंस्टॉल हो और `freehand` के रूप में उपलब्ध हो
- नीचे दिया installation command चलाने के लिए `uv`

Python package की कोई runtime dependencies नहीं हैं। इसे इंस्टॉल करने से FreeHand
की installation में बदलाव नहीं होता।

## इंस्टॉल करें

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

## तुरंत शुरू करें

FreeHand में सर्वर रजिस्टर करें:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

जाँचें कि FreeHand सर्वर के tools खोज पा रहा है:

```bash
freehand mcp tools subagents
```

FreeHand के Bash path से कोई tool call करें। Arguments एक JSON object होने चाहिए।
पूरा object quoted here-document के ज़रिए `-` को दें:

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/ and report concrete issues.","fork_context":true}
JSON
```

कई पंक्तियों वाले task text में line breaks को JSON string के भीतर `\n` के रूप
में encode करें। JSON boolean values (`true` या `false`) का उपयोग करें; `-`
argument साधारण text को JSON में नहीं बदलता।

## MCP tools

सर्वर छह tools देता है:

- `spawn_agent` — FreeHand child session शुरू करता है और उसका `agent_id` लौटाता है।
- `send_message` — follow-up instructions को queue करता है; child का मौजूदा turn
  पूरा होने पर उन्हें भेजा जाता है।
- `wait_agent` — child या queued follow-up के पूरा होने तक इंतज़ार करता है; timeout
  होने पर मौजूदा status लौटाता है।
- `get_agent_activity` — child की हाल की activity का सीमित, केवल-पढ़ने योग्य
  snapshot देता है।
- `stop_agent` — child और उसके descendant process groups रोकता है और queued
  follow-ups हटा देता है।
- `list_agents` — मौजूदा root session के child sessions की सूची देता है।

Arguments, examples, configuration, lifecycle, troubleshooting, registration
हटाने और पुराने in-process supervisor version से upgrade करने के लिए [MCP guide](docs/mcp.md) देखें। Calls में JSON objects उपयोग होते हैं; `list_agents` को खाली object दें।
