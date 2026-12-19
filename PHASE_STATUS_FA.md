# وضعیت اجرای فازهای معماری Book2SFT

تاریخ بررسی: ۲۰۲۶-۱۲-۱۹. این گزارش وضعیت پرامپت اولیه را با کد و شاهدهای موجود تطبیق می‌دهد. درخواست بعدی کاربر، جایگزینی تماس HTTP با OCR/Chunker/SFT بیرونی با اجرای کد آن‌ها در workerهای مستقل بود؛ بنابراین قرارداد آن سه سرویس در معماری فعلی تاریخی است. اتصال LLM در این بررسی انجام نشد.

| فاز پرامپت اولیه | وضعیت | شاهد انجام‌شده | شرط باز |
| --- | --- | --- | --- |
| ۰ — baseline | ناقص | golden در `tools/golden/baseline.json`، تست‌ها و تگ `baseline-pre-refactor`؛ فهرست اولیه در `INVENTORY.md` | موجودی استقرار واقعی و cron/systemd، سناریوهای زیرساختیِ skip شده |
| ۱ — contracts و جداسازی | ناقص | `packages/contracts/envelope.py`، workerهای مستقل، تست قرارداد و ساختار `services/` | کد عملیات همچنان در `backend/ops/` و image سرویس `ops-api` از آن استفاده می‌کند؛ شرط «هر سرویس فقط contracts را import کند» برای کل سامانه ثابت نشده؛ انتقال کامل با رفتار برابر اثبات نشده |
| ۲ — Docker و env | بخش عمدهٔ محلی انجام‌شده | Dockerfile و env نمونه برای سرویس‌ها، Compose و build محلی در `reports/migration/ci-local-build.txt`، بوت پایگاه خالی در `reports/migration/empty-db-migration.txt`، بازیابی استک در `reports/migration/recovered-stack-local.txt` و بررسی env در imageهای محلی در `reports/migration/image-env-audit.txt` | golden روی استقرار واقعی، ممیزی کامل لایه‌های image و تنظیمات امن production |
| ۳ — RabbitMQ و Tracker | پیاده‌سازی محلی؛ معیار خروج ناقص | topology صف و DLQ در `services/tracker/src/tracker/rabbit.py`، relay، claim، fence، fan-in و sweeper؛ مسیر مصنوعی PDF تا Publish در `reports/migration/pdf-to-publish-live.txt`؛ ledger و اجرای تکراری migration در `reports/migration/tracker-ledger-live.txt` | مقایسهٔ سایهٔ حداقل سه کتاب واقعی با موتور قبلی |
| ۴ — cutover به RabbitMQ | ناقص | مالک job در `OPS_ENGINE`، ده job مصنوعی در `reports/migration/ten-pdf-jobs-live.txt`، retry و pause/resume محلی | ده کتاب واقعی با مدل تنظیم‌شده، تست بار هم‌شرایط، سناریوهای قطعی و تأیید نبود job دو‌مالک |
| ۵ — حذف Temporal | انجام‌نشده | مسیر Temporal هنوز در `backend/ops/` و Compose قدیمی موجود است | drain و تطبیق jobهای فعال، سپس حذف ایمن و regression |
| ۶ — بازنشستگی legacy | انجام‌نشده | Web Edge به operations API سازگار proxy می‌کند؛ مسیر قدیمی در repo باقی است | موجودی استقرار، drain، تطبیق تعداد و checksum تاریخچه، اثبات یک نقطهٔ ورود |
| ۷ — سخت‌گیری نهایی | ناقص | CI آفلاین در `.github/workflows/ci.yml`، drill متادیتا در `reports/migration/backup-restore-live.txt`، بازگردانی object آزمایشی در `reports/migration/minio-restore-drill.txt` و ماندگاری پیام پس از restart در `reports/migration/rabbit-restart-drill.txt` | اجرای CI راه‌دور، chaos در job فعال، بازگردانی کل object store، retention واقعی پس از dry-run، runbook نهایی |

در این بررسی، مجموعهٔ محلی `64 passed, 1 skipped` بود و `python -m tools.golden.capture` با baseline برابر شد؛ خروجی هر دو در `reports/migration/phase-status-local.txt` ثبت شده است. این شواهد فقط سلامت محلی کد را نشان می‌دهند. معیار «Definition of Done» هنوز برقرار نیست و هیچ cutover یا پاک‌سازی دادهٔ واقعی انجام نشده است.

برای ادامهٔ آزمون واقعی، ابتدا مقادیر LLM را در فایل‌های ignored زیر `deploy/env/` قرار دهید. `python -m tools.migration.live_llm_e2e` پیکربندی را بدون تماس شبکه بررسی می‌کند. سپس با `--pdf` یک کتاب و بعد ده PDF متفاوت اجرا می‌شوند. نتیجهٔ آن‌ها، مقایسهٔ سایه و drain باید قبل از حذف Temporal/legacy ثبت شود. جزئیات مانع‌ها در `BLOCKERS.md` و شاهدهای جزءبه‌جزء در `CHECKLIST.md` است.
