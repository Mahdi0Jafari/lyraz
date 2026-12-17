// modules/clock.js
// Server time, estimated from the fastest of several round trips (Cristian's algorithm).
// Based on performance.now(), so changing the device clock doesn't move the music.

const SAMPLE_LIFETIME = 5 * 60 * 1000;
let samples = [];
let offset = Date.now() / 1000 - performance.now() / 1000;

export const serverNow = () => performance.now() / 1000 + offset;

export async function syncClock(count = 5) {
    for (let i = 0; i < count; i++) {
        try {
            const sentAt = performance.now();
            const res = await fetch('/api/sync/time', { cache: 'no-store' });
            const receivedAt = performance.now();
            if (!res.ok) continue;
            const { server_time } = await res.json();
            const roundTrip = receivedAt - sentAt;
            samples.push({ roundTrip, at: receivedAt, offset: server_time + roundTrip / 2000 - receivedAt / 1000 });
        } catch (e) {}
    }
    const now = performance.now();
    samples = samples.filter(s => now - s.at < SAMPLE_LIFETIME);
    if (samples.length) {
        offset = samples.reduce((best, s) => (s.roundTrip < best.roundTrip ? s : best)).offset;
    }
}

// After sleep, performance.now() may have stood still and old samples are wrong
export function resetClock() {
    samples = [];
    return syncClock();
}
