import test from 'node:test'
import assert from 'node:assert/strict'
import {createContext, runInContext} from 'node:vm'

function installChromeStub({
  urls,
  attachImpl = async () => {},
}) {
  const sequence = Array.isArray(urls) && urls.length ? [...urls] : ['about:blank']
  let getCallCount = 0
  const attachCalls = []

  globalThis.chrome = {
    tabs: {
      async get(tabId) {
        const index = Math.min(getCallCount, sequence.length - 1)
        const url = sequence[index]
        getCallCount += 1
        return { id: tabId, url }
      },
    },
    debugger: {
      async attach(target, version) {
        attachCalls.push({ target, version })
        return await attachImpl(target, version)
      },
    },
  }

  return {
    attachCalls,
    getCallCount: () => getCallCount,
  }
}

async function loadDebuggerModule() {
  const cacheBust = `${Date.now()}-${Math.random()}`
  return await import(new URL(`../src/debugger.js?test=${cacheBust}`, import.meta.url))
}

test('page evaluation handles CSP, async functions and exceptions without replay', async t => {
  const context = createContext({effects: 0});
  const calls = [];
  globalThis.chrome = {
    tabs: {async get(id) { return {id, url: 'https://csp.test/'}; }},
    debugger: {
      async attach() {},
      async sendCommand(_target, method, params) {
        calls.push({method, params});
        assert.equal(method, 'Runtime.evaluate');
        assert.equal(params.allowUnsafeEvalBlockedByCSP, true);
        assert.equal(params.awaitPromise, true);
        assert.equal(params.returnByValue, true);
        try { return {result: {value: await runInContext(params.expression, context)}}; }
        catch (error) { return {exceptionDetails: {exception: {description: error.message}}}; }
      },
    },
  };
  t.after(() => { delete globalThis.chrome; });
  const {evaluateExpression} = await loadDebuggerModule();
  assert.equal(await evaluateExpression(16, 'async () => { effects++; return "quoted \\"value\\""; }'), 'quoted "value"');
  await assert.rejects(evaluateExpression(16, '() => { effects++; throw new Error("page failed"); }'), /page failed/);
  assert.equal(context.effects, 2);
  assert.equal(calls.length, 2);
  assert.equal(await evaluateExpression(16, 'undefined'), null);
  assert.equal(await evaluateExpression(16, 'effects'), 2);
});

test('ensureAttached waits for an initially blank tab URL before attaching', async (t) => {
  const chromeStub = installChromeStub({ urls: ['', '', 'about:blank'] })
  t.after(() => {
    delete globalThis.chrome
  })

  const { ensureAttached } = await loadDebuggerModule()
  await ensureAttached(17, {
    waitTimeoutMs: 25,
    pollIntervalMs: 0,
    retryCount: 1,
  })

  assert.equal(chromeStub.attachCalls.length, 1)
  assert.equal(chromeStub.attachCalls[0].target.tabId, 17)
  assert.equal(chromeStub.getCallCount(), 3)
})

test('ensureAttached retries a transient debugger attach failure', async (t) => {
  let attachAttempts = 0
  installChromeStub({
    urls: ['about:blank'],
    attachImpl: async () => {
      attachAttempts += 1
      if (attachAttempts === 1) {
        throw new Error('transient attach failure')
      }
    },
  })
  t.after(() => {
    delete globalThis.chrome
  })

  const { ensureAttached } = await loadDebuggerModule()
  await ensureAttached(23, {
    waitTimeoutMs: 0,
    pollIntervalMs: 0,
    retryCount: 2,
    retryDelayMs: 0,
  })

  assert.equal(attachAttempts, 2)
})

test('ensureAttached still rejects truly non-debuggable tabs', async (t) => {
  installChromeStub({ urls: ['chrome://newtab/'] })
  t.after(() => {
    delete globalThis.chrome
  })

  const { ensureAttached } = await loadDebuggerModule()
  await assert.rejects(
    ensureAttached(29, {
      waitTimeoutMs: 0,
      pollIntervalMs: 0,
      retryCount: 1,
    }),
    /Tab 29 is not debuggable: chrome:\/\/newtab\//,
  )
})

function captureChromeStub({ fail = false, dpr = 2, zoom = 1, images = ['aW1hZ2U='], reflowBeyondViewport = false, changeOnCapture } = {}) {
  const native = { viewport_width: 1000, viewport_height: 700, page_width: 1000, page_height: 2400, scroll_x: 0, scroll_y: 300, device_scale_factor: dpr };
  let geometry = { ...native };
  const commands = [];
  let imageIndex = 0;
  globalThis.chrome = {
    tabs: { async get(id) { return { id, url: 'https://example.com' }; }, async getZoom() { return zoom; } },
    debugger: {
      async attach() {},
      async sendCommand(_, method, params = {}) {
        commands.push({ method, params });
        if (method === 'Runtime.evaluate' && params.expression.includes('viewport_width')) return { result: { value: { ...geometry } } };
        if (method === 'Emulation.setDeviceMetricsOverride') {
          geometry = { ...geometry, viewport_width: Math.round(params.width / zoom), viewport_height: Math.round(params.height / zoom), page_width: Math.round(params.width / zoom), device_scale_factor: params.deviceScaleFactor * zoom };
        }
        if (method === 'Emulation.clearDeviceMetricsOverride') geometry = { ...native };
        if (method === 'Page.captureScreenshot') {
          if (fail) throw new Error('capture failed');
          if (reflowBeyondViewport && params.captureBeyondViewport) geometry.page_height += 4;
          changeOnCapture?.(geometry);
          return { data: images[Math.min(imageIndex++, images.length - 1)] };
        }
        return { result: { value: true } };
      },
    },
  };
  return { commands };
}

test('full-page screenshot keeps viewport and scales image pixels only', async (t) => {
  const stub = captureChromeStub();
  t.after(() => { delete globalThis.chrome; });
  const { captureScreenshot } = await loadDebuggerModule();
  const { capture } = await captureScreenshot(47, { fullPage: true, deviceScaleFactor: 3 });
  assert.deepEqual(capture.before, capture.after);
  assert.equal(capture.page_dimensions_unchanged, true);
  assert.equal(stub.commands.some((c) => c.method.startsWith('Emulation.')), false);
  const command = stub.commands.find((c) => c.method === 'Page.captureScreenshot');
  assert.deepEqual(command.params.clip, { x: 0, y: 0, width: 1000, height: 2400, scale: 1.5 });
  assert.equal(command.params.captureBeyondViewport, true);
});

test('viewport capture avoids virtualized-page reflow and still rejects real geometry changes', async t => {
  const stub = captureChromeStub({reflowBeyondViewport:true});
  t.after(() => { delete globalThis.chrome; });
  const {captureScreenshot} = await loadDebuggerModule();
  const {capture} = await captureScreenshot(46);
  assert.deepEqual(capture.before, capture.after);
  assert.equal(stub.commands.find(command => command.method === 'Page.captureScreenshot').params.captureBeyondViewport, false);
  await assert.rejects(captureScreenshot(46, {fullPage:true}), /Page geometry changed during capture/);
});

test('document growth outside a viewport or clip does not invalidate the screenshot', async t => {
  captureChromeStub({changeOnCapture: geometry => {geometry.page_height += 90;}});
  t.after(() => { delete globalThis.chrome; });
  const {captureScreenshot} = await loadDebuggerModule();
  for (const options of [{}, {clip: {x: 10, y: 325, width: 40, height: 40}}]) {
    const {capture} = await captureScreenshot(46, options);
    assert.equal(capture.page_dimensions_unchanged, false);
    assert.deepEqual(capture.changed_fields, ['page_height']);
    assert.equal(capture.after.scroll_y, capture.before.scroll_y);
  }
  await assert.rejects(captureScreenshot(46, {fullPage: true}), error => {
    assert.deepEqual(error.browserDetails.geometry.changed_fields, ['page_height']);
    return true;
  });
});

test('network cursor correlates request starts and body types through delayed completions', async t => {
  let event;
  const {registerDebuggerListeners, startNetworkCapture, waitForNetworkRecord, getNetworkRecords, getNetworkRequest, invalidateNetworkCursors} = await loadDebuggerModule();
  globalThis.chrome = {
    tabs: {async get(id) {return {id, url:'https://fixture.test/'};}, onRemoved: {addListener() {}}},
    debugger: {async attach() {}, async sendCommand(_target, method) {
      if (method === 'Network.getResponseBody') return {body: 'result'};
      return {};
    }, onDetach: {addListener() {}}, onEvent: {addListener(listener) {event = listener;}}},
  };
  t.after(() => { delete globalThis.chrome; });
  registerDebuggerListeners();
  await startNetworkCapture(59);
  const start = (id, operation, value) => event({tabId:59}, 'Network.requestWillBeSent', {
    requestId:id, type:'Fetch', request:{url:'https://fixture.test/effects', method:'POST', postData:JSON.stringify({operation, nested:[value]})},
  });
  const headers = id => event({tabId:59}, 'Network.responseReceived', {
    requestId:id, type:'Fetch', response:{status:200, mimeType:'text/plain'},
  });
  const finish = id => event({tabId:59}, 'Network.loadingFinished', {requestId:id});
  start('old', 'search', true);
  const {cursor} = await startNetworkCapture(59);
  start('paging', 'paging', true);
  start('numeric', 'search', 1);
  start('wanted', 'search', true);
  for (const id of ['old', 'numeric', 'paging']) { headers(id); finish(id); }
  headers('wanted');
  const filter = {request_json_eq:[['/operation', '"search"'], ['/nested/0', 'true']]};
  await assert.rejects(waitForNetworkRecord(59, filter, {after:cursor, timeoutMs:5}), error => {
    assert.equal(error.browserDetails.network_wait.matching_request_pending, true);
    assert.equal(error.browserDetails.network_wait.matching_response_headers_received, true);
    return true;
  });
  const waiting = waitForNetworkRecord(59, filter, {after:cursor, timeoutMs:1000});
  finish('wanted');
  const wanted = await waiting;
  assert.equal(wanted.start_sequence, 4);
  assert.equal((await getNetworkRecords(59, filter)).length, 2);
  assert.deepEqual(getNetworkRequest(59, wanted.request_id), {method:'POST', url:'https://fixture.test/effects', request_post_data:'{"operation":"search","nested":[true]}'});
  assert.throws(() => getNetworkRequest(60, wanted.request_id), {code:'NETWORK_REQUEST_NOT_FOUND'});
  assert.equal((await waitForNetworkRecord(59, filter, {after:cursor})).start_sequence, 4);
  invalidateNetworkCursors();
  await assert.rejects(waitForNetworkRecord(59, filter, {after:cursor}), {code:'INVALID_NETWORK_CURSOR'});
});

test('temporary screenshot viewport restores an existing explicit viewport', async (t) => {
  const stub = captureChromeStub();
  t.after(() => { delete globalThis.chrome; });
  const { captureScreenshot, setViewport } = await loadDebuggerModule();
  await setViewport(48, 1200, 800);
  const { capture } = await captureScreenshot(48, { viewportWidth: 640, viewportHeight: 480 });
  assert.equal(capture.before.viewport_width, 1200);
  assert.deepEqual(capture.before, capture.after);
  assert.deepEqual(capture.viewport, { width: 640, height: 480 });
  const metrics = stub.commands.filter((c) => c.method === 'Emulation.setDeviceMetricsOverride');
  assert.equal(metrics.at(-1).params.width, 1200);
  assert.equal(stub.commands.some((c) => c.method === 'Emulation.clearDeviceMetricsOverride'), false);
});

test('capture failure still clears a temporary viewport override', async (t) => {
  const stub = captureChromeStub({ fail: true });
  t.after(() => { delete globalThis.chrome; });
  const { captureScreenshot } = await loadDebuggerModule();
  await assert.rejects(captureScreenshot(49, { viewportWidth: 640, viewportHeight: 480 }), /capture failed/);
  assert.equal(stub.commands.some((c) => c.method === 'Emulation.clearDeviceMetricsOverride'), true);
});

test('non-default browser zoom preserves CSS viewport and page DPR', async (t) => {
  const stub = captureChromeStub({dpr: 1.8, zoom: 0.9});
  t.after(() => { delete globalThis.chrome; });
  const {captureScreenshot, setViewport} = await loadDebuggerModule();
  await setViewport(50, 800, 600);
  const {capture} = await captureScreenshot(50, {viewportWidth:640, viewportHeight:480, deviceScaleFactor:2});
  assert.deepEqual(capture.before, capture.after);
  assert.equal(capture.before.device_scale_factor, 1.8);
  assert.deepEqual(capture.viewport, {width:640, height:480});
  const metrics = stub.commands.filter(c => c.method === 'Emulation.setDeviceMetricsOverride');
  assert.equal(metrics[0].params.width, 720);
  assert.equal(metrics[0].params.deviceScaleFactor, 2);
  const screenshot = stub.commands.find(c => c.method === 'Page.captureScreenshot');
  assert.deepEqual(screenshot.params.clip, {x:0, y:270, width:576, height:432, scale:2/1.8});
});

test('fractional capture bounds at browser zoom produce exact output pixels', async (t) => {
  const stub = captureChromeStub({dpr:1.8, zoom:0.9});
  let sent;
  chrome.offscreen = {async hasDocument(){return true;}};
  chrome.runtime = {async sendMessage(message){sent=message; return {ok:true,data:{data_base64:'cropped'}};}};
  t.after(() => { delete globalThis.chrome; });
  const {captureScreenshot} = await loadDebuggerModule();
  const result=await captureScreenshot(51, {clip:{x:10,y:300,width:123,height:77}, deviceScaleFactor:2});
  assert.equal(result.dataBase64, 'cropped');
  assert.equal(sent.command, 'image-crop');
  assert.equal(sent.payload.density, 2);
  assert.deepEqual(sent.payload.rectangle, {x:10,y:300,width:123,height:77});
  const screenshot=stub.commands.find(c=>c.method === 'Page.captureScreenshot');
  assert.equal(screenshot.params.format, 'png');
  assert.deepEqual(screenshot.params.clip, {x:9,y:270,width:112,height:71,scale:2/1.8});
});

test('rectangle screenshot restores ICC metadata from an un-clipped capture', async t => {
  const signature=Buffer.from([137,80,78,71,13,10,26,10]);
  const chunk=(type, bytes)=>{const length=Buffer.alloc(4);length.writeUInt32BE(bytes.length);return Buffer.concat([length,Buffer.from(type),bytes,Buffer.alloc(4)]);};
  const header=chunk('IHDR',Buffer.alloc(13));
  const profile=chunk('iCCP',Buffer.from('display-profile'));
  const end=chunk('IEND',Buffer.alloc(0));
  const raw=Buffer.concat([signature,header,end]);
  const native=Buffer.concat([signature,header,profile,end]);
  const stub=captureChromeStub({images:[raw.toString('base64'),native.toString('base64')]});
  t.after(()=>{delete globalThis.chrome;});
  const {captureScreenshot}=await loadDebuggerModule();
  const result=await captureScreenshot(52,{clip:{x:10,y:10,width:100,height:100}});
  assert.deepEqual(Buffer.from(result.dataBase64,'base64'),native);
  const calls=stub.commands.filter(c=>c.method==='Page.captureScreenshot');
  assert.equal(calls.length,2);
  assert.deepEqual(calls[1].params,{format:'png',fromSurface:true});
});

test('late screencast completion cannot reattach after the tab is released', async t => {
  let onEvent;
  let onDetach;
  let finishFrame;
  let attachments = 0;
  const commands = [];
  globalThis.chrome = {
    tabs: {async get(id) {return {id, url:'https://example.com'};}, onRemoved:{addListener() {}}},
    debugger: {
      async attach() {attachments++;},
      async detach(target) {onDetach(target);},
      async sendCommand(_, method) {commands.push(method); return {};},
      onDetach:{addListener(fn) {onDetach = fn;}},
      onEvent:{addListener(fn) {onEvent = fn;}},
    },
  };
  t.after(() => {delete globalThis.chrome;});
  const {registerDebuggerListeners, startScreencast, stopScreencast, releaseTabDebugger} = await loadDebuggerModule();
  registerDebuggerListeners();
  await startScreencast(101, {onFrame:() => new Promise(resolve => {finishFrame = resolve;})});
  onEvent({tabId:101}, 'Page.screencastFrame', {sessionId:1, data:'frame'});
  await stopScreencast(101);
  await releaseTabDebugger(101);
  finishFrame();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(attachments, 1);
  assert.equal(commands.includes('Page.screencastFrameAck'), false);
});

test('background screencast requests rendering without activating the tab and stops pumping on cleanup', async t => {
  let onEvent;
  let frames = 0;
  let captures = 0;
  let detached;
  let active = false;
  let attachments = 0;
  globalThis.chrome = {
    tabs: {async get(id) {return {id,url:'https://example.com',active};},onRemoved:{addListener() {}}},
    debugger: {
      async attach() {attachments++;},
      async detach(target) {detached(target);},
      async sendCommand(target,method,params) {
        if (method === 'Page.captureScreenshot') {
          captures++;
          assert.deepEqual(params.clip,{x:0,y:0,width:1,height:1,scale:1});
          // Chrome's hidden-page compositor only produces a frame when asked
          // to render. Exercise the same chain as the real background failure.
          onEvent(target,'Page.screencastFrame',{sessionId:captures,data:'frame'});
        }
        return {};
      },
      onDetach:{addListener(fn) {detached=fn;}},
      onEvent:{addListener(fn) {onEvent=fn;}},
    },
  };
  const {registerDebuggerListeners,startScreencast,stopScreencast,releaseTabDebugger}=await loadDebuggerModule();
  registerDebuggerListeners();
  t.after(async()=>{await stopScreencast(102);await releaseTabDebugger(102);delete globalThis.chrome;});
  await startScreencast(102,{fps:25,onFrame:()=>{frames++;}});
  for(let attempt=0;attempt<20 && !frames;attempt++) await new Promise(resolve=>setTimeout(resolve,10));
  assert.ok(frames>0,'A hidden tab must produce actual screencast frames.');
  active = true;
  const foregroundCaptures = captures;
  await new Promise(resolve=>setTimeout(resolve,80));
  assert.equal(captures,foregroundCaptures,'Visible tabs should use their native frame delivery.');
  await stopScreencast(102);
  const stoppedCaptures=captures;
  await new Promise(resolve=>setTimeout(resolve,60));
  assert.equal(captures,stoppedCaptures,'Stopping a recording must stop background rendering.');
  await releaseTabDebugger(102);
  await stopScreencast(102);
  assert.equal(attachments,1,'A late stop must not reattach the released debugger.');
});
