// modules/solo.js
// Public artist Hubs have no owner: every visitor plays the songs they like, on their own.

import { slots, loadSlot, resumeContext } from './audio.js?v=5.1';

export function createSolo({ onSong, onTick, onPlaying, onBlocked, onModes, onBroken }) {
    const slot = slots[0];
    const { el } = slot;
    let tracks = [];
    let index = 0;
    let shuffle = false;
    let repeat = 'all';
    let wanted = false;  // the visitor wants to hear music
    let failures = 0;    // songs in a row that did not load

    function load(i, autoplay) {
        if (!tracks[i]) return;
        index = i;
        onSong(tracks[i], i);
        loadSlot(slot, tracks[i].file_unique_id);
        if (autoplay) play();
    }

    function play() {
        if (!tracks[index]) return;
        wanted = true;
        if (slot.key !== tracks[index].file_unique_id) loadSlot(slot, tracks[index].file_unique_id);
        if (!slot.key) return skipBroken();  // it failed a moment ago, while the page was opening
        resumeContext();
        el.play().catch(e => { if (e.name === 'NotAllowedError') onBlocked(); });
    }

    function skipBroken() {
        failures++;
        const goOn = failures < Math.min(tracks.length, 4);  // more in a row: the problem is not the song
        onBroken(tracks[index], goOn);
        if (goOn) return next();
        wanted = false;
        failures = 0;
        onPlaying(false);
    }

    function nextIndex() {
        if (shuffle && tracks.length > 1) {
            let i;
            do { i = Math.floor(Math.random() * tracks.length); } while (i === index);
            return i;
        }
        if (index + 1 < tracks.length) return index + 1;
        return repeat === 'off' ? -1 : 0;
    }

    function next() {
        const i = nextIndex();
        if (i === -1) el.pause();
        else load(i, true);
    }

    const active = () => slot.key && slot.key === tracks[index]?.file_unique_id;
    el.addEventListener('ended', () => {
        if (!active()) return;
        if (repeat === 'one') { el.currentTime = 0; play(); } else next();
    });
    el.addEventListener('timeupdate', () => { if (active()) onTick(el.currentTime, el.duration || tracks[index].duration || 0); });
    el.addEventListener('playing', () => { failures = 0; });
    el.addEventListener('error', () => {
        if (slot.key || slot.failed !== tracks[index]?.file_unique_id || !wanted || !navigator.onLine) return;
        skipBroken();
    });
    el.addEventListener('play', () => { if (active()) onPlaying(true); });
    el.addEventListener('pause', () => { if (active()) onPlaying(false); });

    return {
        setTracks(list) {
            const first = tracks.length === 0;
            tracks = list;
            if (first && tracks.length) load(0, false);
        },
        play, next,
        toggle() { if (el.paused) play(); else { wanted = false; el.pause(); } },
        prev() { load((index - 1 + tracks.length) % tracks.length, true); },
        select(i) { load(i, true); },
        seek(seconds) { if (isFinite(seconds) && el.duration) el.currentTime = Math.max(0, Math.min(seconds, el.duration)); },
        toggleShuffle() { shuffle = !shuffle; onModes(shuffle, repeat); },
        toggleRepeat() {
            const modes = ['off', 'all', 'one'];
            repeat = modes[(modes.indexOf(repeat) + 1) % modes.length];
            onModes(shuffle, repeat);
        },
        get index() { return index; },
        get audio() { return el; },
    };
}
