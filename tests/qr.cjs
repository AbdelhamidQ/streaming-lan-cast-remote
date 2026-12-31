const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { execFileSync } = require("node:child_process");

const ctx = { TextEncoder };
vm.runInNewContext(fs.readFileSync(__dirname + "/../extension/qr.js", "utf8"), ctx);

const samples = [
  "http://192.168.1.42:9989/remote#pair=0123456789abcdef0123456789abcdef",
  "https://my-laptop.tail9999.ts.net:8445/remote#pair=abcdef0123456789abcdef0123456789",
  "http://10.0.0.5:9989/remote",
];

for (const payload of samples) {
  const m = ctx.LanCastQR.makeMatrix(payload);
  assert.ok(m.length >= 21 && m.length <= 49, "valid QR version dimension");
  const svg = ctx.LanCastQR.renderSvg(payload, 3);
  assert.ok(svg.startsWith("<svg ") && svg.endsWith("</svg>"), "valid SVG output");
  assert.ok(svg.includes('fill="#ffffff"') && svg.includes('fill="#0e131a"'));
}

// If libqrencode is available, verify bit-for-bit parity after unmasking
let hasQr = false;
try { execFileSync("qrencode", ["-V"], { stdio: "ignore" }); hasQr = true; } catch {}
if (hasQr) {
  const payload = samples[0];
  const mine = ctx.LanCastQR.makeMatrix(payload);
  const refRaw = execFileSync("qrencode", ["-8", "-l", "L", "-m", "0", "-t", "ASCII", payload], { encoding: "utf8" });
  const ref = refRaw.trim().split("\n").map((line) => {
    const row = [];
    for (let i = 0; i < line.length; i += 2) row.push(line[i] === "#" ? 1 : 0);
    return row;
  });
  assert.equal(mine.length, ref.length);
  const n = mine.length;
  const getMask = (m) => ((m[8][2] << 2) | (m[8][3] << 1) | m[8][4]) ^ 0b101;
  const maskFn = [
    (r, c) => ((r + c) % 2) === 0,
    (r, c) => (r % 2) === 0,
    (r, c) => (c % 3) === 0,
    (r, c) => ((r + c) % 3) === 0,
    (r, c) => ((Math.floor(r / 2) + Math.floor(c / 3)) % 2) === 0,
    (r, c) => (((r * c) % 2) + ((r * c) % 3)) === 0,
    (r, c) => ((((r * c) % 2) + ((r * c) % 3)) % 2) === 0,
    (r, c) => ((((r + c) % 2) + ((r * c) % 3)) % 2) === 0,
  ];
  const mA = getMask(mine), mB = getMask(ref);
  const isFmt = (r, c) => (r === 8 && (c <= 8 || c >= n - 8)) || (c === 8 && (r <= 8 || r >= n - 8));
  const isFn = (r, c) => isFmt(r, c) || r === 6 || c === 6 || (r < 9 && c < 9) || (r < 9 && c >= n - 8) || (r >= n - 8 && c < 9) || (Math.abs(r - 26) <= 2 && Math.abs(c - 26) <= 2);
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (isFmt(r, c)) continue;
      const a = mine[r][c] ^ (!isFn(r, c) && maskFn[mA](r, c) ? 1 : 0);
      const b = ref[r][c] ^ (!isFn(r, c) && maskFn[mB](r, c) ? 1 : 0);
      assert.equal(a, b, `QR mismatch at (${r},${c})`);
    }
  }
}

console.log("QR code SVG & parity tests passed");
