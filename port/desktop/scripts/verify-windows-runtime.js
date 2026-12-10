const fs = require("node:fs");
const path = require("node:path");
const { Arch } = require("builder-util");

module.exports = ({ electronPlatformName, appOutDir, arch }) => {
  if (electronPlatformName !== "win32") return;
  const runtime = path.join(appOutDir, "resources", "freehand", "freehand.exe");
  const image = fs.readFileSync(runtime);
  const header = image.readUInt32LE(0x3c);
  const expected = { [Arch.x64]: 0x8664, [Arch.arm64]: 0xaa64 }[arch];
  if (!expected || image.readUInt32LE(header) !== 0x4550 || image.readUInt16LE(header + 4) !== expected) {
    throw new Error(`The bundled CLI must be a native Windows ${Arch[arch]} executable.`);
  }
};
