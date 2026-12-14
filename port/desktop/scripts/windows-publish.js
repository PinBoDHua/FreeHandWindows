// Electron Builder removes build configuration from the packaged manifest. Keep the feed for the updater.
const { owner, repo } = require("../../src/freehand/windows-release.json");
// Keep upstream attribution in LICENSE and identify who actually distributes the Windows executables.
const windows = process.platform === "win32";
module.exports = {
  win: {
    publish: [{ provider: "github", owner, repo, releaseType: "draft", channel: "latest" }],
    extraResources: ["../LICENSE", "../THIRD_PARTY_NOTICES.md"].map(from => ({ from, to: from.slice(3) })),
  },
  extraMetadata: {
    freehandWindowsRepository: `${owner}/${repo}`,
    ...(windows && { author: { name: `${repo} contributors` }, homepage: `https://github.com/${owner}/${repo}` }),
  },
};
