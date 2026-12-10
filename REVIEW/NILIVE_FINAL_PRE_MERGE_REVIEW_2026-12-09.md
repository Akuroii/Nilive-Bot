# Nilive Bot — المراجعة الهندسية المستقلة النهائية قبل الدمج

**التاريخ:** 2026-12-09

**الفرع:** `arena/eda4b2a1-nilive-bot`

**الأساس المشترك و`HEAD` المحلي:** `03fd9c244245837cd1c65d4ef77232dcb43d2ba1`

**حالة الشجرة:** 50 ملفًا غير ملتزم بها: 42 متتبَّعًا معدَّلًا + 8 غير متتبَّعًا.

**نوع العمل:** مراجعة مستقلة فقط. لم تُعدَّل ملفات المصدر أو الاختبارات، ولم يُنفَّذ نشر أو دمج أو `push` أو تغيير لقاعدة بيانات الإنتاج.

**القرار الحالي**

**BLOCKED — INSUFFICIENT VERIFICATION**

هذه ليست إعادة تأكيد لحكم `NO-GO` التاريخي الوارد في النسخة السابقة من التقرير. القرار الحالي أدق: **لا توجد هوية PR قابلة للتحقق، ولا Remote Head لهذا الفرع، ولا CI أو فحص تعارضات أو صحة إنتاج للحزمة نفسها**. بالإضافة إلى ذلك، كشفت المراجعة المستقلة مخاطر مفتوحة لم تُغلقها مصفوفة الإغلاق السابقة، أبرزها XSS مُخزَّنًا في المتصفح، وتفويض Discord للمالك القديم، وفجوة ledger في التداول، وفقدان مكافأة حدث، وخطر استعادة يمسّ WAL/SHM قبل الاستبدال.

لذلك لا تُسجَّل Acceptance نهائية ولا يُسمح بتحويل القرار إلى `GO` قبل إغلاق أو اعتماد صريح للبنود التالية:

1. إثبات هوية PR وRemote Head وCI والتعارضات وآخر تحديث للـPR.
2. إصلاح أو اعتماد مخاطر XSS، وتفويض المالك القديم في Discord، والتداول/ledger، والأحداث، والتذاكر، والمجدول، والاستعادة.
3. تحديث fixture اختبار المتصفح داخل المستودع ليطابق شرط التثبيت/التزامن الجديد، أو اعتماد صريح لبديل Review-only.
4. بناء صورة Docker وتشغيلها بـUID/GID 10001 والتحقق من volume و`/healthz` و`HEALTHCHECK`.
5. تحقق ما بعد النشر على الإنتاج: heartbeat، الصلاحيات، سلامة البيانات، وسلوك restart الحقيقي.

---

## 1. هوية المراجعة ونطاق القرار

- الفرع المحلي يطابق `main` و`origin/main` عند `03fd9c244245837cd1c65d4ef77232dcb43d2ba1`؛ التغييرات كلها غير ملتزم بها.
- `gh pr list --head arena/eda4b2a1-nilive-bot` أعاد `[]`، والفرع غير موجود على `origin`.
- لا يمكن معرفة PR number أو Remote Head SHA أو CI أو merge conflicts أو آخر تحديث PR.
- Patch الحالي مشتق من `HEAD` ويشمل 50 ملفًا، بما فيها الملفات الجديدة. لا يُطبَّق على شجرة تحتوي التعديلات نفسها.
- لم تُنفَّذ أي عملية على الإنتاج. سجل deployment الموجود يخص Base SHA نفسه، لا هذه الحزمة غير الملتزمة.

### مصفوفة الإغلاق المصححة A–L

| البند | النطاق | الحالة الحالية | الدليل أو المتبقي |
|---|---|---|---|
| A | تفويض Dashboard حسب تثبيت البوت والتزامن | مغلق محليًا | `_get_permission_level()` مشترك ويفشل مغلقًا؛ context 8/8، developer gate 7/7، OAuth 22/22. اختبار المتصفح الأصلي يحتاج fixture محدَّثًا. |
| B | دورة حياة المالك ومنع الصلاحيات القديمة | **مفتوح** | Dashboard يرفض المالك المتزامن القديم، لكن `utils.permissions.can_moderate()` لا يرفضه؛ ثبُت وصوله إلى `/kick`. |
| C | منع المشرفين من APIs المُغيِّرة | مغلق لنطاق Dashboard | 137/137 محاولة moderator مرفوضة؛ admin/owner نجحا؛ cross-guild أعاد 409. ليس إثباتًا لكل مسارات Discord. |
| D | هروب HTML في العملات وهويات المستخدمين | **مفتوح** | هوية المستخدم مُهرَّبة، لكن أسماء العملات تصل خامًا إلى `innerHTML`؛ XSS مُنفَّذ فعليًا في Chromium على Trade وPrestige. |
| E | ذرّية المحفظة وledger | **جزئي/مفتوح** | `economy_safe` ذرّي و9/9؛ `execute_trade()` يلتزم المحافظ قبل ledger ويفشل في تسجيل القيد دون rollback. |
| F | عكس التحويلات ومنع خلق/تدمير القيمة | مغلق للمسار الحيّ | `utils.ledger` يعكس الساقين ويرفض الغموض ويكتب compensation terminal. نسخة الجذر `ledger.py` قديمة وغير مستوردة. |
| G | مطالبة أحداث الفوز | **جزئي/مفتوح** | الفائز والسعة وXP ذرّيون؛ مكافأة non-XP تُنفَّذ بعد commit ويمكن أن تُفقد مع بقاء الفائز. |
| H | fail-closed لتذاكر الدعم | **جزئي/مفتوح** | claim/delete يفشلان مغلقًا مع دور محذوف؛ Add Member لا يفشل مغلقًا، وتوجد سباقات claim وcreation. |
| I | المجدول | **جزئي/مفتوح** | claim-before-send مقصود at-most-once، لكن crash قد يفقد الحدث؛ استعادة الفشل قد تلغي إلغاءً متزامنًا. |
| J | وقت التشغيل وDocker وSQLite | جزئي | Gunicorn محليًا ناجح؛ Docker غير مبني؛ صلاحيات volume وUID 10001 وسلوك SQLite تحت الحمل غير مثبتة. |
| K | النسخ الاحتياطي والاستعادة | **جزئي/مفتوح** | backup وتحققه 5/5؛ restore يحذف WAL/SHM قبل `os.replace()` وقد يجعل الوجهة غير قابلة للفتح بعد الفشل. |
| L | الاختبارات وGitHub والإنتاج | **محجوب** | 124/118/6؛ المتصفح أصبح انحدار fixture في Current بعد توفير Chromium؛ لا PR/CI/تعارضات/صحة إنتاج. |

---

## 2. المنهجية وبيئة التحقق

أُجريت المراجعة على شجرتين نظيفتين منفصلتين:

- **Base:** `/tmp/nilive-independent-base` من `git archive HEAD`.
- **Current:** `/tmp/nilive-independent-current` من الشجرة الحالية وقت إنشاء المقارنة.

الفحوص المستخدمة:

1. Sweep مستقل لـ124 سكربتًا، كل سكربت في عملية وقاعدة `/tmp` مستقلة.
2. اختبارات مركزة للأمان والاقتصاد والأحداث/التذاكر/المجدول والنسخ الاحتياطي وOAuth والسياق.
3. Probes مباشرة للصلاحيات، دورة المالك، التداول، التذاكر، الأحداث، المجدول، والاستعادة.
4. Chromium حقيقي عبر `@sparticuz/chromium@158.0.1` وPuppeteer Core، مع تشغيل سكربتات الصفحات الفعلية لا دوال مساعدة فقط.
5. Gunicorn حقيقي وفحوص `/healthz` و`/health` والتزامن.
6. استعلامات GitHub للـPR والفرع وcheck-runs وdeployment وbranch protection.

حدود البيئة:

- لا Docker/Podman/buildah/nerctl/hadolint/shellcheck؛ لم تُبنَ الصورة.
- لا وصول إلى قاعدة بيانات الإنتاج أو سجلاتها أو Railway connector.
- `gh api` لـbranch protection أعاد 403؛ لا يمكن تأكيد قواعد الحماية.
- لا PR أو Remote Head؛ لا يمكن تقييم CI أو التعارضات أو مراجعات reviewers.

---

## 3. A — تفويض Dashboard حسب تثبيت البوت والتزامن الدليل

### ما أُغلق

- `dashboard/permissions.py:17-52` يتحقق من `check_bot_guild_access_atomic()` لكل grant، لا للمطور فقط.
- غياب التثبيت أو الإيجار البعيد أو `guilds_synced != '1'` يعيد `None` ثم 403.
- صفوف `guild-owner-sync` القديمة تُرفض إذا لم تعد تطابق `bot_guilds.owner_id`.
- `/select-guild` يستخدم المسار نفسه بدل قراءة `dashboard_users` مباشرة.
- النتائج المركزة: context 8/8، developer gate 7/7، OAuth 22/22.

### ما بقي

اختبار `scripts/test_action_menus_e2e_browser.py` لم يُحدَّث ليزرع `bot_guilds` و`bot_sync_state`. بعد توفير Chromium:

- Base ينجح.
- Current الأصلي يفشل عند `/embed-builder` بـ403 لأن fixture لا يثبت البوت.
- نسخة Review-only تضيف `record_bot_guild_join()` و`restore_bot_sync_state()` فقط، ثم تنجح جميع خطوات المتصفح الـ12 و12 طلب mutation بـCSRF و`X-Guild-ID`.

هذا **انحدار صيانة اختبار**، لا تجاوز تفويض، لكنه يترك الاختبار الرسمي أحمر ويجب إصلاحه داخل الحزمة أو اعتماد بديل موثَّق.

---

## 4. B — دورة حياة المالك ومنع الصلاحيات القديمة

### ما أُغلق

- `database.add_guild_owner()` يعطل المالكين المتزامنين السابقين فقط، ويحفظ التفويض اليدوي/الموثوق.
- المالك الجديد يُفعَّل، و`bot_guilds.owner_id` يُحدَّث، وأصحاب البوت المرئون لا يطردون بعضهم.
- Probe دورة الحياة نجح: المالك القديم `111` عُطِّل؛ اليدوي/الموثوق `222/999/998` بقي؛ الجديد `333` فُعِّل.
- Dashboard يرفض المالك القديم فورًا حتى قبل مزامنة الحدث.

### المخاطر المفتوحة

`utils/permissions.py:51-56` لا يطبق حماية Dashboard:

```python
if await is_owner(guild_id, actor.id):
    return True, "Dashboard owner bypass"
```

Probe ثبّت أن `bot_guilds.owner_id=NEW` مع صف قديم `OLD / owner / guild-owner-sync / enabled=1` يجعل:

- `can_moderate()` يعيد `(True, 'Dashboard owner bypass')`.
- callback أمر `/kick` الفعلي يستدعي `target.kick()` مرة واحدة.
- `_get_permission_level()` في Dashboard يعيد `None` للمستخدم نفسه.

إذن الحماية مغلقة في Dashboard فقط، ومفتوحة في مسار Discord. هذا المسار غير معدَّل عن Base، لكن الحزمة لا تزعم إغلاقه ولا يجوز اعتبار B مغلقًا.

---

## 5. C — منع المشرفين من APIs والعمليات المُغيِّرة

- رُفعت نقاط moderation/ticket المُعيَّنة إلى `LEVEL_ADMIN`.
- Direct API probe: **137/137** محاولة moderator على route-method مُغيِّر مرفوضة.
- admin/owner نجحا؛ cross-guild أعاد 409؛ إدارة Access رُفضت للمشرف/admin وسُمحت للمالك.
- `PAGE_PERMISSIONS["moderation_action"]` أصبح `LEVEL_ADMIN`.

هذا الإغلاق يخص Dashboard. لا يُستدل منه على أن كل أوامر Discord محمية؛ مسار المالك القديم في القسم B مثال مضاد. كما أن probe الـ137 ليس إثباتًا استنفاديًا لكل تركيبات الأدوار.

---

## 6. D — هروب HTML في العملات وهويات المستخدمين

### هوية المستخدم: مُغلقة

- `dashboard/utils/user_identity.py` و`userIdentityHtml()` في `dashboard.js` يهرِّبان الاسم والمعرّف والصورة.
- Probe خزَّن display_name عدائيًا في `discord_user_cache`، وأعاد فتحه من DB كما بعد restart؛ ثم `userIdentityHtml()` أعاد `CACHE_ENTRY_RENDER_XSS 0`.
- تحديث ذاكرة cache استبدل القيمة بـ`attacker`.
- guild cache عملية-local؛ بقي `before` حتى `clear_cache()` ثم صار `restarted`، وهو سلوك restart متوقع وليس تسربًا.

### أسماء العملات: XSS مُثبَّت

- `dashboard/api/economy_shop.py:200-246` يحفظ اسم العملة كنص كما كُتب، دون تحقق HTML.
- `dashboard/static/js/dashboard.js:166-195` يعيد `info.name` خامًا داخل `currencyLabel()` و`currencyAmount()`.
- `trade.html:45-60,94-116` يضع الناتج في `innerHTML`.
- `leveling.html:1061-1072` يضع `currencyLabel()` في `innerHTML`.
- `leveling.html:1294-1322` يضع `currencyName()` في `innerHTML`.

Chromium الحقيقي شغَّل سكربتي الصفحة الفعليين مع `<img src=x onerror=...>` في أسماء العملات، وأعاد:

```text
trade_xss=1
prestige_xss=1
```

مصدر اسم العملة يكتبه `LEVEL_ADMIN`، والصفحات المتأثرة متاحة أيضًا للمالك؛ لذلك هذا **stored XSS من admin إلى owner** وليس مجرد عرض نصي غير آمن. القوالب و`dashboard.js` غير معدَّلة عن Base، وإصلاحات escaping الأخرى لا تغطي هذه الأحواض.

---

## 7. E + F — ذرّية المحفظة وledger والعكس

### المسار المُعالج: ناجح

- `utils/economy_safe.py` يكتب المحفظة وledger داخل المعاملة نفسها للتحويل والإضافة والخصم والخصم الإداري.
- Economy harness: **9/9**.
- خمسة تحويلات متزامنة بكامل الرصيد: نجاح واحد وأربعة `InsufficientBalance`؛ لا تضخم.
- فشل ledger المصطنع في `safe_credit()` أعاد rollback للمحفظة.
- rollback من caller بعد `safe_deduct()` أعاد المحفظة وترك صفر صفوف ledger.

### التداول: الفجوة لم تُغلق

`utils/trade_engine.py:318` يلتزم المحافظ والصنف والتاريخ، ثم `323-346` يكتب ledger في `try/except` منفصل ويبتلع الخطأ.

Probe بفشل كامل في `log_transaction` أعاد:

```text
RESULT {'success': True, 'trade_id': 1}
WALLETS [(100, 60, 11), (200, 50, 0)]
LEDGER_ROWS []
```

ونفس النتيجة في Base. الفشل الجزئي يمكن أن يترك trade/history وبعض صفوف ledger فقط. إذن E ليست مغلقة للحزمة.

### العكس: ناجح في المسار الحيّ

`utils.ledger.reverse_transaction()`:

- يدّعي الساقين معًا داخل `BEGIN IMMEDIATE`.
- يرفض counterpart المفقود أو الملتبس.
- يمنع عكس صفوف reversal.
- يكتب compensation لكل ساق داخل المعاملة.
- الاختبارات المخصصة ناجحة، بما فيها إنفاق diamonds ثم رفض العكس.

### نسخة الجذر المكررة

`ledger.py:173-220` ما زالت تنفيذًا قديمًا بساق واحدة وبدون atomic pair claim. لا يوجد مستورد حيّ لها؛ المسارات النشطة تستورد `utils.ledger`، و`REVIEW/DUPLICATE_MANIFEST.md` يصنفها legacy/unimported. لذلك لا تُبطل نتائج الاقتصاد الحالية، لكنها **دين تقني مفتوح** يجب أرشفته أو حذفه في تنظيف مستقل مع فحص استيراد، حتى لا يُستورد تنفيذ مالي خاطئ مستقبلًا.

---

## 8. G + I — أحداث الفوز والمجدول

### الأحداث: ذرّية للفائز، وغير ذرّية للتسليم non-XP

- `cogs/events.py:124-166` يجعل فحص التكرار والسعة والإدخال وطابور XP ذرّيين.
- بعد ذلك يُستدعى `give_reward()` في `174-189`.
- Probe جعل `give_reward()` يرفع استثناء:

```text
AFTER_EXCEPTION_WINNERS [(100,)]
AFTER_EXCEPTION_WALLET None
RETRY_REPLY 'You already claimed this reward.'
REWARD_ENGINE_CALLS 1
```

الفائز بقي committedًا والمكافأة لم تُدفع، والمحاولة الثانية لا تستدعي المحرك. `idempotency_key` وحده لا يحوّل الاستثناء إلى دين قابل للاستعادة. الترتيب موجود في Base أيضًا، لكن G لا تُغلق.

### المجدول: at-most-once مقصود مع نوافذ فقدان

- `_claim_due()` يقدّم الموعد أو يعطّل الصف قبل `_fire()`.
- crash بعد claim يترك `enabled=0`، الموعد القديم، `last_sent` مسجلًا، وصفر محاولات إرسال.
- HTTP 500/النتيجة الملتبسة تُبقي claim لتجنب التكرار.
- `_restore_after_failure()` لا تحفظ إلغاءً متزامنًا: probe أظهر `enabled=0` بعد الإلغاء ثم أعادته إلى `1` مع الموعد القديم.

التصميم مقصود ليضمن at-most-once، لكنه ليس exactly-once. يجب اعتماد مخاطر الفقدان صراحة أو إضافة outbox/recovery يحافظ على الإلغاء.

---

## 9. H — تذاكر الدعم وfail-closed

### المُغلق

- claim/delete يرفضان عندما يكون الدور المضبوط محذوفًا.
- نقاط Dashboard للمطالبة/النقل/tag صارت admin.

### المفتوح

1. **Add Member:** `cogs/tickets.py:118-130` إذا كان `support_role_id` مضبوطًا لكن الدور محذوفًا، فإن الشرط `if staff_role and ...` لا يرفض، وتُعاد رسالة `/ticket_add` العادية. Probe أعاد الرسالة نفسها. هذا fail-open في الواجهة؛ لكن أمر `/ticket_add` نفسه لديه فحص Discord `manage_channels`، لذلك لم يُثبت تجاوز مباشر لإضافة عضو.
2. **Claim race:** استدعاء callback المكافئ لزر Claim فعليًا لمستخدمين 100 و200 أعاد نجاحًا لكليهما، وكانت القيمة النهائية `claimed_by=200`. لا يوجد شرط `claimed_by IS NULL` أو شرط status ذرّي.
3. **Creation race:** مع `max_per_user=1`، استدعاءان متزامنان أنشأا `#1001` و`#1002` وأدخلا صفين `open`. الفحص قبل إنشاء القناة والإدخال خارج معاملة.

هذه السلوكيات سابقة للجزء الأكبر من الحزمة، لكنها تمنع اعتبار H مغلقًا.

---

## 10. J — وقت التشغيل وDocker وSQLite

### Gunicorn: ناجح محليًا

- `requirements.txt` يثبّت `gunicorn==23.0.0`.
- `start.sh` يشغّل worker واحد `gthread` بأربعة threads وtimeout 120 وgraceful timeout 30.
- `/healthz` أعاد 200، `/health` المجهول حوَّل إلى `/login`، و20/20 فحص صحة متزامن نجح.
- تعطيل Flask development server يمنع تشغيلًا غير مقصود.

### Docker: غير متحقق

- `Dockerfile` يضيف UID/GID 10001 و`HEALTHCHECK` على `/healthz`.
- لا توجد أدوات بناء أو تشغيل حاويات؛ الصورة لم تُبنَ.
- لم يُثبت أن volume الموجود قابل للكتابة لـ10001، ولا سلوك الإشارات أو الصحة داخل الحاوية.

### SQLite: تحقق جزئي

- WAL إعداد persistent ويُطبَّق في `database.py:354` و`utils/startup_barrier.py:29`.
- `busy_timeout` per-connection؛ آخر مسح وجد **792** موقع اتصال في `main.py/database.py/cogs/utils/dashboard`، منها **21** ذكر صريح لـ`busy_timeout`.
- كثير من الاتصالات يعتمد على sqlite3 default five-second timeout، لا على إعداد مركزي.
- لم يُختبر السلوك تحت حمل إنتاجي أو مع volume بطيء؛ لا يمكن استنتاج أن خمس ثوانٍ كافية لكل العمليات.

---

## 11. K — النسخ الاحتياطي والاستعادة

### المُغلق

- SQLite online backup مع `PRAGMA integrity_check` لكل نسخة أساسية.
- النسخة الثانوية تُتحقق أيضًا وتُحذف عند الفشل.
- retention سبع نسخ.
- Restore يتحقق من المصدر والنسخة المؤقتة قبل الاستبدال، ويشترط `confirm_stopped`.
- Backup suite: **5/5**.
- `/api/backups/trigger` محمي بـ`LEVEL_OWNER` و`require_bot_owner_api`.

### الخطر المفتوح

`utils/backup_restore.py:64-71` يحذف `dest-wal` و`dest-shm` قبل `os.replace()`. إذا فشل الاستبدال أو ماتت العملية بعد الحذف، تفقد الوجهة حالة WAL اللازمة لاستعادة آخر commit.

Probe بفشل `os.replace()` المصطنع ثم خروج مفاجئ للعملية الفرعية أعاد:

```text
WAL_BEFORE True True
RESTORE_EXCEPTION forced replace failure
WAL_AFTER_FAILED_REPLACE False False
DESTINATION_REOPEN_ERROR disk I/O error
```

وعند إعادة الفتح في عملية لاحقة: `no such table: t`. إذن K ليست مغلقة رغم نجاح اختبارات المسار السعيد. يجب نقل إزالة WAL/SHM إلى تسلسل آمن بعد نجاح الاستبدال أو استخدام استعادة rename/backup لا تتلف الوجهة عند الفشل.

---

## 12. L — الاختبارات وGitHub والإنتاج والحكم النهائي

### Sweep المستقل

- **124 total / 118 passed / 6 failed**.
- المجموعات الست:
  1. `test_action_menus_e2e_browser`
  2. `test_leveling_voice_hard_blocks`
  3. `test_phase1_prestige`
  4. `test_phase2_backend`
  5. `test_prestige_rank_and_item_identity`
  6. `test_vi_lifecycle`

بعد توفير Chromium وإعادة تشغيل المتصفح وحده:

- Base: نجاح جميع خطوات E2E الـ12.
- Current الأصلي: فشل 403 بسبب fixture التثبيت/التزامن.
- Current مع fixture مراجعة فقط: نجاح جميع الخطوات الـ12 و12 طلب mutation بـCSRF و`X-Guild-ID`.

لذلك Browser لم يعد "baseline failure بسبب غياب Chromium"؛ إنه **انحدار fixture حالي** مع بديل Review-only ناجح. بقية المجموعات الخمس تطابق Base؛ voice يحتاج قرار عقد مستقل، وVI حساس لتغيير `updated_at` عبر حدّ الثانية.

### GitHub والإنتاج

- لا PR للفرع، ولا Remote Head، ولا check-runs على SHA الأساس.
- أحدث deployment للـBase SHA هو `8395543732` في `cooperative-learning / production`، وحالته النهائية `success` عند `2026-12-09T00:24:18Z`.
- هذا النجاح يخص `03fd9c2…` فقط، ولا يثبت نشر التغييرات غير الملتزمة أو صحتها.
- branch protection API أعاد 403؛ لا يمكن تأكيد required checks.
- لا دليل على heartbeat أو صلاحيات أو سلامة بيانات الإنتاج لهذه الحزمة.

### شروط رفع الحجب

1. إنشاء PR من الفرع الحالي وتثبيت Remote Head وbase SHA.
2. تشغيل CI المطلوب والتأكد من عدم وجود تعارضات.
3. إصلاح أو اعتماد صريح لـB/D/E/G/H/I/K.
4. تحديث fixture المتصفح داخل المستودع.
5. بناء Docker وتشغيله مع volume حقيقي وUID/GID 10001.
6. تحقق إنتاجي بعد النشر مع rollback plan.

### الأدلة والتسليم

- Patch: `REVIEW/artifacts/nilive-final-review.diff`.
- البصمة: `REVIEW/artifacts/nilive-final-review.diff.sha256`.
- البيانات الآلية: `REVIEW/artifacts/nilive-final-review-artifact.json`.
- حزمة الأدلة: `REVIEW/artifacts/nilive-final-review-evidence.zip`.
- التقرير: `REVIEW/NILIVE_FINAL_PRE_MERGE_REVIEW_2026-12-09.md`.

**الحكم النهائي الحالي: BLOCKED — INSUFFICIENT VERIFICATION.**
