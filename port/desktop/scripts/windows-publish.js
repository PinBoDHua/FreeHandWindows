// Electron Builder removes build configuration from the packaged manifest. Keep the feed for the updater.
const { owner, repo } = require("../../src/freehand/windows-release.json");
module.exports = {
  win: { publish: [{ provider: "github", owner, repo, releaseType: "draft", channel: "latest" }] },
  extraMetadata: { freehandWindowsRepository: `${owner}/${repo}` },
};
