# Colab Agent IDE (v2.0) — Teknik Şartname (Single Source of Truth)

## 1. Genel Bakış
**Colab Agent IDE (v2.0)**, Google Colab GPU çalışma zamanları üzerinde izole açık kaynak LLM (`llama-server`) çalıştıran, Google Drive `.ipynb` defterleriyle entegre, Merkezi Auth Proxy (Sıfır İstemci Sırrı) ile güvenli OAuth 2.0 PKCE akışına, gerçek zamanlı düşünme (`<think>`) akışına, diff incelemeye, canlı terminale ve 30 dakikalık otomatik GPU koruma watchdog mekanizmasına sahip 3 panelli yapay zeka destekli IDE'dir.

### Temel İlkeler: Sıfır Mock & Sıfır İstemci Sırrı
- **Sıfır Mock:** Kod tabanının hiçbir yerinde sahte/statik veri, `simulated_output`, `mock_data`, `fake_gpu`, `dummy`, `TODO` veya boş `pass` gövdesi bulunamaz.
- **Sıfır İstemci Sırrı:** `GOOGLE_CLIENT_SECRET` istemcide (`apps/web`, `apps/desktop`) ve yerel FastAPI backend'inde (`backend/`) **ASLA** bulunmaz. Yalnızca merkezi `apps/auth-proxy/` (Cloudflare Workers) ortam değişkenlerinden (`env`) okunur.
- Tüm entegrasyonlar `API_REFERENCES.md` içindeki gerçek Merkezi Auth Proxy, Google OAuth 2.0, Drive API v3, Colab API/MCP (veya yerel `colab` CLI) ve `llama-server` uç noktaları ile çalışır.

## 2. Monorepo Yapısı ve Yetki Sınırları
- `apps/auth-proxy/`: Cloudflare Workers (TypeScript + `wrangler.toml`) Merkezi Auth Proxy (DevOpsSecurity)
- `apps/web/`: Next.js (App Router, TypeScript, Tailwind CSS) frontend
  - `src/types/agent.ts`: OrchestratorLead (Backend şemaları ile 1:1 sözleşme)
  - `src/app/`, `src/components/`, `src/hooks/`, `src/store/`: WebDesigner
- `apps/desktop/`: Tauri v2 masaüstü paketleme — yalnızca herkese açık `AUTH_PROXY_URL` gömülü (DevOpsSecurity)
- `backend/`: FastAPI (Python) yerel backend ve Colab çalışma zamanı betikleri (`GOOGLE_CLIENT_SECRET` YOK)
  - `app/schemas/`: OrchestratorLead (Pydantic v2 şemaları)
  - `app/` (schemas, runtime_scripts, notebooks hariç): ApiController
  - `runtime_scripts/`, `notebooks/`: ColabRuntimeEng
- `tests/`: QA & Güvenlik testleri, `AUDIT_REPORT.md` (QualityAuditor) ve `SECURITY_REPORT.md` (DevOpsSecurity)

## 3. Merkezi Auth Proxy & Yerel REST API Sözleşmesi
Tüm korumalı yerel uç noktalar `HttpOnly`, `SameSite=Lax` cookie (`colab_agent_sid`) ile şifreli sunucu oturumu doğrular. Oturum kimliği (`?sid=`) ve gerçek Google token'ları **ASLA** URL sorgu parametresinde taşınmaz.

### 3.1 Merkezi Auth Proxy (`AUTH_PROXY_URL` — `/apps/auth-proxy/`)
| Method | Path | Açıklama |
| :--- | :--- | :--- |
| `GET` | `/auth/login` | `redirect_uri` (sıkı izin listesi: `http://localhost:8000/auth/callback`, `http://127.0.0.1:8000/auth/callback`, Tauri deep-link `colabagent://auth/callback`) ve PKCE `code_challenge` alır, Google OAuth 2.0 ekranına yönlendirir |
| `GET` | `/auth/google/callback` | Google `code` değerini `env.GOOGLE_CLIENT_SECRET` ile takas eder; 60 sn ömürlü tek kullanımlık `exchange_code` üretip izinli `redirect_uri?exchange_code=...` adresine yönlendirir |
| `POST` | `/auth/exchange` | `exchange_code` + `code_verifier` (PKCE S256 doğrulaması) alır, tek kullanımlık kodu tüketir ve `access_token` + `refresh_token` JSON döner |
| `POST` | `/auth/refresh` | `refresh_token` alır, `env.GOOGLE_CLIENT_SECRET` ile Google'dan yenileyip yeni `access_token` JSON döner |

### 3.2 Yerel FastAPI Backend REST Uç Noktaları
| Method | Path | Açıklama | Yanıt Şeması |
| :--- | :--- | :--- | :--- |
| `GET` | `/auth/login` | PKCE `code_verifier`/`code_challenge` ve CSRF `state` üretir, kullanıcıyı `AUTH_PROXY_URL/auth/login` adresine yönlendirir (`?mode=json` ile `OAuthLoginUrlResponse`) | `302 Redirect` veya `OAuthLoginUrlResponse` |
| `GET` | `/auth/callback` | Proxy'den gelen tek kullanımlık `exchange_code` ile `POST AUTH_PROXY_URL/auth/exchange` çağırır, UserInfo çeker, token'ları şifreli oturuma kaydedip `HttpOnly`, `SameSite=Lax` cookie set eder | `302 Redirect` (`/`) |
| `GET` | `/auth/me` | Aktif Google kullanıcı profilini döner | `UserProfile` |
| `POST` | `/auth/refresh` | Aktif oturumun `refresh_token` değerini `POST AUTH_PROXY_URL/auth/refresh` üzerinden yeniler ve şifreli oturumu günceller | `TokenRefreshResponse` |
| `POST` | `/auth/logout` | Şifreli oturumu siler ve cookie'yi temizler | `LogoutResponse` |
| `GET` | `/drive/notebooks` | Drive API v3 ile `.ipynb` / Colab defterlerini listeler | `NotebookListResponse` |
| `GET` | `/drive/notebooks/{file_id}` | Seçilen `.ipynb` defterinin içeriğini okur | `NotebookContentResponse` |
| `POST` | `/runtime/start` | Colab API/MCP veya `colab` CLI ile oturumu başlatır, `nvidia-smi` okuyup gerçek GPU/VRAM bilgisini döner | `RuntimeStatusResponse` |
| `POST` | `/runtime/stop` | Watchdog + `runtime.unassign()` ile GPU oturumunu sonlandırır | `RuntimeStopResponse` |
| `GET` | `/runtime/status` | Canlı GPU, VRAM, watchdog geri sayımı ve yüklü model durumunu döner | `RuntimeStatusResponse` |
| `POST` | `/runtime/heartbeat` | Kullanıcı/AI etkinliğini bildirir, `/tmp/agent_last_activity.ts` günceller ve 30:00 sayacını sıfırlar | `HeartbeatResponse` |
| `POST` | `/runtime/idle-signal` | Colab `watchdog_daemon.py` tarafından 25. dk (`idle_warning_25m`) veya 30. dk (`runtime_auto_closed`) bildirimleri için çağrılır | `IdleSignalAck` |
| `GET` | `/models/compatible` | Algılanan gerçek VRAM'e (veya `vram_gb` sorgu parametresine) göre uyumlu/kilitli açık kaynak model kataloğunu döner | `CompatibleModelsResponse` |
| `POST` | `/models/deploy` | Seçilen uyumlu modeli Colab NVMe (`/content/models`) dizinine indirir ve izole `llama-server` sürecini başlatır | `ModelDeployResponse` |

## 4. Dinamik VRAM & Model Kataloğu Formülü
- GPU paketi (Free/Pro/Ultra) tahmin edilmez; `nvidia-smi --query-gpu=name,memory.total,memory.free --format=csv,noheader,nounits` çıktısındaki `memory.total` MB cinsinden GB'a çevrilir (`memory.total / 1024`).
- Gerekli VRAM formülü:
  `required_vram_gb = model_weight_gb + kv_cache_q8_0_gb + 1.5` (1.5 GB CUDA çalışma payı)
- `required_vram_gb <= available_vram_gb` ise model `compatible = true`, aksi halde `compatible = false` (kilitli) olarak işaretlenir. Kilitli model başlatma isteği HTTP `422` ile reddedilir.

## 5. WebSocket Sözleşmesi (`/ws/agent`)
WebSocket bağlantısı `HttpOnly` cookie (`colab_agent_sid`) ve `Origin` başlığı üzerinden doğrulanır. Tüm mesajlar JSON zarfı (`type` diskriminatörü) ile iletilir:

### İstemciden Sunucuya (Client -> Server)
- `user_prompt`: Kullanıcı istemi (`prompt`, `model_id`, `thinking_mode`, `autonomy_mode`, `notebook_id`, `active_cell_id`)
- `tool_approval_response`: Manuel izin yanıtı (`request_id`, `approved`, `reason`)
- `heartbeat`: Aktivite yenileme (`source`: `"user" | "extend_button"`)

### Sunucudan İstemciye (Server -> Client)
- `thinking_start`: `<think>` bloğu başladı (`turn_id`, `timestamp`)
- `thinking_chunk`: `<think>` içi akış parçası (`turn_id`, `delta`)
- `thinking_end`: `<think>` bloğu kapandı (`turn_id`, `duration_ms`)
- `tool_approval_request`: Onay bekleyen ajan eylemi (`request_id`, `turn_id`, `tool_name`, `target_path`, `action_summary`, `diff_before`, `diff_after`, `requires_drive_protection`, `risk_level`)
- `cell_execution_start`: Hücre yürütme başladı (`execution_id`, `turn_id`, `cell_index`, `code`, `timeout_seconds`)
- `cell_execution_result`: Hücre yürütme sonucu (`execution_id`, `turn_id`, `cell_index`, `status`, `stdout`, `stderr`, `exit_code`, `duration_ms`, `timed_out`)
- `assistant_message`: Modelin son/akış metin yanıtı (`turn_id`, `delta`, `done`, `full_text`, `turn_count`, `max_turns`)
- `idle_warning_25m`: 25. dakika boşta kalma uyarısı (`idle_seconds`, `remaining_seconds`, `message`)
- `runtime_auto_closed`: 30. dakika otomatik kapanış bildirimi (`idle_seconds`, `saved_notebook_path`, `saved_log_path`, `reason`)
- `runtime_metrics`: Canlı GPU/VRAM ve geri sayım güncellemesi (`gpu_name`, `vram_total_gb`, `vram_used_gb`, `vram_free_gb`, `idle_seconds`, `remaining_seconds`)
- `error`: Yapılandırılmış hata olayı (`code`, `message`, `recoverable`)

## 6. Ajan Güvenlik Sınırları ve Sandbox Kuralları
- Maksimum otonom tur limiti: **10 tur** (`MAX_AUTONOMOUS_TURNS = 10`).
- Hücre yürütme zaman aşımı: **5 dakika / 300 saniye** (`CELL_EXECUTION_TIMEOUT_SECONDS = 300`).
- Dosya Sandbox Kilidi:
  - Varsayılan yazılabilir çalışma alanı yalnızca `/content/workspace` içindedir.
  - Tüm dosya yolları canonicalize edilir ve uzak çalışma zamanında `os.path.realpath`/`os.path.islink` ile doğrulanır; `..` (path traversal) ve symlink kaçışları kesinlikle engellenir.
  - Python hücre yürütmeleri çalışma zamanında `sys.addaudithook` ile `/content/workspace` içine kilitlenir.
  - `/content/drive` altındaki herhangi bir yazma, üzerine yazma veya silme işlemi, ajan **Tam Otonom** modda olsa dahi **HER ZAMAN** `tool_approval_request` ile manuel `Approve/Deny` onayına düşer.

## 7. Colab GPU İçi Çalışma Zamanı Betikleri (`/backend/runtime_scripts/`)
1. `download_model.py`: GGUF modellerini Drive'a değil doğrudan yerel NVMe diske (`/content/models`) Hugging Face Hub üzerinden indirir (`HF_TOKEN` ortam değişkeni yalnızca güvenilir `*.huggingface.co` host'larına gönderilir).
2. `start_llama_server.py`: Modeli Python çekirdeğine gömmeden ayrı OS süreci (`subprocess.Popen`, `start_new_session=True`) olarak `llama-server` başlatır (`--host 127.0.0.1 --port 8080 -ngl 99 -ctk q8_0 -ctv q8_0 --flash-attn -c <dynamic_ctx>`), kalan VRAM'e göre dinamik bağlam boyutunu hesaplar ve `GET http://127.0.0.1:8080/health` hazır olana kadar bekler.
3. `watchdog_daemon.py`: Python thread'i olmadan bağımsız OS süreci (daemon) olarak çalışır. `/tmp/agent_last_activity.ts` dosyasını 15 saniyede bir kontrol eder; 1500. saniyede backend'e `idle_warning_25m` sinyali gönderir; 1800. saniyede son log/defteri kaydeder ve `from google.colab import runtime; runtime.unassign()` çağırır.

## 8. Arayüz Tasarımı (`apps/web`)
- Yüksek kontrastlı karanlık tema: Zemin `#0b0d10`, Yüzeyler `#11151c`, Kenarlıklar `#27272a`.
- `/login`: Temiz, yüksek kontrastlı "Google ile Giriş Yap" ekranı (`AUTH_LOGIN` -> Merkezi Auth Proxy PKCE akışı).
- `TopBar`: Aktif GPU modeli (ör. T4/L4/A100), canlı VRAM doluluk çubuğu, `30:00` geri sayım sayacı. `idle_warning_25m` alındığında dikkat çekici üst uyarı bandı ve `[Süreyi Uzat]` butonu.
- 3 panelli `react-resizable-panels` düzeni:
  - **Sol Panel**: Google kullanıcı profili, Drive `.ipynb` listesi, gerçek VRAM'e göre uyumlu/kilitli model kataloğu ve tek tıkla **"İndir & Başlat"** butonu.
  - **Orta Panel**: Canlı hücre akışı, Monaco Diff Editor (dosya değişiklikleri için) ve canlı terminal (`stdout`/`stderr`).
  - **Sağ Panel**: Model seçici, Thinking Mode anahtarı (`<think>...</think>` katlanabilir akordeon), Otonomi anahtarı (`Onaylı` / `Tam Otonom`), `Approve` / `Deny` izin kartları ve streaming sohbet alanı.

## 9. Masaüstü Paketleme, Git Hijyeni ve Tek Komutla Çalıştırma
- `/apps/desktop/`: Tauri v2 yapılandırması — uygulamaya yalnızca herkese açık `AUTH_PROXY_URL` gömülür, hiçbir gizli anahtar bulunmaz.
- `/.gitignore`: Tüm `.env`, `.env.*`, `.dev.vars`, `.pem`/`.key` gizli dosyalarını kesin olarak dışarıda bırakır.
- `/docker-compose.yml` + `/.env.example` + `/backend/.env.example`: Tek komutla (`docker compose up --build`) veya yerel başlatma betiğiyle (`./start.ps1`, `./start.sh`) backend + frontend ayağa kalkar.
- CORS: Asla `*` kullanılmaz; yalnızca yapılandırılan `ALLOWED_ORIGINS` izin listesine alınır.
