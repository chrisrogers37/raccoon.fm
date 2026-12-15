import { useEffect, useState } from "react";
export function Artwork({
  src,
  name,
  spotifyUrl,
  compact = false,
}: {
  src: string | null;
  name: string;
  spotifyUrl: string;
  compact?: boolean;
}) {
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [src]);
  const destination = new URL(spotifyUrl);
  if (
    destination.protocol !== "https:" ||
    destination.hostname !== "open.spotify.com"
  )
    throw Error("Artwork requires an official Spotify backlink.");
  const logo = (
    <img
      className="sh-spotify-logo"
      src="/images/spotify-logo-white.svg"
      alt="Spotify"
      width="80"
      height="24"
    />
  );
  return (
    <figure
      className={compact ? "sh-artwork sh-artwork-compact" : "sh-artwork"}
      data-spotify-artwork
    >
      <div className="sh-artwork-frame">
        {src && !failed ? (
          <img
            className="sh-artwork-image"
            loading={compact ? "lazy" : undefined}
            src={src}
            alt={name}
            onError={() => setFailed(true)}
          />
        ) : (
          <div
            className="sh-artwork-image sh-artwork-missing"
            role="img"
            aria-label={`No artwork available for ${name}`}
          >
            {compact ? "♫" : "No artwork"}
          </div>
        )}
      </div>
      <figcaption>
        {!compact && logo}
        <a
          aria-label={compact ? `Open ${name} on Spotify` : undefined}
          href={destination.href}
          target="_blank"
          rel="noopener noreferrer"
        >
          {compact ? logo : `Open ${name} on Spotify`}
        </a>
      </figcaption>
    </figure>
  );
}
