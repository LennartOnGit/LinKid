/* callapp.jsx — LinKid minimal parent call page.

   The parent operates entirely through Telegram; a call is a tokenized link that
   opens this page (no gallery, no home). It joins the singleton call room and
   exposes only the in-call controls: mic, camera, flip, hang up. */

import {
  StatusStrip, CallScreen, WeakSignalBanner, CtrlBtn, I, avatarFor,
} from './media.jsx';

function CenterPane({ bg, children }) {
  return (
    <div style={{
      position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column',
      alignItems: 'center', justifyContent: 'center', gap: 18, background: bg,
    }}>{children}</div>
  );
}

function CallApp(p) {
  const { phase, mode, micOn, camOn, setMic, setCam, callIncoming,
          onJoin, onHangup, onFlipCamera,
          localStream, remoteStream,
          peerOnline, netOnline, serverOnline,
          weakSignal, weakReason, declineReason,
          selfPerson, remotePerson } = p;
  const inCall = phase === 'connected';
  const calling = phase === 'calling';
  // 'waiting' = the kid hung up mid-call but the room is held open for them to return
  // (vs 'calling' = dialing out / connecting).
  const waiting = phase === 'waiting';
  const declined = phase === 'declined';

  const endedTitle =
    declineReason === 'no_answer' ? 'No answer'
    : declineReason === 'declined' ? 'Call declined'
    : declineReason === 'no_mic' ? 'Microphone needed'
    : 'Call ended';
  const endedSubtitle =
    declineReason === 'no_answer' ? `${remotePerson.name} didn't answer.`
    : declineReason === 'declined' ? `${remotePerson.name} declined the call.`
    : declineReason === 'no_mic' ? "Your microphone isn't available — check this browser's permissions."
    : '';

  return (
    <div className="screen">
      <div className="fl-body">
        <StatusStrip mic={micOn} cam={camOn} network={netOnline} server={!!serverOnline} peer={peerOnline} />
        <div className="media-stage">
          {inCall ? (
            <React.Fragment>
              <CallScreen mode={mode} remote={remotePerson} self={selfPerson}
                remoteCamOn selfCamOn={camOn}
                remoteStream={remoteStream} localStream={localStream} />
              {weakSignal && <WeakSignalBanner reason={weakReason} showText />}
            </React.Fragment>
          ) : (calling || waiting) ? (
            <CenterPane bg="radial-gradient(110% 90% at 50% 35%, #243044, #0e141c)">
              <div style={{ position: 'relative', width: 96, height: 96 }}>
                <div style={{ position: 'absolute', inset: 0, borderRadius: '50%', background: 'rgba(255,255,255,.2)', animation: 'pulseRing 1.8s ease-out infinite' }} />
                <div style={{ position: 'absolute', inset: 0, borderRadius: '50%', background: 'rgba(255,255,255,.16)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 46, fontWeight: 700 }}>{avatarFor(remotePerson.name)}</div>
              </div>
              <div style={{ textAlign: 'center' }}>
                <div style={{ fontSize: 18, fontWeight: 700 }}>
                  {waiting ? `${remotePerson.name} stepped away` : `Calling ${remotePerson.name}…`}
                </div>
                <div style={{ fontSize: 13, color: 'var(--muted)', marginTop: 4 }}>
                  {waiting ? 'Waiting for them to come back…' : (peerOnline ? 'connecting…' : 'waiting for answer…')}
                </div>
              </div>
            </CenterPane>
          ) : declined ? (
            <CenterPane bg="radial-gradient(110% 90% at 50% 35%, #2a2030, #14101a)">
              <div style={{ width: 96, height: 96, borderRadius: '50%', background: 'rgba(255,255,255,.12)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 46 }}>{avatarFor(remotePerson.name)}</div>
              <div style={{ textAlign: 'center' }}>
                <div style={{ fontSize: 18, fontWeight: 700 }}>{endedTitle}</div>
                {endedSubtitle && <div style={{ fontSize: 13, color: 'var(--muted)', marginTop: 4, maxWidth: 280 }}>{endedSubtitle}</div>}
              </div>
            </CenterPane>
          ) : (
            <CenterPane bg="radial-gradient(110% 90% at 50% 35%, #1c2a3a, #0e141c)">
              <div style={{ width: 104, height: 104, borderRadius: '50%', background: 'rgba(255,255,255,.14)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 50, fontWeight: 700, animation: callIncoming ? 'ringShake 1s ease-in-out infinite' : 'none' }}>{avatarFor(remotePerson.name)}</div>
              <div style={{ textAlign: 'center' }}>
                <div style={{ fontSize: 19, fontWeight: 700 }}>{callIncoming ? `${remotePerson.name} is calling` : `Call ${remotePerson.name}`}</div>
                <div style={{ fontSize: 13, color: 'var(--muted)', marginTop: 4, maxWidth: 280 }}>{callIncoming ? 'Tap below to answer.' : 'Tap below to start.'} Your browser will ask for camera &amp; microphone.</div>
              </div>
            </CenterPane>
          )}
        </div>

        {inCall ? (
          <div style={{ display: 'flex', justifyContent: 'center', gap: 18, paddingTop: 4 }}>
            <CtrlBtn on={micOn} onClick={() => setMic(!micOn)} label={micOn ? 'Mic on' : 'Muted'} iconOn={I.mic(22, '#1a1c1f')} iconOff={I.micOff(22, '#fff')} />
            <CtrlBtn on={camOn} onClick={() => setCam(!camOn)} label={camOn ? 'Camera' : 'Cam off'} iconOn={I.cam(22, '#1a1c1f')} iconOff={I.camOff(22, '#fff')} />
            <CtrlBtn on onClick={() => onFlipCamera && onFlipCamera()} label="Flip"
              iconOn={<span style={{ fontSize: 22, color: '#1a1c1f' }} aria-hidden>🔄</span>}
              iconOff={<span style={{ fontSize: 22, color: '#1a1c1f' }} aria-hidden>🔄</span>} />
            <CtrlBtn danger on onClick={onHangup} label="End" iconOn={I.phoneDown(22, '#fff')} iconOff={I.phoneDown(22, '#fff')} />
          </div>
        ) : (calling || waiting) ? (
          <button className="btn btn-danger btn-block" style={{ height: 52 }} onClick={onHangup}>{I.phoneDown(18)} {waiting ? 'End' : 'Cancel'}</button>
        ) : (
          <button className="btn btn-primary btn-block" style={{ height: 54, fontSize: 16 }} onClick={() => onJoin()}>
            {I.phone(19)} {declined ? 'Call again' : callIncoming ? 'Answer call' : `Call ${remotePerson.name}`}
          </button>
        )}
      </div>
    </div>
  );
}

export { CallApp };
