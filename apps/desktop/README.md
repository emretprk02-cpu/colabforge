# Colab Agent IDE (v2.0) — Tauri v2 Masaüstü Uygulaması

`apps/desktop`, `apps/web` içindeki Next.js (App Router) arayüzünü hafif, yerel bir masaüstü penceresi (`#0b0d10` karanlık tema, en az yetkili Tauri v2 capability seti ve sıkı CSP) içinde çalıştırır.

## Sıfır İstemci Sırrı (Zero Client Secrets) Mimarisi

- Masaüstü ikilisine (`apps/desktop`) **ASLA** `GOOGLE_CLIENT_SECRET` veya herhangi bir OAuth sırrı gömülmez.
- Yalnızca herkese açık Merkezi Auth Proxy adresi (`AUTH_PROXY_URL` — ör. Vercel `https://<proje-adin>.vercel.app` veya Cloudflare Workers `https://auth.colab-agent.workers.dev`) derleme zamanında (`option_env!("AUTH_PROXY_URL")`) yapılandırılır.
- Google OAuth PKCE S256 akışı yerel backend (`http://localhost:8000/auth/callback`) veya Tauri deep-link callback (`colabagent://auth/callback`) üzerinden 60 sn ömürlü tek kullanımlık `exchange_code` ile tamamlanır; gerçek Google token'ları URL'ye hiç yazılmaz.

## Vercel Auth Proxy ile Hızlı Kurulum

1. Vercel'de yeni proje açın ve **Root Directory** olarak `apps/auth-proxy` seçin.
2. Vercel Environment Variables bölümüne yalnızca `GOOGLE_CLIENT_ID` ve `GOOGLE_CLIENT_SECRET` ekleyin (harici KV/DB gerekmez; AES-256-GCM stateless zarf modu otomatik çalışır).
3. Google Cloud Console -> *Authorized redirect URIs* listesine `https://<proje-adin>.vercel.app/auth/google/callback` ekleyin.
4. Yerel `backend/.env` dosyasına `AUTH_PROXY_URL=https://<proje-adin>.vercel.app` yazın.
5. Masaüstü uygulamasını bu Vercel proxy URL'siyle derleyin:
   ```bash
   cd apps/desktop
   AUTH_PROXY_URL="https://<proje-adin>.vercel.app" npm run build
   ```

## Gereksinimler

- **Node.js** 22+ ve `npm`
- **Rust** 1.77.2+ (`rustup` / `cargo`)
- **Platform WebView**:
  - Windows: Microsoft Edge WebView2 (Windows 10/11'de yerleşik)
  - macOS: Xcode Command Line Tools
  - Linux: `libwebkit2gtk-4.1-dev`, `libappindicator3-dev`, `librsvg2-dev`, `patchelf`
- Çalışan yerel FastAPI backend (`http://localhost:8000` — bkz. kök dizindeki `start.ps1`, `start.sh` veya `docker compose up`)

## Kurulum & Geliştirme

```bash
# 1. Yerel backend'i başlatın (http://localhost:8000)
cd backend
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# 2. Web bağımlılıklarını yükleyin
cd ../apps/web
npm install

# 3. Masaüstü CLI bağımlılıklarını yükleyin ve Tauri v2 geliştirme penceresini başlatın
cd ../desktop
npm install
npm run dev
```

Üretilen kurulum paketleri (`.msi`, `.exe`, `.dmg`, `.AppImage`, `.deb`) `apps/desktop/src-tauri/target/release/bundle/` altında oluşturulur.

## Deep-Link Callback (`colabagent://auth/callback`)

Merkezi Auth Proxy (`apps/auth-proxy`), yerel HTTP callback'lere (`http://localhost:8000/auth/callback`, `http://127.0.0.1:8000/auth/callback`) ek olarak masaüstü deep-link şeması `colabagent://auth/callback` adresini de sıkı izin listesinde kabul eder. Özel protokol kaydı etkinleştirildiğinde Auth Proxy yalnızca `colabagent://auth/callback?exchange_code=<60s-one-time-code>` döndürür ve yerel backend PKCE `code_verifier` ile `POST /auth/exchange` takasını tamamlar.

## Güvenlik ve Tauri Komutları

- **En Az Yetki (Least Privilege):** `src-tauri/capabilities/default.json` yalnızca ana pencere (`main`) için temel pencere yönetim izinlerini verir; kabuk (shell) yürütme veya yerel dosya sistemi yazma yetkisi içermez.
- **Sıkı CSP:** `src-tauri/tauri.conf.json` yalnızca `localhost:8000`, `127.0.0.1:8000`, `https://auth.colab-agent.workers.dev`, `https://*.vercel.app`, `https://accounts.google.com` ve Monaco varlıkları için izin tanımlar (`frame-ancestors 'none'`).
- **CORS Uyumluluğu:** Yerel backend `ALLOWED_ORIGINS` listesi `tauri://localhost` ve `http://tauri.localhost` kökenlerini açıkça kabul eder (asla `*` kullanılmaz).
- **Yerleşik Tauri Komutları:**
  - `check_backend_health(port?: number)`: Yalnızca `127.0.0.1:<port>` (varsayılan `8000`) üzerinde `GET /health` kontrolü yapar (SSRF korumalı, ayrıcalıklı `<1024` portlar engelli).
  - `get_desktop_metadata()`: Uygulama sürümü, platform, backend sağlık URL'si, herkese açık `auth_proxy_url` ve `deep_link_callback_uri` (`colabagent://auth/callback`) bilgilerini döner.
