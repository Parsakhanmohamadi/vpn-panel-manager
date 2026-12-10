# سازگاری API پنل‌ها

قراردادها با مرور ایستای Backend و Frontend در commitهای زیر بررسی شده‌اند. وضعیت تست Mock برای هر سه نسخه «اجرا نشده» و وضعیت Integration Test برای هر سه نسخه «اجرا نشده» است. هیچ درخواست عملیاتی به پنل ارسال نشده است. مسیرهای جدول‌ها نسبت به Web Base Path هستند و پیشوند سفارشی پنل باید حفظ شود.

| پنل | نسخه | Commit بررسی‌شده |
| --- | --- | --- |
| 3X-UI Sanaei | [v2.9.4](https://github.com/MHSanaei/3x-ui/tree/v2.9.4) | `50603fd43005e45f0cf56585f67708b9c5fb050c` |
| 3X-UI Sanaei | [v3.4.2](https://github.com/MHSanaei/3x-ui/tree/v3.4.2) | `f3a57d4c57fbcae94414138de42b7ef11dc513c8` |
| PasarGuard | [v5.6.0](https://github.com/PasarGuard/panel/tree/v5.6.0)، مبنای تحقیق تا اعلام نسخهٔ نصب‌شده | `2b75db15cb0019a00252c59f9d1c34e6082a121f` |

## ثنایی v2.9.4

| عملیات | مسیر | قرارداد مشاهده‌شده |
| --- | --- | --- |
| شروع نشست | `POST /login` | `username`، `password` و هنگام فعال بودن 2FA، `twoFactorCode` به شکل JSON یا فرم. کوکی `3x-ui` با Path برابر پیشوند و عمر قابل تنظیم. موفقیت با `success` و سپس یک خواندن احراز‌شده بررسی شود. |
| تشخیص 2FA | `POST /getTwoFactorEnable` | نتیجهٔ بولی در `obj` در پاسخ موفق. |
| سنجش اتصال | `GET /panel/api/server/status` | مسیر احراز‌شده و پاسخ JSON پنل. میان‌افزار API به درخواست بدون نشست `404` می‌دهد، بنابراین این کد به‌تنهایی دلیل خطای احراز هویت را مشخص نمی‌کند. |
| آمار Outbound | `GET /panel/xray/getOutboundsTraffic` | مسیر داخلی داشبورد با کوکی. پاسخ موفق با `success: true` و `obj` شامل ردیف‌های `id`، `tag`، `up`، `down` و `total`. نشست نامعتبر در درخواست AJAX پاسخ `401` می‌گیرد و در مسیر عادی ممکن است Redirect شود. |

استفاده از کوکی مستقیماً در کد تأیید شد. مسیر Outbound زیر گروه UI ثبت شده است و میان‌افزار این نسخه برای این مسیر ورود با Bearer ارائه نمی‌کند. شکست ورود در کد بالادستی این نسخه می‌تواند رمز ارسالی را در لاگ پنل ثبت و به مسیر اعلان ورود منتقل کند. تلاش خودکار تکراری با اعتبارنامهٔ ردشده باید متوقف شود. در حالت 2FA، ورود مجدد بدون عامل دوم نیازمند تصمیم طراحی است. [ورود](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/controller/index.go) · [ثبت مسیرهای UI](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/controller/xui.go) · [میان‌افزار UI](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/controller/base.go) · [کنترلر API](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/controller/api.go) · [داشبورد Outbounds](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/html/xray.html)

خود پنل، در Job ثبت ترافیک، شمارنده‌های Xray را با `GetTraffic(true)` برداشت می‌کند و افزایش‌ها را به دیتابیس اضافه می‌کند. مسیر HTTP آمار صرفاً ردیف‌های ذخیره‌شده را می‌خواند. در راه‌اندازی مجدد عادی با همان دیتابیس، ردیف‌های ثبت‌شده حفظ می‌شوند و مقدار ثبت‌نشدهٔ آخرین فاصلهٔ نمونه‌برداری ممکن است از دست برود. [Job](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/job/xray_traffic_job.go) · [برداشت Xray](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/service/xray.go) · [ذخیرهٔ آمار](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/service/outbound.go)

## ثنایی v3.4.2

| عملیات | مسیر | قرارداد مشاهده‌شده |
| --- | --- | --- |
| تهیهٔ توکن CSRF | `GET /csrf-token` | نشست اولیه و پاسخ JSON با `success: true` و رشتهٔ توکن در `obj`. |
| ورود با نام کاربری و رمز | `POST /login` | همان فیلدهای فرم یا JSON نسخهٔ ۲، با کوکی همان نشست و سرآیند `X-CSRF-Token`. برای نشست منقضی، جریان ورود دوباره اجرا شود. |
| سنجش اتصال | `GET /panel/api/server/status` | مسیر احراز‌شده، با بررسی پاسخ JSON پنل. |
| آمار Outbound | `GET /panel/api/xray/getOutboundsTraffic` | مسیر مستند در OpenAPI و مصرف‌شده در داشبورد. کوکی یا `Authorization: Bearer …` با توکن API معتبر. پاسخ با `success: true` و ردیف‌های `id`، `tag`، `up`، `down`، `total` در `obj`. |

توکن API از تنظیمات امنیت پنل تهیه می‌شود و طبق OpenAPI دسترسی کامل مدیریتی دارد. مسیر stats می‌تواند با نشست معمولی نیز کار کند. میان‌افزار API برای درخواست AJAX فاقد احراز هویت `401` و در حالت دیگر `404` برمی‌گرداند. Backend برای گواهی هویت کلاینتِ تأیید‌شده نیز مسیر احراز هویت دارد. مستندات پروژه پشتیبانی از CA سفارشی برای اعتبارسنجی گواهی سرور را جدا از mTLS دنبال می‌کنند. [OpenAPI](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/frontend/public/openapi.json) · [ورود و CSRF](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/web/controller/index.go) · [احراز هویت API](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/web/controller/api.go) · [داشبورد](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/frontend/src/hooks/useXraySetting.ts)

Job داخلی `QueryStats` را با `Reset_: false` فراخوانی می‌کند و اختلاف با نمونهٔ قبلی را ذخیره می‌کند. اولین مشاهده و کاهش مقدار فقط خط مبنا را تعیین می‌کنند. Restart هسته، خط مبنای حافظه را پاک می‌کند و در حالت عادی روی همان دیتابیس مقادیر ثبت‌شده باقی می‌مانند. مقدار ثبت‌نشدهٔ پیش از Restart و اولین نمونهٔ هستهٔ جدید ممکن است در آمار تجمعی ثبت نشود. [نمونه‌برداری Xray](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/xray/api.go) · [راه‌اندازی مجدد هسته](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/web/service/xray.go) · [ذخیرهٔ آمار](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/web/service/outbound/outbound.go)

### معنای آمار در هر دو نسخه

- `up` و `down` اعداد صحیح در واحد بایت‌اند و پنل `total = up + down` را ذخیره می‌کند. نمونهٔ ساختاری بر اساس مدل سورس: `{"success":true,"msg":"","obj":[{"id":1,"tag":"example","up":100,"down":200,"total":300}]}`. از `total` معتبر یک بار استفاده شود. نبودن `total` فقط وقتی با جمع جبران شود که هر دو جهت معتبر باشند. تناقض بین فیلدها باید گزارش شود.
- شمارنده تجمعی، در چرخهٔ دادهٔ ذخیره‌شده از شروع جمع‌آوری یا آخرین صفرسازی، بدون timestamp شروع، پایان، reset یا تازگی در پاسخ است. Reset صریح، هر سه شمارندهٔ ذخیره‌شده را صفر می‌کند. زمان خواندن ربات با شروع دوره یا آخرین به‌روزرسانی شمارنده فرق دارد.
- مسیر آماری ردیف‌های موجود دیتابیس را برمی‌گرداند. یک Outbound تازه یا بدون نمونه ممکن است ردیف نداشته باشد و یک ردیف قدیمی ممکن است همچنان وجود داشته باشد. سوییچ‌های `statsOutboundUplink` و `statsOutboundDownlink` در قالب پیش‌فرض پنل غیرفعال‌اند. خروجی خالی، ردیف غایب یا JSON نامعتبر باید به‌صورت آمار ناموجود نمایش داده شود. صفر موجود در پاسخ معتبر فقط مقدار ثبت‌شدهٔ پنل را نشان می‌دهد.
- شناسهٔ ترافیک برای انتخاب پیش‌فرض همان `tag` در محدودهٔ پنل است. دسته‌های Direct و Block نباید خودکار وارد مجموع شوند. از آمار Inbound برای پر کردن خلأ استفاده نشود.
- مسیر تنظیمات Outbound که داشبورد برای نمایش موجودی استفاده می‌کند، هنگام یافتن قالب قدیمی ممکن است دادهٔ تنظیمات را بازنویسی کند. از `POST /panel/xray/` در نسخهٔ ۲ و `POST /panel/api/xray/` در نسخهٔ ۳ برای شمارش یا کشف منابع ربات استفاده نشود. مسیر `GET /panel/api/server/getConfigJson` نیز در هر دو نسخه هنگام ساخت پیکربندی، `AddTraffic(nil, nil)` را در سرویس Inbound اجرا می‌کند و پیکربندی کامل حاوی داده‌های حساس را برمی‌گرداند. این مسیر هم از گزینه‌های خواندن ربات کنار گذاشته می‌شود. تا تأیید مسیر خواندنی مناسب، قابلیت انتخاب به تگ‌هایی محدود است که ردیف آماری دارند.
- آزمون واقعی لازم: Base Path سفارشی، شکست و انقضای نشست، 2FA، حالت آمار غیرفعال، تگ بدون ردیف و تگ حذف‌شده، تطبیق جهت و مجموع با ترافیک کنترل‌شده و حفظ ردیف‌های دیتابیس پس از Restart. Reset فقط در دادهٔ آزمایشی و برای مقایسهٔ قبل و بعد مشاهده شود.

[مدل نسخهٔ ۲](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/database/model/model.go) · [مدل نسخهٔ ۳](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/database/model/model.go) · [کنترلر تنظیمات نسخهٔ ۲](https://github.com/MHSanaei/3x-ui/blob/50603fd43005e45f0cf56585f67708b9c5fb050c/web/controller/xray_setting.go) · [کنترلر تنظیمات نسخهٔ ۳](https://github.com/MHSanaei/3x-ui/blob/f3a57d4c57fbcae94414138de42b7ef11dc513c8/internal/web/controller/xray_setting.go)

## پاسارگارد v5.6.0

| عملیات | مسیر | قرارداد مشاهده‌شده |
| --- | --- | --- |
| ورود | `POST /api/admin/token` | فرم OAuth2 با `username` و `password`. خروجی `access_token` و `token_type: "bearer"`. JWT با عمر قابل تنظیم و پیش‌فرض ۱۴۴۰ دقیقه. در این پاسخ Refresh Token وجود ندارد. اعتبارنامهٔ نامعتبر `401` و حساب غیرفعال `403`. |
| حساب جاری و سنجش اتصال | `GET /api/admin` | مدل `AdminDetails` برای هویت احراز‌شده و متریک‌های همان حساب. در صورت نداشتن مجوز فهرست، می‌توان حساب جاری با `id` معتبر را با برچسب «فقط حساب جاری» نشان داد. |
| فهرست و مصرف متناسب با صفحهٔ Admins | `GET /api/admins` | نیازمند `admins:read`، با فیلتر و صفحه‌بندی `offset` و `limit`. پاسخ با `admins` و شمارنده‌های `total`، `active`، `disabled`، `limited`. هر ردیف شامل `id`، `username`، `used_traffic`، `lifetime_used_traffic` و `data_limit` است. |
| فهرست سبک | `GET /api/admins/simple` | نیازمند `admins:read_simple`، دارای `id` و `username` و بدون متریک مصرف. |
| سری زمانی مصرف | `GET /api/admin/by-id/{admin_id}/usage` | نیازمند `admins:read` و کنترل دسترسی به حساب هدف، با پارامترهای دوره، زمان و Node. منبع گزارش نموداری است و با ستون مصرف صفحهٔ Admins قرارداد متفاوتی دارد. |

داشبورد، ستون مصرف را از `used_traffic` و مصرف مادام‌العمر را جداگانه از `lifetime_used_traffic` پر می‌کند. `used_traffic` شمارندهٔ بایت دورهٔ جاری از ابتدا یا آخرین صفرسازی ادمین است. `data_limit` سقف است. ریست ادمین مقدار قبلی را برای همان `admin_id` ثبت و شمارندهٔ جاری را صفر می‌کند. مقدار مادام‌العمر جمع شمارندهٔ جاری و مقادیر ثبت‌شده هنگام صفرسازی است. Restart عادی با همان دیتابیس شمارندهٔ ذخیره‌شده را صفر نمی‌کند. پاسخ فهرست timestamp آغاز دورهٔ هر ردیف را ندارد. فیلد غایب یا null در ربات معادل آمار ناموجود است. تابع نمایش داشبورد از ضریب ۱۰۲۴ استفاده می‌کند حتی وقتی برچسب `GB` است. مقایسه با داشبورد باید با مقدار خام یا مبنای باینری انجام شود. [مدل‌ها](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/models/admin.py) · [CRUD و Reset](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/db/crud/admin.py) · [ستون مصرف داشبورد](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/dashboard/src/features/admins/components/columns.tsx) · [نمایش بایت](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/dashboard/src/utils/formatByte.ts)

ثبت مصرف، نمونهٔ هر کاربر را پس از اعمال ضریب Node به `User.admin_id` فعلی منتسب می‌کند. این مسیر مصرف فرزندان را به یک ردیف والد اضافه نمی‌کند. می‌شود ردیف‌های قابل مشاهده و معتبر با شناسهٔ یکتا را به‌عنوان مجموع شمارنده‌های انتخاب‌شده جمع کرد. انتقال کاربر، دوره‌های Reset متفاوت و همپوشانی میان پنل‌ها می‌توانند برداشت از مجموع را تغییر دهند. مجموع را به‌عنوان مصرف یکتای شبکه یا مصرف یک دورهٔ یکسان نمایش نده. [ثبت آمار](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/jobs/record_usages.py)

فهرست برای غیر Owner حساب‌های Owner را حذف می‌کند. `total` تعداد رکوردهای قابل مشاهده با فیلتر جاری است. انتخاب «همه» روی تمام صفحات قابل مشاهده اعمال شود و هر ID ذخیره‌شده هنگام استفاده دوباره اعتبارسنجی شود. ورود جدید فقط هنگام نیاز انجام شود. کد ورود می‌تواند رویداد اعلان پنل بسازد و در صورت شکست، گذرواژهٔ ارسالی به تابع اعلان منتقل می‌شود و در صورت فعال بودن اعلان ورود و مقصد مربوط، می‌تواند به تلگرام یا دیسکورد پنل ارسال شود. در تست واقعی باید اثر تنظیمات اعلان بررسی شود. [مسیرها](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/routers/admin.py) · [عملیات و محدودهٔ فهرست](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/operation/admin.py) · [احراز هویت و RBAC](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/routers/authentication.py) · [JWT](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/utils/jwt.py) · [اعلان تلگرام](https://github.com/PasarGuard/panel/blob/2b75db15cb0019a00252c59f9d1c34e6082a121f/app/notification/telegram/admin.py)

آزمون واقعی لازم: حساب Owner و حساب محدود، بیش از یک صفحه، یک حساب قابل مشاهده، حساب حذف‌شده، انقضا یا ابطال توکن، مقایسهٔ مقدار خام با داشبورد، ضریب Node، انتقال کاربر و رفتار جاری و مادام‌العمر پس از Reset.

## قواعد گزارش و دسترسی برای پیاده‌سازی بعدی

- فقط منابع تأییدشده و انتخاب‌شده را با کلید `(panel_id, source_type, source_identifier)` به‌صورت یکتا جمع کن. این کلید تکرار انتخاب را حذف می‌کند. تشخیص عبور یک ترافیک از چند مسیر یا چند پنل به دادهٔ اضافه نیاز دارد.
- مقدار خام را به صورت بایت صحیح نگه دار. پیشنهاد برای مبنای پیش‌فرض گزارش و تعرفه، GB ده‌دهی است. در حالت باینری برچسب GiB نمایش داده شود. تبدیل و محاسبهٔ هزینه با Decimal و گرد کردن هنگام نمایش انجام شود.
- منبع، زمان خواندن و معنای دوره را نشان بده. مجموع شمارنده‌هایی با دوره‌های متفاوت یا نامشخص باید با توضیح محدودیت همراه باشد. عدد ناقص فقط مجموع داده‌های معتبر است.
- HTTPS با راستی‌آزمایی گواهی و امکان CA سفارشی، حفظ Base Path، Redirect تحت کنترل، اعتبارسنجی مقصد و کنترل DNS و IP برای جلوگیری از SSRF. دسترسی Private IP فقط با تنظیم محدود و صریح. اطلاعات ورود و نشست در پیام خطا و لاگ نباشند.
- در مراحل Adapter برای پاسخ معتبر، نبود آمار، نشست منقضی و مجوز محدود نمونه‌های Mock بر اساس همین مدل‌ها تهیه شوند. تأیید نهایی سازگاری به اجرای تست یکپارچه روی همان تگ نیاز دارد.
