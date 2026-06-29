/* kiosk.jsx — LinKid Kiosk (iPhone SE). Sliders + recording + photo/video. */

import { SlideToActivate } from './slider.jsx';
import {
  StatusStrip, RecordingDisplay, CallScreen, WeakSignalBanner, avatarFor,
  MediaCarousel, FloatingReactions, MediaLightbox, I,
} from './media.jsx';
import { MAX_RECORDING_SECONDS, useElapsedSeconds } from './recording.jsx';

/* Hold-to-talk: release bound to window because recording layout unmounts the button. */
function HoldToRecord({ onStart, onStop, height = 52 }) {
  const [held, setHeld] = React.useState(false);
  const heldRef = React.useRef(false);

  const begin = (e) => {
    if (e.cancelable) e.preventDefault();
    if (heldRef.current) return;
    heldRef.current = true;
    setHeld(true);
    onStart && onStart();
    const end = () => {
      if (!heldRef.current) return;
      heldRef.current = false;
      setHeld(false);
      window.removeEventListener('pointerup', end);
      window.removeEventListener('pointercancel', end);
      onStop && onStop();
    };
    window.addEventListener('pointerup', end);
    window.addEventListener('pointercancel', end);
  };

  return (
    <button
      onPointerDown={begin}
      style={{
        width: 84, height: 84, borderRadius: 28, background: 'var(--surface-2)',
        border: `3px solid ${held ? '#5fe0a0' : 'var(--green-tx)'}`,
        boxShadow: `0 8px 20px rgba(0,0,0,.3), inset 0 0 18px ${held ? 'rgba(95,224,160,.45)' : 'rgba(47,208,122,.22)'}`,
        color: '#fff', fontFamily: 'inherit', cursor: 'pointer', touchAction: 'none', WebkitUserSelect: 'none', userSelect: 'none',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        transform: held ? 'scale(.93)' : 'scale(1)', transition: 'transform .1s',
      }}
      aria-label="Hold to record a voice note"
    >
      <span style={{ fontSize: 38, lineHeight: 1 }} aria-hidden>🗣️</span>
    </button>
  );
}

function shuffle(arr) {
  const r = arr.slice();
  for (let i = r.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [r[i], r[j]] = [r[j], r[i]]; }
  if (r.every((n, i) => n === arr[i])) return shuffle(arr);
  return r;
}
const KEYCAPS = { 1: '1️⃣', 2: '2️⃣', 3: '3️⃣', 4: '4️⃣', 5: '5️⃣' };

function CallChallenge({ onComplete }) {
  const [order, setOrder] = React.useState(() => shuffle([1, 2, 3, 4, 5]));
  const [progress, setProgress] = React.useState(0);
  const [wrong, setWrong] = React.useState(null);
  const reset = () => { setProgress(0); setOrder(shuffle([1, 2, 3, 4, 5])); setWrong(null); };
  const press = (n) => {
    if (n <= progress) return;
    if (n === progress + 1) {
      const np = progress + 1;
      setProgress(np);
      if (np === 5) setTimeout(() => { onComplete && onComplete(); reset(); }, 320);
    } else {
      // Accidental-dial guard: a wrong tap drops all progress and reshuffles, so only
      // deliberate 1→5 ordered input advances. Wordless — the shake + cleared dots cue.
      setProgress(0);
      setOrder(shuffle([1, 2, 3, 4, 5]));
      setWrong(n);
      setTimeout(() => setWrong((w) => (w === n ? null : w)), 380);
    }
  };
  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 16 }}>
      <div style={{ display: 'flex', gap: 10, justifyContent: 'center' }}>
        {order.map((n) => {
          const done = n <= progress;
          const isWrong = wrong === n;
          return (
            <button key={n} disabled={done} onClick={() => press(n)} style={{
              width: 56, height: 66, borderRadius: 18, cursor: done ? 'default' : 'pointer', border: 'none',
              background: done ? 'var(--green-tx)' : 'var(--surface-2)', color: '#fff', fontSize: 26,
              display: 'flex', alignItems: 'center', justifyContent: 'center',
              boxShadow: done ? '0 0 0 3px rgba(47,208,122,.27)' : '0 4px 12px rgba(0,0,0,.3)',
              animation: isWrong ? 'ringShake .38s ease-in-out' : 'none',
              transition: 'background .2s, box-shadow .2s',
            }}>
              {done ? '✅' : KEYCAPS[n]}
            </button>
          );
        })}
      </div>
      <div style={{ display: 'flex', gap: 6 }}>
        {[1, 2, 3, 4, 5].map((i) => <span key={i} style={{ width: 8, height: 8, borderRadius: 4, background: i <= progress ? 'var(--green-tx)' : 'var(--surface-2)' }} />)}
      </div>
    </div>
  );
}

function CameraView({ state, seconds, flash, stream }) {
  const bracket = (pos) => (<div style={{ position: 'absolute', width: 26, height: 26, zIndex: 2, ...pos }} />);
  const videoRef = React.useRef(null);
  React.useEffect(() => {
    if (videoRef.current) videoRef.current.srcObject = stream || null;
  }, [stream]);
  return (
    <div style={{ position: 'absolute', inset: 0, overflow: 'hidden', background: 'radial-gradient(120% 90% at 50% 42%, #2b3138, #0b0d10)', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
      {stream && (
        // Rear camera — do not mirror.
        <video ref={videoRef} autoPlay playsInline muted
          style={{ position: 'absolute', inset: 0, width: '100%', height: '100%', objectFit: 'cover' }} />
      )}
      {!stream && (
        <div style={{ position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', flexDirection: 'column', gap: 10 }}>
          <div style={{ fontSize: 44 }}>📷</div>
          <div style={{ width: 30, height: 30, borderRadius: '50%', border: '3px solid rgba(255,255,255,.25)', borderTopColor: 'rgba(255,255,255,.85)', animation: 'spin 1s linear infinite' }} />
        </div>
      )}
      {bracket({ top: 14, left: 14, borderTop: '2px solid rgba(255,255,255,.55)', borderLeft: '2px solid rgba(255,255,255,.55)', borderTopLeftRadius: 6 })}
      {bracket({ top: 14, right: 14, borderTop: '2px solid rgba(255,255,255,.55)', borderRight: '2px solid rgba(255,255,255,.55)', borderTopRightRadius: 6 })}
      {bracket({ bottom: 14, left: 14, borderBottom: '2px solid rgba(255,255,255,.55)', borderLeft: '2px solid rgba(255,255,255,.55)', borderBottomLeftRadius: 6 })}
      {bracket({ bottom: 14, right: 14, borderBottom: '2px solid rgba(255,255,255,.55)', borderRight: '2px solid rgba(255,255,255,.55)', borderBottomRightRadius: 6 })}
      {state === 'video' && (() => {
        // Wordless recording cue: a pulsing red dot = recording; the ring around it
        // depletes as the clip nears the cap, conveying remaining time with no digits.
        const R = 13, C = 2 * Math.PI * R;
        const frac = Math.min(1, Math.max(0, seconds / MAX_RECORDING_SECONDS));
        return (
          <div style={{ position: 'absolute', top: 18, left: 0, right: 0, display: 'flex', justifyContent: 'center', alignItems: 'center', zIndex: 3 }}>
            <div style={{ position: 'relative', width: 34, height: 34, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
              <svg width="34" height="34" viewBox="0 0 34 34" style={{ position: 'absolute', inset: 0, transform: 'rotate(-90deg)' }} aria-hidden>
                <circle cx="17" cy="17" r={R} fill="none" stroke="rgba(255,255,255,.22)" strokeWidth="3" />
                <circle cx="17" cy="17" r={R} fill="none" stroke="#ff8d86" strokeWidth="3" strokeLinecap="round"
                  strokeDasharray={C} strokeDashoffset={C * frac} style={{ transition: 'stroke-dashoffset 1s linear' }} />
              </svg>
              <span style={{ width: 11, height: 11, borderRadius: '50%', background: '#ff4d4d', animation: 'blink 1.1s infinite' }} />
            </div>
          </div>
        );
      })()}
      {flash && <div style={{ position: 'absolute', inset: 0, background: '#fff', animation: 'fadeIn .12s ease-out reverse', zIndex: 4 }} />}
    </div>
  );
}

// Wordless post-capture cooldown: a ring drains over `total` seconds so the wait
// reads as a depleting timer, not a dead button.
function CooldownRing({ value, total = 3, size = 30 }) {
  const r = (size - 5) / 2, C = 2 * Math.PI * r;
  const frac = Math.min(1, Math.max(0, value / total));   // 1 = just started, →0 as it ends
  const cx = size / 2;
  return (
    <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} style={{ transform: 'rotate(-90deg)' }} aria-hidden>
      <circle cx={cx} cy={cx} r={r} fill="none" stroke="rgba(255,255,255,.25)" strokeWidth="3" />
      <circle cx={cx} cy={cx} r={r} fill="none" stroke="#fff" strokeWidth="3" strokeLinecap="round"
        strokeDasharray={C} strokeDashoffset={C * (1 - frac)} style={{ transition: 'stroke-dashoffset 1s linear' }} />
    </svg>
  );
}

function KioskApp(p) {
  const {
    phase, mode, micOn, camOn, setMic, setCam, recording, recordSeconds,
    onAnswer, onDecline, onHangup, onCancel, onStartRecord, onStopSend,
    onChallengeCall, onReact, onTakePhoto, onStartVideo, onStopVideo,
    onAbortVideo, onDiscardVideo,
    onEnterCamera, onExitCamera,
    floats, localStream, remoteStream, cameraStream,
    mediaItems, peerOnline, netOnline, serverOnline,
    weakSignal, weakReason,
    selfPerson, remotePerson,
    maxRecordingSeconds = MAX_RECORDING_SECONDS,
    pushState, onEnablePush,
    openMediaId, onOpenMediaConsumed,
    onMarkSeen,
  } = p;

  const [idleMode, setIdleMode] = React.useState('menu');
  const [capture, setCapture] = React.useState('ready');
  const vidSec = useElapsedSeconds(capture === 'video');   // shared ticker (see recording.jsx)
  const [photoCool, setPhotoCool] = React.useState(0);
  const [vidCool, setVidCool] = React.useState(0);
  const [flash, setFlash] = React.useState(false);
  const [lightbox, setLightbox] = React.useState(null);
  const inCall = phase === 'connected';

  // Wait for media to be fetched before opening lightbox — WS order not guaranteed.
  React.useEffect(() => {
    if (!openMediaId) return;
    const m = mediaItems.find((x) => x.id === openMediaId);
    if (m) {
      setLightbox(m);
      onOpenMediaConsumed && onOpenMediaConsumed();
    }
  }, [openMediaId, mediaItems]);

  const backToMenu = () => {
    setIdleMode('menu'); setCapture('ready'); setPhotoCool(0); setVidCool(0);
    onExitCamera && onExitCamera();
  };
  const enterCamera = () => {
    setIdleMode('camera'); setCapture('ready');
    onEnterCamera && onEnterCamera();
  };
  const videoStartTimeRef = React.useRef(0);
  const capStopRef = React.useRef(false);   // guards the once-only auto-stop at the cap
  const startVideo = () => {
    if (vidCool > 0) return;
    setCapture('video');   // shared ticker resets to 0 when capture becomes 'video'
    // Monotonic clock (same source as the on-screen elapsed ring), so the sub-3s
    // discard threshold and the displayed elapsed time can't disagree on a clock jump.
    videoStartTimeRef.current = performance.now();
    onStartVideo && onStartVideo();
  };
  // Clips under 3 s are discarded; only successful sends set vidCool.
  const stopVideo = () => {
    const heldMs = performance.now() - (videoStartTimeRef.current || 0);
    setCapture('ready');   // shared ticker → 0 when capture leaves 'video'
    if (heldMs < 3000) {
      onDiscardVideo && onDiscardVideo();
      return;
    }
    onStopVideo && onStopVideo();
    setVidCool(3);
  };
  const takePhoto = () => {
    if (photoCool > 0) return;
    onTakePhoto && onTakePhoto();
    setFlash(true); setTimeout(() => setFlash(false), 200);
    setPhotoCool(3);
  };

  // A phase change (e.g. an incoming call, which arrives async) while in camera mode
  // must not drop an in-flight video capture: finalize + enqueue the clip (await
  // onStopVideo) before tearing down the camera. Flip `capture` to 'ready' up front so
  // the shared ticker stops and the cap effect can't also fire.
  React.useEffect(() => {
    if (phase === 'idle' || idleMode === 'menu') return;
    if (capture === 'video') {
      capStopRef.current = true;   // pre-empt the cap effect for this teardown
      setCapture('ready');
      (async () => {
        try {
          await (onStopVideo && onStopVideo());   // finalize the recorder + enqueue first
        } finally {
          backToMenu();                            // then exit the camera + return home
          capStopRef.current = false;
        }
      })();
    } else {
      backToMenu();
    }
  }, [phase]);
  // Hit the duration cap: finalize + enqueue the clip (await the send so backToMenu()
  // can't truncate the in-flight blob), then return home. A ref makes it fire once.
  React.useEffect(() => {
    if (capture !== 'video' || vidSec < maxRecordingSeconds || capStopRef.current) return;
    capStopRef.current = true;
    setCapture('ready');   // stop the ticker + hide the manual stop button at once
    (async () => {
      try {
        await (onStopVideo && onStopVideo());   // finalize the recorder + enqueue first
      } finally {
        backToMenu();                            // then exit the camera + return home
        capStopRef.current = false;
      }
    })();
  }, [capture, vidSec, maxRecordingSeconds]);

  React.useEffect(() => {
    // On screen-off/unload: finalize + enqueue any in-progress clip (don't drop the
    // kid's media), then exit the camera. Mirrors the cap/phase teardown path:
    // pre-empt the cap effect, stop the ticker, await onStopVideo before backToMenu so
    // the in-flight blob isn't truncated. onStopVideo keeps the blob.size>0 guard.
    function abortVid() {
      if (capture === 'video') {
        capStopRef.current = true;
        setCapture('ready');
        (async () => {
          try {
            await (onStopVideo && onStopVideo());
          } finally {
            backToMenu();
            capStopRef.current = false;
          }
        })();
      }
    }
    function onVisibility() { if (document.hidden) abortVid(); }
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', abortVid);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('pagehide', abortVid);
    };
  }, [capture]);
  React.useEffect(() => {
    if (photoCool <= 0) return;
    const t = setTimeout(() => setPhotoCool((c) => c - 1), 1000);
    return () => clearTimeout(t);
  }, [photoCool]);
  React.useEffect(() => {
    if (vidCool <= 0) return;
    const t = setTimeout(() => setVidCool((c) => c - 1), 1000);
    return () => clearTimeout(t);
  }, [vidCool]);

  // Flip args: MediaLightbox gives (mediaId, emoji) but onReact wants (emoji, mediaId).
  const reactToMedia = (mediaId, e) => onReact(e, mediaId);

  const needsPushSetup = pushState && pushState !== 'subscribed' && pushState !== 'unsupported' && pushState !== 'unknown';
  const ringStyle = (c) => ({ width: 84, height: 84, borderRadius: 28, background: 'var(--surface-2)', border: `3px solid ${c}`, boxShadow: `0 8px 20px rgba(0,0,0,.3), inset 0 0 18px ${c}33`, color: '#fff', fontFamily: 'inherit', cursor: 'pointer', display: 'flex', alignItems: 'center', justifyContent: 'center' });

  return (
    <div className={`screen kiosk-theme${phase === 'incoming' ? ' ringing' : ''}`}>
      {needsPushSetup && (
        <button onClick={onEnablePush} style={{
          position: 'absolute',
          top: 'calc(env(safe-area-inset-top, 0px) + 8px)',
          right: 'calc(env(safe-area-inset-right, 0px) + 10px)',
          zIndex: 70,
          background: 'rgba(157,131,240,.85)', color: '#fff', border: 'none',
          borderRadius: 999, fontSize: 18, padding: '6px 10px',
          boxShadow: '0 2px 8px rgba(0,0,0,.4)', cursor: 'pointer',
        }} aria-label="Enable notifications">🔔</button>
      )}
      <div className="fl-body" style={{ gap: 0, padding: 0 }}>
        <div style={{ flexShrink: 0 }}>
          <StatusStrip mic={micOn} cam={camOn} network={netOnline} server={!!serverOnline} peer={peerOnline} peerEmoji="👨" />
        </div>
        <div style={{ flex: 1, minHeight: 0, padding: '6px 14px 4px' }}>
          <div className="media-stage" style={{ height: '100%' }}>
            {recording ? (
              <RecordingDisplay seconds={recordSeconds} to={remotePerson.name} />
            ) : inCall ? (
              <React.Fragment>
                <CallScreen mode={mode} remote={remotePerson} self={selfPerson}
                  remoteCamOn selfCamOn={camOn}
                  remoteStream={remoteStream} localStream={localStream} />
                {weakSignal && <WeakSignalBanner reason={weakReason} />}
              </React.Fragment>
            ) : phase === 'incoming' ? (
              <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 16, background: 'radial-gradient(110% 90% at 50% 35%, #20303f, #0e161d)' }}>
                <div style={{ width: 84, height: 84, borderRadius: '50%', background: 'rgba(255,255,255,.16)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 56, animation: 'ringShake 1s ease-in-out infinite' }}>{avatarFor(remotePerson.name)}</div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 38 }}><span aria-hidden>📞</span><span aria-hidden>📥</span></div>
              </div>
            ) : phase === 'calling' ? (
              <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 18, background: 'radial-gradient(110% 90% at 50% 35%, #2a2545, #0c0d1a)' }}>
                <div style={{ position: 'relative', width: 110, height: 110, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
                  <div style={{ position: 'absolute', inset: 0, borderRadius: '50%', background: 'rgba(157,131,240,.28)', animation: 'pulseRing 1.6s ease-out infinite' }} />
                  <div style={{ position: 'absolute', inset: 0, borderRadius: '50%', background: 'var(--accent-soft)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 56, animation: 'ringShake 1s ease-in-out infinite' }}>{avatarFor(remotePerson.name)}</div>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 38 }}><span aria-hidden>📞</span><span aria-hidden>📤</span></div>
              </div>
            ) : phase === 'declined' ? (
              <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 18, background: 'radial-gradient(110% 90% at 50% 35%, #3a1d22, #1a1012)' }}>
                <div style={{ width: 110, height: 110, borderRadius: '50%', background: 'rgba(192,57,47,.25)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 60 }}>🚫</div>
              </div>
            ) : idleMode === 'camera' ? (
              <CameraView state={capture} seconds={vidSec} flash={flash} stream={cameraStream} />
            ) : (
              <MediaCarousel
                items={mediaItems}
                onPick={(m) => setLightbox(m)}
              />
            )}
            <FloatingReactions items={floats} />
          </div>
        </div>

        <div style={{ flexShrink: 0, padding: '6px 14px 10px', display: 'flex', flexDirection: 'column', gap: 9 }}>
          {recording ? (
            <React.Fragment>
              <button className="btn btn-danger btn-block" style={{ height: 60, fontSize: 17, fontWeight: 700, borderRadius: 'var(--r-lg)', display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10 }} onClick={onStopSend} aria-label="Send voice note">
                <span style={{ fontSize: 28 }} aria-hidden>📨</span>
              </button>
            </React.Fragment>
          ) : phase === 'incoming' ? (
            <React.Fragment>
              <SlideToActivate mode="momentary" tone="green" hideLabel arrows ariaLabel="Answer call" iconOff={I.phone(20, '#fff')} onComplete={onAnswer} height={54} />
              <SlideToActivate mode="momentary" reverse tone="red" hideLabel arrows ariaLabel="Decline call" iconOff={I.phoneDown(20, '#fff')} onComplete={onDecline} height={54} />
            </React.Fragment>
          ) : phase === 'calling' ? (
            <React.Fragment>
              <SlideToActivate mode="momentary" reverse tone="red" hideLabel ariaLabel="Cancel call" iconOff={<span style={{ fontSize: 19, fontWeight: 800, lineHeight: 1, color: '#fff' }}>✕</span>} onComplete={onCancel} height={54} />
            </React.Fragment>
          ) : phase === 'declined' ? (
            <React.Fragment>
              <div style={{ height: 54 }} />
            </React.Fragment>
          ) : inCall ? (
            <React.Fragment>
              <div style={{ display: 'flex', gap: 9 }}>
                <div style={{ flex: 1 }}>
                  <SlideToActivate mode="toggle" value={micOn} onToggle={setMic} statusFill hideLabel arrows={false} tone={micOn ? 'green' : 'red'}
                    ariaLabel={micOn ? 'Mute microphone' : 'Unmute microphone'}
                    iconOn={<span style={{ fontSize: 24, lineHeight: 1 }} aria-hidden>🗣️</span>}
                    iconOff={<span style={{ fontSize: 24, lineHeight: 1 }} aria-hidden>🙊</span>} />
                </div>
                <div style={{ flex: 1 }}>
                  <SlideToActivate mode="toggle" value={camOn} onToggle={setCam} statusFill hideLabel arrows={false} tone={camOn ? 'green' : 'red'}
                    ariaLabel={camOn ? 'Turn camera off' : 'Turn camera on'}
                    iconOn={<span style={{ fontSize: 24, lineHeight: 1 }} aria-hidden>👀</span>}
                    iconOff={<span style={{ fontSize: 24, lineHeight: 1 }} aria-hidden>🙈</span>} />
                </div>
              </div>
              <SlideToActivate mode="momentary" reverse tone="red" hideLabel ariaLabel="End call" iconOff={<span style={{ fontSize: 19, fontWeight: 800, lineHeight: 1, color: '#fff' }}>✕</span>} onComplete={onHangup} height={52} />
            </React.Fragment>
          ) : (
            <React.Fragment>
              {idleMode === 'camera' ? (
                <React.Fragment>
                  {capture === 'video' ? (
                    <button className="btn btn-danger btn-block" style={{ height: 54 }} aria-label="Stop & broadcast" onClick={stopVideo}>{I.stop(26)}</button>
                  ) : (
                    <React.Fragment>
                      <div style={{ display: 'flex', gap: 9 }}>
                        <button className="btn btn-primary" style={{ flex: 1, height: 54, opacity: photoCool > 0 ? .5 : 1 }} aria-label="Photo" disabled={photoCool > 0} onClick={takePhoto}>{photoCool > 0 ? <CooldownRing value={photoCool} /> : <span style={{ fontSize: 36, lineHeight: 1 }} aria-hidden>📸</span>}</button>
                        <button className="btn" style={{ flex: 1, height: 54, background: 'var(--amber)', opacity: vidCool > 0 ? .5 : 1 }} aria-label="Video" disabled={vidCool > 0} onClick={startVideo}>{vidCool > 0 ? <CooldownRing value={vidCool} /> : <span style={{ fontSize: 36, lineHeight: 1 }} aria-hidden>🖥️</span>}</button>
                      </div>
                      <button className="btn btn-ghost btn-block" style={{ height: 42 }} aria-label="Back" onClick={backToMenu}><span style={{ fontSize: 24, lineHeight: 1 }} aria-hidden>⬅️</span></button>
                    </React.Fragment>
                  )}
                </React.Fragment>
              ) : (
                <div style={{ display: 'flex', justifyContent: 'space-around', alignItems: 'center', padding: '2px 0 4px' }}>
                  <button aria-label="Call" onClick={() => setIdleMode('challenge')} style={ringStyle('var(--accent)')}>
                    <span style={{ display: 'inline-flex', alignItems: 'center', fontSize: 30, lineHeight: 1 }}>
                      <span aria-hidden>🗣️</span>
                      <span style={{ transform: 'scaleX(-1)', marginLeft: 2 }} aria-hidden>🗣️</span>
                    </span>
                  </button>
                  <button aria-label="Camera" onClick={enterCamera} style={ringStyle('var(--amber)')}><span style={{ fontSize: 38, lineHeight: 1 }} aria-hidden>📷</span></button>
                  <HoldToRecord onStart={onStartRecord} onStop={onStopSend} />
                </div>
              )}
            </React.Fragment>
          )}
        </div>

        <div style={{ padding: '0 14px 12px', flexShrink: 0 }} />
      </div>

      {idleMode === 'challenge' && phase === 'idle' && (
        <div style={{ position: 'absolute', inset: 0, zIndex: 50, background: 'rgba(14,11,20,.9)', backdropFilter: 'blur(3px)', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 24 }}>
          <div style={{ display: 'flex', alignItems: 'center', fontSize: 42 }}>
            <span aria-hidden>🗣️</span>
            <span aria-hidden style={{ transform: 'scaleX(-1)', marginLeft: 2 }}>🗣️</span>
          </div>
          <CallChallenge onComplete={onChallengeCall} />
          <button onClick={backToMenu} aria-label="Back" style={{ width: 56, height: 56, borderRadius: 28, background: 'var(--surface-2)', border: '1px solid var(--border-2)', color: 'var(--muted)', fontSize: 22, cursor: 'pointer', display: 'flex', alignItems: 'center', justifyContent: 'center' }}>⬅️</button>
        </div>
      )}
      {lightbox && (() => {
        const live = mediaItems.find((m) => m.id === lightbox.id) || lightbox;
        return (
          <MediaLightbox
            item={live}
            onClose={() => setLightbox(null)}
            onReact={(mediaId, e) => reactToMedia(mediaId, e)}
            onView={onMarkSeen}
          />
        );
      })()}
    </div>
  );
}

export { KioskApp };
