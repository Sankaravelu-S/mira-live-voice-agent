// live-dj — minimal test client (Phase 1).
// The polished UI is aniradio's Next.js room (next step). This is enough to RUN the de-risk:
// talk to Mira, hear her back, interrupt her, and ask her to play music.

const $ = (id) => document.getElementById(id);
const orb = $("orb"), statusEl = $("status"), nowEl = $("nowplaying"), txEl = $("transcript");
const timerEl = $("timer") || (() => {
  const d = document.createElement("div");
  d.id = "timer"; d.className = "timer";
  nowEl.after(d);                                    // right under "now playing"
  return d;
})();                                        // STEP 5a
// STEP 5b: the action-log panel. Use #actionlog from index.html, or build the panel
// if this page doesn't have one (same lesson as #timer: never crash on a stale page).
const actEl = $("actionlog") || (() => {
  const box = document.createElement("div"); box.className = "actions";
  box.innerHTML = '<div class="actions-title">action log</div><div id="actionlog"></div>';
  document.body.appendChild(box);
  return $("actionlog");
})();
// STEP 5c: the "quiet until ..." line, right under the sleep-timer line. Built here, so
// index.html needs no change; it reuses the .timer style.
const quietEl = $("quiet") || (() => {
  const d = document.createElement("div");
  d.id = "quiet"; d.className = "timer";
  timerEl.after(d);
  return d;
})();
const music = $("music");

const JITTER_BUFFER_SEC = 0.06; // small lookahead to absorb network jitter
let ws, audioCtx, workletNode, micStream;
let nextStart = 0;
let activeSources = [];
let speaking = false;
let duckTimer = null;
let tracks = [];
let queue = [];
let qi = 0;

function setOrb(state) { orb.className = "orb " + state; }       // idle | listening | thinking | speaking
function setStatus(t) { statusEl.textContent = t; }

let currentLine = null;   // the line we're still appending to
let currentRole = null;   // who it belongs to: "user" or "mira"

function addLine(role, text) {
  if (currentLine && currentRole === role) {
    currentLine.textContent += text;            // same speaker → keep building the same line
  } else {
    currentLine = document.createElement("div"); // speaker changed → start a new line
    currentLine.className = "line " + role;
    currentLine.textContent = (role === "mira" ? "mira  " : "you  ") + text.trimStart();
    txEl.appendChild(currentLine);
    currentRole = role;
  }
  txEl.scrollTop = txEl.scrollHeight;
}

function endLine() { currentLine = null; currentRole = null; }

// ---------- music player (driven by Mira's tool calls) ----------
async function loadTracks() {
  try { tracks = await (await fetch("/assets/tracks.json")).json(); } catch { tracks = []; }
}
function playAt(i) {                                   // play queue[i] and show it
  const t = queue[i];
  if (!t) return;
  qi = i;
  music.src = "/assets/" + t.file;
  music.play().catch(() => { });
  setNow(t);
}
function startQueue(list, start = 0) {                 // queue = list, starting at `start`
  queue = list.length ? list : tracks;
  if (!queue.length) return;
  if (fading) cancelSleepTimer();                      // STEP 5a: new music during a fade → stop fading
  music.volume = 1;
  playAt(Math.min(Math.max(start, 0), queue.length - 1));
}
function nextTrack() {
  if (!queue.length) { startQueue(tracks); return; }   // skip before anything played → start
  playAt((qi + 1) % queue.length);
}
function setNow(t) { nowEl.textContent = t ? `now playing · ${t.title} — ${t.artist || ""}` : ""; }
function handlePlay(cmd) {
  if (cmd.action === "playlist") startQueue(tracks);
  else if (cmd.action === "track") {
    // The server sends the exact title it matched; keep the whole catalogue as the
    // queue and START at that track, so "skip" moves on instead of restarting it.
    const v = (cmd.value || "").toLowerCase();
    const i = tracks.findIndex((x) => x.title.toLowerCase() === v);
    startQueue(tracks, i >= 0 ? i : 0);
  }
  else if (cmd.action === "skip") nextTrack();
  else if (cmd.action === "pause") { music.paused ? music.play().catch(() => { }) : music.pause(); }
  else if (cmd.action === "sleep_timer") setSleepTimer(Number(cmd.value));   // STEP 5a
  else if (cmd.action === "stop") stopMusic();                               // STEP 5c
}
// Track finished → next one. Only fires if `loop` is removed from <audio> in index.html.
music.addEventListener("ended", nextTrack);

function duck() {                                                          // music down while Mira talks
  if (fading) return;                                  // STEP 5a: don't fight the fade-out
  if (duckTimer) { clearTimeout(duckTimer); duckTimer = null; }
  music.volume = 0.12;
}
function unduck() {                                                        // restore music after Mira finishes
  if (fading) return;
  if (duckTimer) clearTimeout(duckTimer);
  duckTimer = setTimeout(() => {
    duckTimer = null;
    if (!speaking && !fading) music.volume = 1;
  }, 250);
}

// ---------- STEP 5a: sleep timer ----------
let sleepTimeout = null, fadeInterval = null, fading = false;
function cancelSleepTimer() {
  clearTimeout(sleepTimeout); clearInterval(fadeInterval);
  sleepTimeout = fadeInterval = null; fading = false;
  timerEl.textContent = "";
}
function setSleepTimer(minutes) {
  if (!(minutes > 0)) return;                          // ignore 0, negative or not a number
  cancelSleepTimer();                                  // a new timer replaces the old one
  timerEl.textContent = `sleep timer · music fades out in ${minutes} min`;
  sleepTimeout = setTimeout(fadeOut, minutes * 60 * 1000);
}
function fadeOut() {
  sleepTimeout = null; fading = true;
  if (duckTimer) { clearTimeout(duckTimer); duckTimer = null; }  // a pending duck would jump back to 1
  timerEl.textContent = "sleep timer · fading out…";
  fadeInterval = setInterval(() => {                   // ~5 s: 0.05 every 250 ms
    music.volume = Math.max(0, music.volume - 0.05);
    if (music.volume <= 0) {
      clearInterval(fadeInterval); fadeInterval = null; fading = false;
      music.pause();
      music.volume = 1;                                // paused now; the next play is at normal volume
      timerEl.textContent = "sleep timer · faded out. goodnight";
    }
  }, 250);
}

// ---------- STEP 5c: quiet mode (the SERVER decides; the browser only obeys and shows it) ----------
function stopMusic() {                                 // a real stop: never resumes, unlike "pause"
  if (fading) cancelSleepTimer();
  music.pause();
  music.volume = 1;
}
let quietTimeout = null;
function showQuiet(m) {                                // {"type":"quiet","minutes":60,"until":"05:58 PM"}
  clearTimeout(quietTimeout); quietTimeout = null;
  const minutes = Number(m.minutes) || 0;
  if (minutes > 0) {
    quietEl.textContent = `quiet mode · no music until ${m.until || minutes + " min"}`;
    // the server's quiet mode simply expires; clear our line around the same time
    quietTimeout = setTimeout(() => { quietEl.textContent = ""; }, minutes * 60 * 1000);
  } else {
    quietEl.textContent = "";                          // minutes 0 = cleared
  }
}

// ---------- STEP 5b: action log (every tool call passes the policy gate) ----------
function addAction(m) {
  const div = document.createElement("div");
  div.className = "act " + (m.status || "");
  const args = Object.entries(m.args || {}).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join(", ");
  const call = document.createElement("div");
  call.textContent = `▸ ${m.tool}(${args})`;
  const verdict = document.createElement("span");
  verdict.className = "verdict";
  verdict.textContent =
    m.status === "blocked" ? `⛔ blocked · ${m.reason || ""}` :     // used from 5c
      m.status === "rewritten" ? `✎ rewritten · ${m.reason || ""}` :  // used from 5d
        "✓ allowed";
  div.appendChild(call); div.appendChild(verdict);
  actEl.appendChild(div); actEl.scrollTop = actEl.scrollHeight;
}

// ---------- voice playback (24k PCM from the server) ----------
function playVoice(buf) {
  if (audioCtx.state === "suspended") audioCtx.resume().catch(() => { });
  const int16 = new Int16Array(buf);
  const f32 = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) f32[i] = int16[i] / 0x8000;
  const ab = audioCtx.createBuffer(1, f32.length, 24000);
  ab.getChannelData(0).set(f32);
  const src = audioCtx.createBufferSource();
  src.buffer = ab; src.connect(audioCtx.destination);
  const now = audioCtx.currentTime;
  if (nextStart < now) nextStart = now + JITTER_BUFFER_SEC;
  src.start(nextStart); nextStart += ab.duration;
  activeSources.push(src);
  src.onended = () => {
    activeSources = activeSources.filter((s) => s !== src);
    if (!activeSources.length) { speaking = false; setOrb("listening"); unduck(); }
  };
  speaking = true; setOrb("speaking"); duck();
}
function stopVoice() {                                                     // barge-in (driven by server "interrupted")
  activeSources.forEach((s) => { try { s.stop(); } catch { } });
  activeSources = []; nextStart = 0; speaking = false; setOrb("listening"); unduck();
}

// ---------- the live socket ----------
function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => { setStatus("listening…"); setOrb("listening"); };
  ws.onclose = () => { setStatus("the line dropped — tap to reconnect"); setOrb("idle"); };
  ws.onmessage = (evt) => {
    if (typeof evt.data !== "string") { playVoice(evt.data); return; }     // binary = voice
    const m = JSON.parse(evt.data);
    if (m.type === "transcript") { if (m.role === "user") setOrb("thinking"); addLine(m.role, m.text); }
    else if (m.type === "play") handlePlay(m);
    else if (m.type === "action") addAction(m);                            // STEP 5b
    else if (m.type === "quiet") showQuiet(m);                             // STEP 5c
    else if (m.type === "interrupted") { stopVoice(); endLine(); }
    else if (m.type === "turn_complete") endLine();
    else if (m.type === "error") { setStatus("error: " + m.message); console.error(m.message); }
  };
}

async function startMic() {
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  await audioCtx.audioWorklet.addModule("/pcm-processor.js");
  micStream = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  const source = audioCtx.createMediaStreamSource(micStream);
  workletNode = new AudioWorkletNode(audioCtx, "pcm-processor");
  workletNode.port.onmessage = (e) => {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(e.data.pcm);       // 16k PCM up
    // Client-side BARGE_RMS kill-switch removed so speaker/room noise never cuts off
    // Mira's playback locally; server-side `interrupted` event handles real barge-in.
  };
  source.connect(workletNode);
  workletNode.connect(audioCtx.destination);                              // keeps the graph alive (silent)
}

async function go() {
  $("talk").disabled = true;
  setStatus("waking mira up…"); setOrb("thinking");
  await loadTracks();
  await startMic();
  connect();
  $("talk").textContent = "● live";
}
$("talk").addEventListener("click", go);