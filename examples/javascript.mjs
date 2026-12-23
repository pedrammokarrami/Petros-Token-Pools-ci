// Petros Token Pools — JavaScript examples (fetch, no dependencies).
// Usage: PETROS_BASE_URL=http://127.0.0.1:8080 PETROS_API_KEY=pk_... node examples/javascript.mjs
const baseUrl = (process.env.PETROS_BASE_URL || 'http://127.0.0.1:8080').replace(/\/+$/, '');
const apiKey = process.env.PETROS_API_KEY || '';
if (!apiKey) {
  console.error('Set PETROS_API_KEY to your Petros API key');
  process.exit(1);
}

const headers = {
  Authorization: `Bearer ${apiKey}`,
  'Content-Type': 'application/json',
};

// 1. Non-streaming chat completion.
const response = await fetch(`${baseUrl}/v1/chat/completions`, {
  method: 'POST',
  headers,
  body: JSON.stringify({
    model: 'petros-auto',
    messages: [{ role: 'user', content: 'Hello Petros' }],
    max_tokens: 128,
  }),
});
const answer = await response.json();
if (response.ok && answer.choices) {
  console.log('answer:', answer.choices[0].message.content);
  console.log('usage:', answer.usage);
  console.log('provider:', answer.petros && answer.petros.provider);
} else {
  console.log('error:', answer.error);
}

// 2. Streaming chat completion (SSE).
const streamResponse = await fetch(`${baseUrl}/v1/chat/completions`, {
  method: 'POST',
  headers,
  body: JSON.stringify({
    model: 'petros-auto',
    stream: true,
    messages: [{ role: 'user', content: 'Count from 1 to 5.' }],
    max_tokens: 128,
  }),
});
if (!streamResponse.ok || !streamResponse.body) {
  console.log('stream error:', await streamResponse.text());
} else {
  const reader = streamResponse.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let text = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() || '';
    for (const line of lines) {
      if (!line.startsWith('data: ')) continue;
      const data = line.slice(6).trim();
      if (data === '[DONE]') continue;
      try {
        const event = JSON.parse(data);
        const delta = event.choices && event.choices[0] && event.choices[0].delta;
        if (delta && delta.content) text += delta.content;
      } catch {
        // ignore keepalive lines
      }
    }
  }
  console.log('streamed answer:', text);
}

// 3. Using the official OpenAI SDK (install: npm i openai):
//
// import OpenAI from 'openai';
// const client = new OpenAI({ baseURL: `${baseUrl}/v1`, apiKey });
// const reply = await client.chat.completions.create({
//   model: 'petros-auto',
//   messages: [{ role: 'user', content: 'Hello Petros' }],
// });
// console.log(reply.choices[0].message.content);
