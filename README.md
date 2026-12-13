<div align="center">
  <img src="apps/web/public/logo.png" alt="ColabForge Logo" width="88" height="88" />
  <h1>ColabForge</h1>
  <p>
    <strong>Local-first AI Coding IDE powered by user-owned Google Colab GPU runtimes, isolated <code>llama-server</code> inference, Google Drive notebooks, Monaco Diff review, and a Zero-Client-Secret PKCE Auth Proxy.</strong>
  </p>
  <p>
    <a href="https://github.com/emretprk02-cpu/colabforge/releases/latest/download/ColabForge-Setup.exe">
      <img src="https://img.shields.io/badge/Download-ColabForge--Setup.exe_(Windows)-2ea44f?style=for-the-badge&logo=windows&logoColor=white" alt="Download ColabForge-Setup.exe for Windows" />
    </a>
    <a href="https://github.com/emretprk02-cpu/colabforge/releases/latest">
      <img src="https://img.shields.io/badge/GitHub-Latest_Release-1f6feb?style=for-the-badge&logo=github&logoColor=white" alt="Latest Release" />
    </a>
  </p>
  <p>
    <a href="#english">English</a> &middot; <a href="#türkçe">Türkçe</a>
  </p>
</div>

---

## English

### Overview

**ColabForge** (v2.0) connects your local machine to your own **Google Colab GPU** runtimes (`T4`, `L4`, `A100`, `H100`, `TPU`) and **Google Drive** `.ipynb` notebooks inside a clean 3-panel dark developer IDE.

Instead of shipping Google OAuth client secrets in local binaries or source code, ColabForge uses a stateless **Central Auth Proxy** (Vercel Serverless or Cloudflare Workers) with **PKCE S256** and **Fernet-encrypted RAM sessions**. Inside the Colab runtime, open-weight GGUF models are served by an isolated `llama-server` process while an autonomous agent executes workspace-sandboxed cells, streams `<think>` reasoning live, proposes code changes with Monaco Diff review, and guards compute quotas with a 30-minute OS watchdog daemon.

### Key Features

* **Google Colab GPU Bridge & Selector:** Pre-start GPU & High-RAM hardware selector with approximate VRAM/RAM specs, automatic `FAILED_PRECONDITION` fallback across eligible GPUs, and post-start real hardware telemetry via `nvidia-smi` and `/proc/meminfo`.
* **Isolated Open-Weight GGUF Inference (`llama-server`):** Curated Hugging Face GGUF catalog (coding, systems/cybersecurity, reasoning, and uncensored variants) with live VRAM/KV-cache checks (`q8_0` KV cache + flash attention) and dynamic HTTP `422` protection against OOM.
* **Optional Google Drive Model Cache:** Choose between fast ephemeral NVMe downloads (`/content/workspace/models`) or `NVMe + Google Drive` persistent cache (resumable HTTP `Range` restore + chunked Drive upload) when deploying a model.
* **Live Reasoning & Monaco Diff Workspace:** Real-time `<think>` streaming accordion, autonomous tool-calling loop, live notebook cell execution, and inline Monaco Diff review before applying edits.
* **Path-Hardened Sandbox & Drive Write Lock:** Strict canonical path containment to `/content/workspace` (symlink/`realpath`, AST, and `sys.addaudithook` guards) with mandatory manual **Approve / Deny** prompts for any `/content/drive` access.
* **30-Minute Watchdog Protection:** Independent OS daemon inside Colab that alerts at 25:00 (`[Extend Time]`) and cleanly saves workspace changes + terminates the runtime (`runtime.unassign()`) at 30:00 if idle.
* **1-Click Standalone Desktop Window:** Dedicated launcher (`Install-ColabForge.bat` / `ColabForge.vbs`) starts services silently with no console popups and opens ColabForge in a standalone frameless app window (no browser tabs or address bar), plus full **Tauri v2** desktop packaging support.

### Architecture & Repository Structure

```text
colabforge/
├── SPEC.md                   # System architecture specification
├── API_REFERENCES.md         # Colab MCP, Drive v3, Auth Proxy & llama-server references
├── docker-compose.yml        # Full-stack Docker Compose launch
├── .env.example              # Root env template (zero Google Client Secrets)
├── LICENSE                   # MIT License
├── Install-ColabForge.bat    # 1-click Windows Desktop & Start Menu logo installer
├── launch-app.ps1            # Silent background starter + standalone app window
├── start.ps1 / start.sh      # Cross-platform CLI dev launchers
├── apps/
│   ├── auth-proxy/           # Stateless PKCE OAuth Proxy (Vercel Serverless & Cloudflare Workers)
│   ├── web/                  # Next.js (App Router, TypeScript, Tailwind CSS) 3-panel IDE
│   └── desktop/              # Tauri v2 native desktop shell & multi-res icons
├── backend/
│   ├── app/                  # FastAPI REST + WebSocket agent engine & Fernet session store
│   │   └── schemas/          # Pydantic v2 contracts mirrored 1:1 with TypeScript
│   ├── runtime_scripts/      # Colab scripts: download_model, drive_cache, llama-server, watchdog
│   └── notebooks/            # Colab bootstrap notebook (.ipynb)
└── tests/                    # pytest integration suites, AUDIT_REPORT.md, SECURITY_REPORT.md
```

### Quick Start

#### 1. Auth Proxy (Ready Out of the Box — Self-Hosting Optional)

Out of the box, ColabForge connects to the live public stateless Auth Proxy (`https://auth-proxy-steel.vercel.app`) — no extra OAuth setup is required to try it.

> **First Sign-In Note:** If Google displays *"Google hasn't verified this app"*, click **Advanced → Go to ColabForge** to continue. The default shared Auth Proxy supports up to **100 users** under Google's unverified OAuth app cap; self-hosting `apps/auth-proxy` removes this limit.

If you prefer hosting your own Auth Proxy:

1. Deploy `apps/auth-proxy/` to **Vercel** (set **Root Directory** to `apps/auth-proxy`) or Cloudflare Workers.
2. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` **only** in Vercel Production Environment Variables (never place them in `.env` locally or in Git).
3. In **Google Cloud Console**:
   * Enable **Google Drive API** and **Colab API** (`colaboratory.googleapis.com`).
   * Add OAuth scopes: `openid`, `userinfo.email`, `userinfo.profile`, `drive.file`, `drive.readonly`, `colaboratory`.
   * Add Authorized Redirect URI: `https://<your-auth-proxy>.vercel.app/auth/google/callback`.
   * Under **Audience**, click **Publish App** (or add test users while in Testing mode).

#### 2. Configure Local Environment (Optional)

First launch automatically creates `backend/.env` configured for the default public Auth Proxy and freshly generated local cryptographic secrets (`SESSION_SECRET_KEY` and `WATCHDOG_SHARED_SECRET`). To use a self-hosted Auth Proxy, copy `backend/.env.example` to `backend/.env` and set `AUTH_PROXY_URL`.

#### 3. Launch ColabForge

* **Windows 10/11 1-Click Setup (Recommended — Fast ~3–5s Startup):**
  1. Download [**ColabForge-Setup.exe**](https://github.com/emretprk02-cpu/colabforge/releases/latest/download/ColabForge-Setup.exe) directly from GitHub Releases and run it (no admin rights required; installs cleanly to `%LOCALAPPDATA%\Programs\ColabForge`, prepares Python/Node + one-time optimized UI build, and creates Desktop & Start Menu shortcuts).
  2. Double-click the **ColabForge** icon to open in ~3–5 seconds.
* **Windows 11 From Source / ZIP (`Install-ColabForge.bat`):**
  1. Double-click `Install-ColabForge.bat` once. It automatically installs **Python 3.12** and **Node.js 22** (matching x64 or ARM64) if missing (no admin rights required), sets up all dependencies + optimized UI build, and creates the **ColabForge** Desktop & Start Menu shortcut.
  2. Double-click the **ColabForge** icon to launch directly in its own standalone window without browser tabs or terminal windows.
* **macOS / Linux Standalone App:** Run `./launch-app.sh` (or double-click `ColabForge.command` on macOS / `ColabForge.desktop` on Linux) to start in a standalone app window.
* **Windows CLI:** `.\start.ps1` (use `.\start.ps1 -WebPort 3001` if port `3000` is busy)
* **Linux / macOS CLI:** `./start.sh`
* **Docker Compose:** `docker compose up --build`

### Security Model

* **Zero Client Secret Architecture:** Local web, desktop, and FastAPI backend never contain `GOOGLE_CLIENT_SECRET`.
* **PKCE S256 & Encrypted Proxy Envelopes:** Stateless 60-second AES-256-GCM encrypted `exchange_code` payloads with strict `redirect_uri` allowlisting (no Open Redirects, no tokens in URLs).
* **Encrypted Local Sessions:** OAuth tokens live exclusively in Fernet-encrypted local RAM paired with `HttpOnly; SameSite=Lax` cookies (`localStorage` / `sessionStorage` / `document.cookie` are never used).
* **Network & Runtime Isolation:** Strict non-wildcard CORS allowlist, WebSocket `Origin` verification (`4403`), SSRF host allowlist, and sandboxed `/content/workspace` execution. See [SECURITY_REPORT.md](tests/SECURITY_REPORT.md).

---

## Türkçe

### Genel Bakış

**ColabForge** (v2.0), yerel bilgisayarınızı kendi **Google Colab GPU** çalışma zamanlarınıza (`T4`, `L4`, `A100`, `H100`, `TPU`) ve **Google Drive** `.ipynb` defterlerinize bağlayan, sade ve yüksek kontrastlı 3 panelli açık kaynak yapay zeka geliştirme ortamıdır (IDE).

İstemci veya yerel kod içinde `GOOGLE_CLIENT_SECRET` barındırmak yerine, **PKCE S256** ve **Fernet ile şifrelenmiş yerel RAM oturumu** kullanan durumsuz (stateless) bir **Merkezi Auth Proxy** (Vercel Serverless / Cloudflare Workers) mimarisiyle çalışır. Colab GPU içinde açık kaynak GGUF modeller izole bir `llama-server` sürecinde çalıştırılır; ajan çalışma alanına hapsedilmiş sandbox hücreleri yürütür, `<think>` düşünme akışını canlı gösterir, kod değişikliklerini Monaco Diff ile onayına sunar ve 30 dakikalık bağımsız watchdog servisiyle GPU kotanı korur.

### Temel Özellikler

* **Colab GPU Seçici & Canlı Telemetri:** Başlatma öncesi yaklaşık VRAM/RAM miktarlarıyla GPU ve High-RAM donanım seçimi, uygun GPU yoksa otomatik fallback geçişi ve bağlantı sonrası `nvidia-smi` + `/proc/meminfo` ile gerçek bellek ölçümü.
* **İzole Açık Kaynak LLM (`llama-server`):** Kodlama, siber güvenlik/sistem ve sansürsüz GGUF modelleri içeren doğrulanmış katalog; `q8_0` KV önbellek ve flash-attention destekli dinamik VRAM kontrolü (`422` yetersiz VRAM koruması).
* **İsteğe Bağlı Google Drive Model Önbelleği:** Model kurarken hızlı geçici **NVMe** veya tekrar indirmeyi önleyen **NVMe + Google Drive Önbelleği** (`Range` devamlı indirme + parçalı Drive yükleme) seçenekleri.
* **Canlı `<think>` Akışı & Monaco Diff İnceleme:** Akıl yürütme adımlarını anlık gösteren akordeon paneli, otomatik hücre yürütme ve değişiklikleri uygulamadan önce satır bazlı fark incelemesi.
* **Sandbox & `/content/drive` Yazma Kilidi:** `/content/workspace` dışına çıkışı engelleyen kanonik yol / symlink / AST / `sys.addaudithook` koruması ve `/content/drive` erişimlerinde zorunlu manuel **Onayla / Reddet** onayı.
* **30 Dakikalık Watchdog GPU Koruması:** Colab içinde bağımsız çalışan daemon sayesinde 25. dakikada `[Süreyi Uzat]` uyarısı, işlem yapılmazsa 30. dakikada otomatik yedekleme ve `runtime.unassign()`.
* **Tek Tıkla Tarayıcı Sekmesiz Masaüstü Uygulaması:** `Install-ColabForge.bat` kurulumundan sonra masaüstündeki **ColabForge** logosuna çift tıklayarak siyah konsol penceresi veya tarayıcı sekmeleri olmadan doğrudan kendi penceresinde açılır.

### Hızlı Kurulum

#### 1. Auth Proxy (Kurulumsuz Hazır — Kendi Sunucun İsteğe Bağlı)

ColabForge varsayılan olarak herkese açık canlı Auth Proxy (`https://auth-proxy-steel.vercel.app`) ile kutudan çıktığı anda giriş yapmaya hazırdır.

> **İlk Giriş Notu:** Google ile ilk kez giriş yaparken *"Google hasn't verified this app"* (*"Google bu uygulamayı doğrulamadı"*) uyarısı görünürse **Advanced → Go to ColabForge** (Gelişmiş → ColabForge'a git) seçeneğine tıklayın. Varsayılan paylaşımlı Auth Proxy, Google'ın doğrulanmamış OAuth uygulaması kotası kapsamında en fazla **100 kullanıcı** destekler; `apps/auth-proxy` projesini kendi sunucunuzda barındırmak bu sınırı kaldırır.

İstersen kendi Auth Proxy kopyanı da kurabilirsin:

1. `apps/auth-proxy/` klasörünü **Vercel** (Root Directory: `apps/auth-proxy`) veya Cloudflare Workers üzerine dağıtın.
2. Yalnızca Vercel ortam değişkenlerine (`Environment Variables`) `GOOGLE_CLIENT_ID` ve `GOOGLE_CLIENT_SECRET` ekleyin (kodda veya `.env` dosyasında asla yer almaz).
3. **Google Cloud Console** içinde:
   * **Google Drive API** ve **Colab API** (`colaboratory.googleapis.com`) servislerini etkinleştirin.
   * OAuth kapsamlarına `openid`, `userinfo.email`, `userinfo.profile`, `drive.file`, `drive.readonly` ve `colaboratory` ekleyin.
   * **Authorized redirect URI** olarak `https://<senin-proxyn>.vercel.app/auth/google/callback` adresini ekleyin.
   * Geniş kullanım için **Audience** bölümünden **Publish App** ile üretime alın.

#### 2. Yerel Ortam Ayarı (İsteğe Bağlı)

İlk çalıştırmada `backend/.env` dosyası canlı Auth Proxy adresiyle ve rastgele kriptografik yerel sırlarla (`SESSION_SECRET_KEY` ve `WATCHDOG_SHARED_SECRET`) otomatik oluşturulur. Kendi proxy adresini kullanmak istersen `backend/.env` içindeki `AUTH_PROXY_URL` değerini değiştirmen yeterlidir.

#### 3. Çalıştırma

* **Windows 10/11 Tek Tıkla Setup (Önerilen — Hızlı ~3–5 sn Açılış):**
  1. [**ColabForge-Setup.exe**](https://github.com/emretprk02-cpu/colabforge/releases/latest/download/ColabForge-Setup.exe) dosyasını doğrudan indirip çalıştırın (yönetici izni gerekmez; OneDrive dışına `%LOCALAPPDATA%\Programs\ColabForge` içine kurulur, tek seferlik hızlı arayüz derlemesini hazırlar ve Masaüstü/Başlat Menüsü kısayollarını ekler).
  2. Masaüstündeki **ColabForge** simgesine çift tıklayıp ~3–5 saniyede açın.
* **Kaynak Kod / ZIP ile Kurulum (`Install-ColabForge.bat`):**
  1. Kök dizindeki `Install-ColabForge.bat` dosyasına bir kez çift tıklayın. Bilgisayarda eksikse **Python 3.12** ve **Node.js 22** (x64 veya ARM64 mimarisine uygun şekilde) yönetici izni gerekmeden otomatik indirilir, tüm bağımlılıklar + hızlı arayüz derlemesi hazırlanır ve Masaüstü & Başlat Menüsü üzerinde **ColabForge** kısayolu oluşturulur.
  2. Oluşan **ColabForge** kısayoluna tıklayıp uygulamayı tarayıcı sekmesiz kendi penceresinde başlatın.
* **macOS / Linux Masaüstü Uygulaması:** Tek pencereli bağımsız uygulama olarak başlatmak için `./launch-app.sh` çalıştırın (veya macOS'ta `ColabForge.command`, Linux'ta `ColabForge.desktop` dosyasına çift tıklayın).
* **Windows Komut Satırı:** `.\start.ps1` (port `3000` doluysa `.\start.ps1 -WebPort 3001`)
* **Linux / macOS:** `./start.sh`
* **Docker Compose:** `docker compose up --build`

### Lisans / License

MIT License &mdash; [LICENSE](LICENSE)
