# تقرير PR #191 (Akuroii/Nilive-Bot)

- Base (main): `403a95cdd693f88371cf858b5fe63d8253b49f90`
- رأس PR على GitHub: `daa212b064bba243ce71088caf8fa4624c3317e9`
- HEAD النهائي: `83d34b5f5b32a64b7739128d1a9f1f612824a8d1` (محلي، **غير مرفوع**)
- لا merge ولا deploy ولا تغيير على Railway أو قاعدة الإنتاج أو الـ schema.

## التطبيق
على الفرع `arena/58bc3d2b-nilive-bot` عند `daa212b`:

    git am pr191-final-update-daa212b.patch

البديل من `main` عند `403a95c`: `git am patches/pr191-full-from-403a95c.patch`.
اختر واحدًا فقط. `git am` يعيد إنشاء الـ commits، فقد يختلف SHA؛ قارن الشجرة لا الـ SHA.
ملف `pr191-download-hardening.patch` السابق مشمول هنا، فلا تطبقه.

`files/` تحتوي النسخة النهائية من الملفات الـ11 التي يغيرها PR مقارنة بـ main.

## التغييرات فوق daa212b
1. `download_backup()`: مجلد مؤقت خاص لكل تنزيل، إعادة فحص الوجهة، وعدم الكتابة فوق ملف موجود بدون `--force`.
2. `journal.tmp` (مؤكد بإعادة الإنتاج): كان يتبع symlink ويكتب فوق الـ live DB.
3. `--force` (مؤكد): كان الملف السابق يضيع إذا فشل `integrity_check`. الفحص الآن قبل التثبيت.
4. `-journal` قديم في restore (مؤكد): 195 من 200 صف قديم اختلطت بالقاعدة المستعادة و`integrity_check` أعطى ok. يُنقل الآن مع القاعدة القديمة.
5. `-wal` قديم في download (مؤكد): طغى على محتوى النسخة المنزلة. يُرفض التنزيل الآن (وكذلك `-journal`) ولا يُحذف أي ملف.
6. restore بدون `--force`: وجهة أُنشئت أثناء العملية لم تعد تُستبدل.

## تغييرات في السلوك
- download يرفض وجهة بجانبها `-wal` أو `-journal` غير فارغ.
- download بدون `--force` يحتاج نظام ملفات يدعم hard links.
- restore ينقل `-journal` أيضًا.

## الاختبارات (نسخة نظيفة، بعد تطبيق الـ patch، moto محلي)
| الملف | النتيجة |
|---|---|
| scripts/test_backup_remote.py | 37 passed |
| scripts/test_backup_remote_hardening.py | 32 passed |
| scripts/test_backup_dashboard_api.py | 4 passed |
| scripts/test_backup_restore_verification.py | 3 passed |
| scripts/test_blocker_remediation_2026-12-09.py | 18 passed |
| tests/test_background_task_lifecycle.py (سكربت) | 36/36 checks |

- لا فشل في هذه الملفات. تحذير واحد لكل ملف pytest.
- السكربت الأخير يعطي "0 collected" تحت pytest، لذلك شُغّل بـ python.
- اختبارات النقاط 2 و3 و4 و5 و6 فشلت قبل الإصلاح ونجحت بعده.
- لم تُشغّل بقية اختبارات المشروع. لم أجد مجلد `.github` (لا CI).

## مخاطر متبقية
- TOCTOU بين آخر فحص والتثبيت؛ وفي restore بدون `--force` النافذة نفسها قائمة.
- لا lock للـ restore: عمليتان على نفس الوجهة قد تتداخلان. شغّل واحدة فقط.
- من قراءة الكود، بلا إعادة إنتاج: محتوى restore journal موثوق به كما هو، و`rollback_dir` المذكور فيه يُمرر إلى `rmtree`. من يملك الكتابة في مجلد الوجهة قد يستغل ذلك. لم أعدله.
- قتل العملية قد يترك ملفات `.nilive-*`.
- لم يُختبر على Railway volume ولا bucket حقيقي ولا Windows.
- المراجعة ذاتية (نفس من كتب الإصلاحات)، وتركزت على مسارات Backup/Restore. ليست تدقيقًا أمنيًا مستقلًا لكامل PR.
