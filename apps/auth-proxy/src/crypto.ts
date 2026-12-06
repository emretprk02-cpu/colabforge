const PKCE_CHALLENGE_RE = /^[A-Za-z0-9_-]{43,128}$/;
const PKCE_VERIFIER_RE = /^[A-Za-z0-9._~-]{43,128}$/;
const BASE64URL_RE = /^[A-Za-z0-9_-]+$/;
const ENVELOPE_VERSION = "v1";
const HKDF_SALT = "colab-agent-ide-auth-proxy-hkdf-salt-v1";
const AES_GCM_IV_BYTES = 12;
const AES_GCM_TAG_BYTES = 16;

export function base64UrlEncode(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function base64UrlDecode(encoded: string): Uint8Array | null {
  if (!encoded || !BASE64URL_RE.test(encoded)) {
    return null;
  }
  const padded = encoded
    .replace(/-/g, "+")
    .replace(/_/g, "/")
    .padEnd(Math.ceil(encoded.length / 4) * 4, "=");
  try {
    const binary = atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  } catch {
    return null;
  }
}

export function generateRandomToken(byteLength = 32): string {
  const bytes = new Uint8Array(byteLength);
  crypto.getRandomValues(bytes);
  return base64UrlEncode(bytes);
}

export async function computeS256CodeChallenge(codeVerifier: string): Promise<string> {
  const encoder = new TextEncoder();
  const data = encoder.encode(codeVerifier);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return base64UrlEncode(new Uint8Array(digest));
}

export function timingSafeEqualStrings(a: string, b: string): boolean {
  const encoder = new TextEncoder();
  const bytesA = encoder.encode(a);
  const bytesB = encoder.encode(b);
  const maxLen = Math.max(bytesA.length, bytesB.length);
  let diff = bytesA.length ^ bytesB.length;
  for (let i = 0; i < maxLen; i += 1) {
    const va = i < bytesA.length ? bytesA[i] : 0;
    const vb = i < bytesB.length ? bytesB[i] : 0;
    diff |= va ^ vb;
  }
  return diff === 0;
}

export function isValidPkceChallenge(challenge: string): boolean {
  return PKCE_CHALLENGE_RE.test(challenge);
}

export function isValidPkceVerifier(verifier: string): boolean {
  return PKCE_VERIFIER_RE.test(verifier);
}

async function deriveAes256GcmKey(secretMaterial: string, aad: string): Promise<CryptoKey> {
  const encoder = new TextEncoder();
  const keyMaterial = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secretMaterial),
    { name: "HKDF" },
    false,
    ["deriveKey"]
  );
  return crypto.subtle.deriveKey(
    {
      name: "HKDF",
      hash: "SHA-256",
      salt: encoder.encode(HKDF_SALT),
      info: encoder.encode(`colab-agent-auth-proxy:${ENVELOPE_VERSION}:${aad}`),
    },
    keyMaterial,
    { name: "AES-GCM", length: 256 },
    false,
    ["encrypt", "decrypt"]
  );
}

/**
 * Encrypt a JSON-serializable object into a compact, authenticated AES-256-GCM envelope:
 *   v1.<base64url(12-byte IV)>.<base64url(ciphertext + 16-byte auth tag)>
 * Works identically on Cloudflare Workers and Vercel Node.js 22 Serverless Functions.
 */
export async function encryptEnvelope(
  payload: unknown,
  secretMaterial: string,
  aad: string
): Promise<string> {
  if (!secretMaterial || !secretMaterial.trim()) {
    throw new Error("Encryption secret material is required for stateless AES-256-GCM envelopes.");
  }
  const encoder = new TextEncoder();
  const iv = new Uint8Array(AES_GCM_IV_BYTES);
  crypto.getRandomValues(iv);

  const aesKey = await deriveAes256GcmKey(secretMaterial, aad);
  const plaintext = encoder.encode(JSON.stringify(payload));
  const encrypted = await crypto.subtle.encrypt(
    {
      name: "AES-GCM",
      iv,
      additionalData: encoder.encode(aad),
      tagLength: AES_GCM_TAG_BYTES * 8,
    },
    aesKey,
    plaintext
  );

  return `${ENVELOPE_VERSION}.${base64UrlEncode(iv)}.${base64UrlEncode(new Uint8Array(encrypted))}`;
}

/**
 * Verify and decrypt a v1 AES-256-GCM envelope. Returns null on tampering, wrong AAD,
 * wrong key, or malformed token format.
 */
export async function decryptEnvelope<T>(
  token: string,
  secretMaterial: string,
  aad: string
): Promise<T | null> {
  if (!token || !secretMaterial || !secretMaterial.trim()) {
    return null;
  }
  const parts = token.split(".");
  if (parts.length !== 3 || parts[0] !== ENVELOPE_VERSION) {
    return null;
  }

  const iv = base64UrlDecode(parts[1]);
  const ciphertext = base64UrlDecode(parts[2]);
  if (!iv || iv.length !== AES_GCM_IV_BYTES || !ciphertext || ciphertext.length < AES_GCM_TAG_BYTES) {
    return null;
  }

  try {
    const encoder = new TextEncoder();
    const aesKey = await deriveAes256GcmKey(secretMaterial, aad);
    const decrypted = await crypto.subtle.decrypt(
      {
        name: "AES-GCM",
        iv: iv as BufferSource,
        additionalData: encoder.encode(aad),
        tagLength: AES_GCM_TAG_BYTES * 8,
      },
      aesKey,
      ciphertext as BufferSource
    );
    const jsonText = new TextDecoder().decode(decrypted);
    return JSON.parse(jsonText) as T;
  } catch {
    return null;
  }
}
