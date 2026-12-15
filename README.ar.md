# FreeHand Subagents MCP

Languages: [English](README.md) | [Русский](README.ru.md) | [Español](README.es.md) | [中文](README.zh-CN.md) | [हिन्दी](README.hi.md) | [Français](README.fr.md) | [العربية](README.ar.md)

شغّل جلسات FreeHand الفرعية عبر خادم MCP مستقل. يتصل FreeHand بالخادم باستخدام
أوامر عميل MCP الموجودة لديه، بينما تتولى عملية مشرف منفصلة إدارة العمليات
الفرعية ودورة حياتها.

يدعم هذا المستودع حاليًا خادم MCP فقط. لا يتضمن أداة لترقيع FreeHand ولا يعدّل
ملفات تثبيت FreeHand.

## المتطلبات

- Python 3.9 أو أحدث
- تثبيت FreeHand وإتاحته باسم `freehand`
- `uv` لاستخدام أمر التثبيت أدناه

لا تحتوي حزمة Python على تبعيات وقت التشغيل. ولا يؤدي تثبيتها إلى تعديل تثبيت
FreeHand.

## التثبيت

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

## البدء السريع

سجّل الخادم في FreeHand:

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

تحقق من قدرة FreeHand على اكتشاف أدوات الخادم:

```bash
freehand mcp tools subagents
```

استدعِ أداة عبر مسار Bash في FreeHand. يجب أن تكون الوسائط كائن JSON. مرّر الكائن
كاملًا إلى `-` باستخدام here-document موضوع بين علامتي اقتباس:

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/ and report concrete issues.","fork_context":true}
JSON
```

للنصوص متعددة الأسطر، شفّر فواصل الأسطر على هيئة `\n` داخل سلسلة JSON. استخدم
القيم المنطقية في JSON (`true` أو `false`)؛ فالوسيط `-` لا يحوّل النص العادي إلى
JSON.

## أدوات MCP

يوفر الخادم ست أدوات:

- `spawn_agent` — يبدأ جلسة FreeHand فرعية ويعيد قيمة `agent_id` الخاصة بها.
- `send_message` — يضع تعليمات المتابعة في قائمة انتظار لإرسالها بعد انتهاء الدور
  الحالي للجلسة الفرعية.
- `wait_agent` — ينتظر انتهاء الجلسة الفرعية أو تعليمات المتابعة المنتظرة، ويعيد
  الحالة الحالية عند انتهاء مهلة الانتظار.
- `get_agent_activity` — يقرأ لقطة محدودة للأنشطة الحديثة للجلسة الفرعية دون
  تعديلها.
- `stop_agent` — يوقف الجلسة الفرعية ومجموعات عملياتها التابعة، ويحذف تعليمات
  المتابعة المنتظرة.
- `list_agents` — يسرد الجلسات الفرعية التابعة للجلسة الجذر الحالية.

راجع [دليل MCP](docs/mcp.md) للاطلاع على الوسائط والأمثلة والإعدادات وتفاصيل دورة
الحياة واستكشاف الأخطاء وإزالتها، وكذلك إزالة التسجيل والترقية من إصدار المشرف
المدمج السابق. تستخدم الاستدعاءات كائنات JSON؛ و`list_agents` يستقبل كائنًا فارغًا.
