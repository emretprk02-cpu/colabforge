# Gerçek API, CLI ve Sunucu Referansları (Sıfır Mock & Sıfır İstemci Sırrı Kuralı)

## 1. Merkezi Auth Proxy (Cloudflare Workers / Vercel — Sıfır İstemci Sırrı)
- İstemci (Next.js / Tauri) ve yerel FastAPI backend'inde `GOOGLE_CLIENT_SECRET` ASLA bulunmaz.
- Merkezi Proxy Uç Noktaları (`AUTH_PROXY_URL`, ör. `https://auth.colab-agent.workers.dev`):
  - `GET /auth/login?redirect_uri=http://localhost:8000/auth/callback&code_challenge=<PKCE>`: Kullanıcıyı Google OAuth 2.0 ekranına yönlendirir (yalnızca izinli yerel callback / Tauri deep-link adreslerine izin verir).
  - `GET /auth/google/callback`: Google'dan dönen `code` değerini sunucudaki gizli `GOOGLE_CLIENT_SECRET` ile takas eder, kısa ömürlü (60 sn) tek kullanımlık bir `exchange_code` üretip yerel backend'e (`http://localhost:8000/auth/callback?exchange_code=...`) yönlendirir.
  - `POST /auth/exchange`: Yerel backend, `exchange_code` + `code_verifier` (PKCE) göndererek kullanıcının `access_token` ve `refresh_token` bilgisini güvenli JSON olarak alır.
  - `POST /auth/refresh`: Süresi dolan token'ı `GOOGLE_CLIENT_SECRET` ile sunucu tarafında yeniler.
- Google OAuth 2.0 Referans Uç Noktaları (Proxy & UserInfo Tarafından Kullanılır):
  - Authorization URL: `https://accounts.google.com/o/oauth2/v2/auth`
  - Token Exchange URL: `https://oauth2.googleapis.com/token`
  - UserInfo URL: `https://www.googleapis.com/oauth2/v2/userinfo`
  - Zorunlu Scopes:
    - `openid`
    - `https://www.googleapis.com/auth/userinfo.email`
    - `https://www.googleapis.com/auth/userinfo.profile`
    - `https://www.googleapis.com/auth/drive.file`
    - `https://www.googleapis.com/auth/drive.readonly`
- Güvenlik: Gerçek Google token'ları ve oturum kimliği (`?sid=`) ASLA URL query içinde taşınmaz; yerel backend token'ları sadece `HttpOnly`, `SameSite=Lax` cookie ve yerel şifreli oturum deposunda tutar.

## 2. Google Drive API v3 (Sadece .ipynb Okuma/Listeleme)
- Listeleme: `GET https://www.googleapis.com/drive/v3/files`
  - Query (`q`): `mimeType = 'application/vnd.google.colaboratory' or name contains '.ipynb'`
  - Fields: `files(id, name, modifiedTime, mimeType)`
- İçerik Okuma: `GET https://www.googleapis.com/drive/v3/files/{fileId}?alt=media`

### 2.1 Google Drive Model Önbelleği (İsteğe Bağlı — Kullanıcı Onayıyla)
- Kapsam: yalnızca `https://www.googleapis.com/auth/drive.file` (uygulamanın kendi oluşturduğu dosyalar).
- Klasör: `Colab Agent IDE Models` (`mimeType = 'application/vnd.google-apps.folder'`), `POST https://www.googleapis.com/drive/v3/files` ile oluşturulur.
- Önbellek arama: `GET https://www.googleapis.com/drive/v3/files?q=name = '<gguf>' and '<folderId>' in parents and trashed = false&fields=files(id,name,size)`
- Geri yükleme (Drive → Colab NVMe): `GET https://www.googleapis.com/drive/v3/files/{fileId}?alt=media` → `/content/models/<gguf>`
- Kaydetme (Colab NVMe → Drive): `POST https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable` + parça parça `PUT` (Content-Range)
- Model her zaman Colab NVMe'den (`/content/models`) çalıştırılır; Drive yalnızca kalıcı önbellektir. Erişim token'ı Colab sürecine yalnızca ortam değişkeni (`GOOGLE_DRIVE_ACCESS_TOKEN`) ile verilir, CLI argümanı ile asla.

## 3. Colab Yürütme Köprüsü (Colab API / MCP / CLI)
- Colab GPU başlatma ve kod yürütme işlemleri Drive API ile DEĞİL, resmi Colab API / MCP uç noktası (`https://colaboratory.googleapis.com/mcp`) veya yerel kurulu `colab` CLI üzerinden yapılır.
- Paket adı (Free/Pro/Ultra) tahmin edilmez; oturum açıldığı an şu komutla gerçek donanım okunur:
  `nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits`
- Çıktı (ör. `NVIDIA L4, 23034, 22450`) MB cinsinden GB'a çevrilir (`memory.total / 1024`) ve `/models/compatible` servisine gönderilir.
- Sistem RAM'i: `/proc/meminfo` içindeki `MemTotal` (kB) okunur ve GB'a çevrilir.
- GPU seçici: `list_runtime_specs` yalnızca `accelerator` + `shape` + `eligible` döndürür. Seçicide gösterilen GB değerleri Colab'ın yayınladığı yaklaşık değerlerdir (`~` ile işaretlenir: T4 ~15 GB VRAM / Standard ~12.7 GB RAM / High-RAM ~51 GB RAM; L4 ~22.5 GB VRAM / ~53 GB RAM; A100 ~40 GB VRAM / ~83.5 GB RAM). Oturum açıldıktan sonra gerçek değerler `nvidia-smi` ve `/proc/meminfo` ile ölçülür ve bunların yerine geçer.

## 4. Colab İçi İzole Model Sunucusu (`llama-server`)
- Başlatma Komutu (Ayrı OS süreci):
  `llama-server -m /content/models/<model.gguf> --host 127.0.0.1 --port 8080 -ngl 99 -ctk q8_0 -ctv q8_0 --flash-attn -c <dynamic_ctx>`
- Sağlık Kontrolü: `GET http://127.0.0.1:8080/health`
- OpenAI Uyumlu Sohbet/Streaming: `POST http://127.0.0.1:8080/v1/chat/completions` (`stream: true`)

## 5. Bağımsız 30 Dakikalık Watchdog
- Aktivite Dosyası: `/tmp/agent_last_activity.ts` (Unix timestamp)
- 25. Dakika (1500 sn): Backend'e `idle_warning_25m` sinyali.
- 30. Dakika (1800 sn): Defter/log kaydı + `from google.colab import runtime; runtime.unassign()`.
