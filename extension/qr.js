// Minimal offline QR Code (ISO/IEC 18004, Byte mode, ECC Level L, Versions 1-8) -> inline SVG.
// Zero dependencies, no network requests. Supports up to 192 UTF-8 bytes.
(function (root) {
  "use strict";

  // ECC Level L parameters for Versions 1..8:
  // [totalCodewords, ecCodewordsPerBlock, numBlocksGroup1, dataCodewordsGroup1, numBlocksGroup2, dataCodewordsGroup2]
  const VER_L = [
    null,
    [26, 7, 1, 19, 0, 0],     // V1: 21x21, max 17 bytes
    [44, 10, 1, 34, 0, 0],    // V2: 25x25, max 32 bytes
    [70, 15, 1, 55, 0, 0],    // V3: 29x29, max 53 bytes
    [100, 20, 1, 80, 0, 0],   // V4: 33x33, max 78 bytes
    [134, 26, 1, 108, 0, 0],  // V5: 37x37, max 106 bytes
    [172, 18, 2, 68, 0, 0],   // V6: 41x41, max 134 bytes
    [196, 20, 2, 78, 0, 0],   // V7: 45x45, max 154 bytes
    [242, 24, 2, 97, 0, 0],   // V8: 49x49, max 192 bytes
  ];

  // Alignment pattern center coordinates per version (1..8)
  const ALIGN = [
    null,
    [],
    [6, 18],
    [6, 22],
    [6, 26],
    [6, 30],
    [6, 34],
    [6, 22, 38],
    [6, 24, 42],
  ];

  // Version information bits for V7..V8 (18-bit Golay code)
  const VER_BITS = { 7: 0x07C94, 8: 0x085BC };

  // GF(256) with primitive polynomial 0x11D
  const EXP = new Uint8Array(512);
  const LOG = new Uint8Array(256);
  for (let i = 0, x = 1; i < 255; i++) {
    EXP[i] = x;
    EXP[i + 255] = x;
    LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11D;
  }

  function gfMul(a, b) {
    return a === 0 || b === 0 ? 0 : EXP[LOG[a] + LOG[b]];
  }

  function rsGenerator(deg) {
    let poly = [1];
    for (let i = 0; i < deg; i++) {
      const next = new Array(poly.length + 1).fill(0);
      for (let j = 0; j < poly.length; j++) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], EXP[i]);
      }
      poly = next;
    }
    return poly;
  }

  function rsRemainder(data, ecLen) {
    const gen = rsGenerator(ecLen);
    const rem = new Uint8Array(ecLen);
    for (let i = 0; i < data.length; i++) {
      const factor = data[i] ^ rem[0];
      rem.copyWithin(0, 1);
      rem[ecLen - 1] = 0;
      if (factor !== 0) {
        for (let j = 0; j < ecLen; j++) {
          rem[j] ^= gfMul(gen[j + 1], factor);
        }
      }
    }
    return rem;
  }

  function encodeData(bytes) {
    let ver = 0;
    for (let v = 1; v < VER_L.length; v++) {
      const [, , b1, d1, b2, d2] = VER_L[v];
      const cap = b1 * d1 + b2 * d2;
      // 4 bits mode + 8 bits length + 8*N data bits <= cap*8
      if (bytes.length + 2 <= cap) { ver = v; break; }
    }
    if (!ver) throw new Error("QR payload too long");

    const [, ecLen, b1, d1, b2, d2] = VER_L[ver];
    const totalData = b1 * d1 + b2 * d2;
    const bits = [];
    const pushBits = (val, len) => {
      for (let i = len - 1; i >= 0; i--) bits.push((val >>> i) & 1);
    };
    pushBits(0b0100, 4);           // Byte mode
    pushBits(bytes.length, 8);     // Char count (V1-V9 = 8 bits)
    for (const b of bytes) pushBits(b, 8);

    const capBits = totalData * 8;
    const term = Math.min(4, capBits - bits.length);
    for (let i = 0; i < term; i++) bits.push(0);
    while (bits.length % 8 !== 0) bits.push(0);

    const codewords = [];
    for (let i = 0; i < bits.length; i += 8) {
      let cw = 0;
      for (let j = 0; j < 8; j++) cw = (cw << 1) | bits[i + j];
      codewords.push(cw);
    }
    const pads = [0xEC, 0x11];
    for (let i = 0; codewords.length < totalData; i++) codewords.push(pads[i & 1]);

    // Split into blocks & interleave
    const dataBlocks = [];
    const ecBlocks = [];
    let off = 0;
    for (let i = 0; i < b1; i++) {
      const blk = codewords.slice(off, off + d1); off += d1;
      dataBlocks.push(blk);
      ecBlocks.push(rsRemainder(blk, ecLen));
    }
    for (let i = 0; i < b2; i++) {
      const blk = codewords.slice(off, off + d2); off += d2;
      dataBlocks.push(blk);
      ecBlocks.push(rsRemainder(blk, ecLen));
    }

    const out = [];
    const maxD = Math.max(d1, d2);
    for (let i = 0; i < maxD; i++) {
      for (const blk of dataBlocks) if (i < blk.length) out.push(blk[i]);
    }
    for (let i = 0; i < ecLen; i++) {
      for (const blk of ecBlocks) out.push(blk[i]);
    }
    return { ver, codewords: out };
  }

  function formatBits(mask) {
    // ECC L = 01, 3-bit mask -> 5-bit data
    const data = (0b01 << 3) | mask;
    let rem = data << 10;
    for (let i = 14; i >= 10; i--) {
      if ((rem >>> i) & 1) rem ^= 0x537 << (i - 10);
    }
    return ((data << 10) | rem) ^ 0x5412;
  }

  function makeMatrix(text) {
    const bytes = new TextEncoder().encode(String(text));
    const { ver, codewords } = encodeData(bytes);
    const size = ver * 4 + 17;
    const mod = Array.from({ length: size }, () => new Uint8Array(size));
    const isFn = Array.from({ length: size }, () => new Uint8Array(size));

    const setFn = (r, c, val) => {
      if (r >= 0 && r < size && c >= 0 && c < size) {
        mod[r][c] = val ? 1 : 0;
        isFn[r][c] = 1;
      }
    };

    // Finder patterns + separators
    const finder = (r0, c0) => {
      for (let dr = -1; dr <= 7; dr++) {
        for (let dc = -1; dc <= 7; dc++) {
          const on = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6 && (
            dr === 0 || dr === 6 || dc === 0 || dc === 6 ||
            (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4)
          );
          setFn(r0 + dr, c0 + dc, on);
        }
      }
    };
    finder(0, 0);
    finder(0, size - 7);
    finder(size - 7, 0);

    // Timing patterns
    for (let i = 8; i < size - 8; i++) {
      setFn(6, i, (i & 1) === 0);
      setFn(i, 6, (i & 1) === 0);
    }

    // Alignment patterns
    const coords = ALIGN[ver];
    for (const r of coords) {
      for (const c of coords) {
        if ((r <= 8 && c <= 8) || (r <= 8 && c >= size - 8) || (r >= size - 8 && c <= 8)) continue;
        for (let dr = -2; dr <= 2; dr++) {
          for (let dc = -2; dc <= 2; dc++) {
            setFn(r + dr, c + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1);
          }
        }
      }
    }

    // Reserve format areas + dark module
    for (let i = 0; i < 9; i++) { setFn(8, i, 0); setFn(i, 8, 0); }
    for (let i = 0; i < 8; i++) { setFn(8, size - 1 - i, 0); setFn(size - 1 - i, 8, 0); }
    setFn(size - 8, 8, 1);

    // Version info for V7+
    if (VER_BITS[ver]) {
      const vb = VER_BITS[ver];
      for (let i = 0; i < 18; i++) {
        const bit = (vb >>> i) & 1;
        const a = Math.floor(i / 3), b = size - 11 + (i % 3);
        setFn(a, b, bit);
        setFn(b, a, bit);
      }
    }

    // Place data bits in upward/downward zig-zag columns
    let bitIdx = 0;
    const totalBits = codewords.length * 8;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < size; vert++) {
        const r = (((right + 1) & 2) === 0) ? (size - 1 - vert) : vert;
        for (let j = 0; j < 2; j++) {
          const c = right - j;
          if (!isFn[r][c]) {
            let b = 0;
            if (bitIdx < totalBits) {
              b = (codewords[bitIdx >>> 3] >>> (7 - (bitIdx & 7))) & 1;
              bitIdx++;
            }
            mod[r][c] = b;
          }
        }
      }
    }

    // Pick lowest-penalty mask (0..7)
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

    const writeFormat = (m, mask) => {
      const fb = formatBits(mask);
      const put = (r, c, i) => { m[r][c] = (fb >>> i) & 1; };
      for (let i = 0; i <= 5; i++) put(8, i, 14 - i);
      put(8, 7, 8); put(8, 8, 7); put(7, 8, 6);
      for (let i = 9; i < 15; i++) put(14 - i, 8, 14 - i);
      for (let i = 0; i < 8; i++) put(8, size - 1 - i, i);
      for (let i = 8; i < 15; i++) put(size - 15 + i, 8, i);
    };

    const score = (m) => {
      let pen = 0;
      for (let r = 0; r < size; r++) {
        let run = 1;
        for (let c = 1; c < size; c++) {
          if (m[r][c] === m[r][c - 1]) run++;
          else { if (run >= 5) pen += run - 2; run = 1; }
        }
        if (run >= 5) pen += run - 2;
      }
      for (let c = 0; c < size; c++) {
        let run = 1;
        for (let r = 1; r < size; r++) {
          if (m[r][c] === m[r - 1][c]) run++;
          else { if (run >= 5) pen += run - 2; run = 1; }
        }
        if (run >= 5) pen += run - 2;
      }
      for (let r = 0; r < size - 1; r++) {
        for (let c = 0; c < size - 1; c++) {
          const s = m[r][c] + m[r][c + 1] + m[r + 1][c] + m[r + 1][c + 1];
          if (s === 0 || s === 4) pen += 3;
        }
      }
      return pen;
    };

    let best = null, bestPen = Infinity;
    for (let mask = 0; mask < 8; mask++) {
      const m = mod.map((row) => row.slice());
      const fn = maskFn[mask];
      for (let r = 0; r < size; r++) {
        for (let c = 0; c < size; c++) {
          if (!isFn[r][c] && fn(r, c)) m[r][c] ^= 1;
        }
      }
      writeFormat(m, mask);
      const p = score(m);
      if (p < bestPen) { bestPen = p; best = m; }
    }
    return best;
  }

  function renderSvg(text, quiet = 4) {
    const m = makeMatrix(text);
    const n = m.length;
    const total = n + quiet * 2;
    let d = "";
    for (let r = 0; r < n; r++) {
      for (let c = 0; c < n; c++) {
        if (m[r][c]) d += `M${c + quiet},${r + quiet}h1v1h-1z`;
      }
    }
    return (
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" ` +
      `shape-rendering="crispEdges" role="img" aria-label="Phone remote QR code">` +
      `<rect width="${total}" height="${total}" fill="#ffffff"/>` +
      `<path d="${d}" fill="#0e131a"/></svg>`
    );
  }

  root.LanCastQR = { makeMatrix, renderSvg };
})(typeof globalThis !== "undefined" ? globalThis : window);
