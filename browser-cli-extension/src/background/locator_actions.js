import {
  dragBetweenLocatorsJs,
  markUploadTargetJs,
  prepareFillJs,
  releaseFillTargetJs,
} from '../page_runtime.js';
import { evaluateExpression, setFileInputFiles } from '../debugger.js';
import { keyInput, typeInput, withInputFocus } from '../native_input.js';

async function handleUpload(context, tabId, payload) {
  const marker = `upload-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  const target = await context.executeExpression(tabId, markUploadTargetJs(payload.locator, marker));
  await setFileInputFiles(tabId, [payload.path], target.selector);
  return { uploaded: true, path: payload.path };
}

export function createLocatorHandlers(context) {
  return {
    async 'eval-on'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'eval-on', payload.locator, payload);
    },
    async click(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'click', payload.locator, payload);
    },
    async 'double-click'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'double-click', payload.locator, payload);
    },
    async hover(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'hover', payload.locator, payload);
    },
    async focus(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'focus', payload.locator, payload);
    },
    async fill(payload) {
      const tabId = payload.tab_id;
      await context.getManagedTab(tabId);
      return await withInputFocus(tabId, async send => {
        const text = String(payload.text ?? '');
        const submit = Boolean(payload.submit);
        const prepared = await evaluateExpression(tabId, prepareFillJs(payload.locator, text, submit), send);
        if (prepared?.error) return prepared;
        if (!prepared || typeof prepared.native_edit !== 'boolean') {
          throw new Error('Could not confirm the editable target. Capture a new snapshot.');
        }
        let released = !submit;
        try {
          if (prepared.native_edit) {
            if (text) await typeInput(tabId, text, false, send);
            else await keyInput(tabId, 'press', 'Backspace', send);
          }
          if (submit) {
            released = true;
            if (await evaluateExpression(tabId, releaseFillTargetJs, send) !== true) {
              throw new Error('The editor lost focus before submit. Check the page before continuing.');
            }
            await keyInput(tabId, 'press', 'Enter', send);
          }
          return { ok: true };
        } finally {
          if (!released) await evaluateExpression(tabId, releaseFillTargetJs, send).catch(() => {});
        }
      });
    },
    async select(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'select', payload.locator, payload);
    },
    async options(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'options', payload.locator, payload);
    },
    async check(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'check', payload.locator, payload);
    },
    async 'scroll-to'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'scroll-to', payload.locator, payload);
    },
    async 'verify-state'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'verify-state', payload.locator, payload);
    },
    async 'verify-value'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.runLocatorAction(payload.tab_id, 'verify-value', payload.locator, payload);
    },
    async drag(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.executeExpression(
        payload.tab_id,
        dragBetweenLocatorsJs(payload.start_locator, payload.end_locator),
      );
    },
    async upload(payload) {
      await context.getManagedTab(payload.tab_id);
      return await handleUpload(context, payload.tab_id, payload);
    },
  };
}
