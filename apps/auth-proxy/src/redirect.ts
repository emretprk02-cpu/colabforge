export const DEFAULT_ALLOWED_REDIRECT_URIS: readonly string[] = [
  "http://localhost:8000/auth/callback",
  "http://127.0.0.1:8000/auth/callback",
  "colabagent://auth/callback",
];

const ALLOWED_REDIRECT_SCHEMES = new Set(["http:", "https:", "colabagent:"]);
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;

export class RedirectValidationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "RedirectValidationError";
  }
}

export function normalizeExactCallbackUri(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) {
    throw new RedirectValidationError("redirect_uri cannot be empty.");
  }
  if (CONTROL_CHAR_RE.test(trimmed) || /\s/.test(trimmed)) {
    throw new RedirectValidationError("redirect_uri contains forbidden whitespace or control characters.");
  }
  if (trimmed.includes("*")) {
    throw new RedirectValidationError("Wildcard '*' is strictly forbidden in redirect_uri allowlists.");
  }
  if (trimmed.includes("?") || trimmed.includes("#")) {
    throw new RedirectValidationError("redirect_uri must not include query parameters or fragments.");
  }
  if (trimmed.includes("@")) {
    throw new RedirectValidationError("Userinfo ('@') is strictly forbidden in redirect_uri.");
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new RedirectValidationError(`Malformed redirect_uri: '${trimmed}'.`);
  }

  if (!ALLOWED_REDIRECT_SCHEMES.has(parsed.protocol)) {
    throw new RedirectValidationError(
      `Unsupported redirect_uri scheme '${parsed.protocol}'. Allowed: http, https, colabagent.`
    );
  }

  if (parsed.username || parsed.password) {
    throw new RedirectValidationError("Credentials are forbidden in redirect_uri.");
  }

  if (parsed.protocol === "http:") {
    const host = parsed.hostname.toLowerCase();
    if (host !== "localhost" && host !== "127.0.0.1") {
      throw new RedirectValidationError(
        `Insecure http:// redirect_uri is only permitted for localhost/127.0.0.1, got '${host}'.`
      );
    }
  }

  // Reconstruct canonical exact URI without query/fragment
  return `${parsed.protocol}//${parsed.host}${parsed.pathname}`;
}

export function buildAllowedRedirectUriSet(extraAllowedRaw?: string): Set<string> {
  const allowed = new Set<string>(DEFAULT_ALLOWED_REDIRECT_URIS);
  if (!extraAllowedRaw || !extraAllowedRaw.trim()) {
    return allowed;
  }

  const entries = extraAllowedRaw
    .split(",")
    .map((part) => part.trim())
    .filter((part) => part.length > 0);

  for (const entry of entries) {
    if (entry.includes("*")) {
      throw new RedirectValidationError(
        "Wildcard '*' is strictly forbidden in ALLOWED_REDIRECT_URIS."
      );
    }
    allowed.add(normalizeExactCallbackUri(entry));
  }

  return allowed;
}

export function validateRedirectUri(
  rawRedirectUri: string | null,
  extraAllowedRaw?: string
): string {
  if (!rawRedirectUri || !rawRedirectUri.trim()) {
    throw new RedirectValidationError("Missing required 'redirect_uri' parameter.");
  }

  const allowedSet = buildAllowedRedirectUriSet(extraAllowedRaw);
  const canonical = normalizeExactCallbackUri(rawRedirectUri);

  if (!allowedSet.has(canonical)) {
    throw new RedirectValidationError(
      `Disallowed redirect_uri '${canonical}'. Only approved local/desktop callback URIs are permitted.`
    );
  }

  return canonical;
}

export function buildCallbackRedirectUrl(
  validatedRedirectUri: string,
  exchangeCode: string,
  clientState?: string
): string {
  const target = new URL(validatedRedirectUri);
  target.searchParams.set("exchange_code", exchangeCode);
  if (clientState && clientState.length > 0) {
    target.searchParams.set("state", clientState);
  }
  return target.toString();
}
