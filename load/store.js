// One local k6 process owns both arrival schedules. Each iteration sends at most one request.
import http from 'k6/http';
import exec from 'k6/execution';
import { Counter } from 'k6/metrics';

const plan = JSON.parse(open('./run.json'));
const run = plan.run_id;
const capture = __ENV.CAPTURE_ID;
const gateway = __ENV.FIXTURE_PORT
  ? 'http://127.0.0.1:' + __ENV.FIXTURE_PORT
  : 'http://gateway.bfd-store.svc.cluster.local:8080';
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
if (!uuid.test(run) || !uuid.test(capture) || plan.profile !== 'store-11-v1' ||
    (__ENV.FIXTURE_PORT && !/^[1-9][0-9]{0,4}$/.test(__ENV.FIXTURE_PORT))) {
  throw new Error('Invalid run, capture or loopback fixture');
}
const [listing, purchase] = plan.streams;
const { preallocated_vus, graceful_stop_s } = plan.generator;
const purchaseBody = JSON.stringify(purchase.body);
const starts = new Counter('client_start');
const terminals = new Counter('client_terminal');
const excluded = new Counter('boundary_calls');
const counts = ['client_start', 'client_terminal', 'boundary_calls', 'dropped_iterations', 'http_reqs', 'iterations'];

function schedule(stream) {
  return {
    executor: 'constant-arrival-rate', exec: stream.id, rate: stream.starts_per_second,
    timeUnit: '1s', duration: stream.duration_s + 's', gracefulStop: graceful_stop_s + 's',
    preAllocatedVUs: preallocated_vus, maxVUs: preallocated_vus,
  };
}

// Request separate counters in the k6 summary without using HTTP success to stop the load.
const thresholds = {};
for (const stream of plan.streams) {
  for (const name of counts) thresholds[name + '{scenario:' + stream.id + '}'] = ['count>=0'];
}

export const options = {
  scenarios: { browse: schedule(listing), checkout: schedule(purchase) },
  tags: { run_id: run, capture_id: capture },
  systemTags: ['scenario', 'name', 'status', 'error_code'],
  maxRedirects: 0, noConnectionReuse: true, discardResponseBodies: true, throw: false,
  thresholds,
};

function emit(event) {
  console.log(JSON.stringify({ run_id: run, capture_id: capture, ...event }));
}

export function setup() {
  const setup_ms = Date.now();
  emit({ type: 'setup', ms: setup_ms, manifest_sha256: plan.manifest_sha256 });
  return { setup_ms };
}

function request(stream, data) {
  const operation = stream.id;
  const iteration = exec.scenario.iterationInTest;
  const identity = { operation, iteration, vu_id: exec.vu.idInTest, origin_ms: exec.scenario.startTime };
  const time = Date.now();
  // Some executor versions can dispatch one last callback at the right boundary.
  if (iteration >= stream.starts_per_second * stream.duration_s || time >= identity.origin_ms + stream.duration_s * 1000) {
    excluded.add(1);
    emit({ type: 'boundary', ...identity, ms: time });
    return;
  }
  const headers = operation === 'checkout' ? {
    'Content-Type': 'application/json',
    'Idempotency-Key': run + ':' + operation + ':' + iteration,
  } : {};
  const params = {
    timeout: stream.timeout_ms + 'ms', redirects: 0, headers,
    tags: { name: operation }, responseCallback: http.expectedStatuses(stream.status),
  };
  const started = Date.now();
  starts.add(1);
  emit({ type: 'start', ...identity, ms: started, setup_ms: data.setup_ms });
  const response = http.request(stream.method, gateway + stream.path, operation === 'checkout' ? purchaseBody : null, params);
  const finished = Date.now();
  terminals.add(1);
  emit({
    type: 'terminal', ...identity, ms: finished, start_ms: started, status: response.status,
    error_code: response.error_code || 0, has_error: Boolean(response.error),
    elapsed_ms: finished - started, http_duration_ms: response.timings.duration,
  });
}

export function browse(data) { request(listing, data); }
export function checkout(data) { request(purchase, data); }

export function teardown(data) {
  emit({ type: 'teardown', ms: Date.now(), setup_ms: data.setup_ms });
}

export function handleSummary(data) {
  const streams = {};
  for (const stream of plan.streams) {
    const row = { planned: stream.starts_per_second * stream.duration_s };
    for (const name of counts) {
      const metric = data.metrics[name + '{scenario:' + stream.id + '}'];
      row[name] = metric ? metric.values.count : 0;
    }
    streams[stream.id] = row;
  }
  const summary = { version: 1, run_id: run, capture_id: capture, manifest_sha256: plan.manifest_sha256, streams };
  return { [capture + '.summary.json']: JSON.stringify(summary) + '\n' };
}
