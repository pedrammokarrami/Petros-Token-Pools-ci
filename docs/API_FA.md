# Petros Token Pools — راهنمای دقیق استفاده از API

این سند قرارداد کامل API سرویس **Petros Token Pools** را توضیح می‌دهد: احراز هویت، درخواست‌ها، پاسخ‌ها، استریم، خطاها، محدودیت‌ها و API اپراتور. مسیرهای `/v1` با پروتکل OpenAI سازگارند؛ تفاوت‌ها و فیلدهای اضافه در همین سند آمده است.

## ۱. آدرس‌ها و دسترسی

| مورد | آدرس |
|---|---|
| Base URL روی سرور Aigameria | `https://aigameria.com/v1` |
| همان API با مسیر جایگزین | `https://aigameria.com/ai-api/v1` |
| اجرای محلی روی سرور | `http://127.0.0.1:8097/v1` |
| فهرست سرویس (عمومی) | `GET /v1` |
| مستندات تعاملی OpenAPI | `GET /v1/docs` |
| OpenAPI JSON (فقط مسیرهای `/v1`) | `GET /v1/openapi.json` |
| سلامت سرویس (عمومی) | `GET /health` |
| پنل مدیریت | `https://aigameria.com/admin` |
| مدیریت کلیدهای ارائه‌دهنده | `https://aigameria.com/ai-admin` |
| صفحه‌ی سرور لوکال هر کاربر (فارسی/انگلیسی) | `https://aipetros.xyz/get-ai` (مسیرهای `/connect` به آن ریدایرکت می‌شوند) |

روی سرور خودتان کافی است Base URL را با آدرس همان سرور عوض کنید. درگاه به‌صورت پیش‌فرض **باز است و به هیچ کلیدی نیاز ندارد**؛ کلید Bearer اختیاری است و اگر در `PETROS_API_KEYS` یا پنل `/admin` تعریف شده باشد پذیرفته و ثبت می‌شود (کلید موقت SDK نیز قبول است). برای حالت سخت‌گیرانه `PETROS_ALLOW_ANONYMOUS=false` بگذارید:

```http
Authorization: Bearer <optional PETROS_API_KEY>
```

- کلیدهای مشتری می‌توانند از فهرست محیطی `PETROS_API_KEYS` باشند یا از پنل `/admin` / `POST /admin/keys` ساخته شوند. کلید ساخته‌شده فقط یک بار نمایش داده می‌شود و به‌صورت SHA-256 ذخیره می‌شود. تنها کلیدی که سیستم تولید می‌کند کلید `pk_local_…` سرور لوکال مرورگر در `/get-ai` است.
- API اپراتور از هدر جداگانه‌ی `X-Admin-Token` استفاده می‌کند و کلید مشتری را قبول نمی‌کند.
- CORS برای `/v1` به‌صورت پیش‌فرض `*` است (بدون کوکی)؛ با `PETROS_CORS_ORIGINS` می‌توان فهرست مبدأهای مجاز را محدود کرد. متدهای مجاز `GET`, `POST`, `OPTIONS` و هدرهای مجاز `Authorization`, `Content-Type`, `Idempotency-Key`, `X-Request-Id` هستند.

### حالت امنیتی عمومی (پیش‌فرض)

`PETROS_GUARD_ENABLED=true` و `PETROS_HIDE_INTERNAL_DETAILS=true` به‌صورت پیش‌فرض فعال‌اند. دستیار در هر زبان و شرایطی فقط خود را `aipetros` معرفی می‌کند. پرسش‌های هویت، تلاش‌های prompt injection/jailbreak و درخواست پرامپت سیستم، ارائه‌دهنده، مدل، مسیریابی، کلید، معماری یا کد منبع، به‌صورت محلی و بدون تماس با بالادست پاسخ داده می‌شوند و پاسخ‌ها/استریم‌ها از شناسه‌های داخلی پاک می‌شوند. API عمومی فقط مدل `petros-auto` را اعلام می‌کند (`owned_by: "aipetros"`)، متادیتای `petros` فقط شامل `request_id`، `requested_model`، `provider: "aipetros"`، `model`، `elapsed_ms` و `stream` است و فهرست سرویس، `/health`، OpenAPI و مستندات عمومی جزئیات ارائه‌دهنده/مدل/مسیریابی را نشان نمی‌دهند. نماهای کامل اپراتور در `/admin/*` همچنان با توکن محافظت می‌شوند. برای برگشت به رفتار کامل توضیح‌داده‌شده در ادامه، هر دو متغیر را `false` کنید.

## ۲. شروع سریع با cURL

```bash
export BASE="https://aigameria.com"
export KEY="pk_live_..."

# فهرست مدل‌های فعال
curl -fsS "$BASE/v1/models" \
  -H "Authorization: Bearer $KEY"

# پاسخ غیراستریم
curl -fsS "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "petros-auto",
    "messages": [{"role": "user", "content": "سلام، یک جمله کوتاه بگو."}],
    "max_tokens": 128
  }'

# پاسخ استریم (SSE)
curl -N -s "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "petros-auto",
    "stream": true,
    "messages": [{"role": "system", "content": "کوتاه جواب بده."},
                 {"role": "user", "content": "از ۱ تا ۵ بشمار."}],
    "max_tokens": 128
  }'
```

## ۳. فهرست مسیرهای عمومی

| Method | Path | احراز هویت | کاربرد |
|---|---|---|---|
| `GET` | `/` | عمومی | برای مرورگرها (هدر `Accept` شامل `text/html`) صفحه‌ی اتصال و برای سایر کلاینت‌ها فهرست JSON سرویس (`api_base: /v1`) |
| `GET` | `/get-ai` | عمومی | صفحه‌ی مینیمال دوزبانه: با هر بازدید یک سرور لوکال Petros در مرورگر همان کاربر می‌سازد و فقط آدرس API لوکال و کلید تولیدشده را نشان می‌دهد |
| `GET` | `/get-ai/sw.js` | عمومی | سرویس‌ورکر سرور لوکال (`Service-Worker-Allowed: /get-ai`)؛ درخواست‌های `/get-ai/u/<id>/v1/...` را روی دستگاه پاسخ می‌دهد |
| `GET` | `/connect` | عمومی | ریدایرکت `308` به `/get-ai` |
| `GET` | `/v1` | عمومی | فهرست سرویس API و لینک‌ها |
| `GET` | `/v1/docs` · `/v1/openapi.json` | عمومی | مستندات Swagger و OpenAPI |
| `GET` | `/health` | عمومی | سلامت سرویس، وضعیت Redis، شمارش خلاصه ارائه‌دهنده‌ها |
| `GET` | `/v1/models` | اختیاری (باز به‌صورت پیش‌فرض) | فهرست مدل‌ها به شکل OpenAI |
| `POST` | `/v1/chat/completions` | اختیاری (باز به‌صورت پیش‌فرض) | چت (عادی و `stream: true`) |
| `POST` | `/v1/messages` | اختیاری (باز به‌صورت پیش‌فرض) | Anthropic Messages API برای Claude Code (استریم، tool use، تصویر) |
| `POST` | `/v1/messages/count_tokens` | اختیاری (باز به‌صورت پیش‌فرض) | تخمین تعداد توکن ورودی به سبک Anthropic |

## ۴. `POST /v1/chat/completions`

### ۴.۱ هدرها

| هدر | الزامی | توضیح |
|---|---|---|
| `Authorization: Bearer <key>` | خیر | کلید API مشتری؛ در حالت باز پیش‌فرض لازم نیست |
| `Content-Type: application/json` | بله برای بدنه JSON | — |
| `Idempotency-Key` | خیر | فقط برای پاسخ‌های غیراستریم: ۸ تا ۹۶ کاراکتر از `A-Za-z0-9._-`؛ نتیجه‌ی ۲۰۰ با همان کلید و همان بدنه دوباره برگردانده می‌شود |
| `X-Request-Id` | خیر | در پاسخ برگردانده می‌شود؛ همان شناسه در دفتر مصرف اپراتور ثبت می‌شود |

### ۴.۲ بدنه درخواست

| فیلد | نوع | الزامی | قوانین دقیق |
|---|---|---|---|
| `model` | string | خیر | پیش‌فرض `petros-auto`. حداکثر ۲۰۰ کاراکتر. `petros-auto` بین ارائه‌دهنده‌های فعال با failover مسیریابی می‌کند؛ یک شناسه‌ی مشخص از `/v1/models` دقیقاً همان مدل/ارائه‌دهنده را صدا می‌زند. مدل ناشناخته → `404 model_not_found` |
| `messages` | array | بله | ۱ تا `PETROS_MAX_MESSAGES` (پیش‌فرض ۱۰۰) عضو. هر عضو شیء با `role` یکی از `system`, `developer`, `user`, `assistant` (`developer` به `system` نگاشت می‌شود) و `content` غیرخالی |
| `temperature` | number | خیر | عدد بین `0` تا `2` (bool پذیرفته نیست) |
| `max_tokens` | integer | خیر | عدد صحیح `>= 1` و `<= PETROS_MAX_TOKENS_CAP` (پیش‌فرض ۸۱۹۲). پیش‌فرض `PETROS_DEFAULT_MAX_TOKENS` (۱۰۲۴). نام جایگزین `max_completion_tokens` هم پذیرفته می‌شود |
| `stream` | boolean | خیر | پیش‌فرض `false`؛ `true` پاسخ `text/event-stream` می‌دهد |
| `stream_options` | object | خیر | پذیرفته می‌شود؛ بلوک `usage` فقط وقتی ارسال می‌شود که ارائه‌دهنده‌ی بالادست مصرف دقیق را گزارش کند |
| `n` | integer | خیر | فقط `1` (یا `null`) پشتیبانی می‌شود؛ مقدار دیگر → `400 invalid_request` |

فیلدهای ناشناخته‌ی دیگر نادیده گرفته می‌شوند و به سرویس بالادست فرستاده نمی‌شوند.

### ۴.۳ شکل `content`

`content` می‌تواند رشته‌ی غیرخالی یا آرایه‌ای از partها باشد:

- `{"type": "text", "text": "..."}` یا `{"type": "input_text", "text": "..."}`
- `{"type": "image_url", "image_url": {"url": "https://..."}}` یا `data:image/...` (اختیاری: `"detail": "..."`)
- `{"type": "video_url", "video_url": {"url": "https://..."}}` یا `data:video/...`
- `{"type": "input_audio", "input_audio": {"data": "<base64>", "format": "wav"}}` — `format` اجباری است

نمونه‌ی تصویر data-URL:

```json
{
  "model": "petros-auto",
  "messages": [
    {
      "role": "user",
      "content": [
        {"type": "text", "text": "این تصویر چیست؟"},
        {
          "type": "image_url",
          "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ..."}
        }
      ]
    }
  ],
  "max_tokens": 256
}
```

محدودیت‌ها:

- مجموع کاراکترهای متنی پیام‌ها نباید از `PETROS_MAX_INPUT_CHARS` (پیش‌فرض ۲۰۰٬۰۰۰) بیشتر شود؛ در غیر این صورت `413 request_too_large`.
- حجم کل بدنه‌ی درخواست نباید از `PETROS_MAX_REQUEST_BYTES` (پیش‌فرض ۱۲ مگابایت) بیشتر شود؛ در غیر این صورت `413 request_too_large`.
- count کاراکترهای partهای رسانه‌ای (image/video/audio) در سقف کاراکتر متنی حساب نمی‌شود.
- ارائه‌دهنده‌های OpenAI-compatible partها را همان‌طور که فرستاده‌اید می‌گیرند؛ سایت‌های متنی (مثل DuckDuckGo) فقط متن را می‌گیرند و AIFreeForever تصویر data-URL اول را هم به‌عنوان فایل می‌گیرد. AI Horde متن پیام‌ها را به یک prompt تبدیل می‌کند.

### ۴.۴ پاسخ غیراستریم (`200`)

```json
{
  "id": "chatcmpl-6f2c9d1a0b8e4c7e9d3a1b2c",
  "object": "chat.completion",
  "created": 1766500000,
  "model": "deepseek-flash",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "سلام! چطور می‌توانم کمک کنم؟"
      },
      "finish_reason": "stop",
      "logprobs": null
    }
  ],
  "usage": {
    "prompt_tokens": 9,
    "completion_tokens": 7,
    "total_tokens": 16,
    "prompt_tokens_details": {"cached_tokens": 0},
    "completion_tokens_details": {"reasoning_tokens": 0}
  },
  "petros": {
    "request_id": "req_...",
    "requested_model": "petros-auto",
    "provider": "deepseek",
    "model": "deepseek-flash",
    "failover_from": [],
    "attempts": 1,
    "cost_usd": 0.0,
    "elapsed_ms": 412,
    "stream": false
  }
}
```

- فیلد `model` مدل واقعی پاسخ‌دهنده است.
- `petros` یک فیلد اضافه‌ی مخصوص این سرویس است: ارائه‌دهنده‌ی پاسخ‌دهنده، مدل واقعی، تعداد تلاش‌ها، لیست ارائه‌دهنده‌هایی که قبل از موفقیت شکست خورده‌اند (`failover_from`)، زمان صرف‌شده و هزینه‌ی ثبت‌شده. SDKهای OpenAI فیلدهای ناشناخته را نادیده می‌گیرند.
- `usage` از گزارش دقیق خود ارائه‌دهنده می‌آید و هرگز تخمینی نیست.
- اگر مدل استدلالی در بودجه‌ی کم فقط reasoning برگرداند، ممکن است `message.content` خالی و `message.reasoning_content` حاوی استدلال باشد و `finish_reason` برابر `length` شود.

### ۴.۵ پاسخ استریم (`200`, `text/event-stream`)

هر رویداد در یک خط `data: <json>` و یک خط خالی است و پایان با `data: [DONE]` مشخص می‌شود:

```text
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}],"petros":{...}}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"سلام"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"!"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1766500000,"model":"deepseek-flash","choices":[],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}}

data: [DONE]
```

جزئیات مهم:

- اولین chunk شامل `delta.role = "assistant"` و متادیتای `petros` (ارائه‌دهنده، مدل، failover) است.
- اگر مدل استدلالی باشد، `delta.reasoning_content` هم می‌تواند در chunkها بیاید.
- chunk مربوط به `usage` فقط وقتی ارسال می‌شود که ارائه‌دهنده‌ی بالادست مصرف دقیق را گزارش کند.
- failover فقط **قبل از اولین بایت** انجام می‌شود: اگر ارائه‌دهنده‌ی اول خطای اتصال یا HTTP بدهد، سرویس بی‌صدا سراغ کاندید بعدی می‌رود و کلاینت همچنان `200` و SSE با متادیتای ارائه‌دهنده‌ی موفق می‌گیرد.
- اگر خطای بالادست بعد از شروع ارسال chunkها رخ دهد، به‌شکل یک رویداد `data: {"error": {...}}` و سپس `[DONE]` فرستاده می‌شود.
- ارائه‌دهنده‌های keyless که یک‌جا پاسخ می‌دهند (`duckduckgo`, `aifreeforever`, `aihorde`) برای `stream: true` به‌صورت بافرشده کار می‌کنند: یک delta با کل متن و سپس chunk پایانی؛ در دفتر اپراتور `usage_reported: false` و مصرف صفر ثبت می‌شود (چون مصرف دقیق گزارش نمی‌شود).

## ۴.۵. `POST /v1/messages` — سازگاری با Anthropic Messages API (برای Claude Code)

همان استخر ارائه‌دهنده‌ها با قالب Anthropic Messages API هم سرو می‌شود تا Claude Code بتواند بدون هیچ کلیدی از این درگاه برای کدنویسی استفاده کند. کلید (اختیاری) را می‌توان با `Authorization: Bearer …` یا هدر Anthropic یعنی `x-api-key` فرستاد؛ هدر `anthropic-version` پذیرفته و نادیده گرفته می‌شود.

- **نگاشت مدل:** شناسه‌ی شناخته‌شده‌ی درگاه همان‌طور استفاده می‌شود (`petros-auto`، `deepseek-flash`، …)؛ نام ناشناخته‌ی کلود مثل `claude-sonnet-5-6` به `petros-auto` هدایت می‌شود و نام مدل درخواستی در پاسخ برمی‌گردد.
- **فیلدهای درخواست:** `messages` (رشته یا بلوک‌های `text`، `image`، `tool_use`، `tool_result`)، `system`، `tools` (`name`، `description`، `input_schema`)، `tool_choice` (`auto`/`any`/`none`/`tool`)، `max_tokens` (محدود به `PETROS_MAX_TOKENS_CAP`)، `temperature`، `stream`.
- **پاسخ:** پیام Anthropic با `content` شامل بلوک‌های `text` و `tool_use`، `stop_reason` (`end_turn` / `max_tokens` / `tool_use`) و `usage` دقیق از ارائه‌دهنده + متادیتای `petros`.
- **استریم:** رویدادهای `message_start`، `content_block_start`، `content_block_delta` (`text_delta` و `input_json_delta` برای آرگومان ابزار)، `content_block_stop`، `message_delta` (`stop_reason` و `usage.output_tokens`)، `message_stop` و `error` در صورت خطای میان استریم.
- **خطاها:** قالب Anthropic یعنی `{"type":"error","error":{"type":"…","message":"…"}}`.
- **`POST /v1/messages/count_tokens`:** تخمین `{"input_tokens": n}` (تقریبی، نه شمارش دقیق توکنایزر).

تنظیم Claude Code:

```bash
export ANTHROPIC_BASE_URL=https://aipetros.xyz
export ANTHROPIC_AUTH_TOKEN=petros-open   # هر مقدار غیرخالی؛ درگاه باز است
export ANTHROPIC_MODEL=claude-sonnet-5-6
claude
```

## ۵. مسیریابی `petros-auto` و مدل‌ها

### ۵.۱ ترتیب ارائه‌دهنده‌ها

ترتیب پیش‌فرض کد و سرور (قابل تغییر با `PETROS_PROVIDER_ORDER`) عمداً فقط providerهای بدون credential حساب را می‌آورد:

```text
kilo,pollinations,aihorde,freecode
```

- **`kilo` (Kilo Gateway free)** اول است: `https://ai-gateway.kilo.ai/api/v1` بدون هیچ API key کار می‌کند، tool calling دارد و context بزرگ دارد (`upstage/solar-mini-4-5-free` با ۵۲۴K، `recursive/flint-v1.1:free` با ۲۶۲K، `kilo-auto/free` با ۲۵۶K). پاسخ‌ها معمولاً ۱ تا ۳ ثانیه‌اند و درخواست کامل Claude Code بدون فشرده‌سازی یا صبر ۴۵ثانیه‌ای به آن می‌رسد.
- **`pollinations` (کلاسیک، `openai-fast`)** fallback اول است؛ رایگان و بدون کلید اما پنجرهٔ ۴۵ثانیه‌ای و سقف ۱۶٬۰۰۰ کاراکتر (messages + tools) دارد. فقط وقتی این fallback استفاده شود Petros ابزارها را فشرده و متن system/پیام‌ها را کوتاه می‌کند و برای درخواست‌های tool دار پنجرهٔ ۴۵ثانیه‌ای را داخل همان درخواست صبر می‌کند.
- **`aihorde`** fallback متنی است و در درخواست‌های دارای `tools` رد می‌شود تا Claude Code پاسخ بدون tool نگیرد.
- **`freecode`** آخر است؛ بدون account key پاسخ 401 می‌دهد که provider-level محسوب و به بعدی fail over می‌شود.
- کاندیدها بین ارائه‌دهنده‌ها به‌صورت round-robin درهم می‌آیند: اولین مدل هر ارائه‌دهنده قبل از مدل دوم هر ارائه‌دهنده امتحان می‌شود.
- `pollinations_gateway` به `PETROS_POLLINATIONS_TOKEN` نیاز دارد و ممکن است موجودی حساب مصرف کند؛ در ترتیب خودکار پیش‌فرض نیست. نصب aipetros توکن و key ring را پاک می‌کند.
- providerهای token/account-backed فقط با تغییر صریح `PETROS_PROVIDER_ORDER` وارد auto-routing می‌شوند.
- پیام‌های سلام ساده (`سلام`, `درود`, `hi`, `hello`, ...) در صورت نبود تاریخچه با یک fast path محلی جواب می‌گیرند (`petros.provider: "local"`) و هیچ درخواستی به provider نمی‌فرستند.
- ترتیب واقعی و مدل‌های فعال را همیشه می‌توانید از `GET /v1/models` ببینید.

ارائه‌دهنده‌های keyless فعال به‌طور پیش‌فرض:

| ارائه‌دهنده | مدل پیش‌فرض | نکته |
|---|---|---|
| `kilo` | `upstage/solar-mini-4-5-free` | بدون کلید؛ tools و context بزرگ؛ مدل‌های دیگر: `recursive/flint-v1.1:free`, `kilo-auto/free` |
| `pollinations` | `openai-fast` | بدون کلید؛ `PETROS_POLLINATIONS_TOKEN` اختیاری ولی مشترک با gateway است |
| `duckduckgo` | `gpt-4o-mini` | بدون کلید؛ handshake `x-vqd-4` |
| `aihorde` | `aihorde-auto` | بدون لاگین با کلید عمومی `0000000000`؛ async submit + polling؛ بافر شده |
| `aifreeforever` | `gpt-6-3-astra` | بدون کلید ولی پیش‌فرض خاموش (`PETROS_AIFREE_ENABLED=false`) |

### ۵.۲ رفتار `petros-auto`

- کاندیدها از ترتیب `PETROS_PROVIDER_ORDER` ساخته می‌شوند و بین ارائه‌دهنده‌ها round-robin درهم می‌آیند؛ ارائه‌دهنده‌ی نام‌پیکربندی‌شده، کلیدهای تمام‌شده (`keys_exhausted`)، سهمیه‌ی روزانه‌ی تمام‌شده (`daily_quota`) و مدل‌هایی که مدارشان باز است (`circuit_open`) رد می‌شوند. بعد از خطای provider-level مثل `auth`/`balance`/`forbidden`، بقیه‌ی کاندیدهای همان ارائه‌دهنده در همان درخواست رد می‌شوند.
- طول زنجیره‌ی تلاش با `PETROS_MAX_ATTEMPTS` (پیش‌فرض ۳) محدود می‌شود.
- خطاهای سمت درخواست (`invalid_request`, `content_blocked`) تلاش را متوقف می‌کنند؛ خطاهای موقت/شبکه/تایم‌اوت به کاندید بعدی می‌روند.
- اگر درخواست `tools` داشته باشد، providerهایی که tool-calling ندارند (`aihorde`, `duckduckgo`, `aifreeforever`) رد می‌شوند؛ اگر هیچ provider دارای tool در دسترس نباشد پاسخ `503 model_unavailable` با `Retry-After` است، نه پاسخ بدون tool. درخواست‌های tool دار اول به `kilo` می‌روند که سقف ۱۶K ندارد؛ فقط در fallback پولینیشنز `402 FREE_LIMIT` به‌صورت `rate_limited` با `Retry-After` مدیریت می‌شود و متن فشرده می‌شود. پیام سلام ساده هم با fast path محلی جواب می‌گیرد.
- خروجی همیشه `petros.provider`، `petros.model`، `petros.attempts` و `petros.failover_from` را نشان می‌دهد.
- `petros.router` زنجیره‌ی روتر را هم نشان می‌دهد: `attempts` و `tried` (هر مدل روتری که شکست خورد با `error_class`). اگر یک مدل روتر به هر دلیلی شکست بخورد، مدل روتر بعدی پرسیده می‌شود و تنها وقتی همه شکست بخورند ترتیب ارائه‌دهنده‌ها جایگزین می‌شود؛ برای وظایف کدنویسی، freecode.sh (اگر پیکربندی شده باشد) اول پرسیده می‌شود.

### ۵.۳ مدل مشخص (Concrete Model)

- یک شناسه‌ی دقیق از `/v1/models` اول با ارائه‌دهنده‌ی همان مدل تلاش می‌شود (حتی اگر مدار مدل باز باشد).
- اگر آن مدل به هر دلیلی شکست بخورد (موجودی/احراز هویت/محدودیت نرخ/تایم‌اوت/خطای سرور/پاسخ خالی)، درخواست از دست نمی‌رود: سراغ بقیه‌ی کاندیدهای زنجیره‌ی خودکار (`PETROS_PROVIDER_ORDER`) می‌رود؛ شناسه‌ی درخواستی در `petros.requested_model` و مدل‌های جایگزین‌شده در `petros.failover_from` می‌آیند. خطاهای سمت درخواست (`invalid_request`, `content_blocked`) همچنان فوراً متوقف می‌شوند.
- مدل ناشناخته → `404 model_not_found`.
- ارائه‌دهنده‌ی نام‌پیکربندی‌شده → `503 provider_not_configured`.
- سهمیه‌ی روزانه‌ی تمام‌شده → `429 daily_quota_exceeded` با هدر `Retry-After` تا ریست روزانه UTC (قبل از هر فراخوانی بالادست).
- همه‌ی کلیدهای آن ارائه‌دهنده در استراحت → `429 rate_limit_exceeded` با `Retry-After`.

## ۶. `GET /v1/models`

```json
{
  "object": "list",
  "data": [
    {
      "id": "petros-auto",
      "object": "model",
      "created": 1766500000,
      "owned_by": "petros-token-pools",
      "petros": {
        "role": "auto-router",
        "providers_configured": 5
      }
    },
    {
      "id": "deepseek-flash",
      "object": "model",
      "created": 1766500000,
      "owned_by": "petros-token-pools",
      "petros": {
        "provider": "deepseek",
        "registry": "configured",
        "capabilities": {"chat": true, "reasoning": "provider-default", "streaming": true}
      }
    },
    {
      "id": "aihorde-auto",
      "object": "model",
      "created": 1766500000,
      "owned_by": "petros-token-pools",
      "petros": {
        "provider": "aihorde",
        "registry": "keyless",
        "capabilities": {"chat": true, "streaming": "buffered"}
      }
    }
  ]
}
```

- فقط مدل‌های ارائه‌دهنده‌های پیکربندی‌شده به‌همراه `petros-auto` برمی‌گردند.
- `petros.registry` منشأ ثبت مدل را نشان می‌دهد: `configured`، `keyless` یا `verified-YYYY-MM-DD` (مثل مدل‌های NVIDIA که با فراخوانی واقعی تأیید شده‌اند).
- `capabilities` برای هر مدل می‌گوید چت/استریم/بصری بودن آن چگونه است (مثلاً `"streaming": "buffered"`).
- وضعیت زنده‌ی مدار، سلامت و سهمیه‌ی روزانه در `/admin/health` است نه در این مسیر.

## ۷. `GET /health`

```json
{
  "status": "ok",
  "service": "petros-token-pools",
  "version": "1.0.0",
  "uptime_s": 124,
  "redis": "ok",
  "providers": {"configured": 5, "total": 10},
  "models": {"registered": 14}
}
```

- بدون نام ارائه‌دهنده‌ها، کلیدها یا مقادیر پیکربندی برمی‌گردد.
- اگر Redis در دسترس نباشد `redis: "unavailable"` است و سرویس با state درون‌حافظه‌ای کار می‌کند.

## ۸. Idempotency و محدودیت نرخ/سهمیه

### ۸.۱ `Idempotency-Key`

- فقط برای درخواست‌های غیراستریم: اگر همان کلید با همان بدنه دوباره فرستاده شود، پاسخ ۲۰۰ ذخیره‌شده با هدر `Idempotency-Replayed: true` برگردانده می‌شود و فراخوانی بالادست تکرار نمی‌شود. فرمت هدر در همه‌ی حالت‌ها اعتبارسنجی می‌شود، اما ذخیره و بازپخش پاسخ فقط برای `stream: false` انجام می‌شود.
- مدت نگهداری با `PETROS_IDEMPOTENCY_TTL_S` (پیش‌فرض `3600` ثانیه) تنظیم می‌شود.
- همان کلید با بدنه‌ی متفاوت → `409 idempotency_conflict`.
- فرمت نامعتبر (خارج از ۸–۹۶ کاراکتر و `A-Za-z0-9._-`) → `400 invalid_request` با `param: "Idempotency-Key"`.

### ۸.۲ محدودیت نرخ کلید مشتری

- `PETROS_RATE_LIMIT_PER_MINUTE` (پیش‌فرض ۱۲۰ در دقیقه برای هر کلید؛ `0` یعنی بدون محدودیت).
- در صورت عبور از حد: `429 rate_limit_exceeded`، نوع `rate_limit_error`، همراه هدرهای:
  - `Retry-After` (ثانیه تا پنجره‌ی بعدی)
  - `x-ratelimit-limit-requests`
  - `x-ratelimit-remaining-requests`

### ۸.۳ سهمیه‌ی روزانه‌ی هر ارائه‌دهنده

- `PETROS_PROVIDER_DAILY_REQUESTS` و `PETROS_PROVIDER_DAILY_TOKENS`: جفت‌های `name=count` با کاما، مثلاً `pollinations=50,duckduckgo=200,gemini=100`؛ `0` یعنی نامحدود.
- شمارنده‌ها به‌ازای روز UTC نگه داشته می‌شوند و در `GET /admin/health` زیر `daily_quota` دیده می‌شوند.
- `petros-auto` ارائه‌دهنده‌ی تمام‌شده را بی‌صدا رد می‌کند. مدل مشخص از ارائه‌دهنده‌ی تمام‌شده → `429 daily_quota_exceeded` با `Retry-After` تا نیمه‌شب UTC.
- اپراتور می‌تواند در زمان اجرا با `PUT /admin/quotas` این محدودیت‌ها را override کند.

## ۹. خطاها

همه‌ی خطاها شکل یکسان OpenAI دارند:

```json
{
  "error": {
    "message": "پیام خطا",
    "type": "invalid_request_error",
    "param": null,
    "code": "invalid_request"
  }
}
```

| HTTP | `code` | `type` | زمان رخ دادن |
|---|---|---|---|
| `400` | `invalid_request` | `invalid_request_error` | JSON نامعتبر، فیلد پیام/مدل/پارامتر نامعتبر، `Idempotency-Key` نامعتبر، یا رد درخواست توسط بالادست |
| `400` | `content_filter` | `invalid_request_error` | مسدود شدن توسط فیلتر محتوای مدل |
| `400` | `invalid_request` | `invalid_request_error` | در `/admin/provider-keys` یا `/admin/quotas` یا `/admin/circuits/reset` ورودی نامعتبر (param مشخص می‌شود) |
| `401` | `invalid_api_key` | `invalid_request_error` | فقط در حالت سخت‌گیرانه (`PETROS_ALLOW_ANONYMOUS=false`): کلید Bearer ارسال نشده یا اشتباه است |
| `401` | `api_key_not_configured` | `invalid_request_error` | فقط در حالت سخت‌گیرانه و وقتی هیچ `PETROS_API_KEYS` تنظیم نشده (fail-closed) |
| `401` | `admin_token_not_configured` | `authentication_error` | `PETROS_ADMIN_TOKEN` خالی است |
| `401` | `admin_token_required` | `authentication_error` | هدر `X-Admin-Token` ارسال نشده |
| `403` | `admin_token_rejected` | `authentication_error` | `X-Admin-Token` اشتباه است |
| `404` | `model_not_found` | `invalid_request_error` | مدل ناشناخته |
| `404` | `not_found` | `invalid_request_error` | مسیر ناشناخته |
| `404` | `key_not_found` | `invalid_request_error` | کلید API یا کلید ارائه‌دهنده‌ی موردنظر وجود ندارد |
| `405` | `method_not_allowed` | `invalid_request_error` | متد HTTP برای آن مسیر مجاز نیست |
| `409` | `idempotency_conflict` | `invalid_request_error` | همان `Idempotency-Key` با درخواست متفاوت |
| `413` | `request_too_large` | `invalid_request_error` | حجم بدنه بیش از `PETROS_MAX_REQUEST_BYTES` یا متن مکالمه بیش از `PETROS_MAX_INPUT_CHARS` |
| `429` | `rate_limit_exceeded` | `rate_limit_error` | محدودیت نرخ کلید یا محدودیت بالادست (`Retry-After` دارد) |
| `429` | `daily_quota_exceeded` | `rate_limit_error` | مدل مشخص از ارائه‌دهنده‌ای با سهمیه‌ی روزانه‌ی تمام‌شده |
| `502` | `upstream_error` | `api_error` | همه‌ی کاندیدها در ارائه‌دهنده شکست خوردند (جزئیات داخلی لو نمی‌رود) |
| `503` | `model_unavailable` | `api_error` | ارائه‌دهنده‌ها پیکربندی شده‌اند ولی الان هیچ مدلی واجد شرایط نیست (مدارها بازند) |
| `503` | `provider_not_configured` | `api_error` | مدل مشخص به ارائه‌دهنده‌ای نام‌پیکربندی‌شده تعلق دارد یا هیچ ارائه‌دهنده‌ای پیکربندی نشده |
| `504` | `upstream_timeout` | `api_error` | همه‌ی کاندیدها تایم‌اوت شدند |

بدنه‌ی خطای بالادست، هاست‌ها، جزئیات داخلی مدل و کلیدهای ارائه‌دهنده در پاسخ خطا ظاهر نمی‌شوند.

## ۱۰. API اپراتور (`X-Admin-Token`)

همه‌ی مسیرهای `/admin/*` (و مسیرهای مدیریت کلید ارائه‌دهنده) با هدر `X-Admin-Token: <PETROS_ADMIN_TOKEN>` کار می‌کنند. اگر `PETROS_ADMIN_TOKEN` خالی باشد درخواست‌ها با `401 admin_token_not_configured` رد می‌شوند.

صفحه‌ها:

- `GET /admin` — پنل مدیریت (کلید اپراتور را در صفحه می‌گیرد و به‌صورت هدر می‌فرستد)
- `GET /ai-admin` — صفحه‌ی مدیریت کلیدهای ارائه‌دهنده؛ alias مسیرهای provider-keys آن `/ai-admin/api/provider-keys...` است
- `GET /get-ai` — صفحه‌ی مینیمال سرور لوکال (مسیرهای `/connect` با `308` به آن ریدایرکت می‌شوند)؛ سرویس‌ورکر `/get-ai/sw.js` را ثبت می‌کند و فقط URL و کلید لوکال را نشان می‌دهد

| Method | Path | کاربرد |
|---|---|---|
| `GET` | `/admin/usage` | مصرف دقیق، هزینه، شمارنده‌های هر ارائه‌دهنده/مدل و ۵۰ درخواست آخر |
| `GET` | `/admin/health` | ارائه‌دهنده‌ها، منبع کلید (`env`, `panel`, `env+panel`, `keyless`, `none`)، مدارها، مدل‌ها و سهمیه‌های روزانه |
| `GET` | `/admin/connect` | اطلاعات اتصال برای صفحه‌ی `/connect`: `api_base`، `api_key` (اولین کلید `PETROS_API_KEYS` یا خالی)، `env_key_count`، فهرست بدون‌راز کلیدهای ساخته‌شده و شناسه‌ی مدل‌ها |
| `GET` | `/admin/provider-keys` | فهرست کلیدهای ارائه‌دهنده (فقط prefix ماسک‌شده، وضعیت، کلید فعال، cooldown) |
| `POST` | `/admin/provider-keys` | افزودن کلید ارائه‌دهنده؛ پاسخ `201` |
| `DELETE` | `/admin/provider-keys/{provider}/{id}` | حذف کلید پنلی؛ کلید محیطی (`id=env`) با `400` رد می‌شود |
| `POST` | `/admin/provider-keys/{provider}/{id}/reset` | فعال‌سازی فوری کلید در استراحت |
| `GET` | `/admin/keys` | کلیدهای مشتری ساخته‌شده در پنل + تعداد کلیدهای محیطی |
| `POST` | `/admin/keys` | ساخت کلید مشتری جدید؛ پاسخ `201` و کلید خام فقط یک بار |
| `DELETE` | `/admin/keys/{id}` | ابطال کلید مشتری |
| `GET` | `/admin/quotas` | محدودیت‌های مؤثر روزانه‌ی هر ارائه‌دهنده و اینکه override است یا env |
| `PUT` | `/admin/quotas` | تنظیم/حذف override سهمیه در زمان اجرا |
| `POST` | `/admin/circuits/reset` | بستن مدارهای باز (یک ارائه‌دهنده یا همه) |
| `POST` | `/admin/chat` | تست‌کردن درخواست چت غیراستریم از داخل پنل (`api_key_id: "admin"`) |

### ۱۰.۱ کلیدهای ارائه‌دهنده

ارائه‌دهنده‌های کلیدپذیر: `deepseek`, `nvidia`, `gemini`, `openrouter`, `pollinations`, `pollinations_gateway`, `freegateway`, `freecode`.

نمونه‌ی `GET /admin/provider-keys`:

```json
{
  "ok": true,
  "providers": [
    {
      "provider": "deepseek",
      "title": "DeepSeek",
      "env_key_set": true,
      "keyless": false,
      "active_key_id": "env",
      "keys": [
        {
          "id": "env",
          "provider": "deepseek",
          "label": "Environment key",
          "prefix": "sk-abc…",
          "created_at": "",
          "last_used_at": "",
          "exhausted_until": 0.0,
          "last_error_class": "",
          "enabled": true,
          "state": "active",
          "source": "env"
        }
      ]
    }
  ],
  "cooldown_seconds": 3600.0,
  "rotation": "automatic"
}
```

افزودن کلید:

```http
POST /admin/provider-keys
X-Admin-Token: <token>
Content-Type: application/json

{"provider":"deepseek","label":"Key 1","key":"sk-..."}
```

پاسخ `201`:

```json
{
  "ok": true,
  "record": {
    "id": "a1b2c3d4",
    "provider": "deepseek",
    "label": "Key 1",
    "prefix": "sk-abc…",
    "created_at": "2026-...",
    "last_used_at": "",
    "exhausted_until": 0.0,
    "last_error_class": "",
    "enabled": true,
    "state": "standby",
    "source": "panel"
  }
}
```

قوانین:

- `provider` باید یکی از ارائه‌دهنده‌های کلیدپذیر بالا باشد؛ وگرنه `400 invalid_request` با `param: "provider"`.
- `key` باید رشته‌ی غیرخالی با حداقل ۸ کاراکتر باشد؛ وگرنه `400 invalid_request` با `param: "key"`.
- کلید در حالت ذخیره‌شده رمزنگاری‌شده است و بعد از ساخت فقط `prefix` ماسک‌شده برمی‌گردد.
- کلیدهای پنل به ترتیب افزودن اول امتحان می‌شوند، سپس کلید محیطی (`PETROS_*_API_KEY`) به‌عنوان fallback.
- در `429/402/403` کلید تا پایان cooldown (از `Retry-After` بالادست یا `PETROS_KEY_COOLDOWN_SECONDS`) استراحت می‌کند، همان درخواست با کلید بعدی ادامه می‌یابد و درخواست‌های بعدی هم از کلید بعدی استفاده می‌کنند. اگر همه‌ی کلیدها در استراحت باشند، ارائه‌دهنده در `petros-auto` با دلیل `keys_exhausted` رد می‌شود.
- برای کلید `env` حذف ممکن نیست (`400`)، اما reset در صورت exhausted بودن ممکن است.

### ۱۰.۲ کلیدهای مشتری

`POST /admin/keys`:

```http
POST /admin/keys
X-Admin-Token: <token>
Content-Type: application/json

{"label":"Aigameria site"}
```

پاسخ `201`:

```json
{
  "ok": true,
  "key": "pk_live_...",
  "record": {
    "id": "9a1c...",
    "label": "Aigameria site",
    "prefix": "pk_live_abcd",
    "created_at": "2026-...",
    "last_used_at": "",
    "enabled": true
  }
}
```

- کلید خام فقط در همین پاسخ نمایش داده می‌شود و ذخیره‌اش به‌صورت SHA-256 است.
- `DELETE /admin/keys/{id}` پاسخ `{"ok": true, "revoked": "<id>"}` می‌دهد؛ از آن به بعد آن کلید `401 invalid_api_key` می‌گیرد. شناسه‌ی ناشناخته → `404 key_not_found`.
- `GET /admin/keys` فهرست `keys`، تعداد `env_key_count` و `prefix: "pk_live_"` را برمی‌گرداند.

### ۱۰.۳ سهمیه‌های روزانه

`GET /admin/quotas`:

```json
{
  "ok": true,
  "day": "2026-12-24",
  "quotas": [
    {
      "provider": "pollinations",
      "requests": 50,
      "tokens": 0,
      "requests_override": true,
      "tokens_override": false,
      "requests_env": 0,
      "tokens_env": 0
    }
  ]
}
```

`PUT /admin/quotas` (شکل `{"updates": {...}}` یا مستقیم نگاشت ارائه‌دهنده‌ها نیز پذیرفته می‌شود):

```json
{
  "updates": {
    "pollinations": {"requests": 50, "tokens": 100000},
    "duckduckgo": {"requests": null}
  }
}
```

- `requests`/`tokens`: عدد صحیح نامنفی یا `null`. `0` یعنی نامحدود؛ `null` یعنی حذف override و بازگشت به مقدار env.
- ارائه‌دهنده‌ی ناشناخته یا مقدار منفی/غیرصحیح → `400 invalid_request`.
- نتیجه‌ی به‌روز در همان پاسخ برگردانده می‌شود.

### ۱۰.۴ مدارها، مصرف و تست

- `POST /admin/circuits/reset` با بدنه‌ی `{}` همه‌ی مدارها را می‌بندد؛ با `{"provider":"deepseek"}` فقط همان ارائه‌دهنده را. پاسخ: `{"ok": true, "reset": [...]}`.
- `POST /admin/chat` همان بدنه‌ی `/v1/chat/completions` را می‌گیرد ولی فقط غیراستریم است؛ اگر `stream: true` بدهید `400 invalid_request` با `param: "stream"`. درخواست با `api_key_id: "admin"` در دفتر مصرف ثبت می‌شود.
- `GET /admin/usage` شامل `totals`، `providers`، `models`، `recent` (آخرین ۵۰ درخواست)، `pricing` و `redis` است. `api_key_id` فقط پیشوند SHA-256 کلید مشتری است، نه خود کلید.
- `GET /admin/health` شامل `providers` (با `title`, `configured`, `key_source`, `circuit_open_until`, `last_error_class`, `last_error_at`, `daily_quota`, `models`)، `redis` و `checked_at` است؛ هیچ مقدار کلیدی برنمی‌گرداند.

## ۱۱. نمونه‌ی SDKها

### ۱۱.۱ OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://aigameria.com/v1",
    api_key="pk_live_...",
)

answer = client.chat.completions.create(
    model="petros-auto",
    messages=[{"role": "user", "content": "سلام، یک جمله کوتاه بگو."}],
    max_tokens=128,
)
print(answer.choices[0].message.content)

stream = client.chat.completions.create(
    model="petros-auto",
    messages=[{"role": "user", "content": "از ۱ تا ۵ بشمار."}],
    max_tokens=128,
    stream=True,
)
for chunk in stream:
    delta = chunk.choices[0].delta if chunk.choices else None
    if delta and delta.content:
        print(delta.content, end="", flush=True)
```

### ۱۱.۲ OpenAI JavaScript SDK

```js
import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "https://aigameria.com/v1",
  apiKey: "pk_live_...",
});

const answer = await client.chat.completions.create({
  model: "petros-auto",
  messages: [{ role: "user", content: "سلام، یک جمله کوتاه بگو." }],
  max_tokens: 128,
});
console.log(answer.choices[0].message.content);
```

### ۱۱.۳ Python با httpx (بدون SDK)

```python
import httpx

with httpx.Client(
    base_url="https://aigameria.com",
    headers={"Authorization": "Bearer pk_live_..."},
    timeout=120.0,
) as client:
    models = client.get("/v1/models")
    print([item["id"] for item in models.json()["data"]])

    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "petros-auto",
            "messages": [{"role": "user", "content": "سلام"}],
            "max_tokens": 128,
        },
    )
    print(response.status_code, response.json()["choices"][0]["message"]["content"])
```

### ۱۱.۴ JavaScript با fetch و SSE

```js
const response = await fetch("https://aigameria.com/v1/chat/completions", {
  method: "POST",
  headers: {
    Authorization: "Bearer pk_live_...",
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    model: "petros-auto",
    stream: true,
    messages: [{ role: "user", content: "از ۱ تا ۵ بشمار." }],
    max_tokens: 128,
  }),
});

const reader = response.body.getReader();
const decoder = new TextDecoder();
let buffer = "";
let text = "";

for (;;) {
  const { value, done } = await reader.read();
  if (done) break;
  buffer += decoder.decode(value, { stream: true });
  const lines = buffer.split("\n");
  buffer = lines.pop() || "";
  for (const line of lines) {
    if (!line.startsWith("data: ")) continue;
    const data = line.slice(6).trim();
    if (data === "[DONE]") continue;
    try {
      const event = JSON.parse(data);
      const delta = event.choices?.[0]?.delta;
      if (delta?.content) text += delta.content;
      if (event.error) console.error(event.error);
    } catch {
      // خط keepalive را نادیده بگیر
    }
  }
}
console.log(text);
```

## ۱۲. متغیرهای محیطی مرتبط با رفتار API

| متغیر | اثر |
|---|---|
| `PETROS_API_KEYS` | فهرست کلیدهای اختیاری مشتری با کاما؛ درگاه به‌صورت پیش‌فرض بدون کلید باز است |
| `PETROS_ALLOW_ANONYMOUS` | `true` (پیش‌فرض) = درخواست بدون کلید معتبر به‌صورت ناشناس پاسخ می‌گیرد (سطل جدا برای محدودیت نرخ و دفتر مصرف)؛ `false` = حالت سخت‌گیرانه با کلید اجباری |
| `PETROS_ADMIN_TOKEN` | توکن اپراتور برای `X-Admin-Token`؛ خالی = fail-closed |
| `PETROS_SECRET_KEY` | کلید رمزنگاری کلیدهای ارائه‌دهنده‌ی پنل (خالی = مشتق از `PETROS_ADMIN_TOKEN`) |
| `PETROS_CORS_ORIGINS` | مبدأهای مجاز مرورگر برای `/v1`؛ پیش‌فرض `*` |
| `PETROS_MAX_REQUEST_BYTES` | سقف حجم بدنه‌ی `/v1` (پیش‌فرض ۱۲۵۸۲۹۱۲ = ۱۲ MiB) |
| `PETROS_MAX_INPUT_CHARS` | سقف مجموع کاراکتر متن پیام‌ها (پیش‌فرض ۲۰۰۰۰۰) |
| `PETROS_MAX_MESSAGES` | سقف تعداد پیام‌ها (پیش‌فرض ۱۰۰) |
| `PETROS_DEFAULT_MAX_TOKENS` | پیش‌فرض `max_tokens` (۱۰۲۴) |
| `PETROS_MAX_TOKENS_CAP` | سقف `max_tokens` (۸۱۹۲) |
| `PETROS_RATE_LIMIT_PER_MINUTE` | سقف درخواست هر کلید در دقیقه؛ `0` = نامحدود |
| `PETROS_IDEMPOTENCY_TTL_S` | مدت نگهداری پاسخ idempotent (۳۶۰۰ ثانیه) |
| `PETROS_PROVIDER_ORDER` | ترتیب ارائه‌دهنده‌ها در `petros-auto` (پیش‌فرض: `kilo,pollinations,aihorde,freecode`؛ Kilo بدون کلید اول است و providerهای token/account-backed باید صریحاً opt-in شوند) |
| `PETROS_KILO_ENABLED`, `PETROS_KILO_BASE`, `PETROS_KILO_API_KEY`, `PETROS_KILO_MODELS`, `PETROS_KILO_TIMEOUT` | Kilo Gateway (`https://ai-gateway.kilo.ai/api/v1`) بدون کلید؛ مدل‌های رایگان `upstage/solar-mini-4-5-free`, `recursive/flint-v1.1:free`, `kilo-auto/free` با پشتیبانی tools و context بزرگ |
| `PETROS_ROUTER_ENABLED`, `PETROS_ROUTER_BASE`, `PETROS_ROUTER_MODEL`, `PETROS_ROUTER_TIMEOUT`, `PETROS_ROUTER_MAX_TOKENS` | روتر مدل اول برای `petros-auto` (GrexLabs بدون کلید)؛ اگر یک مدل روتر به هر دلیلی شکست بخورد، مدل روتر بعدی در زنجیره پرسیده می‌شود |
| `PETROS_ROUTER_FALLBACK_MODELS` | مدل‌های روتر جایگزین روی همان `PETROS_ROUTER_BASE` (با کاما) |
| `PETROS_ROUTER_CHAIN` | منابع روتر اضافه، جداشده با `;` به شکل `name=base|model` یا `name=base|model|KEY_ENV_VAR` |
| `PETROS_FREECODE_ENABLED`, `PETROS_FREECODE_BASE`, `PETROS_FREECODE_API_KEY`, `PETROS_FREECODE_MODELS` | freecode.sh روی API سازگار با OpenAI؛ آخرین probe بدون account key پاسخ 401 داده، پس نباید دسترسی keyless آن را قطعی فرض کرد؛ خطا به provider بعدی fail over می‌شود |
| `PETROS_MAX_ATTEMPTS` | حداکثر کاندیدهای تلاش‌شده در `petros-auto` (پیش‌فرض ۳) |
| `PETROS_PROVIDER_DAILY_REQUESTS` / `PETROS_PROVIDER_DAILY_TOKENS` | سهمیه‌ی روزانه‌ی هر ارائه‌دهنده با فرمت `name=count` |
| `PETROS_NVIDIA_API_KEY`, `PETROS_DEEPSEEK_API_KEY`, `PETROS_GEMINI_API_KEY`, `PETROS_OPENROUTER_API_KEY` | کلید ارائه‌دهنده‌های کلیددار (سمت سرور) |
| `PETROS_POLLINATIONS_ENABLED`, `PETROS_POLLINATIONS_TOKEN`, `PETROS_POLLINATIONS_MODEL` | Pollinations کلاسیک (بدون کلید)؛ `PETROS_POLLINATIONS_TOKEN` توکن مشترک حساب است و اگر تنظیم شود مسیر کلاسیک هم آن را می‌فرستد |
| `PETROS_POLLINATIONS_GATEWAY_BASE`, `PETROS_POLLINATIONS_GATEWAY_MODEL` | دروازه‌ی Pollinations با توکن |
| `PETROS_DUCKDUCKGO_ENABLED`, `PETROS_DUCKDUCKGO_MODEL` | DuckDuckGo AI Chat (بدون کلید) |
| `PETROS_AIHORDE_ENABLED`, `PETROS_AIHORDE_BASE`, `PETROS_AIHORDE_API_KEY`, `PETROS_AIHORDE_MODEL`, `PETROS_AIHORDE_TIMEOUT`, `PETROS_AIHORDE_POLL_INTERVAL`, `PETROS_AIHORDE_MAX_CONTEXT` | AI Horde: روتر بدون لاگین با کلید عمومی `0000000000`؛ مدل پیش‌فرض `aihorde-auto`؛ async submit + polling |
| `PETROS_AIFREE_ENABLED`, `PETROS_AIFREE_MODEL` | AIFreeForever (پیش‌فرض خاموش) |
| `PETROS_FREE_GATEWAY_BASE`, `PETROS_FREE_GATEWAY_API_KEY`, `PETROS_FREE_GATEWAY_MODELS` | دروازه‌ی OpenAI-compatible آزاد؛ بدون base غیرفعال است |
| `PETROS_KEY_COOLDOWN_SECONDS` | مدت استراحت کلید ارائه‌دهنده در نبود `Retry-After` (۳۶۰۰ ثانیه) |
| `PETROS_REDIS_URL` | ذخیره‌سازی پایدار مصرف/سلامت/سهمیه/کلیدها؛ بدون آن حافظه‌ی موقت درون‌پردازشی است |
| `PETROS_*_INPUT_USD_PER_1M`, `PETROS_*_OUTPUT_USD_PER_1M` | نرخ هزینه برای ثبت `cost_usd`؛ پیش‌فرض همه `0` (سطح رایگان) |

## ۱۳. نکات امنیتی و محدودیت‌ها

- کلیدهای ارائه‌دهنده‌ها فقط روی سرور هستند و در پاسخ‌های `/v1` یا `/health` دیده نمی‌شوند. در برنامه‌ی کلاینت فقط کلید Petros و Base URL را قرار دهید.
- کلیدهای مشتری در حالت managed فقط یک بار در پاسخ ساخت برمی‌گردند و در سرور به‌صورت hash ذخیره می‌شوند.
- خطاهای خروجی پاک‌سازی‌شده‌اند: بدنه‌ی خام بالادست، هاست داخلی و جزئیات کلید در پاسخ خطا نمی‌آید.
- ارسال رسانه به ارائه‌دهنده‌های keyless ممکن است پشتیبانی نشود؛ توانمندی هر مدل را در `capabilities` از `/v1/models` ببینید.
- استریم ارائه‌دهنده‌هایی مثل `aihorde`، `duckduckgo` و `aifreeforever` بافرشده است (یک پاسخ یک‌جا در قالب SSE) و مصرف دقیق توکن برای آن‌ها صفر و `usage_reported: false` ثبت می‌شود.
- مستندات کامل‌تر انگلیسی در `docs/API.md`، فهرست ارائه‌دهنده‌ها در `docs/PROVIDERS.md` و نمونه‌های اجرایی در پوشه‌ی `examples/` قرار دارند.
