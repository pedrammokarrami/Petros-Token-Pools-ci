/* Petros local server: an OpenAI-compatible router running in the browser.
 *
 * Served at /get-ai/sw.js with Service-Worker-Allowed: /get-ai. Every visitor
 * of /get-ai gets their own local instance (URL /get-ai/u/<id>/v1) and locally
 * generated API key; all requests under that path are answered here on the
 * device, never by the site server.
 */

'use strict';

var CONFIG_CACHE = 'petros-local-config-v1';
var GREX_BASE = 'https://www.grexlabs.in/api/v1';
var GREX_ROUTER_MODEL = 'deepseek/deepseek-v4:free';
var GREX_MODEL = 'deepseek/deepseek-v4:free';
var POLLINATIONS_BASE = 'https://text.pollinations.ai';
var POLLINATIONS_MODEL = 'openai-fast';
var ROUTER_TIMEOUT_MS = 12000;
var PROVIDER_TIMEOUT_MS = 30000;

var ROUTER_PROMPT = [
  'You are the routing model (router) inside Petros Token Pools. You do not answer the user task yourself: you MUST choose the single BEST target model for the task from ALLOWED_MODELS.',
  'Evaluate the request carefully:',
  '1. Coding, debugging, refactoring, SQL, shell, tool calling or multi-step logic: choose deepseek/deepseek-v4:free.',
  '2. Math, planning or deep analysis: choose deepseek/deepseek-v4:free.',
  '3. Trivial tasks only (greetings, one-word answers, simple translation): openai-fast is acceptable.',
  '4. When tools are present prefer deepseek/deepseek-v4:free.',
  '5. Never choose because a model appears first; explain with a short reason.',
  'Only choose an exact id from ALLOWED_MODELS.',
  'Return ONLY one valid JSON object with no markdown: {"model":"<exact id>","reason":"<short reason, max 20 words>"}'
].join('\n');

self.addEventListener('install', function () {
  self.skipWaiting();
});

self.addEventListener('activate', function (event) {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('message', function (event) {
  var data = event.data || {};
  if (data.type !== 'petros-local-config' || !data.instanceId || !data.apiKey) return;
  var port = event.ports && event.ports[0];
  event.waitUntil(
    saveConfig(String(data.instanceId), String(data.apiKey))
      .then(function () { if (port) port.postMessage({ ok: true }); })
      .catch(function () { if (port) port.postMessage({ ok: false }); })
  );
});

function configKey(instanceId) {
  return self.location.origin + '/get-ai/__config__/' + instanceId;
}

function saveConfig(instanceId, apiKey) {
  return caches.open(CONFIG_CACHE).then(function (cache) {
    return cache.put(
      configKey(instanceId),
      new Response(JSON.stringify({ apiKey: apiKey }), {
        headers: { 'Content-Type': 'application/json' }
      })
    );
  });
}

function loadConfig(instanceId) {
  return caches.open(CONFIG_CACHE).then(function (cache) {
    return cache.match(configKey(instanceId));
  }).then(function (response) {
    if (!response) return null;
    return response.json().catch(function () { return null; });
  });
}

function corsHeaders() {
  return {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Authorization, Content-Type, Idempotency-Key, X-Request-Id'
  };
}

function mergeHeaders(base, extra) {
  var out = {};
  var source = base || {};
  Object.keys(source).forEach(function (key) { out[key] = source[key]; });
  var more = extra || {};
  Object.keys(more).forEach(function (key) { out[key] = more[key]; });
  return out;
}

function jsonResponse(status, body, extra) {
  return new Response(JSON.stringify(body), {
    status: status,
    headers: mergeHeaders(
      {
        'Content-Type': 'application/json; charset=utf-8',
        'Cache-Control': 'no-store'
      },
      mergeHeaders(corsHeaders(), extra)
    )
  });
}

function apiError(status, code, message, type, param) {
  return jsonResponse(status, {
    error: {
      message: message,
      type: type || 'api_error',
      param: param === undefined ? null : param,
      code: code
    }
  });
}

function randomHex(prefix, bytes) {
  var arr = new Uint8Array(bytes);
  crypto.getRandomValues(arr);
  return prefix + Array.prototype.map.call(arr, function (b) {
    return ('0' + b.toString(16)).slice(-2);
  }).join('');
}

function constantTimeEqual(a, b) {
  a = String(a);
  b = String(b);
  var diff = a.length ^ b.length;
  var len = Math.max(a.length, b.length);
  for (var i = 0; i < len; i++) {
    diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  }
  return diff === 0;
}

function contentText(value) {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) {
    return value.map(function (part) {
      if (typeof part === 'string') return part;
      if (part && typeof part.text === 'string') return part.text;
      return '';
    }).join('');
  }
  return '';
}

function modelCatalog() {
  var created = Math.floor(Date.now() / 1000);
  return [
    {
      id: 'petros-auto',
      object: 'model',
      created: created,
      owned_by: 'petros-token-pools',
      petros: {
        role: 'auto-router',
        local: true,
        router: { provider: 'grexlabs', model: GREX_ROUTER_MODEL, mode: 'first' }
      }
    },
    {
      id: POLLINATIONS_MODEL,
      object: 'model',
      created: created,
      owned_by: 'petros-token-pools',
      petros: { provider: 'pollinations', registry: 'local-keyless', capabilities: { chat: true, streaming: true } }
    },
    {
      id: GREX_MODEL,
      object: 'model',
      created: created,
      owned_by: 'petros-token-pools',
      petros: { provider: 'grexlabs', registry: 'local-keyless', capabilities: { chat: true, streaming: true } }
    }
  ];
}

self.addEventListener('fetch', function (event) {
  var url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;
  var match = url.pathname.match(/^\/get-ai\/u\/([a-z0-9]{8,64})\/v1(\/.*)?$/);
  if (!match) return;
  if (event.request.method === 'OPTIONS') {
    event.respondWith(new Response(null, { status: 204, headers: corsHeaders() }));
    return;
  }
  event.respondWith(handleApi(event.request, match[1], match[2] || ''));
});

async function handleApi(request, instanceId, rest) {
  var config = await loadConfig(instanceId);
  if (!config) {
    return apiError(
      401,
      'local_server_not_initialized',
      'Open the /get-ai page in this browser to start your local server.',
      'invalid_request_error'
    );
  }
  var authorization = request.headers.get('Authorization') || '';
  var tokenMatch = authorization.match(/^Bearer\s+(.+)$/i);
  if (!tokenMatch) {
    return apiError(
      401,
      'invalid_api_key',
      "You didn't provide an API key. Send it in the Authorization: Bearer header.",
      'invalid_request_error'
    );
  }
  if (!constantTimeEqual(tokenMatch[1].trim(), config.apiKey)) {
    return apiError(401, 'invalid_api_key', 'Incorrect API key provided.', 'invalid_request_error');
  }

  var path = rest.replace(/\/+$/, '');
  if (request.method === 'GET' && path === '/models') {
    return jsonResponse(200, { object: 'list', data: modelCatalog() });
  }
  if (request.method === 'GET' && (path === '' || path === '/')) {
    return jsonResponse(200, {
      object: 'petros.local',
      service: 'petros-token-pools',
      local: true,
      api_base: '/v1',
      endpoints: {
        chat_completions: 'POST /v1/chat/completions',
        models: 'GET /v1/models'
      }
    });
  }
  if (request.method === 'POST' && path === '/chat/completions') {
    return handleChat(request);
  }
  return apiError(404, 'not_found', 'The requested resource was not found.', 'invalid_request_error');
}

function normalizeMessages(raw) {
  if (!Array.isArray(raw) || !raw.length) return null;
  var allowedRoles = ['system', 'developer', 'user', 'assistant', 'tool'];
  var out = [];
  for (var i = 0; i < raw.length; i++) {
    var item = raw[i];
    if (!item || typeof item !== 'object') return null;
    if (allowedRoles.indexOf(String(item.role)) < 0) return null;
    var hasContent = typeof item.content === 'string' || Array.isArray(item.content);
    var hasTools = Array.isArray(item.tool_calls) && item.tool_calls.length > 0;
    if (!hasContent && !(String(item.role) === 'assistant' && hasTools)) return null;
    if (typeof item.content === 'string' && !item.content.trim() && String(item.role) !== 'assistant') return null;
    out.push(item);
  }
  return out;
}

async function handleChat(request) {
  var body = null;
  try { body = await request.json(); } catch (err) { body = null; }
  if (!body || typeof body !== 'object') {
    return apiError(400, 'invalid_request', 'The request body is not valid JSON.', 'invalid_request_error');
  }
  var messages = normalizeMessages(body.messages);
  if (!messages) {
    return apiError(400, 'invalid_request', 'messages must be a non-empty array of valid chat messages.', 'invalid_request_error', 'messages');
  }
  var requested = String(body.model || 'petros-auto').trim() || 'petros-auto';
  var known = ['petros-auto', POLLINATIONS_MODEL, GREX_MODEL];
  if (known.indexOf(requested) < 0) {
    return apiError(404, 'model_not_found', "The model '" + requested + "' does not exist.", 'invalid_request_error', 'model');
  }
  var maxTokens = 1024;
  if (body.max_tokens !== undefined && body.max_tokens !== null) {
    var parsedMax = Number(body.max_tokens);
    if (!isFinite(parsedMax) || parsedMax < 1) {
      return apiError(400, 'invalid_request', 'max_tokens must be a positive integer.', 'invalid_request_error', 'max_tokens');
    }
    maxTokens = Math.max(1, Math.min(4096, Math.floor(parsedMax)));
  }
  var temperature;
  if (body.temperature !== undefined && body.temperature !== null) {
    var parsedTemp = Number(body.temperature);
    if (!isFinite(parsedTemp) || parsedTemp < 0 || parsedTemp > 2) {
      return apiError(400, 'invalid_request', 'temperature must be between 0 and 2.', 'invalid_request_error', 'temperature');
    }
    temperature = parsedTemp;
  }
  var ctx = {
    requested: requested,
    messages: messages,
    maxTokens: maxTokens,
    temperature: temperature,
    tools: Array.isArray(body.tools) ? body.tools : undefined,
    toolChoice: body.tool_choice,
    requestId: randomHex('req_', 12),
    started: Date.now()
  };
  var result = await routeCompletion(ctx);
  if (!result.ok) {
    return apiError(result.status || 502, result.code || 'upstream_error', result.message || 'Every provider failed.', 'api_error');
  }
  if (body.stream === true) return streamResponse(result);
  return jsonResponse(200, completionBody(result, false));
}

async function routeCompletion(ctx) {
  var routerMeta = null;
  var order = [];
  if (ctx.requested === 'petros-auto') {
    var decision = await selectRouter(ctx);
    routerMeta = decision.meta;
    if (decision.selected) order.push(decision.selected);
    [POLLINATIONS_MODEL, GREX_MODEL].forEach(function (id) {
      if (order.indexOf(id) < 0) order.push(id);
    });
  } else {
    order.push(ctx.requested);
  }

  var failovers = [];
  var attempts = 0;
  var lastFailure = null;
  for (var i = 0; i < order.length; i++) {
    var model = order[i];
    attempts += 1;
    var attempt = await callModel(model, ctx);
    if (attempt.ok) {
      return {
        ok: true,
        requested: ctx.requested,
        provider: attempt.provider,
        model: model,
        content: attempt.content || '',
        reasoning: attempt.reasoning || '',
        toolCalls: attempt.toolCalls || [],
        finishReason: attempt.finishReason || 'stop',
        usage: attempt.usage,
        failover_from: failovers.slice(),
        attempts: attempts,
        elapsed_ms: Date.now() - ctx.started,
        request_id: ctx.requestId,
        router: routerMeta
      };
    }
    failovers.push(model);
    lastFailure = attempt;
  }
  var rateLimited = lastFailure && lastFailure.status === 429;
  return {
    ok: false,
    status: rateLimited ? 429 : 502,
    code: rateLimited ? 'rate_limit_exceeded' : 'upstream_error',
    message: 'Every provider failed for this request.'
  };
}

function buildUpstreamPayload(model, ctx, extra) {
  var payload = {
    model: model,
    messages: ctx.messages,
    max_tokens: ctx.maxTokens,
    stream: false
  };
  if (ctx.temperature !== undefined) payload.temperature = ctx.temperature;
  if (Array.isArray(ctx.tools) && ctx.tools.length) payload.tools = ctx.tools;
  if (ctx.toolChoice !== undefined && ctx.toolChoice !== null) payload.tool_choice = ctx.toolChoice;
  return mergeHeaders(payload, extra || {});
}

function fetchWithTimeout(url, options, timeoutMs) {
  var controller = new AbortController();
  var timer = setTimeout(function () { controller.abort(); }, timeoutMs);
  var opts = mergeHeaders(options || {}, { signal: controller.signal });
  return fetch(url, opts).then(
    function (response) {
      clearTimeout(timer);
      return response;
    },
    function (error) {
      clearTimeout(timer);
      throw error;
    }
  );
}

async function callOpenAICompatible(spec) {
  var response;
  try {
    response = await fetchWithTimeout(
      spec.url,
      {
        method: 'POST',
        mode: 'cors',
        credentials: 'omit',
        headers: mergeHeaders(
          { 'Content-Type': 'application/json', Accept: 'application/json' },
          spec.headers
        ),
        body: JSON.stringify(spec.payload)
      },
      PROVIDER_TIMEOUT_MS
    );
  } catch (err) {
    return { ok: false, status: 0, error_class: 'network', provider: spec.provider };
  }
  var data = null;
  try { data = await response.json(); } catch (err) { data = null; }
  if (!response.ok) {
    return {
      ok: false,
      status: response.status,
      error_class: response.status === 429 ? 'rate_limited' : 'http_error',
      provider: spec.provider
    };
  }
  if (!data || typeof data !== 'object') {
    return { ok: false, status: response.status, error_class: 'invalid_response', provider: spec.provider };
  }
  if (data.error) {
    return { ok: false, status: response.status, error_class: 'generation_failed', provider: spec.provider };
  }
  var choice = Array.isArray(data.choices) && data.choices[0] ? data.choices[0] : null;
  var message = choice && choice.message && typeof choice.message === 'object' ? choice.message : {};
  var content = contentText(message.content);
  var reasoning = typeof message.reasoning_content === 'string'
    ? message.reasoning_content
    : (typeof message.reasoning === 'string' ? message.reasoning : '');
  var toolCalls = Array.isArray(message.tool_calls) ? message.tool_calls : [];
  if (!content && !reasoning && !toolCalls.length) {
    return { ok: false, status: response.status, error_class: 'empty_response', provider: spec.provider };
  }
  var usageRaw = data.usage && typeof data.usage === 'object' ? data.usage : {};
  var promptTokens = Number(usageRaw.prompt_tokens) || 0;
  var completionTokens = Number(usageRaw.completion_tokens) || 0;
  var totalTokens = Number(usageRaw.total_tokens) || (promptTokens + completionTokens);
  return {
    ok: true,
    provider: spec.provider,
    content: content,
    reasoning: reasoning,
    toolCalls: toolCalls,
    finishReason: String((choice && choice.finish_reason) || 'stop'),
    usage: {
      prompt_tokens: promptTokens,
      completion_tokens: completionTokens,
      total_tokens: totalTokens
    },
    model: String(data.model || spec.payload.model || '')
  };
}

async function callModel(model, ctx) {
  if (model === POLLINATIONS_MODEL) {
    return callOpenAICompatible({
      provider: 'pollinations',
      url: POLLINATIONS_BASE + '/openai',
      payload: buildUpstreamPayload(POLLINATIONS_MODEL, ctx, {
        private: true,
        referrer: 'petros-local'
      })
    });
  }
  if (model === GREX_MODEL) {
    return callOpenAICompatible({
      provider: 'grexlabs',
      url: GREX_BASE + '/chat/completions',
      payload: buildUpstreamPayload(GREX_MODEL, ctx, {})
    });
  }
  return { ok: false, status: 404, error_class: 'unknown_model', provider: '' };
}

function taskSignal(ctx) {
  var latest = '';
  for (var i = ctx.messages.length - 1; i >= 0; i--) {
    if (String(ctx.messages[i].role) === 'user') {
      latest = contentText(ctx.messages[i].content).slice(0, 1200);
      break;
    }
  }
  return {
    has_tools: Array.isArray(ctx.tools) && ctx.tools.length > 0,
    message_count: ctx.messages.length,
    latest_user_text: latest
  };
}

function buildRouterPrompt(ctx, allowed) {
  var lines = [
    'ALLOWED_MODELS (choose exactly one id; copy it character-for-character):',
    '- id: ' + POLLINATIONS_MODEL + ' | provider: pollinations | keyless fast general chat',
    '- id: ' + GREX_MODEL + ' | provider: grexlabs | keyless strong coding and reasoning',
    '',
    'TASK_SIGNAL:',
    JSON.stringify(taskSignal(ctx)),
    '',
    'Choose the SINGLE BEST target model for this task from ALLOWED_MODELS. Return ONLY the JSON object.'
  ];
  return lines.join('\n');
}

function parseRouterChoice(content, allowed) {
  var text = String(content || '').trim();
  if (!text) return { model: '', reason: '' };
  var candidate = text;
  var fenced = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fenced) candidate = fenced[1].trim();
  var data = null;
  [candidate, text].some(function (body) {
    try {
      var parsed = JSON.parse(body);
      if (parsed && typeof parsed === 'object') { data = parsed; return true; }
    } catch (err) {}
    var match = body.match(/\{[\s\S]*\}/);
    if (match) {
      try {
        var parsed2 = JSON.parse(match[0]);
        if (parsed2 && typeof parsed2 === 'object') { data = parsed2; return true; }
      } catch (err2) {}
    }
    return false;
  });
  var selected = '';
  var reason = '';
  if (data) {
    ['model', 'model_id', 'selected_model', 'choice', 'target'].some(function (key) {
      if (typeof data[key] === 'string' && data[key].trim()) {
        selected = data[key].trim();
        return true;
      }
      return false;
    });
    ['reason', 'why', 'rationale'].some(function (key) {
      if (typeof data[key] === 'string' && data[key].trim()) {
        reason = data[key].trim().slice(0, 200);
        return true;
      }
      return false;
    });
  }
  if (selected && allowed.indexOf(selected) >= 0) return { model: selected, reason: reason };
  for (var i = 0; i < allowed.length; i++) {
    var id = allowed[i];
    var escaped = id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    var pattern = new RegExp('(^|[^A-Za-z0-9._/:\\-])' + escaped + '($|[^A-Za-z0-9._/:\\-])', 'i');
    if (pattern.test(text)) return { model: id, reason: reason };
  }
  return { model: '', reason: reason };
}

async function askRouter(source, prompt, allowed) {
  var payload = {
    model: source.model,
    messages: [
      { role: 'system', content: ROUTER_PROMPT },
      { role: 'user', content: prompt }
    ],
    temperature: 0,
    max_tokens: 180,
    stream: false
  };
  if (source.extra) {
    Object.keys(source.extra).forEach(function (key) { payload[key] = source.extra[key]; });
  }
  var response;
  try {
    response = await fetchWithTimeout(
      source.url,
      {
        method: 'POST',
        mode: 'cors',
        credentials: 'omit',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(payload)
      },
      ROUTER_TIMEOUT_MS
    );
  } catch (err) {
    return {
      model: '',
      reason: '',
      error_class: err && err.name === 'AbortError' ? 'timeout' : 'network',
      status: 0
    };
  }
  if (!response.ok) {
    return {
      model: '',
      reason: '',
      error_class: response.status === 429
        ? 'rate_limited'
        : (response.status >= 500 ? 'server_error' : 'http_error'),
      status: response.status
    };
  }
  var data = null;
  try { data = await response.json(); } catch (err) { data = null; }
  var choice = data && Array.isArray(data.choices) && data.choices[0] ? data.choices[0] : null;
  var content = choice && choice.message ? contentText(choice.message.content) : '';
  var parsed = parseRouterChoice(content, allowed);
  if (!parsed.model) {
    return {
      model: '',
      reason: parsed.reason || '',
      error_class: 'invalid_choice',
      status: response.status
    };
  }
  return { model: parsed.model, reason: parsed.reason || '', error_class: '', status: response.status };
}

async function selectRouter(ctx) {
  var started = Date.now();
  var meta = {
    provider: 'grexlabs',
    model: GREX_ROUTER_MODEL,
    selected_model: '',
    selected_provider: '',
    reason: '',
    elapsed_ms: 0,
    fallback: true,
    error_class: '',
    attempts: 0,
    tried: []
  };
  var allowed = [POLLINATIONS_MODEL, GREX_MODEL];
  var prompt = buildRouterPrompt(ctx, allowed);
  var sources = [
    {
      provider: 'grexlabs',
      model: GREX_ROUTER_MODEL,
      url: GREX_BASE + '/chat/completions',
      extra: {}
    },
    {
      provider: 'pollinations',
      model: POLLINATIONS_MODEL,
      url: POLLINATIONS_BASE + '/openai',
      extra: { private: true, referrer: 'petros-local' }
    }
  ];
  for (var i = 0; i < sources.length; i++) {
    var source = sources[i];
    meta.attempts += 1;
    var choice = await askRouter(source, prompt, allowed);
    if (choice.model) {
      meta.provider = source.provider;
      meta.model = source.model;
      meta.selected_model = choice.model;
      meta.selected_provider = choice.model === POLLINATIONS_MODEL ? 'pollinations' : 'grexlabs';
      meta.reason = choice.reason || '';
      meta.fallback = false;
      meta.error_class = '';
      meta.elapsed_ms = Date.now() - started;
      return { selected: choice.model, meta: meta };
    }
    meta.tried.push({
      provider: source.provider,
      model: source.model,
      error_class: choice.error_class || 'router_failed',
      status: choice.status || 0
    });
    meta.error_class = choice.error_class || 'router_failed';
    if (choice.reason) meta.reason = choice.reason;
  }
  meta.elapsed_ms = Date.now() - started;
  return { selected: '', meta: meta };
}

function completionBody(result, streaming) {
  var message = { role: 'assistant', content: result.content || '' };
  if (result.reasoning) message.reasoning_content = result.reasoning;
  if (result.toolCalls && result.toolCalls.length) message.tool_calls = result.toolCalls;
  var petros = {
    request_id: result.request_id,
    requested_model: result.requested,
    provider: result.provider,
    model: result.model,
    failover_from: result.failover_from || [],
    attempts: result.attempts || 1,
    elapsed_ms: result.elapsed_ms || 0,
    stream: Boolean(streaming),
    local: true
  };
  if (result.router) petros.router = result.router;
  var hasTools = result.toolCalls && result.toolCalls.length > 0;
  return {
    id: 'chatcmpl-' + randomHex('', 12),
    object: 'chat.completion',
    created: Math.floor(Date.now() / 1000),
    model: result.model,
    choices: [{
      index: 0,
      message: message,
      finish_reason: hasTools ? 'tool_calls' : (result.finishReason || 'stop'),
      logprobs: null
    }],
    usage: result.usage,
    petros: petros
  };
}

function streamResponse(result) {
  var body = completionBody(result, true);
  var id = body.id;
  var created = body.created;
  var model = body.model;
  var meta = body.petros;
  var finishReason = body.choices[0].finish_reason;
  var encoder = new TextEncoder();
  var stream = new ReadableStream({
    start: function (controller) {
      function send(payload) {
        controller.enqueue(encoder.encode('data: ' + JSON.stringify(payload) + '\n\n'));
      }
      send({
        id: id,
        object: 'chat.completion.chunk',
        created: created,
        model: model,
        choices: [{ index: 0, delta: { role: 'assistant', content: '' }, finish_reason: null }],
        petros: meta
      });
      if (result.reasoning) {
        for (var i = 0; i < result.reasoning.length; i += 200) {
          send({
            id: id,
            object: 'chat.completion.chunk',
            created: created,
            model: model,
            choices: [{ index: 0, delta: { reasoning_content: result.reasoning.slice(i, i + 200) }, finish_reason: null }]
          });
        }
      }
      var content = result.content || '';
      for (var j = 0; j < content.length; j += 200) {
        send({
          id: id,
          object: 'chat.completion.chunk',
          created: created,
          model: model,
          choices: [{ index: 0, delta: { content: content.slice(j, j + 200) }, finish_reason: null }]
        });
      }
      if (result.toolCalls && result.toolCalls.length) {
        send({
          id: id,
          object: 'chat.completion.chunk',
          created: created,
          model: model,
          choices: [{ index: 0, delta: { tool_calls: result.toolCalls }, finish_reason: null }]
        });
      }
      send({
        id: id,
        object: 'chat.completion.chunk',
        created: created,
        model: model,
        choices: [{ index: 0, delta: {}, finish_reason: finishReason }]
      });
      controller.enqueue(encoder.encode('data: [DONE]\n\n'));
      controller.close();
    }
  });
  return new Response(stream, {
    status: 200,
    headers: mergeHeaders(
      {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'Cache-Control': 'no-cache'
      },
      corsHeaders()
    )
  });
}
