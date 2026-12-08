import {ensureOffscreenDocument, sendOffscreenCommand} from './offscreen_client.js';

const attached = new Set();
const traceWaiters = new Map();
const screencastConsumers = new Map();
const screencastRenderLoops = new Map();
const networkSessions = new Map();

const DEFAULT_NETWORK_RECENT_LIMIT = 200;
const DEFAULT_NETWORK_CAPTURE_LIMIT = 200;
const DEFAULT_TRACE_CAPTURE_LIMIT = 200;
const INLINE_TEXT_MAX_BYTES = 128 * 1024;
const INLINE_BINARY_MAX_BYTES = 64 * 1024;
const MAX_CAPTURE_BODY_BYTES = 8 * 1024 * 1024;
const STATIC_RESOURCE_TYPES = new Set(['image', 'stylesheet', 'script', 'font', 'media']);
const DEFAULT_ATTACH_WAIT_TIMEOUT_MS = 1500;
const DEFAULT_ATTACH_POLL_INTERVAL_MS = 50;
const DEFAULT_ATTACH_RETRY_COUNT = 2;
const DEFAULT_ATTACH_RETRY_DELAY_MS = 100;

const textEncoder = new TextEncoder();
const textDecoder = new TextDecoder();

function isDebuggableUrl(url = '') {
  return url.startsWith('http://') || url.startsWith('https://') || url.startsWith('file://') || url === 'about:blank';
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForDebuggableTab(
  tabId,
  {
    timeoutMs = DEFAULT_ATTACH_WAIT_TIMEOUT_MS,
    pollIntervalMs = DEFAULT_ATTACH_POLL_INTERVAL_MS,
  } = {},
) {
  const deadline = Date.now() + Math.max(0, Number(timeoutMs) || 0);
  let tab = await chrome.tabs.get(tabId);
  while (!isDebuggableUrl(tab.url || '') && Date.now() < deadline) {
    await sleep(Math.max(0, Number(pollIntervalMs) || 0));
    tab = await chrome.tabs.get(tabId);
  }
  return tab;
}

function encodeUtf8(value = '') {
  return textEncoder.encode(String(value || ''));
}

function decodeUtf8(bytes) {
  return textDecoder.decode(bytes);
}

function bytesToBase64(bytes) {
  let text = '';
  for (let index = 0; index < bytes.length; index += 0x8000) {
    text += String.fromCharCode(...bytes.subarray(index, index + 0x8000));
  }
  return btoa(text);
}

function decodeBase64Bytes(value = '') {
  return Uint8Array.from(atob(String(value || '')), (char) => char.charCodeAt(0));
}

function base64ByteLength(value = '') {
  const normalized = String(value || '');
  if (!normalized) {
    return 0;
  }
  let padding = 0;
  if (normalized.endsWith('==')) {
    padding = 2;
  } else if (normalized.endsWith('=')) {
    padding = 1;
  }
  return Math.floor((normalized.length * 3) / 4) - padding;
}

function cloneJson(value) {
  return JSON.parse(JSON.stringify(value));
}

function normalizeHeaders(headers = {}) {
  const normalized = {};
  for (const [key, value] of Object.entries(headers || {})) {
    normalized[String(key)] = Array.isArray(value) ? value.join(', ') : String(value ?? '');
  }
  return normalized;
}

function extractMimeType(headers = {}, fallback = '') {
  for (const [key, value] of Object.entries(headers || {})) {
    if (String(key).toLowerCase() !== 'content-type') {
      continue;
    }
    return String(value || '').split(';', 1)[0].trim().toLowerCase();
  }
  return String(fallback || '').split(';', 1)[0].trim().toLowerCase();
}

function parseContentLength(headers = {}) {
  for (const [key, value] of Object.entries(headers || {})) {
    if (String(key).toLowerCase() !== 'content-length') {
      continue;
    }
    const parsed = Number.parseInt(String(value || ''), 10);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function chooseBodyFilename(publicRequestId, url = '', mimeType = '') {
  try {
    const parsed = new URL(url);
    const pathname = parsed.pathname || '';
    const suffix = pathname.includes('.') ? pathname.slice(pathname.lastIndexOf('.')) : '';
    if (suffix) {
      return `${publicRequestId}${suffix}`;
    }
  } catch (_error) {
    // ignore invalid URLs
  }
  if (mimeType.includes('json')) return `${publicRequestId}.json`;
  if (mimeType.includes('html')) return `${publicRequestId}.html`;
  if (mimeType.includes('xml')) return `${publicRequestId}.xml`;
  if (mimeType.startsWith('text/')) return `${publicRequestId}.txt`;
  if (mimeType.includes('javascript')) return `${publicRequestId}.js`;
  if (mimeType.includes('css')) return `${publicRequestId}.css`;
  if (mimeType.includes('svg')) return `${publicRequestId}.svg`;
  return `${publicRequestId}.bin`;
}

function isTextualMime(mimeType = '') {
  const normalized = String(mimeType || '').toLowerCase();
  if (!normalized) {
    return false;
  }
  if (normalized.startsWith('text/')) {
    return true;
  }
  return ['json', 'xml', 'javascript', 'ecmascript', 'svg', 'x-www-form-urlencoded'].some((token) => normalized.includes(token));
}

function isStaticResourceType(resourceType = '') {
  return STATIC_RESOURCE_TYPES.has(String(resourceType || '').toLowerCase());
}

function normalizeResourceType(resourceType = '') {
  return String(resourceType || '').toLowerCase();
}

function trimArray(items, limit) {
  while (items.length > limit) {
    items.shift();
  }
}

function readRequestJson(value) {
  if (typeof value !== 'string' || value.length > INLINE_TEXT_MAX_BYTES ||
      new TextEncoder().encode(value).length > INLINE_TEXT_MAX_BYTES) throw new Error('Request JSON unavailable.');
  return JSON.parse(value, (_key, item) => {
    if (typeof item === 'number' && (!Number.isFinite(item) || (Number.isInteger(item) && !Number.isSafeInteger(item)))) {
      throw new Error('Unsupported JSON number.');
    }
    return item;
  });
}

function jsonEqual(left, right) {
  if (left === right) return true;
  if (!left || !right || typeof left !== 'object' || typeof right !== 'object' || Array.isArray(left) !== Array.isArray(right)) return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length && keys.every(key => Object.hasOwn(right, key) && jsonEqual(left[key], right[key]));
}

function matchesRequestJson(body, conditions) {
  try {
    const document = readRequestJson(body);
    return conditions.every(([path, expected]) => {
      let value = document;
      for (const key of path) {
        if (!value || typeof value !== 'object' || (Array.isArray(value) && !/^(0|[1-9][0-9]*)$/.test(key)) ||
            !Object.hasOwn(value, key)) return false;
        value = value[key];
      }
      return jsonEqual(value, expected);
    });
  } catch (_error) {
    return false;
  }
}

function networkFilter(session, filter, after) {
  let afterSequence = null;
  if (after != null) {
    const parts = String(after).split(':');
    afterSequence = Number(parts[1]);
    if (parts.length !== 2 || parts[0] !== session.generation || !/^\d{1,16}$/.test(parts[1]) ||
        !Number.isSafeInteger(afterSequence) || afterSequence > session.sequence) throw invalidNetworkCursor();
  }
  const conditions = (filter.request_json_eq || []).map(([pointer, encoded]) => [
    pointer.split('/').slice(1).map(part => part.replace(/~1/g, '/').replace(/~0/g, '~')),
    readRequestJson(encoded),
  ]);
  return {...filter, afterSequence, conditions};
}

function invalidNetworkCursor() {
  const error = new Error('Network cursor is stale or belongs to a different page. Run network-start.');
  error.code = 'INVALID_NETWORK_CURSOR';
  error.browserDetails = {execution_state: 'not_started'};
  return error;
}

export function observationTimeout(seconds, stage = 'browser_wait', networkWait) {
  const error = new Error(`Timed out during ${stage.replaceAll('_', ' ')} after ${seconds} seconds.`);
  error.browserDetails = {failure_kind: 'timeout', timeout: {stage, timeout_seconds: seconds}};
  if (networkWait) error.browserDetails.network_wait = networkWait;
  return error;
}

function matchesNetworkFilter(record, filter = {}, {beforeResponse = false} = {}) {
  if (filter.afterSequence != null && record.start_sequence <= filter.afterSequence) return false;
  if (!filter.include_static && isStaticResourceType(record.resource_type)) {
    return false;
  }
  if (filter.url_contains && !String(record.url || '').includes(String(filter.url_contains))) {
    return false;
  }
  if (filter.url_regex) {
    try {
      const regex = new RegExp(String(filter.url_regex));
      if (!regex.test(String(record.url || ''))) {
        return false;
      }
    } catch (_error) {
      return false;
    }
  }
  if (filter.method && String(record.method || '').toUpperCase() !== String(filter.method || '').toUpperCase()) {
    return false;
  }
  if (!beforeResponse && filter.status != null && Number(record.status || 0) !== Number(filter.status)) {
    return false;
  }
  if (filter.resource_type && String(record.resource_type || '') !== String(filter.resource_type || '')) {
    return false;
  }
  if (!beforeResponse && filter.mime_contains && !String(record.mime_type || '').toLowerCase().includes(String(filter.mime_contains || '').toLowerCase())) {
    return false;
  }
  return !filter.conditions?.length || matchesRequestJson(record.request_post_data, filter.conditions);
}

function createNetworkSession() {
  return {
    enabled: false,
    capturing: false,
    recentRecords: [],
    capturedRecords: [],
    pendingByRequestId: new Map(),
    waiters: [],
    traceBuffers: new Map(),
    pendingCount: 0,
    lastActivityAt: performance.now(),
    sequence: 0,
    generation: crypto.randomUUID(),
    droppedThrough: 0,
  };
}

export function invalidateNetworkCursors() {
  for (const session of networkSessions.values()) {
    session.generation = crypto.randomUUID();
    session.waiters = session.waiters.filter(waiter => {
      if (waiter.filter.afterSequence == null) return true;
      clearTimeout(waiter.timeoutId);
      waiter.reject(invalidNetworkCursor());
      return false;
    });
  }
}

export function disposeNetworkSession(tabId) {
  const session = networkSessions.get(tabId);
  if (!session) {
    return;
  }
  for (const waiter of session.waiters) {
    clearTimeout(waiter.timeoutId);
    waiter.reject(new Error(`Tab ${tabId} is no longer available.`));
  }
  session.waiters = [];
  networkSessions.delete(tabId);
}

// Only call when the owned tab is being discarded. Live interactive tabs keep
// their network history, emulation, tracing and screencast state intact.
export async function releaseTabDebugger(tabId) {
  await stopScreencastRendering(tabId);
  if (attached.has(tabId)) {
    try {
      await chrome.debugger.detach({ tabId });
    } catch (error) {
      // Closing a tab may already have detached Chrome before onRemoved runs.
      const tab = await chrome.tabs.get(tabId).catch(() => null);
      if (tab) throw error;
    }
    attached.delete(tabId);
  }
  viewportOverrides.delete(tabId);
  screencastConsumers.delete(tabId);
  disposeNetworkSession(tabId);
  const trace = traceWaiters.get(tabId);
  if (trace) {
    trace.reject(new Error(`Tab ${tabId} was released while tracing.`));
    traceWaiters.delete(tabId);
  }
}

function ensureSession(tabId) {
  let session = networkSessions.get(tabId);
  if (!session) {
    session = createNetworkSession();
    networkSessions.set(tabId, session);
  }
  return session;
}

function touchNetworkActivity(session, { pendingDelta = 0 } = {}) {
  session.pendingCount = Math.max(0, Number(session.pendingCount || 0) + pendingDelta);
  session.lastActivityAt = performance.now();
}

function addTraceRecord(session, record) {
  for (const buffer of session.traceBuffers.values()) {
    buffer.records.push(record);
    trimArray(buffer.records, DEFAULT_TRACE_CAPTURE_LIMIT);
  }
}

function publishNetworkRecord(session, record) {
  if (session.recentRecords.length >= DEFAULT_NETWORK_RECENT_LIMIT) {
    session.droppedThrough = Math.max(session.droppedThrough, session.recentRecords[0].start_sequence);
  }
  session.recentRecords.push(record);
  trimArray(session.recentRecords, DEFAULT_NETWORK_RECENT_LIMIT);
  if (session.capturing) {
    session.capturedRecords.push(record);
    trimArray(session.capturedRecords, DEFAULT_NETWORK_CAPTURE_LIMIT);
  }
  addTraceRecord(session, record);
  const remainingWaiters = [];
  for (const waiter of session.waiters) {
    if (matchesNetworkFilter(record, waiter.filter)) {
      clearTimeout(waiter.timeoutId);
      waiter.resolve(cloneJson(record));
      continue;
    }
    remainingWaiters.push(waiter);
  }
  session.waiters = remainingWaiters;
}

function buildPendingRequest(session, params) {
  session.sequence += 1;
  return {
    sequence: session.sequence,
    publicRequestId: `tab-${session.generation}-${session.sequence.toString().padStart(4, '0')}`,
    requestId: String(params.requestId || ''),
    url: String(params.request?.url || ''),
    method: String(params.request?.method || ''),
    resourceType: normalizeResourceType(params.type || ''),
    requestHeaders: normalizeHeaders(params.request?.headers || {}),
    requestPostData: params.request?.postData ? String(params.request.postData) : null,
    responseHeaders: {},
    mimeType: '',
    status: 0,
    ok: false,
    startedAt: Date.now() / 1000,
    responseSeen: false,
    finishing: false,
  };
}

function upsertPendingRequest(tabId, params) {
  const session = ensureSession(tabId);
  const existing = session.pendingByRequestId.get(String(params.requestId || ''));
  if (existing) {
    return existing;
  }
  const pending = buildPendingRequest(session, params);
  session.pendingByRequestId.set(String(params.requestId || ''), pending);
  return pending;
}

async function buildResponseBodyPayload(tabId, pending) {
  const contentLength = parseContentLength(pending.responseHeaders);
  if (contentLength !== null && contentLength > MAX_CAPTURE_BODY_BYTES) {
    return {
      kind: 'omitted',
      bytes: contentLength,
      truncated: false,
      error: 'Response body exceeded the capture limit.',
    };
  }
  let responseBody;
  try {
    responseBody = await sendCommand(tabId, 'Network.getResponseBody', { requestId: pending.requestId });
  } catch (error) {
    return {
      kind: 'unavailable',
      bytes: contentLength || 0,
      truncated: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
  const rawBody = String(responseBody?.body || '');
  const base64Encoded = !!responseBody?.base64Encoded;
  const mimeType = pending.mimeType || extractMimeType(pending.responseHeaders);
  const bytesLength = base64Encoded ? base64ByteLength(rawBody) : encodeUtf8(rawBody).length;
  if (bytesLength > MAX_CAPTURE_BODY_BYTES) {
    return {
      kind: 'omitted',
      bytes: bytesLength,
      truncated: false,
      error: 'Response body exceeded the capture limit.',
    };
  }
  if (isTextualMime(mimeType)) {
    const text = base64Encoded ? decodeUtf8(decodeBase64Bytes(rawBody)) : rawBody;
    if (bytesLength <= INLINE_TEXT_MAX_BYTES) {
      return {
        kind: 'text',
        text,
        bytes: bytesLength,
        truncated: false,
      };
    }
    return {
      kind: 'artifact',
      artifact_base64: base64Encoded ? rawBody : bytesToBase64(encodeUtf8(rawBody)),
      artifact_filename: chooseBodyFilename(pending.publicRequestId, pending.url, mimeType),
      artifact_mime_type: mimeType || 'text/plain',
      bytes: bytesLength,
      truncated: false,
    };
  }
  const base64 = base64Encoded ? rawBody : bytesToBase64(encodeUtf8(rawBody));
  if (bytesLength <= INLINE_BINARY_MAX_BYTES) {
    return {
      kind: 'base64',
      base64,
      bytes: bytesLength,
      truncated: false,
    };
  }
  return {
    kind: 'artifact',
    artifact_base64: base64,
    artifact_filename: chooseBodyFilename(pending.publicRequestId, pending.url, mimeType),
    artifact_mime_type: mimeType || 'application/octet-stream',
    bytes: bytesLength,
    truncated: false,
  };
}

function buildCompletedRecord(pending, { endedAt, failed = false, failureReason = null, body }) {
  return {
    request_id: pending.publicRequestId,
    start_sequence: pending.sequence,
    url: pending.url,
    method: pending.method,
    resource_type: pending.resourceType,
    status: Number(pending.status || 0),
    ok: !!pending.ok && !failed,
    request_headers: cloneJson(pending.requestHeaders || {}),
    request_post_data: pending.requestPostData ?? null,
    response_headers: cloneJson(pending.responseHeaders || {}),
    mime_type: pending.mimeType || '',
    started_at: Number(pending.startedAt || 0),
    ended_at: Number(endedAt || pending.startedAt || 0),
    duration_ms: Math.max((Number(endedAt || 0) - Number(pending.startedAt || 0)) * 1000, 0),
    failed,
    failure_reason: failureReason,
    body,
  };
}

async function finalizeSuccessfulRequest(tabId, requestId) {
  const session = networkSessions.get(tabId);
  if (!session) {
    return;
  }
  const pending = session.pendingByRequestId.get(String(requestId || ''));
  if (!pending || pending.finishing) {
    return;
  }
  pending.finishing = true;
  let body;
  try {
    body = await buildResponseBodyPayload(tabId, pending);
  } finally {
    if (session.pendingByRequestId.get(String(requestId || '')) === pending) {
      session.pendingByRequestId.delete(String(requestId || ''));
    }
  }
  if (networkSessions.get(tabId) !== session) return;
  publishNetworkRecord(
    session,
    buildCompletedRecord(pending, {
      endedAt: Date.now() / 1000,
      failed: false,
      failureReason: null,
      body,
    }),
  );
}

function finalizeFailedRequest(tabId, requestId, failureReason) {
  const session = networkSessions.get(tabId);
  if (!session) {
    return;
  }
  const pending = session.pendingByRequestId.get(String(requestId || ''));
  if (!pending) {
    return;
  }
  session.pendingByRequestId.delete(String(requestId || ''));
  publishNetworkRecord(
    session,
    buildCompletedRecord(pending, {
      endedAt: Date.now() / 1000,
      failed: true,
      failureReason,
      body: {
        kind: 'unavailable',
        bytes: 0,
        truncated: false,
        error: failureReason,
      },
    }),
  );
}

export async function ensureAttached(
  tabId,
  {
    waitTimeoutMs = DEFAULT_ATTACH_WAIT_TIMEOUT_MS,
    pollIntervalMs = DEFAULT_ATTACH_POLL_INTERVAL_MS,
    retryCount = DEFAULT_ATTACH_RETRY_COUNT,
    retryDelayMs = DEFAULT_ATTACH_RETRY_DELAY_MS,
  } = {},
) {
  const tab = await waitForDebuggableTab(tabId, {
    timeoutMs: waitTimeoutMs,
    pollIntervalMs,
  });
  if (!isDebuggableUrl(tab.url || '')) {
    throw new Error(`Tab ${tabId} is not debuggable: ${tab.url || 'unknown'}`);
  }
  if (attached.has(tabId)) {
    return;
  }
  const attempts = Math.max(1, Number(retryCount) || 0);
  let attachError = null;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    if (attached.has(tabId)) {
      return;
    }
    try {
      await chrome.debugger.attach({ tabId }, '1.3');
      attached.add(tabId);
      return;
    } catch (error) {
      if (attached.has(tabId)) {
        return;
      }
      attachError = error;
      if (attempt >= attempts) {
        break;
      }
      await sleep(Math.max(0, Number(retryDelayMs) || 0));
      const refreshed = await waitForDebuggableTab(tabId, {
        timeoutMs: waitTimeoutMs,
        pollIntervalMs,
      });
      if (!isDebuggableUrl(refreshed.url || '')) {
        throw new Error(`Tab ${tabId} is not debuggable: ${refreshed.url || 'unknown'}`);
      }
    }
  }
  throw attachError;
}

export async function sendCommand(tabId, method, params = {}) {
  await ensureAttached(tabId);
  return await chrome.debugger.sendCommand({ tabId }, method, params);
}

/** Evaluate once in the page world; site CSP must not silently erase command results. */
export async function evaluateExpression(tabId, expression, send = (method, params) => sendCommand(tabId, method, params)) {
  const result = await send('Runtime.evaluate', {
    expression: `(async () => {
      const value = eval(${JSON.stringify(expression)});
      return typeof value === 'function' ? await value() : value;
    })()`,
    returnByValue: true,
    awaitPromise: true,
    allowUnsafeEvalBlockedByCSP: true,
  });
  if (result.exceptionDetails) {
    throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text || 'Page evaluation failed.');
  }
  return result.result?.value ?? null;
}

async function readProtocolStream(tabId, handle) {
  let text = '';
  while (true) {
    const chunk = await sendCommand(tabId, 'IO.read', { handle });
    text += String(chunk.data || '');
    if (chunk.eof) {
      break;
    }
  }
  await sendCommand(tabId, 'IO.close', { handle }).catch(() => {});
  return text;
}

export async function ensureNetworkSession(tabId) {
  const session = ensureSession(tabId);
  if (session.enabled) {
    return session;
  }
  await sendCommand(tabId, 'Network.enable', {maxPostDataSize: INLINE_TEXT_MAX_BYTES});
  session.enabled = true;
  session.lastActivityAt = Date.now();
  return session;
}

export async function startNetworkCapture(tabId) {
  const session = await ensureNetworkSession(tabId);
  session.capturing = true;
  session.capturedRecords = [];
  return { capturing: true, cursor: `${session.generation}:${session.sequence}` };
}

export async function getNetworkRecords(tabId, filter = {}, { clear = true } = {}) {
  const session = await ensureNetworkSession(tabId);
  const match = networkFilter(session, filter);
  const matched = [];
  const retained = [];
  for (const record of session.capturedRecords) {
    if (matchesNetworkFilter(record, match)) {
      matched.push(cloneJson(record));
      if (!clear) {
        retained.push(record);
      }
      continue;
    }
    retained.push(record);
  }
  if (clear) {
    session.capturedRecords = retained;
  }
  return matched;
}

export function getNetworkRequest(tabId, requestId) {
  const session = networkSessions.get(tabId);
  const record = session?.recentRecords.find(item => item.request_id === requestId)
    || session?.capturedRecords.find(item => item.request_id === requestId);
  if (record) {
    const {method, url, request_post_data} = record;
    return {method, url, request_post_data};
  }
  const pending = session && [...session.pendingByRequestId.values()].some(item => item.publicRequestId === requestId);
  const error = new Error(pending ? 'The request is still pending.' : 'No retained request matches this ID on the active tab.');
  error.code = pending ? 'NETWORK_REQUEST_NOT_FINISHED' : 'NETWORK_REQUEST_NOT_FOUND';
  throw error;
}

export async function waitForNetworkRecord(tabId, filter = {}, { timeoutMs = 30000, after } = {}) {
  const session = await ensureNetworkSession(tabId);
  const match = networkFilter(session, filter, after);
  for (let index = session.recentRecords.length - 1; index >= 0; index -= 1) {
    const record = session.recentRecords[index];
    if (matchesNetworkFilter(record, match)) {
      return cloneJson(record);
    }
  }
  return await new Promise((resolve, reject) => {
    const waiter = {
      filter: match,
      resolve,
      reject,
      timeoutId: setTimeout(() => {
        session.waiters = session.waiters.filter((item) => item !== waiter);
        const matching = [...session.pendingByRequestId.values()].filter(pending => matchesNetworkFilter({
          start_sequence: pending.sequence, url: pending.url, method: pending.method,
          resource_type: pending.resourceType, request_post_data: pending.requestPostData,
        }, match, {beforeResponse: true}));
        reject(observationTimeout(timeoutMs / 1000, 'network_record', {
          matching_request_pending: matching.length > 0,
          matching_response_headers_received: matching.some(pending => pending.responseSeen),
          records_may_have_been_evicted: match.afterSequence != null && session.droppedThrough > match.afterSequence,
        }));
      }, timeoutMs),
    };
    session.waiters.push(waiter);
  });
}

export async function stopNetworkCapture(tabId) {
  const session = await ensureNetworkSession(tabId);
  session.capturing = false;
  return { capturing: false };
}

export async function waitForNetworkIdle(tabId, { timeoutMs = 30000, quietMs = 500 } = {}) {
  const session = await ensureNetworkSession(tabId);
  const deadline = performance.now() + timeoutMs;
  while (performance.now() < deadline) {
    const idleFor = performance.now() - session.lastActivityAt;
    if (Number(session.pendingCount || 0) === 0 && idleFor >= quietMs) {
      return { network_idle: true, quiet_ms: quietMs };
    }
    await new Promise((resolve) => setTimeout(resolve, Math.min(150, Math.max(0, deadline - performance.now()))));
  }
  throw observationTimeout(timeoutMs / 1000);
}

export async function startTraceNetworkCapture(tabId, traceId = 'trace') {
  const session = await ensureNetworkSession(tabId);
  session.traceBuffers.set(String(traceId), {
    records: [],
    startedAt: Date.now(),
  });
}

export async function stopTraceNetworkCapture(tabId, traceId = 'trace') {
  const session = await ensureNetworkSession(tabId);
  const buffer = session.traceBuffers.get(String(traceId));
  session.traceBuffers.delete(String(traceId));
  return cloneJson(buffer?.records || []);
}

const viewportOverrides = new Map();

const geometryExpression = `(() => ({
  viewport_width: innerWidth, viewport_height: innerHeight,
  client_width: document.documentElement.clientWidth, client_height: document.documentElement.clientHeight,
  page_width: Math.max(document.body?.scrollWidth || 0, document.documentElement.scrollWidth),
  page_height: Math.max(document.body?.scrollHeight || 0, document.documentElement.scrollHeight),
  screen_width: screen.width, screen_height: screen.height,
  scroll_x: scrollX, scroll_y: scrollY, device_scale_factor: devicePixelRatio
}))()`;

async function pageGeometry(tabId) {
  const result = await sendCommand(tabId, 'Runtime.evaluate', {
    expression: geometryExpression, returnByValue: true,
  });
  if (result.exceptionDetails || !result.result?.value) throw new Error('Could not read page geometry.');
  return result.result.value;
}

function geometryConflicts(before, after, {fullPage, clip} = {}) {
  return Object.keys(before).filter(key => {
    if (fullPage || !['page_width', 'page_height'].includes(key)) return before[key] !== after[key];
    if (!clip) return false;
    const [start, length] = key === 'page_width' ? ['x', 'width'] : ['y', 'height'];
    const end = clip[start] + clip[length];
    const covered = value => Math.max(clip[start], Math.min(end, value));
    return covered(before[key]) !== covered(after[key]);
  });
}

async function settledGeometry(tabId, expected, controls) {
  let previous;
  let current;
  for (let attempt = 0; attempt < 20; attempt += 1) {
    current = await pageGeometry(tabId);
    if ((!expected || (current.viewport_width === expected.width && current.viewport_height === expected.height)) &&
        previous && geometryConflicts(previous, current, controls).length === 0) return current;
    previous = current;
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  throw new Error(`Page geometry did not settle${expected ? ` at ${expected.width}x${expected.height}` : ''}: ${JSON.stringify(current)}`);
}

function viewportMetrics(width, height, geometry, zoom) {
  // Chrome's UI zoom changes both CSS viewport size and devicePixelRatio.
  // Compensate in the emulation metrics without changing the user's zoom.
  return {
    mobile: false, width: Math.max(1, Math.round(width * zoom)), height: Math.max(1, Math.round(height * zoom)),
    deviceScaleFactor: Number((geometry.device_scale_factor / zoom).toFixed(6)),
  };
}

async function cropCapture(dataBase64, {rectangle, enclosing, zoom, density, format}) {
  await ensureOffscreenDocument();
  const result = await sendOffscreenCommand('image-crop', {dataBase64, rectangle, enclosing, zoom, density, format});
  if (!result.data_base64) throw new Error('Cropped screenshot is missing image bytes.');
  return result.data_base64;
}

function pngColorChunks(bytes) {
  const signature = [137,80,78,71,13,10,26,10];
  if (bytes.length < 33 || !signature.every((value, index) => bytes[index] === value)) return null;
  const colors = [];
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  for (let offset = 8; offset + 12 <= bytes.length;) {
    const size = view.getUint32(offset);
    if (offset + size + 12 > bytes.length) return null;
    const type = String.fromCharCode(...bytes.subarray(offset + 4, offset + 8));
    if (['iCCP','sRGB','gAMA','cHRM','cICP'].includes(type)) colors.push(bytes.subarray(offset, offset + size + 12));
    offset += size + 12;
  }
  return colors;
}

async function preserveCaptureColorProfile(tabId, dataBase64) {
  const bytes = decodeBase64Bytes(dataBase64);
  const colors = pngColorChunks(bytes);
  if (colors === null || colors.length) return dataBase64;
  // Chrome can omit its display ICC profile when taking a rectangle subset.
  // Copy color metadata from an un-clipped capture before decoding/cropping.
  const native = await sendCommand(tabId, 'Page.captureScreenshot', {format:'png', fromSurface:true});
  const reference = pngColorChunks(decodeBase64Bytes(native.data || '')) || [];
  if (!reference.length) return dataBase64;
  const restored = new Uint8Array(bytes.length + reference.reduce((sum, chunk) => sum + chunk.length, 0));
  restored.set(bytes.subarray(0, 33));
  let offset = 33;
  for (const chunk of reference) { restored.set(chunk, offset); offset += chunk.length; }
  restored.set(bytes.subarray(33), offset);
  return bytesToBase64(restored);
}

export async function setViewport(tabId, width, height) {
  if (!Number.isInteger(width) || !Number.isInteger(height) || width < 1 || height < 1 || width > 16384 || height > 16384) {
    throw new Error('Viewport width and height must be positive integers.');
  }
  const before = await settledGeometry(tabId);
  const zoom = await chrome.tabs.getZoom(tabId);
  const override = viewportMetrics(width, height, before, zoom);
  const previousOverride = viewportOverrides.get(tabId);
  let after;
  try {
    await sendCommand(tabId, 'Emulation.setDeviceMetricsOverride', override);
    after = await settledGeometry(tabId, {width, height});
    viewportOverrides.set(tabId, override);
  } catch (error) {
    if (previousOverride) await sendCommand(tabId, 'Emulation.setDeviceMetricsOverride', previousOverride);
    else await sendCommand(tabId, 'Emulation.clearDeviceMetricsOverride');
    throw error;
  }
  return { width: after.viewport_width, height: after.viewport_height };
}

export async function captureScreenshot(
  tabId,
  { format = 'png', fullPage = false, clip, viewportWidth, viewportHeight, deviceScaleFactor } = {},
) {
  if (fullPage && clip) throw new Error('clip and fullPage cannot be combined.');
  if (clip && (Object.keys(clip).sort().join(',') !== 'height,width,x,y' ||
      !Object.values(clip).every((value) => Number.isFinite(value) && value >= 0 && value <= 100000) ||
      clip.width <= 0 || clip.height <= 0)) throw new Error('Invalid capture rectangle.');
  const temporaryViewport = viewportWidth !== undefined || viewportHeight !== undefined;
  if (temporaryViewport && (!Number.isInteger(viewportWidth) || !Number.isInteger(viewportHeight) || viewportWidth < 1 || viewportHeight < 1 || viewportWidth > 16384 || viewportHeight > 16384)) {
    throw new Error('Supply both positive viewport dimensions.');
  }
  if (deviceScaleFactor !== undefined && (!Number.isFinite(deviceScaleFactor) || deviceScaleFactor < 0.1 || deviceScaleFactor > 8)) throw new Error('DPR must be between 0.1 and 8.');
  const controls = {fullPage, clip};
  const before = await settledGeometry(tabId, undefined, controls);
  const zoom = await chrome.tabs.getZoom(tabId);
  const previousOverride = viewportOverrides.get(tabId);
  let captured;
  let dataBase64;
  try {
    if (temporaryViewport) {
      await sendCommand(tabId, 'Emulation.setDeviceMetricsOverride', viewportMetrics(viewportWidth, viewportHeight, before, zoom));
    }
    await sendCommand(tabId, 'Runtime.evaluate', {
      expression: 'document.fonts.ready.then(() => true)', awaitPromise: true,
    });
    captured = await settledGeometry(tabId, temporaryViewport ? {width:viewportWidth, height:viewportHeight} : undefined, controls);
    const rectangle = clip || (fullPage
      ? { x: 0, y: 0, width: captured.page_width, height: captured.page_height }
      : { x: captured.scroll_x, y: captured.scroll_y, width: captured.viewport_width, height: captured.viewport_height });
    const dipRectangle = Object.fromEntries(Object.entries(rectangle).map(([key, value]) => [key, value * zoom]));
    const fractional = Object.values(dipRectangle).some(value => Math.abs(value - Math.round(value)) > 1e-6);
    // Chrome rounds fractional DIP rectangles before capture. Capture an
    // enclosing integer region, then crop at the requested pixel density.
    const enclosing = fractional ? {
      x:Math.floor(dipRectangle.x), y:Math.floor(dipRectangle.y),
      width:Math.ceil(dipRectangle.x + dipRectangle.width) - Math.floor(dipRectangle.x) + 1,
      height:Math.ceil(dipRectangle.y + dipRectangle.height) - Math.floor(dipRectangle.y) + 1,
    } : dipRectangle;
    const result = await sendCommand(tabId, 'Page.captureScreenshot', {
      format:'png', fromSurface: true,
      // Beyond-viewport capture can reflow virtualized pages even for a viewport-sized clip.
      captureBeyondViewport: rectangle.x < captured.scroll_x || rectangle.y < captured.scroll_y
        || rectangle.x + rectangle.width > captured.scroll_x + captured.viewport_width
        || rectangle.y + rectangle.height > captured.scroll_y + captured.viewport_height,
      // CDP capture rectangles use device-independent pixels, while the
      // public rectangle is in page CSS pixels at the tab's current zoom.
      clip: {
        ...enclosing,
        scale: (deviceScaleFactor || captured.device_scale_factor) / captured.device_scale_factor,
      },
    });
    dataBase64 = await preserveCaptureColorProfile(tabId, String(result.data || ''));
    if (fractional || format === 'jpeg') {
      dataBase64 = await cropCapture(dataBase64, {
        rectangle, enclosing, zoom, density:deviceScaleFactor || captured.device_scale_factor, format,
      });
    }
  } finally {
    if (temporaryViewport) {
      if (previousOverride) await sendCommand(tabId, 'Emulation.setDeviceMetricsOverride', previousOverride);
      else await sendCommand(tabId, 'Emulation.clearDeviceMetricsOverride');
      await settledGeometry(tabId, {width:before.viewport_width, height:before.viewport_height}, controls);
    }
    await sendCommand(tabId, 'Runtime.evaluate', {
      expression: `window.scrollTo({left: ${before.scroll_x}, top: ${before.scroll_y}, behavior: 'instant'})`,
    });
  }
  const after = await settledGeometry(tabId, undefined, controls);
  const conflicts = geometryConflicts(before, after, controls);
  if (conflicts.length) {
    const error = new Error(`Page geometry changed during capture (${conflicts.join(', ')}). Screenshot was not saved.`);
    error.browserDetails = {geometry: {before, after, changed_fields: conflicts}};
    throw error;
  }
  const changed = geometryConflicts(before, after, {fullPage: true});
  return {
    dataBase64,
    capture: {
      page_range: clip ? 'clip' : fullPage ? 'full' : 'viewport',
      clip: clip || (fullPage
        ? { x: 0, y: 0, width: captured.page_width, height: captured.page_height }
        : { x: captured.scroll_x, y: captured.scroll_y, width: captured.viewport_width, height: captured.viewport_height }),
      viewport: { width: captured.viewport_width, height: captured.viewport_height },
      device_scale_factor: deviceScaleFactor || captured.device_scale_factor,
      page_dimensions_unchanged: changed.length === 0, changed_fields: changed, before, after,
    },
  };
}

export async function printToPdf(tabId) {
  const result = await sendCommand(tabId, 'Page.printToPDF', {
    printBackground: true,
  });
  return String(result.data || '');
}

export async function startTracing(
  tabId,
  {
    screenshots = true,
    snapshots = true,
    sources = false,
  } = {},
) {
  const categories = [
    'devtools.timeline',
    'disabled-by-default-devtools.timeline',
    'disabled-by-default-devtools.timeline.frame',
    'blink.user_timing',
    'v8.execute',
    'netlog',
  ];
  if (screenshots) {
    categories.push('disabled-by-default-devtools.screenshot');
  }
  if (snapshots) {
    categories.push('disabled-by-default-devtools.timeline.stack');
  }
  if (sources) {
    categories.push('disabled-by-default-devtools.v8.compile');
  }
  await sendCommand(tabId, 'Tracing.start', {
    transferMode: 'ReturnAsStream',
    categories: categories.join(','),
  });
}

export async function stopTracing(tabId) {
  await ensureAttached(tabId);
  const waiter = new Promise((resolve, reject) => {
    traceWaiters.set(tabId, { resolve, reject });
  });
  await sendCommand(tabId, 'Tracing.end');
  const streamHandle = await waiter;
  return await readProtocolStream(tabId, streamHandle);
}

export async function startScreencast(
  tabId,
  {
    format = 'jpeg',
    quality = 70,
    everyNthFrame = 1,
    maxWidth = undefined,
    maxHeight = undefined,
    onFrame = null,
    fps = 8,
  } = {},
) {
  await stopScreencastRendering(tabId);
  await ensureAttached(tabId);
  screencastConsumers.set(tabId, onFrame);
  await sendCommand(tabId, 'Page.startScreencast', {
    format,
    quality,
    everyNthFrame,
    maxWidth,
    maxHeight,
  });
  startScreencastRendering(tabId, fps);
}

// Hidden tabs may not composite at all, so Page.startScreencast emits no
// frames. A one-pixel surface capture requests a draw without changing focus,
// viewport, scroll or the native screencast's size and encoding settings.
function startScreencastRendering(tabId, fps) {
  const loop = { stopped: false, timer: null, pending: null };
  screencastRenderLoops.set(tabId, loop);
  const interval = Math.max(40, Math.round(1000 / Math.max(1, Number(fps) || 8)));
  const render = async () => {
    const tab = await chrome.tabs.get(tabId);
    if (loop.stopped || tab.active || !attached.has(tabId) || !screencastConsumers.has(tabId)) return;
    // Never call sendCommand here: a late timer must not reattach a released tab.
    await chrome.debugger.sendCommand({ tabId }, 'Page.captureScreenshot', {
      format: 'jpeg', quality: 1, fromSurface: true,
      clip: { x: 0, y: 0, width: 1, height: 1, scale: 1 },
    });
  };
  const schedule = () => {
    loop.timer = setTimeout(() => {
      loop.pending = render().catch(() => {}).finally(() => {
        loop.pending = null;
        if (!loop.stopped) schedule();
      });
    }, interval);
  };
  schedule();
}

async function stopScreencastRendering(tabId) {
  const loop = screencastRenderLoops.get(tabId);
  if (!loop) return;
  loop.stopped = true;
  clearTimeout(loop.timer);
  screencastRenderLoops.delete(tabId);
  await loop.pending;
}

export async function stopScreencast(tabId) {
  await stopScreencastRendering(tabId);
  if (!attached.has(tabId) || !screencastConsumers.has(tabId)) return;
  try {
    await chrome.debugger.sendCommand({ tabId }, 'Page.stopScreencast');
  } finally {
    screencastConsumers.delete(tabId);
  }
}

export async function setFileInputFiles(tabId, files, selector) {
  await sendCommand(tabId, 'DOM.enable');
  const doc = await sendCommand(tabId, 'DOM.getDocument');
  const query = selector || 'input[type="file"]';
  const result = await sendCommand(tabId, 'DOM.querySelector', {
    nodeId: doc.root.nodeId,
    selector: query,
  });
  if (!result.nodeId) {
    throw new Error(`No element found matching selector: ${query}`);
  }
  await sendCommand(tabId, 'DOM.setFileInputFiles', {
    files,
    nodeId: result.nodeId,
  });
}

export async function handleJavascriptDialog(tabId, { accept = true, promptText = null } = {}) {
  await sendCommand(tabId, 'Page.handleJavaScriptDialog', {
    accept,
    promptText: promptText ?? undefined,
  });
}

export function registerDebuggerListeners(onInputReset = () => {}) {
  chrome.tabs.onRemoved.addListener((tabId) => {
    onInputReset(tabId);
    void stopScreencastRendering(tabId);
    attached.delete(tabId);
    viewportOverrides.delete(tabId);
    screencastConsumers.delete(tabId);
    disposeNetworkSession(tabId);
    const trace = traceWaiters.get(tabId);
    if (trace) {
      trace.reject(new Error(`Tab ${tabId} was removed while tracing.`));
      traceWaiters.delete(tabId);
    }
  });
  chrome.debugger.onDetach.addListener((source) => {
    if (source.tabId) {
      onInputReset(source.tabId);
      void stopScreencastRendering(source.tabId);
      attached.delete(source.tabId);
      viewportOverrides.delete(source.tabId);
      screencastConsumers.delete(source.tabId);
      disposeNetworkSession(source.tabId);
      const trace = traceWaiters.get(source.tabId);
      if (trace) {
        trace.reject(new Error(`Debugger detached from tab ${source.tabId}.`));
        traceWaiters.delete(source.tabId);
      }
    }
  });
  chrome.debugger.onEvent.addListener((source, method, params) => {
    if (!source.tabId) {
      return;
    }
    if (method === 'Tracing.tracingComplete') {
      const trace = traceWaiters.get(source.tabId);
      if (!trace) {
        return;
      }
      trace.resolve(String(params?.stream || ''));
      traceWaiters.delete(source.tabId);
      return;
    }
    if (method === 'Page.screencastFrame') {
      const consumer = screencastConsumers.get(source.tabId);
      void Promise.resolve(consumer?.({
        data: String(params?.data || ''),
        metadata: params?.metadata || {},
        sessionId: Number(params?.sessionId || 0),
      }))
        .catch(() => {})
        .finally(() => {
          // A late frame must not reattach the debugger after teardown.
          if (!attached.has(source.tabId) || !screencastConsumers.has(source.tabId)) return;
          void chrome.debugger.sendCommand({ tabId: source.tabId }, 'Page.screencastFrameAck', {
            sessionId: Number(params?.sessionId || 0),
          }).catch(() => {});
        });
      return;
    }
    const session = networkSessions.get(source.tabId);
    if (!session) {
      return;
    }
    if (method === 'Network.requestWillBeSent') {
      touchNetworkActivity(session, { pendingDelta: session.pendingByRequestId.has(String(params?.requestId || '')) ? 0 : 1 });
      const pending = buildPendingRequest(session, params || {});
      session.pendingByRequestId.set(String(params?.requestId || ''), pending);
      return;
    }
    if (method === 'Network.responseReceived') {
      const pending = upsertPendingRequest(source.tabId, params || {});
      pending.responseSeen = true;
      pending.resourceType = normalizeResourceType(params?.type || pending.resourceType);
      pending.status = Number(params?.response?.status || pending.status || 0);
      pending.ok = pending.status >= 200 && pending.status < 400;
      pending.responseHeaders = normalizeHeaders(params?.response?.headers || {});
      pending.mimeType = extractMimeType(pending.responseHeaders, params?.response?.mimeType || '');
      return;
    }
    if (method === 'Network.loadingFinished') {
      touchNetworkActivity(session, { pendingDelta: -1 });
      void finalizeSuccessfulRequest(source.tabId, params?.requestId).catch(() => {});
      return;
    }
    if (method === 'Network.loadingFailed') {
      touchNetworkActivity(session, { pendingDelta: -1 });
      finalizeFailedRequest(source.tabId, params?.requestId, String(params?.errorText || 'Request failed.'));
    }
  });
}
