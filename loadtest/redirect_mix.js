// Redirect-heavy mix: about 100 reads per create, ~1% of reads for unknown
// codes, known codes picked with a Zipf-like (log-uniform) popularity.
//
// Env (set by scripts/loadtest.sh): TARGET, VUS, DURATION, WARMUP.
import http from "k6/http";
import { check } from "k6";
import { SharedArray } from "k6/data";

const TARGET = __ENV.TARGET || "http://app:8000";
const VUS = parseInt(__ENV.VUS || "50", 10);
const DURATION = __ENV.DURATION || "60s";
const WARMUP = __ENV.WARMUP || "15s";

const BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";

const codes = new SharedArray("codes", () =>
  open("/loadtest/data/codes.txt").split("\n").filter((line) => line.length > 0)
);

// 404 is the expected answer for unknown codes, so each request kind declares
// its own expected status; http_req_failed then counts only real surprises.
const expectRedirect = http.expectedStatuses(302);
const expectNotFound = http.expectedStatuses(404);
const expectCreated = http.expectedStatuses(201);

export const options = {
  maxRedirects: 0, // the 302 itself is the measured response
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
  scenarios: {
    warmup: {
      executor: "constant-vus",
      exec: "redirectMix",
      vus: VUS,
      duration: WARMUP,
    },
    measure: {
      executor: "constant-vus",
      exec: "redirectMix",
      vus: VUS,
      startTime: WARMUP,
      duration: DURATION,
    },
  },
  // Always-true limits: declaring a threshold on a tagged submetric is what
  // makes k6 include the measure-only numbers in the summary export. The
  // per-`kind` entries export the create/redirect split; Stage 2's JSON has
  // only the combined metric, so the split starts at Stage 3.
  thresholds: {
    "http_req_duration{scenario:measure}": ["max>=0"],
    "http_req_failed{scenario:measure}": ["rate>=0"],
    "http_reqs{scenario:measure}": ["count>=0"],
    "checks{scenario:measure}": ["rate>=0"],
    "http_req_duration{scenario:measure,kind:create}": ["max>=0"],
    "http_req_duration{scenario:measure,kind:redirect}": ["max>=0"],
    "http_req_failed{scenario:measure,kind:create}": ["rate>=0"],
    "http_req_failed{scenario:measure,kind:redirect}": ["rate>=0"],
    "http_reqs{scenario:measure,kind:create}": ["count>=0"],
    "http_reqs{scenario:measure,kind:redirect}": ["count>=0"],
  },
};

function randomCode() {
  let code = "";
  for (let i = 0; i < 7; i++) {
    code += BASE62[Math.floor(Math.random() * BASE62.length)];
  }
  return code;
}

// Log-uniform rank: P(rank = k) is proportional to 1/(k+1), i.e. Zipf with s = 1.
function zipfRank(n) {
  return Math.floor(Math.exp(Math.random() * Math.log(n + 1))) - 1;
}

export function redirectMix() {
  if (Math.random() < 1 / 101) {
    const body = JSON.stringify({
      url: `https://example.com/load/${__VU}-${__ITER}-${Math.floor(Math.random() * 1e9)}`,
    });
    const res = http.post(`${TARGET}/api/urls`, body, {
      headers: { "Content-Type": "application/json" },
      tags: { kind: "create" },
      responseCallback: expectCreated,
    });
    check(res, { "create is 201": (r) => r.status === 201 });
  } else if (Math.random() < 0.01) {
    const res = http.get(`${TARGET}/${randomCode()}`, {
      tags: { kind: "redirect" },
      responseCallback: expectNotFound,
    });
    check(res, { "unknown is 404": (r) => r.status === 404 });
  } else {
    const res = http.get(`${TARGET}/${codes[zipfRank(codes.length)]}`, {
      tags: { kind: "redirect" },
      responseCallback: expectRedirect,
    });
    check(res, { "known is 302": (r) => r.status === 302 });
  }
}
