// Constant-arrival-rate load against the gateway or directly against a mock.
// The warmup scenario runs first; only the "measure" scenario is reported.
import http from 'k6/http';
import { check } from 'k6';

const TARGETS = (__ENV.TARGET || 'http://gateway:8080/v1/chat/completions').split(',');
const KEY = __ENV.KEY || '';
const STREAM = __ENV.STREAM === '1';
const RATE = parseInt(__ENV.RATE || '100', 10);
const DURATION = __ENV.DURATION || '30s';
const WARMUP = __ENV.WARMUP || '10s';
const VUS = Math.max(50, Math.ceil(RATE * 0.15));

export const options = {
  discardResponseBodies: false,
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
  scenarios: {
    warmup: {
      executor: 'constant-arrival-rate', exec: 'chat', rate: Math.max(10, Math.floor(RATE / 2)),
      timeUnit: '1s', duration: WARMUP, preAllocatedVUs: VUS, maxVUs: VUS * 4,
    },
    measure: {
      executor: 'constant-arrival-rate', exec: 'chat', rate: RATE, timeUnit: '1s', duration: DURATION,
      startTime: WARMUP, preAllocatedVUs: VUS, maxVUs: VUS * 4, gracefulStop: '5s',
    },
  },
  // Thresholds that always pass, declared so k6 reports per-scenario sub-metrics.
  thresholds: {
    'http_req_duration{scenario:measure}': ['max>=0'],
    'http_req_waiting{scenario:measure}': ['max>=0'],
    'http_req_failed{scenario:measure}': ['rate>=0'],
    'http_reqs{scenario:measure}': ['count>=0'],
    'checks{scenario:measure}': ['rate>=0'],
    'dropped_iterations{scenario:measure}': ['count>=0'],
    'http_reqs{scenario:measure,status:200}': ['count>=0'],
    'http_reqs{scenario:measure,status:429}': ['count>=0'],
    'http_reqs{scenario:measure,status:503}': ['count>=0'],
  },
};

const body = JSON.stringify({
  model: __ENV.MODEL || 'support-default',
  messages: [{ role: 'user', content: 'سفرمو یه دقیقه بعد از قبول راننده لغو کردم، چرا پول کم شد؟' }],
  max_tokens: 64,
  temperature: 0,
  stream: STREAM,
});
const headers = { 'Content-Type': 'application/json' };
if (KEY) headers.Authorization = `Bearer ${KEY}`;

export function chat() {
  const target = TARGETS[__ITER % TARGETS.length];
  const res = http.post(target, body, { headers, timeout: '15s' });
  check(res, {
    complete: (r) => r.status === 200 && (STREAM ? r.body.includes('data: [DONE]') : r.body.includes('"choices"')),
  });
}

export function handleSummary(data) {
  return { [__ENV.OUT || '/out/summary.json']: JSON.stringify(data, null, 1) };
}
