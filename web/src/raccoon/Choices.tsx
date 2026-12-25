import { Artwork } from "../components/Artwork";
import type { Choice } from "./model";

/** The playlists of the newest answer. A press on one is the person's next message. */
export function Choices({ choices, off, pick }: { choices: Choice[]; off: boolean; pick: (ref: string) => void }) {
  return (
    <ul className="sh-raccoon-choices">
      {choices.map(({ ref, name, detail, image_url, spotify_url }) => (
        <li key={ref}>
          <button type="button" aria-disabled={off || undefined} onClick={() => off || pick(ref)}>
            <strong>{name}</strong>{" "}
            {detail && <small>{detail}</small>}
          </button>
          {spotify_url && <Artwork compact name={name} src={image_url} spotifyUrl={spotify_url} />}
        </li>
      ))}
    </ul>
  );
}
