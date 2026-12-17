// modules/follower.js
// Plays what the server says, when the server says. This player never decides anything for the Hub:
// it works out where the song should be right now and keeps its own audio there.

import { serverNow } from './clock.js?v=5.1';
import { slots, loadSlot, outputLatency, resumeContext } from './audio.js?v=5.1';

const TICK = 250;
const JUMP_ABOVE = 0.25;     // seconds off: move the playhead
const CORRECT_ABOVE = 0.02;  // seconds off: change speed slightly, which nobody hears
const CORRECT_UNTIL = 0.006;
const MAX_SPEED_CHANGE = 0.03;

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const median = list => [...list].sort((a, b) => a - b)[Math.floor(list.length / 2)];

// The server moves on when a song ends. Players know the next song, so they do the same on time
// instead of waiting to be told.
export function stateAt(state, now) {
    if (state?.status !== 'playing' || !state.item?.duration) return state;
    const end = state.anchor + state.item.duration - state.position;
    if (now < end) return state;
    if (!state.next) return { ...state, status: 'stop', item: null, ended: true };
    return { ...state, item: state.next, next: null, position: 0, anchor: end, ended: true };
}

export function positionAt(state, now) {
    if (!state?.item) return 0;
    const position = state.position + (state.status === 'playing' ? Math.max(0, now - state.anchor) : 0);
    return state.item.duration ? Math.min(position, state.item.duration) : position;
}

export function createFollower({ onSong, onTick, onBlocked, onSongEnd, onLength, onBroken, canPreload }) {
    let state = null;
    let joined = false;
    let pausedHere = false;
    let extraDelay = 0;       // set by the listener, for speakers whose delay the browser doesn't report
    let playing = slots[0];
    let shownItem;
    let endedVersion = null;
    let startTimer = null;

    let errors = [];
    let jumpedAt = -Infinity;
    let jumpPause = 1;        // seconds to wait before jumping again; grows on a slow connection
    let jumpCost = 0.05;      // learned: how long this device is silent while jumping
    let startCost = 0.03;     // learned: delay between play() and sound
    let measuring = null;

    const other = () => (playing === slots[0] ? slots[1] : slots[0]);
    const seconds = () => performance.now() / 1000;

    function slotFor(item) {
        if (playing.key === item.file_unique_id) return playing;
        const slot = other();
        loadSlot(slot, item.file_unique_id);
        return slot;
    }

    function setSpeed(slot, speed) {
        if (Math.abs(slot.el.playbackRate - speed) > 0.001) slot.el.playbackRate = speed;
    }

    function moveTo(slot, position) {
        if (slot.el.readyState >= 1 && Math.abs(slot.el.currentTime - position) > 0.01 && !slot.el.seeking) {
            slot.el.currentTime = position;
        }
    }

    function forget() {
        errors = [];
        setSpeed(playing, 1);
    }

    function silence() {
        clearTimeout(startTimer);
        for (const { el } of slots) if (!el.paused) el.pause();
        forget();
    }

    function play(slot, target) {
        if (slot !== playing) {
            playing.el.pause();
            playing = slot;
        }
        forget();
        const late = Math.abs(slot.el.currentTime - target) > 0.1;
        if (late) {
            if (slot.el.readyState < 1) return;  // not loaded yet; the next tick tries again
            slot.el.currentTime = Math.max(0, target + jumpCost);
        }
        jumpedAt = seconds();
        measuring = late ? 'jump' : 'start';
        slot.el.play().catch(e => {
            if (e.name === 'NotAllowedError') {
                joined = false;
                onBlocked();
            }
        });
    }

    function keepInTime(target) {
        const { el } = playing;
        if (el.seeking || el.readyState < 3) {
            errors = [];
            return;
        }
        const sinceJump = seconds() - jumpedAt;
        if (sinceJump < 0.4) return;

        errors.push(el.currentTime - target);
        if (errors.length < 3) return;
        errors = errors.slice(-3);
        const error = median(errors);

        if (measuring) {
            if (measuring === 'jump') jumpCost = clamp(jumpCost - error * 0.7, 0, 2);
            else startCost = clamp(startCost - error * 0.7, 0, 0.4);
            measuring = null;
        }

        const size = Math.abs(error);
        if (size > JUMP_ABOVE && sinceJump > jumpPause) {
            jumpPause = Math.min(16, jumpPause * 2);
            jumpedAt = seconds();
            measuring = 'jump';
            forget();
            el.currentTime = Math.max(0, target + jumpCost);
            return;
        }
        if (size < 0.1) jumpPause = 1;
        const correcting = el.playbackRate !== 1;
        setSpeed(playing, size > (correcting ? CORRECT_UNTIL : CORRECT_ABOVE)
            ? 1 - clamp(error / 2, -MAX_SPEED_CHANGE, MAX_SPEED_CHANGE) : 1);
    }

    function tick() {
        if (!state) return;
        const now = serverNow();
        const current = stateAt(state, now);

        if (current.ended && endedVersion !== state.version) {
            endedVersion = state.version;
            onSongEnd();
        }
        // While a new song waits for its start, the screen stays on the old one together with the sound
        const due = current.status !== 'playing' || now >= current.anchor || !shownItem;
        const itemId = current.item?.item_id ?? null;
        if (due && itemId !== shownItem) {
            shownItem = itemId;
            onSong(current.item);
        }
        onTick(current, positionAt(current, now));

        if (!joined) return;
        if (current.status !== 'playing' || pausedHere) {
            silence();
            if (current.item) {
                const slot = slotFor(current.item);
                if (current.status === 'paused') moveTo(slot, current.position);
            }
            return;
        }

        resumeContext();
        const slot = slotFor(current.item);
        const target = current.position + now - current.anchor + outputLatency() + extraDelay;
        const wait = current.anchor - now - startCost - outputLatency() - extraDelay;

        if (wait > 0.02) {
            // Get in position and start exactly on time
            if (slot === playing && !slot.el.paused) slot.el.pause();
            moveTo(slot, current.position);
            clearTimeout(startTimer);
            if (wait * 1000 < TICK * 2) startTimer = setTimeout(tick, wait * 1000);
            return;
        }
        const length = slot.el.duration;
        if (length && target >= length - 0.05) return;  // the file is a little shorter than announced

        if (slot !== playing || slot.el.paused) play(slot, target);
        else keepInTime(target);

        if (current.next && current.next.file_unique_id !== playing.key && playing.el.readyState >= 3 && canPreload()) {
            loadSlot(other(), current.next.file_unique_id);
        }
    }

    for (const slot of slots) {
        slot.el.addEventListener('loadedmetadata', () => {
            const item = [state?.item, state?.next].find(i => i && i.file_unique_id === slot.key);
            if (item && isFinite(slot.el.duration) && Math.abs(item.duration - slot.el.duration) > 0.02) {
                onLength(item, slot.el.duration);
            }
            tick();
        });
        slot.el.addEventListener('error', () => {
            const item = [state?.item, state?.next].find(i => i && i.file_unique_id === slot.failed);
            if (item && !slot.key && navigator.onLine) onBroken(item);
        });
    }
    setInterval(tick, TICK);

    return {
        apply(next) {
            if (state && next.version < state.version) return;
            const moved = !state || next.version !== state.version;
            state = next;
            if (moved) errors = [];
            tick();
        },
        join() { joined = true; pausedHere = false; tick(); },
        pauseHere() { pausedHere = true; tick(); },
        backToLive() { pausedHere = false; tick(); },
        setExtraDelay(value) { extraDelay = value; errors = []; },
        get joined() { return joined; },
        get pausedHere() { return pausedHere; },
        get state() { return state; },
        get audio() { return playing.el; },
        // How far this player's sound is from where the Hub is, in seconds
        get drift() {
            const now = serverNow();
            const current = stateAt(state, now);
            return playing.el.currentTime - (current.position + now - current.anchor) - outputLatency() - extraDelay;
        },
    };
}
