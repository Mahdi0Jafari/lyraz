/**
 * Lyraz player.
 * In a Hub with an owner this page only follows: the owner controls it from Telegram (see follower.js).
 * In a public artist Hub every visitor controls their own player (see solo.js).
 */
import { state } from './modules/state.js?v=5.1';
import { syncClock, resetClock } from './modules/clock.js?v=5.1';
import { unlockAudio, setVolume } from './modules/audio.js?v=5.1';
import { createFollower } from './modules/follower.js?v=5.1';
import { createSolo } from './modules/solo.js?v=5.1';
import * as UI from './modules/ui.js?v=5.1';
import * as Network from './modules/network.js?v=5.1';

const STATE_POLL = 20000;

let mode = null;       // 'hub' | 'solo'
let follower = null;
let solo = null;
let tracks = [];
let queueKey = null;
let activeItemId = null;
let preparedId = null;
let readyAskedAt = 0;

// Kept on this device only
const remember = (key, value) => { try { localStorage.setItem(key, value); } catch (e) {} };
const recall = (key, fallback) => {
    try {
        const value = localStorage.getItem(key);
        return value === null || isNaN(value) ? fallback : Number(value);
    } catch (e) { return fallback; }
};
let myVolume = recall('Lyraz_volume', 100);
let myDelay = recall('Lyraz_sound_delay', 0);
let muted = false;
let hubVolume = 100;

// ==========================================
// Start
// ==========================================

document.addEventListener('DOMContentLoaded', () => {
    setupControls();

    const callbacks = {
        onLogin: async (admin) => {
            window.HUB_NAME = admin.device_display_name;
            UI.unlockInterface(admin);
            await openHub();
            // Just connected from a phone: start without another tap if this browser allows sound
            if (await unlockAudio()) join();
            else showJoinModal();
        },
        onActive: async (admin) => {
            window.HUB_NAME = admin.device_display_name;
            UI.unlockInterface(admin);
            await openHub();
            showJoinModal();
        },
        onQRReady: UI.showLoginQR
    };

    if (state.sessionToken && state.hubStatus === 'active') {
        callbacks.onActive({ device_display_name: window.HUB_NAME });
    } else if (state.sessionToken) {
        Network.validateSession(callbacks);
    } else {
        Network.initAuth(callbacks);
    }

    window.addEventListener('online', () => (mode ? refresh() : window.location.reload()));
    document.addEventListener('visibilitychange', async () => {
        if (document.visibilityState !== 'visible' || !mode) return;
        keepScreenOn();
        await resetClock();
        refresh();
    });
});

async function openHub() {
    state.hubStatus = 'active';
    const [first] = await Promise.all([Network.fetchHubState(), syncClock()]);
    mode = first?.mode || 'hub';
    UI.setMode(mode);
    applyVolume();

    if (mode === 'solo') openSolo();
    else openFollower(first);
    await loadQueue();

    Network.connectEvents({ onState: applyState, onQueue: loadQueue, onConnect: refresh });
    if (mode === 'hub') {
        setInterval(refreshState, STATE_POLL);
        setInterval(() => syncClock(3), 60000);
    }
}

function refresh() {
    loadQueue();
    refreshState();
}

async function refreshState() {
    if (mode === 'hub') applyState(await Network.fetchHubState());
}

async function loadQueue() {
    const list = await Network.fetchQueue();
    if (!list) return;
    tracks = list;
    if (solo) solo.setTracks(tracks);
    UI.renderPlaylist(tracks, solo ? solo.select : null, activeIndex());
    if (follower) wakeHub();
}

const activeIndex = () => (solo ? solo.index : tracks.findIndex(t => t.item_id === activeItemId));

// ==========================================
// Hub: follow the server
// ==========================================

function openFollower(first) {
    follower = createFollower({
        onSong(item) {
            activeItemId = item?.item_id ?? null;
            if (item) showSong(item);
            else UI.clearPlayerInfo(follower?.state?.waiting);
            UI.updateActiveItem(activeIndex());
        },
        onTick(current, position) {
            if (current.item) showPosition(position, current.item.duration);
            UI.showListening({
                status: current.status, host: current.host, waiting: current.waiting,
                joined: follower.joined, pausedHere: follower.pausedHere
            });
            setPlaybackState(current.status === 'playing' && follower.joined && !follower.pausedHere);
        },
        onBlocked: showJoinModal,
        // Spread out, so all players of a Hub don't ask at the same instant
        onSongEnd: () => setTimeout(refreshState, 700 + Math.random() * 1500),
        onLength: (item, seconds) => Network.reportLength(item.item_id, seconds),
        async onBroken(item) {
            const answer = await Network.reportBroken(item.item_id);
            if (!answer?.skipped) return;
            UI.notify(`“${item.title}” can't be played right now, so it was skipped.`);
            refreshState();
        },
        canPreload: Network.isNetworkFavorableForPreload
    });
    follower.setExtraDelay(myDelay / 1000);
    window.follower = follower;
    if (first) applyState(first);
}

function applyState(next) {
    if (!next || !follower) return;
    if (follower.state && next.version < follower.state.version) return;
    hubVolume = next.volume;
    applyVolume();
    follower.apply(next);
    if (!next.item && activeItemId === null) UI.clearPlayerInfo(next.waiting);
    if (!follower.joined) fillJoinModal();

    const key = [next.count, next.item?.item_id].join('|');
    if (queueKey !== null && key !== queueKey) loadQueue();
    queueKey = key;
    if (next.next && next.next.item_id !== preparedId) {
        preparedId = next.next.item_id;
        Network.preloadAssets(next.next.file_unique_id);
    }
    wakeHub();
}

// Songs are waiting and this device can play them: ask the server to begin
function wakeHub() {
    const current = follower.state;
    if (!follower.joined || follower.pausedHere || !current || current.status !== 'stop') return;
    if (!current.item && !current.waiting) return;
    if (Date.now() - readyAskedAt < 3000) return;
    readyAskedAt = Date.now();
    Network.reportReady().then(applyState);
}

// ==========================================
// Solo: local controls
// ==========================================

function openSolo() {
    solo = createSolo({
        onSong(track, i) { showSong(track); UI.updateActiveItem(i); },
        onTick: showPosition,
        onPlaying(playing) { UI.updatePlayBtn(playing); setPlaybackState(playing); },
        onBlocked: showJoinModal,
        onModes: UI.updateControlButtons,
        onBroken: (track, goesOn) => UI.notify(goesOn
            ? `“${track.title}” can't be played right now, so it was skipped.`
            : "These songs can't be played right now. Try again in a few minutes.")
    });
    UI.updateControlButtons(false, 'all');
    window.seekToTime = solo.seek;  // lyric lines become clickable
}

// ==========================================
// Shared display
// ==========================================

function showSong(track) {
    UI.updatePlayerInfo(track);
    window.currentSongLength = track.duration;
    window.fetchLyrics?.(track.file_unique_id);
    if ('mediaSession' in navigator) {
        navigator.mediaSession.metadata = new MediaMetadata({
            title: track.title,
            artist: track.performer,
            artwork: [{ src: `/cover/${track.file_unique_id}`, sizes: '512x512', type: 'image/jpeg' }]
        });
    }
}

function showPosition(position, duration) {
    UI.updateProgress(position, duration);
    window.syncLyrics?.(position);
}

let shownPlaying = null;
function setPlaybackState(playing) {
    if (playing === shownPlaying) return;
    shownPlaying = playing;
    if ('mediaSession' in navigator) navigator.mediaSession.playbackState = playing ? 'playing' : 'paused';
    if (playing) keepScreenOn();
}

let wakeLock = null;
async function keepScreenOn() {
    if (!shownPlaying || wakeLock || !('wakeLock' in navigator)) return;
    try {
        wakeLock = await navigator.wakeLock.request('screen');
        wakeLock.addEventListener('release', () => { wakeLock = null; });
    } catch (e) {}
}

// ==========================================
// Controls of this device
// ==========================================

function applyVolume() {
    setVolume(muted ? 0 : (myVolume / 100) * (hubVolume / 100));
    UI.showVolume(myVolume, muted);
}

async function toggleListening() {
    if (solo) return solo.toggle();
    if (!follower) return;
    if (!follower.joined) return joinLiveHubNow();
    if (follower.pausedHere) {
        follower.backToLive();
        wakeHub();
    } else {
        follower.pauseHere();
    }
}

function changeDelay(step) {
    myDelay = Math.max(-300, Math.min(500, step === 0 ? 0 : myDelay + step));
    remember('Lyraz_sound_delay', myDelay);
    follower?.setExtraDelay(myDelay / 1000);
    document.getElementById('delay-value').textContent = `${myDelay} ms`;
}

function setupControls() {
    UI.showVolume(myVolume, muted);
    document.getElementById('delay-value').textContent = `${myDelay} ms`;
    document.getElementById('my-volume').addEventListener('input', (e) => {
        myVolume = Number(e.target.value);
        muted = false;
        remember('Lyraz_volume', myVolume);
        applyVolume();
    });
    document.getElementById('mute-btn').addEventListener('click', () => { muted = !muted; applyVolume(); });
    document.getElementById('listen-btn').addEventListener('click', toggleListening);

    UI.elements.slider.addEventListener('input', (e) => {
        state.isDragging = true;
        UI.elements.progressFill.style.width = `${e.target.value}%`;
        UI.elements.thumb.style.left = `${e.target.value}%`;
    });
    UI.elements.slider.addEventListener('change', (e) => {
        state.isDragging = false;
        solo?.seek((e.target.value / 100) * solo.audio.duration);
    });

    document.addEventListener('keydown', (e) => {
        if (e.target.closest('input, button, a')) return;
        if (e.code === 'Space') { e.preventDefault(); toggleListening(); }
        if (e.key === 'ArrowRight') solo?.seek(solo.audio.currentTime + 5);
        if (e.key === 'ArrowLeft') solo?.seek(solo.audio.currentTime - 5);
    });

    if ('mediaSession' in navigator) {
        // Headphone and lock-screen buttons act on this device only, like the ones on the page
        const handlers = {
            play: toggleListening, pause: toggleListening,
            nexttrack: () => solo?.next(), previoustrack: () => solo?.prev(),
            seekto: (d) => solo?.seek(d.seekTime)
        };
        for (const [action, handler] of Object.entries(handlers)) {
            try { navigator.mediaSession.setActionHandler(action, handler); } catch (e) {}
        }
    }
}

// ==========================================
// Join dialog: browsers need one tap before they allow sound
// ==========================================

function showJoinModal() {
    fillJoinModal();
    document.getElementById('join-hub-modal').classList.remove('opacity-0', 'pointer-events-none');
    document.getElementById('join-hub-box').classList.remove('translate-y-6', 'scale-95');
}

// Also called when the state changes while the dialog is open
function fillJoinModal() {
    const current = follower?.state;
    const track = solo ? tracks[solo.index] : current?.item;

    if (window.HUB_NAME) document.getElementById('join-hub-name').textContent = window.HUB_NAME;
    document.getElementById('join-state-label').textContent = current?.status === 'playing' ? 'Now playing' : 'Ready to play';
    document.getElementById('join-description').textContent = solo
        ? 'Pick any song and listen at your own pace.'
        : 'You will hear the same moment as everyone else here. You can pause or mute your own device any time.';
    if (track) {
        document.getElementById('join-track-title').innerText = track.title || 'Unknown Track';
        document.getElementById('join-track-artist').innerText = track.performer || 'Unknown Artist';
    }
    document.getElementById('join-playing-state').classList.toggle('hidden', !track);
    document.getElementById('join-idle-state').classList.toggle('hidden', !!track);
    const waiting = current?.waiting || 0;
    document.getElementById('join-idle-text').textContent = waiting
        ? `${UI.songsWaiting(waiting)}. Turn on sound to start the music.`
        : 'Turn on sound here, then send a song name or link in Telegram.';
    document.getElementById('join-telegram').classList.toggle('hidden', waiting > 0);
}

function dismissJoinModal() {
    document.getElementById('join-hub-modal')?.classList.add('opacity-0', 'pointer-events-none');
    document.getElementById('join-hub-box')?.classList.add('translate-y-6', 'scale-95');
}

function join() {
    applyVolume();
    if (solo) return solo.play();
    follower.join();
    wakeHub();
}

async function joinLiveHubNow() {
    dismissJoinModal();
    if (await unlockAudio()) join();
    else showJoinModal();
}

Object.assign(window, {
    joinLiveHubNow, dismissJoinModal, changeDelay,
    playPause: toggleListening,
    nextTrack: () => solo?.next(),
    prevTrack: () => solo?.prev(),
    toggleShuffle: () => solo?.toggleShuffle(),
    toggleRepeat: () => solo?.toggleRepeat()
});
