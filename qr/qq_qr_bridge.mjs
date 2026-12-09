#!/usr/bin/env node
/**
 * QR bridge for qq-muse-bridge.
 *
 * Reuses the official Tencent connector exactly as dsh-qqbot does,
 * instead of re-implementing the QR-connect protocol:
 *   import { startQrConnect } from '@tencent-connect/qqbot-connector';
 *   startQrConnect(callbacks, options)
 *
 * Callbacks (from tencent-connect/dsh-qqbot src/setup/binding-service.ts):
 *   onSuccess(credentials[]) -> credentials[0] = { appId, appSecret, userOpenid }
 *   onFailure(error)
 *   onQrDisplayed(url)
 *   onQrExpired()
 * Options:
 *   { displayQrCodeToConsole, signal, source }
 *
 * This script prints ONE JSON line per event to stdout, nothing else.
 * The Python parent (qq_qr_bind.py) reads those lines, renders the QR
 * PNG, and on success writes .env (chmod 600). The secret is only ever
 * passed through this stdout JSON to the parent process, never logged
 * to a file by this script.
 */
import { startQrConnect } from '@tencent-connect/qqbot-connector';

const source = process.env.QQ_QR_SOURCE || 'qq-muse-bridge';
const showConsoleQr = process.env.QQ_QR_CONSOLE === '1';

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

const controller = new AbortController();

// C2: if the Python parent dies, terminate instead of polling the
// bind task forever as an orphan. The parent passes its PID via
// QQ_QR_PARENT_PID (qq_qr_bind.py also kills the whole process group
// on timeout; this is the belt-and-braces path for a parent that is
// killed outright, e.g. SIGKILL).
const parentPid = Number(process.env.QQ_QR_PARENT_PID || 0);
if (parentPid > 0) {
  setInterval(() => {
    try {
      // Signal 0: throws ESRCH when the PID no longer exists.
      process.kill(parentPid, 0);
    } catch {
      try { controller.abort(); } catch {}
      process.exit(143);
    }
  }, 5000).unref();
}

let done = false;
function finish(code) {
  if (done) return;
  done = true;
  try { controller.abort(); } catch {}
  // Give stdout a moment to flush, then exit.
  setTimeout(() => process.exit(code), 50);
}

try {
  const cancel = startQrConnect(
    {
      onSuccess: (credentials) => {
        const cred = (credentials || [])[0];
        if (!cred || !cred.appId || !cred.appSecret) {
          emit({ type: 'failed', error: '扫码未返回有效凭据' });
          finish(1);
          return;
        }
        emit({
          type: 'success',
          appId: cred.appId,
          appSecret: cred.appSecret,
          userOpenid: cred.userOpenid || '',
        });
        finish(0);
      },
      onFailure: (error) => {
        if (controller.signal.aborted) return;
        emit({ type: 'failed', error: error instanceof Error ? error.message : String(error) });
        finish(1);
      },
      onQrDisplayed: (url) => {
        emit({ type: 'qr', url, issued_at: Math.floor(Date.now() / 1000) });
      },
      onQrExpired: () => {
        // Connector auto-refreshes: it creates a new bind task and
        // calls onQrDisplayed again with a fresh URL. Do NOT exit here;
        // just emit the event so the parent can note the refresh.
        // (Verified in the connector dist: poll loop returns
        //  {outcome:"expired"} then loops to createBindTask again.)
        emit({ type: 'expired' });
      },
    },
    {
      displayQrCodeToConsole: showConsoleQr,
      signal: controller.signal,
      source,
    },
  );
  // startQrConnect returns a cancel function in dsh-qqbot's usage;
  // keep a reference so a future timeout path can call it.
  if (typeof cancel === 'function') {
    process.on('SIGINT', () => { try { cancel(); } catch {} finish(130); });
    process.on('SIGTERM', () => { try { cancel(); } catch {} finish(143); });
  }
} catch (err) {
  emit({ type: 'failed', error: err instanceof Error ? err.message : String(err) });
  finish(1);
}
