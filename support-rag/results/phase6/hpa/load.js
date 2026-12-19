import http from 'k6/http';
import { check } from 'k6';
export const options = {
  discardResponseBodies: true,
  scenarios: { load: {
    executor: 'ramping-arrival-rate', startRate: 50, timeUnit: '1s',
    preAllocatedVUs: 200, maxVUs: 800,
    stages: [
      { target: __ENV.RATE * 1, duration: '60s' },
      { target: __ENV.RATE * 1, duration: __ENV.HOLD },
      { target: 0, duration: '10s' },
    ],
  } },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};
const body = JSON.stringify({ model: 'support-default', max_tokens: 16,
  messages: [{ role: 'user', content: 'hpa drill' }] });
const params = { headers: { 'Content-Type': 'application/json',
  Authorization: 'Bearer rahro-local-loadtest' } };
export default function () {
  const r = http.post('http://gateway:8080/v1/chat/completions', body, params);
  check(r, { ok: (res) => res.status === 200 });
}
export function handleSummary(data) { return { stdout: JSON.stringify(data) }; }
