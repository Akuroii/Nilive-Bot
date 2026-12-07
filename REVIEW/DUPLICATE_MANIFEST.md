# Duplicate Manifest + Runtime Source-of-Truth Map

> الفرع: `arena/5915593c-nilive-bot` — HEAD: `d8402387c68dc70101b0ff5581d0e476ea65b8a3` — 2026-12-06
> **جرد وتصنيف فقط — لم يُحذف أو يُنقل أو يُدمج أي ملف.**
> رفيق: `REVIEW/PHASE0_BASELINE_REPORT.md`.

---

## 0. المنهجية (كيف صُنّف كل ملف)

1. **مخطط الاستيراد الحيّ (AST)** لكل ملفات `main.py`, `database.py`, `cogs/*`, `utils/*`, `dashboard/**`
   — أي ملف جذري (root-level) يستورده الكود الحيّ فعليًا؟
2. **مسح الاستيراد الديناميكي** في الشجرة الحيّة (`load_extension`, `importlib`, `__import__`)
   — النتيجة: `main.py` يحمّل `cogs.*` بالاسم فقط، ولا شيء يحمّل ملفًا جذريًا ديناميكيًا.
3. **مسح مراجع القوالب والـ static**: كل `render_template/render("...")` في `dashboard/**` (42 قالبًا)
   وكل `url_for('static', filename=...)` (29 ملفًا) — **كلها موجودة تحت `dashboard/templates` و`dashboard/static`،
   صفر مراجع لملفات الجذر.**
4. **مقارنة بايتية** (SHA/byte-identical) لكل زوج جذر ↔ نظيره الحيّ.

---

## 1. Runtime Source-of-Truth Map (خريطة المصادر الحقيقية)

```
Dockerfile → CMD start.sh
├── python3 -u main.py            ← البوت (Discord) — الجذر: main.py + database.py + cogs/ + utils/
│     └── load_extension("cogs.*")  (35 امتدادًا — main.py:292-339)
└── python3 -u dashboard/app.py   ← اللوحة (Flask)
      ├── templates ← dashboard/templates/        (42 قالبًا — كلها مستخدمة)
      ├── static    ← dashboard/static/           (js/css — كلها مستخدمة)
      ├── routes    ← dashboard/app.py (4900 سطر)
      └── api       ← dashboard/api/* (Blueprint موحّد api_bp)
            └── utils/* (المحركات: shop_publisher, shop_publication, action_menus, …)
```

**المصادر الرسمية (الحقيقة الوحيدة):**

| المجال | المصدر الوحيد |
|---|---|
| نقطة تشغيل البوت | `main.py` + `database.py` (الجذر — **حيّ**) |
| منطق البوت | `cogs/*`, `utils/*` |
| اللوحة | `dashboard/app.py`, `dashboard/auth.py`, `dashboard/permissions.py`, `dashboard/api/*` |
| قوالب اللوحة | `dashboard/templates/**` |
| واجهة اللوحة | `dashboard/static/js|css/**` |
| محرك المتجر/النشر | `utils/shop_publisher.py`, `utils/shop_publication.py`, `utils/shop_emoji.py`, `utils/shop_validation.py` |
| هارنيسات الاختبار | `scripts/*` (+ `tools/alias_probes/*` لمنظومة الأوامر) — و entry-point: `bash scripts/run_js_tests.sh` و`python3 scripts/test_*.py` |
| التشغيل | `start.sh`, `Dockerfile`, `requirements.txt` |

**ملفات جذرية حيّة (لا تُلمس أبدًا):** `main.py`, `database.py`, `start.sh`, `Dockerfile`,
`requirements.txt`, `install.sh`, وكل مجلدات `cogs/`, `utils/`, `dashboard/`, `scripts/`, `tools/`, `tests/`.

---

## 2. الجرد أ — الجذر `.py`: النسخ المصنّفة (كلها «تختلف» ما لم يُذكر)

### أ1 — نسخ قديمة **غير مستوردة إطلاقًا** (ORPHAN — لها نظير حيّ)

| ملف الجذر (ميت) | النظير الحيّ | الدليل |
|---|---|---|
| `app.py` (2990 سطر) | `dashboard/app.py` (4900 سطر) | start.sh يشغّل dashboard/app.py؛ جذر app.py يبحث عن `templates/` غير موجودة |
| `shop.py` (35KB) | `cogs/shop.py` | يحتوي `name="shop"` (617) — النسخة القديمة! انظر F1 في تقرير Baseline |
| `shop_designs.py` | `dashboard/api/shop_designs.py` | صفر مستوردين |
| `shop_publications.py` | `dashboard/api/shop_publications.py` | صفر مستوردين |
| `shop_publisher.py` | `dashboard/api/shop_publisher.py` + `utils/shop_publisher.py` | صفر مستوردين |
| `shop_publication.py` | `utils/shop_publication.py` | صفر مستوردين |
| `shop_validation.py` | `utils/shop_validation.py` | صفر مستوردين |
| `auth.py`, `permissions.py` | `dashboard/auth.py`, `utils/permissions.py` + `dashboard/permissions.py` | صفر مستوردين |
| `misc.py`, `core.py`, `creator.py`, `economy_shop.py` | `dashboard/api/{misc,core,creator,economy_shop}.py` | صفر مستوردين |
| `boost.py`, `events.py`, `leveling.py`, `mvp.py`, `reactionroles.py`, `scheduler.py`, `tagmissions.py`, `tagpartners.py`, `twitch.py`, `welcome.py`, `wallet.py`, `activity_engine.py` | `cogs/*` بنفس الأسماء | صفر مستوردين |
| `economy_safe.py`, `equip_engine.py`, `inventory.py`, `ledger.py`, `level_claims.py`, `minigame_engine.py`, `minigame_store.py`, `mission_engine.py`, `potion_engine.py`, `prestige.py`, `rank_card_data.py`, `reward_engine.py`, `title_engine.py`, `trade_engine.py`, `xp_calculator.py`, `daily_engine.py`, `bot_profile.py` | `utils/*` بنفس الأسماء | صفر مستوردين |
| `leveling (1).py`, `__init__ (1).py` | — | أسماء نسخ رفع صريح |
| `p0_env.py` | `tools/alias_probes/p0_env.py` | **مطابق بايتياً** (نسخة زائدة، غير مؤذية) |
| `preview_minigames_dashboard.py` | `scripts/preview_minigames_dashboard.py` | يختلف — نسخة أقدم |
| `check_emoji_probe.py` | — | أداة تنقيط قديمة |

### أ2 — هارنيسات اختبار: عائلتان متعايشتان (خُطّة!)

| الجذر (الأقدم) | `scripts/` (الأحدث) | الحالة |
|---|---|---|
| `test_shop_publisher.py` (681 سطرًا) | `scripts/test_shop_publisher.py` (849) | يختلفان — الموثّق: scripts/ |
| `test_shop_designs_api.py` (463) | `scripts/test_shop_designs_api.py` (659) | يختلفان |
| `test_shop_publisher_api.py`, `test_shop_options.py`, `test_free_shop_items.py` | مقابلاتها في `scripts/` | تختلف |
| `test_boost_role_race.py`, `test_timed_ownership.py` (578KB!) | لا مقابل | جذر فقط |
| `phase1_support.py` | `scripts/phase1_support.py` | يختلفان — النسخة الجذرية هي ما تستورده هارنيسات الجذر |
| بقية `test_*.py` الجذرية (leveling/boost/pr…) | لا مقابل أو مقابل أحدث | عائلة قديمة |

**الخطر:** تشغيل هارنيس الجذر يعطي نتائج نسخة قديمة — تبدو «نجاحًا» لاختبارات أُزيل شرطها، أو «فشلًا» لشيء أُصلح.

### أ3 — ملفات جذرية فريدة/مفقودة المقابل

| الملف | التصنيف |
|---|---|
| `run_js_tests.sh` | **مطابق بايتياً** لـ `scripts/run_js_tests.sh` لكنه **معطّل في موقعه** (cd إلى أب المستودع) — F3 |
| `shoppublisher.html` | **صفحة ميتة** — لا route يعرضها (النشر اندمج داخل shopdesigner.html) |

---

## 3. الجرد ب — HTML/JS/CSS: الجذر مقابل `dashboard/`

### ب1 — نسخ **متطابقة بايتياً** (زائدة، غير مؤذية، مرشّحة للحذف لاحقًا)
`message_builder.html`, `message-builder-page.js`, `message-builder.css`,
`model.js`, `assets.js`, `asset-store.js`, `store.js`, `validate.js`, `discord-markdown.js`,
`preview.js`, `drafts.js`, `inspector.js`, `rail.js`, `actionbar.js`, `statusbar.js`.

### ب2 — نسخ **قديمة ومختلفة** (خطرة — الجذر أقدم!)
| الجذر (قديم) | الحيّ | مثال فارق |
|---|---|---|
| `shopdesigner.html` | `dashboard/templates/manage/shopdesigner.html` | الجذر يفاقده Token catalog، Emoji prepare، Select Menus toolbar، Re-check |
| `shop-designer.js` (76KB) | `dashboard/static/js/shop-designer.js` (137KB) | الحيّ يحتوي بناء القوائم المتعدد |
| `shop-publisher.js`, `shop-publications.js`, `shop-designer.css`, `shop-publisher.css` | `dashboard/static/js|css/` | تختلف |
| `shop.html` | `dashboard/templates/systems/shop.html` | تختلف |
| `embedbuilder.html`, `embed-composer.js`, `embed-composer.css` | `dashboard/templates/manage/`, `dashboard/static/` | تختلف |

---

## 4. الجرد ج — أطلال وأرشيفات (لا علاقة لها بالتشغيل)

- **patch/zip:** `changes.patch` (336KB), `batch1-deletions.patch`, `nilive-bot-pr106-fixes-v1.patch`,
  `nilive-bot-session-updates.patch`, `nilive-bot-cleanup-batch2-changes.zip`, `economy-currency-livereload.patch`, `prestige_one_free.patch`
- **manifists/تقارير مكرّرة:** `MANIFEST.md|txt|sha256`, `SHA256SUMS`, `CHANGE_MANIFEST.txt`, `DELIVERY_MANIFEST.txt`,
  `DELETED_FILES.txt`, `SUMMARY.txt`, `CHANGES.md`, `CHANGE_REPORT.md`, `STATUS.md`
- **تقارير أبحاث/تدقيق (جذر):** `ALIAS_INVESTIGATION.md`, `BOOSTER_DASHBOARD_SECURITY_AUDIT.md`,
  `CURRENCY_AUDIT.md`, `DASHBOARD_ARCHITECTURE_AUDIT.md`, `LEVELING_*.md`, `SHOP_ICON_URL_AUDIT.md`,
  `ROLE_REPLACEMENT_AUDIT.md`, `PRESTIGE_BOOST_FIX_VERIFICATION.md`, `INVENTORY_*.md`, `WALLET_HANDOFF.md`,
  `XP_PACING_SIMULATION.md`, `MINIGAMES_V2_PLAN.md`, `HANDOFF_CREATOR_NOTIFY_SESSION2.md`, `TASK4_README.md`, `DEBUG_GUIDE.md`, `STAGING.md`
  — **محتوى قيّم**؛ مكانها الطبيعي `docs/` (هناك مجلد `docs/` فعلاً).
- **أصول بصريات/خطوط في الجذر — قسمان مختلفان (مُتحقق منه بايتياً):**
  - **صور مكرّرة IDENTICAL مع `assets/rank_card/`** (12/12): `mailbox.png`, `mailbox_frame.svg`,
    `mailbox_wordmark.png`, `avatar_ring.png`, `nero_icon.png`, `prestige_crystal_*.png`,
    `sparkle_emoji.png`, `stat_icon_*.png`, `xp_potion.png` — `assets/rank_card/` هو المسار الأساسي
    في `utils/rank_card_renderer.py:_asset_path()`، فالجذر نسخة ميتة (مرشّحة للحذف مع R3).
  - **الخطوط `.ttf/.otf` في الجذر = حيّة فعليًا!** `assets/rank_card/fonts/` **غير موجود**،
    و`_asset_path("fonts/X", "X")` يسقط إلى الجذر (`utils/rank_card_renderer.py:56-57` + تعليق موثّق
    في السطور 44-51 يشرح ذلك عمدًا). **لا تُنقل/تُحذف الخطوط** إلا بعد إنشاء `assets/rank_card/fonts/`
    أو تعديل المسار (خطوة ضمن R4 بتحقق).
  - `mailbox_trimmed.png` (الجذر) = fallback ثانٍ لـ `MAILBOX_PNG_PATH` — يُعامل معاملة الخطوط.
  - صور `preview_*.png`, `verify_*.png`, `rank*.png`, `rank_preview_*.png` = مخرجات تحقّق قديمة (أرشيف).
- **ملفات فريدة مفيدة في الجذر:** `ci-tests-workflow.yml.example` (جاهز لـ CI)، `403/404/500.html` (قوالب أخطاء — تُخدَم من `dashboard/templates/errors/` فعلًا، فالجذر نسخة زائدة).

---

## 5. التحقق: هل النسخ القديمة مستخدمة بصورة غير مباشرة؟ — **لا (مثبت)**

| الفحص | النتيجة |
|---|---|
| استيرادات AST من الشجرة الحيّة لكل جذر `.py` | صفر (ما عدا `main.py`, `database.py` الحيّين) |
| استيراد ديناميكي (`load_extension`/`importlib`) | `cogs.*` فقط — لا جذر ميت |
| `render_template` (42 قالبًا) | كلها تحت `dashboard/templates` — صفر مراجع لجذر |
| `url_for('static')` (29 ملفًا) | كلها تحت `dashboard/static` — صفر مراجع لجذر |
| هارنيسات الجذر `test_*.py` | تستورد **الوحدات الحيّة** (`dashboard.app`, `utils.*`) — أي أنها تعمل *ضد* النسخ الصحيحة رغم أنها نسخ قديمة نفسها |

**الاستثناء الوحيد المأمور بالحذر:** صور/خطوط الجذر قد تُستخدم بمسارات نسبية من
`rank_card_renderer.py` وأدوات التوليد — **أي تنظيف مستقبلي يجب أن يتحقق من ذلك أولًا** (قاعدة AGENTS.md #2).

---

## 6. التوصيات المرتّبة (بدون تنفيذ — بانتظار قرارك)

| # | التوصية | المخاطرة | الجهد |
|---|---|---|---|
| R1 | **تثبيت `scripts/` كعائلة هارنيسات رسمية** + توثيق متطلب `OWNER_ID` في README/AGENTS | منخفضة | نصف يوم |
| R2 | **حسم F1** (`/shop`): استعادة أو إقرار إزالة + تحديث `scripts/test_shop_options.py` | متوسطة (قرار منتج) | نصف يوم |
| R3 | **أرشفة نسخ الجذر**: خيار (أ) نقل إلى `archive/pre-dashboard-snapshot/` مع `README` يوثّق المصدر، (ب) حذف في PR مخصص مبني على هذا المانيفست، (ج) إبقاء + `.gitignore`؟ — **أفضلها (أ)**: صفر مخاطرة + يحقق قاعدة AGENTS.md #2 (توثيق قبل الحذف) | منخفضة مع (أ) | يوم |
| R4 | نقل التقارير/صور التحقّق الجذرية إلى `docs/`؛ أما **الخطوط و`mailbox_trimmed.png`** فتبقى في مكانها حتى تُنشأ `assets/rank_card/fonts/` كمسار أساسي (خطوة منفصلة بتحقق بصري) | متوسطة (الخطوط حيّة كـ fallback) | يوم |
| R5 | **منع التكرار مستقبلًا**: فحص CI يرفض ملفًا جديدًا في الجذر بنفس اسم وحدة حيّة (`database.py`-style ambiguity) | — | صغير |
| R6 | `run_js_tests.sh` الجذري يُحذف مع R3 (النسخة الحيّة `scripts/run_js_tests.sh`) | منخفضة | مع R3 |

**ترتيب التنفيذ المقترح:** R1 → R2 → R3 → R4 → R5 (كلها **قبل** أي تغيير UX،
حتى لا يعمل تحسين الواجهة على شجرة مريضة — وهذا بالضبط ما طلبته في المرحلة 0+1).
