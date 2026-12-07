// Browser properties app.js reads that TypeScript's DOM types leave out. Types only: nothing here is served.

interface Navigator {
  /** Global Privacy Control (https://privacycg.github.io/gpc-spec/): true when the person has turned it on. */
  readonly globalPrivacyControl?: boolean;
}

interface Window {
  /** Do Not Track as older Safari and Internet Explorer exposed it ("1" when on). */
  readonly doNotTrack?: string | null;
}
