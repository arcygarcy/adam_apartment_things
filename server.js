const express = require('express');
const fs = require('fs');
const os = require('os');
const path = require('path');
const app = express();
const port = 3000;

const COUNTER_FILE = path.join(__dirname, 'order_counter.json');

// Helper to load persistent order counter from disk
function loadOrderCounter() {
    try {
        if (fs.existsSync(COUNTER_FILE)) {
            const data = fs.readFileSync(COUNTER_FILE, 'utf8');
            const parsed = JSON.parse(data);
            if (typeof parsed.orderCounter === 'number' && parsed.orderCounter > 0) {
                return parsed.orderCounter;
            }
        }
    } catch (err) {
        console.error("Error reading order_counter.json:", err);
    }
    return 10;
}

// Helper to save persistent order counter to disk
function saveOrderCounter(count) {
    try {
        fs.writeFileSync(COUNTER_FILE, JSON.stringify({ orderCounter: count, updatedAt: new Date().toISOString() }, null, 2));
    } catch (err) {
        console.error("Error writing order_counter.json:", err);
    }
}

let orderCounter = loadOrderCounter();
console.log(`[Order System] Persistent order counter initialized at Order #${orderCounter}`);

// Block direct HTTP access to private listener configs, keys, and state files on LAN
app.use((req, res, next) => {
    const p = (req.path || '').toLowerCase();
    if (
        p.startsWith('/litter/listener') ||
        p.startsWith('/lights/listener') ||
        p === '/firebase-config.json' ||
        p.endsWith('.pem')
    ) {
        return res.status(403).json({ error: 'Forbidden' });
    }
    next();
});

// Serve static monorepo files (Root hub, /printer/, /lights/, /litter/)
app.use(express.static(__dirname));

// --- Litter-Robot 4 Loopback IPC & Cloud State Cache ---
const LITTER_IPC_BASE = 'http://127.0.0.1:3005';
let cachedLitterState = null;
let lastLitterCloudHash = null;
let lastLitterCloudWriteMs = 0;
let pushLitterStateToCloud = async () => {};

function computeLitterMeaningfulHash(state) {
    if (!state || typeof state !== 'object') return '';
    const robotCopy = Object.assign({}, state.robot || {});
    delete robotCopy.updatedAt;
    const copy = Object.assign({}, state, { syncedAt: '', robot: robotCopy });
    return JSON.stringify(copy);
}

async function fetchLitterDaemonState() {
    const res = await fetch(`${LITTER_IPC_BASE}/state`, { signal: AbortSignal.timeout(4000) });
    if (!res.ok) throw new Error(`Litter IPC status ${res.status}`);
    const data = await res.json();
    cachedLitterState = data;
    return data;
}

async function forwardLitterCommand(cmdBody) {
    const res = await fetch(`${LITTER_IPC_BASE}/cmd`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(cmdBody),
        signal: AbortSignal.timeout(15000)
    });
    const data = await res.json();
    try {
        const fresh = await fetchLitterDaemonState();
        await pushLitterStateToCloud(fresh, true);
    } catch (e) {}
    return { ok: res.ok, status: res.status, data };
}

// Loopback-only endpoint called by litter/listener/listener.py whenever state changes
app.post('/internal/litter-sync', express.json({ limit: '512kb' }), async (req, res) => {
    const remote = req.ip || req.socket?.remoteAddress || '';
    if (remote !== '127.0.0.1' && remote !== '::1' && remote !== '::ffff:127.0.0.1') {
        return res.status(403).json({ error: 'Loopback only' });
    }
    if (req.body && typeof req.body === 'object') {
        cachedLitterState = req.body;
        pushLitterStateToCloud(cachedLitterState, false).catch(() => {});
    }
    res.json({ ok: true });
});

app.get('/api/litter/state', async (req, res) => {
    try {
        const fresh = await fetchLitterDaemonState();
        return res.json(fresh);
    } catch (err) {
        if (cachedLitterState) {
            return res.json(cachedLitterState);
        }
        return res.json({
            setupRequired: true,
            connected: false,
            robot: {
                name: 'Litter-Robot 4',
                isOnline: false,
                statusCode: 'STARTING',
                statusText: 'Litter Listener Starting...'
            },
            cats: [],
            visits: [],
            activeAlerts: [],
            subscriberCount: 0,
            subscriberHashes: []
        });
    }
});

app.post('/api/litter/cmd', express.json({ limit: '128kb' }), async (req, res) => {
    try {
        const { status, data } = await forwardLitterCommand(req.body || {});
        res.status(status).json(data);
    } catch (err) {
        res.status(503).json({ success: false, error: 'Litter listener unavailable: ' + err.message });
    }
});

app.get('/order-info', (req, res) => {
    res.json({ orderCounter });
});

// Shared execution engine for both HTTP POST and Firebase Cloud Queue
async function executePrintJob(rawImageData) {
    console.log(`Received Order #${orderCounter}: ${rawImageData.length} image bytes`);
    
    // Construct ESC/POS Header (Initialize) and Footer (Feeds, Cut, Reset)
    const initCmd = Buffer.from([0x1B, 0x40]); // Init
    const cutCmd = Buffer.from([
        0x0A, 0x0A, 0x0A, 0x0A, // Extra feeds
        0x1D, 0x56, 0x41, 0x00, // Cut paper
        0x1B, 0x40              // Reset printer state (ESC @) to clear buffer and restore default state
    ]);
    
    // Combine init + raw image + cut
    const finalPrintData = Buffer.concat([initCmd, rawImageData, cutCmd]);
    
    const printedOrder = orderCounter;
    
    const linuxPrinterPath = '/dev/usb/lp0';
    if (fs.existsSync(linuxPrinterPath)) {
        let fd = null;
        try {
            fd = fs.openSync(linuxPrinterPath, 'w');
            const CHUNK_SIZE = 2048;
            for (let offset = 0; offset < finalPrintData.length; offset += CHUNK_SIZE) {
                const chunk = finalPrintData.slice(offset, offset + CHUNK_SIZE);
                fs.writeSync(fd, chunk);
                const stop = Date.now() + 15;
                while (Date.now() < stop) {}
            }
            orderCounter++;
            saveOrderCounter(orderCounter);
            console.log(`✓ [Printer] Order #${printedOrder} printed successfully via /dev/usb/lp0!`);
            return { success: true, message: `Order #${printedOrder} Printed!`, nextOrder: orderCounter };
        } catch (linuxError) {
            console.error('Linux lp0 write error:', linuxError);
        } finally {
            if (fd !== null) {
                try { fs.closeSync(fd); } catch (e) {}
            }
        }
    }

    try {
        await printViaUsb(finalPrintData);
        orderCounter++;
        saveOrderCounter(orderCounter);
        return { success: true, message: `Order #${printedOrder} Printed!`, nextOrder: orderCounter };
    } catch (error) {
        console.error('WebUSB print failed:', error);
        throw error;
    }
}

// Accept raw binary data for printing (ESC/POS payload generated by the frontend)
app.post('/print', express.raw({ type: 'application/octet-stream', limit: '10mb' }), async (req, res) => {
    try {
        const result = await executePrintJob(req.body);
        res.status(200).send(result);
    } catch (error) {
        res.status(500).send({ success: false, message: 'Print failed: ' + error.message });
    }
});

function loadFirebaseWebConfig() {
    const webConfigPath = path.join(__dirname, 'firebase-config.json');
    if (fs.existsSync(webConfigPath)) {
        return JSON.parse(fs.readFileSync(webConfigPath, 'utf8'));
    }
    // Fallback: parse public web config from printer/firebase-config.js if present
    const printerCfgPath = path.join(__dirname, 'printer', 'firebase-config.js');
    if (fs.existsSync(printerCfgPath)) {
        const src = fs.readFileSync(printerCfgPath, 'utf8');
        const match = src.match(/const\s+firebaseConfig\s*=\s*(\{[\s\S]*?\});/);
        if (match) {
            const keys = ['apiKey', 'authDomain', 'projectId', 'storageBucket', 'messagingSenderId', 'appId'];
            const parsed = {};
            for (const k of keys) {
                const m = match[1].match(new RegExp(`${k}\\s*:\\s*["']([^"']+)["']`));
                if (m) parsed[k] = m[1];
            }
            if (parsed.apiKey && parsed.apiKey !== 'YOUR_API_KEY' && parsed.projectId) {
                return parsed;
            }
        }
    }
    return null;
}

// Optional Firebase Cloud Queue Listener for GitHub Pages mode
function initFirebaseSubscriber() {
    let cfg = null;
    try {
        cfg = loadFirebaseWebConfig();
    } catch (err) {
        console.error("Error reading Firebase config:", err.message);
    }
    if (!cfg) {
        console.log("ℹ Firebase subscriber not active (no Firebase config found). Running in local HTTP mode.");
        return;
    }

    try {
        const { initializeApp } = require('firebase/app');
        const { getFirestore, collection, query, where, getDocs, onSnapshot, deleteDoc, doc, setDoc } = require('firebase/firestore');
        const fbApp = initializeApp(cfg);
        const db = getFirestore(fbApp);

        console.log("✓ [Firebase] Modular SDK initialized for Raspberry Pi subscriber!");
        console.log("⚡ [Cloud Queue] Subscribed to Firestore collection 'print_jobs'...");

        let isProcessing = false;

        const processPendingJobs = async (incomingSnap = null) => {
            if (isProcessing) return;
            isProcessing = true;
            try {
                const snap = incomingSnap || await getDocs(query(collection(db, 'print_jobs'), where('status', '==', 'pending')));
                if (snap && !snap.empty) {
                    for (const d of snap.docs) {
                        const data = d.data();
                        if (!data || !data.payload) continue;

                        console.log(`[Cloud Queue] Processing Order #${data.orderNumber || '?'} (Doc ID: ${d.id})`);
                        const rawImageData = Buffer.from(data.payload, 'base64');
                        
                        try {
                            const result = await executePrintJob(rawImageData);
                            try {
                                await setDoc(doc(db, 'order_counter', 'main'), { orderCounter: result.nextOrder, updatedAt: new Date().toISOString() });
                            } catch (counterErr) {}
                            
                            await deleteDoc(doc(db, 'print_jobs', d.id));
                            console.log(`✓ [Cloud Queue] Job ${d.id} printed & removed from queue!`);
                        } catch (err) {
                            console.error(`[Cloud Queue] Job ${d.id} print error:`, err.message);
                        }
                    }
                }
            } catch (e) {
                console.error("[Cloud Queue] Worker error:", e.message);
            } finally {
                isProcessing = false;
            }
        };

        // Realtime snapshot listener
        onSnapshot(query(collection(db, 'print_jobs'), where('status', '==', 'pending')), async (snap) => {
            if (snap && !snap.empty) {
                await processPendingJobs(snap);
            }
        }, (err) => {
            console.error("Firestore onSnapshot warning:", err.message);
        });

        // 60-second fallback poll loop (onSnapshot handles realtime jobs immediately)
        setInterval(() => processPendingJobs(), 60000);
        processPendingJobs();

        // --- Litter-Robot 4 Firestore Sync & Cloud Command Queue ---
        pushLitterStateToCloud = async (stateObj, force = false) => {
            if (!stateObj) return;
            const nowMs = Date.now();
            const curHash = computeLitterMeaningfulHash(stateObj);
            if (!force && curHash === lastLitterCloudHash && (nowMs - lastLitterCloudWriteMs) < 900000) {
                return;
            }
            try {
                await setDoc(doc(db, 'litter_state', 'main'), stateObj);
                lastLitterCloudHash = curHash;
                lastLitterCloudWriteMs = nowMs;
            } catch (err) {
                console.error("[Litter Cloud Sync] Firestore write notice:", err.message);
            }
        };

        let isProcessingLitterJobs = false;
        const processLitterJobs = async (incomingSnap = null) => {
            if (isProcessingLitterJobs) return;
            isProcessingLitterJobs = true;
            try {
                const snap = incomingSnap || await getDocs(query(collection(db, 'litter_jobs'), where('status', '==', 'pending')));
                if (snap && !snap.empty) {
                    for (const d of snap.docs) {
                        const raw = d.data() || {};
                        const cmdPayload = Object.assign({}, raw);
                        delete cmdPayload.status;
                        delete cmdPayload.createdAt;
                        try {
                            console.log(`[Litter Cloud Queue] Executing action '${cmdPayload.action}' (Doc ID: ${d.id})`);
                            await forwardLitterCommand(cmdPayload);
                        } catch (cmdErr) {
                            console.error(`[Litter Cloud Queue] Command error (${d.id}):`, cmdErr.message);
                        } finally {
                            try {
                                await deleteDoc(doc(db, 'litter_jobs', d.id));
                            } catch (delErr) {}
                        }
                    }
                }
            } catch (e) {
                console.error("[Litter Cloud Queue] Worker notice:", e.message);
            } finally {
                isProcessingLitterJobs = false;
            }
        };

        onSnapshot(query(collection(db, 'litter_jobs'), where('status', '==', 'pending')), async (snap) => {
            if (snap && !snap.empty) {
                await processLitterJobs(snap);
            }
        }, (err) => {
            console.error("Firestore litter_jobs onSnapshot warning:", err.message);
        });

        setInterval(() => processLitterJobs(), 60000);
        processLitterJobs();

        // Initial pull from litter daemon if already running
        setTimeout(async () => {
            try {
                const initial = await fetchLitterDaemonState();
                await pushLitterStateToCloud(initial, true);
            } catch (e) {}
        }, 3000);

    } catch (e) {
        console.error("Failed to initialize firebase SDK:", e.message);
    }
}

initFirebaseSubscriber();

const { WebUSB } = require('usb');
const customWebUSB = new WebUSB({ allowAllDevices: true });

async function printViaUsb(data) {
    const devices = await customWebUSB.getDevices();
    let printer = null;

    for (const d of devices) {
        if (d.vendorId === 0x1FC9 && d.productId === 0x2016) {
            printer = d;
            break;
        }
    }

    if (!printer && devices.length > 0) {
        for (const d of devices) {
            if (d.configuration && d.configuration.interfaces) {
                const hasPrinterInterface = d.configuration.interfaces.some(i => 
                    i.alternate && i.alternate.interfaceClass === 7
                );
                if (hasPrinterInterface) {
                    printer = d;
                    break;
                }
            }
        }
        if (!printer) printer = devices[0];
    }

    if (!printer) {
        throw new Error('Could not find USB printer');
    }

    await printer.open();
    
    if (printer.configuration === null) {
        await printer.selectConfiguration(1);
    }
    
    await printer.claimInterface(0);
    
    const endpoints = printer.configuration.interfaces[0].alternate.endpoints;
    const outEndpoint = endpoints.find(e => e.direction === 'out');
    
    if (!outEndpoint) {
        throw new Error('No OUT endpoint found on printer');
    }

    const CHUNK_SIZE = 2048;
    const CHUNK_DELAY_MS = 20;

    for (let offset = 0; offset < data.length; offset += CHUNK_SIZE) {
        const chunk = data.slice(offset, offset + CHUNK_SIZE);
        await printer.transferOut(outEndpoint.endpointNumber, chunk);
        if (offset + CHUNK_SIZE < data.length) {
            await new Promise(resolve => setTimeout(resolve, CHUNK_DELAY_MS));
        }
    }
    console.log("Successfully sent to USB printer in chunked transfers!");
    
    try {
        await printer.releaseInterface(0);
    } catch (e) {}
    await printer.close();
}

function getLocalIp() {
    const interfaces = os.networkInterfaces();
    for (const name of Object.keys(interfaces)) {
        for (const iface of interfaces[name]) {
            if (iface.family === 'IPv4' && !iface.internal) {
                return iface.address;
            }
        }
    }
    return '127.0.0.1';
}

app.listen(port, '0.0.0.0', () => {
    const ip = getLocalIp();
    console.log('====================================');
    console.log(" Adam's Apartment Hub & Print Server is Running!");
    console.log('====================================');
    console.log(`Open on this PC to test: http://localhost:${port}`);
    console.log(`On your Phone (WiFi): http://${ip}:${port}`);
    console.log('====================================');
});
