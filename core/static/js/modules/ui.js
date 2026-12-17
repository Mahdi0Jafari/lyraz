// modules/ui.js
import { state } from './state.js?v=5.1';

// کش کردن المنت‌ها
export const elements = {
    title: document.getElementById('track-title'),
    artist: document.getElementById('track-artist'),
    cover: document.getElementById('cover-art'),
    slider: document.getElementById('seek-slider'),
    progressFill: document.getElementById('progress-fill'),
    thumb: document.getElementById('thumb'),
    currTime: document.getElementById('curr-time'),
    totalTime: document.getElementById('total-time'),
    playlistContainer: document.getElementById('playlist-container'),
    mainPlayer: document.getElementById('main-player'),
    loginOverlay: document.getElementById('login-overlay'),
    qrContainer: document.getElementById('qrcode'),
    adminBadge: document.getElementById('admin-badge'),
    adminName: document.getElementById('admin-name'),
    cornerQr: document.getElementById('corner-qr'),
    miniQr: document.getElementById('mini-qrcode'),
    trackCount: document.getElementById('track-count'),
    iconPlay: document.getElementById('icon-play'),
    iconPause: document.getElementById('icon-pause'),
    btnShuffle: document.getElementById('btn-shuffle'),
    btnRepeat: document.getElementById('btn-repeat'),
    
    // 🔥 اضافه شدن فیلدهای جدید برای نمایش نام فرستنده
    trackAdder: document.getElementById('track-adder'),
    addedByName: document.getElementById('added-by-name')
};

// ==========================================
// 🎨 Dynamic Palette Extraction (Zero-Dependency)
// ==========================================
function applyDynamicTheme(imgEl) {
    try {
        const canvas = document.createElement('canvas');
        const ctx = canvas.getContext('2d', { willReadFrequently: true });
        
        canvas.width = 64; 
        canvas.height = 64;
        
        ctx.drawImage(imgEl, 0, 0, canvas.width, canvas.height);
        
        const imageData = ctx.getImageData(0, 0, canvas.width, canvas.height);
        const data = imageData.data;
        
        let r = 0, g = 0, b = 0, count = 0;
        const step = 4 * 5; 
        
        for (let i = 0; i < data.length; i += step) {
            if (data[i] > 15 && data[i] < 240 && data[i+3] > 0) {
                r += data[i];
                g += data[i+1];
                b += data[i+2];
                count++;
            }
        }
        
        if (count > 0) {
            r = Math.floor(r / count);
            g = Math.floor(g / count);
            b = Math.floor(b / count);
            // The colour is used for text on black, so a dark cover needs a lighter version of it
            const luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
            if (luminance < 130) {
                const mix = (130 - luminance) / (255 - luminance);
                [r, g, b] = [r, g, b].map(c => Math.round(c + (255 - c) * mix));
            }
        } else {
            r = 29; g = 185; b = 84; 
        }

        document.documentElement.style.setProperty('--dynamic-rgb', `${r}, ${g}, ${b}`);
    } catch (e) {
        console.warn("⚠️ Canvas Color Extraction Blocked (CORS or Render error)", e);
    }
}

// ==========================================
// 🖥️ توابع آپدیت ظاهر
// ==========================================

export function updatePlayerInfo(track) {
    document.getElementById('empty-hint')?.classList.add('hidden');
    elements.title.innerText = track.title;
    elements.artist.innerText = track.performer;
    
    // 🔥 نمایش نام فرستنده آهنگ (مورد ۷)
    if (elements.trackAdder && elements.addedByName) {
        if (track.sender_name && track.sender_name !== "Unknown") {
            elements.addedByName.innerText = track.sender_name;
            elements.trackAdder.classList.remove('hidden');
            elements.trackAdder.style.display = 'inline-flex'; // استفاده از flex برای چیدمان آیکون و متن
        } else {
            elements.trackAdder.classList.add('hidden');
            elements.trackAdder.style.display = 'none';
        }
    }
    
    elements.cover.style.opacity = 0;
    elements.cover.crossOrigin = "Anonymous"; 
    
    setTimeout(() => {
        elements.cover.onerror = () => {
            elements.cover.onerror = null;
            elements.cover.src = '/cover/default';
            elements.cover.style.opacity = 1;
        };
        elements.cover.src = `/cover/${track.file_unique_id}`;
        elements.cover.onload = () => { 
            elements.cover.style.opacity = 1; 
            applyDynamicTheme(elements.cover);
        };
    }, 200);
}

export function updatePlayBtn(isPlaying) {
    if(elements.iconPlay) isPlaying ? elements.iconPlay.classList.add('hidden') : elements.iconPlay.classList.remove('hidden');
    if(elements.iconPause) isPlaying ? elements.iconPause.classList.remove('hidden') : elements.iconPause.classList.add('hidden');
}

export function updateProgress(currentTime, duration) {
    if (state.isDragging) return;
    
    if (duration > 0) {
        const pct = (currentTime / duration) * 100;
        if(elements.slider) elements.slider.value = pct;
        if(elements.progressFill) elements.progressFill.style.width = `${pct}%`;
        if(elements.thumb) elements.thumb.style.left = `${pct}%`;
        elements.currTime.innerText = formatTime(currentTime);
        elements.totalTime.innerText = formatTime(duration);
    }
}

function escapeHtml(str) {
    if (!str) return '';
    return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

export function renderPlaylist(tracks, onSelect, activeIndex) {
    elements.playlistContainer.innerHTML = "";
    tracks.forEach((track, i) => {
        const div = document.createElement('div');
        div.className = `track-item flex items-center gap-3.5 sm:gap-4 p-2.5 sm:p-3 rounded-xl ${onSelect ? 'cursor-pointer hover:bg-white/5' : ''} transition border border-transparent group select-none`;
        if (onSelect) div.onclick = () => onSelect(i);
        
        const safeTitle = escapeHtml(track.title);
        const safePerformer = escapeHtml(track.performer);
        
        let senderHtml = '';
        if (track.sender_name && track.sender_name !== "Unknown") {
            senderHtml = `<span class="text-[9px] bg-white/10 px-1.5 py-0.5 rounded text-gray-400 ml-2 inline-flex items-center gap-1"><i class="ri-user-smile-line text-[10px]"></i> ${escapeHtml(track.sender_name)}</span>`;
        }

        div.innerHTML = `
            <div class="relative w-11 h-11 sm:w-12 sm:h-12 shrink-0">
                <img src="/cover/${track.file_unique_id}" 
                     class="w-full h-full rounded-lg object-cover bg-gray-800" 
                     loading="lazy" 
                     crossOrigin="Anonymous" 
                     onerror="this.onerror=null; this.src='/cover/default';">
                ${onSelect ? '<div class="absolute inset-0 bg-black/50 rounded-lg flex items-center justify-center opacity-0 group-hover:opacity-100 transition"><i class="ri-play-fill text-white"></i></div>' : ''}
            </div>
            <div class="flex-1 min-w-0">
                <h4 class="text-xs sm:text-sm font-semibold truncate text-gray-200 group-hover:text-white transition">${safeTitle}</h4>
                <p class="text-[11px] sm:text-xs text-gray-400 truncate flex items-center mt-0.5">${safePerformer} ${senderHtml}</p>
            </div>
            <div class="flex items-center gap-2 shrink-0">
                <a href="/download/${track.file_unique_id}" 
                   target="_blank" 
                   onclick="event.stopPropagation()" 
                   class="size-7 rounded-lg bg-white/5 hover:bg-primary hover:text-black text-gray-400 hover:text-black transition flex items-center justify-center opacity-70 sm:opacity-0 sm:group-hover:opacity-100 active:scale-90" 
                   title="Download MP3">
                    <i class="ri-download-2-line text-xs"></i>
                </a>
                <span class="text-[11px] sm:text-xs text-gray-500 font-mono">${formatTime(track.duration)}</span>
            </div>
        `;
        elements.playlistContainer.appendChild(div);
    });
    updateActiveItem(activeIndex);
    if(elements.trackCount) elements.trackCount.innerText = tracks.length;
    const mobCount = document.getElementById('mobile-queue-count');
    if(mobCount) mobCount.innerText = tracks.length;
}

export function updateActiveItem(index) {
    document.querySelectorAll('.track-item').forEach(el => el.classList.remove('active', 'bg-white/10', 'border-white/10'));
    const items = elements.playlistContainer.children;
    if (items[index]) {
        items[index].classList.add('active', 'bg-white/10', 'border-white/10');
        // Scroll the list only: scrollIntoView would also slide the hidden queue drawer onto the page
        const list = elements.playlistContainer;
        const offset = items[index].getBoundingClientRect().top - list.getBoundingClientRect().top;
        if (offset < 0 || offset + items[index].offsetHeight > list.clientHeight) {
            list.scrollTo({ top: list.scrollTop + offset - list.clientHeight / 3, behavior: 'smooth' });
        }
    }
}

export function updateControlButtons(shuffle, repeatMode) {
    if (elements.btnShuffle) {
        if (shuffle) {
            elements.btnShuffle.classList.add('text-primary', 'relative');
            elements.btnShuffle.classList.remove('text-gray-600');
        } else {
            elements.btnShuffle.classList.remove('text-primary', 'relative');
            elements.btnShuffle.classList.add('text-gray-600');
        }
    }
    if (elements.btnRepeat) {
        const iconNormal = elements.btnRepeat.querySelector('.ri-repeat-2-line');
        const iconOne = elements.btnRepeat.querySelector('.ri-repeat-one-line');
        
        elements.btnRepeat.classList.remove('text-primary', 'text-gray-600');
        if (repeatMode === 'off') {
            elements.btnRepeat.classList.add('text-gray-600');
            iconNormal?.classList.remove('hidden');
            iconOne?.classList.add('hidden');
        } else {
            elements.btnRepeat.classList.add('text-primary');
            if (repeatMode === 'one') {
                iconNormal?.classList.add('hidden');
                iconOne?.classList.remove('hidden');
            } else {
                iconNormal?.classList.remove('hidden');
                iconOne?.classList.add('hidden');
            }
        }
    }
}

export function showLoginQR(url) {
    if(elements.qrContainer && typeof QRCode !== 'undefined') {
        elements.qrContainer.innerHTML = "";
        new QRCode(elements.qrContainer, { 
            text: url, 
            width: 256, 
            height: 256, 
            colorDark: "#000000", 
            colorLight: "#ffffff", 
            correctLevel: QRCode.CorrectLevel.M 
        });
        
        // Force responsive scaling on generated canvas/image
        const qrEl = elements.qrContainer.querySelector('img') || elements.qrContainer.querySelector('canvas');
        if (qrEl) {
            qrEl.style.width = '100%';
            qrEl.style.height = '100%';
            qrEl.style.maxWidth = '100%';
            qrEl.style.maxHeight = '100%';
            qrEl.style.objectFit = 'contain';
            qrEl.style.display = 'block';
        }

    }
    setTelegramLinks();
}

// Every "open Telegram" link must carry the Hub token, or the bot can't tell which player to connect
export function setTelegramLinks() {
    if (!state.sessionToken) return;
    const url = `https://t.me/${window.BOT_USERNAME || 'LyrazBot'}?start=session_${state.sessionToken}`;
    document.querySelectorAll('[data-hub-telegram]').forEach(a => { a.href = url; });
}

export function unlockInterface(admin) {
    setTelegramLinks();
    elements.loginOverlay.style.opacity = '0';
    setTimeout(() => { elements.loginOverlay.style.display = 'none'; }, 700);
    elements.mainPlayer.classList.remove('opacity-0', 'scale-95');
    
    const hubName = admin.device_display_name || admin.name;
    if (elements.adminName) elements.adminName.innerText = hubName;
    const header = document.getElementById('hub-display-name');
    if (header) header.innerText = hubName;
    if(elements.adminBadge) elements.adminBadge.classList.remove('hidden');
    
    if (elements.cornerQr) {
        elements.cornerQr.classList.remove('hidden');
        setTimeout(() => { elements.cornerQr.classList.remove('opacity-0', 'translate-y-10'); }, 1000);
        if(elements.miniQr && typeof QRCode !== 'undefined') {
            elements.miniQr.innerHTML = "";
            new QRCode(elements.miniQr, { text: `${window.location.origin}/connect/${state.sessionToken}`, width: 100, height: 100, colorDark: "#000", colorLight: "#fff", correctLevel: QRCode.CorrectLevel.L });
        }
    }
}

function formatTime(s) { 
    if(!s || isNaN(s)) return "0:00"; 
    const m = Math.floor(s / 60); 
    const sc = Math.floor(s % 60); 
    return `${m}:${sc < 10 ? '0' : ''}${sc}`; 
}

// ==========================================
// 🎧 Listener view: the Hub owner controls the music, this device only its own sound
// ==========================================

export function setMode(mode) {
    document.querySelectorAll('[data-mode]').forEach(el => el.classList.toggle('hidden', el.dataset.mode !== mode));
    document.body.dataset.playback = mode;
}

export const songsWaiting = (count) => `${count} song${count === 1 ? '' : 's'} waiting`;

export function clearPlayerInfo(waiting = 0) {
    elements.title.innerText = 'Ready to Play';
    elements.artist.innerText = waiting ? songsWaiting(waiting) : 'No songs yet';
    elements.trackAdder?.classList.add('hidden');
    if (elements.trackAdder) elements.trackAdder.style.display = 'none';
    elements.cover.src = '/cover/default';
    elements.progressFill.style.width = '0%';
    elements.currTime.innerText = '0:00';
    elements.totalTime.innerText = '--:--';
    document.getElementById('empty-hint')?.classList.toggle('hidden', waiting > 0);
}

let shownStatus = '';
export function showListening({ status, host, joined, pausedHere, waiting }) {
    const key = [status, host, joined, pausedHere, waiting].join('|');
    if (key === shownStatus) return;
    shownStatus = key;

    const who = host || 'The host';
    const listening = joined && !pausedHere;
    let text = `Live · ${who} controls the music`;
    if (pausedHere) text = 'Paused on this device only';
    else if (status === 'paused') text = `${who} paused the music`;
    else if (status === 'stop') text = waiting && !joined ? 'Press Listen to start the music' : 'Waiting for the next song';
    else if (!joined) text = 'Live · sound is off on this device';
    document.getElementById('listen-status').textContent = text;
    document.getElementById('listen-dot').classList.toggle('bg-primary', listening && status === 'playing');
    document.getElementById('listen-dot').classList.toggle('bg-gray-500', !(listening && status === 'playing'));

    const button = document.getElementById('listen-btn');
    // Nothing plays, so there is nothing to pause (hidden in place: the layout stays still)
    button.classList.toggle('invisible', listening && status !== 'playing');
    const live = joined && pausedHere;
    button.querySelector('span').textContent = listening ? 'Pause for me' : live ? 'Back to live' : 'Listen';
    button.querySelector('i').className = `${listening ? 'ri-pause-fill' : 'ri-play-fill'} text-2xl`;
    button.classList.toggle('bg-primary', !listening);
    button.classList.toggle('text-black', !listening);
    button.classList.toggle('bg-white/10', listening);
    button.classList.toggle('text-white', listening);
}

let noticeTimer = null;
export function notify(text) {
    const box = document.getElementById('notice');
    box.textContent = text;
    box.classList.remove('opacity-0');
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => box.classList.add('opacity-0'), 5000);
}

export function showVolume(value, muted) {
    document.getElementById('my-volume').value = muted ? 0 : value;
    document.getElementById('mute-btn').querySelector('i').className =
        `${muted || value === 0 ? 'ri-volume-mute-line' : 'ri-volume-up-line'} text-xl`;
    document.getElementById('mute-btn').setAttribute('aria-label', muted ? 'Unmute' : 'Mute');
}
