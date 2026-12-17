import { publicPath, requestApi } from './vendor/secondary-runtime.js';

let sessionPromise = null;
let mePromise = null;
let navigatorImpl = null;
let activeView = null;

export function loadSession() {
  sessionPromise ??= requestApi(publicPath('/api/v1/session'));
  return sessionPromise;
}

export function loadMe() {
  mePromise ??= requestApi(publicPath('/api/v1/me'));
  return mePromise;
}

export function resetSession() {
  sessionPromise = null;
  mePromise = null;
}

export function setNavigator(handler) {
  navigatorImpl = handler;
}

export function navigate(path, options = {}) {
  if (navigatorImpl) return navigatorImpl(path, options);
  if (options.replace) location.replace(publicPath(path));
  else location.assign(publicPath(path));
}

export function setActiveView(view) {
  activeView = view;
}

export function getActiveView() {
  return activeView;
}

export function notifyAuthLost() {
  window.dispatchEvent(new CustomEvent('kb:auth-lost'));
}
