import { useEffect, useRef, useState } from 'react';

type Props = {
  artworkUrl: string | null;
  animatedArtworkUrl?: string | null;
  idle: boolean;
};

let cachedH264Support: boolean | null = null;
function supportsH264Video(): boolean {
  if (cachedH264Support !== null) return cachedH264Support;
  if (typeof document === 'undefined' || typeof HTMLMediaElement === 'undefined') return false;
  try {
    const probe = document.createElement('video');
    const can =
      probe.canPlayType?.('video/mp4; codecs="avc1.42E01E"') || probe.canPlayType?.('video/mp4');
    cachedH264Support = can === 'probably' || can === 'maybe';
  } catch {
    cachedH264Support = false;
  }
  return cachedH264Support;
}

function readReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof location === 'undefined') return false;
  const queryReduced = new URLSearchParams(location.search).has('reduceMotion');
  const mediaReduced =
    typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
      : false;
  return queryReduced || mediaReduced;
}

function readDocumentHidden(): boolean {
  if (typeof document === 'undefined') return false;
  return document.visibilityState !== 'visible' || document.hidden;
}

export function ArtworkThumb({ artworkUrl, animatedArtworkUrl = null, idle }: Props) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const [reducedMotion, setReducedMotion] = useState(readReducedMotion);
  const [hidden, setHidden] = useState(readDocumentHidden);
  const [readyUrl, setReadyUrl] = useState<string | null>(null);
  const [failedUrl, setFailedUrl] = useState<string | null>(null);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof document === 'undefined') return;
    const preference =
      typeof window.matchMedia === 'function'
        ? window.matchMedia('(prefers-reduced-motion: reduce)')
        : null;
    const onMotionChange = () => setReducedMotion(readReducedMotion());
    const onVisibility = () => {
      const nextHidden = readDocumentHidden();
      if (nextHidden) videoRef.current?.pause();
      setHidden(nextHidden);
    };
    preference?.addEventListener('change', onMotionChange);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      preference?.removeEventListener('change', onMotionChange);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, []);

  const canRenderVideo = Boolean(
    !idle &&
    animatedArtworkUrl &&
    !reducedMotion &&
    failedUrl !== animatedArtworkUrl &&
    supportsH264Video()
  );

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !canRenderVideo || !animatedArtworkUrl) return;
    if (hidden) {
      video.pause();
    } else {
      const attempt = video.play?.();
      if (attempt && typeof attempt.catch === 'function') {
        attempt.catch(() => {
          // Ignore transient autoplay interruption when playback/visibility changes rapidly.
        });
      }
    }
  }, [canRenderVideo, hidden, animatedArtworkUrl]);

  useEffect(() => {
    const video = videoRef.current;
    return () => {
      if (!video) return;
      try {
        video.pause();
        video.removeAttribute('src');
        video.load();
      } catch {
        // Ignore teardown errors on unmounted media nodes.
      }
    };
  }, [canRenderVideo, animatedArtworkUrl]);

  const markReady = (video: HTMLVideoElement) => {
    if (video.videoWidth > 0 && video.videoHeight > 0 && animatedArtworkUrl) {
      setReadyUrl(animatedArtworkUrl);
    }
  };

  return (
    <div className={`artwork-thumb ${idle ? 'idle-art' : ''}`} aria-hidden="true">
      {artworkUrl ? (
        <img
          src={artworkUrl}
          alt=""
          onLoad={(e) => {
            e.currentTarget.hidden = false;
          }}
          onError={(e) => {
            e.currentTarget.hidden = true;
          }}
        />
      ) : null}
      {canRenderVideo && animatedArtworkUrl ? (
        <video
          key={animatedArtworkUrl}
          ref={videoRef}
          src={animatedArtworkUrl}
          muted
          loop
          playsInline
          autoPlay={!hidden}
          preload="auto"
          data-ready={readyUrl === animatedArtworkUrl ? 'true' : 'false'}
          onLoadedData={(e) => markReady(e.currentTarget)}
          onCanPlay={(e) => markReady(e.currentTarget)}
          onPlaying={(e) => markReady(e.currentTarget)}
          onError={() => setFailedUrl(animatedArtworkUrl)}
        />
      ) : null}
      <span />
      <i />
    </div>
  );
}
