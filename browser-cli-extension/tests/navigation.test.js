import assert from 'node:assert/strict';
import test from 'node:test';
import {navigateManagedTab} from '../src/background/navigation.js';

function fixture(t, frame) {
  const listeners = {error: new Set(), completed: new Set()};
  const surface = set => ({addListener: fn => set.add(fn), removeListener: fn => set.delete(fn)});
  globalThis.chrome = {
    tabs: {async get(id) {return {id, url: frame.url};}},
    webNavigation: {onErrorOccurred: surface(listeners.error), onCompleted: surface(listeners.completed),
      async getFrame() {return frame;}},
  };
  t.after(() => {delete globalThis.chrome;});
  return {listeners, emit: (kind, details) => {for (const fn of listeners[kind]) fn(details);}};
}

test('reports a top-frame Chrome error before waiting for a load that cannot finish', async t => {
  const {emit, listeners} = fixture(t, {url:'chrome-error://chromewebdata/', errorOccurred:true});
  let canceled = false;
  const response = navigateManagedTab(11, async () => {
    emit('error', {tabId:11, frameId:0, error:'net::ERR_CONNECTION_REFUSED'});
  }, async (_tab, _timeout, signal) => {
    await new Promise(resolve => signal.addEventListener('abort', resolve, {once:true}));
    canceled = true;
  }, {target:'http://127.0.0.1:3333/'});
  await assert.rejects(response, error => {
    assert.equal(error.code, 'NAVIGATION_FAILED');
    assert.deepEqual(error.browserDetails.navigation, {
      stage:'navigation', requested_url:'http://127.0.0.1:3333/', landed_url:'chrome-error://chromewebdata/',
      reason:'net::ERR_CONNECTION_REFUSED', page_retained:true,
    });
    return true;
  });
  assert.equal(canceled, true);
  assert.equal(listeners.error.size + listeners.completed.size, 0);
});

test('a redirect can complete despite an aborted previous navigation or a subframe failure', async t => {
  const {emit} = fixture(t, {url:'https://fixture.test/login', errorOccurred:false});
  const page = await navigateManagedTab(11, async () => {
    emit('error', {tabId:11, frameId:0, error:'net::ERR_ABORTED'});
    emit('error', {tabId:11, frameId:2, error:'net::ERR_CONNECTION_REFUSED'});
    emit('error', {tabId:12, frameId:0, error:'net::ERR_CONNECTION_REFUSED'});
    emit('completed', {tabId:11, frameId:0});
  }, async () => {}, {target:'https://fixture.test/account'});
  assert.equal(page.url, 'https://fixture.test/login');
});
