// Zero-build ES module for standard PWA install prompt, Service Worker registration, and offline read mode.
// Uses standard W3C manifest, beforeinstallprompt, and iOS Add-to-Home-Screen guidance only.

const DATA_CACHE_NAME = 'agent-board-data-v1';

function isStandaloneMode() {
  try {
    return Boolean(
      (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches)
      || window.navigator.standalone === true,
    );
  } catch (_) {
    return false;
  }
}

function isIosSafari() {
  const ua = String(window.navigator?.userAgent || '');
  const isIos = /iPad|iPhone|iPod/.test(ua);
  const isWebKit = /WebKit/.test(ua) && !/CriOS|FxiOS|EdgiOS|OPiOS/.test(ua);
  return isIos && isWebKit;
}

export async function clearOfflineCache() {
  try {
    if (navigator.serviceWorker?.controller) {
      navigator.serviceWorker.controller.postMessage({ type: 'CLEAR_DATA_CACHE' });
    }
  } catch (_) {}
  try {
    if (typeof caches !== 'undefined' && caches.delete) {
      await caches.delete(DATA_CACHE_NAME);
    }
  } catch (_) {}
}

export function initPwa({ showToast, refreshAll }) {
  const installBtn = document.getElementById('btn-install-pwa');
  const offlineBanner = document.getElementById('offline-banner');
  const offlineText = document.getElementById('offline-banner-text');
  let deferredPrompt = null;
  let lastCachedAt = '';

  function syncInstallButton() {
    if (!installBtn) return;
    if (isStandaloneMode()) {
      installBtn.hidden = true;
      return;
    }
    if (deferredPrompt) {
      installBtn.hidden = false;
      installBtn.textContent = 'Install App';
      installBtn.title = 'Install Agent Board on this device';
      return;
    }
    if (isIosSafari()) {
      installBtn.hidden = false;
      installBtn.textContent = 'Add to Home';
      installBtn.title = 'How to install Agent Board on iOS Safari';
      return;
    }
    installBtn.hidden = true;
  }

  function setOfflineState(isOffline, cachedAt = '') {
    if (!offlineBanner) return;
    if (cachedAt) lastCachedAt = cachedAt;
    offlineBanner.hidden = !isOffline;
    if (isOffline && offlineText) {
      let suffix = '';
      if (lastCachedAt) {
        const dt = new Date(lastCachedAt);
        if (!Number.isNaN(dt.getTime())) {
          suffix = ` · cached ${dt.toLocaleString()}`;
        }
      }
      offlineText.textContent = `Offline read-only mode — showing cached Today/board data${suffix}. Reconnect to approve or make changes.`;
    }
  }

  function notifyResponse(res) {
    if (!res || !res.headers) return;
    const isOfflineResp = res.headers.get('X-Agent-Board-Offline') === '1';
    const cachedAt = res.headers.get('X-Agent-Board-Cached-At') || '';
    if (isOfflineResp) {
      setOfflineState(true, cachedAt);
    } else if (res.ok && navigator.onLine !== false) {
      setOfflineState(false);
    }
  }

  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredPrompt = e;
    syncInstallButton();
  });

  window.addEventListener('appinstalled', () => {
    deferredPrompt = null;
    syncInstallButton();
    if (showToast) showToast('Agent Board installed');
  });

  window.addEventListener('online', () => {
    setOfflineState(false);
    if (showToast) showToast('Back online — refreshing board');
    if (refreshAll) refreshAll();
  });

  window.addEventListener('offline', () => {
    setOfflineState(true);
  });

  installBtn?.addEventListener('click', async () => {
    if (deferredPrompt) {
      try {
        deferredPrompt.prompt();
        const choice = await deferredPrompt.userChoice;
        if (choice && choice.outcome === 'accepted' && showToast) {
          showToast('Installing Agent Board…');
        }
      } catch (_) {}
      deferredPrompt = null;
      syncInstallButton();
      return;
    }
    if (isIosSafari() && showToast) {
      showToast('In Safari, tap Share then "Add to Home Screen" to install Agent Board.');
    }
  });

  if (navigator.onLine === false) {
    setOfflineState(true);
  }
  syncInstallButton();

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
    });
  }

  return {
    notifyResponse,
    clearOfflineCache,
    setOfflineState,
  };
}
