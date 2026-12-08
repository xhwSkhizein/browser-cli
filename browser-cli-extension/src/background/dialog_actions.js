import {
  dialogOverrideJs,
  dialogRemoveJs,
} from '../page_runtime.js';
import { handleJavascriptDialog } from '../debugger.js';

export function createDialogHandlers(context) {
  return {
    async 'dialog-setup'(payload) {
      await context.getManagedTab(payload.tab_id);
      if (payload.action === 'manual') {
        await context.executeExpression(payload.tab_id, dialogRemoveJs());
        return { configured: true, action: 'manual' };
      }
      return await context.executeExpression(
        payload.tab_id,
        dialogOverrideJs({ action: payload.action, text: payload.text || null }),
      );
    },
    async dialog(payload) {
      await context.getManagedTab(payload.tab_id);
      try {
        await handleJavascriptDialog(payload.tab_id, {
          accept: !payload.dismiss,
          promptText: payload.text ?? null,
        });
      } catch (error) {
        if (/no dialog is showing/i.test(String(error))) return { handled: false };
        throw error;
      }
      return { handled: true, accepted: !payload.dismiss, prompt_text: payload.text ?? null };
    },
    async 'dialog-remove'(payload) {
      await context.getManagedTab(payload.tab_id);
      return await context.executeExpression(payload.tab_id, dialogRemoveJs());
    },
  };
}
