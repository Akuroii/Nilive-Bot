# تقرير Baseline — المرحلة 0 (معايرة قبل أي تغيير)

> الفرع: `arena/5915593c-nilive-bot` — HEAD المُقاس عليه: `d8402387c68dc70101b0ff5581d0e476ea65b8a3`
> التاريخ: 2026-12-06 — الحالة: **قراءة وقياس فقط** (لم يُعدَّل أي ملف إنتاجي، لم يُحذف شيء، UI/UX لم تُمس)
> رفيق هذا المستند: `REVIEW/DUPLICATE_MANIFEST.md` (الجرد + خريطة المصادر)

---

## 1. تعريف المهام القياسية (T1 / T2) — محدد قبل تسجيل أي نتيجة

### T1 — «متجر ألوان بقائمتين» (المهمة المرجعية للتجربة)

**السيناريو:**
> تنشئ رسالة متجر واحدة تحتوي على **قائمتَي Select Menu**، كل قائمة فيها **10 خيارات قابلة للشراء**
> (لون/عنصر)، **لكل خيار سعره الخاص** — أي 20 عنصرًا إجمالًا — ثم تنشر الرسالة في قناة نصية
> في Discord، بحيث يستطيع العضو فتح أي قائمة واختيار عنصر لشرائه فعليًا.

**المقاييس (كلها تُسجَّل قبل/بعد أي تحسين):**
| # | المقياس | طريقة القياس |
|---|---|---|
| M1 | الزمن الكلي من الصفر حتى رسالة منشورة | ساعة يدويًا (بروتوكول أدناه) |
| M2 | عدد الصفحات المستخدمة في اللوحة | عدّ |
| M3 | عدد التفاعلات الإلزامية (نقر/كتابة/تأكيد) | عدّ إجرائي |
| M4 | عدد «البوابات» الإلزامية (شروط يجب استيفاؤها قبل التالية) | عدّ من الكود |
| M5 | هل يكتمل الشراء الفعلي (عضو يشتري خيارًا)؟ نعم/لا | اختبار حي على Discord |

**بروتوكول القياس اليدوي (M1):** ابدأ بساعة → أنشئ 20 عنصرًا (10 ألوان + 10 عناصر) بأقل تعديل مسموح →
اصنع التصميم بقائمتين → احفظ → انشر في قناة اختبار → أوقف الساعة عند ظهور الرسالة.
سجّل: الزمن، عدد مرات التنقل بين الصفحات، وكل لحظة توقّف فيها ولم تعرف ماذا تفعل (هذه أهم بيانات!).

**ملاحظة منهجية:** لا يمكن قياس M1/M5 داخل بيئة العمل هذه (لا Discord ولا جلسة مستخدم) —
لذلك هذا التقرير يسجّل **M2/M3/M4 بنيويًا من الكود الفعلي** + **تحقق آلي من سلامة خطوط الإنتاج**،
ويعتبر M1/M5 خط أساس «بانتظار تشغيلة يدوية واحدة» بالبروتوكول أعلاه.

### T2 — «استيراد JSON من Embed Generator ونشره»

**السيناريو:**
> تأخذ JSON رسالة (content + embeds + components) من أداة خارجية (Embed Generator / Discohook)،
> تلصقها في اللوحة، تُعدّلها، ثم تنشرها كرسالة متجر قابلة للشراء.

**المقاييس:** M1 (زمن)، M2 (صفحات)، M6 (هل الاستيراد ممكن أصلًا؟ نعم/لا)، M7 (نسبة العناصر المفقودة عند الاستيراد).

---

## 2. خط الأساس البنيوي (من الكود الفعلي — M2/M3/M4)

### 2.1 رحلة T1 اليوم (مسار موثّق بـ file:line)

| المرحلة | ما يحدث | المرجع |
|---|---|---|
| ① إنشاء 20 عنصرًا | صفحة `/shop` — نموذج كامل (~12 حقلًا: اسم، سعران، نوع، Role ID، أيقونة، rarity…) يُملأ ويُحفظ **لكل عنصر على حدة** — 20 حفظًا (POST `/api/shop/item` لكل عنصر) | `dashboard/templates/systems/shop.html` + `dashboard/api/economy_shop.py:470` |
| ② بناء القائمتين | `/shop-designer`: إضافة المنتجات إلى roster، ثم Purchase action: نوع = option_select/product_select، **إدخال لكل خيار على حدة** (اختيار منتج + زر Add)، ثم تعيين كل إدخال إلى «Select Menu N»، ثم placeholder لكل قائمة | `shopdesigner.html` (sd-action-*) + `shop-designer.js:863-937` |
| ③ المعاينة | **زر Validate action إلزامي** — كل تعديل يلغي المعاينة (`invalidatePreview`) | `shop-designer.js:556,1393,1744` |
| ④ الحفظ | حفظ التصميم إلزامي قبل النشر («Publish **saved** Design») — 20 إدخال action + presentation | `shop_designs.py` (POST /shop-publisher/designs) |
| ⑤ النشر | اختيار التصميم المحفوظ (ينتظر تحميل قائمة Publications بنجاح) + **كتابة رقم القناة كرقم خام 17–20 خانة** + زر Publish | `shop-publications.js:24-30,226-235` |
| ⑦ الشراء | العضو يختار خيارًا → `shop_buy_<id>` → `cogs/shop.py:2008 on_interaction` → `process_purchase` | `cogs/shop.py:2008-2046` |

**العدّ البنيوي لـ T1:** 3 صفحات (shop / shop-designer / —) ، 20+ حفظ كائن، ~60+ تفاعل بناء القوائم،
**≥ 8 بوابات إلزامية** (حفظ العنصر → roster → action entries → تعيين القوائم → validate → حفظ التصميم → تحميل Publications → صيغة القناة).

**القيود التقنية المفروضة (سليمة ومبرَّرة، وليست سبب الإحباط):**
- كل قائمة ≤ 25 خيارًا (حد Discord) — 10 مسموحة ✓
- كل رسالة ≤ 5 صفوف مكوّنات — قائمتان = صفّان ✓
- `option_select` يقبل عائلة منتج واحدة فقط (root + خياراته المباشرة) — قائمتان = جذران × 10 خيارات ✓

### 2.2 خط أساس T2

**M6 = لا (فجوة مؤكدة).** ميزة لصق JSON موجودة **فقط** في Embed Builder
(`embedbuilder.html` — «JSON Bridge — Paste raw JSON from Discord, Discohook, or **Embed Generator**»)،
ولا يوجد أي استيراد JSON في Shop Designer (`shop-designer.js` لا يحتوي على أي مسار import).
الاستيراد المتوفر اليوم: من **قالب embed محفوظ** فقط (`source_template_name`) — وهو snapshot يُنسَخ، لا رابط حي.

---

## 3. التحقق الآلي من مسار النشر كاملًا (نتائج فعلية — أوامر ورموز خروج)

بيئة معزولة: `~/.cache/nilive-test-env` (متطلبات `requirements.txt` كما هي + pytest لأدوات pytest فقط — لم يُمَس أي requirement).

| الأمر (كما هو موثّق في كل ملف) | النتيجة | الخروج |
|---|---|---|
| `python3 scripts/test_shop_publisher.py` | **139/139 PASS** — عقد المحرك (validate/preview/tokens/action/presentation) | 0 |
| `python3 scripts/test_shop_publisher_api.py` | **21 tests OK** — Flask حقيقي + CSRF + صلاحيات | 0 |
| `python3 scripts/test_shop_designs_api.py` | **26 tests OK** — CRUD التصاميم | 0 |
| `python3 scripts/test_shop_select_menus.py` | **5 tests OK** — نموذج القوائم المتعددة | 0 |
| `python3 scripts/test_shop_select_dispatch.py` | **10 tests OK** — توجيه الشراء `shop_buy_*` | 0 |
| `python3 scripts/test_shop_options.py` | **FAIL (1 error / 5)** — انظر F1 | 1 |
| `pytest scripts/test_shop_publications.py` (مع `OWNER_ID=999999999`) | **23 passed** — دورة Publications | 0 |
| `pytest scripts/test_shop_publication_reconcile.py` | **30 passed** — recheck/unpublish | 0 |
| `pytest scripts/test_shop_failed_publication_unpublish.py` | **9 passed** — حالات الفشل والتعافي | 0 |
| `pytest scripts/test_free_shop_items.py` | **24 passed + 20 subtests** — العناصر المجانية | 0 |
| `bash scripts/run_js_tests.sh` (واجهة JS) | **34 هارنيس** — كلها خضراء مع بيئة سليمة (انظر F3) | 0/1 |

**الخلاصة:** خطوط الإنتاج (محرك التصميم ← API ← Publications ← توجيه الشراء) **خضراء وتعمل**.
مشكلتك ليست «النظام لا يعمل» — بل أن الوصول إليه وإتمام الدورة عبر الواجهة هو المتعثر،
إلى جانب استثناءين حقيقيين موثّقين أدناه.

---

## 4. النتائج المكتشفة (Findings)

### F1 — `/shop` command مفقود من الـ cog الحيّ (تباين اختبار/منتج) — 🔴 حقيقي
- `scripts/test_shop_options.py:143` يستدعي `Shop.shop.callback(...)` → `AttributeError: type object 'Shop' has no attribute 'shop'`.
- الكود الحيّ `cogs/shop.py` يعرّف فقط `@app_commands.command(name="inventory")` (سطر 2049) — **لا يوجد `name="shop"` في أي cog**.
- **النسخة القديمة في الجذر `shop.py:617` تحتوي `@app_commands.command(name="shop")`** — أي أن الأمر كان موجودًا وفقدَ من النسخة الحيّة.
- التصنيف (قاعدة AGENTS.md #9): **تباين منتج/اختبار حقيقي** — إما أن `/shop` حُذف عمدًا (استُبدال برسائل المتجر المنشورة + `/inventory`) فاختبار قديم، أو فُقِد بالخطأ أثناء تاريخ النسخ المتكرّرة. **يحتاج قرارًا بشريًا** — لا يُصلَح تلقائيًا.

### F2 — متطلب بيئة مخفي في هارنيس Publications — 🟡 بيئة
- `scripts/test_shop_publications.py` يفشل عند الجمع بـ `OwnerConfigError: OWNER_ID is missing` (database.py:27) لأن الملف لا يحقن البيئة بنفسه (غيرًا مثل `phase1_support`). مع `OWNER_ID=999999999` → 23 passed. ليس عطل منتج.

### F3 — `run_js_tests.sh` في الجذر **معطّل في مكانه** — 🟡 دليل على فخ التكرار
- الملف **مطابق بايتياً** لـ `scripts/run_js_tests.sh`، لكن صيغته `cd "$(dirname "$0")/.."` تفترض أنه داخل `scripts/`.
  عند تشغيله من الجذر ينتقل إلى **أب المستودع** ويفحص مسارًا غير موجود (`dashboard/static/js/*.js` حرفية) → «0 harnesses».
- التشغيل الصحيح: `bash scripts/run_js_tests.sh`. (ملاحظة: هارنيس `test_shop_designer_token_catalog.js` يستدعي `python3` العارية — ينجح فقط عندما تكون بيئة الاختبار على `PATH`؛ فشله المتكرر = بيئة، لا منتج.)

### F4 — بوابات النشر الصامتة (المرشّح الأعلى لـ«لم أقدر أرسل») — انظر القسم 5.

---

## 5. تدقيق مسار النشر كاملًا: الواجهة ← API ← Backend ← Discord REST

### 5.1 السلسلة الموثّقة

```
[الواجهة] shopdesigner.html → shop-publications.js
   │  (بوابات عميل — القسم 5.2)
   ▼
POST /api/shop-publisher/publications/publish        dashboard/api/shop_publications.py:50
   │  CSRF + LEVEL_OWNER + تحقق المدخلات (design_id, channel_id موجبان)
   ▼
post_publish(guild, design, channel)                  utils/shop_publication.py:555
   ├─ prepare_design()  ← نفس محرك المعاينة (validate_design + preview_design) — «preview == publish» هوية
   │     └─ أخطاء حجب (empty_roster, unknown_product, entry_not_in_roster, option_outside_roster, …)
   │     └─ تحذيرات → لازم warning_token (تأكيد صريح)
   ├─ DiscordREST.validate_channel_and_permissions()   utils/shop_publication.py:91
   │     ├─ GET /guilds/{guild}/channels  → القناة موجودة؟ نوعها text/news؟
   │     ├─ GET /users/@me + /guilds/{g}/roles + /guilds/{g}/members/{bot}
   │     └─ صلاحيات فعّالة: View Channel + Send Messages + Embed Links (أو Administrator)
   ├─ prepare_design() مرة ثانية (fresh) + validate ثانية — ضد التغيّر بين التحضير والإرسال
   ├─ preflight إيموجي المنتجات ({{product.emoji}} غير محضّرة = حجب)
   ├─ create_pending → سجل shop_publications بحالة pending
   └─ POST /channels/{id}/messages                    utils/shop_publication.py:204
         ├─ نجاح → published (201)
         ├─ فشل حاسم → failed (502)
         └─ غامض (شبكة/5xx بعد الإرسال) → uncertain (202) — «لا تعيد المحاولة»
[العضو] يختار خيارًا → cogs/shop.py:2008 on_interaction → process_purchase()
[التعديل لاحقًا] POST .../update → edit_message أو استبدال (authorize-replacement للاحتمالات الغامضة)
```

التوكن: `DISCORD_TOKEN` من بيئة **عملية اللوحة** (`utils/shop_publication.py:56`) — غير موجود = 503 `bot_unavailable`.

### 5.2 بوابات العميل (أيها يعطّل الزر أو يوقف النقرة — بلا تفسير كافٍ)

| # | البوابة | المرجع | العرض للمستخدم |
|---|---|---|---|
| C1 | لا تصميم **محفوظ** محدد في القائمة | `shop-publications.js:29` | الزر معطّل — أنت تعمل على مسودة فقط |
| C2 | قائمة Publications لم تُحمَّل بنجاح لهذا التصميم (`'failed'` تُبقيه معطّلًا) | `:22,64-73,192` | الزر معطّل؛ عند النقر المبكر: «Wait for … list to load» |
| C3 | تبديل التصميم أثناء التحميل | `:29` | الزر معطّل حتى تكتمل القائمة للتصميم الحالي |
| C4 | القناة ليست 17–20 رقمًا | `:235` | «Select a saved Design and enter a valid channel ID» — **الحقل لا يقبل اسم قناة ولا منتقيًا** |
| C5 | نشر سابق معلّق/غامض لنفس التصميم+القناة | `:238-241` | نافذة confirm مخيفة قد تُلغى العملية |
| C6 | تحذيرات غير مؤكَّدة | `:247-250` | نافذة confirm — الإلغاء = «Publish cancelled» |

### 5.3 البوابات الخلفية (ردود فعل API — أكوادها الحقيقية)

| # | الحالة | الكود | السبب |
|---|---|---|---|
| S1 | 403 CSRF | `api/__init__.py` | انتهت الجلسة |
| S2 | صلاحية LEVEL_OWNER فقط | `shop_publications.py:52` | حسابك ليس Owner |
| S3 | 400 `invalid_ids` | `:56` | تصميم/قناة غير صالحين |
| S4 | 400 `publication_validation_failed` | `prepare_design` | التصميم المحفوظ لم يعد صالحًا (منتج حُذف، مرجع خيار خارج العائلة…) |
| S5 | 200 `requires_warning_ack` | `post_publish:560` | تحذيرات تحتاج تأكيدًا |
| S6 | 404 `unknown_channel` | `shop_publication.py:105` | رقم القناة من سيرفر آخر أو خطأ |
| S7 | 400 `unsupported_channel_type` | `:110` | قناة صوتية/منتدى/ثريد |
| S8 | 403 `bot_missing_permissions` | `:122` | **البوت ينقصه View/Send/Embed في تلك القناة** |
| S9 | 502 `permission_verification_failed` / `channel_verification_failed` | `:96,:139` | البوت خارج السيرفر أو Discord API متعذر |
| S10 | 503 `bot_unavailable` | `:59` | **`DISCORD_TOKEN` غير مضبوط لعملية اللوحة** |
| S11 | 202 `uncertain` | `post_publish:574` | الشبكة قُطعت بعد الإرسال — سجل pending يحجب النشر المكرر |

### 5.4 المرشّحات لتعثّرك المحدَّد (مرتّبة بالاحتمال — للتأكيد نحتاج صورتك/نص الخطأ)

1. **C1/C2** — كنت تبني مسودة ولم تكمل الحفظ/تحميل القائمة → الزر معطّل بلا شرح (الأرجح).
2. **C4** — رقم القناة خاطئ أو لصقت اسم قناة (الحقل رقمي فقط، بلا منتقي مثل Embed Builder).
3. **S8/S10** — صلاحيات البوت في القناة أو توكن اللوحة.
4. **C5/C6** — نافذة تأكيد أُلغيت (تُقرأ كـ«لم يعمل»).
5. **S4** — تصميم حُفظ ثم حُذف منتجه بعدها.

---

## 6. المخاطر والخطوات التالية (نقاط القرار)

| # | القرار المطلوب منك | الخيارات | المخاطرة إن أُجّل |
|---|---|---|---|
| D1 | مصير أمر `/shop` (F1) | (أ) استعادته في `cogs/shop.py` (ب) إقرار إزالته وتحديث `scripts/test_shop_options.py` | اختبار أحمر دائم = عبث بمعايير القبول |
| D2 | سياسة النسخ المكرّرة (انظر المانيفست) | (أ) أرشفة في مجلد موثّق (ب) حذف عبر PR مخصص (ج) إبقاء كما هي | استمرار تعديل ملفات ميتة |
| D3 | منفذ الاختبارات الموحّد | تثبيت `scripts/` كعائلة رسمية + متطلب `OWNER_ID` موثّق | نتائج اختبارات غير قابلة للتكرار |
| D4 | البدء في تصميم تجربة «رسالة أولًا» (المرحلة 2 من خطة UX) | نعم/بعد D1-D3 | — |
| D5 | تشغيلة T1 يدوية واحدة (بروتوكول القسم 1) + صورة للحظة التعثّر | — | بلاها يبقى M1 بلا خط أساس رقمي |

**ما لم يُفعل عمدًا في هذه المرحلة (التزاماً بتعليماتك):** لا حذف/نقل/دمج لأي ملف،
لا تعديل سلوك أو واجهة، لا إصلاح F1 تلقائيًا، لا قياس M1/M5 بلا Discord.

---

## 7. ملحق — ما نُفِّذ بعد القرارات (2026-12-06)

### 7.1 F1 مغلقة (قرار D1 — إزالة مقصودة)
- الإصلاح: `scripts/test_shop_options.py` — استُبدل استدعاء `Shop.shop.callback` (السطح المحذوف عمدًا)
  بحارس للقرار: `Shop` بلا أمر `shop`، وأمر `inventory` قائم، **مع الحفاظ على كل العقود التي كان
  يفحصها** (استعلام الجذور فقط، حمولة الكتالوج، حل المعاينة الجذري).
- التحقق (قاعدة AGENTS.md #4/#5):
  الأمر `python3 scripts/test_shop_options.py` — الخروج `0` — `Ran 5 tests in 1.170s — OK`.

### 7.2 تشغيل T1 المعزول (قرار D5 — تشغيلة Agent، بلا إنتاج)
البيئة: `scripts/phase1_support` (قاعدة بيانات مؤقتة + refusal لغير الاختبارية) + تزوير
**طبقة شبكة Discord فقط** (`DiscordREST` و`validate_assignable_role`). لا نشر حقيقي إطلاقًا.

| الخطوة | الزمن الآلي | النتيجة |
|---|---|---|
| ① إنشاء 20 عنصرًا (20 × POST /api/shop/item) | 0.37s | نجاح — **عائق موثّق:** التحقق من role_id يتطلب Discord حيًّا (SSLError في العزل) → حُدِّد تزويره عند حد الشبكة |
| ② معاينة (POST /preview — محرك النشر نفسه) | 0.01s | قائمتان × 10 خيارات، `shop_buy_sel_0_0` و`shop_buy_sel_0_1` |
| ③ حفظ التصميم | 0.01s | design_id=1 |
| ⑤ تحميل Publications (بوابة C2) | 0.01s | نجاح |
| ⑥ النشر (Discord مُزوَّر) | 0.03s | **201 published** — 24 استدعاء API + 3 Discord مُزوَّرة |
| **الإجمالي** | **0.42s** | الرحلة الخلفية كاملة تعمل |

**غير مُختبر (ولا يُدَّعى):** النشر الحقيقي إلى Discord، شراء العضو الفعلي، وزمن الاستخدام البشري
(M1) — يلزمها Discord وجلسة مستخدم. القياسات البنيوية (M2/M3/M4) هي خط الأساس المعتمد حتى
تشغيل بروتوكول M1 اليدوي. **الخلاصة المؤكَّدة تشغيليًا:** الظهر سليم — الألم في الواجهة فقط.

### 7.3 مسار ما بعد القرارات
- D2: النسخ المكرّرة تبقى كما هي (توثيق `DUPLICATE_MANIFEST.md` كافٍ مؤقتًا).
- D3: انتقلنا إلى تصميم UX — النتيجة: `REVIEW/UX_MESSAGE_FIRST_CONCEPT.md` (للعرض والاعتماد قبل التنفيذ).
