const CACHE_NAME = 'svet-v12';
const notified = new Set();

// Поправка часов устройства к точному времени (если часы врут, уведомления не сработают)
let TIME_OFFSET = 0;

// Части времени Киева через Intl (не зависят от часового пояса устройства)
const KYIV_FMT = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Europe/Kiev', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
});

function kyivDate(base) {
    let p = {};
    KYIV_FMT.formatToParts(base || new Date(Date.now() + TIME_OFFSET)).forEach(x => { p[x.type] = x.value; });
    return new Date(
        parseInt(p.year), parseInt(p.month) - 1, parseInt(p.day),
        parseInt(p.hour) % 24, parseInt(p.minute), parseInt(p.second)
    );
}

async function syncTime() {
    try {
        const t0 = Date.now();
        const r = await fetch('https://timeapi.io/api/Time/current/zone?timeZone=Europe/Kiev&t=' + t0, {cache: 'no-store'});
        const t1 = Date.now();
        const d = r.headers.get('date');
        if (r.ok && d) { TIME_OFFSET = Date.parse(d) - Math.round((t0 + t1) / 2); return; }
    } catch (e) {}
    try {
        const r = await fetch('./time?t=' + Date.now(), {cache: 'no-store'});
        if (r.ok) {
            const j = await r.json();
            if (j && j.ts) TIME_OFFSET = j.ts * 1000 - Date.now();
        }
    } catch (e) {}
}

self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(clients.claim()));
self.addEventListener('message', (e) => {
    if (e.data && typeof e.data.timeOffset === 'number') TIME_OFFSET = e.data.timeOffset;
});

async function checkSchedules() {
    try {
        // Добавляем случайное число, чтобы браузер не подсовывал старый файл
        const response = await fetch('data.json?v=' + Date.now());
        const data = await response.json();
        
        const now = new Date(Date.now() + TIME_OFFSET);
        const kiev = kyivDate(now);
        const curMin = kiev.getHours() * 60 + kiev.getMinutes();
        const day = kiev.getDate();

        for (const [group, sched] of Object.entries(data)) {
            const intervals = sched.match(/\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}/g) || [];
            
            intervals.forEach(range => {
                const [sStr, eStr] = range.split('-');
                const s = parseMin(sStr);
                const e = parseMin(eStr) || 1440;

                const offKey = `off-${group}-${s}-${day}`;
                const onKey = `on-${group}-${e}-${day}`;

                // Проверка за 15 минут
                if (s - curMin === 15 && !notified.has(offKey)) {
                    sendNotify(`⚠️ Группа ${group}`, `Выключат через 15 мин (${sStr.trim()})`);
                    notified.add(offKey);
                }
                if (e - curMin === 15 && !notified.has(onKey)) {
                    sendNotify(`💡 Группа ${group}`, `Включат через 15 мин (${eStr.trim()})`);
                    notified.add(onKey);
                }
            });
        }
    } catch (err) {}
}

function parseMin(t) {
    const p = t.trim().split(':');
    return parseInt(p[0]) * 60 + parseInt(p[1]);
}

function sendNotify(title, msg) {
    self.registration.showNotification(title, {
        body: msg,
        icon: 'https://cdn-icons-png.flaticon.com/512/2988/2988014.png',
        badge: 'https://cdn-icons-png.flaticon.com/512/2988/2988014.png',
        tag: 'svet-alert',
        renotify: true,
        requireInteraction: true
    });
}

// Проверка трижды в минуту для надежности
setInterval(checkSchedules, 20000);
