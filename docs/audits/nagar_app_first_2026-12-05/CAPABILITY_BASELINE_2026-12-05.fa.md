> **پیش‌نویس بازبینی‌نشده:** نسخهٔ مبنای قبلی؛ فقط برای حفظ سابقه. پیوندهای نسبی برای مکان جدید تنظیم شده‌اند.

# خط مبنای قابلیت‌های NEXUS و NAGAR One — مرحلهٔ اول

**نوع سند:** گزارش تاریخ‌دار؛ نه مستند زنده و نه مجوز انتشار محصول  
**تاریخ بررسی:** ۲۰۲۶-۱۲-۰۵ (UTC)  
**مبنای کد بررسی‌شده:** `3c7c85474a76cd31adf1dd371da4ca05feb7465f`، نسخهٔ اعلام‌شده `3.13.0`  
**شاخهٔ بررسی:** `arena/94b89642-nexus-ai-agent`  
**دامنه:** قابلیت‌های اصلی محصول در سطح خانواده و مسیرهای عملیاتی مهم، نه تأیید تک‌تک فرمان‌ها، ارائه‌دهندگان، عملیات رسانه‌ای یا محیط‌های استقرار.

## ۱. خلاصه برای مالک محصول

NEXUS یک مخزن بزرگ پایتونی با کانال تلگرام، CLI، API و مسیرهای Studio است. در این مبنا، بخش‌های قابل‌توجهی از زیرساخت، رابط و تست وجود دارد، ولی وجود کد یا تست به‌تنهایی به معنی کارکرد تأییدشده برای همهٔ کاربران و ارائه‌دهندگان نیست. مسیر Studio شامل دو رابط متفاوت `/studio/` و `/studio/app` است؛ نباید قابلیت یک رابط را به دیگری نسبت داد. مسیرهای مدل ابری، رسانه و ذخیره‌سازی نیز به تنظیمات و سرویس‌های مربوط وابسته‌اند.

**نتیجهٔ تصمیم‌گیری:** این سند خط مبنای قابل پیگیری برای اولویت‌گذاری است، نه ادعای «محصول آمادهٔ تولید برای همهٔ کاربردها». سه محور نیازمند توجه ویژه عبارت‌اند از: بازیابی فایل‌های مسیر `UnifiedCloudStorage`، مرز خروج اطلاعات در مسیرهای قدیمی هوش مصنوعی، و آزمون بازیابی تولیدی PostgreSQL. جزئیات و محدودیت هر یافته در بخش ۵ است.

## ۲. روش، واژگان و سطح شواهد

وضعیت هر ردیف به **دامنه‌ای که در همان ردیف نوشته شده** مربوط است:

- **موجود/دارای محدودیت:** پیاده‌سازی یا اتصال در مبنای کد مشاهده شده است؛ محدودیت و وابستگی همان ردیف باید رعایت شود. این وضعیت ادعای موفقیت اجرای جدید نیست.
- **نیازمند آزمون:** کد، مسیر یا شواهد تاریخی وجود دارد، اما کارکرد مورد ادعا در این بررسی با محیط واقعی اثبات نشده است.
- **معوق/طرح:** طبق شواهد ذکرشده، قابلیت در آن سطح پیاده یا در دسترس نیست، یا هنوز موضوع طراحی/تصمیم است. به سایر رابط‌ها تعمیم ندهید.
- **خارج از دامنه:** این فهرست در سطح خانواده‌ها است. نبودن یک قابلیت خاص در جدول دلیل نبود آن نیست؛ و درج یک خانواده تأیید تمام زیرقابلیت‌های آن نیست.

برای هر ردیف، مسیرهای کد و تست موجود ذکر شده‌اند. **نام یک فایل تست یعنی وجود محل آزمون؛ نتیجهٔ اجرای همان تست در این جلسه نیست.** در این جلسه تست پایتونی محلی یا اتصال زنده به Telegram، LLM، cloud یا PostgreSQL اجرا نشد. نصب وابستگی و تغییر کد محصول انجام نشد.

### شواهد CI دقیقاً مربوط به مبنا

در بررسی GitHub در تاریخ این گزارش، اجرای [CI مربوط به commit مبنا](https://github.com/bot523h/nexus-ai-agent/actions/runs/47373609688) با `head_sha=3c7c85474a76cd31adf1dd371da4ca05feb7465f`، رویداد `push` و نتیجهٔ `success` ثبت شده بود. چک‌های `test (pytest -m "not slow")`، `lint`، `migrate-postgres`، ماتریس Python 3.10/3.11/3.12 و extraها در پاسخ API موفق گزارش شدند. یک چک `merge-base-guard` به‌صورت `skipped` گزارش شد. این یک **نتیجهٔ تاریخی CI برای commit مبنا** است، نه اجرای جدید محلی، تأیید همهٔ ارائه‌دهندگان واقعی، تأیید تست‌های slow یا اثبات بازیابی production-like.

بازبینی با `gh api repos/bot523h/nexus-ai-agent/commits/3c7c85474a76cd31adf1dd371da4ca05feb7465f/check-runs` و `gh api repos/bot523h/nexus-ai-agent/actions/runs/47373609688` قابل تکرار است؛ وضعیت GitHub ممکن است بعداً تغییر کند یا در دسترس نباشد.

## ۳. ماتریس قابلیت‌های اصلی

### ۳.۱. سطح محصول، کانال و هوش مصنوعی

| قابلیت و دامنه | وضعیت | شاهد کد / آزمون موجود | محدودیت یا شرط برای ادعای قوی‌تر |
|---|---|---|---|
| CLI و ورود عملیاتی | موجود/دارای محدودیت | [cli.py](../../../src/nexus_ai_agent/cli.py)، [pyproject.toml](../../../pyproject.toml) | نصب بسته و تنظیمات لازم‌اند؛ وجود دستور تضمین موفقیت تمام زیرمسیرها نیست. |
| Bot تلگرام، ثبت فرمان‌ها | موجود/دارای محدودیت | [bot/app.py](../../../src/nexus_ai_agent/bot/app.py)، [bot/handlers.py](../../../src/nexus_ai_agent/bot/handlers.py)، [test_surface_registration.py](../../../tests/unit/test_surface_registration.py) | ثبت handler اثبات اتصال زنده به Telegram یا کارکرد همهٔ فرمان‌ها نیست. |
| کنترل دسترسی اولیهٔ تلگرام | موجود/دارای محدودیت | [bot/access_guard.py](../../../src/nexus_ai_agent/bot/access_guard.py)، [test_access_guard.py](../../../tests/unit/test_access_guard.py) | ادعای امنیت سرتاسری یا امنیت استقرار بدون بررسی پیکربندی و دیگر سطوح معتبر نیست. |
| webhook و polling | موجود/دارای محدودیت | [bot/webhook.py](../../../src/nexus_ai_agent/bot/webhook.py)، [test_webhook_mode.py](../../../tests/unit/test_webhook_mode.py)، [koyeb.yaml](../../../koyeb.yaml) | دامنه، secret، TLS، آمادگی و پایگاه‌داده به استقرار وابسته‌اند؛ ارتباط زنده در این بررسی اجرا نشد. |
| `/ai`، `/ask`، `/code` و مسیر Gemini قدیمی | نیازمند آزمون | [bot/handlers.py](../../../src/nexus_ai_agent/bot/handlers.py)، [features/ai_chat.py](../../../src/nexus_ai_agent/features/ai_chat.py) | کلید و سرویس لازم است؛ خروج متن در مسیر بررسی‌شده به سیاست IBPC وصل نیست؛ بخش ۵.۲. |
| زنجیرهٔ مدل‌ها و fallback | موجود/دارای محدودیت | [llm/litellm_provider.py](../../../src/nexus_ai_agent/llm/litellm_provider.py)، [test_litellm_provider.py](../../../tests/unit/test_litellm_provider.py) | مدل و ارائه‌دهنده نیازمند تنظیم و دسترسی‌اند؛ fallback ساختگی معادل پاسخ مدل واقعی نیست. `strict_privacy` مساوی ممنوعیت همهٔ خروج‌های ابری نیست. |
| شخصیت‌ها و مسیردهی عامل | نیازمند آزمون | [agents](../../../src/nexus_ai_agent/agents)، [LLM_PROVIDERS.md](../../../docs/architecture/LLM_PROVIDERS.md) | سند ارائه‌دهندگان بیان می‌کند شخصیت‌های Gemma/Phi/Qwen در آن مسیر provider تزریق‌شده را به اشتراک می‌گذارند؛ نام شخصیت به‌تنهایی اثبات مدل مجزا نیست. |
| جست‌وجوی دانش محلی از CLI | موجود/دارای محدودیت | [knowledge_retrieval/service.py](../../../src/nexus_ai_agent/knowledge_retrieval/service.py)، [KNOWLEDGE_RETRIEVAL.md](../../../docs/architecture/KNOWLEDGE_RETRIEVAL.md)، [test_knowledge_retrieval_boundaries.py](../../../tests/architecture/test_knowledge_retrieval_boundaries.py) | سند V1 آن را operator-level و بدون API اختصاصی و ACL پروژه معرفی می‌کند؛ نتیجهٔ retrieval مجوز اجرا نیست. |
| مدیریت کانال، تبلیغ، moderation و gamification | نیازمند آزمون | [bot/surface](../../../src/nexus_ai_agent/bot/surface)، [test_surface_channel_management.py](../../../tests/unit/test_surface_channel_management.py)، [test_surface_ads.py](../../../tests/unit/test_surface_ads.py)، [test_surface_moderation.py](../../../tests/unit/test_surface_moderation.py) | چند خانوادهٔ متمایزند؛ دسترسی Telegram و تنظیم واقعی، موفقیت تمام عملیات را تعیین می‌کند. |
| بازی‌ها، ابزارها و یادآوری | نیازمند آزمون | [bot/feature_handlers.py](../../../src/nexus_ai_agent/bot/feature_handlers.py)، [test_reminder_system.py](../../../tests/unit/test_reminder_system.py) | برای هر بازی و رفتار restart باید سناریوی مستقل اجرا شود؛ این ردیف تنها وجود خانواده را ثبت می‌کند. |
| زبان‌ها و فارسی | نیازمند آزمون | [i18n](../../../src/nexus_ai_agent/i18n)، [test_i18n_parity.py](../../../tests/unit/test_i18n_parity.py) | وجود locale و تست parity کیفیت ترجمه، پوشش همهٔ متن‌ها یا تجربهٔ RTL را تضمین نمی‌کند. |
| TTS / STT | نیازمند آزمون | [features/speech.py](../../../src/nexus_ai_agent/features/speech.py)، [pyproject.toml](../../../pyproject.toml) | backend، بستهٔ اختیاری، مدل و شبکه بسته به مسیر لازم‌اند؛ هیچ ارائه‌دهنده یا صوت واقعی اینجا آزمایش نشد. |
| تولید تصویر `/image` و `/imagine` | نیازمند آزمون | [features/image_gen.py](../../../src/nexus_ai_agent/features/image_gen.py)، [creative/image_gen](../../../src/nexus_ai_agent/creative/image_gen)، [test_image_gen_adapters.py](../../../tests/unit/test_image_gen_adapters.py) | مسیرها متفاوت‌اند؛ دسترس‌پذیری، هزینه، شرایط ارائه‌دهنده و ارسال prompt به سرویس خارجی باید جداگانه بررسی شود. |

### ۳.۲. NAGAR Studio، ویدئو و داده

| قابلیت و دامنه | وضعیت | شاهد کد / آزمون موجود | محدودیت یا شرط برای ادعای قوی‌تر |
|---|---|---|---|
| پوستهٔ `/studio/` و نشست اپراتور | موجود/دارای محدودیت | [studio_web.py](../../../src/nexus_ai_agent/api/studio_web.py)، [studio_session.py](../../../src/nexus_ai_agent/api/studio_session.py)، [web/README.md](../../../src/nexus_ai_agent/web/README.md) | این پوسته با credential اپراتور کار می‌کند؛ به‌تنهایی معادل احراز هویت چندکاربره نیست. |
| `/studio/app`، گفت‌وگو و تأیید | موجود/دارای محدودیت | [studio_surface.py](../../../src/nexus_ai_agent/api/studio_surface.py)، [test_studio_surface.py](../../../tests/unit/test_studio_surface.py) | registry نشست این رابط in-memory و تک‌فرایندی است؛ restart و چند worker نیازمند طراحی دیگری‌اند. |
| هویت و membership | موجود/دارای محدودیت | [application/principal.py](../../../src/nexus_ai_agent/application/principal.py)، [storage/models.py](../../../src/nexus_ai_agent/storage/models.py)، [studio_ibpc.py](../../../src/nexus_ai_agent/api/studio_ibpc.py) | وجود مدل و route اثبات اعمال یکسان آن در همهٔ کانال‌ها یا تمام مسیرهای قدیمی نیست. |
| پروژه، revision و بستن artifact | موجود/دارای محدودیت | [project_state/store.py](../../../src/nexus_ai_agent/creative/project_state/store.py)، [test_durable_project_restart.py](../../../tests/integration/test_durable_project_restart.py)، [test_durable_project_revision_pinning.py](../../../tests/integration/test_durable_project_revision_pinning.py) | رفتار عملیاتی و recovery روی محیط مقصد باید جداگانه سنجیده شود. |
| Intent، policy و CommandBus | موجود/دارای محدودیت | [application/creative_intent.py](../../../src/nexus_ai_agent/application/creative_intent.py)، [creative/studio/bus.py](../../../src/nexus_ai_agent/creative/studio/bus.py)، [NAGAR_ONE_TRUTH_MATRIX.md](../../../docs/engineering/NAGAR_ONE_TRUTH_MATRIX.md) | Intent تایپ‌شده به معنی مجوز نیست. در ماتریس موجود، دامنهٔ یک مسیر intent به trim محدود شده است. |
| صف، مالکیت و بازیابی job | موجود/دارای محدودیت | [in_process_job_queue.py](../../../src/nexus_ai_agent/adapters/in_process_job_queue.py)، [test_queue_ownership_processes.py](../../../tests/integration/test_queue_ownership_processes.py)، [test_job_queue_heartbeat.py](../../../tests/integration/test_job_queue_heartbeat.py) | پایداری و fencing به معماری و محل storage بستگی دارد؛ چند میزبان مستقل را بدون شواهد جدید تأیید نمی‌کنیم. |
| storyboard و رندر | موجود/دارای محدودیت | [storyboard_render.py](../../../src/nexus_ai_agent/creative/storyboard_render.py)، [storyboard_compiler](../../../src/nexus_ai_agent/creative/storyboard_compiler)، [test_nagar_one_vertical_slice.py](../../../tests/e2e/test_nagar_one_vertical_slice.py) | FFmpeg/ffprobe و محیط مناسب لازم است؛ همهٔ عملیات و خروجی‌های خلاق در این بررسی تست نشدند. |
| slideshow و پرکردن اختیاری با تصویر | نیازمند آزمون | [creative/slideshow](../../../src/nexus_ai_agent/creative/slideshow)، [test_bot_slideshow_flow.py](../../../tests/integration/test_bot_slideshow_flow.py)، [README.md](../../../README.md) | رندر، فایل ورودی، FFmpeg و در صورت fill ارائه‌دهنده و رضایت لازم‌اند؛ تست زنده انجام نشد. |
| دانلود artifact از backend | موجود/دارای محدودیت | [api/studio.py](../../../src/nexus_ai_agent/api/studio.py)، [artifact_download.py](../../../src/nexus_ai_agent/creative/artifact_download.py)، [test_studio_artifact_download.py](../../../tests/integration/test_studio_artifact_download.py) | route و کنترل‌های آن با دکمه یا گردش دانلود در پوستهٔ `/studio/` یکسان نیستند. |
| فهرست job، کتابخانهٔ asset و دکمهٔ دانلود در پوستهٔ `/studio/` | معوق/طرح، فقط در این پوسته | [web/README.md](../../../src/nexus_ai_agent/web/README.md)، [studio_web.py](../../../src/nexus_ai_agent/api/studio_web.py) | این حکم وجود مدل/کتابخانهٔ asset یا route دانلود در backend را نفی نمی‌کند. |
| ویرایشگر رسانه‌ای غنی و کامل | معوق/طرح | [NAGAR_ONE_TRUTH_MATRIX.md](../../../docs/engineering/NAGAR_ONE_TRUTH_MATRIX.md) | مسیرهای عملیاتی و رابط‌های اولیه وجود دارند؛ این سند آن‌ها را یک ویرایشگر کامل حرفه‌ای نمی‌نامد. |
| provenance و passport | موجود/دارای محدودیت | [provenance/graph.py](../../../src/nexus_ai_agent/provenance/graph.py)، [provenance/passport.py](../../../src/nexus_ai_agent/provenance/passport.py)، [test_provenance_passport_e2e.py](../../../tests/integration/test_provenance_passport_e2e.py) | اتصال هر نوع job و اعتبار اثر باید در مسیر مربوط اثبات شود؛ وجود passport ضمانت کیفیت محتوای خلاق نیست. |
| session، approval و consent در IBPC | موجود/دارای محدودیت | [nagar/ibpc/session.py](../../../src/nexus_ai_agent/nagar/ibpc/session.py)، [approval.py](../../../src/nexus_ai_agent/nagar/ibpc/approval.py)، [privacy.py](../../../src/nexus_ai_agent/nagar/ibpc/privacy.py)، [test_wave3_ibpc_durability.py](../../../tests/unit/test_wave3_ibpc_durability.py) | پایداری SQLite در این مسیر به معنای داشتن یک authority مشترک در فایل‌های مستقل یا محافظت خودکار همهٔ مسیرهای قدیمی نیست. |
| پک‌ها و فعال‌سازی | موجود/دارای محدودیت | [creative/packs](../../../src/nexus_ai_agent/creative/packs)، [test_pack_manifest_verify.py](../../../tests/unit/test_pack_manifest_verify.py)، [NAGAR_ONE_TRUTH_MATRIX.md](../../../docs/engineering/NAGAR_ONE_TRUTH_MATRIX.md) | وجود کتابخانه و trust plane به معنی فعال‌سازی تمام پک‌ها در تمام مسیرهای زنده نیست. |
| داده و مهاجرت | موجود/دارای محدودیت | [migrations/versions](../../../migrations/versions)، [test_migrations.py](../../../tests/unit/test_migrations.py)، [DATA_AND_STORAGE.md](../../../docs/architecture/DATA_AND_STORAGE.md) | CI مبنا `migrate-postgres` را موفق ثبت کرده، اما مهاجرت و نسخهٔ دیتابیس یک استقرار خاص جداگانه باید بررسی شود. |
| ذخیره‌سازی ابری تجمیعی | نیازمند آزمون؛ ریسک بازیابی | [unified_cloud.py](../../../src/nexus_ai_agent/storage/unified_cloud.py)، [test_unified_cloud.py](../../../tests/unit/test_unified_cloud.py) | Internxt در کد upload دارد اما download/list آن پشتیبانی نشده؛ انتخاب بر اساس ظرفیت در تابع انتخاب مشاهده نشد. بخش ۵.۱. |
| Personal Cloud Vault | موجود/دارای محدودیت | [byos_drivers.py](../../../src/nexus_ai_agent/storage/personal_cloud_vault/byos_drivers.py)، [tests/storage/personal_cloud_vault](../../../tests/storage/personal_cloud_vault) | این زیرسیستم را با `UnifiedCloudStorage` یکی نگیرید؛ provider واقعی، کلید و recovery باید روی استقرار موردنظر آزموده شوند. |
| بکاپ و disaster recovery | نیازمند آزمون در تولید | [maintenance/restore.py](../../../src/nexus_ai_agent/maintenance/restore.py)، [maintenance/ci_selftest.py](../../../src/nexus_ai_agent/maintenance/ci_selftest.py)، [NAGAR_ONE_TRUTH_MATRIX.md](../../../docs/engineering/NAGAR_ONE_TRUTH_MATRIX.md) | شواهد محلی SQLite و مهاجرت PostgreSQL جای تمرین backup→restore واقعی PostgreSQL و object storage را نمی‌گیرند. |
| health، readiness و dashboard | موجود/دارای محدودیت | [api/app.py](../../../src/nexus_ai_agent/api/app.py)، [api/dashboard.py](../../../src/nexus_ai_agent/api/dashboard.py)، [test_dashboard_api.py](../../../tests/unit/test_dashboard_api.py) | liveness، readiness و سلامت داده معنای متفاوت دارند؛ سلامت تولید در این بررسی مشاهده نشد. |

## ۴. عملیات رسانه‌ای: اعداد و معنای آن‌ها

[OPERATION_TRUTH.json](../../../OPERATION_TRUTH.json) یک snapshot تولیدشده در `2026-12-04T00:47:09Z` با `generated.source_revision=4f9fc719a28b067ad4a6b1f8ad0847581eaa4e30` را حمل می‌کند. این revision با commit مبنای گزارش یکی نیست؛ مقادیر زیر **خواندن فایل committed** هستند، نه نتیجهٔ محاسبهٔ تازه. در CI مبنا تست و گیت‌های مرتبط موجودند، ولی در این جلسه دستور `python -m nexus_ai_agent.nagar --check` اجرا نشد.

| سنجهٔ فایل snapshot | مقدار | تعبیر محدود |
|---|---:|---|
| مجموعهٔ یکتای عملیات | ۱۱۴ | اتحاد عملیات مورد تعریف projection، نه همهٔ قابلیت‌های پروژه |
| product catalog / runtime registry | ۷۰ / ۹۴ | به‌ترتیب تعریف محصول و ثبت runtime؛ این‌ها یک مجموعه نیستند |
| خارج از registry از catalog | ۲۰ | در projection فایل ثبت‌شده؛ نه ادعای نبود هر قابلیت مشابه با نام متفاوت |
| سطح قابل دسترس در projection | ۱۲ | معیار سطح projection است؛ نه تعداد کل endpointها یا فرمان‌های پروژه |
| L0 / L1 / L2 / L3 / L4 | ۲۰ / ۸۲ / ۰ / ۱۲ / ۰ | بر اساس نردبان همان فایل؛ صفر L4 نشان نبود منبع production-like مطابق قانون آن است، نه اثبات نبود هر اجرای واقعی |
| artifact برابر `PROVEN` / proof برابر `PROVEN` | ۱۵ / ۸۸ | دو معیار مستقل؛ شواهد test-probe یا artifact الزاماً اثبات تولید برای همهٔ عملیات نیستند. |

اعداد [RECONCILIATION.json](../../../RECONCILIATION.json) و [OPERATION_MATRIX.json](../../../OPERATION_MATRIX.json) دربارهٔ surface به ۹ اشاره می‌کنند، در حالی که `OPERATION_TRUTH.json` عدد ۱۲ را نشان می‌دهد. بدون بازتولید و تطبیق دامنه و تاریخ، این سند آن‌ها را یک آمار هم‌ارز نمی‌نامد یا دستی اصلاح نمی‌کند. عدد زنده را باید از projection و گیت آن روی commit موردنظر به‌دست آورد.

بازتولید شمارش **فایل committed** بدون نصب پروژه:

```bash
python - <<'PY'
import collections, json
p = json.load(open('OPERATION_TRUTH.json', encoding='utf-8'))
print('generated:', p['generated']['source_revision'], p['generated']['generated_at'])
print('reconciliation:', p['reconciliation'])
print('maturity:', dict(collections.Counter(x['maturity']['token'] for x in p['operations'])))
for field in ('registry', 'surface', 'execution', 'artifact', 'proof'):
    print(field, dict(collections.Counter(x['pipeline'][field] for x in p['operations'])))
PY
```

## ۵. یافته‌ها و اقدام بعدی پیشنهادی

### ۵.۱. P0 — بازیابی‌پذیری در مسیر cloud تجمیعی

- **مشاهدهٔ کد:** `_InternxtProvider.upload` درخواست upload می‌فرستد؛ `download` و `list_files` خطای `ProviderUnavailable` می‌دهند. سازندهٔ `UnifiedCloudStorage` با token، Internxt را به providerها اضافه می‌کند؛ `upload_file` با انتخاب گردشی و fallback می‌تواند آن را انتخاب کند. همچنین `_select_provider(size_bytes)` در بدنهٔ بررسی‌شده اندازه را در تصمیم مصرف نمی‌کند؛ `verified_free_gb` نیز ظرفیت تأییدشده را صفر گزارش می‌کند. شاهد: [unified_cloud.py](../../../src/nexus_ai_agent/storage/unified_cloud.py).
- **ریسک مشروط:** اگر ارائه‌دهنده انتخاب و upload واقعاً موفق شود، بازیابی از طریق همین adapter پشتیبانی نشده است. این بررسی به Internxt متصل نشد، پس موفقیت واقعی API ادعا نمی‌شود. این یافته به Personal Cloud Vault تعمیم داده نمی‌شود.
- **اقدام بعدی:** تا اثبات round-trip و صحت bytes، Internxt را برای دادهٔ مهم در مسیر تجمیعی انتخاب نکنید. پیش از تغییر کد، تست منفی و مثبت، سناریوی fallback و سیاست سازگاری داده‌های موجود طراحی و با مالک مسیر هماهنگ شود.

### ۵.۲. P0 — مرز egress برای مسیر قدیمی `/ai`

- **مشاهده:** `ai_cmd` در [bot/handlers.py](../../../src/nexus_ai_agent/bot/handlers.py) در مسیر مشاهده‌شده `gemini_engine.chat(...)` را مستقیماً فراخوانی می‌کند؛ [SEC4_EGRESS_GATE_DESIGN.md](../../../docs/architecture/SEC4_EGRESS_GATE_DESIGN.md) این فاصله را برای سیاست IBPC ثبت کرده و خود را DESIGN ONLY معرفی می‌کند. `llm_strict_privacy` در [litellm_provider.py](../../../src/nexus_ai_agent/llm/litellm_provider.py) حذف انتخابی OpenRouter رایگان را پیاده می‌کند، نه ممنوعیت همهٔ ترافیک ابری.
- **مرز ادعا:** این مشاهده اثبات نمی‌کند هیچ رضایت یا کنترل دیگری در هیچ جای پروژه وجود ندارد؛ می‌گوید نباید تمام مسیرهای قدیمی را مشمول یک gate سراسری IBPC فرض کرد. هیچ درخواست شبکه‌ای اجرا نشد.
- **اقدام بعدی:** تصمیم مالک دربارهٔ سیاست خروج، دامنه و لغو رضایت و authority طبق سند SEC-4؛ سپس طراحی و آزمون بدون افزودن gate موازی و متناقض. تا آن زمان، در استقرار حساس دربارهٔ خروج محتوا و کلیدهای فعال تصمیم آگاهانه بگیرید.

### ۵.۳. P1 — بازیابی تولیدی PostgreSQL اثبات نشده در این بررسی

[ci_selftest.py](../../../src/nexus_ai_agent/maintenance/ci_selftest.py) برای self-test محلی `production_postgres_dr_verified` را `False` گزارش می‌کند؛ [NAGAR_ONE_TRUTH_MATRIX.md](../../../docs/engineering/NAGAR_ONE_TRUTH_MATRIX.md) نیز تمرین PostgreSQL + B2/R2 را یک گپ ثبت کرده است. موفقیت CI مهاجرت PostgreSQL اثبات restore backup نیست. پیشنهاد: drill کنترل‌شده روی محیط ایزولهٔ مشابه تولید، بررسی محتوا و سازگاری، ثبت RPO/RTO مشاهده‌شده و تمرین rollback؛ بدون دست‌زدن به دادهٔ واقعی بدون مجوز صریح.

### ۵.۴. P1 — ادعاهای معماری تاریخی و وضعیت جاری

[PRODUCT_FRAME.md](../../../docs/architecture/PRODUCT_FRAME.md) در بخش تاریخی خود از نبود `Principal` و frontend در مبنای قدیمی می‌گوید، در حالی که در این checkout [application/principal.py](../../../src/nexus_ai_agent/application/principal.py) و [web](../../../src/nexus_ai_agent/web) موجودند. [NAGAR_ONE_PRODUCT_CONTRACT.md](../../../docs/product/NAGAR_ONE_PRODUCT_CONTRACT.md) و [web/README.md](../../../src/nexus_ai_agent/web/README.md) وضعیت جدیدتری را با تفکیک دو رابط توضیح می‌دهند. سند حاضر هیچ ادعایی دربارهٔ تکمیل سراسری مهاجرت هویت نمی‌کند.

پیشنهاد: پس از هماهنگی و بسته‌شدن تغییرات هم‌زمان، یک مرجع زنده با commit مبنا و شاهد هر ادعا نگهداری شود؛ اسناد تاریخی تاریخ‌دار بمانند. **در زمان بررسی، PR #386 همان فایل معماری و index را تغییر می‌داد؛ بنابراین این گزارش عمداً آن فایل‌ها را ویرایش نمی‌کند.**

### ۵.۵. P2 — نگهداری و وابستگی‌ها

فایل‌های بزرگ مانند [in_process_job_queue.py](../../../src/nexus_ai_agent/adapters/in_process_job_queue.py) و [byos_drivers.py](../../../src/nexus_ai_agent/storage/personal_cloud_vault/byos_drivers.py) احتمال هزینهٔ بالای بازبینی و تغییر را بالا می‌برند؛ این به‌تنهایی اثبات نقص نیست. همچنین [ssrf_guard.py](../../../src/nexus_ai_agent/core/ssrf_guard.py) به بخش خصوصی `httpx._transports.default` وابسته است و [pyproject.toml](../../../pyproject.toml) نسخه را قفل کرده است. پیشنهاد: تست مشخص‌کنندهٔ رفتار، سپس استخراج تدریجی و ارزیابی adapter با API عمومی؛ نه بازنویسی یک‌باره.

## ۶. مرزهای هماهنگی و بازبینی بعدی

- در زمان بررسی، main در GitHub همان commit مبنا بود. PRهای باز `#386` و `#387` در کنار این گزارش وجود داشتند؛ آن‌ها **ادغام‌شده فرض نشده‌اند**. هر ادعا مربوط به شاخهٔ فعلی و در صورت ادغام آن تغییرات نیازمند بازبینی است.
- بررسی `scripts/agent_board.py check` برای مسیر مستقل این سند، با منابع قابل‌خواندن در زمان بررسی، «no overlap» گزارش داد. این یک مشاهدهٔ لحظه‌ای است، نه قفل یا تضمین نبود کار هم‌زمان آینده. برای هر تغییر کد بعدی باید claim و بررسی تداخل دوباره انجام شود.
- هیچ کد محصول، فایل تابلوی عامل‌ها، مستند مرکزی یا تنظیمات انتشار در این مرحله تغییر داده نشد. این سند جایگزین ماتریس تولیدشدهٔ عملیات، تابلوی هماهنگی یا مستندات مرجع نیست.
- پیشنهاد برای مرحلهٔ بعدی: ممیزی عمیق ذخیره‌سازی و بازیابی با محدوده و مجوز روشن، از جمله رفتار انتخاب provider، دادهٔ قبلاً آپلودشده، خطاهای جزئی، صحت محتوا، restart و بازیابی ایزوله؛ سپس طراحی تغییر و تست قبل از هر اقدام اجرایی.

## ۷. کنترل کیفیت همین گزارش

- یک بررسی محلی با Python استاندارد، ۱۰۲ ارجاع محلی این سند (۸۵ مسیر یکتا) را از نظر وجود هدف بررسی کرد: هیچ مسیر گمشده‌ای یافت نشد. وجود مسیر، درستی همهٔ ادعاهای آن را به‌تنهایی اثبات نمی‌کند.
- یک بررسی مستقل با Python استاندارد، شمارش‌های بخش ۴ را مستقیماً از فایل committed خواند و با اعداد گزارش تطبیق داد: موفق. این کار اجرای دوبارهٔ truth gate نیست.
- `git diff --check` برای تغییرات tracked مشکلی گزارش نکرد؛ فایل جدید در زمان این کنترل untracked بود، بنابراین whitespace همین فایل به‌صورت جداگانه با Python بررسی شد.
- بررسی چندمنبعی تداخل برای همین مسیر دوباره اجرا شد و در لحظهٔ کنترل تداخل گزارش نکرد. آزمون‌های محصول به‌صورت محلی اجرا نشدند؛ نتیجهٔ CI تاریخی در بخش ۲ جداگانه آمده است.
