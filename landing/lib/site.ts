export const REPO = "lucasrucu/rapid-pdf";

/** Publish both assets on this tag when deploying a version change. */
export const VERSION = "2.1.0";

const releases = `https://github.com/${REPO}/releases`;
const releaseDownloads = `${releases}/download/v${VERSION}`;

export const LINKS = {
  github: `https://github.com/${REPO}`,
  releasesLatest: `${releases}/latest`,
  releaseNotes: `${releases}/tag/v${VERSION}`,
  // The AGPL grants rights to whoever receives the BINARY, so the site that
  // hands out the binary is where the licence and the source have to be
  // reachable. The footer links both.
  license: `https://github.com/${REPO}/blob/main/LICENSE`,
  downloadInstaller: `${releaseDownloads}/rapid-pdf-setup-${VERSION}.exe`,
  downloadPortable: `${releaseDownloads}/rapid-pdf-${VERSION}-portable.zip`,
};

// WHO BUILT IT, AND HOW TO REACH HIM. Added 2026-09-07: the site shipped with
// no name on it at all, so a visitor who liked the tool had nowhere to go.
//
// Every channel below is already published on qori.land. Do not add one that
// is not, and do not put a phone number or a postal address here.
export const MAKER = {
  name: "Lucas Ruiz",
  initials: "LR",
  // His own line from the hub, kept word for word so the properties agree.
  blurb: "I build AI agents and automations that kill manual work.",
  site: "https://qori.land",
  email: "lucasruiz1336@gmail.com",
  linkedin: "https://www.linkedin.com/in/lucasrucu/",
};

export const SITE = {
  name: "Rapid PDF",
  tagline: "Review large PDFs and engineering drawings.",
  description:
    "Zoom into A1 drawings, navigate by bookmark, and mark up PDFs with arrows and reusable styles. Organize pages across tabs and make scans searchable with on-demand OCR on Windows.",
  version: VERSION,
};
