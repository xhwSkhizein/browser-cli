import { setViewport } from '../debugger.js';
import { navigateManagedTab } from './navigation.js';
import {
  captureHtmlJs,
  generateSnapshotJs,
  pageInfoJs,
} from '../page_runtime.js';

export function createPageHandlers(context) {
  return {
    async 'page-info'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.executeExpression(payload.tab_id, pageInfoJs());
    },
    async 'capture-html'(payload) {
      await context.getManagedTab(payload.tab_id);
      const html = await context.executeExpression(payload.tab_id, captureHtmlJs());
      return { html };
    },
    async 'capture-snapshot-input'(payload) {
      const tab = await context.getManagedTab(payload.tab_id);
      const rawSnapshot = await context.executeExpression(
        payload.tab_id,
        generateSnapshotJs({ interactive: !!payload.interactive }),
      );
      return {
        raw_snapshot: rawSnapshot || '',
        captured_url: tab.url || '',
        captured_at: Date.now() / 1000,
      };
    },
    async navigate(payload) {
      const tab = await context.getManagedTab(payload.tab_id);
      const refreshed = await navigateManagedTab(tab.id, () => chrome.tabs.update(tab.id, {url: payload.url}),
        context.waitForLoad, {target: payload.url, timeout: Number(payload.timeout_seconds || 30)});
      return { url: refreshed.url || payload.url || '', title: refreshed.title || '' };
    },
    async reload(payload) {
      const current = await context.getManagedTab(payload.tab_id);
      const tab = await navigateManagedTab(current.id, () => chrome.tabs.reload(current.id), context.waitForLoad,
        {target: current.url, timeout: Number(payload.timeout_seconds || 30)});
      return { url: tab.url || '', title: tab.title || '' };
    },
    async 'go-back'(payload) {
      await context.getManagedTab(payload.tab_id);
      await context.executeExpression(payload.tab_id, 'history.back(); true');
      await context.waitForLoad(payload.tab_id, 15);
      const tab = await chrome.tabs.get(payload.tab_id);
      return { url: tab.url || '', title: tab.title || '' };
    },
    async 'go-forward'(payload) {
      await context.getManagedTab(payload.tab_id);
      await context.executeExpression(payload.tab_id, 'history.forward(); true');
      await context.waitForLoad(payload.tab_id, 15);
      const tab = await chrome.tabs.get(payload.tab_id);
      return { url: tab.url || '', title: tab.title || '' };
    },
    async resize(payload) {
      await context.getManagedTab(payload.tab_id);
      return await setViewport(payload.tab_id, Number(payload.width), Number(payload.height));
    },
    async eval(payload) {
      await context.getManagedTab(payload.tab_id);
      const result = await context.executeExpression(payload.tab_id, payload.code);
      return { result };
    },
  };
}
