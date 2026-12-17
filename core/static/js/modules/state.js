// modules/state.js

/**
 * 🔥 V4 ANTI-BUG LOGIC: Token Authority Hierarchy
 * 1. URL Path (/live/xxxxxxx) -> Absolute Master
 * 2. Server Injection (window.INJECTED_TOKEN) -> Context Master
 * 3. LocalStorage (Lyraz_session_token) -> Persistence Fallback
 */

const getUrlToken = () => {
    const pathParts = window.location.pathname.split('/');
    // پیدا کردن بخشی که بعد از /live/ یا /remote/ می‌آید
    const liveIdx = pathParts.indexOf('live');
    const remoteIdx = pathParts.indexOf('remote');
    const targetIdx = Math.max(liveIdx, remoteIdx);
    
    if (targetIdx !== -1 && pathParts[targetIdx + 1]) {
        const token = pathParts[targetIdx + 1].trim();
        // توکن‌های V4 دقیقاً 7 کاراکتر هستند
        if (token.length === 7) return token;
    }
    return null;
};

const urlToken = getUrlToken();
const storageToken = localStorage.getItem('Lyraz_session_token');

// تعیین توکن نهایی بر اساس سلسله مراتب قدرت
const resolvedToken = urlToken || window.INJECTED_TOKEN || storageToken;

// پایداری: اگر توکن جدیدی پیدا شده که در حافظه نیست، حافظه را بروزرسانی کن
if (resolvedToken && resolvedToken !== storageToken) {
    console.log(`[State] Migrating session to: ${resolvedToken}`);
    localStorage.setItem('Lyraz_session_token', resolvedToken);
}

export const state = {
    sessionToken: resolvedToken,
    hubStatus: window.HUB_STATUS || 'waiting',
    isDragging: false
};

console.log(`🚀 Hub State Initialized | Token: ${state.sessionToken} | Status: ${state.hubStatus}`);