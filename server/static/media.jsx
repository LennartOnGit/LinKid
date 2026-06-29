/* media.jsx — SVG icons, media tile/carousel, call panes, lightbox, reactions. */

import { DEFAULT_QUICK_REACTIONS } from './helpers.jsx';

const I = {
  mic: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><rect x="9" y="2.5" width="6" height="12" rx="3" fill={c}/><path d="M5.5 11a6.5 6.5 0 0013 0M12 17.5V21M8.5 21h7" stroke={c} strokeWidth="1.8" strokeLinecap="round"/></svg>),
  micOff: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><rect x="9" y="2.5" width="6" height="12" rx="3" fill={c}/><path d="M5.5 11a6.5 6.5 0 0013 0M12 17.5V21M8.5 21h7" stroke={c} strokeWidth="1.8" strokeLinecap="round"/><path d="M3 3l18 18" stroke={c} strokeWidth="1.9" strokeLinecap="round"/></svg>),
  cam: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><rect x="2.5" y="6" width="12.5" height="12" rx="2.6" fill={c}/><path d="M15 10.5l5.5-3v9L15 13.5z" fill={c}/></svg>),
  camOff: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><rect x="2.5" y="6" width="12.5" height="12" rx="2.6" fill={c}/><path d="M15 10.5l5.5-3v9L15 13.5z" fill={c}/><path d="M3 3l18 18" stroke={c} strokeWidth="1.9" strokeLinecap="round"/></svg>),
  phone: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><path d="M6.6 10.8a13 13 0 006.6 6.6l2.2-2.2a1 1 0 011-.24 11 11 0 003.5.56 1 1 0 011 1V20a1 1 0 01-1 1A17 17 0 013 4a1 1 0 011-1h3.5a1 1 0 011 1 11 11 0 00.56 3.5 1 1 0 01-.24 1z" fill={c}/></svg>),
  phoneDown: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><path d="M12 9c-2.4 0-4.7.4-6.8 1.2-.7.3-1.2 1-1.2 1.7v2.3a1 1 0 001 1c.9 0 1.7-.7 1.9-1.5l.4-1.6a13 13 0 019.4 0l.4 1.6c.2.8 1 1.5 1.9 1.5a1 1 0 001-1v-2.3c0-.8-.5-1.4-1.2-1.7C16.7 9.4 14.4 9 12 9z" fill={c} transform="rotate(135 12 12)"/></svg>),
  send: (s = 18, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill={c}><path d="M3 11l18-8-8 18-2.5-7L3 11z"/></svg>),
  play: (s = 16, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill={c}><path d="M7 4l13 8-13 8z"/></svg>),
  photo: (s = 20, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill="none"><path d="M4 8h3l1.3-2.2h7.4L17 8h3a1 1 0 011 1v9a1 1 0 01-1 1H4a1 1 0 01-1-1V9a1 1 0 011-1z" stroke={c} strokeWidth="1.7" strokeLinejoin="round"/><circle cx="12" cy="13" r="3.2" stroke={c} strokeWidth="1.7"/></svg>),
  stop: (s = 18, c = '#fff') => (<svg width={s} height={s} viewBox="0 0 24 24" fill={c}><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>),
};


// Stable color palette keyed deterministically by media id.
const TONE_PALETTE = [
  ['#5b6b8c', '#39435a'],
  ['#6e5a85', '#3d3350'],
  ['#3a5a52', '#243a35'],
  ['#8a6a4a', '#4d3a29'],
  ['#4a6a8a', '#293c52'],
  ['#7a5a6a', '#43303a'],
];
function toneFor(id) {
  let h = 0;
  for (let i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) | 0;
  return TONE_PALETTE[Math.abs(h) % TONE_PALETTE.length];
}

function relativeWhen(ts) {
  const now = Math.floor(Date.now() / 1000);
  const d = Math.max(0, now - (ts || now));
  if (d < 60) return 'now';
  if (d < 3600) return `${Math.floor(d / 60)}m`;
  if (d < 86400) return `${Math.floor(d / 3600)}h`;
  if (d < 7 * 86400) return `${Math.floor(d / 86400)}d`;
  return new Date((ts || 0) * 1000).toLocaleDateString();
}

// Adapt server media row → carousel item shape; collapses seenByX booleans to a single `seen`.
function adaptMedia(m, role) {
  const type = m.mediaType === 'audio' ? 'voice' : m.mediaType;
  // Dedupe reactions on (emoji, role); a row without a `role` renders un-tinted.
  const reactions = [];
  const reactionKeys = new Set();
  for (const r of (m.reactions || [])) {
    if (!r) continue;
    const emoji = typeof r === 'string' ? r : r.emoji;
    const reactRole = typeof r === 'string' ? null : (r.role || null);
    if (!emoji) continue;
    const key = `${emoji}|${reactRole || ''}`;
    if (reactionKeys.has(key)) continue;
    reactionKeys.add(key);
    reactions.push({ emoji, role: reactRole });
  }
  // Treat absent seen flags as "already seen" so they don't flood-glow.
  const seen = role === 'kiosk'
    ? (m.seenByKiosk !== undefined ? !!m.seenByKiosk : true)
    : (m.seenByParent !== undefined ? !!m.seenByParent : true);
  return {
    id: m.mediaId,
    type,
    tone: toneFor(m.mediaId || ''),
    when: relativeWhen(m.ts),
    label: m.caption || '',
    url: m.url,
    mime: m.mime,
    reactions,
    sender: m.sender || null,        // 'parent' | 'kiosk' | null
    seen,
  };
}

// Sender accent border: orange = parent, violet = kiosk; grey when the sender is unknown.
const SENDER_BORDER = {
  parent: '#FF8A3D',
  kiosk:  '#8F7BF0',
};

function MiniWave({ n = 14, color = 'rgba(255,255,255,.85)', animate = false }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 2, height: 22 }}>
      {Array.from({ length: n }).map((_, i) => (
        <span key={i} style={{
          width: 2.5, borderRadius: 2, background: color,
          height: `${20 + Math.sin(i * 1.7) * 14 + (i % 3) * 6}%`,
          transformOrigin: 'center',
          animation: animate ? `wave ${0.7 + (i % 4) * 0.12}s ease-in-out ${i * 0.05}s infinite` : 'none',
        }} />
      ))}
    </div>
  );
}

// Session cache of client-generated video poster frames, keyed by media URL.
// Entries are object URLs, not revoked for the session's lifetime.
const videoThumbCache = new Map();

// Bound concurrent poster decoders: each captureVideoPoster spins up a hidden
// <video>, and iOS Safari caps simultaneous decoders. A 2-slot semaphore
// serializes the surplus.
const POSTER_MAX_CONCURRENT = 2;
let posterActive = 0;
const posterWaiters = [];
function acquirePosterSlot() {
  if (posterActive < POSTER_MAX_CONCURRENT) { posterActive += 1; return Promise.resolve(); }
  return new Promise((resolve) => posterWaiters.push(resolve));
}
function releasePosterSlot() {
  posterActive -= 1;
  if (posterWaiters.length && posterActive < POSTER_MAX_CONCURRENT) {
    posterActive += 1;
    posterWaiters.shift()();
  }
}

// Capture the first frame of a video to a small JPEG object URL on the client.
// The temp <video> is attached hidden because iOS Safari decodes a frame far more
// reliably for an in-DOM element than a detached one. Resolves to an object URL,
// or rejects (caller falls back to the gradient). See docs/IOS_NOTES.md.
function captureVideoPoster(url) {
  return new Promise((resolve, reject) => {
    const v = document.createElement('video');
    v.muted = true; v.defaultMuted = true; v.playsInline = true; v.preload = 'metadata';
    v.setAttribute('aria-hidden', 'true');
    v.style.cssText = 'position:fixed;left:-9999px;top:0;width:1px;height:1px;opacity:0;pointer-events:none';
    let settled = false;
    let timer = null;
    const finish = (result, err) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      try { v.removeAttribute('src'); v.load(); } catch {}
      try { v.remove(); } catch {}
      if (err) reject(err); else resolve(result);
    };
    const draw = () => {
      if (settled) return;
      const w = v.videoWidth, h = v.videoHeight;
      if (!w || !h) return;   // not decoded yet — wait for another event/timeout
      try {
        const scale = Math.min(1, 480 / Math.max(w, h));
        const canvas = document.createElement('canvas');
        canvas.width = Math.max(1, Math.round(w * scale));
        canvas.height = Math.max(1, Math.round(h * scale));
        canvas.getContext('2d').drawImage(v, 0, 0, canvas.width, canvas.height);
        canvas.toBlob(
          (blob) => (blob ? finish(URL.createObjectURL(blob)) : finish(null, new Error('toBlob null'))),
          'image/jpeg', 0.7,
        );
      } catch (e) { finish(null, e); }   // e.g. a tainted canvas — fall back
    };
    v.onseeked = draw;
    v.onloadeddata = () => {
      // Nudge past 0 to dodge an all-black first frame; `draw` fires on seeked.
      try { v.currentTime = Math.min(0.1, (v.duration || 1) / 2); }
      catch { draw(); }
    };
    v.onerror = () => finish(null, new Error('video error'));
    timer = setTimeout(() => finish(null, new Error('timeout')), 8000);
    document.body.appendChild(v);
    v.src = url;
    v.load();
  });
}

// Lazy video poster: generates (or reuses a cached) first-frame thumbnail only
// once the tile nears the viewport.
function VideoThumb({ url }) {
  const [src, setSrc] = React.useState(() => (url && videoThumbCache.get(url)) || null);
  const ref = React.useRef(null);
  React.useEffect(() => {
    if (!url || src) return;
    let cancelled = false;
    const generate = () => {
      const cached = videoThumbCache.get(url);
      if (cached) { setSrc(cached); return; }
      // Wait for a decoder slot before spinning up the hidden <video>.
      acquirePosterSlot().then(() => {
        if (cancelled) { releasePosterSlot(); return; }   // scrolled away while queued
        captureVideoPoster(url).then((objUrl) => {
          if (cancelled) { try { URL.revokeObjectURL(objUrl); } catch {} return; }
          videoThumbCache.set(url, objUrl);
          setSrc(objUrl);
        }).catch(() => {}).finally(releasePosterSlot);   // leave the gradient on failure
      });
    };
    let io = null;
    if (typeof IntersectionObserver !== 'undefined' && ref.current) {
      io = new IntersectionObserver((entries) => {
        if (entries.some((e) => e.isIntersecting)) { io.disconnect(); io = null; generate(); }
      }, { rootMargin: '200px' });
      io.observe(ref.current);
    } else {
      generate();
    }
    return () => { cancelled = true; if (io) io.disconnect(); };
  }, [url, src]);
  return (
    <div ref={ref} style={{ position: 'absolute', inset: 0 }}>
      {src && <img src={src} alt="" style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover' }} />}
    </div>
  );
}

function MediaTile({ item, onClick }) {
  const rx = item.reactions || [];
  const senderBorder = SENDER_BORDER[item.sender] || 'rgba(255,255,255,.18)';
  const isNew = !item.seen;
  const Inner = (
    <div className={isNew ? 'media-tile new-media' : 'media-tile'} style={{
      width: '100%', aspectRatio: '1 / 1.18', borderRadius: 14, position: 'relative', overflow: 'hidden',
      background: `linear-gradient(150deg, ${item.tone[0]}, ${item.tone[1]})`,
      border: `3px solid ${senderBorder}`,
      '--glow': senderBorder,
    }}>
      {/* Photo as a lazy <img>: fetches only on-screen tiles. */}
      {item.type === 'photo' && item.url && (
        <img src={item.url} alt="" loading="lazy" decoding="async"
             style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover' }} />
      )}
      {/* Video poster: client-captured first-frame thumbnail; falls back to the
          gradient if capture fails. The play glyph overlays it. */}
      {item.type === 'video' && item.url && <VideoThumb url={item.url} />}
      {item.type === 'video' && (
        <div style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
          <div style={{ width: 38, height: 38, borderRadius: '50%', background: 'rgba(0,0,0,.4)', backdropFilter: 'blur(4px)', display: 'flex', alignItems: 'center', justifyContent: 'center', paddingLeft: 3 }}>{I.play(15)}</div>
        </div>
      )}
      {item.type === 'voice' && (
        <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', gap: 6, alignItems: 'center', justifyContent: 'center' }}>
          <span style={{ fontSize: 30 }}>🗣️</span>
          <MiniWave n={11} color={senderBorder} />
        </div>
      )}
      {rx.length > 0 && (
        <div style={{
          position: 'absolute', bottom: 7, left: 7,
          display: 'flex', gap: 3,
          padding: '2px 6px', borderRadius: 999,
          background: 'rgba(0,0,0,.55)', backdropFilter: 'blur(6px)',
          fontSize: 13, lineHeight: 1,
        }}>
          {rx.slice(0, 4).map((r, i) => (
            <span key={i} style={r.role ? {
              boxShadow: `inset 0 -2px 0 ${SENDER_BORDER[r.role]}`,
              paddingBottom: 1,
            } : null}>{r.emoji}</span>
          ))}
          {rx.length > 4 && <span style={{ fontSize: 10, color: 'rgba(255,255,255,.7)', alignSelf: 'center' }}>+{rx.length - 4}</span>}
        </div>
      )}
      <span style={{ position: 'absolute', bottom: 7, right: 7, fontSize: 10.5, fontWeight: 600, color: 'rgba(255,255,255,.92)', background: 'rgba(0,0,0,.42)', padding: '2px 6px', borderRadius: 6 }}>{item.when}</span>
    </div>
  );
  return (
    <div onClick={onClick} style={{ width: '100%', flexShrink: 0, cursor: onClick ? 'pointer' : 'default' }}>{Inner}</div>
  );
}

// Grid gallery; tiles lazy-load their media.
function MediaCarousel({ items = [], onPick }) {
  if (!items.length) {
    // Kiosk-visible idle surface: wordless. The film glyph alone conveys "no
    // media yet" to the pre-literate child. No text node here, ever.
    return (
      <div style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
        <div aria-label="No shared media yet" style={{ fontSize: 30, opacity: .35 }}>🎞️</div>
      </div>
    );
  }
  return (
    <div className="emoji-scroll" style={{ position: 'absolute', inset: 0, overflowY: 'auto', WebkitOverflowScrolling: 'touch', overscrollBehavior: 'contain', padding: '16px 16px 22px' }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 12 }}>
        {items.map(m => <MediaTile key={m.id} item={m} onClick={onPick && (() => onPick(m))} />)}
      </div>
    </div>
  );
}

const AVATARS = { Parent: '👨', Kid: '🧒' };
const avatarFor = (name) => AVATARS[name] || ((name || '?')[0]);

const PERSON = {
  Parent: { name: 'Parent', tone: ['#6e5a85', '#3d3350'] },
  Kid:    { name: 'Kid',    tone: ['#3a5a72', '#22323f'] },
};

/* StreamVideo — renders a MediaStream; keeps <video> mounted across cam-toggles so srcObject stays bound. */
function StreamVideo({ stream, tone = ['#23262b', '#0c0d0f'], label = '?',
                       camOn = true, mirror = false, mutedPlayback = false,
                       big = false }) {
  const ref = React.useRef(null);
  React.useEffect(() => {
    if (ref.current) {
      ref.current.srcObject = stream || null;
    }
  }, [stream]);
  // showVideo is computed in render, so nudge a re-render when a video track ends
  // mid-call (e.g. the camera is revoked).
  const [, forceRerender] = React.useReducer((n) => n + 1, 0);
  React.useEffect(() => {
    if (!stream) return undefined;
    const tracks = stream.getVideoTracks();
    const onEnded = () => forceRerender();
    tracks.forEach((t) => t.addEventListener('ended', onEnded));
    return () => tracks.forEach((t) => t.removeEventListener('ended', onEnded));
  }, [stream]);
  // Gate on a live video track, not just stream existence: an audio-only stream
  // would otherwise render a black <video> instead of falling through to the avatar.
  const showVideo = camOn && !!stream && stream.getVideoTracks().some((t) => t.readyState !== 'ended');
  return (
    <div style={{
      position: 'absolute', inset: 0, overflow: 'hidden',
      background: camOn
        ? `radial-gradient(120% 90% at 50% 30%, ${tone[0]}, ${tone[1]})`
        : '#141619',
      display: 'flex', alignItems: 'center', justifyContent: 'center',
    }}>
      {stream && (
        <video
          ref={ref}
          autoPlay
          playsInline
          muted={mutedPlayback}
          style={{
            position: 'absolute', inset: 0,
            width: '100%', height: '100%', objectFit: 'cover',
            transform: mirror ? 'scaleX(-1)' : 'none',
            background: '#000',
            opacity: showVideo ? 1 : 0,
            transition: 'opacity .12s',
            pointerEvents: showVideo ? 'auto' : 'none',
          }}
        />
      )}
      {!showVideo && (
        camOn ? (
          <div style={{ width: big ? 96 : 48, height: big ? 96 : 48, borderRadius: '50%', background: 'rgba(255,255,255,.16)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: big ? 52 : 26 }}>{avatarFor(label)}</div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 10 }}>
            <div style={{ width: big ? 78 : 44, height: big ? 78 : 44, borderRadius: '50%', background: '#23262b', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>{I.camOff(big ? 30 : 18, '#6c727b')}</div>
            {big && <span style={{ fontSize: 12, color: 'var(--faint)' }}>camera off</span>}
          </div>
        )
      )}
    </div>
  );
}

/* Remote feed full-bleed, self preview in PIP. */
function CallScreen({ mode, remote, self, remoteStream, localStream,
                      remoteCamOn = true, selfCamOn = true }) {
  return (
    <div style={{ position: 'absolute', inset: 0 }}>
      <StreamVideo stream={remoteStream} tone={remote.tone} label={remote.name} camOn={remoteCamOn} big />
      <div style={{ position: 'absolute', inset: 0, background: 'linear-gradient(180deg, transparent 55%, rgba(0,0,0,.4))', pointerEvents: 'none' }} />
      <div style={{ position: 'absolute', bottom: 12, right: 12, width: 92, height: 122, borderRadius: 12, overflow: 'hidden', boxShadow: '0 4px 14px rgba(0,0,0,.5)', border: '1.5px solid rgba(255,255,255,.18)' }}>
        <StreamVideo stream={localStream} tone={self.tone} label={self.name} camOn={selfCamOn} mirror mutedPlayback />
      </div>
    </div>
  );
}

function RecordingDisplay({ seconds }) {
  const tt = `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
  return (
    <div style={{ position: 'absolute', inset: 0, background: 'radial-gradient(110% 90% at 50% 40%, #3a1d22, #1a1012)', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 22 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
        <span style={{ width: 13, height: 13, borderRadius: '50%', background: '#ff4d4d', animation: 'blink 1.1s infinite' }} />
        <span style={{ fontSize: 40 }} aria-label="microphone">🎙️</span>
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 4, height: 80 }}>
        {Array.from({ length: 26 }).map((_, i) => (
          <span key={i} style={{ width: 4, borderRadius: 3, background: 'linear-gradient(#ff8d86,#c0392f)', height: `${24 + Math.sin(i) * 18 + (i % 4) * 12}%`, animation: `wave ${0.55 + (i % 5) * 0.1}s ease-in-out ${i * 0.04}s infinite` }} />
        ))}
      </div>
      <span style={{ fontSize: 30, fontWeight: 700, fontVariantNumeric: 'tabular-nums', color: '#fff', fontFamily: 'ui-monospace, "SF Mono", monospace' }}>{tt}</span>
    </div>
  );
}

function StatusStrip({ mic, cam, network = true, peer = true, server = true, peerEmoji = '👫' }) {
  const Ind = (glyph, on, opts = {}) => (
    <span style={{ position: 'relative', fontSize: opts.size || 19, lineHeight: 1, display: 'inline-block' }}>
      <span style={{ display: 'inline-block', transform: opts.flip ? 'scaleX(-1)' : 'none' }}>{glyph}</span>
      <span style={{ position: 'absolute', right: -3, bottom: -1, width: 9, height: 9, borderRadius: 5,
        background: on ? 'var(--green-tx)' : 'var(--red-strong)', border: '1.5px solid var(--bg)',
        boxShadow: `0 0 6px ${on ? 'var(--green-tx)' : 'var(--red-strong)'}` }} />
    </span>
  );
  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '10px 16px', fontFamily: 'inherit' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>
        {Ind('🛜', network)}
        {Ind('🗄️', server)}
        {Ind(peerEmoji, peer)}
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 15 }}>
        {Ind(mic ? '🗣️' : '🙊', mic, { flip: mic, size: mic ? 23 : 19 })}
        {Ind(cam ? '👀' : '🙈', cam, { size: cam ? 22 : 19 })}
      </div>
    </div>
  );
}

/* MediaPlayer — play/restart transport; best-effort autoplay (iOS may block). */
function MediaPlayer({ url, kind }) {
  const ref = React.useRef(null);
  const [playing, setPlaying] = React.useState(false);

  React.useEffect(() => {
    const m = ref.current;
    if (!m) return;
    const onPlay  = () => setPlaying(true);
    const onPause = () => setPlaying(false);
    const onEnded = () => setPlaying(false);
    m.addEventListener('play', onPlay);
    m.addEventListener('pause', onPause);
    m.addEventListener('ended', onEnded);
    m.play().catch(() => {});
    return () => {
      m.removeEventListener('play', onPlay);
      m.removeEventListener('pause', onPause);
      m.removeEventListener('ended', onEnded);
    };
  }, [url, kind]);

  const togglePlay = () => {
    const m = ref.current; if (!m) return;
    if (playing) m.pause(); else m.play().catch(() => {});
  };
  const restart = () => {
    const m = ref.current; if (!m) return;
    m.currentTime = 0; m.play().catch(() => {});
  };

  const PlayIcon = (s) => (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="#fff" aria-hidden><path d="M7 5 L19 12 L7 19 Z" /></svg>
  );
  const PauseIcon = (s) => (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="#fff" aria-hidden><rect x="6" y="5" width="4" height="14" rx="1.4" /><rect x="14" y="5" width="4" height="14" rx="1.4" /></svg>
  );
  const RestartIcon = (s) => (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="#fff" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <g transform="translate(1.5 0.5)">
        <polyline points="1 4 1 10 7 10" />
        <path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10" />
      </g>
    </svg>
  );

  const transport = (big = true) => {
    const sz = big ? 92 : 76, icon = big ? 44 : 36;
    return (
      <div style={{ display: 'flex', gap: 18, justifyContent: 'center' }}>
        <button onClick={togglePlay} aria-label={playing ? 'pause' : 'play'} style={{
          width: sz, height: sz, borderRadius: 28, border: 'none', cursor: 'pointer',
          background: 'var(--green-tx)', color: '#fff',
          display: 'flex', alignItems: 'center', justifyContent: 'center',
          boxShadow: '0 10px 24px rgba(47,208,122,.4)',
        }}>{playing ? PauseIcon(icon) : PlayIcon(icon)}</button>
        <button onClick={restart} aria-label="restart" style={{
          width: sz, height: sz, borderRadius: 28, cursor: 'pointer',
          background: 'var(--surface-2)', border: '3px solid var(--accent)', color: '#fff',
          display: 'flex', alignItems: 'center', justifyContent: 'center',
          boxShadow: '0 8px 20px rgba(0,0,0,.3), inset 0 0 18px rgba(143,123,240,.22)',
        }}>{RestartIcon(icon)}</button>
      </div>
    );
  };

  if (kind !== 'video') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 28, maxWidth: '100%' }}>
        <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 10 }}>
          <div style={{ fontSize: 96, lineHeight: 1 }} aria-hidden>🗣️</div>
          <audio ref={ref} src={url} preload="auto" style={{ display: 'none' }} />
        </div>
        {transport(true)}
      </div>
    );
  }

  // Transport overlays the bottom of the viewer on a layer above the video, so the
  // video never covers the controls. alignSelf:stretch fills the lightbox media
  // area, so bottom:0 is the viewer bottom and the video's maxHeight:100% resolves
  // against the full height.
  return (
    <div style={{
      alignSelf: 'stretch', position: 'relative', width: '100%',
      display: 'flex', alignItems: 'center', justifyContent: 'center',
    }}>
      <video
        ref={ref}
        src={url}
        playsInline
        style={{
          display: 'block',
          maxWidth: '100%',
          maxHeight: '100%',
          borderRadius: 12,
          background: '#000',
        }}
      />
      <div style={{
        position: 'absolute', left: 0, right: 0, bottom: 0, zIndex: 2,
        display: 'flex', justifyContent: 'center',
        padding: '32px 0 12px',
        background: 'linear-gradient(transparent, rgba(0,0,0,.55))',
      }}>
        {transport(true)}
      </div>
    </div>
  );
}

/* MediaLightbox — full-bleed media viewer; swipe to dismiss, emoji bar to react. */
function MediaLightbox({ item, onClose, onReact, onView }) {
  const [dy, setDy] = React.useState(0);
  const startY = React.useRef(null);
  const closing = React.useRef(false);

  // Fire onView once per distinct item id (re-fires if this instance is reused for
  // a different id via an in-place item swap).
  const viewedRef = React.useRef(null);
  React.useEffect(() => {
    if (!item || !item.id || typeof onView !== 'function') return;
    if (viewedRef.current === item.id) return;
    viewedRef.current = item.id;
    try { onView(item.id); } catch {}
  }, [item && item.id, onView]);

  const onTouchStart = (e) => {
    if (e.touches.length !== 1) return;
    startY.current = e.touches[0].clientY;
  };
  const onTouchMove = (e) => {
    if (startY.current == null) return;
    setDy(e.touches[0].clientY - startY.current);
  };
  const onTouchEnd = () => {
    if (startY.current == null) return;
    if (Math.abs(dy) > 110 && !closing.current) {
      closing.current = true;
      setDy((dy > 0 ? 1 : -1) * Math.max(window.innerHeight, 800));
      setTimeout(() => { onClose && onClose(); }, 180);
      return;
    }
    setDy(0);
    startY.current = null;
  };

  React.useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose && onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  // Quick-react emojis from runtime config; default keeps Telegram's allowed reaction set.
  const QUICK = (window.LINKID_RUNTIME_CONFIG
    && window.LINKID_RUNTIME_CONFIG.reactions
    && window.LINKID_RUNTIME_CONFIG.reactions.quick)
    || DEFAULT_QUICK_REACTIONS;

  const renderMedia = () => {
    if (item.type === 'photo') {
      return <img src={item.url} alt="" style={{ maxWidth: '100%', maxHeight: '100%', objectFit: 'contain', borderRadius: 12 }} />;
    }
    if (item.type === 'video') {
      return <MediaPlayer url={item.url} kind="video" />;
    }
    if (item.type === 'voice' || item.type === 'audio') {
      return <MediaPlayer url={item.url} kind="audio" />;
    }
    return null;
  };

  return (
    <div
      onTouchStart={onTouchStart} onTouchMove={onTouchMove} onTouchEnd={onTouchEnd}
      onClick={(e) => { if (e.target === e.currentTarget) onClose && onClose(); }}
      style={{
        position: 'fixed', inset: 0, zIndex: 90,
        background: `rgba(0,0,0,${Math.max(0.3, 0.85 - Math.abs(dy) / 600)})`,
        display: 'flex', flexDirection: 'column',
        animation: 'fadeIn .15s ease-out',
        touchAction: 'none',
      }}
    >
      <div style={{
        flex: 1,
        // min-height: 0 overrides flex's auto (min-content) so tall video can't push reactions off-screen.
        minHeight: 0,
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        padding: 18,
        transform: `translateY(${dy}px)`,
        transition: startY.current ? 'none' : 'transform .18s ease-out',
      }}>
        {renderMedia()}
      </div>
      <div style={{
        flexShrink: 0, padding: '12px 14px calc(16px + env(safe-area-inset-bottom))',
        background: 'linear-gradient(180deg, transparent, rgba(0,0,0,.5) 30%)',
      }}>
        {(item.reactions && item.reactions.length > 0) && (
          <div style={{
            display: 'flex', gap: 6, justifyContent: 'center', marginBottom: 10,
            flexWrap: 'wrap',
          }}>
            {item.reactions.map((r, i) => (
              <span key={i} style={{
                fontSize: 22, padding: '4px 10px', borderRadius: 999,
                background: 'rgba(255,255,255,.10)',
                border: `1px solid ${r.role ? SENDER_BORDER[r.role] : 'rgba(255,255,255,.15)'}`,
              }}>{r.emoji}</span>
            ))}
          </div>
        )}
        <div style={{ display: 'flex', gap: 10, justifyContent: 'center' }}>
          {QUICK.map((e) => (
            <button key={e} onClick={() => onReact && onReact(item.id, e)} style={{
              width: 64, height: 64, borderRadius: 18, border: '1px solid rgba(255,255,255,.18)',
              background: 'rgba(255,255,255,.08)', backdropFilter: 'blur(8px)',
              fontSize: 32, color: '#fff', cursor: 'pointer',
              display: 'flex', alignItems: 'center', justifyContent: 'center',
            }}>{e}</button>
          ))}
          <button onClick={onClose} style={{
            width: 64, height: 64, borderRadius: 18, border: '1px solid rgba(255,255,255,.18)',
            background: 'rgba(192,57,47,.7)', backdropFilter: 'blur(8px)',
            fontSize: 24, color: '#fff', cursor: 'pointer',
            display: 'flex', alignItems: 'center', justifyContent: 'center',
          }} aria-label="Close">✕</button>
        </div>
      </div>
    </div>
  );
}

/* WeakSignalBanner — overlaid when peer/network/server drops mid-call.
 * Wordless by default (kiosk-safe): a spinning ring + a reason-tinted pulsing
 * dot. Parent surfaces opt into the worded variant via showText.
 */
function WeakSignalBanner({ reason, showText = false }) {
  // Reason → accent tint, used by both the worded background and the wordless dot.
  const tint = {
    peer:    '#e0a23a', // amber  — reconnecting to peer
    network: '#d8503a', // red    — no internet
    server:  '#e07a3a', // orange — server unreachable
  }[reason] || '#e0a23a';

  const ring = (border, top) => (
    <span style={{
      width: 14, height: 14, borderRadius: '50%',
      border: `2.5px solid ${border}`, borderTopColor: top,
      animation: 'spin 0.8s linear infinite',
      flexShrink: 0,
    }} />
  );

  if (!showText) {
    // Kiosk: a compact pill, no text. Spinner + reason-tinted pulsing dot.
    return (
      <div aria-label="Weak signal" style={{
        position: 'absolute', top: 10, left: 0, right: 0, zIndex: 25,
        display: 'flex', justifyContent: 'center', pointerEvents: 'none',
        animation: 'fadeIn .2s ease-out',
      }}>
        <div style={{
          display: 'flex', alignItems: 'center', gap: 8,
          padding: '7px 12px', borderRadius: 999,
          background: 'rgba(20,22,25,.82)', backdropFilter: 'blur(6px)',
          boxShadow: '0 6px 16px rgba(0,0,0,.4)',
        }}>
          {ring('rgba(255,255,255,.28)', '#fff')}
          <span style={{
            width: 11, height: 11, borderRadius: '50%',
            background: tint, boxShadow: `0 0 8px ${tint}`,
            animation: 'blink 1.1s ease-in-out infinite',
            flexShrink: 0,
          }} />
        </div>
      </div>
    );
  }

  const text = {
    peer:    'Reconnecting…',
    network: 'No internet…',
    server:  'Server unreachable…',
  }[reason] || 'Weak signal…';
  return (
    <div style={{
      position: 'absolute', top: 10, left: 10, right: 10, zIndex: 25,
      background: 'rgba(224,162,58,.96)', color: '#1a1c1f',
      padding: '8px 12px', borderRadius: 10,
      display: 'flex', alignItems: 'center', gap: 10,
      fontSize: 13, fontWeight: 700,
      boxShadow: '0 6px 16px rgba(0,0,0,.4)',
      animation: 'fadeIn .2s ease-out',
    }}>
      {ring('rgba(26,28,31,.25)', '#1a1c1f')}
      <span>{text}</span>
    </div>
  );
}

function FloatingReactions({ items }) {
  return (
    <div style={{ position: 'absolute', inset: 0, pointerEvents: 'none', overflow: 'hidden', zIndex: 30 }}>
      {items.map(r => (
        <span key={r.key} style={{ position: 'absolute', bottom: 16, left: r.x, fontSize: 34, animation: 'floatUp 2.4s ease-out forwards' }}>{r.emoji}</span>
      ))}
    </div>
  );
}

// Round control button for the in-call bar (mic / cam / flip / hangup).
function CtrlBtn({ on, onClick, iconOn, iconOff, label, danger }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 6 }}>
      <button onClick={onClick} style={{
        width: 56, height: 56, borderRadius: '50%', cursor: 'pointer',
        border: '1px solid ' + (danger ? 'transparent' : on ? 'transparent' : 'var(--border-2)'),
        background: danger ? 'var(--red)' : on ? '#fff' : 'var(--surface-2)',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        transition: 'background .15s',
      }}>
        {on ? (iconOn || iconOff) : iconOff}
      </button>
      <span style={{ fontSize: 11, color: 'var(--faint)' }}>{label}</span>
    </div>
  );
}

export {
  I, MediaCarousel, CallScreen, RecordingDisplay, MediaLightbox,
  FloatingReactions, WeakSignalBanner, StatusStrip, CtrlBtn,
  avatarFor, PERSON, adaptMedia,
};
