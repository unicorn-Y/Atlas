/**
 * Deterministic byte encodings and digests used by the packer, the guard, and
 * the generated worker bootstrap. No dependency beyond the platform's Web
 * Crypto implementation.
 */

const BYTE_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
const SHA256_PATTERN = /^[0-9a-f]{64}$/u;

/** Serialize a JSON value, rejecting values that JSON cannot represent. */
export function stringifyJson(value: unknown): string {
  const encoded = JSON.stringify(value);
  if (encoded === undefined) throw new Error('value cannot be encoded as JSON');
  return encoded;
}

/** Lower-case hex for a byte array. */
export function bytesToHex(bytes: Uint8Array): string {
  let encoded = '';
  for (const byte of bytes) encoded += byte.toString(16).padStart(2, '0');
  return encoded;
}

/** Standard base64 without a data-URL prefix. */
export function bytesToBase64(bytes: Uint8Array): string {
  let encoded = '';
  for (let index = 0; index < bytes.length; index += 3) {
    const first = bytes[index] ?? 0;
    const second = index + 1 < bytes.length ? bytes[index + 1] ?? 0 : undefined;
    const third = index + 2 < bytes.length ? bytes[index + 2] ?? 0 : undefined;
    const triple = (first << 16) | ((second ?? 0) << 8) | (third ?? 0);
    encoded += BYTE_ALPHABET[(triple >> 18) & 0x3f] ?? '';
    encoded += BYTE_ALPHABET[(triple >> 12) & 0x3f] ?? '';
    encoded += second === undefined ? '=' : BYTE_ALPHABET[(triple >> 6) & 0x3f] ?? '';
    encoded += third === undefined ? '=' : BYTE_ALPHABET[triple & 0x3f] ?? '';
  }
  return encoded;
}

/** Whether a value is a lower-case hex SHA-256 digest. */
export function isHexDigest(value: unknown): value is string {
  return typeof value === 'string' && SHA256_PATTERN.test(value);
}

/** SHA-256 of exactly the supplied bytes, as lower-case hex. */
export async function sha256Hex(bytes: Uint8Array): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  if (subtle === undefined) throw new Error('this runtime has no Web Crypto SHA-256 implementation');
  // Copy into an exact-size buffer: callers may hand over views into a larger
  // backing store, and digesting the whole store would hash unrelated bytes.
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const digest = await subtle.digest('SHA-256', copy.buffer);
  return bytesToHex(new Uint8Array(digest));
}