# NAGAR App-First — وضعیت ادامه

آخرین بازبینی: 2026-12-05T07:17Z (UTC). شاخه: `arena/94b89642-nexus-ai-agent`.

## وضعیت و بازگشت

- Base: `3c7c85474a76cd31adf1dd371da4ca05feb7465f`؛ commit مربوط به claim: `b014410bc78e193d0e701d8199d4b3a22ec411e6` (push شده).
- Claim: `task-nagar-app-first-owner-20261205`؛ شروع lease در `2026-12-05T07:09:48Z`، TTL برابر ۲۴ ساعت. پیش از ادامه، lease، `origin/main`، PRها و referee را دوباره بررسی کنید.
- P0/P1: انجام‌شده. تست `tests/unit/test_agent_board.py`: `134 passed` در commit claim؛ referee چهار منبع خوانا و exit 0.
- P2: **UNVERIFIED / ناقص**. تنها بازتولید زیر و بررسی مصرف‌کننده انجام شد؛ مجموعهٔ تست RED، بررسی worktree و جدول کامل providerها انجام نشده است.
- P3–P10: **UNVERIFIED / انجام‌نشده**. هیچ اصلاح storage یا UI، کمپین mutation، آزمون مرورگر جدید، ماتریس، گزارش نهایی یا PR جدید ساخته نشده است.

## توقف سخت: اطلاعات provider رکورد قدیمی به مصرف‌کنندهٔ ممنوع محدود است

در `src/nexus_ai_agent/storage/models.py:348-357` رکورد `CloudFile` شامل `user_id`, `file_name`, `provider`, `remote_path` و `file_size` است. مصرف‌کنندهٔ `/download` در `src/nexus_ai_agent/bot/handlers.py:830-854` رکورد را با user و نام پیدا می‌کند، ولی فقط `cloud_file.remote_path or display_name` و مسیر مقصد را به `download_file` می‌دهد؛ فیلد `cloud_file.provider` و هویت کاربر عبور داده نمی‌شوند. این handler در محدودهٔ ممنوع مأموریت است. `unified_cloud.py:420-423,559-585` فقط map در حافظه دارد که در ساخت نمونه خالی می‌شود و سپس providerها را تا اولین موفقیت امتحان می‌کند.

**مشاهدهٔ MOCK در کد `b014410bc78e193d0e701d8199d4b3a22ec411e6`:** با `httpx.MockTransport` یک پاسخ Internxt HTTP 201 ساخته شد؛ آپلود `{success: True, provider: internxt}` برگرداند. پس از ساخت نمونهٔ تازه، برای یک رکورد قدیمی Internxt با `remote_path` خالی، همان دو آرگومان handler به دانلود فرستاده شد؛ provider ساختگی MEGA برای همان کلید محتوای دیگری برگرداند و نتیجه `{success: True, provider: mega, error: None}` بود. SHA-256 ورودی `ffe6d16dfbeee5611a5c398d28e71a68be11e4722fb8c68cf1d2fb541b6da894` و SHA-256 دانلود `53f565cbf8c8080c09147b641fcabb6711bfb5f04283a30ff760fed7b4abd1fc` بود؛ `same_content: False`. داده و credential آزمایشی در فایل باقی نماندند. این آزمون تولیدی یا REAL-E2E نیست.

دستورهای بررسی: `rg -n 'class CloudFile|remote_path' src/nexus_ai_agent/storage`, `nl -ba src/nexus_ai_agent/bot/handlers.py | sed -n '770,788p;824,860p'`, `nl -ba src/nexus_ai_agent/storage/unified_cloud.py | sed -n '410,425p;559,587p'`. بازتولید بالا با اجرای اسکریپت موقت `python` در shell و `tempfile.TemporaryDirectory`, `httpx.MockTransport` و provider درون‌حافظه‌ای انجام شد؛ اسکریپت و تست رسمی ذخیره نشده‌اند.

**استنباط:** دو رکورد متعلق به کاربران مختلف یا providerهای مختلف می‌توانند همان نام/کلید را داشته باشند و از دید امضای فعلی یکسان باشند. پس ماژول به‌تنهایی نمی‌تواند تشخیص دهد رکورد انتخاب‌شده قدیمی و متعلق به Internxt است، بدون آنکه دانلودهای دیگر را به‌صورت نامتمایز مسدود کند یا اطلاعات هویتی را حدس بزند. برای گزارش مطمئن «غیرقابل‌بازیابی» و پرهیز از fallback به دادهٔ دیگری، دست‌کم عبور دادن provider رکورد از handler به یک API سازگار در storage لازم است. تغییر فهرست فایل‌های ممنوع یا فرض نادرستِ یکتایی کلید مجاز نیست. این مانع، مورد ۲ توقف سخت مالک است؛ پیش از ادامه نیاز به تصمیم/واگذاری محدوده از مالک یا Conductor دارد. نیاز یا عدم نیاز به migration هنوز اثبات نشده است.

## تداخل خارجی

در `b014410b…`: `git merge-tree --write-tree HEAD 6b6b83b60dd98c53911a12b2b2263471c1b34d78` برای PR #386 روی `docs/README.md` exit 1 داد. همان تعارض با `origin/main` نیز بازتولید شد و متعلق به این شاخه نیست. PR #387 با head `a6cb632aabdc97cd020ecbce3d59fab1ae329012` exit 0 داد. نه PRها و نه `docs/README.md` تغییر نکردند.

## گام بعد

Conductor باید دربارهٔ واگذاری محدود handler و قرارداد عبور provider برای رکورد قدیمی تصمیم بگیرد. پس از رفع مانع، با بررسی دوبارهٔ lease/referee و تغییرات upstream از P2 ادامه دهید؛ tests/coverage/mutation و شواهد مرورگر را جعل نکنید. فایل `CAPABILITY_BASELINE_2026-12-05.fa.md` هنوز untracked و پیش‌نویس بازبینی‌نشده است؛ انتقال آن در P8 هنوز انجام نشده است.

## ادامه با منشور خودمختاری مالک — A0/A1

در `2026-12-05T07:24Z`، HEAD پیش از این به‌روزرسانی `08092025e8748b941f8208da8fc984375fca459a`، `origin/main` همان `3c7c85474a76cd31adf1dd371da4ca05feb7465f`، هر دو PR #386 و #387 باز و `merged=false` بودند. با استفاده از SHA صریح PRها، merge-tree برای #386 فقط تعارض خارجی قبلی `docs/README.md`، و برای #387 exit 0 نشان داد؛ هیچ تعارضی در `handlers.py` مشاهده نشد. خروجی اولیهٔ تکیه بر `FETCH_HEAD` برای #386 نامعتبر بود و با SHA صریح تصحیح شد.

مالک در منشور جدید مجوز محدود `download_cmd` و یک تست را داده است. claim فعال با این مسیرها به‌روزرسانی و generation 1 با heartbeat تمدید شد؛ کار CI در claim جداگانهٔ queued با پیش‌نیاز typed برای ادغام #386 ثبت شد، نه lease فعال روی فایل در حال تغییر عامل دیگر. `tests/unit/test_agent_board.py`: پس از اصلاح ترتیب taskها `134 passed`. مرحلهٔ بعد: RED برای storage و handler، سپس worktree روی main. محدودیت ستون SHA در مدل پایگاه داده همچنان نیازمند تصمیم مالک است.

## A2 — RED اولیه (ناقص)

در worktree جداگانهٔ `origin/main@3c7c85474a76cd31adf1dd371da4ca05feb7465f`، با `PYTHONPATH=<worktree>/src` و تست `tests/unit/storage/test_unified_cloud_honesty.py`، نتیجه `7 failed in 0.45s` و exit 1 بود؛ جزئیات `evidence/P2-main-red.txt`. هر هفت شکست assertion رفتاری است، نه ImportError: Internxt؛ readback ناموجود؛ محتوای خراب؛ رکورد legacy با provider مشخص؛ probe بدون verification؛ نوشتن ناقص مقصد؛ نبود state/digest. تست legacy روی main از امضای قدیمی استفاده می‌کند تا fallback نادرست را نشان دهد، نه TypeError. worktree با `git worktree remove` حذف شد. موارد timeout، بدنهٔ خطای HTTP، هم‌زمانی و جدول providerها هنوز تکمیل نشده‌اند؛ A2 هنوز PASS نیست. گام بعد: اصلاح قرارداد storage و آزمون‌های باقی‌مانده، بدون دست‌کاری دادهٔ واقعی.

## A3 — اصلاح اولیه storage (هنوز کامل یا تأییدشده نیست)

در tree مبتنی بر `4b9c59ba097f514d4eabf9845fd25e710b9c335f`، ۱۲ تست جدید روی worktree `origin/main@3c7c8547…` با `12 failed` اجرا شدند؛ شاهد `evidence/P2-main-red.txt`، مقدار آزمایشی timeout در traceback حذف شده است. با اصلاح اولیه، `pytest tests/unit/storage/test_unified_cloud_honesty.py tests/unit/test_unified_cloud.py`: `18 passed`. `ruff check` و `mypy --strict` روی فایل storage پاس شدند. خروجی هنوز در SHA commit نهایی gate نشده است. ادعای ۱۰۰٪ coverage یا mutation مجاز نیست.

رفتار اولیه: توانایی readback صریح؛ Internxt از upload کنار گذاشته شده؛ بازخوانی و SHA؛ staged download/rename؛ bind اختیاری provider/size؛ unbound probe بدون verified؛ WRITTEN_UNVERIFIED در خطا و بدون fallback پس از نوشتن. محدودیت مهم: قفل هم‌کلید فقط در یک instance و read_bytes در adapterهای HTTP؛ journal پایدار برای نوشتهٔ نامطمئن وجود ندارد، فقط نتیجه و log؛ SHA در مدل legacy وجود ندارد. این موارد باید گزارش و next_work شوند. P2 هنوز جدول providerها و بعضی موارد edge را ندارد؛ P3 هنوز coverage، mutation و ارزیابی امنیت/هم‌زمانی ندارد. گام بعد: handler مجاز با آزمون RED، سپس گیت‌ها و گزارش.

بررسی تصحیح ادعای مالک: handler پایه در `handlers.py:861-865` پس از نبود `result.data` در شاخهٔ `elif local_path.exists()` فایل را ارسال می‌کند؛ بنابراین ادعای «هیچ‌وقت ارسال نمی‌شود» با کد پایه تأیید نشد. مشکل واقعی فقدان اتصال provider و بررسی اندازه/verification است.

## A4 — handler محدود (GREEN اولیه)

در worktree `origin/main@3c7c8547…`، `tests/unit/test_cloud_download_app_first.py`: `3 failed` با assertion رفتاری، ثبت در `evidence/A4-main-red.txt`. در tree مبتنی بر `e6efbccf…` پس از تغییر فقط در `download_cmd`، سه تست handler به همراه تست‌های storage: `21 passed`; `ruff check` و `ruff format --check` پاس. handler provider/size رکورد را می‌فرستد، محتوای unbound را ارسال نمی‌کند، فایل verified را با handle بسته ارسال و در finally پاک می‌کند. اثبات E2E واقعی یا SHA پایدار در مدل نیست. قبل از push تداخل متنی handler با هر دو PR بررسی می‌شود. گام بعد: coverage/mutation و UI؛ نتایج A4 مشروط به گیت‌های نهایی است.

## A7 — پیام 403

تست `tests/unit/test_studio_app_first_error_messages.py` در worktree `origin/main@3c7c8547…`: `1 failed` با `unauthorized` به‌جای `forbidden` (`evidence/A7-main-red.txt`). پس از اصلاح `studio.js`، همان تست با `tests/unit/test_studio_surface.py`: `23 passed, 2 warnings`؛ `ruff` فایل تست پاس. 401 همچنان پیام ورود و 403 پیام فقدان دسترسی می‌دهد. تست مرورگر واقعی پس از این اصلاح هنوز اجرا نشده؛ سطح شاهد UNIT-ONLY است. گام بعد: coverage و mutation، سپس ماتریس و گزارش.

## A5 — گیت‌های هدفمند، هنوز نه گیت نهایی

در tree مبتنی بر `7a357a34…` با تست‌های اضافه‌شده، تست‌های storage و handler: `27 passed`. `mypy --strict` و `ruff check` و `ruff format --check` برای فایل‌های Python تغییر یافته پاس؛ ابزار ruff محلی `0.17.6` است نه pin CI. کمپین مستقل `scripts/run_unified_cloud_honesty_mutations.py`: `16/16 killed`، `evidence/A5-mutations.txt`؛ ابتدا UC11 زنده بود چون payload اشتباه اندازهٔ متفاوت داشت؛ تست با محتوای متفاوت و **هم‌اندازه** تقویت و دوباره RED روی main و GREEN روی شاخه شد. SHA فایل storage قبل و بعد برابر `2b52fc962765da71ced33bf967d12892cd6941b2c71ecbe8ae9053ca60d9740f` و `git diff --exit-code -- src/nexus_ai_agent/storage/unified_cloud.py` صفر بود.

جزئیات coverage در `evidence/A5-coverage.txt`: فقط خطوط افزودهٔ اجرایی و branchهایی که مبدأشان خط تغییرکرده است با diff صفر-کانتکست شمرده می‌شوند، نه همهٔ مسیرهای توابع تغییرکرده. کل ماژول storage هم به‌صورت شمارشی گزارش شده است. CI و گیت‌های کامل روی SHA نهایی هنوز UNVERIFIED هستند. حفرهٔ مهم: برای سازگاری API قدیمی، unbound probe بدون اندازه/SHA می‌تواند خروجی را به local_path برساند اما `verified=False` می‌گوید؛ این با الزام بازبینی «هیچ محتوای تأییدنشده در local_path» جمع نمی‌شود. handler جدید آن را برای کاربر ارسال نمی‌کند، ولی سایر callerها ممکن است از فایل استفاده کنند. پیش از merge باید این تعارض قرارداد حل شود؛ PASS بازبینی ادعا نمی‌شود.

## A6 — گردش مرورگر تا دانلود: UNVERIFIED

در `59476432…`، Chromium و FFmpeg محلی وجود دارند. بررسی کنترل‌های `studio_surface/index.html`, ارجاع‌های route در `studio.js` و `app.openapi()['paths']` در `evidence/A6-surface-routes.txt`: UI ورودی project ID و session دارد، اما کنترل ساخت پروژه، ingest فایل و دانلود artifact در این سطح یافت نشد؛ API جداگانهٔ artifact وجود دارد. از این نمی‌توان فقدان همهٔ UIهای مخزن را نتیجه گرفت. گردش خواسته‌شده از طریق همین UI و screenshotهای هر گام اجرا نشده و REAL-E2E نیست؛ P5/N7 در این مقطع UNVERIFIED هستند، نه BLOCKED-ENV. PostgreSQL URL unset، `psql` و `docker` موجود نیستند؛ DR تولیدمانند BLOCKED-ENV است. گام بعد: ماتریس و گزارش بدون ادعای دانلود مرورگر.

## A8 — ماتریس و گزارش نسخهٔ A

ماتریس شامل ۱۱۴ snapshot عملیات و ۹ ردیف نمایندهٔ سطح محصول (۱۲۳ ردیف) است؛ validation فیلدهای اجباری و SHA انجام شد. گزارش فارسی `docs/audits/NAGAR_APP_FIRST_ARCHITECTURE_AUDIT_2026-12-05.fa.md` شامل providerها، محدودیت‌ها و سطح شواهد است. baseline قبلی با برچسب «پیش‌نویس بازبینی‌نشده» در پوشهٔ مأموریت کپی شد؛ پیوندهای نسبی برای مکان جدید تنظیم شدند و نسخهٔ untracked اصلی دست‌نخورده ماند. تست docs در این مقطع `120 passed, 1 failed` صرفاً به‌دلیل index نشدن سه فایل جدید؛ گزارش جدید نیز نیاز به index دارد. افزودن ردیف‌ها فقط در commit آخر مجاز است.

`next_work` از قبل ۱۰ ردیف دارد و تست board تعداد دقیقاً ۱۰ می‌خواهد؛ اضافه کردن ۱۰ ردیف بدون تغییر تست ممنوع یا حذف کار دیگران گیت را می‌شکند. این نیاز تصمیم مالک/Conductor است؛ فهرست پیشنهادی به‌طور موقت در گزارش ثبت می‌شود و نباید وانمود کرد board به‌روز شده. گام بعد: gateهای فاز A، فهرست کارها، index در آخرین commit و PR در صورت امکان.

## گیت‌های اولیهٔ A و ادامهٔ وابسته

در HEAD `96dc019f6a741d3046cc2112137eff7d674eeb15`: `make lint` پاس، `make types` با `738 source files` پاس، مجموعهٔ هدفمند و board `184 passed, 1 warning`، `nagar --check` و `--federation` سبز و `check_version_lockstep.py` پاس. این نتایج به SHA بعدی قابل تعمیم خودکار نیستند. تست docs قبل از index در A8 یک شکست شناخته‌شده داشت؛ index در آخرین commit اضافه خواهد شد.

ده کار N1..N10 با acceptance، مسیر و prerequisites در `NEXT_WORK.proposed.json` ثبت شده‌اند، اما در `board.next_work` ثبت نشده‌اند: گیت تابلو دقیقاً ۱۰ ردیف می‌خواهد و حفظ ۱۰ کار موجود و افزودن ۱۰ کار جدید بدون تغییر تست ممنوع ممکن نیست. این یک درخواست تصمیم از مالک/Conductor است، نه ثبت‌شده در board. تا زمان تصمیم کار مستقل ادامه می‌یابد.

در 07:38Z هر دو PR #386 و #387 باز و merged=false بودند؛ یک monitor محلی هر ۹۰۰ ثانیه وضعیت REST را می‌خواند، ولی monitor خودش هیچ merge، تمدید lease، commit یا ادامهٔ کدنویسی انجام نمی‌دهد. برای B باید عامل فعال، lease معتبر و تحقق تمام شروط منشور وجود داشته باشد. گام بعد: آخرین commit با ردیف‌های index، سپس gateهای SHA آن و PR فاز A در صورت مجاز بودن؛ B منتظر هر دو PR است.

## A9 — PR ו־WAITING_ON_PRS

فاز A در PR خودی #388 (`https://github.com/bot523h/nexus-ai-agent/pull/388`) باز شد؛ هنگام ساخت head آن `3d4c80bd76ca745dc4b6c32064ec74a74548bf45` بود. به‌هنگام اولین بررسی REST، ۲۸ check همگی queued/in_progress بودند، پس CI سبز ادعا نمی‌شود. `origin/main` جد شاخه بود و referee برای همهٔ فایل‌های diff صفر بود. هیچ merge انجام نشده است.

به‌دلیل دستور «docs-index فقط در آخرین commit»، افزودن چهار ردیف index تا commit نهایی B به‌تعویق افتاد؛ بنابراین `test_every_document_is_indexed_in_docs_readme` فعلاً انتظاراً شکست می‌خورد و PR نباید merge شود. همچنین بازبینی خصمانهٔ نهایی و رفع تضاد unbound انجام نشده‌اند. در صورت ادامه بعد از قطع نشست: REST برای #386/#387 را دوباره بخوان، اگر هر دو merged بودند fetch و طبق منشور فاز B را اجرا کن؛ در غیر این صورت WAITING_ON_PRS. پیش از کار lease و referee را تازه کن؛ برای CI، claim مشروط `task-nagar-app-first-ci-after-386` را با رعایت prerequisite و generation فعال کن. چک‌لیست مالک، نه صرفاً سبزشدن CI، شرط merge است.

## A6/A7 — smoke مرورگر واقعی، نه گردش کامل

در کد `e490ca471e4e5bf36f675bca163dd087db0b48be` و harness آزمایشی uncommitted همان زمان، `.venv/bin/python docs/audits/nagar_app_first_2026-12-05/browser_probe.py` با Chromium محلی، FastAPI واقعی و SQLite موقت: login `200`، یک cookie با `HttpOnly=true` و `Secure=true`، ساخت **session** `201`، پاسخ 403 دارایی نامعتبر با پیام درست «دسترسی به این مورد مجاز نیست»، پس از reload workspace visible، پروژهٔ دیگر `403`، پس از logout درخواست me `401`. پروژه و membership از قبل در SQLite ایزوله ساخته شدند، نه از UI. مقدار cookie و token ثبت نشدند. شاهد خروجی `evidence/A6-browser.txt`، screenshot `evidence/A6-forbidden.png` با SHA-256 `219c7871b16cbd9289d454935742a8f063b393e1e40ffde990a527a605928d7a`. آزمون نه ingest/render/download و نه screenshot هر گام را پوشش می‌دهد؛ P5/N7 همچنان UNVERIFIED است. پیش‌نیاز اجرای harness: Playwright موجود در `.venv/browser-tools` و Chromium/libs موقت؛ هیچ dependency جدیدی به پروژه افزوده نشد.

## A2/A3 — اصلاح پاسخ نامعتبر Dropbox

در tree مبتنی بر `5dcd7e60…`، مشخص شد پاسخ upload با HTTP 200 و body خالی/خطا یا HTTP 409 می‌تواند در صورت وجود bytes همسان قبلی، به موفقیت دروغ منجر شود. هفت حالت روی `origin/main@3c7c8547…` با assertion رفتاری RED شدند (`evidence/P2-http-metadata-red.txt`). `_DropboxProvider.upload` اکنون فقط HTTP 200 با JSON metadata شامل id غیرخالی و `path_lower` منطبق را می‌پذیرد؛ سایر پاسخ‌ها به نتیجهٔ نامطمئن می‌رسند. تست‌های storage در tree اصلاح‌شده `29 passed`. این تغییر از adapter خام نیز انتظار metadata واقعی دارد؛ سرویس Dropbox زنده آزموده نشده و autorename ممکن است یک remote orphan ایجاد کند. گام بعد: تکرار mutation، پوشش و gate روی SHA جدید؛ اعداد قبلی A5 به نسخهٔ جدید خودکار تعمیم نمی‌یابند.

### A5 بازآزمایی اولیه پس از Dropbox

تست status 409 با metadata ظاهراً معتبر تقویت شد: UC17 ابتدا زنده بود، سپس با این آزمون کشته شد؛ ۱۸/۱۸ mutant در tree اصلاح‌شده کشته شدند. پس از جابه‌جایی validation به بعد از بستن HTTP client، coverage خطوط افزودهٔ storage `67/67` و branchهای آغازشده در خط تغییرکرده `20/20`، handler `13/13` و `8/8` شد؛ کل storage `217/371` خط و `47/106` branch. `evidence/A5-coverage.txt` به‌صراحت parent و وضعیت dirty را ثبت می‌کند؛ mutation و coverage باید بعد از commit دوباره بر SHA ثابت اجرا و گزارش به‌روز شود.

### A5 نتایج روی SHA ثابت `5cb135699f81cc2d5463a16c36ae5fe8865072d1`

`make lint`, `make types`, `mypy --strict` هشت فایل Python تغییرکرده: PASS؛ تست‌های هدفمند و board `191 passed, 1 warning`؛ `nagar --check`, `--federation` و version lockstep: PASS. مجموعهٔ coverage: `34 passed`؛ خطوط افزودهٔ storage `67/67` و branch مبدأ تغییرکرده `20/20`؛ کل ماژول `217/371` و `47/106`. handler `13/13` و `8/8` بر همان روش محدود. mutation `18/18 killed`، SHA قبل و بعد `5103c1f7307f848802c039267a63327eac2a2f6ea6600db536d459d9b74465ff`، `git diff --exit-code` منبع exit 0. `evidence/A5-mutations.txt` و `A5-coverage.txt` را ببینید؛ پس از commit گزارش، گیت SHA جدید دوباره لازم است.

### محدودیت مدل وضعیت

`WRITTEN_UNVERIFIED` در نتیجه/log و `VERIFIED` هنگام موفقیت وجود دارد، اما `WRITTEN` میانی به‌صورت رکورد یا حالت مستقل عملیاتی ثبت نمی‌شود؛ بنابراین P3 در این جزء کامل نیست. شمارهٔ خطوط جدول providerها پس از ویرایش Dropbox به SHA جدید تطبیق داده شد. هیچ migration یا journal جدید اضافه نشده است.

## بازبینی انتظار — 2026-12-05T07:53Z

poll پانزده‌دقیقه‌ای REST: #386 در `6b6b83b60dd98c53911a12b2b2263471c1b34d78` و #387 در `a6cb632aabdc97cd020ecbce3d59fab1ae329012` همچنان open و merged=false هستند. lease فعال generation 1 با heartbeat تمدید شد. پیش از این heartbeat، روی `1a812fedf8fa0cb1b8ad4b3b201a51768a3cf905` گیت‌های lint/types/strict، `191 passed`, `nagar --check`, federation، version و ۱۸/۱۸ mutation پاس بودند؛ docs integrity `120 passed, 1 failed` به‌علت چهار مدرک indexنشده؛ referee همهٔ diff صفر بود. CI همان SHA هنوز pending بود و checkهای cancelled نیز داشت؛ سبز ادعا نمی‌شود. این commit heartbeat SHA را عوض می‌کند و CI باید برای SHA جدید دوباره بررسی شود.

WAITING_ON_PRS: مانیتور محلی فقط وضعیت را چاپ می‌کند و عامل خودکار برای ادامهٔ B یا heartbeat دائمی نیست؛ پس از پایان نشست، از زنده‌بودن یا ادامهٔ خودکار آن اطمینان وجود ندارد. از این سند و تابلو ادامه دهید؛ نه PR #388 و نه #386/#387 بدون احراز شروط merge نمی‌شوند.

### رویداد WRITTEN

تست `test_written_transition_is_visible_before_verification` در main روی ترتیب رویدادها RED شد (`evidence/P2-written-transition-red.txt`)، و سپس `cloud_upload_written` بدون کلید خام، پیش از `cloud_upload_ok` اضافه شد؛ تست‌های storage و handler `35 passed`. این رویداد log است، نه journal پایدار؛ پس نیاز به تداوم و بازیابی عملیات پس از crash باز است. mutation و coverage قبلی به SHA جدید قابل تعمیم خودکار نیستند.

### بازآزمایی پس از رویداد WRITTEN

روی `ccd1f114b3f1f3031b820691d79619eccf674678`: تست‌های هدفمند و board `192 passed, 1 warning`، lint/types/strict و دو gate NAGAR و version lockstep پاس؛ mutation `18/18` و SHA فایل storage پیش و پس برابر `c0fc23a7c8711d12cec58bf44c1ccadade08b2f7de38e544258886f7a2efd069`. coverage با ۳۵ تست در `evidence/A5-coverage.txt` آمده است. گیت‌ها پس از commit مستندات برای HEAD تازه باید تکرار شوند. وضعیت PRهای وابسته هنوز منتظر poll بعدی است.

### گیت مجدد

در `57608aa4ae67c524be9fba6de112f10bb367710c`: lint، types، strict، `192 passed, 1 warning`، truth/federation/version و mutation `18/18` پاس؛ SHA source قبل و بعد mutation `c0fc23a7c8711d12cec58bf44c1ccadade08b2f7de38e544258886f7a2efd069` (`evidence/A5-mutations.txt`). commit شاهد، HEAD را مجدداً تغییر می‌دهد و CI جدید لازم است. کمبود index و شرط‌های B همچنان بازند.

## بازبینی انتظار و معماری — 2026-12-05T08:09Z

REST هر دو #386 (`6b6b83b60dd98c53911a12b2b2263471c1b34d78`) و #387 (`a6cb632aabdc97cd020ecbce3d59fab1ae329012`) را open و `merged=false` نشان داد؛ `origin/main` همچنان `3c7c85474a76cd31adf1dd371da4ca05feb7465f` بود. lease با fencing generation 1 تمدید شد. B و merge همچنان ممنوع‌اند.

روی `79bea94f4bacc02cc488fc4c421842ecc213d230`: lint/types/strict، 192 تست هدفمند، truth/federation/version، referee و mutation 18/18 پاس؛ SHA storage پیش/پس `c0fc23a7c8711d12cec58bf44c1ccadade08b2f7de38e544258886f7a2efd069`. docs integrity: `120 passed, 1 failed` (چهار سند indexنشده). `.venv/bin/python -m pytest -q -p no:cacheprovider tests/architecture/ --tb=short`: **514 passed, 4 failed, 24 warnings**؛ سه شکست repo truth ناشی از همان index و شکست `test_committed_artifacts_are_clean_tiered_and_head_bound` به‌علت artifact benchmark با source revision قدیمی `4f9fc719a28b067ad4a6b1f8ad0847581eaa4e30` و diff غیر evidence-only است. اصلاح artifact/guard خارج از محدودهٔ مجاز است و تصمیم/کار مالک آن لازم است؛ ادعای عبور گیت معماری صحیح نیست.

CI روی همین SHA در 08:09Z هنوز pending بود؛ lint و merge-base-guard success، تست اصلی in_progress؛ نتیجه به SHA این heartbeat تعمیم ندارد. index فقط در commit نهایی مجاز است؛ پس تا آن زمان شکست‌ها باز می‌مانند. مانیتورهای محلی تنها می‌خوانند و نه heartbeat و نه ادامهٔ خودکار پس از نشست را تضمین نمی‌کنند. گام بعد: با عامل فعال poll و lease و سپس انجام B پس از تحقق هر دو prerequisite؛ پیش از merge حل benchmark توسط مالک مربوط و تمامی گیت‌های SHA دقیق الزامی است.

## ادامهٔ رفع CI — 2026-12-05

در `1a93dbd45da43348bbb581c064c0fb62ddd23ddf` هفت node مورد درخواست (با احتساب بازآزمون مستقل docs index) با فرمان pytest هدفمند **7 failed** شدند: چهار TRUTH010، docs index، registry اسکریپت و گارد benchmark. هیچ آزمونی تغییر نمی‌کند. وضعیت زنده REST: #386 در `74c0833c790eda263616524a97e4e46094ed4b58` باز، #387 در `a6cb632aabdc97cd020ecbce3d59fab1ae329012` باز و draft/behind؛ هر دو merged=false. claim برای دو مسیر تازه مطابق اختیار صریح مالک گسترش یافت؛ پیش از edit و push referee لازم است. چون benchmark پس از commit کد/board باید روی tree تمیز تولید شود، commit پس از benchmark صرفاً evidence مجاز خواهد داشت؛ heartbeat بعدی می‌تواند آن را نامعتبر کند و نیازمند benchmark مجدد است.

Index چهار سند و ردیف manual برای mutation script افزوده شدند؛ پیش از ثبت موفقیت، آزمون‌های RED و سپس benchmark واقعی روی commit تمیز باید بازاجرا شوند.

## A10 — تصمیم fail-closed مالک

در `8f6ff415d7fd0b36b603589e75be1489168428a1` دو تست RED نشان دادند probe بدون provider مقصد خالی را ایجاد و مقصد موجود را بازنویسی می‌کند؛ روی main پیشین `3c7c8547…` نیز هر دو رفتار RED بودند (`evidence/A10-failclosed-*-red.txt`). دو حالت فاقد provider یا فاقد metadata در همان HEAD `2 failed` و دو کنترل bound `2 passed`؛ در main تازه `7404bd79…` هر چهار حالت RED رفتاری‌اند. تصمیم مالک ADR-05: انتشار بدون provider و size یا SHA ممنوع است؛ این تغییر breaking برای caller قدیمی است. تست پیشین `test_unbound_probe_does_not_claim_verification` که موفقیت unverified را الزام می‌کرد به خطای صریح و عدم انتشار اصلاح شد؛ کنترل مستقل bound و partial failure اضافه شد. گیت و benchmark باید پس از commit کد و merge main بازتولید شوند. #386 توسط این عامل merge نشده است؛ `origin/main` به `7404bd79…` پیش رفت و merge-tree تعارض docs/benchmark دارد.

کد fail-closed در `7f1290c0f96f949ce6fb92c3cfa87d7826efe068` commit و push شد؛ suite هدفمند storage/handler `41 passed` و mutation اولیه `18/18` کشته شد (SHA منبع پیش/پس `ec0c3b8e05a2b8aea5e4f993784451069431ae405f153f9ea469b6a6eeb9ba90`). `origin/main@7404bd79a6c4cc183fdbbaccfc768caa109ef6e3` در `f3c964c63b8d0dc2f9e87d0bb41c48103527bacb` با حفظ ردیف‌های هر دو طرف ادغام شد؛ هیچ تغییر دستی در truth یا فایل‌های ممنوع نسبت به main نیست. آزمون docs، registry، storage و handler روی tree ادغام‌شده `157 passed`. گام بعد: benchmark واقعی روی commit تمیز پس از این heartbeat، evidence-only commit و تمام gateها/CI SHA تازه؛ اعداد قبلی برای SHA جدید گواه نهایی نیستند.
