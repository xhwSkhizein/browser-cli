/** Observe only the top frame of the tab the caller has already reserved. */
export async function navigateManagedTab(tabId, navigate, waitForLoad, { target, timeout = 30 }) {
  const api = chrome.webNavigation;
  const poll = new AbortController();
  let reportFailure;
  const failed = new Promise(resolve => { reportFailure = resolve; });
  let failure;
  const onError = details => {
    if (details.tabId !== tabId || details.frameId !== 0) return;
    failure = details;
    if (details.error !== 'net::ERR_ABORTED') reportFailure();
  };
  const onCompleted = details => {
    if (details.tabId === tabId && details.frameId === 0) failure = undefined;
  };
  api?.onErrorOccurred?.addListener(onError);
  api?.onCompleted?.addListener(onCompleted);
  let frame;
  let tab;
  try {
    await navigate();
    await Promise.race([waitForLoad(tabId, timeout, poll.signal), failed]);
    frame = await api?.getFrame?.({tabId, frameId: 0}).catch(() => null);
    tab = await chrome.tabs.get(tabId);
    // ERR_ABORTED is also emitted for a superseded navigation. A completed
    // replacement or a healthy top frame takes precedence over that event.
    if (frame?.errorOccurred || (failure && failure.error !== 'net::ERR_ABORTED') ||
        String(frame?.url || tab.url || '').startsWith('chrome-error:')) {
      throw new Error(failure?.error || 'chrome_error_page');
    }
    return tab;
  } catch (cause) {
    const timedOut = cause?.browserDetails?.failure_kind === 'timeout';
    const reason = failure?.error || /\bnet::ERR_[A-Z0-9_]+\b/.exec(String(cause))?.[0]
      || (timedOut ? 'timeout' : frame?.errorOccurred ? 'chrome_error_page' : 'browser_error');
    const error = new Error(`Browser navigation failed (${reason}).`);
    error.code = 'NAVIGATION_FAILED';
    error.browserDetails = {
      ...cause?.browserDetails,
      navigation: {stage: 'navigation', requested_url: target, landed_url: frame?.url || tab?.url || null,
        reason, page_retained: true},
    };
    throw error;
  } finally {
    poll.abort();
    api?.onErrorOccurred?.removeListener(onError);
    api?.onCompleted?.removeListener(onCompleted);
  }
}
