/* eslint-disable */
/**
 * =========================================================================
 * k6 load test.
 *
 *   k6 run scripts/load-test.js
 *   k6 run -e BASE_URL=https://staging.sho.rt -e API_KEY=... scripts/load-test.js
 *   k6 run -e SCENARIO=spike scripts/load-test.js
 *
 * What this measures, and why it is shaped this way
 * -------------------------------------------------
 * The realistic traffic mix for a URL shortener is enormously read-heavy:
 * roughly one link created per thousand redirects. Load-testing the write path
 * at the same rate as the read path would produce numbers that describe a
 * system nobody operates.
 *
 * So the scenarios below run concurrently with very different rates:
 *
 *   redirects  -- constant arrival rate, the SLO-bearing path
 *   creates    -- a trickle, to keep the corpus growing and exercise writes
 *   analytics  -- occasional, the expensive aggregate query
 *
 * The thresholds are the SLOs declared in
 * backend/app/tests/test_performance.py. A test asserts they stay in sync, so
 * changing one here without changing the other fails the build.
 * =========================================================================
 */

import http from 'k6/http';
import { check, group, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';
import { randomIntBetween } from 'https://jslib.k6.io/k6-utils/1.4.0/index.js';

// -------------------------------------------------------------------------
// Configuration
// -------------------------------------------------------------------------
const BASE_URL = __ENV.BASE_URL || 'http://localhost:8080';
const API_KEY = __ENV.API_KEY || 'local-dev-admin-key-change-me';
const SCENARIO = __ENV.SCENARIO || 'default';

// -------------------------------------------------------------------------
// Custom metrics
//
// The built-in http_req_duration mixes every endpoint together, which hides a
// slow redirect behind fast health checks. Per-operation trends are what make
// the results actionable.
// -------------------------------------------------------------------------
const redirectDuration = new Trend('redirect_duration', true);
const createDuration = new Trend('create_link_duration', true);
const analyticsDuration = new Trend('analytics_duration', true);

const redirectSuccess = new Rate('redirect_success_rate');
const createSuccess = new Rate('create_link_success_rate');

const cacheHits = new Counter('inferred_cache_hits');
const rateLimited = new Counter('rate_limited_responses');

// Links created during the ramp-up, reused by the redirect scenario. A shared
// array would be better (SharedArray), but it must be populated at init time
// and these links do not exist yet -- so we seed a corpus in `setup`.
let createdCodes = [];

// -------------------------------------------------------------------------
// Scenarios
// -------------------------------------------------------------------------
const scenarios = {
  default: {
    // Redirects: the hot path. `constant-arrival-rate` (open model) rather than
    // constant-VUs (closed model) because real users do not wait for your
    // previous response before making the next request. A closed model
    // self-throttles under load and hides the very degradation you are testing
    // for.
    redirects: {
      executor: 'ramping-arrival-rate',
      startRate: 10,
      timeUnit: '1s',
      preAllocatedVUs: 50,
      maxVUs: 300,
      stages: [
        { target: 50, duration: '30s' }, // warm up
        { target: 200, duration: '1m' }, // nominal
        { target: 200, duration: '2m' }, // steady state -- where the SLO is judged
        { target: 400, duration: '1m' }, // peak
        { target: 0, duration: '30s' }, // ramp down
      ],
      exec: 'redirectScenario',
      tags: { operation: 'redirect' },
    },

    // Writes: ~1/1000 of the read rate, matching real usage.
    creates: {
      executor: 'constant-arrival-rate',
      rate: 2,
      timeUnit: '1s',
      duration: '5m',
      preAllocatedVUs: 5,
      maxVUs: 20,
      exec: 'createScenario',
      tags: { operation: 'create' },
    },

    // The analytics aggregate. Low rate, high cost per request.
    analytics: {
      executor: 'constant-arrival-rate',
      rate: 1,
      timeUnit: '5s',
      duration: '5m',
      preAllocatedVUs: 2,
      maxVUs: 5,
      exec: 'analyticsScenario',
      tags: { operation: 'analytics' },
    },
  },

  // A sudden 20x jump. Tests whether the HPA reacts before the SLO is breached
  // and whether the cache absorbs the burst -- the "our link went viral"
  // scenario, which is the realistic failure mode for a shortener.
  spike: {
    spike: {
      executor: 'ramping-arrival-rate',
      startRate: 20,
      timeUnit: '1s',
      preAllocatedVUs: 100,
      maxVUs: 800,
      stages: [
        { target: 20, duration: '30s' },
        { target: 400, duration: '10s' }, // the spike
        { target: 400, duration: '1m' },
        { target: 20, duration: '30s' },
        { target: 20, duration: '1m' }, // recovery
      ],
      exec: 'redirectScenario',
    },
  },

  // A long, gentle run. Finds leaks, connection-pool exhaustion and slow
  // degradation -- none of which show up in a five-minute test.
  soak: {
    soak: {
      executor: 'constant-arrival-rate',
      rate: 50,
      timeUnit: '1s',
      duration: '2h',
      preAllocatedVUs: 50,
      maxVUs: 200,
      exec: 'redirectScenario',
    },
  },

  // Finds the point at which the service falls over. Run it deliberately, never
  // against production.
  stress: {
    stress: {
      executor: 'ramping-arrival-rate',
      startRate: 50,
      timeUnit: '1s',
      preAllocatedVUs: 100,
      maxVUs: 2000,
      stages: [
        { target: 200, duration: '1m' },
        { target: 500, duration: '2m' },
        { target: 1000, duration: '2m' },
        { target: 2000, duration: '2m' },
        { target: 0, duration: '1m' },
      ],
      exec: 'redirectScenario',
    },
  },
};

export const options = {
  scenarios: scenarios[SCENARIO] || scenarios.default,

  // ---------------------------------------------------------------------
  // Thresholds == the SLOs. A threshold breach makes k6 exit non-zero, which
  // is what turns this from a report into a CI gate.
  //
  // These exact strings are asserted by
  // backend/app/tests/test_performance.py::test_k6_thresholds_match_the_declared_slos
  // so the load test and the declared SLOs cannot silently drift apart.
  // ---------------------------------------------------------------------
  thresholds: {
    // The headline SLO: p95 under 200ms, p99 under 500ms.
    'redirect_duration': ['p(95)<200', 'p(99)<500'],
    // Creation is allowed to be slower: it is a database write, and it is rare.
    'create_link_duration': ['p(95)<400'],
    // The aggregate query, served from a 30s cache most of the time.
    'analytics_duration': ['p(95)<800'],

    // Under 1% errors overall.
    'http_req_failed': ['rate<0.01'],
    'redirect_success_rate': ['rate>0.99'],
    'create_link_success_rate': ['rate>0.95'],

    // Per-scenario duration, tagged so a slow create cannot mask a fast redirect.
    'http_req_duration{operation:redirect}': ['p(95)<200'],
  },

  // Do not follow the 301: we are measuring OUR response, not example.com's.
  // Without this every redirect measurement includes a third-party round trip.
  noVUConnectionReuse: false,
  discardResponseBodies: false,

  // Realistic client behaviour.
  userAgent: 'k6-loadtest/1.0 (+https://github.com/example-org/urlshortener)',

  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

// -------------------------------------------------------------------------
// Setup: seed a corpus of links to redirect to.
//
// Runs once, before any VU starts. Without a corpus the redirect scenario would
// only ever hit 404s -- which is fast, cached, and measures nothing useful.
// -------------------------------------------------------------------------
export function setup() {
  console.log(`Target: ${BASE_URL}`);
  console.log(`Scenario: ${SCENARIO}`);

  const codes = [];
  const corpusSize = 50;

  for (let i = 0; i < corpusSize; i++) {
    const response = http.post(
      `${BASE_URL}/api/links`,
      JSON.stringify({ long_url: `https://example.com/loadtest/${i}?seed=${Date.now()}` }),
      { headers: { 'Content-Type': 'application/json' }, tags: { operation: 'setup' } },
    );

    if (response.status === 201) {
      codes.push(response.json('short_code'));
    } else if (response.status === 429) {
      // The write rate limit is doing its job. Back off and keep going with a
      // smaller corpus rather than failing the whole run.
      console.warn(`Rate limited while seeding at i=${i}; continuing with ${codes.length} links`);
      sleep(2);
    }
  }

  if (codes.length === 0) {
    throw new Error(
      'Could not seed any links. Is the API reachable and is the write rate limit too tight?',
    );
  }

  console.log(`Seeded ${codes.length} links`);
  return { codes };
}

// -------------------------------------------------------------------------
// Scenarios
// -------------------------------------------------------------------------

/**
 * The hot path: resolve a short code and measure the 301.
 *
 * The access pattern is deliberately skewed -- 80% of requests hit 20% of the
 * links, which is what real link traffic looks like and what makes the cache
 * hit ratio meaningful. Uniform random access would understate the cache.
 */
export function redirectScenario(data) {
  const codes = data.codes;

  // Zipf-ish: most traffic to the first 20% of the corpus.
  const hotSetSize = Math.max(1, Math.floor(codes.length * 0.2));
  const index =
    Math.random() < 0.8
      ? randomIntBetween(0, hotSetSize - 1)
      : randomIntBetween(0, codes.length - 1);

  const code = codes[index];

  const response = http.get(`${BASE_URL}/${code}`, {
    // The measurement is of our 301, not of the destination.
    redirects: 0,
    tags: { name: 'redirect', operation: 'redirect' },
  });

  redirectDuration.add(response.timings.duration);
  const ok = check(response, {
    'redirect returns 301': (r) => r.status === 301,
    'redirect has a Location header': (r) => !!r.headers['Location'],
    'redirect is cacheable': (r) => (r.headers['Cache-Control'] || '').includes('max-age'),
  });
  redirectSuccess.add(ok);

  if (response.status === 429) rateLimited.add(1);
  // A sub-10ms response could not have involved a database round trip.
  if (response.timings.duration < 10) cacheHits.add(1);
}

/** The write path. */
export function createScenario() {
  const payload = JSON.stringify({
    long_url: `https://example.com/created/${__VU}/${__ITER}?t=${Date.now()}`,
  });

  const response = http.post(`${BASE_URL}/api/links`, payload, {
    headers: { 'Content-Type': 'application/json' },
    tags: { name: 'create_link', operation: 'create' },
  });

  createDuration.add(response.timings.duration);
  const ok = check(response, {
    'create returns 201': (r) => r.status === 201,
    'create returns a short_code': (r) => r.status === 201 && !!r.json('short_code'),
    'create returns a short_url': (r) => r.status === 201 && !!r.json('short_url'),
  });
  createSuccess.add(ok);

  if (response.status === 429) rateLimited.add(1);

  // Immediately follow the new link: this is the real user journey, and it is
  // also what verifies the write-through cache warms correctly.
  if (response.status === 201) {
    const code = response.json('short_code');
    const followUp = http.get(`${BASE_URL}/${code}`, {
      redirects: 0,
      tags: { name: 'redirect_new', operation: 'redirect' },
    });
    check(followUp, { 'a newly created link redirects immediately': (r) => r.status === 301 });
  }
}

/** The privileged aggregate query. */
export function analyticsScenario() {
  group('analytics', () => {
    const response = http.get(`${BASE_URL}/api/analytics?limit=10&window_hours=24`, {
      headers: { 'X-API-Key': API_KEY },
      tags: { name: 'analytics', operation: 'analytics' },
    });

    analyticsDuration.add(response.timings.duration);
    check(response, {
      'analytics returns 200': (r) => r.status === 200,
      'analytics returns items': (r) => r.status === 200 && Array.isArray(r.json('items')),
      'analytics is not cacheable by a shared cache': (r) =>
        (r.headers['Cache-Control'] || '').includes('no-store'),
    });

    // A 401 here means the API key is wrong -- worth failing loudly rather than
    // silently reporting a fast 401 as a fast response.
    if (response.status === 401) {
      console.error('Analytics returned 401: check the API_KEY environment variable');
    }
  });
}

// -------------------------------------------------------------------------
// Teardown / reporting
// -------------------------------------------------------------------------
export function teardown(data) {
  console.log(`Finished. Corpus size was ${data.codes.length}.`);
}

/**
 * Custom summary. The default k6 output is comprehensive but not readable at a
 * glance; this puts the SLO verdicts at the top, where they belong.
 */
export function handleSummary(data) {
  const p95 = (metric) => data.metrics[metric]?.values?.['p(95)']?.toFixed(1) ?? 'n/a';
  const p99 = (metric) => data.metrics[metric]?.values?.['p(99)']?.toFixed(1) ?? 'n/a';
  const rate = (metric) =>
    data.metrics[metric]?.values?.rate !== undefined
      ? (data.metrics[metric].values.rate * 100).toFixed(2) + '%'
      : 'n/a';

  const lines = [
    '',
    '='.repeat(72),
    ' SLO SUMMARY',
    '='.repeat(72),
    ` Redirect p95 .......... ${p95('redirect_duration')} ms   (SLO: < 200 ms)`,
    ` Redirect p99 .......... ${p99('redirect_duration')} ms   (SLO: < 500 ms)`,
    ` Create p95 ............ ${p95('create_link_duration')} ms   (SLO: < 400 ms)`,
    ` Analytics p95 ......... ${p95('analytics_duration')} ms   (SLO: < 800 ms)`,
    '',
    ` Redirect success ...... ${rate('redirect_success_rate')}   (SLO: > 99%)`,
    ` Create success ........ ${rate('create_link_success_rate')}   (SLO: > 95%)`,
    ` HTTP failures ......... ${rate('http_req_failed')}   (SLO: < 1%)`,
    '',
    ` Inferred cache hits ... ${data.metrics.inferred_cache_hits?.values?.count ?? 0}`,
    ` Rate limited .......... ${data.metrics.rate_limited_responses?.values?.count ?? 0}`,
    '='.repeat(72),
    '',
  ];

  return {
    stdout: lines.join('\n'),
    // Machine-readable output for CI to archive and trend over time.
    'load-test-summary.json': JSON.stringify(data, null, 2),
  };
}
