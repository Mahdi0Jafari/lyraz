// modules/audio.js
// Two audio elements: one plays, the other already holds the next song.

// A tenth of a second of silence (8-bit WAV), used to ask the browser for permission to play
function silence() {
    const samples = 800;
    const view = new DataView(new ArrayBuffer(44 + samples));
    const text = (at, value) => [...value].forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
    text(0, 'RIFF'); view.setUint32(4, 36 + samples, true); text(8, 'WAVEfmt ');
    view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
    view.setUint32(24, 8000, true); view.setUint32(28, 8000, true);
    view.setUint16(32, 1, true); view.setUint16(34, 8, true);
    text(36, 'data'); view.setUint32(40, samples, true);
    for (let i = 0; i < samples; i++) view.setUint8(44 + i, 128);
    return URL.createObjectURL(new Blob([view], { type: 'audio/wav' }));
}

export const slots = [0, 1].map(() => {
    const el = new Audio();
    el.preload = 'auto';
    return { el, key: null, gain: null, retryAt: 0, failures: 0, failed: null };
});

let context = null;
let volume = 1;
let latency = 0;

function connectContext() {
    if (navigator.audioSession) {
        try { navigator.audioSession.type = 'playback'; } catch (e) {}  // plays with the iOS mute switch on
    }
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!context && AudioContextClass) {
        try {
            context = new AudioContextClass();
            for (const slot of slots) {
                const gain = context.createGain();  // iOS ignores el.volume, so volume needs a gain node
                context.createMediaElementSource(slot.el).connect(gain).connect(context.destination);
                slot.gain = gain;
            }
        } catch (e) {
            console.warn('[Audio] Web Audio unavailable:', e);
        }
    }
    resumeContext();
    setVolume(volume);
}

export function resumeContext() {
    if (context && context.state !== 'running') context.resume().catch(() => {});
}

// Call inside a tap: browsers then let both elements play later without one.
// Resolves to false if the browser refuses sound without a tap.
export async function unlockAudio() {
    const source = silence();
    const attempts = slots.filter(s => !s.key).map(({ el }) => {
        el.src = source;
        return el.play();
    });
    try {
        await Promise.all(attempts);
    } catch (e) {
        if (e.name === 'NotAllowedError') return false;
    }
    connectContext();
    return true;
}

export function setVolume(value) {
    volume = value;
    for (const slot of slots) {
        if (slot.gain) slot.gain.gain.value = value;
        else slot.el.volume = value;
    }
}

// Seconds between the browser playing a sample and the speaker producing it (e.g. Bluetooth)
export function outputLatency() {
    if (!context || context.state !== 'running') return 0;
    const reported = Math.min(0.5, context.outputLatency || context.baseLatency || 0);
    latency = latency ? latency * 0.9 + reported * 0.1 : reported;
    return latency;
}

export function loadSlot(slot, trackId) {
    if (slot.key === trackId) return;
    if (slot.failed === trackId && Date.now() < slot.retryAt) return;  // another song need not wait
    slot.key = trackId;
    slot.el.playbackRate = 1;
    slot.el.src = `/stream/${trackId}`;
    slot.el.load();
}

for (const slot of slots) {
    slot.el.addEventListener('error', () => {
        if (!slot.key) return;
        slot.failures++;
        slot.retryAt = Date.now() + Math.min(10000, 1000 * 2 ** slot.failures);
        slot.failed = slot.key;
        slot.key = null;
    });
    slot.el.addEventListener('playing', () => { slot.failures = 0; slot.failed = null; });
}
