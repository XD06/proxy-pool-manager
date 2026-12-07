/**
 * Minimal pure-JS ISO/IEC 18004 Byte-mode QR Code -> SVG generator.
 * Zero external dependencies so QR export works offline/behind firewalls.
 */
(function (global) {
  "use strict";

  const ALIGN_POS = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
    11: [6, 30, 54],
    12: [6, 32, 58],
    13: [6, 34, 62],
    14: [6, 26, 46, 66],
    15: [6, 26, 48, 70],
    16: [6, 26, 50, 74],
  };

  // Simplified block tables matching EC level L across all blocks uniformly for v1..v16:
  // Wait: versions 6+ sometimes split groups (group1 blocks of size c1, group2 blocks of size c2).
  // Exact group specification [totalData, ecPerBlock, g1Blocks, g1Data, g2Blocks, g2Data]
  const BLOCK_TABLE = {
    1: [19, 7, 1, 19, 0, 0],
    2: [34, 10, 1, 34, 0, 0],
    3: [55, 15, 1, 55, 0, 0],
    4: [80, 20, 1, 80, 0, 0],
    5: [108, 26, 1, 108, 0, 0],
    6: [136, 18, 2, 68, 0, 0],
    7: [156, 20, 2, 78, 0, 0],
    8: [194, 24, 2, 97, 0, 0],
    9: [232, 30, 2, 116, 0, 0],
    10: [274, 18, 2, 68, 2, 69],
    11: [324, 20, 4, 81, 0, 0],
    12: [370, 24, 2, 92, 2, 93],
    13: [428, 26, 4, 107, 0, 0],
    14: [461, 30, 3, 115, 1, 116],
    15: [523, 22, 5, 87, 1, 88],
    16: [589, 24, 5, 98, 1, 99],
    17: [647, 28, 1, 107, 5, 108],
    18: [721, 30, 5, 120, 1, 121],
  };

  ALIGN_POS[17] = [6, 30, 54, 78];
  ALIGN_POS[18] = [6, 30, 56, 82];

  const GF_EXP = new Uint8Array(512);
  const GF_LOG = new Uint8Array(256);
  (function initGF() {
    let x = 1;
    for (let i = 0; i < 255; i += 1) {
      GF_EXP[i] = x;
      GF_LOG[x] = i;
      x <<= 1;
      if (x & 0x100) x ^= 0x11d;
    }
    for (let i = 255; i < 512; i += 1) GF_EXP[i] = GF_EXP[i - 255];
  })();

  function gfMul(a, b) {
    if (a === 0 || b === 0) return 0;
    return GF_EXP[GF_LOG[a] + GF_LOG[b]];
  }

  function rsGenerator(degree) {
    let poly = [1];
    for (let i = 0; i < degree; i += 1) {
      const next = new Array(poly.length + 1).fill(0);
      const root = GF_EXP[i];
      for (let j = 0; j < poly.length; j += 1) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], root);
      }
      poly = next;
    }
    return poly;
  }

  function rsRemainder(data, ecCount) {
    const gen = rsGenerator(ecCount);
    const res = new Uint8Array(data.length + ecCount);
    res.set(data);
    for (let i = 0; i < data.length; i += 1) {
      const coef = res[i];
      if (coef === 0) continue;
      for (let j = 0; j < gen.length; j += 1) {
        res[i + j] ^= gfMul(gen[j], coef);
      }
    }
    return Array.from(res.slice(data.length));
  }

  function encodeData(bytes) {
    const len = bytes.length;
    let version = 0;
    for (let v = 1; v <= 18; v += 1) {
      const cap = BLOCK_TABLE[v][0];
      const headerBits = v <= 9 ? 12 : 20;
      const neededBytes = Math.ceil((headerBits + len * 8) / 8);
      if (neededBytes <= cap) {
        version = v;
        break;
      }
    }
    if (!version) throw new Error("URI 过长，超出二维码容量");
    const [totalData, ecPerBlock, g1Count, g1Size, g2Count, g2Size] = BLOCK_TABLE[version];
    const bits = [];
    const pushBits = (val, count) => {
      for (let i = count - 1; i >= 0; i -= 1) bits.push((val >>> i) & 1);
    };
    pushBits(0b0100, 4); // Byte mode
    pushBits(len, version <= 9 ? 8 : 16);
    for (const b of bytes) pushBits(b, 8);
    const maxBits = totalData * 8;
    pushBits(0, Math.min(4, maxBits - bits.length));
    while (bits.length % 8 !== 0) bits.push(0);
    const dataWords = [];
    for (let i = 0; i < bits.length; i += 8) {
      let byte = 0;
      for (let b = 0; b < 8; b += 1) byte = (byte << 1) | bits[i + b];
      dataWords.push(byte);
    }
    const pads = [0xec, 0x11];
    let p = 0;
    while (dataWords.length < totalData) {
      dataWords.push(pads[p & 1]);
      p += 1;
    }

    const blocks = [];
    const ecBlocks = [];
    let offset = 0;
    for (let i = 0; i < g1Count; i += 1) {
      const blk = dataWords.slice(offset, offset + g1Size);
      offset += g1Size;
      blocks.push(blk);
      ecBlocks.push(rsRemainder(blk, ecPerBlock));
    }
    for (let i = 0; i < g2Count; i += 1) {
      const blk = dataWords.slice(offset, offset + g2Size);
      offset += g2Size;
      blocks.push(blk);
      ecBlocks.push(rsRemainder(blk, ecPerBlock));
    }

    const interleaved = [];
    const maxDataLen = Math.max(g1Size, g2Size);
    for (let i = 0; i < maxDataLen; i += 1) {
      for (const blk of blocks) {
        if (i < blk.length) interleaved.push(blk[i]);
      }
    }
    for (let i = 0; i < ecPerBlock; i += 1) {
      for (const ec of ecBlocks) interleaved.push(ec[i]);
    }
    return { version, codewords: interleaved };
  }

  function bch15_5(data) {
    let rem = data << 10;
    const gen = 0b10100110111;
    for (let i = 14; i >= 10; i -= 1) {
      if ((rem >>> i) & 1) rem ^= gen << (i - 10);
    }
    return ((data << 10) | rem) ^ 0b101010000010010;
  }

  function bch18_6(version) {
    let rem = version << 12;
    const gen = 0b1111100100101;
    for (let i = 17; i >= 12; i -= 1) {
      if ((rem >>> i) & 1) rem ^= gen << (i - 12);
    }
    return (version << 12) | rem;
  }

  function buildMatrix(version, codewords) {
    const size = version * 4 + 17;
    const grid = Array.from({ length: size }, () => new Int8Array(size));
    const fixed = Array.from({ length: size }, () => new Uint8Array(size));

    const setFixed = (r, c, val) => {
      if (r < 0 || c < 0 || r >= size || c >= size) return;
      grid[r][c] = val ? 1 : 0;
      fixed[r][c] = 1;
    };

    const drawFinder = (tr, tc) => {
      for (let dr = -1; dr <= 7; dr += 1) {
        for (let dc = -1; dc <= 7; dc += 1) {
          const r = tr + dr;
          const c = tc + dc;
          if (r < 0 || c < 0 || r >= size || c >= size) continue;
          const inside = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
          const border = dr === 0 || dr === 6 || dc === 0 || dc === 6;
          const center = dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4;
          setFixed(r, c, inside && (border || center) ? 1 : 0);
        }
      }
    };

    drawFinder(0, 0);
    drawFinder(0, size - 7);
    drawFinder(size - 7, 0);

    const align = ALIGN_POS[version] || [];
    for (const r of align) {
      for (const c of align) {
        if (fixed[r][c]) continue;
        for (let dr = -2; dr <= 2; dr += 1) {
          for (let dc = -2; dc <= 2; dc += 1) {
            const dark = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
            setFixed(r + dr, c + dc, dark ? 1 : 0);
          }
        }
      }
    }

    for (let i = 8; i < size - 8; i += 1) {
      if (!fixed[6][i]) setFixed(6, i, i % 2 === 0 ? 1 : 0);
      if (!fixed[i][6]) setFixed(i, 6, i % 2 === 0 ? 1 : 0);
    }
    setFixed(size - 8, 8, 1); // Dark module

    // Reserve format areas
    for (let i = 0; i < 9; i += 1) {
      if (!fixed[8][i]) setFixed(8, i, 0);
      if (!fixed[i][8]) setFixed(i, 8, 0);
    }
    for (let i = 0; i < 8; i += 1) {
      if (!fixed[8][size - 1 - i]) setFixed(8, size - 1 - i, 0);
      if (!fixed[size - 1 - i][8]) setFixed(size - 1 - i, 8, 0);
    }

    if (version >= 7) {
      const bits = bch18_6(version);
      for (let i = 0; i < 18; i += 1) {
        const bit = (bits >>> i) & 1;
        const r = Math.floor(i / 3);
        const c = size - 11 + (i % 3);
        setFixed(r, c, bit);
        setFixed(c, r, bit);
      }
    }

    // Place data bits zigzag
    const allBits = [];
    for (const cw of codewords) {
      for (let b = 7; b >= 0; b -= 1) allBits.push((cw >>> b) & 1);
    }
    let bitIdx = 0;
    let upward = true;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let i = 0; i < size; i += 1) {
        const r = upward ? size - 1 - i : i;
        for (const c of [right, right - 1]) {
          if (!fixed[r][c]) {
            grid[r][c] = bitIdx < allBits.length ? allBits[bitIdx] : 0;
            bitIdx += 1;
          }
        }
      }
      upward = !upward;
    }

    const maskFns = [
      (r, c) => (r + c) % 2 === 0,
      (r) => r % 2 === 0,
      (_r, c) => c % 3 === 0,
      (r, c) => (r + c) % 3 === 0,
      (r, c) => (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0,
      (r, c) => ((r * c) % 2) + ((r * c) % 3) === 0,
      (r, c) => (((r * c) % 2) + ((r * c) % 3)) % 2 === 0,
      (r, c) => (((r + c) % 2) + ((r * c) % 3)) % 2 === 0,
    ];

    const applyMaskAndFormat = (maskId) => {
      const mGrid = grid.map((row) => new Int8Array(row));
      const fn = maskFns[maskId];
      for (let r = 0; r < size; r += 1) {
        for (let c = 0; c < size; c += 1) {
          if (!fixed[r][c] && fn(r, c)) mGrid[r][c] ^= 1;
        }
      }
      // EC level L = 01
      const fmt = bch15_5((0b01 << 3) | maskId);
      for (let i = 0; i < 6; i += 1) mGrid[8][i] = (fmt >>> (14 - i)) & 1;
      mGrid[8][7] = (fmt >>> 8) & 1;
      mGrid[8][8] = (fmt >>> 7) & 1;
      mGrid[7][8] = (fmt >>> 6) & 1;
      for (let i = 0; i < 6; i += 1) mGrid[5 - i][8] = (fmt >>> (5 - i)) & 1;
      for (let i = 0; i < 8; i += 1) mGrid[8][size - 1 - i] = (fmt >>> i) & 1;
      for (let i = 0; i < 7; i += 1) mGrid[size - 1 - i][8] = (fmt >>> (14 - i)) & 1;
      return mGrid;
    };

    const penaltyScore = (m) => {
      let score = 0;
      for (let r = 0; r < size; r += 1) {
        let run = 1;
        for (let c = 1; c < size; c += 1) {
          if (m[r][c] === m[r][c - 1]) run += 1;
          else {
            if (run >= 5) score += 3 + (run - 5);
            run = 1;
          }
        }
        if (run >= 5) score += 3 + (run - 5);
      }
      for (let c = 0; c < size; c += 1) {
        let run = 1;
        for (let r = 1; r < size; r += 1) {
          if (m[r][c] === m[r - 1][c]) run += 1;
          else {
            if (run >= 5) score += 3 + (run - 5);
            run = 1;
          }
        }
        if (run >= 5) score += 3 + (run - 5);
      }
      for (let r = 0; r < size - 1; r += 1) {
        for (let c = 0; c < size - 1; c += 1) {
          const v = m[r][c];
          if (v === m[r + 1][c] && v === m[r][c + 1] && v === m[r + 1][c + 1]) score += 3;
        }
      }
      return score;
    };

    let bestGrid = null;
    let bestScore = Infinity;
    for (let mask = 0; mask < 8; mask += 1) {
      const candidate = applyMaskAndFormat(mask);
      const score = penaltyScore(candidate);
      if (score < bestScore) {
        bestScore = score;
        bestGrid = candidate;
      }
    }
    return bestGrid;
  }

  function renderQrSvg(text, pixelSize = 220) {
    const encoder = new TextEncoder();
    const bytes = encoder.encode(String(text || ""));
    const { version, codewords } = encodeData(bytes);
    const matrix = buildMatrix(version, codewords);
    const n = matrix.length;
    const quiet = 2;
    const total = n + quiet * 2;
    let d = "";
    for (let r = 0; r < n; r += 1) {
      for (let c = 0; c < n; c += 1) {
        if (matrix[r][c]) {
          d += `M${c + quiet},${r + quiet}h1v1h-1z`;
        }
      }
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" width="${pixelSize}" height="${pixelSize}" role="img" aria-label="QR Code" shape-rendering="crispEdges"><rect width="${total}" height="${total}" fill="#ffffff"/><path d="${d}" fill="#0f172a"/></svg>`;
  }

  global.renderQrSvg = renderQrSvg;
})(typeof window !== "undefined" ? window : globalThis);
