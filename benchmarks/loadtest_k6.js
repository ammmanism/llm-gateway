// k6 load test for llm-gateway — PR #4 overhead/chaos proof workload.
//
// Scenarios (mixed realistic traffic):
//   1. semantic_cache : exact repeats + paraphrases of a seeded prompt
//   2. passthrough    : unique JSON completions through the gateway
//   3. streaming_sse  : unique SSE streams (chunk passthrough + metering)
//   4. burst_rpm      : burst exceeding the tenant RPM limit -> clean 429s
//   5. fault_failover : primary mock forced to 503 (X-Mock-Fail-Rate: 1);
//                       circuit-breaker failover must absorb it with
//                       zero user-facing 5xx
//
// Run against the 1-command stack (docker compose up):
//   BASE_URL=http://localhost:8000 k6 run benchmarks/loadtest_k6.js
// Without k6 installed, `python benchmarks/run_loadtest.py` reproduces the
// same scenario mix and writes the same summary/timeseries artifacts
// (see benchmarks/results/loadtest_summary.json).
//
// Env: BASE_URL (default http://localhost:8000), API_KEY (default sk-loadtest)

import http from "k6/http";
import { check, sleep } from "k6";
import { Rate, Trend } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const API_KEY = __ENV.API_KEY || "sk-loadtest";

const rateLimited = new Rate("gateway_rate_limited");
const overheadMs = new Trend("gateway_overhead_ms", true);

export const options = {
  scenarios: {
    semantic_cache: {
      executor: "constant-vus",
      vus: 5,
      duration: "20s",
      exec: "cacheHits",
    },
    passthrough: {
      executor: "constant-vus",
      vus: 10,
      duration: "20s",
      exec: "passthrough",
    },
    streaming_sse: {
      executor: "constant-vus",
      vus: 5,
      duration: "20s",
      exec: "streaming",
    },
    burst_rpm: {
      executor: "per-vu-iterations",
      vus: 20,
      iterations: 10,
      exec: "burst",
    },
    fault_failover: {
      executor: "constant-vus",
      vus: 5,
      duration: "20s",
      exec: "faultFailover",
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.05"],
    gateway_rate_limited: ["rate<1.0"],
    gateway_overhead_ms: ["p(95)<5"],
  },
};

const SEEDED = "Summarize the refund policy for annual plans";
const PARAPHRASES = [
  "Summarize the refund policy for yearly plans",
  "Give me a summary of our annual plan refund policy",
  "How does the yearly subscription refund policy work?",
];

function headers(extra = {}) {
  return {
    headers: Object.assign(
      { Authorization: `Bearer ${API_KEY}`, "Content-Type": "application/json" },
      extra
    ),
  };
}

function chat(prompt, extraHeaders = {}) {
  return http.post(
    `${BASE_URL}/v1/chat/completions`,
    JSON.stringify({
      model: "mock-model",
      messages: [{ role: "user", content: prompt }],
      stream: false,
    }),
    headers(extraHeaders)
  );
}

export function cacheHits() {
  // One in every four requests is a paraphrase; the rest are exact repeats.
  const prompt = Math.random() < 0.25
    ? PARAPHRASES[Math.floor(Math.random() * PARAPHRASES.length)]
    : SEEDED;
  const res = chat(prompt);
  check(res, { "cache scenario 200": (r) => r.status === 200 });
  overheadMs.add(res.timings.duration);
  sleep(0.1);
}

export function passthrough() {
  const prompt = `Unique passthrough prompt ${__VU} ${Date.now()} ${Math.random()}`;
  const res = chat(prompt);
  check(res, { "passthrough 200": (r) => r.status === 200 });
  overheadMs.add(res.timings.duration);
  sleep(0.05);
}

export function streaming() {
  const res = http.post(
    `${BASE_URL}/v1/chat/completions`,
    JSON.stringify({
      model: "mock-model",
      messages: [{ role: "user", content: `Stream scenario ${Date.now()}` }],
      stream: true,
    }),
    headers()
  );
  check(res, {
    "stream 200": (r) => r.status === 200,
    "stream has DONE": (r) => r.body.includes("[DONE]"),
  });
  sleep(0.1);
}

export function burst() {
  // Deliberately exceeds the per-key RPM limit: expect clean 429s,
  // never 500s, and Retry-After present on rejections.
  const res = chat("burst probe", { "X-Estimated-Tokens": "100" });
  const limited = res.status === 429;
  rateLimited.add(limited);
  if (limited) {
    check(res, { "429 has Retry-After": (r) => !!r.headers["Retry-After"] });
  }
}

export function faultFailover() {
  // Force the primary mock to fail every request; the gateway must fail
  // over to the secondary with zero user-facing 5xx.
  const res = chat(`failover probe ${Date.now()}`, { "X-Mock-Fail-Rate": "1.0" });
  check(res, { "failover absorbed (2xx)": (r) => r.status >= 200 && r.status < 300 });
  sleep(0.1);
}

export default function () {
  chat(SEEDED);
}
