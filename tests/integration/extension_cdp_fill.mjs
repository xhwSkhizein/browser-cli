// Run the extension's fill handler against a real CDP session owned by pytest.
import assert from 'node:assert/strict';
import {createInterface} from 'node:readline';
import {createLocatorHandlers} from '../../browser-cli-extension/src/background/locator_actions.js';
import {evaluateExpression} from '../../browser-cli-extension/src/debugger.js';
import {generateSnapshotJs} from '../../browser-cli-extension/src/page_runtime.js';

const input = createInterface({input: process.stdin});
const pending = new Map();
let sequence = 0;
input.on('line', line => {
  const {id, result, error} = JSON.parse(line);
  const task = pending.get(id);
  pending.delete(id);
  if (error) task.reject(new Error(error));
  else task.resolve(result);
});

const url = process.argv[2];
const tab = {id: 1, url};
globalThis.chrome = {
  runtime: {async getPlatformInfo() {return {os: process.platform === 'darwin' ? 'mac' : 'linux'};}},
  tabs: {async get() {return tab;}},
  debugger: {
    async attach() {},
    sendCommand(_target, method, params) {
      const id = ++sequence;
      return new Promise((resolve, reject) => {
        pending.set(id, {resolve, reject});
        process.stdout.write(`${JSON.stringify({id, method, params})}\n`);
      });
    },
  },
};

try {
  const handlers = createLocatorHandlers({async getManagedTab(id) {assert.equal(id, tab.id); return tab;}});
  const snapshot = await evaluateExpression(tab.id, generateSnapshotJs({interactive: true}));
  assert.equal(snapshot.split('\n').filter(line => line.includes('textbox "Editor"')).length, 2);
  const editor = {role: 'textbox', name: 'Editor', nth: 0};
  const text = '你好\n{"term": "native"}';
  assert.deepEqual(await handlers.fill({tab_id: tab.id, locator:editor, text}), {ok:true});
  let values = await evaluateExpression(tab.id, '() => ({ value: window.editorValue, peer: document.querySelectorAll("[contenteditable]")[1].innerText })');
  assert.deepEqual(values, {value:text, peer:'untouched'});
  assert.deepEqual(await handlers.fill({tab_id:tab.id, locator:editor, text:''}), {ok:true});
  assert.equal((await evaluateExpression(tab.id, 'window.editorValue')).trim(), '');
  const readonly = await handlers.fill({tab_id:tab.id, locator:{role:'textbox', name:'Readonly'}, text:'bad'});
  assert.equal(readonly.error, 'readonly');
  await handlers.fill({tab_id:tab.id, locator:editor, text});
  const plain = {role:'textbox', name:'Plain'};
  await handlers.fill({tab_id:tab.id, locator:plain, text:'plain value', submit:true});
  values = await evaluateExpression(tab.id, '() => document.querySelector("input").value');
  assert.equal(values, 'plain value');
} finally {
  input.close();
  process.stdin.destroy();
}
