// modules/network.js
import { state } from './state.js?v=5.1';

let sseConnection = null;
let authConnection = null;
let authPollTimer = null;

// ==========================================
// 🔐 Authentication & Session
// ==========================================

function setupAuthSSE(callbacks) {
    if (authConnection) authConnection.close();
    clearInterval(authPollTimer);

    let done = false;
    const finish = (admin) => {
        if (done) return;
        done = true;
        authConnection.close();
        clearInterval(authPollTimer);
        document.removeEventListener('visibilitychange', checkNow);
        state.hubStatus = 'active';
        callbacks.onLogin(admin);
    };

    // The activation event is sent once. A phone that is in Telegram at that moment has this
    // page suspended and misses it, so also ask the server on return and every few seconds.
    const checkNow = async () => {
        if (done || document.visibilityState !== 'visible') return;
        try {
            const res = await fetch(`/api/auth/check/${state.sessionToken}`, { cache: 'no-store' });
            if (!res.ok) return;
            const data = await res.json();
            if (data.status === 'active') finish({ ...data.admin });
        } catch (e) {}
    };
    document.addEventListener('visibilitychange', checkNow);
    authPollTimer = setInterval(checkNow, 5000);

    // 🔥 اصلاح امنیتی: ارسال توکن در مسیر درخواست SSE
    authConnection = new EventSource(`/api/events/${state.sessionToken}`);
    
    authConnection.onmessage = (e) => {
        try {
            const msg = JSON.parse(e.data);
            if (msg.type === 'session_activated' && msg.session_token === state.sessionToken) {
                console.log("[Network] Hub activated via SSE!");
                finish(msg.admin);
            }
        } catch (err) {}
    };
}

export async function initAuth(callbacks) {
    if (state.sessionToken && state.hubStatus === 'waiting') {
        console.log("[Network] Resuming existing waiting Hub:", state.sessionToken);
        callbacks.onQRReady(`${window.location.origin}/connect/${state.sessionToken}`);
        setupAuthSSE(callbacks);
        return;
    }

    console.log("[Network] Requesting new Live Hub...");
    try {
        const res = await fetch('/api/auth/init', { method: 'POST' });
        const data = await res.json();
        
        if (data.status === 'success') {
            state.sessionToken = data.token;
            state.hubStatus = 'waiting';
            localStorage.setItem('Lyraz_session_token', state.sessionToken);
            
            if (!window.location.pathname.includes(state.sessionToken)) {
                window.history.replaceState({}, '', `/live/${state.sessionToken}`);
            }
            
            callbacks.onQRReady(`${window.location.origin}/connect/${state.sessionToken}`);
            setupAuthSSE(callbacks);
        }
    } catch (err) { 
        console.error("[Network] Hub Creation Failed, retrying", err);
        setTimeout(() => initAuth(callbacks), 5000);
    }
}

export async function validateSession(callbacks) {
    if (!state.sessionToken) {
        return initAuth(callbacks);
    }

    try {
        console.log(`[Network] Validating Hub: ${state.sessionToken}`);
        const res = await fetch(`/api/auth/check/${state.sessionToken}`);
        
        if (res.status === 404) {
            console.warn("[Network] Hub not found. Resetting...");
            localStorage.removeItem('Lyraz_session_token');
            state.sessionToken = null;
            state.hubStatus = 'waiting';
            
            if (window.location.pathname !== '/') {
                window.location.href = '/';
                return;
            }
            return initAuth(callbacks);
        }
        
        const data = await res.json();
        state.hubStatus = data.status;

        if (data.status === 'active') {
            console.log("[Network] Hub is Active. Proceeding to player.");
            (callbacks.onActive || callbacks.onLogin)(data.admin);
        } else {
            console.log("[Network] Hub is Waiting for Admin.");
            initAuth(callbacks); 
        }
    } catch (e) { 
        console.error("[Network] Validation Error:", e);
        initAuth(callbacks); 
    }
}

// ==========================================
// 📡 Live events
// ==========================================

export function connectEvents({ onState, onQueue, onConnect }) {
    if (sseConnection) sseConnection.close();
    const source = new EventSource(`/api/events/${state.sessionToken}`);
    sseConnection = source;

    source.onopen = onConnect;  // anything sent while we were away was missed
    source.onmessage = (e) => {
        let event;
        try { event = JSON.parse(e.data); } catch (err) { return; }
        if (event.session_token !== state.sessionToken) return;
        if (event.type === 'state') onState(event);
        else if (event.type === 'new_track') onQueue();
        else if (event.type === 'device_count') {
            const badge = document.getElementById('device-count-val');
            if (badge) badge.innerText = event.count;
        }
    };
    source.onerror = () => {
        source.close();
        setTimeout(() => { if (sseConnection === source) connectEvents({ onState, onQueue, onConnect }); }, 3000);
    };
}

// ==========================================
// 📦 API Operations
// ==========================================

// null = request failed, so the caller keeps what it has
export async function fetchQueue() {
    try {
        const res = await fetch(`/api/control/queue/${state.sessionToken}`);
        const data = await res.json();
        return Array.isArray(data) ? data : null;
    } catch (e) {
        return null;
    }
}

export async function fetchHubState() {
    try {
        const res = await fetch(`/api/stream/state/${state.sessionToken}`, { cache: 'no-store' });
        return res.ok ? await res.json() : null;
    } catch (e) {
        return null;
    }
}

async function post(path, body) {
    try {
        const res = await fetch(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ token: state.sessionToken, ...body })
        });
        return res.ok ? await res.json() : null;
    } catch (e) {
        return null;
    }
}

export const reportReady = () => post('/api/playback/ready', {});
export const reportBroken = (itemId) => post('/api/playback/broken', { item_id: itemId });
export const reportLength = (itemId, seconds) => post('/api/playback/length', { item_id: itemId, seconds });

// ==========================================
// 🧠 Smart Network Awareness & Pre-fetching
// ==========================================

export function isNetworkFavorableForPreload() {
    const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    if (conn) {
        if (conn.saveData) return false;
        if (conn.effectiveType === '2g' || conn.effectiveType === 'slow-2g') return false;
        if (conn.downlink && conn.downlink < 1.0) return false;
    }
    return true; 
}

export function preloadAssets(trackId) {
    if (!isNetworkFavorableForPreload() || !trackId) return false; 
    const img = new Image();
    img.crossOrigin = "Anonymous";
    img.src = `/cover/${trackId}`;
    fetch(`/stream/lyrics/${trackId}`, { priority: 'low' }).catch(() => {});
    return true; 
}