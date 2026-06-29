/* slider.jsx — slide-to-activate control (requires a drag) */

const TONES = {
  accent: { fill: 'var(--accent)',  knob: 'var(--accent)',  tx: '#cfe0ff' },
  green:  { fill: '#177a4a',        knob: '#1f9d5f',        tx: '#a7f0c9' },
  red:    { fill: 'var(--red)',     knob: 'var(--red-strong)', tx: '#f3b9b3' },
  neutral:{ fill: 'var(--surface-3)', knob: '#7c828b',      tx: '#aab0b8' },
};

function Chevrons({ color }) {
  return (
    <span style={{ display: 'inline-flex', gap: 1 }}>
      {[0, 1, 2].map(i => (
        <svg key={i} width="8" height="13" viewBox="0 0 8 13" style={{ opacity: .3 + i * 0.25 }}>
          <path d="M1 1l5 5.5L1 12" stroke={color} strokeWidth="2" fill="none" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
      ))}
    </span>
  );
}

function SlideToActivate({
  mode = 'toggle', value = false, onToggle, onComplete,
  labelOff = 'Slide on', labelOn = 'On', tone = 'accent',
  iconOff, iconOn, height = 46,
  statusFill = false, hideLabel = false, arrows = true, reverse = false,
  ariaLabel,
}) {
  const trackRef = React.useRef(null);
  const [drag, setDrag] = React.useState(null);
  const [x, setX] = React.useState(0);
  const xRef = React.useRef(0);
  const dragRef = React.useRef(null);
  const [trackW, setTrackW] = React.useState(0);
  const setKnob = (nx) => { xRef.current = nx; setX(nx); };
  const t = TONES[tone] || TONES.accent;
  const KNOB = height - 10, PAD = 5;

  const maxX = () => Math.max(0, trackW - KNOB - PAD * 2);
  const restX = () => (mode === 'toggle' ? (value ? maxX() : 0) : (reverse ? maxX() : 0));

  const cb = React.useRef({});
  cb.current = { onComplete, onToggle };

  React.useLayoutEffect(() => {
    const el = trackRef.current;
    if (!el) return;
    const update = () => setTrackW(el.clientWidth);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // useLayoutEffect avoids an empty→full flash on reverse sliders.
  React.useLayoutEffect(() => {
    if (dragRef.current) return;
    if (trackW === 0) return;
    const max = Math.max(0, trackW - KNOB - PAD * 2);
    const rx = mode === 'toggle' ? (value ? max : 0) : (reverse ? max : 0);
    xRef.current = rx;
    setX(rx);
  }, [trackW, mode, value, reverse]);
  React.useEffect(() => {
    const onMove = (e) => {
      const d = dragRef.current;
      if (!d) return;
      if (e.cancelable) e.preventDefault();
      const px = (e.touches ? e.touches[0].clientX : e.clientX);
      setKnob(Math.min(maxX(), Math.max(0, d.base + (px - d.startX))));
    };
    const onUp = () => {
      if (!dragRef.current) return;
      const m = maxX(), cur = xRef.current;
      if (mode === 'momentary') {
        const passed = reverse ? cur < m * 0.28 : cur > m * 0.72;
        if (passed) { cb.current.onComplete && cb.current.onComplete(); }
        setKnob(reverse ? maxX() : 0);
      } else {
        const turningOn = !value && cur > m * 0.5;
        const turningOff = value && cur < m * 0.5;
        if (turningOn || turningOff) { cb.current.onToggle && cb.current.onToggle(!value); }
        else setKnob(restX());
      }
      dragRef.current = null;
      setDrag(null);
    };
    window.addEventListener('mousemove', onMove);
    window.addEventListener('touchmove', onMove, { passive: false });
    window.addEventListener('mouseup', onUp);
    window.addEventListener('touchend', onUp);
    return () => {
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('touchmove', onMove);
      window.removeEventListener('mouseup', onUp);
      window.removeEventListener('touchend', onUp);
    };
    // `reverse` must be a dep: if it flips while this instance is reused, a stale
    // onUp would test the wrong threshold and never fire onComplete.
  }, [value, mode, trackW, reverse]);

  const start = (e) => {
    const px = (e.touches ? e.touches[0].clientX : e.clientX);
    dragRef.current = { startX: px, base: xRef.current };
    setDrag(dragRef.current);
  };

  // Enter/Space for keyboard and iOS Switch Control / VoiceOver accessibility.
  const activate = () => {
    if (mode === 'momentary') cb.current.onComplete && cb.current.onComplete();
    else cb.current.onToggle && cb.current.onToggle(!value);
  };
  const onKeyDown = (e) => {
    if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
      e.preventDefault();
      activate();
    }
  };

  const active = mode === 'toggle' ? value : false;
  const m = maxX() || 1;
  const prog = Math.min(1, x / m);
  const label = active ? labelOn : labelOff;
  const icon = active ? (iconOn || iconOff) : iconOff;

  const fillW = (statusFill || active) ? '100%' : `${PAD + x + KNOB}px`;
  const showFill = statusFill || active || reverse || x > 4;

  return (
    <div
      ref={trackRef}
      role="button"
      tabIndex={0}
      aria-label={ariaLabel || (active ? labelOn : labelOff)}
      aria-pressed={mode === 'toggle' ? !!value : undefined}
      onKeyDown={onKeyDown}
      onMouseDown={start}
      onTouchStart={start}
      style={{
        position: 'relative', height, borderRadius: height / 2,
        background: 'var(--surface-2)', border: `1px solid ${active ? t.fill : 'var(--border)'}`, overflow: 'hidden',
        cursor: 'grab', touchAction: 'none', userSelect: 'none', WebkitUserSelect: 'none',
        transition: 'border-color .15s',
      }}
    >
      {showFill && (
        <div style={{
          position: 'absolute', left: 0, top: 0, bottom: 0, width: fillW,
          background: t.fill,
          borderRadius: height / 2,
          transition: drag ? 'none' : 'width .22s cubic-bezier(.3,1.2,.5,1)',
        }} />
      )}
      <div style={{
        position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center',
        gap: 8, fontSize: 14, fontWeight: 650,
        color: (active || prog > 0.45) ? '#fff' : t.tx,
        paddingLeft: KNOB * 0.4, pointerEvents: 'none', transition: 'color .15s',
      }}>
        <span>{!active && mode !== 'toggle' && ' '}</span>
        {!hideLabel && <span>{label}</span>}
        {arrows && !active && <span style={{ display: 'inline-flex', transform: reverse ? 'scaleX(-1)' : 'none' }}><Chevrons color={statusFill ? '#fff' : t.tx} /></span>}
      </div>
      <div style={{
        position: 'absolute', top: PAD, left: PAD + x, width: KNOB, height: KNOB,
        borderRadius: '50%',
        background: (statusFill || active) ? '#fff' : t.knob,
        boxShadow: '0 2px 6px rgba(0,0,0,.45)',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        transition: drag ? 'none' : 'left .22s cubic-bezier(.3,1.2,.5,1)',
        color: (statusFill || active) ? t.knob : '#fff',
      }}>
        {icon}
      </div>
    </div>
  );
}

export { SlideToActivate };
