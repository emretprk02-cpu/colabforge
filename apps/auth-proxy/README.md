# Colab Agent IDE (v2.0) — Merkezi Auth Proxy (Vercel Serverless & Cloudflare Workers)

**Sıfır İstemci Sırrı (Zero Client Secrets):** `GOOGLE_CLIENT_ID` ve `GOOGLE_CLIENT_SECRET` yalnızca bu merkezi Auth Proxy servisinde tutulur; masaüstü uygulamasına (`apps/desktop`), Next.js arayüzüne (`apps/web`) veya yerel FastAPI backend'ine (`backend/`) **ASLA** dağıtılmaz.

## Üç Katmanlı Otomatik Güvenli Depo Mimarisi

Auth Proxy çalıştığı ortama göre en güvenli depoyu otomatik seçer:
1. **Cloudflare KV (`AUTH_STORE`)** — Cloudflare Workers üzerinde aktif.
2. **Vercel / Upstash KV REST (`KV_REST_API_URL` + `KV_REST_API_TOKEN`)** — İsteğe bağlı dağıtık `SET EX` + atomik `GETDEL` tek kullanımlık tüketim.
3. **Stateless AES-256-GCM Şifreli Zarf (Zero-DB Vercel Modu)** — Harici veritabanı kurmadan yalnızca `GOOGLE_CLIENT_ID` ve `GOOGLE_CLIENT_SECRET` ekleyip Vercel'e tek tıkla dağıtım! `proxy_state` (600 sn TTL) ve `exchange_code` (60 sn TTL), HKDF-SHA256 türetilmiş anahtar + 12-byte rastgele IV + AAD ile AES-256-GCM şifrelenir (`v1.<iv>.<ciphertext>`); farklı cold-start Lambda örnekleri arasında sorunsuz çalışır, gerçek Google token'ları URL'de okunabilir plaintext olarak ASLA görünmez ve warm-instance `jti` tüketim setiyle tekrar saldırıları engellenir.

---

## Seçenek A: Vercel ile Tek Tıkla Dağıtım (Önerilen — Sıfır Ek Veritabanı)

1. **Vercel Projesi Oluşturun:**
   - GitHub reponuzu [Vercel](https://vercel.com/new) üzerinden içe aktarın.
   - **Root Directory** alanını **`apps/auth-proxy`** olarak seçin.
   - Framework Preset: **Other** (Build Command ve Output Directory boş bırakılabilir; `vercel.json` ve `api/` otomatik algılanır).
2. **Ortam Değişkenlerini (Environment Variables) Ekleyin:**
   - Yalnızca şu 2 gizli değişkeni eklemeniz yeterlidir:
     - `GOOGLE_CLIENT_ID` = `<Google Cloud OAuth Client ID>`
     - `GOOGLE_CLIENT_SECRET` = `<Google Cloud OAuth Client Secret>`
   - *(Opsiyonel)* `AUTH_PROXY_ENCRYPTION_KEY` (özel 32+ baytlık zarf şifreleme anahtarı; verilmezse `GOOGLE_CLIENT_SECRET` HKDF ile türetilir).
   - *(Opsiyonel)* `KV_REST_API_URL` & `KV_REST_API_TOKEN` (Upstash/Vercel KV bağlarsanız dağıtık atomik `GETDEL` otomatik devreye girer).
   - `PUBLIC_CALLBACK_URL` tanımlamanıza gerek yoktur — `src/vercel-adapter.ts` otomatik olarak `https://<VERCEL_PROJECT_PRODUCTION_URL>/auth/google/callback` adresini türetir!
3. **Deploy** butonuna tıklayın ve üretilen alan adını not alın (ör. `https://<proje-adin>.vercel.app`).
4. **Google Cloud Console Ayarı:**
   - Google Cloud Console -> *APIs & Services -> Credentials -> OAuth 2.0 Client ID* -> **Authorized redirect URIs** listesine ekleyin:
     ```text
     https://<proje-adin>.vercel.app/auth/google/callback
     ```
5. **Yerel IDE'yi Bağlayın (`backend/.env`):**
   ```dotenv
   AUTH_PROXY_URL=https://<proje-adin>.vercel.app
   LOCAL_AUTH_CALLBACK_URL=http://localhost:8000/auth/callback
   ```
6. **Doğrulayın:**
   ```bash
   curl https://<proje-adin>.vercel.app/health
   # {"ok":true,"service":"colab-agent-auth-proxy"}
   ```

---

## Seçenek B: Cloudflare Workers ile Dağıtım

```bash
cd apps/auth-proxy
npm install

# 1. KV Namespace oluşturun ve dönen ID'leri wrangler.toml içine yazın
npx wrangler kv namespace create AUTH_STORE
npx wrangler kv namespace create AUTH_STORE --preview

# 2. Gizli Google OAuth bilgilerini yalnızca Cloudflare Secrets olarak tanımlayın
npx wrangler secret put GOOGLE_CLIENT_ID
npx wrangler secret put GOOGLE_CLIENT_SECRET

# 3. Google Cloud Console -> Authorized redirect URIs:
#    https://auth.colab-agent.workers.dev/auth/google/callback

# 4. Dağıtın
npm run deploy
```

---

## Uç Noktalar

| Method | Path | Açıklama |
| :--- | :--- | :--- |
| `GET` | `/health` | Sağlık kontrolü (`{ ok: true, service: "colab-agent-auth-proxy" }`) |
| `GET` | `/auth/login` | İzinli `redirect_uri` + PKCE S256 `code_challenge` doğrular, Google OAuth 2.0 yetkilendirme ekranına yönlendirir |
| `GET` | `/auth/google/callback` | Google `code` takasını sunucu tarafında yapar, **60 sn TTL** tek kullanımlık `exchange_code` üretip `{redirect_uri}?exchange_code=...` adresine yönlendirir (URL'de düz metin token YOK) |
| `POST` | `/auth/exchange` | `{ exchange_code, code_verifier, redirect_uri }` alır; PKCE S256 + `redirect_uri` doğrular ve `{ access_token, refresh_token, expires_in, token_type, scope }` JSON döner |
| `POST` | `/auth/refresh` | `{ refresh_token }` alır; Google token yenilemesini `GOOGLE_CLIENT_SECRET` ile sunucu tarafında yapıp yeni `access_token` JSON döner |

## Güvenlik Garantileri

- **Open Redirect Koruması:** Varsayılan izin listesi yalnızca şu 3 tam adresi kabul eder (wildcard `*`, query, fragment ve `@` yasaktır):
  - `http://localhost:8000/auth/callback`
  - `http://127.0.0.1:8000/auth/callback`
  - `colabagent://auth/callback`
- **PKCE S256 Zorunluluğu:** `code_challenge` (43–128 karakter base64url) zorunludur; `plain` reddedilir; doğrulama `crypto.subtle.digest("SHA-256", ...)` + sabit-zamanlı karşılaştırma ile yapılır.
- **Güvenlik Başlıkları:** Tüm yanıtlarda `Cache-Control: no-store`, `Pragma: no-cache`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`.

## Yerel Geliştirme ve Testler

```bash
cd apps/auth-proxy
npm run typecheck
npm run build
npm test
```
