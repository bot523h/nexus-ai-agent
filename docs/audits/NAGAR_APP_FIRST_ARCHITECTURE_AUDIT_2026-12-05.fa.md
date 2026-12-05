# ممیزی معماری NAGAR App-First — ۲۰۲۶-۱۲-۰۵، فاز A

## ۱. خلاصهٔ اجرایی

1. محصول هدف یک وب‌اپ است؛ تلگرام باید adapter باشد، اما README و برخی مسیرهای واقعی هنوز تلگرام‌محورند.
2. دو سطح `/studio/` و `/studio/app` قراردادهای ورود و قابلیت‌های متفاوت دارند؛ وجود API به معنی وجود کنترل UI نیست.
3. storage اصلاح اولیه برای readback و اتصال provider دارد، اما سرویس ابری واقعی و بازیابی پس از restart در محیط تولید اثبات نشده‌اند.
4. رکورد legacy فقط provider و اندازه دارد، نه SHA؛ یکپارچگی دانلود آن **PARTIAL** است. هم‌زمانی چندپردازشی همچنان ریسک دارد؛ unbound probe اکنون fail-closed است.
5. گردش کامل مرورگر تا دانلود، DR تولیدمانند و CI نهایی اثبات نشده‌اند. وضعیت محصول: **NOT READY؛ L4 = 0**.

## ۲. معماری app-first و روش

**مشاهده:** `docs/architecture/PRODUCT_FRAME.md:10-17` وب/موبایل را محصول و تلگرام را کانال تعریف می‌کند، در حالی که `README.md:3` هنوز محصول را Telegram AI platform می‌نامد. `api/app.py` برنامهٔ FastAPI را می‌سازد و routerهای Studio را نصب می‌کند. `/studio/` پوستهٔ اپراتوری است؛ `/studio/app` رابط session مبتنی بر principal دارد. فهرست OpenAPI از خود app و کنترل‌های رابط در `nagar_app_first_2026-12-05/evidence/A6-surface-routes.txt` ثبت شده‌اند. `/studio/app` ورود، انتخاب شناسهٔ پروژه و session دارد؛ در آن کنترل ساخت پروژه، ingest و دانلود artifact یافت نشد. این گزاره دربارهٔ همان UI است، نه همهٔ رابط‌های ممکن. backend دارای route artifact است (`src/nexus_ai_agent/web/README.md:41`).

**استنباط:** دسترسی‌پذیری برخی عملیات هنوز به adapter تلگرام و مسیرهای قدیمی وابسته است؛ وجود registry یا route به‌تنهایی اثبات استفادهٔ وب نیست. `bot/handlers.py` مصرف‌کنندهٔ `UnifiedCloudStorage` است؛ `bot/app.py` آن را می‌سازد. دو فایل provider R2 و B2 در توضیحات خود مسیر جدا از round-robin را مشخص می‌کنند. شمارش snapshot `OPERATION_TRUTH.json` شامل ۷۰ catalog، ۹۴ runtime و ۱۱۴ شناسهٔ یکتا است؛ این snapshot روی revision مندرج در همان فایل است، نه اثبات اجرای ۱۱۴ عملیات.

## ۳. جدول providerها

در جدول، **REAL یعنی بدنهٔ عملیاتی در کد وجود دارد، نه اینکه سرویس واقعی یا کیفیت پروتکل آن اثبات شده باشد**. STUB یعنی بدنهٔ ساده‌شده یا مقدار ساختگی/اعلامی؛ UNSUPPORTED یعنی صریحاً رد می‌شود یا متد در adapter وجود ندارد. ارجاع‌ها به `src/nexus_ai_agent/` و SHA کد storage در شواهد A5 مربوط‌اند.

| Provider | upload | download | list_files | get_usage | محدودیت |
|---|---|---|---|---|---|
| Dropbox | REAL `storage/unified_cloud.py:167` | REAL `:199` | REAL `:214` | REAL `:236` | HTTP mock آزموده شد، سرویس زنده نه؛ upload از `read_bytes` استفاده می‌کند. |
| pCloud | REAL `:273` | REAL `:288` | REAL `:306` | STUB `:322` | پاسخ‌های API و ساختار لینک به‌طور زنده تأیید نشده‌اند؛ `read_bytes`. |
| Internxt | STUB `:344` | UNSUPPORTED `:358` | UNSUPPORTED `:361` | STUB `:367` | مسیر durable اکنون قبل از نوشتن fail-closed است؛ adapter خام به‌تنهایی اثبات دوام نیست. |
| MEGA | REAL `storage/providers/mega.py:31` | REAL `:42` | REAL `:62` | UNSUPPORTED | وابسته به کلاینت خارجی و credential؛ هیچ تست سرویس زنده. |
| Google Drive / rclone | REAL `storage/providers/rclone.py:45` | REAL `:67` | REAL `:90` | UNSUPPORTED | نیاز به binary و remote تنظیم‌شده؛ backend مشخص‌شده با rclone می‌تواند متفاوت باشد. |
| GitHub Releases | REAL `storage/providers/github_releases.py:69` | REAL `:92` | REAL `:113` | UNSUPPORTED | upload کل فایل را در حافظه می‌خواند؛ رفتار release زنده آزموده نشده است. |
| Hugging Face | UNSUPPORTED `storage/providers/huggingface.py:46` | REAL `:51` | UNSUPPORTED `:63` | UNSUPPORTED | فقط مدل read-only؛ قرارداد کلید `hf://` با اعتبارسنجی کلید unified نیاز به بازبینی دارد. |

## ۴. نتایج و سطح حقیقت

- **P2 [MOCK]:** ۲۴ آزمون storage با fail رفتاری روی `origin/main@3c7c8547…` ثبت شدند (شواهد `P2-main-red*.txt` و `P2-same-size-red.txt`)، از جمله HTTP 201، readback خراب، خطای timeout، هم‌کلیدی و fallback به provider اشتباه. برخی edgeها و آزمایش سرویس واقعی همچنان بازند.
- **P3 [UNIT-ONLY/MOCK]:** قابلیت readback صریح، SHA در readback آپلود، وضعیت `WRITTEN_UNVERIFIED`، مسیر موقت و rename، و binding الزامی provider و size یا SHA برای انتشار دانلود پیاده شده‌اند. شکست پس از اقدام به نوشتن به caller و log اطلاع داده می‌شود؛ journal پایدار مجزا اثبات نشده است؛ گذار میانی WRITTEN اکنون با رویداد بدون کلید خام `cloud_upload_written` مشاهده‌پذیر است، اما journal پایدار وضعیت و رسیدگی پس از crash اثبات نشده؛ بنابراین مدل وضعیت از حیث دوام کامل نیست. `CloudFile` فاقد SHA است؛ بازخوانی با اندازه و provider به‌تنهایی صحت محتوای هم‌اندازه را تضمین نمی‌کند.
- **P4 [UNIT-ONLY]:** کمپین `UC01..UC18` در پوشهٔ موقت ۱۸/۱۸ mutant را کشت؛ UC11 ابتدا زنده بود و با دادهٔ متفاوتِ هم‌اندازه آزمون تقویت شد؛ UC17 نیز با پاسخ 409 دارای metadata ظاهراً معتبر کشته شد. SHA-256 منبع قبل و بعد `c0fc23a7c8711d12cec58bf44c1ccadade08b2f7de38e544258886f7a2efd069` بود. در tree آزمون، storage روی خطوط اجرایی افزوده ۶۷/۶۷ و branchهای مبدأ تغییرکرده ۲۰/۲۰؛ handler به‌ترتیب ۱۳/۱۳ و ۸/۸ بود. این روش همهٔ مسیرهای توابع تغییرکرده را نمی‌شمارد. کل ماژول storage: ۲۱۸/۳۷۲ خط و ۴۷/۱۰۶ branch، با مجموعهٔ تست انتخابی؛ شمارش و روش در `evidence/A5-coverage.txt` است. شواهد روی SHA نهایی باید تکرار شوند.
- **P5 [UNVERIFIED]:** گردش مرورگر خواسته‌شده تا دانلود و screenshotهای آن اجرا نشده است؛ برچسب REAL-E2E داده نمی‌شود. Chromium و FFmpeg موجودند. رندر محلی پیشین در فایل baseline ثبت شده، اما معادل دانلود UI نیست.
- **P6 [UNIT-ONLY]:** تست Node روی main RED و پس از اصلاح، با suite سطح UI، `23 passed` بود: 401 پیام ورود و 403 پیام فقدان دسترسی نشان می‌دهد. آزمون Chromium محلی روی کد `e490ca47…` پس از اصلاح، پیام دسترسی 403 را مشاهده کرد؛ گردش کامل و سرویس تولیدی همچنان اثبات نشده‌اند (`evidence/A6-browser.txt`).
- **ماتریس:** `NAGAR_APP_CAPABILITY_TRUTH_MATRIX_2026-12-05.json` شامل ۱۲۳ ردیف: ۱۱۴ snapshot عملیات و ۹ ردیف سطح محصول. شمارش: UNVERIFIED=۱۱۷، MOCK=۱، UNIT-ONLY=۳، NOT-IMPLEMENTED=۱، BLOCKED-ENV=۱. دسته‌بندی API برای ردیف‌های registry فقط گروه‌بندی حسابرسی است و ادعای دسترسی API نیست.

## ۵. شکاف‌ها و ریسک‌ها

- **مشاهده:** handler اولیه در نبود `data` از فایل محلی ارسال می‌کرد؛ ادعای اینکه هیچ‌گاه ارسال نمی‌کرد با کد پایه تأیید نشد. handler جدید فقط در حالت `verified` فایل را ارسال و در finally پاک می‌کند.
- **تغییر شکستن سازگاری:** `UnifiedCloudStorage.download_file` بدون provider یا بدون size/SHA پیش از تماس با provider با `success=False`, `verified=False`, `error_code=verification_required` بازمی‌گردد و مقصد را منتشر یا بازنویسی نمی‌کند. caller داخلی `download_cmd` provider و اندازه را می‌فرستد؛ رکورد با provider خالی خطا می‌گیرد. callerهای خارجی legacy باید provider و size یا SHA را تأمین کنند. این تغییر عمدی بر اساس تصمیم مالک برای جلوگیری از انتشار محتوای تأییدنشده است.
- **هم‌زمانی:** lock فقط در یک instance است؛ دو process یا instance با کلید یکسان هماهنگ نشده‌اند. کلید جهانی است و جداسازی کاربر/tenant از این patch اثبات نمی‌شود.
- Dropbox، pCloud، Internxt و GitHub Releases در adapterهای خود کل فایل را با `read_bytes()` می‌خوانند؛ hashing جدید chunked است ولی upload انتهابه‌انتها streaming نیست. پاسخ pCloud و Dropbox و اثر overwrite/autorename نیازمند آزمون زندهٔ مجاز است.
- خطا پس از ارسال ممکن است در remote نوشته شده باشد؛ `WRITTEN_UNVERIFIED` پاک‌سازی از راه دور انجام نمی‌دهد و فقط به caller و log اطلاع می‌دهد. خط‌مشی عملیاتی و journal durable نیازمند طراحی بیشتر است.
- `NEXUS_DATABASE_URL` تنظیم نیست و `psql`/`docker` موجود نیستند؛ DR تولیدمانند PostgreSQL `BLOCKED-ENV` است، نه شکست اثبات‌شدهٔ محصول.
- هم‌پوشانی `docs/README.md` میان main و #386 پیش از این شاخه وجود داشت. handler پس از commit در merge-tree مقابل #387 بدون تعارض بود.
- آزمون `tests/unit/test_agent_board.py::test_next_work_network_is_structured` دقیقاً ۱۰ ردیف در `next_work` الزام می‌کند و تابلو از قبل ۱۰ ردیف دیگر دارد. افزودن ۱۰ ردیف تازه بدون حذف کار دیگران، گیت را می‌شکند؛ تغییر تست یا حذف کار دیگران خارج از محدوده است. موارد پیشنهادی زیر هنوز در board ثبت نشده‌اند.

## ۶. پیشنهادها

### NOW

- تکرار تست خصمانهٔ fail-closed، coverage و mutation و gateها روی SHA ثابت پس از merge جدید main.
- تصمیم مالک برای migration SHA و طراحی durable journal؛ بدون آن‌ها ادعای یکپارچگی کامل رکورد قدیمی نکنید.
- حفاظت چندپردازشی و namespace کاربر برای کلید هم‌نام را طراحی و با تست هم‌زمانی واقعی اثبات کنید.

### NEXT

- پس از merge #386 سیم‌کشی mutation در CI؛ پس از merge #387 بازآزمایی `/image` و تولید مجدد ماتریس روی SHA تازه.
- مسیر وب واقعی ساخت پروژه، ingest، render، verifier و دانلود UI را تکمیل و با مرورگر و SHA ثابت اثبات کنید.
- حل index مستندات با حفظ ردیف‌های main و #386، و حل ظرفیت/قرارداد `next_work` توسط مالک یا Conductor.

### LATER

- تمرین بازیابی PostgreSQL تولیدمانند با محیط مستقل، بدون عملیات destructive روی دادهٔ تولید.
- streaming adapterها و سیاست رسیدگی به uploadهای مشکوک و orphan را با آزمون حافظه و fault injection اضافه کنید.

### NOT WORTH DOING

- نمایش مجموع ظرفیت تبلیغاتی providerها به‌عنوان ظرفیت واقعی، یا برچسب production بر اساس mock؛ هر دو گمراه‌کننده‌اند و ارزش اثباتی ندارند.

## ۷. اثبات‌نشده و تحویل

CI روی HEAD نهایی، تمام gateها و بازبینی خصمانه، شبکه و credentialهای واقعی provider، گردش browser-to-download، جداسازی namespace برای چند کاربر، هماهنگی چندپردازشی، journal durable، migration و DR PostgreSQL اثبات نشده‌اند. نسخهٔ قدیمی baseline در پوشهٔ evidence به‌صراحت «پیش‌نویس بازبینی‌نشده» است. این گزارش نسخهٔ A است و پس از ادغام PRهای #386 و #387 باید بازبینی شود.
