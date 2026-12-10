import { useState, useEffect, useRef } from "react";
import API from "../../api";
import AppIcon from "./AppIcon";

// Images already loaded in this session, shared by every ScanImage, so reopening
// a list (e.g. Scan History) shows them instantly instead of downloading again.
// key: `${scanId}:${size}` -> Promise<{ status, src }>
const imageCache = new Map();

const loadImage = (scanId, size) => {
  const key = `${scanId}:${size}`;
  if (!imageCache.has(key)) {
    const request = API.get(`/scans/${scanId}/image`, {
      responseType: "blob",
      params: size === "thumb" ? { size: "thumb" } : undefined,
    })
      .then((res) => ({ status: "ok", src: URL.createObjectURL(res.data) }))
      .catch((err) => {
        imageCache.delete(key); // don't remember failures; try again next time
        return { status: err.response?.status === 410 ? "deleted" : "error", src: "" };
      });
    imageCache.set(key, request);
  }
  return imageCache.get(key);
};

const forgetEntry = (key) => {
  const entry = imageCache.get(key);
  imageCache.delete(key);
  entry?.then(({ src }) => src && URL.revokeObjectURL(src));
};

// Call after a photo is deleted so the old picture isn't shown from memory.
export const forgetScanImage = (scanId) => {
  forgetEntry(`${scanId}:thumb`);
  forgetEntry(`${scanId}:full`);
};

// Call on logout or "delete all my photos".
export const clearScanImageCache = () => {
  [...imageCache.keys()].forEach(forgetEntry);
};

// size: "thumb" (small, fast — for lists) or "full" (original photo)
export default function ScanImage({ scanId, size = "full", alt = "Skin scan", className, style }) {
  const [state, setState] = useState({ status: "loading", src: "" });
  const [shouldLoad, setShouldLoad] = useState(false);
  const imageRef = useRef(null);

  useEffect(() => {
    // Already in memory: show it straight away, no need to wait for scrolling.
    if (imageCache.has(`${scanId}:${size}`)) {
      setShouldLoad(true);
      return undefined;
    }
    const node = imageRef.current;
    if (!node) return undefined;
    if (!("IntersectionObserver" in window)) {
      setShouldLoad(true);
      return undefined;
    }

    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) {
        setShouldLoad(true);
        observer.disconnect();
      }
    }, { rootMargin: "400px" });
    observer.observe(node);
    return () => observer.disconnect();
  }, [scanId, size]);

  useEffect(() => {
    if (!scanId || !shouldLoad) return undefined;
    let cancelled = false;
    loadImage(scanId, size).then((result) => {
      if (!cancelled) setState(result);
    });
    return () => {
      cancelled = true;
    };
  }, [scanId, size, shouldLoad]);

  const box = {
    display: "flex",
    flexDirection: "column",
    alignItems: "center",
    justifyContent: "center",
    gap: "0.25rem",
    background: "var(--bg)",
    border: "1px dashed var(--border)",
    borderRadius: 8,
    color: "var(--text3)",
    fontSize: "0.72rem",
    textAlign: "center",
    padding: "0.5rem",
    ...style,
  };

  if (state.status === "loading") {
    return <div ref={imageRef} className={className} style={box}><AppIcon name="clock" /></div>;
  }

  if (state.status === "deleted") {
    return (
      <div ref={imageRef} className={className} style={box}>
        <span style={{ fontSize: "1.2rem" }}><AppIcon name="trash" /></span>
        <span>Image deleted<br />by patient</span>
      </div>
    );
  }

  if (state.status === "error") {
    return (
      <div className={className} style={box}>
        <span style={{ fontSize: "1.2rem" }}><AppIcon name="alert" /></span>
        <span>Unavailable</span>
      </div>
    );
  }

  return <img src={state.src} alt={alt} className={className} style={style} decoding="async" />;
}
